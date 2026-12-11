"""Shared database queries."""

from sqlalchemy.orm import Query, Session

from backend.data.models import FantasyPoints, Race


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
