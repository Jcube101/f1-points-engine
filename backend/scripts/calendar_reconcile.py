"""
Calendar reconciliation — F1 Points Engine
===========================================
Keeps the `races` rows of a season in step with Jolpica's schedule.

A race is identified by its date AND name, never by its round number: round
numbers shift whenever a race is added to or cancelled from the calendar
mid-season, and results stored against a round number then end up on the wrong
race. Results hang off the race row (race_id), so renumbering a row carries its
results with it.

`plan_calendar` is read-only and describes the differences; `apply_calendar`
writes them. Anything ambiguous is reported as a conflict, and a plan with
conflicts is never applied.
"""

import logging
import os
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from backend.core.config import SYNC_COMMAND
from backend.data.models import Race, RaceResult, FantasyPoints
from backend.seed import CIRCUIT_TYPES_BY_SEASON

logger = logging.getLogger("calendar_reconcile")

# Where the printed fix commands save backups: outside the repo, so they do not pile up in it.
BACKUP_DIR = "$HOME/backups/f1-points-engine"


@dataclass
class CalendarPlan:
    """Differences between the stored calendar and Jolpica's, for one season."""

    season: int
    schedule: dict[int, dict] = field(default_factory=dict)   # round -> Jolpica race
    matched: dict[int, Race] = field(default_factory=dict)    # round -> existing row
    create: list[int] = field(default_factory=list)           # rounds with no row
    remove: list[Race] = field(default_factory=list)          # rows Jolpica no longer lists
    conflicts: list[str] = field(default_factory=list)

    def changes(self) -> list[str]:
        """Human-readable description of every write `apply_calendar` would make."""
        out = []
        for row in self.remove:
            out.append(f"remove R{row.round_number} {row.name} ({row.date}): not in Jolpica's calendar")
        for rnd, row in sorted(self.matched.items()):
            if row.round_number != rnd:
                out.append(f"renumber {row.name} ({row.date}): R{row.round_number} -> R{rnd}")
            session_type = _session_type(self.schedule[rnd])
            if row.session_type != session_type:
                out.append(f"update R{rnd} {row.name}: {row.session_type} -> {session_type}")
        for rnd in self.create:
            race = self.schedule[rnd]
            out.append(f"create R{rnd} {race['raceName']} ({race['date']})")
        return out


def _session_type(race: dict) -> str:
    return "sprint_race" if "Sprint" in race else "race"


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _fix_steps(db: Session, sql: str) -> str:
    """Copy-pasteable commands: back up to BACKUP_DIR, run `sql` against this database, re-sync."""
    path = db.get_bind().url.database
    escaped = sql
    for char in ('\\', '"', '$', '`'):
        escaped = escaped.replace(char, '\\' + char)
    return (
        f'    mkdir -p "{BACKUP_DIR}"\n'
        f'    sqlite3 {path} ".backup {BACKUP_DIR}/{os.path.basename(path)}.bak-$(date +%Y%m%d-%H%M%S)"\n'
        f'    sqlite3 {path} "{escaped}"\n'
        f'    {SYNC_COMMAND}'
    )


def _result_count(db: Session, race_id: int) -> int:
    return db.query(RaceResult).filter(RaceResult.race_id == race_id).count()


def _delete_race_sql(race_id: int) -> str:
    return (
        f"DELETE FROM fantasy_points WHERE race_id={race_id}; "
        f"DELETE FROM race_results WHERE race_id={race_id}; "
        f"DELETE FROM races WHERE id={race_id};"
    )


def plan_calendar(db: Session, season: int, calendar: list[dict]) -> CalendarPlan:
    """
    Compare the season's race rows with Jolpica's schedule. Writes nothing.

    Args:
        db: Database session.
        season: Season year.
        calendar: Jolpica race dicts (round, raceName, date, Circuit, Sprint?).

    Returns:
        A CalendarPlan. A Jolpica race and a row that agree on date but not name
        (or name but not date) are a conflict, as is a row that has stored
        results but no Jolpica race.
    """
    plan = CalendarPlan(season=season)

    try:
        plan.schedule = {int(r["round"]): r for r in calendar if r["raceName"] and r["date"]}
    except (KeyError, TypeError, ValueError):
        plan.schedule = {}
    rounds = sorted(plan.schedule)
    if not rounds or len(rounds) != len(calendar) or rounds != list(range(1, len(rounds) + 1)):
        plan.conflicts.append(
            f"Jolpica's {season} calendar is empty or malformed (rounds {rounds})"
        )
        return plan

    unmatched: dict[tuple[str, str], Race] = {}
    for row in db.query(Race).filter(Race.season == season).all():
        key = (row.date, row.name)
        if key in unmatched:
            other = unmatched[key]
            counts = {r.id: _result_count(db, r.id) for r in (other, row)}
            spare = min(counts, key=counts.get)
            message = (
                f"DB has two races rows for '{row.name}' on {row.date}: "
                + " and ".join(f"id={i} ({n} results)" for i, n in counts.items())
                + "."
            )
            if counts[spare] == 0:
                message += (
                    f"\n  Fix (from the project root): delete the empty row id={spare}:\n"
                    + _fix_steps(db, f"DELETE FROM races WHERE id={spare};")
                )
            else:
                message += "\n  Both rows hold results: compare them by hand before deleting either."
            plan.conflicts.append(message)
        unmatched[key] = row

    new_rounds = []
    for rnd in rounds:
        race = plan.schedule[rnd]
        row = unmatched.pop((race["date"], race["raceName"]), None)
        if row is None:
            new_rounds.append(rnd)
        else:
            plan.matched[rnd] = row

    disputed: set[int] = set()
    scheduled_names = {race["raceName"] for race in plan.schedule.values()}
    for rnd in new_rounds:
        race = plan.schedule[rnd]
        # A row with this name has moved date. Failing that, a row on this date
        # whose name Jolpica no longer uses has been renamed.
        moved = [r for r in unmatched.values() if r.name == race["raceName"]]
        renamed = [] if moved else [
            r for r in unmatched.values()
            if r.date == race["date"] and r.name not in scheduled_names
        ]
        if not moved and not renamed:
            plan.create.append(rnd)
        for row in moved + renamed:
            disputed.add(row.id)
            column, value = ("date", race["date"]) if moved else ("name", race["raceName"])
            plan.conflicts.append(
                f"R{rnd}: name/date disagree. Jolpica has '{race['raceName']}' on {race['date']}.\n"
                f"  The row to fix is races id={row.id}: name='{row.name}', date='{row.date}', "
                f"round_number={row.round_number}, {_result_count(db, row.id)} results.\n"
                f"  If Jolpica is right, set its {column} (from the project root; "
                f"stored results stay with the row):\n"
                + _fix_steps(db, f"UPDATE races SET {column}={_sql_literal(value)} WHERE id={row.id};")
            )

    for row in unmatched.values():
        if row.id in disputed:
            continue
        results = _result_count(db, row.id)
        points = db.query(FantasyPoints.id).filter(FantasyPoints.race_id == row.id).first()
        if results or points:
            plan.conflicts.append(
                f"R{row.round_number} '{row.name}' ({row.date}) has stored results but is not "
                f"in Jolpica's calendar.\n"
                f"  The row to fix is races id={row.id} ({results} results). From the project root:\n"
                f"  If it was renamed and moved, set both to Jolpica's values "
                f"(replace NEW_NAME and NEW_DATE):\n"
                + _fix_steps(db, f"UPDATE races SET name='NEW_NAME', date='NEW_DATE' WHERE id={row.id};")
                + "\n  If the race never happened, delete it and its results:\n"
                + _fix_steps(db, _delete_race_sql(row.id))
            )
        else:
            plan.remove.append(row)

    return plan


def _circuit_type(db: Session, name: str, season: int) -> str | None:
    """seed.py's type for this season, else what the race was in an earlier one."""
    seeded = CIRCUIT_TYPES_BY_SEASON.get(season, {}).get(name)
    if seeded:
        return seeded
    earlier = (
        db.query(Race.circuit_type)
        .filter(Race.name == name, Race.season < season)
        .order_by(Race.season.desc())
        .first()
    )
    return earlier[0] if earlier else None


def apply_calendar(db: Session, plan: CalendarPlan) -> dict[int, Race]:
    """
    Write a conflict-free plan and commit it.

    Returns:
        Jolpica round number -> race row, covering the whole schedule.

    Raises:
        ValueError: if the plan has conflicts.
    """
    if plan.conflicts:
        raise ValueError("Refusing to apply a calendar plan with conflicts")

    for change in plan.changes():
        logger.warning("Calendar %d: %s", plan.season, change)

    for row in plan.remove:
        db.delete(row)

    for rnd, row in plan.matched.items():
        row.round_number = rnd
        row.session_type = _session_type(plan.schedule[rnd])

    rows = dict(plan.matched)
    for rnd in plan.create:
        race = plan.schedule[rnd]
        name = race["raceName"]
        circuit = race.get("Circuit", {})
        circuit_type = _circuit_type(db, name, plan.season)
        if circuit_type is None:
            circuit_type = "balanced"
            logger.warning(
                "No circuit type known for '%s' — defaulting to 'balanced'. "
                "Change circuit_type on its races row if that is wrong.", name,
            )
        row = Race(
            name=name,
            circuit=circuit.get("circuitName", ""),
            country=circuit.get("Location", {}).get("country", ""),
            date=race["date"],
            session_type=_session_type(race),
            round_number=rnd,
            season=plan.season,
            circuit_type=circuit_type,
        )
        db.add(row)
        rows[rnd] = row

    db.commit()
    plan.matched, plan.create, plan.remove = rows, [], []
    return rows
