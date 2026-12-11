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
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from backend.data.models import Race, RaceResult, FantasyPoints
from backend.seed import CIRCUIT_TYPES_2026

logger = logging.getLogger("calendar_reconcile")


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
            plan.conflicts.append(f"DB has two rows for {row.name} on {row.date}")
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
    for rnd in new_rounds:
        race = plan.schedule[rnd]
        clashes = [
            r for r in unmatched.values()
            if r.date == race["date"] or r.name == race["raceName"]
        ]
        if not clashes:
            plan.create.append(rnd)
        for row in clashes:
            disputed.add(row.id)
            plan.conflicts.append(
                f"R{rnd}: name/date disagree. Jolpica has '{race['raceName']}' on "
                f"{race['date']}, DB has '{row.name}' on {row.date} (R{row.round_number})"
            )

    for row in unmatched.values():
        if row.id in disputed:
            continue
        has_data = (
            db.query(RaceResult.id).filter(RaceResult.race_id == row.id).first()
            or db.query(FantasyPoints.id).filter(FantasyPoints.race_id == row.id).first()
        )
        if has_data:
            plan.conflicts.append(
                f"R{row.round_number} '{row.name}' ({row.date}) has stored results but "
                f"is not in Jolpica's calendar"
            )
        else:
            plan.remove.append(row)

    return plan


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
        circuit_type = CIRCUIT_TYPES_2026.get(name)
        if circuit_type is None:
            circuit_type = "balanced"
            logger.warning(
                "No circuit type known for '%s' — defaulting to 'balanced'. "
                "Add it to CIRCUIT_TYPES_2026 in seed.py if that is wrong.", name,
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
