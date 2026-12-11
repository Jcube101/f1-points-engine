"""
Sync drift check — F1 Points Engine
====================================
Read-only health check of the current season (the newest calendar in the DB):
1. Does every round in the DB name the same race (name + date) as Jolpica's
   calendar, with none missing or extra?
2. Is any already-run round NOT yet backed by real (Jolpica) results?
3. Has the season been overtaken by a newer one, or does a newer season have
   results while seed.py still holds older prices?
Reuses the same logic as sync_results.py so the two can never disagree.

Exists to catch a specific window: a transient Jolpica failure during the weekly
sync leaves a round that has been raced without results until the next run. This
runs daily, so it also raises a season change sooner.

    .venv/bin/python backend/scripts/check_sync_drift.py            # detect only
    .venv/bin/python backend/scripts/check_sync_drift.py --fix      # detect + remediate now

Exit 0: no drift (or --fix resolved it all). Exit 1: drift found and unresolved.
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from backend.db.database import SessionLocal, init_db
from backend.data.ergast_client import JolpicaUnavailable, get_race_calendar
from backend.data.models import SyncLog
from backend.data.queries import current_season
from backend.scripts.calendar_reconcile import plan_calendar
from backend.scripts.sync_results import (
    _ask, _completed_rounds, _synced_rounds, newer_season, rounds_touched, run_sync,
    stale_price_problem,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("check_sync_drift")


async def _check(db) -> tuple[list[str], list[int], list[str]]:
    """(calendar differences, completed rounds without real data, season problems)."""
    season = current_season(db)
    calendar: list[str] = []
    drifted: list[int] = []
    problems: list[str] = []
    try:
        plan = plan_calendar(db, season, await _ask(get_race_calendar, season))
        calendar = plan.conflicts + plan.changes()
        synced = _synced_rounds(db, season)
        drifted = [r for r in await _completed_rounds(season) if r not in synced]
        newer = await newer_season(db, season, date.today())
        if newer:
            problems.append(f"Jolpica has moved on to {newer}; the app is still on {season}.")
    except JolpicaUnavailable as exc:
        problems.append(f"Could not check against Jolpica: {exc}")
    stale = stale_price_problem(db, season)
    if stale:
        problems.append(stale)
    return calendar, drifted, problems


def main() -> int:
    parser = argparse.ArgumentParser(description="Check for (and optionally fix) post-race sync drift.")
    parser.add_argument("--fix", action="store_true",
                         help="Run a full sync immediately if drift is found (default: report only).")
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        calendar, drifted, problems = asyncio.run(_check(db))
        if not calendar and not drifted and not problems:
            logger.info("No drift — calendar matches Jolpica and every completed round has real data.")
            return 0

        for issue in calendar:
            logger.warning("Calendar drift: %s", issue.splitlines()[0])
        if drifted:
            logger.warning("Drift detected: round(s) %s completed but not yet synced with real data.", drifted)
        for problem in problems:
            logger.warning("Season: %s", problem)
        if not args.fix:
            for issue in calendar:
                print(f"DRIFT (calendar): {issue}")
            if drifted:
                print(f"DRIFT: round(s) {drifted} completed but still on placeholder/missing data.")
            for problem in problems:
                print(f"DRIFT (season): {problem}")
            print("Re-run with --fix to remediate now.")
            return 1

        logger.info("Attempting immediate remediation via run_sync()...")
        summary = asyncio.run(run_sync(db))
        db.add(SyncLog(rounds_synced=rounds_touched(summary), success=summary["success"]))
        db.commit()

        calendar, drifted, problems = asyncio.run(_check(db))
        if calendar or drifted or problems or not summary["success"]:
            logger.error("Needs attention")
            print("\nDRIFT: needs attention:")
            unreported = [c for c in calendar if f"CALENDAR: {c}" not in summary["errors"]]
            for issue in unreported + summary["errors"]:
                print(f"  - {issue}")
            for problem in problems:
                if not any(problem in e for e in summary["errors"]):
                    print(f"  - {problem}")
            if drifted:
                print(f"  - round(s) {drifted} still unsynced")
            return 1

        print("\nDRIFT RESOLVED.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
