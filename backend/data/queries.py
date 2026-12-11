"""Shared database queries."""

from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Query, Session

from backend.data.models import Driver, FantasyPoints, Race, RaceResult


def current_season(db: Session) -> int:
    """
    The season the app is on: the newest one with a calendar in the database.

    This is the only definition of "current season". The post-race sync adds the
    next calendar when Jolpica moves on, so a new season needs no code or config
    change. An empty database gets this year.
    """
    return db.query(func.max(Race.season)).scalar() or date.today().year


def known_seasons(db: Session) -> list[int]:
    """Every season with a calendar, oldest first."""
    return [s for (s,) in db.query(Race.season).distinct().order_by(Race.season)]


def _last_lineup(db: Session, constructor_id: int, season: int | None = None) -> list[Driver]:
    """Who drove for a team in the last race it entered (in `season`, or ever)."""
    races = (
        db.query(RaceResult.race_id)
        .join(Race, Race.id == RaceResult.race_id)
        .filter(RaceResult.constructor_id == constructor_id)
    )
    if season is not None:
        races = races.filter(Race.season == season)
    last = races.order_by(Race.date.desc()).first()
    if not last:
        return []
    return (
        db.query(Driver)
        .join(RaceResult, RaceResult.driver_id == Driver.id)
        .filter(RaceResult.race_id == last.race_id, RaceResult.constructor_id == constructor_id)
        .order_by(Driver.id)
        .all()
    )


def constructor_lineup(db: Session, constructor_id: int, season: int) -> list[Driver]:
    """
    The drivers a constructor's figures are built from.

    1. Whoever drove for it in its latest race of `season`, whatever their price:
       a stand-in counts, a driver who has stopped racing does not.
    2. Before it has raced that season: the priced drivers on its roster.
    3. If the roster has fewer than two: whoever drove for it last.
    """
    raced = _last_lineup(db, constructor_id, season)
    if raced:
        return raced
    roster = (
        db.query(Driver)
        .filter(Driver.team_id == constructor_id, Driver.price > 0)
        .order_by(Driver.id)
        .all()
    )
    if len(roster) >= 2:
        return roster
    return _last_lineup(db, constructor_id) or roster


def driver_points(db: Session, driver_id: int, newest_first: bool = False) -> Query:
    """
    A driver's FantasyPoints rows in the order the races were run.

    Ordered by race date, not race_id: a race added to the calendar mid-season
    gets a higher id than races that were run after it.
    """
    order = Race.date.desc() if newest_first else Race.date.asc()
    return (
        db.query(FantasyPoints)
        .join(Race, Race.id == FantasyPoints.race_id)
        .filter(FantasyPoints.driver_id == driver_id)
        .order_by(order)
    )
