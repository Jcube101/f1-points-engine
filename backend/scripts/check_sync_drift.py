"""
Sync drift check — F1 Points Engine
====================================
Read-only health check of the current season:
1. Does every round in the DB name the same race (name + date) as Jolpica's
   calendar, with none missing or extra?
2. Is any already-run round NOT yet backed by real (Jolpica) results?
Reuses the same calendar matching and "synced" logic as sync_results.py so the
two can never disagree.

Exists to catch a specific window: sync_results.py's per-round fetch falls
back to synthetic data (seed._generate_2026_round) whenever Jolpica returns
nothing for a round — which is correct for a round that hasn't been raced
yet, but also fires on a transient API hiccup for a round that already has
happened. That round then sits on data_source='generated' until the next
successful sync run replaces it (see store_2026_round's replace-on-upgrade
logic) — up to a week away on the weekly f1-sync.timer schedule. Run this
script on a tighter interval to shrink that window.

    .venv/bin/python backend/scripts/check_sync_drift.py            # detect only
    .venv/bin/python backend/scripts/check_sync_drift.py --fix      # detect + remediate now

Exit 0: no drift (or --fix resolved it all). Exit 1: drift found and unresolved.
"""

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from backend.db.database import SessionLocal, init_db
from backend.core.config import CURRENT_SEASON
from backend.data.ergast_client import get_race_calendar
from backend.data.models import SyncLog
from backend.scripts.calendar_reconcile import plan_calendar
from backend.scripts.sync_results import _completed_rounds, _synced_rounds, run_sync

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("check_sync_drift")


async def _calendar_drift(db) -> list[str]:
    """Every way the stored calendar differs from Jolpica's, round by round."""
    calendar = await get_race_calendar(CURRENT_SEASON)
    plan = plan_calendar(db, CURRENT_SEASON, calendar)
    return plan.conflicts + plan.changes()


async def _drifted_rounds(db) -> list[int]:
    """Rounds Jolpica reports as completed but that aren't backed by real data yet."""
    season = CURRENT_SEASON
    completed = await _completed_rounds(season)
    synced = _synced_rounds(db, season)
    return [r for r in completed if r not in synced]


async def _check(db) -> tuple[list[str], list[int]]:
    return await _calendar_drift(db), await _drifted_rounds(db)


def main() -> int:
    parser = argparse.ArgumentParser(description="Check for (and optionally fix) post-race sync drift.")
    parser.add_argument("--fix", action="store_true",
                         help="Run a full sync immediately if drift is found (default: report only).")
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        calendar, drifted = asyncio.run(_check(db))
        if not calendar and not drifted:
            logger.info("No drift — calendar matches Jolpica and every completed round has real data.")
            return 0

        for issue in calendar:
            logger.warning("Calendar drift: %s", issue.splitlines()[0])
        if drifted:
            logger.warning("Drift detected: round(s) %s completed but not yet synced with real data.", drifted)
        if not args.fix:
            for issue in calendar:
                print(f"DRIFT (calendar): {issue}")
            if drifted:
                print(f"DRIFT: round(s) {drifted} completed but still on placeholder/missing data.")
            print("Re-run with --fix to remediate now.")
            return 1

        logger.info("Attempting immediate remediation via run_sync()...")
        summary = asyncio.run(run_sync(db))
        db.add(SyncLog(rounds_synced=len(summary["synced_rounds"]), success=summary["success"]))
        db.commit()

        calendar, drifted = asyncio.run(_check(db))
        if calendar or drifted or not summary["success"]:
            logger.error("Remediation incomplete")
            print("\nDRIFT: could not fully remediate:")
            unreported = [c for c in calendar if f"CALENDAR: {c}" not in summary["errors"]]
            for issue in unreported + summary["errors"]:
                print(f"  - {issue}")
            if drifted:
                print(f"  - round(s) {drifted} still unsynced")
            return 1

        print("\nDRIFT RESOLVED.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
