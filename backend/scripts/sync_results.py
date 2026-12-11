"""
Post-race result sync — F1 Points Engine
=========================================
Standalone script (NOT run through FastAPI) that ingests newly completed race
results from Jolpica into the same SQLite database the app uses. Designed to be
driven by a systemd timer on the Raspberry Pi (see systemd/f1-sync.timer), but
can also be run by hand:

    .venv/bin/python backend/scripts/sync_results.py
    .venv/bin/python backend/scripts/sync_results.py --dry-run
    .venv/bin/python backend/scripts/sync_results.py --recheck-all

Behaviour:
- Connects to the app DB (backend.db.database.SessionLocal).
- Works on the current season (backend.data.queries.current_season: the newest
  calendar in the database).
- Builds or refreshes that season's calendar from Jolpica FIRST, matching races
  by date + name (never by round number): creates missing races, renumbers
  shifted ones, drops cancelled ones. If a race's name and date disagree,
  nothing is written and the run fails.
- Then asks which rounds are completed. None yet is a success: "calendar ready,
  no completed rounds".
- For each NEW completed round: fetches quali + race (+ sprint) from Jolpica and
  stores RaceResult + FantasyPoints via the SAME pipeline as seed.py
  (backend.seed.store_round → backend.core.scoring), against the team each
  driver raced for in that round.
- Also RE-fetches the last RECHECK_WINDOW already-synced rounds every run, to
  catch a post-race FIA amendment (steward penalty, a DSQ overturned on appeal,
  a reinstated position) landing after a round was first synced. store_round
  only replaces a round's stored data if the fresh fetch actually differs, so an
  unamended recheck is a no-op. --recheck-all rechecks every synced round.
- Never stores generated placeholder results: a failed fetch is an error.
- Recomputes xP scores and rebuilds DriverCircuitProfile (idempotent, per L-010).
- Checks whether the season has been overtaken (Jolpica's current season is
  newer, or the last race is SEASON_OVER_AFTER_DAYS old and a newer calendar is
  published). If so it moves the database to the new season and exits 1 so the
  move is noticed. It keeps exiting 1 once the new season has results but
  seed.py still holds an older season's prices.
- Records a SyncLog row and exits 0 on success, 1 on any failure (so systemd can
  detect failures via the unit's exit status).
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import date, timedelta

# Make `backend.*` importable when run directly as a script from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.db.database import SessionLocal, init_db
from backend.data.ergast_client import (
    JolpicaUnavailable, get_current_season, get_latest_completed_round, get_race_calendar,
)
from backend.data.queries import current_season
from backend.data.models import Race, RaceResult, Driver, SyncLog
from backend.seed import (
    _fetch_round, store_round, compute_xp_scores, seed_circuit_profiles,
    update_current_teams, REAL_DATA_SOURCES, ROSTER_SEASON,
)
from backend.scripts.calendar_reconcile import plan_calendar, apply_calendar

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("sync_results")

# How many of the most-recently-synced rounds to re-fetch and diff on every run,
# to catch a late FIA amendment (steward penalty, DSQ overturned on appeal, a
# reinstated position) that lands after a round was first marked synced.
RECHECK_WINDOW = 3

# A season whose last race is this old is finished: a newer calendar replaces it.
SEASON_OVER_AFTER_DAYS = 30
# How long after the first race an empty results feed stops being normal.
FIRST_RESULTS_DUE_DAYS = 7

# Retries for an unreachable Jolpica: DNS may not be up moments after boot, which
# network-online.target does not guarantee.
RETRIES = 3
RETRY_DELAY = 5.0


async def _ask(fetch, *args):
    """Call a Jolpica fetch, retrying while it is unreachable."""
    for attempt in range(1, RETRIES + 1):
        try:
            return await fetch(*args)
        except JolpicaUnavailable as exc:
            if attempt == RETRIES:
                raise
            logger.warning("%s (attempt %d/%d) — retrying in %.0fs",
                           exc, attempt, RETRIES, RETRY_DELAY)
            await asyncio.sleep(RETRY_DELAY)


async def _completed_rounds(season: int) -> list[int]:
    """Return the round numbers Jolpica reports as completed (1..latest, maybe none).

    Uses the standings 'round' (latest scored race) rather than the season-wide
    /results endpoint, which is paginated and can omit later rounds.

    Raises:
        JolpicaUnavailable: if Jolpica cannot be reached.
    """
    return list(range(1, await _ask(get_latest_completed_round, season) + 1))


def _synced_rounds(db: Session, season: int) -> set[int]:
    """Rounds of `season` already stored from real data (data_source jolpica/real)."""
    rows = (
        db.query(Race.round_number)
        .join(RaceResult, RaceResult.race_id == Race.id)
        .filter(Race.season == season)
        .filter(RaceResult.data_source.in_(REAL_DATA_SOURCES))
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


async def newer_season(db: Session, season: int, today: date) -> int | None:
    """
    The season to move to, if `season` has been overtaken.

    Jolpica's current season is the signal. A finished season (last race
    SEASON_OVER_AFTER_DAYS ago) is also overtaken once the next calendar is out.

    Raises:
        JolpicaUnavailable: rather than answering "no" when it cannot tell.
    """
    current = await _ask(get_current_season)
    if current > season:
        return current
    last_race = db.query(func.max(Race.date)).filter(Race.season == season).scalar()
    if last_race and today - date.fromisoformat(last_race) >= timedelta(days=SEASON_OVER_AFTER_DAYS):
        if await _ask(get_race_calendar, season + 1):
            return season + 1
    return None


def stale_price_problem(db: Session, season: int) -> str | None:
    """Results are in for a season we hold no prices for, so the pickers are wrong."""
    if season > ROSTER_SEASON and _synced_rounds(db, season):
        return (
            f"SEASON: {season} has results, but drivers and prices are still {ROSTER_SEASON}'s. "
            f"Put the {season} data in backend/seed.py, set ROSTER_SEASON = {season}, and run "
            f"python backend/seed.py --roster-only."
        )
    return None


async def _sync_season(
    db: Session, season: int, *, dry_run: bool, recheck_all: bool, today: date,
) -> dict:
    """Bring one season up to date: its calendar first, then its completed rounds."""
    errors: list[str] = []
    summary = {
        "season": season, "calendar_changes": [], "calendar_ready": False,
        "completed_rounds": [], "already_synced": [], "new_rounds": [], "recheck_rounds": [],
        "synced_rounds": [], "amended_rounds": [], "drivers_updated": 0, "team_changes": [],
        "errors": errors, "success": False,
        "complete": False,  # calendar in, and no completed round left unstored
    }

    try:
        calendar = await _ask(get_race_calendar, season)
    except JolpicaUnavailable as exc:
        errors.append(str(exc))
        return summary
    plan = plan_calendar(db, season, calendar)
    if plan.conflicts:
        # Nothing can be trusted to line up, so write nothing at all.
        errors.extend(f"CALENDAR: {c}" for c in plan.conflicts)
        return summary
    summary["calendar_changes"] = plan.changes()

    # Judge "already synced" by the row each Jolpica round maps to, so it is
    # right even before the calendar changes are written (dry run).
    synced_numbers = _synced_rounds(db, season)
    synced_ids = {
        r.id for r in db.query(Race).filter(Race.season == season).all()
        if r.round_number in synced_numbers
    }
    already = sorted(rnd for rnd, row in plan.matched.items() if row.id in synced_ids)
    races = {} if dry_run else apply_calendar(db, plan)
    summary["calendar_ready"] = True

    try:
        completed = await _completed_rounds(season)
    except JolpicaUnavailable as exc:
        errors.append(str(exc))
        return summary

    if not completed:
        first = min(r["date"] for r in calendar)
        if already:
            errors.append(f"Jolpica reports no {season} results, but rounds are already stored")
        elif today - date.fromisoformat(first) > timedelta(days=FIRST_RESULTS_DUE_DAYS):
            errors.append(f"The first {season} race was on {first}, but Jolpica has no results")

    new_rounds = [r for r in completed if r not in already]
    # Re-verify the most recent already-synced rounds too, in case a post-race
    # FIA decision amended one after it was first synced.
    recheck_rounds = already if recheck_all else already[-RECHECK_WINDOW:]
    summary.update(completed_rounds=completed, already_synced=already,
                   new_rounds=new_rounds, recheck_rounds=recheck_rounds)

    if dry_run:
        summary["success"] = summary["complete"] = not errors
        return summary

    driver_code_map = {d.code: d.id for d in db.query(Driver).all()}

    synced: list[int] = summary["synced_rounds"]
    amended: list[int] = summary["amended_rounds"]
    failed: set[int] = set()
    missing_results = bool(errors)  # none reported at all, though some are due
    for rnd in new_rounds + recheck_rounds:
        is_recheck = rnd in recheck_rounds
        race = races.get(rnd)
        if not race:
            errors.append(f"R{rnd}: not in Jolpica's calendar — skipped")
            failed.add(rnd)
            continue
        race_id, name = race.id, race.name
        try:
            rows = await _fetch_round(
                season, rnd, is_sprint=race.session_type == "sprint_race",
                expected_date=race.date, strict=True,
            )
            if not rows:
                errors.append(f"R{rnd}: no result rows fetched — skipped")
                failed.add(rnd)
                continue
            inserted = store_round(db, race_id, rows, driver_code_map)
            db.commit()
            summary["drivers_updated"] += inserted
            if is_recheck:
                if inserted:
                    amended.append(rnd)
                    logger.warning("R%d (%s) AMENDED: %d driver rows changed since last sync [%s]",
                                   rnd, name, inserted, rows[0]["data_source"])
            else:
                synced.append(rnd)
                logger.info("Synced R%d (%s): %d driver rows [%s]", rnd,
                            name, inserted, rows[0]["data_source"])
        except Exception as exc:  # noqa: BLE001 — one bad round shouldn't abort the rest
            db.rollback()
            # A driver created in the rolled-back transaction no longer exists.
            driver_code_map = {d.code: d.id for d in db.query(Driver).all()}
            errors.append(f"R{rnd}: {exc}")
            failed.add(rnd)
            logger.exception("Failed to %s R%d", "recheck" if is_recheck else "sync", rnd)

    # Recompute derived data only if something changed (L-010: profiles depend on
    # FantasyPoints, so rebuild after results are committed).
    if synced or amended:
        compute_xp_scores(db)
        seed_circuit_profiles(db)
    summary["team_changes"] = update_current_teams(db, season)
    db.commit()

    # A failed recheck leaves the stored result in place, so it is not "missing".
    summary["complete"] = not missing_results and not failed.intersection(new_rounds)
    summary["success"] = not errors
    return summary


async def run_sync(
    db: Session, dry_run: bool = False, recheck_all: bool = False, today: date | None = None,
) -> dict:
    """Core sync routine. Returns a summary dict; never calls sys.exit / never writes SyncLog.

    Syncs the season the database is on, then moves to a newer one if Jolpica has
    one. The summary describes the season it ended on; after a move,
    summary["previous"] describes the season left behind.

    summary = {
        season, calendar_changes, calendar_ready, completed_rounds, already_synced,
        new_rounds, recheck_rounds, synced_rounds, amended_rounds, drivers_updated,
        team_changes, errors, success, complete, previous
    }
    """
    today = today or date.today()
    season = current_season(db)
    summary = await _sync_season(db, season, dry_run=dry_run, recheck_all=recheck_all, today=today)
    summary["previous"] = None

    try:
        newer = await newer_season(db, season, today)
    except JolpicaUnavailable as exc:
        summary["errors"].append(f"SEASON: could not check for a newer season: {exc}")
        newer = None

    if newer and not summary["complete"]:
        # Leaving now would abandon whatever this season is still missing.
        summary["errors"].append(
            f"SEASON: Jolpica has moved on to {newer}. Staying on {season} until its "
            f"calendar and results are all in (see the errors above)."
        )
    elif newer:
        previous = summary
        summary = await _sync_season(db, newer, dry_run=dry_run, recheck_all=False, today=today)
        summary["previous"] = previous
        summary["errors"][:0] = previous["errors"]
        if summary["calendar_ready"]:
            notice = (
                f"SEASON: the {season} season is over; "
                f"{'would move' if dry_run else 'moved'} to {newer}. Reported once, so it is noticed."
            )
            if newer > ROSTER_SEASON:
                notice += (
                    f" Drivers, teams and prices are still {ROSTER_SEASON}'s: update "
                    f"backend/seed.py when the {newer} data is published."
                )
        else:
            notice = (
                f"SEASON: Jolpica has moved on to {newer}, but its calendar could not be "
                f"loaded, so the app is still on {season}."
            )
        summary["errors"].append(notice)

    problem = stale_price_problem(db, summary["season"])
    if problem:
        summary["errors"].append(problem)
    summary["success"] = not summary["errors"]
    return summary


def _print_season(summary: dict, dry_run: bool) -> None:
    print("\n" + "=" * 56)
    print(f"  F1 result sync — season {summary['season']}" + ("  [DRY RUN]" if dry_run else ""))
    print("=" * 56)
    label = "Calendar changes (planned)" if dry_run else "Calendar changes"
    if summary["calendar_changes"]:
        print(f"  {label}:")
        for change in summary["calendar_changes"]:
            print(f"    - {change}")
    if summary["calendar_ready"] and not summary["completed_rounds"] and not summary["errors"]:
        print("  Calendar ready, no completed rounds.")
    print(f"  Completed rounds (Jolpica): {summary['completed_rounds']}")
    print(f"  Already in DB:              {summary['already_synced']}")
    if dry_run:
        print(f"  Would sync:                {summary['new_rounds'] or '(nothing — up to date)'}")
        print(f"  Would recheck:             {summary['recheck_rounds'] or '(none)'}")
    else:
        print(f"  Newly synced rounds:       {summary['synced_rounds'] or '(none)'}")
        print(f"  Rechecked rounds:          {summary['recheck_rounds'] or '(none)'}")
        print(f"  Amended rounds:            {summary['amended_rounds'] or '(none — no changes found)'}")
        print(f"  Driver rows updated:       {summary['drivers_updated']}")
        for change in summary["team_changes"]:
            print(f"  Team change:               {change}")


def _print_summary(summary: dict, dry_run: bool) -> None:
    if summary["previous"]:
        _print_season(summary["previous"], dry_run)
    _print_season(summary, dry_run)
    if summary["errors"]:
        print(f"  ERRORS ({len(summary['errors'])}):")
        for e in summary["errors"]:
            print(f"    - {e}")
    print(f"  Result: {'OK' if summary['success'] else 'FAILED'}")
    print("=" * 56)


def rounds_touched(summary: dict) -> int:
    """How many rounds a run stored or amended, across both seasons of a move."""
    return sum(
        len(s["synced_rounds"]) + len(s["amended_rounds"])
        for s in (summary["previous"], summary) if s
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync completed F1 race results into the app DB.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be synced without writing to the DB.")
    parser.add_argument("--recheck-all", action="store_true",
                        help="Re-verify every synced round, not just the most recent ones.")
    args = parser.parse_args()

    init_db()  # ensure tables exist (incl. sync_logs) — no-op if already present
    db = SessionLocal()
    try:
        summary = asyncio.run(run_sync(db, dry_run=args.dry_run, recheck_all=args.recheck_all))
        if not args.dry_run:
            db.add(SyncLog(rounds_synced=rounds_touched(summary), success=summary["success"]))
            db.commit()
        _print_summary(summary, args.dry_run)
        return 0 if summary["success"] else 1
    except Exception as exc:  # noqa: BLE001 — top-level guard so systemd sees exit 1
        logger.exception("Sync failed with an unexpected error")
        if not args.dry_run:
            try:
                db.rollback()
                db.add(SyncLog(rounds_synced=0, success=False))
                db.commit()
            except Exception:  # noqa: BLE001
                pass
        print(f"\nSync FAILED: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
