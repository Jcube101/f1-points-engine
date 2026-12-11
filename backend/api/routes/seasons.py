"""API route telling the frontend which season is current."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.db.database import get_db
from backend.data.queries import current_season, known_seasons

router = APIRouter(prefix="/api/seasons", tags=["seasons"])


@router.get("")
async def get_seasons(db: Session = Depends(get_db)):
    """Response: { success, data: { current: int, seasons: [int, oldest first] } }"""
    return {"success": True, "data": {"current": current_season(db), "seasons": known_seasons(db)}}
