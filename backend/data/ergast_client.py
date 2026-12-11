"""
Ergast API Client — F1 Points Engine
======================================
Async wrapper around the Ergast MRD API (http://ergast.com/mrd/).
Used for: race calendar, driver/constructor lists, historical results, standings.

Note: Ergast was officially retired in 2024. We use the community mirror at
jolpica-f1.vercel.app which provides the same JSON API format.
"""

import asyncio
import logging
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

# Use the Jolpica F1 mirror (same API format as Ergast, actively maintained).
# The original ergast.com API was retired in 2024, so there is no live fallback.
JOLPICA_BASE = "https://api.jolpi.ca/ergast/f1"


# Jolpica rate-limits bursts (HTTP 429), which a multi-round sync can hit.
RATE_LIMIT_RETRIES = 4
MAX_RETRY_WAIT = 30.0
# Jolpica also times out now and then, which would otherwise fail a whole sync run.
TRANSPORT_RETRIES = 2
TRANSPORT_RETRY_DELAY = 2.0


class JolpicaUnavailable(Exception):
    """Jolpica could not be reached, or its reply was not the expected shape."""


async def _get(
    path: str, params: dict | None = None, transport_retries: int = TRANSPORT_RETRIES,
) -> Optional[dict]:
    """
    Make an async GET request to the Jolpica (Ergast-compatible) API.

    A 429 is retried after the server's Retry-After delay (capped), and a timeout
    or dropped connection up to `transport_retries` times. Returns None on any
    other failure, or once the retries are used up.
    """
    url = f"{JOLPICA_BASE}{path}.json"
    rate_limited = dropped = 0
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                try:
                    resp = await client.get(url, params={**(params or {}), "limit": 1000})
                except httpx.TransportError as exc:
                    if dropped >= transport_retries:
                        raise
                    dropped += 1
                    logger.warning("Jolpica %s — retrying %s", type(exc).__name__, url)
                    await asyncio.sleep(TRANSPORT_RETRY_DELAY)
                    continue
                if resp.status_code != 429 or rate_limited == RATE_LIMIT_RETRIES:
                    break
                rate_limited += 1
                try:
                    wait = float(resp.headers.get("retry-after", 5))
                except ValueError:
                    wait = 5.0
                wait = min(wait, MAX_RETRY_WAIT)
                logger.warning("Jolpica rate limit — retrying %s in %.0fs", url, wait)
                await asyncio.sleep(wait)
            resp.raise_for_status()
            return resp.json()
    except Exception as exc:
        logger.warning("Jolpica API failed (%s): %s %s", url, type(exc).__name__, exc)
    return None


async def get_current_season() -> int:
    """
    The year Jolpica treats as the current season.

    Raises:
        JolpicaUnavailable: if Jolpica cannot say.
    """
    data = await _get("/current")
    try:
        return int(data["MRData"]["RaceTable"]["season"])
    except (KeyError, TypeError, ValueError):
        raise JolpicaUnavailable("Jolpica did not report a current season") from None


async def get_race_calendar(season: int | str = "current") -> list[dict]:
    """
    Fetch the full race calendar for a season.

    Args:
        season: Year (int) or "current".

    Returns:
        List of race dicts with: raceName, Circuit, date, round, etc.
        [] means Jolpica has not published that calendar.

    Raises:
        JolpicaUnavailable: if the request fails.
    """
    data = await _get(f"/{season}")
    try:
        return data["MRData"]["RaceTable"]["Races"]
    except (KeyError, TypeError):
        raise JolpicaUnavailable(f"No reply from Jolpica for the {season} calendar") from None


async def get_drivers(season: int | str = "current") -> list[dict]:
    """
    Fetch the driver list for a season.

    Args:
        season: Year or "current".

    Returns:
        List of driver dicts: driverId, code, givenName, familyName, nationality.
    """
    data = await _get(f"/{season}/drivers")
    if not data:
        return []
    try:
        return data["MRData"]["DriverTable"]["Drivers"]
    except (KeyError, TypeError):
        return []


async def get_constructors(season: int | str = "current") -> list[dict]:
    """
    Fetch the constructor list for a season.

    Args:
        season: Year or "current".

    Returns:
        List of constructor dicts: constructorId, name, nationality.
    """
    data = await _get(f"/{season}/constructors")
    if not data:
        return []
    try:
        return data["MRData"]["ConstructorTable"]["Constructors"]
    except (KeyError, TypeError):
        return []


async def get_race(season: int | str, round_num: int | str) -> dict:
    """
    Fetch one round's race block, including which race it is.

    Args:
        season: Year.
        round_num: Round number or "last".

    Returns:
        Dict with raceName, date and Results; {} if unavailable.
    """
    data = await _get(f"/{season}/{round_num}/results")
    if not data:
        return {}
    try:
        races = data["MRData"]["RaceTable"]["Races"]
        return races[0] if races else {}
    except (KeyError, TypeError, IndexError):
        return {}


async def get_race_results(season: int | str, round_num: int | str) -> list[dict]:
    """
    Fetch race results for a specific round.

    Args:
        season: Year.
        round_num: Round number or "last".

    Returns:
        List of result dicts per driver.
    """
    return (await get_race(season, round_num)).get("Results", [])


async def get_qualifying_results(season: int | str, round_num: int | str) -> list[dict]:
    """
    Fetch qualifying results for a specific round.

    Args:
        season: Year.
        round_num: Round number.

    Returns:
        List of qualifying result dicts.
    """
    data = await _get(f"/{season}/{round_num}/qualifying")
    if not data:
        return []
    try:
        races = data["MRData"]["RaceTable"]["Races"]
        return races[0]["QualifyingResults"] if races else []
    except (KeyError, TypeError, IndexError):
        return []


async def get_sprint_results(season: int | str, round_num: int | str) -> list[dict]:
    """
    Fetch sprint race results for a specific round (sprint weekends only).

    Args:
        season: Year.
        round_num: Round number.

    Returns:
        List of sprint result dicts (empty if the round had no sprint).
    """
    data = await _get(f"/{season}/{round_num}/sprint")
    if not data:
        return []
    try:
        races = data["MRData"]["RaceTable"]["Races"]
        return races[0]["SprintResults"] if races else []
    except (KeyError, TypeError, IndexError):
        return []


async def get_latest_completed_round(season: int | str = "current") -> int:
    """
    Return the latest completed round number for a season, 0 before round 1.

    Uses the driverStandings endpoint, whose StandingsTable.round reports the
    round of the most recently scored race. Robust against the season-wide
    /results endpoint's pagination (Jolpica caps the page size, so /results can
    silently omit later rounds).

    Raises:
        JolpicaUnavailable: if the request fails.
    """
    data = await _get(f"/{season}/driverStandings")
    try:
        table = data["MRData"]["StandingsTable"]
        if not table["StandingsLists"]:
            return 0
        return int(table["round"])
    except (KeyError, TypeError, ValueError):
        raise JolpicaUnavailable(f"No reply from Jolpica for {season} standings") from None


async def get_driver_standings(season: int | str = "current") -> list[dict]:
    """
    Fetch current WDC standings.

    Args:
        season: Year or "current".

    Returns:
        List of standing dicts: position, points, wins, Driver, Constructors.
    """
    data = await _get(f"/{season}/driverStandings", transport_retries=0)
    if not data:
        return []
    try:
        lists = data["MRData"]["StandingsTable"]["StandingsLists"]
        return lists[0]["DriverStandings"] if lists else []
    except (KeyError, TypeError, IndexError):
        return []


async def get_constructor_standings(season: int | str = "current") -> list[dict]:
    """
    Fetch current WCC standings.

    Args:
        season: Year or "current".

    Returns:
        List of standing dicts: position, points, wins, Constructor.
    """
    data = await _get(f"/{season}/constructorStandings", transport_retries=0)
    if not data:
        return []
    try:
        lists = data["MRData"]["StandingsTable"]["StandingsLists"]
        return lists[0]["ConstructorStandings"] if lists else []
    except (KeyError, TypeError, IndexError):
        return []


async def get_season_results(season: int | str) -> list[dict]:
    """
    Fetch all race results for an entire season (for seeding).

    Args:
        season: Year.

    Returns:
        List of race result blocks, each containing Results list.
    """
    data = await _get(f"/{season}/results")
    if not data:
        return []
    try:
        return data["MRData"]["RaceTable"]["Races"]
    except (KeyError, TypeError):
        return []


async def get_season_qualifying(season: int | str) -> list[dict]:
    """
    Fetch all qualifying results for an entire season.

    Args:
        season: Year.

    Returns:
        List of qualifying result blocks.
    """
    data = await _get(f"/{season}/qualifying")
    if not data:
        return []
    try:
        return data["MRData"]["RaceTable"]["Races"]
    except (KeyError, TypeError):
        return []
