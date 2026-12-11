"""
Seed Script — F1 Points Engine
================================
Run once to populate the database with:
1. 2025 race calendar + generated historical race results (24 rounds)
2. 2026 race calendar (23 rounds) + real results for completed rounds (fetched from Jolpica)
3. Driver + constructor list with real 2026 fantasy prices (11 constructors, 22 drivers)
4. Fantasy points computed for each driver/race using the scoring engine
5. xP scores + circuit profiles from all seeded history

Run with:
    cd backend && python seed.py
    OR from project root:
    python backend/seed.py

Loading a new season's data once it is published: edit the roster and price
tables, set ROSTER_SEASON, then run
    python backend/seed.py --roster-only
which updates teams, drivers and prices and leaves calendars and results alone
(the post-race sync builds those from Jolpica).
"""

import argparse
import asyncio
import logging
import os
import random
import sys

# Ensure the project root is on the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from backend.db.database import engine, init_db, SessionLocal
from backend.data.queries import current_season, driver_points
from backend.data.models import Driver, Constructor, Race, RaceResult, FantasyPoints, DriverCircuitProfile
from backend.data.ergast_client import (
    JolpicaUnavailable, get_latest_completed_round,
    get_race, get_qualifying_results, get_sprint_results,
)
from backend.core.config import SYNC_COMMAND
from backend.core.scoring import (
    qualifying_position_points, qualifying_bonus_points,
    race_position_points, race_bonus_points,
    sprint_position_points, sprint_bonus_points,
)
from backend.core.expected_points import calculate_xp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# The season the roster and price tables below describe. It labels this data; it
# does not choose the app's season (see backend.data.queries.current_season).
# Change it together with the tables when a new season's data is published.
ROSTER_SEASON = 2026

# ─── 2026 Driver pricing (real F1 Fantasy opening prices) ─────────────────────
DRIVER_PRICES: dict[str, float] = {
    "max_verstappen":     27_700_000,
    "george_russell":     27_400_000,
    "lando_norris":       27_200_000,
    "oscar_piastri":      25_500_000,
    "kimi_antonelli":     23_200_000,
    "charles_leclerc":    22_800_000,
    "lewis_hamilton":     22_500_000,
    "isack_hadjar":       15_100_000,
    "pierre_gasly":       12_000_000,
    "carlos_sainz":       11_800_000,
    "alexander_albon":    11_600_000,
    "fernando_alonso":    10_000_000,
    "lance_stroll":        8_000_000,
    "oliver_bearman":      7_400_000,
    "esteban_ocon":        7_300_000,
    "nico_hulkenberg":     6_800_000,
    "gabriel_bortoleto":   6_400_000,
    "liam_lawson":         6_500_000,
    "arvid_lindblad":      6_200_000,
    "franco_colapinto":    6_200_000,
    "sergio_perez":        6_000_000,
    "valtteri_bottas":     5_900_000,
    # 2025-only drivers — seeded for historical results, not on 2026 grid
    "yuki_tsunoda":        0,
    "jack_doohan":         0,
    "default":            10_000_000,
}

# ─── 2026 Constructor pricing (real F1 Fantasy opening prices) ─────────────────
CONSTRUCTOR_PRICES: dict[str, float] = {
    "mercedes":       29_300_000,
    "mclaren":        28_900_000,
    "red_bull":       28_200_000,
    "ferrari":        23_300_000,
    "alpine":         12_500_000,
    "williams":       12_000_000,
    "aston_martin":   10_300_000,
    "haas":            7_400_000,
    "audi":            6_600_000,
    "rb":              6_300_000,
    "cadillac":        6_000_000,
    "default":        10_000_000,
}

CONSTRUCTOR_COLORS: dict[str, str] = {
    "red_bull":     "#3671C6",
    "mclaren":      "#FF8000",
    "ferrari":      "#E8002D",
    "mercedes":     "#27F4D2",
    "aston_martin": "#229971",
    "alpine":       "#FF87BC",
    "haas":         "#B6BABD",
    "rb":           "#6692FF",
    "williams":     "#64C4FF",
    "audi":         "#52E252",
    "cadillac":     "#CC0033",
}

CIRCUIT_TYPES: dict[str, str] = {
    "Australian Grand Prix":     "balanced",
    "Chinese Grand Prix":        "balanced",
    "Japanese Grand Prix":       "balanced",
    "Bahrain Grand Prix":        "balanced",
    "Saudi Arabian Grand Prix":  "street",
    "Miami Grand Prix":          "street",
    "Emilia Romagna Grand Prix": "balanced",
    "Monaco Grand Prix":         "street",
    "Spanish Grand Prix":        "balanced",
    "Canadian Grand Prix":       "street",
    "Austrian Grand Prix":       "balanced",
    "British Grand Prix":        "balanced",
    "Hungarian Grand Prix":      "balanced",
    "Belgian Grand Prix":        "power",
    "Dutch Grand Prix":          "balanced",
    "Italian Grand Prix":        "power",
    "Azerbaijan Grand Prix":     "street",
    "Singapore Grand Prix":      "street",
    "United States Grand Prix":  "balanced",
    "Mexico City Grand Prix":    "power",
    "São Paulo Grand Prix":      "balanced",
    "Las Vegas Grand Prix":      "street",
    "Qatar Grand Prix":          "balanced",
    "Abu Dhabi Grand Prix":      "balanced",
}

SPRINT_RACES = {
    "Chinese Grand Prix",
    "Miami Grand Prix",
    "Austrian Grand Prix",
    "United States Grand Prix",
    "São Paulo Grand Prix",
    "Qatar Grand Prix",
}

# 2026 sprint weekends (per the official 2026 calendar) differ from 2025
SPRINT_RACES_2026 = {
    "Chinese Grand Prix",
    "Miami Grand Prix",
    "Canadian Grand Prix",
    "British Grand Prix",
    "Dutch Grand Prix",
    "Singapore Grand Prix",
}

# Circuit-type map for the 2026 calendar. Kept separate from CIRCUIT_TYPES (2025)
# because some names map to different venues across seasons — e.g. the 2026
# "Spanish Grand Prix" is the new Madrid (Madring) street circuit, while in 2025
# it was Barcelona, which in 2026 is the separate "Barcelona Grand Prix".
CIRCUIT_TYPES_2026: dict[str, str] = {
    "Australian Grand Prix":    "street",
    "Chinese Grand Prix":       "balanced",
    "Japanese Grand Prix":      "power",
    "Miami Grand Prix":         "balanced",
    "Canadian Grand Prix":      "balanced",
    "Monaco Grand Prix":        "street",
    "Barcelona Grand Prix":     "power",
    "Austrian Grand Prix":      "balanced",
    "British Grand Prix":       "balanced",
    "Belgian Grand Prix":       "power",
    "Hungarian Grand Prix":     "balanced",
    "Dutch Grand Prix":         "balanced",
    "Italian Grand Prix":       "power",
    "Spanish Grand Prix":       "street",   # Madrid / Madring (new 2026 venue)
    "Azerbaijan Grand Prix":    "street",
    "Bahrain Grand Prix in Malaysia": "balanced",  # Sepang
    "Singapore Grand Prix":     "street",
    "United States Grand Prix": "balanced",
    "Mexico City Grand Prix":   "power",
    "Brazilian Grand Prix":     "balanced",
    "Las Vegas Grand Prix":     "street",
    "Qatar Grand Prix":         "balanced",
    "Abu Dhabi Grand Prix":     "balanced",
}

# A season with no entry here is built from Jolpica's calendar and from the circuit
# types already in the database.
SPRINT_RACES_BY_SEASON = {2025: SPRINT_RACES, 2026: SPRINT_RACES_2026}
CIRCUIT_TYPES_BY_SEASON = {2025: CIRCUIT_TYPES, 2026: CIRCUIT_TYPES_2026}

# RaceResult.data_source values that represent real (non-placeholder) results.
# store_round() only treats a round as already-covered if its existing
# row carries one of these — a 'generated' placeholder is fair game to replace.
REAL_DATA_SOURCES = ("jolpica", "real")

# ─── 2025 drivers on the grid (full season, 20 drivers) ───────────────────────
# These are NOT in the 2026 roster but raced the full 2025 season
DRIVERS_2025_ONLY = {"DOO", "TSU"}  # Doohan and Tsunoda not on 2026 grid

# Drivers the official F1 Fantasy game no longer lets you select (IsActive=0 in
# fantasy.formula1.com/feeds/drivers/<round>_en.json). Held at price 0, which
# leaves them out of every picker; the opening price stays in DRIVER_PRICES.
UNAVAILABLE_2026 = {"OCO"}  # from round 19

# 2025 driver codes (full grid)
DRIVERS_2025 = [
    "VER", "NOR", "LEC", "PIA", "RUS", "HAM", "SAI", "ANT",
    "ALO", "TSU", "HUL", "ALB", "GAS", "STR", "BEA", "DOO",
    "LAW", "BOR", "HAD", "COL",
]

# Strength profiles for 2025 simulation (0.0–1.0): reflects McLaren dominance
DRIVER_STRENGTH_2025: dict[str, float] = {
    "VER": 0.95,
    "NOR": 0.90,
    "PIA": 0.85,
    "LEC": 0.84,
    "RUS": 0.82,
    "HAM": 0.80,
    "SAI": 0.76,
    "ANT": 0.72,
    "ALO": 0.70,
    "TSU": 0.62,
    "HUL": 0.60,
    "ALB": 0.60,
    "GAS": 0.58,
    "STR": 0.55,
    "BEA": 0.53,
    "LAW": 0.52,
    "DOO": 0.50,
    "BOR": 0.48,
    "HAD": 0.47,
    "COL": 0.45,
}

# 2025 team memberships for race_results (Sauber → stored as 'audi' after rename)
DRIVER_CONSTRUCTOR_2025: dict[str, str] = {
    "VER": "red_bull",    "LAW": "red_bull",
    "NOR": "mclaren",     "PIA": "mclaren",
    "LEC": "ferrari",     "HAM": "ferrari",
    "RUS": "mercedes",    "ANT": "mercedes",
    "SAI": "williams",    "ALB": "williams",
    "ALO": "aston_martin","STR": "aston_martin",
    "GAS": "alpine",      "DOO": "alpine",
    "HUL": "audi",        "BOR": "audi",    # Sauber in 2025, renamed to Audi in DB
    "TSU": "rb",          "HAD": "rb",
    "BEA": "haas",        "COL": "alpine",  # Colapinto replaced Doohan; simplified to full season
}

# ─── 2026 roster (22 drivers) ─────────────────────────────────────────────────
FALLBACK_DRIVERS = [
    {"driverId": "max_verstappen",    "code": "VER", "givenName": "Max",       "familyName": "Verstappen",  "nationality": "Dutch",         "constructorId": "red_bull"},
    {"driverId": "isack_hadjar",      "code": "HAD", "givenName": "Isack",     "familyName": "Hadjar",      "nationality": "French",        "constructorId": "red_bull"},
    {"driverId": "lando_norris",      "code": "NOR", "givenName": "Lando",     "familyName": "Norris",      "nationality": "British",       "constructorId": "mclaren"},
    {"driverId": "oscar_piastri",     "code": "PIA", "givenName": "Oscar",     "familyName": "Piastri",     "nationality": "Australian",    "constructorId": "mclaren"},
    {"driverId": "charles_leclerc",   "code": "LEC", "givenName": "Charles",   "familyName": "Leclerc",     "nationality": "Monegasque",    "constructorId": "ferrari"},
    {"driverId": "lewis_hamilton",    "code": "HAM", "givenName": "Lewis",     "familyName": "Hamilton",    "nationality": "British",       "constructorId": "ferrari"},
    {"driverId": "george_russell",    "code": "RUS", "givenName": "George",    "familyName": "Russell",     "nationality": "British",       "constructorId": "mercedes"},
    {"driverId": "kimi_antonelli",    "code": "ANT", "givenName": "Kimi",      "familyName": "Antonelli",   "nationality": "Italian",       "constructorId": "mercedes"},
    {"driverId": "pierre_gasly",      "code": "GAS", "givenName": "Pierre",    "familyName": "Gasly",       "nationality": "French",        "constructorId": "alpine"},
    {"driverId": "franco_colapinto",  "code": "COL", "givenName": "Franco",    "familyName": "Colapinto",   "nationality": "Argentine",     "constructorId": "alpine"},
    {"driverId": "carlos_sainz",      "code": "SAI", "givenName": "Carlos",    "familyName": "Sainz",       "nationality": "Spanish",       "constructorId": "williams"},
    {"driverId": "alexander_albon",   "code": "ALB", "givenName": "Alexander", "familyName": "Albon",       "nationality": "Thai",          "constructorId": "williams"},
    {"driverId": "fernando_alonso",   "code": "ALO", "givenName": "Fernando",  "familyName": "Alonso",      "nationality": "Spanish",       "constructorId": "aston_martin"},
    {"driverId": "lance_stroll",      "code": "STR", "givenName": "Lance",     "familyName": "Stroll",      "nationality": "Canadian",      "constructorId": "aston_martin"},
    {"driverId": "oliver_bearman",    "code": "BEA", "givenName": "Oliver",    "familyName": "Bearman",     "nationality": "British",       "constructorId": "haas"},
    {"driverId": "esteban_ocon",      "code": "OCO", "givenName": "Esteban",   "familyName": "Ocon",        "nationality": "French",        "constructorId": "haas"},
    {"driverId": "nico_hulkenberg",   "code": "HUL", "givenName": "Nico",      "familyName": "Hulkenberg",  "nationality": "German",        "constructorId": "audi"},
    {"driverId": "gabriel_bortoleto", "code": "BOR", "givenName": "Gabriel",   "familyName": "Bortoleto",   "nationality": "Brazilian",     "constructorId": "audi"},
    {"driverId": "liam_lawson",       "code": "LAW", "givenName": "Liam",      "familyName": "Lawson",      "nationality": "New Zealander", "constructorId": "rb"},
    {"driverId": "arvid_lindblad",    "code": "LIN", "givenName": "Arvid",     "familyName": "Lindblad",    "nationality": "Swedish",       "constructorId": "rb"},
    {"driverId": "sergio_perez",      "code": "PER", "givenName": "Sergio",    "familyName": "Perez",       "nationality": "Mexican",       "constructorId": "cadillac"},
    {"driverId": "valtteri_bottas",   "code": "BOT", "givenName": "Valtteri",  "familyName": "Bottas",      "nationality": "Finnish",       "constructorId": "cadillac"},
    # 2025-only drivers — needed in DB to hold historical race results
    {"driverId": "yuki_tsunoda",      "code": "TSU", "givenName": "Yuki",      "familyName": "Tsunoda",     "nationality": "Japanese",      "constructorId": "rb"},
    {"driverId": "jack_doohan",       "code": "DOO", "givenName": "Jack",      "familyName": "Doohan",      "nationality": "Australian",    "constructorId": "alpine"},
]

# ─── 2026 constructors (11 teams) ─────────────────────────────────────────────
FALLBACK_CONSTRUCTORS = [
    {"constructorId": "red_bull",     "name": "Red Bull Racing", "nationality": "Austrian"},
    {"constructorId": "mclaren",      "name": "McLaren",         "nationality": "British"},
    {"constructorId": "ferrari",      "name": "Ferrari",         "nationality": "Italian"},
    {"constructorId": "mercedes",     "name": "Mercedes",        "nationality": "German"},
    {"constructorId": "alpine",       "name": "Alpine",          "nationality": "French"},
    {"constructorId": "williams",     "name": "Williams",        "nationality": "British"},
    {"constructorId": "aston_martin", "name": "Aston Martin",    "nationality": "British"},
    {"constructorId": "haas",         "name": "Haas F1 Team",    "nationality": "American"},
    {"constructorId": "audi",         "name": "Audi",            "nationality": "German"},
    {"constructorId": "rb",           "name": "Racing Bulls",    "nationality": "Italian"},
    {"constructorId": "cadillac",     "name": "Cadillac",        "nationality": "American"},
]

# ─── Race calendars ────────────────────────────────────────────────────────────
FALLBACK_CALENDAR = [
    {"round": "1",  "raceName": "Australian Grand Prix",    "Circuit": {"circuitName": "Albert Park"},   "date": "2025-03-16", "season": "2025"},
    {"round": "2",  "raceName": "Chinese Grand Prix",        "Circuit": {"circuitName": "Shanghai"},      "date": "2025-03-23", "season": "2025"},
    {"round": "3",  "raceName": "Japanese Grand Prix",       "Circuit": {"circuitName": "Suzuka"},        "date": "2025-04-06", "season": "2025"},
    {"round": "4",  "raceName": "Bahrain Grand Prix",        "Circuit": {"circuitName": "Bahrain"},       "date": "2025-04-13", "season": "2025"},
    {"round": "5",  "raceName": "Saudi Arabian Grand Prix",  "Circuit": {"circuitName": "Jeddah"},        "date": "2025-04-20", "season": "2025"},
    {"round": "6",  "raceName": "Miami Grand Prix",          "Circuit": {"circuitName": "Miami"},         "date": "2025-05-04", "season": "2025"},
    {"round": "7",  "raceName": "Emilia Romagna Grand Prix", "Circuit": {"circuitName": "Imola"},         "date": "2025-05-18", "season": "2025"},
    {"round": "8",  "raceName": "Monaco Grand Prix",         "Circuit": {"circuitName": "Monaco"},        "date": "2025-05-25", "season": "2025"},
    {"round": "9",  "raceName": "Spanish Grand Prix",        "Circuit": {"circuitName": "Barcelona"},     "date": "2025-06-01", "season": "2025"},
    {"round": "10", "raceName": "Canadian Grand Prix",       "Circuit": {"circuitName": "Montreal"},      "date": "2025-06-15", "season": "2025"},
    {"round": "11", "raceName": "Austrian Grand Prix",       "Circuit": {"circuitName": "Red Bull Ring"}, "date": "2025-06-29", "season": "2025"},
    {"round": "12", "raceName": "British Grand Prix",        "Circuit": {"circuitName": "Silverstone"},   "date": "2025-07-06", "season": "2025"},
    {"round": "13", "raceName": "Hungarian Grand Prix",      "Circuit": {"circuitName": "Hungaroring"},   "date": "2025-07-20", "season": "2025"},
    {"round": "14", "raceName": "Belgian Grand Prix",        "Circuit": {"circuitName": "Spa"},           "date": "2025-07-27", "season": "2025"},
    {"round": "15", "raceName": "Dutch Grand Prix",          "Circuit": {"circuitName": "Zandvoort"},     "date": "2025-08-31", "season": "2025"},
    {"round": "16", "raceName": "Italian Grand Prix",        "Circuit": {"circuitName": "Monza"},         "date": "2025-09-07", "season": "2025"},
    {"round": "17", "raceName": "Azerbaijan Grand Prix",     "Circuit": {"circuitName": "Baku"},          "date": "2025-09-21", "season": "2025"},
    {"round": "18", "raceName": "Singapore Grand Prix",      "Circuit": {"circuitName": "Marina Bay"},    "date": "2025-10-05", "season": "2025"},
    {"round": "19", "raceName": "United States Grand Prix",  "Circuit": {"circuitName": "Austin"},        "date": "2025-10-19", "season": "2025"},
    {"round": "20", "raceName": "Mexico City Grand Prix",    "Circuit": {"circuitName": "Mexico City"},   "date": "2025-10-26", "season": "2025"},
    {"round": "21", "raceName": "São Paulo Grand Prix",      "Circuit": {"circuitName": "Sao Paulo"},     "date": "2025-11-09", "season": "2025"},
    {"round": "22", "raceName": "Las Vegas Grand Prix",      "Circuit": {"circuitName": "Las Vegas"},     "date": "2025-11-22", "season": "2025"},
    {"round": "23", "raceName": "Qatar Grand Prix",          "Circuit": {"circuitName": "Losail"},        "date": "2025-11-30", "season": "2025"},
    {"round": "24", "raceName": "Abu Dhabi Grand Prix",      "Circuit": {"circuitName": "Yas Marina"},    "date": "2025-12-07", "season": "2025"},
]

# 2026 calendar — 23 rounds, mirrors the authoritative schedule (Jolpica/Ergast).
# Notable 2026 changes vs 2025: no Saudi, Bahrain held at Sepang (R16), Barcelona Grand Prix (R7) and the
# new Madrid "Spanish Grand Prix" (R14) are distinct races, "Brazilian Grand Prix"
# replaces the "São Paulo Grand Prix" name.
FALLBACK_CALENDAR_2026 = [
    {"round": "1",  "raceName": "Australian Grand Prix",    "Circuit": {"circuitName": "Albert Park"},            "date": "2026-03-08", "season": "2026"},
    {"round": "2",  "raceName": "Chinese Grand Prix",        "Circuit": {"circuitName": "Shanghai"},               "date": "2026-03-15", "season": "2026"},  # sprint
    {"round": "3",  "raceName": "Japanese Grand Prix",       "Circuit": {"circuitName": "Suzuka"},                 "date": "2026-03-29", "season": "2026"},
    {"round": "4",  "raceName": "Miami Grand Prix",          "Circuit": {"circuitName": "Miami"},                  "date": "2026-05-03", "season": "2026"},  # sprint
    {"round": "5",  "raceName": "Canadian Grand Prix",       "Circuit": {"circuitName": "Circuit Gilles Villeneuve"}, "date": "2026-05-24", "season": "2026"},  # sprint
    {"round": "6",  "raceName": "Monaco Grand Prix",         "Circuit": {"circuitName": "Monaco"},                 "date": "2026-06-07", "season": "2026"},
    {"round": "7",  "raceName": "Barcelona Grand Prix",      "Circuit": {"circuitName": "Barcelona-Catalunya"},    "date": "2026-06-14", "season": "2026"},
    {"round": "8",  "raceName": "Austrian Grand Prix",       "Circuit": {"circuitName": "Red Bull Ring"},          "date": "2026-06-28", "season": "2026"},
    {"round": "9",  "raceName": "British Grand Prix",        "Circuit": {"circuitName": "Silverstone"},            "date": "2026-07-05", "season": "2026"},  # sprint
    {"round": "10", "raceName": "Belgian Grand Prix",        "Circuit": {"circuitName": "Spa"},                    "date": "2026-07-19", "season": "2026"},
    {"round": "11", "raceName": "Hungarian Grand Prix",      "Circuit": {"circuitName": "Hungaroring"},            "date": "2026-07-26", "season": "2026"},
    {"round": "12", "raceName": "Dutch Grand Prix",          "Circuit": {"circuitName": "Zandvoort"},              "date": "2026-08-23", "season": "2026"},  # sprint
    {"round": "13", "raceName": "Italian Grand Prix",        "Circuit": {"circuitName": "Monza"},                  "date": "2026-09-06", "season": "2026"},
    {"round": "14", "raceName": "Spanish Grand Prix",        "Circuit": {"circuitName": "Madring"},                "date": "2026-09-13", "season": "2026"},
    {"round": "15", "raceName": "Azerbaijan Grand Prix",     "Circuit": {"circuitName": "Baku"},                   "date": "2026-09-26", "season": "2026"},
    {"round": "16", "raceName": "Bahrain Grand Prix in Malaysia", "Circuit": {"circuitName": "Sepang"},        "date": "2026-10-04", "season": "2026"},
    {"round": "17", "raceName": "Singapore Grand Prix",      "Circuit": {"circuitName": "Marina Bay"},             "date": "2026-10-11", "season": "2026"},  # sprint
    {"round": "18", "raceName": "United States Grand Prix",  "Circuit": {"circuitName": "Austin"},                 "date": "2026-10-25", "season": "2026"},
    {"round": "19", "raceName": "Mexico City Grand Prix",    "Circuit": {"circuitName": "Mexico City"},            "date": "2026-11-01", "season": "2026"},
    {"round": "20", "raceName": "Brazilian Grand Prix",      "Circuit": {"circuitName": "Interlagos"},             "date": "2026-11-08", "season": "2026"},
    {"round": "21", "raceName": "Las Vegas Grand Prix",      "Circuit": {"circuitName": "Las Vegas"},              "date": "2026-11-22", "season": "2026"},
    {"round": "22", "raceName": "Qatar Grand Prix",          "Circuit": {"circuitName": "Losail"},                 "date": "2026-11-29", "season": "2026"},
    {"round": "23", "raceName": "Abu Dhabi Grand Prix",      "Circuit": {"circuitName": "Yas Marina"},             "date": "2026-12-06", "season": "2026"},
]


def get_2025_constructor(driver_code: str, round_num: int) -> str:
    """
    Return the 2025 constructor key for a driver, handling mid-season swaps.

    Lawson/Tsunoda swap: Lawson drove Red Bull for rounds 1–2, then returned to Racing
    Bulls from round 3. Tsunoda replaced him at Red Bull from round 3 onwards.
    """
    if driver_code == "LAW":
        return "red_bull" if round_num <= 2 else "rb"
    if driver_code == "TSU":
        return "rb" if round_num <= 2 else "red_bull"
    return DRIVER_CONSTRUCTOR_2025.get(driver_code, "")


def generate_2025_season_results() -> list[dict]:
    """
    Generate deterministic simulated results for all 24 rounds of 2025.
    Uses seeded RNG (seed=42) for reproducibility across runs.
    Reflects McLaren dominance with Norris/Piastri as title contenders.
    """
    rng = random.Random(42)
    results = []

    for round_num in range(1, 25):
        race_name = FALLBACK_CALENDAR[round_num - 1]["raceName"]
        is_sprint = race_name in SPRINT_RACES

        # Qualifying: strength + gaussian noise, rank descending
        quali_scores = {
            code: DRIVER_STRENGTH_2025.get(code, 0.5) + rng.gauss(0, 0.12)
            for code in DRIVERS_2025
        }
        quali_order = sorted(DRIVERS_2025, key=lambda c: quali_scores[c], reverse=True)

        # Race: additional noise layer
        race_scores = {
            code: DRIVER_STRENGTH_2025.get(code, 0.5) + rng.gauss(0, 0.15)
            for code in DRIVERS_2025
        }

        # DNFs: ~6–14% chance per driver (higher for backmarkers)
        dnf_set: set[str] = set()
        for code in DRIVERS_2025:
            base_strength = DRIVER_STRENGTH_2025.get(code, 0.5)
            dnf_prob = 0.06 + (1.0 - base_strength) * 0.08
            if rng.random() < dnf_prob:
                dnf_set.add(code)

        finishers = [c for c in DRIVERS_2025 if c not in dnf_set]
        dnfers = [c for c in DRIVERS_2025 if c in dnf_set]
        race_order = sorted(finishers, key=lambda c: race_scores[c], reverse=True) + dnfers

        # Fastest lap: top-6 finisher, random choice
        fl_candidates = race_order[:min(6, len(finishers))]
        fl_winner = rng.choice(fl_candidates) if fl_candidates else None

        # Driver of Day: midfield hero (P6–P15 in race)
        dotd_pool = race_order[5:15]
        dotd_winner = rng.choice(dotd_pool) if dotd_pool else None

        # Sprint weekend
        sprint_order: list[str] | None = None
        sprint_dnf_set: set[str] = set()
        if is_sprint:
            sprint_scores = {
                code: DRIVER_STRENGTH_2025.get(code, 0.5) + rng.gauss(0, 0.10)
                for code in DRIVERS_2025
            }
            for code in DRIVERS_2025:
                if rng.random() < 0.04:
                    sprint_dnf_set.add(code)
            sprint_finishers = [c for c in DRIVERS_2025 if c not in sprint_dnf_set]
            sprint_dnfers = [c for c in DRIVERS_2025 if c in sprint_dnf_set]
            sprint_order = (
                sorted(sprint_finishers, key=lambda c: sprint_scores[c], reverse=True)
                + sprint_dnfers
            )

        for code in DRIVERS_2025:
            quali_pos = quali_order.index(code) + 1
            dnf = code in dnf_set
            race_pos = None if dnf else race_order.index(code) + 1
            positions_gained = 0 if race_pos is None else (quali_pos - race_pos)
            overtakes = max(0, positions_gained // 2) if positions_gained > 0 else 0

            sprint_pos: int | None = None
            sprint_dnf = False
            if is_sprint and sprint_order is not None:
                sprint_dnf = code in sprint_dnf_set
                sprint_pos = None if sprint_dnf else sprint_order.index(code) + 1

            results.append({
                "race_round": round_num,
                "driver_id_code": code,
                "qualifying_pos": quali_pos,
                "race_pos": race_pos,
                "sprint_pos": sprint_pos,
                "dnf": dnf,
                "sprint_dnf": sprint_dnf,
                "fastest_lap": code == fl_winner,
                "driver_of_day": code == dotd_winner,
                "overtakes": overtakes,
                "positions_gained_race": positions_gained,
                "q2_reached": quali_pos <= 15,
                "q3_reached": quali_pos <= 10,
            })

    return results


async def seed_constructors(db: Session) -> dict[str, int]:
    """Seed/update constructors for 2026 (Sauber→Audi rename + Cadillac). Returns constructorId→DB id."""
    # Rename Sauber → Audi if old record exists
    sauber = db.query(Constructor).filter_by(code="SAUBER").first()
    if sauber:
        sauber.name = "Audi"
        sauber.code = "AUDI"
        sauber.price = CONSTRUCTOR_PRICES["audi"]
        sauber.color_hex = CONSTRUCTOR_COLORS.get("audi", "#52E252")
        db.flush()
        logger.info("  Renamed Sauber → Audi")

    code_map: dict[str, int] = {}
    for c in FALLBACK_CONSTRUCTORS:
        cid = c.get("constructorId", "")
        name = c.get("name", cid)
        code = cid.upper()[:10]
        price = CONSTRUCTOR_PRICES.get(cid, CONSTRUCTOR_PRICES["default"])
        color = CONSTRUCTOR_COLORS.get(cid, "#888888")

        existing = db.query(Constructor).filter_by(code=code).first()
        if not existing:
            constructor = Constructor(name=name, code=code, price=price, color_hex=color)
            db.add(constructor)
            db.flush()
            code_map[cid] = constructor.id
            logger.info("  New constructor: %s ($%.1fM)", name, price / 1e6)
        else:
            existing.price = price
            existing.color_hex = color
            code_map[cid] = existing.id

    db.commit()
    return code_map


async def seed_drivers(db: Session, constructor_id_map: dict[str, int]) -> dict[str, int]:
    """Seed/update drivers for 2026 roster. Returns driver code → DB id mapping."""
    code_map: dict[str, int] = {}
    for d in FALLBACK_DRIVERS:
        driver_id = d.get("driverId", "")
        code = d.get("code", driver_id[:3].upper())
        name = f"{d.get('givenName', '')} {d.get('familyName', '')}".strip()
        nationality = d.get("nationality", "")
        price = DRIVER_PRICES.get(driver_id, DRIVER_PRICES["default"])

        constructor_id_str = d.get("constructorId", "")
        team_id = constructor_id_map.get(constructor_id_str)
        if not team_id:
            raise ValueError(
                f"{code} is on the roster for '{constructor_id_str}', which is not in "
                f"FALLBACK_CONSTRUCTORS"
            )

        existing = db.query(Driver).filter_by(code=code).first()
        if not existing:
            driver = Driver(
                name=name, code=code, team_id=team_id,
                price=price, nationality=nationality,
            )
            db.add(driver)
            db.flush()
            code_map[code] = driver.id
            logger.info("  New driver: %s [%s] ($%.1fM)", name, code, price / 1e6)
        else:
            existing.price = price
            existing.team_id = team_id
            existing.name = name
            code_map[code] = existing.id
            logger.info("  Updated: %s [%s] ($%.1fM)", name, code, price / 1e6)

    # Mark 2025-only drivers as retired (price=0 preserves historical data)
    for retired_code in DRIVERS_2025_ONLY:
        retired = db.query(Driver).filter_by(code=retired_code).first()
        if retired:
            retired.price = 0.0
            code_map[retired_code] = retired.id  # still needed for 2025 results lookup
            logger.info("  Marked %s as 2025-only (price=0)", retired_code)

    # Anyone no longer on the roster (retired, or a one-off stand-in) is not selectable.
    on_roster = {d["code"] for d in FALLBACK_DRIVERS}
    for gone in db.query(Driver).filter(Driver.code.notin_(on_roster), Driver.price > 0).all():
        gone.price = 0.0
        logger.info("  %s is not on the roster (price=0)", gone.code)

    for code in UNAVAILABLE_2026:
        unavailable = db.query(Driver).filter_by(code=code).first()
        if unavailable:
            unavailable.price = 0.0
            logger.info("  Marked %s as unavailable (price=0)", code)

    db.commit()
    return code_map


async def seed_races(db: Session, calendar: list[dict], season_year: int) -> dict[int, int]:
    """Seed race calendar for a given season. Returns round_number → DB id mapping.

    Rows are matched by race name (then date), never by round number, so a
    changed calendar cannot move one race's results onto another. Rows for races
    not in the calendar are removed (cancellations) unless they hold results.
    """
    sprint_set = SPRINT_RACES_BY_SEASON.get(season_year, set())
    circuit_type_map = CIRCUIT_TYPES_BY_SEASON.get(season_year, {})
    canonical_names = {r.get("raceName", "") for r in calendar}
    canonical_dates = {r.get("date", "") for r in calendar}

    # Delete any races in this season that are no longer in the authoritative calendar
    stale = (
        db.query(Race)
        .filter(Race.season == season_year)
        .filter(Race.name.notin_(canonical_names), Race.date.notin_(canonical_dates))
        .all()
    )
    for s in stale:
        if db.query(RaceResult.id).filter(RaceResult.race_id == s.id).first():
            logger.warning("  R%d [%d] %s is not in the calendar but has results — kept",
                           s.round_number, season_year, s.name)
            continue
        logger.info("  Removing cancelled/stale race R%d [%d]: %s", s.round_number, season_year, s.name)
        db.delete(s)
    db.flush()

    round_map: dict[int, int] = {}
    for race in calendar:
        round_num = int(race.get("round", 0))
        name = race.get("raceName", "")
        circuit_info = race.get("Circuit", {})
        circuit = circuit_info.get("circuitName", "")
        country = circuit_info.get("Location", {}).get("country", "") or race.get("country", "")
        date = race.get("date", f"{season_year}-01-01")
        circuit_type = circuit_type_map.get(name, "balanced")
        session_type = "sprint_race" if name in sprint_set else "race"

        existing = db.query(Race).filter_by(name=name, season=season_year).first()
        if not existing:
            existing = db.query(Race).filter_by(date=date, season=season_year).first()

        if not existing:
            r = Race(
                name=name, circuit=circuit, country=country, date=date,
                session_type=session_type, round_number=round_num, season=season_year,
                circuit_type=circuit_type,
            )
            db.add(r)
            db.flush()
            round_map[round_num] = r.id
            logger.info("  Race %d [%d]: %s (%s)", round_num, season_year, name, circuit_type)
        else:
            # Update all fields to correct any stale values (including renumbering)
            existing.date = date
            existing.session_type = session_type
            existing.name = name
            existing.round_number = round_num
            existing.circuit_type = circuit_type
            round_map[round_num] = existing.id
            logger.info("  Updated race %d [%d]: %s -> %s", round_num, season_year, name, date)

    db.commit()
    return round_map


def seed_results(
    db: Session,
    race_round_map: dict[int, int],
    driver_code_map: dict[str, int],
    constructor_id_map: dict[str, int],
) -> int:
    """Seed 2025 race results and compute fantasy points from generated data."""
    generated = generate_2025_season_results()
    inserted = 0

    for res in generated:
        round_num = res["race_round"]
        race_id = race_round_map.get(round_num)
        driver_code = res["driver_id_code"]
        driver_id = driver_code_map.get(driver_code)

        if not race_id or not driver_id:
            logger.debug("  Skipping %s round %d: no race/driver id", driver_code, round_num)
            continue

        # Use 2025 team membership, not current 2026 assignment (handles LAW/TSU swap)
        constructor_key_2025 = get_2025_constructor(driver_code, round_num)
        constructor_id = constructor_id_map.get(constructor_key_2025)
        if not constructor_id:
            logger.warning("  No constructor for %s (%s)", driver_code, constructor_key_2025)
            continue

        existing_result = db.query(RaceResult).filter_by(
            race_id=race_id, driver_id=driver_id
        ).first()
        if existing_result:
            continue

        result = RaceResult(
            race_id=race_id,
            driver_id=driver_id,
            constructor_id=constructor_id,
            qualifying_pos=res["qualifying_pos"],
            race_pos=res["race_pos"],
            sprint_pos=res.get("sprint_pos"),
            dnf=res["dnf"],
            dsq=False,
            fastest_lap=res["fastest_lap"],
            driver_of_day=res.get("driver_of_day", False),
            positions_gained_quali=0,
            positions_gained_race=res["positions_gained_race"],
            overtakes=res["overtakes"],
            q2_reached=res["q2_reached"],
            q3_reached=res["q3_reached"],
        )
        db.add(result)
        db.flush()

        # Compute fantasy points
        q_pts = qualifying_position_points(res["qualifying_pos"], False)
        q_bonus = qualifying_bonus_points(0, 0)
        r_pts = race_position_points(res["race_pos"], res["dnf"], False)
        r_bonus = race_bonus_points(
            res["positions_gained_race"],
            res["overtakes"],
            res["fastest_lap"],
            res.get("driver_of_day", False),
        )

        # Sprint points for sprint weekends
        s_pts = 0.0
        if res.get("sprint_pos") is not None or res.get("sprint_dnf"):
            s_pts = float(sprint_position_points(res.get("sprint_pos"), res.get("sprint_dnf", False)))
            s_pts += float(sprint_bonus_points(0, 0))

        total = q_pts + q_bonus + r_pts + r_bonus + s_pts

        existing_fp = db.query(FantasyPoints).filter_by(
            race_id=race_id, driver_id=driver_id
        ).first()
        if not existing_fp:
            fp = FantasyPoints(
                race_id=race_id,
                driver_id=driver_id,
                qualifying_pts=float(q_pts + q_bonus),
                sprint_pts=float(s_pts),
                race_pts=float(r_pts + r_bonus),
                total_pts=float(total),
                xp_score=0.0,
            )
            db.add(fp)
            inserted += 1

    db.commit()
    return inserted


# Driver codes on the roster (excludes those who only raced in 2025).
ACTIVE_ROSTER_CODES = [d["code"] for d in FALLBACK_DRIVERS if d["code"] not in DRIVERS_2025_ONLY]


def _classify_finish(position_text: str) -> tuple[int | None, bool, bool]:
    """Map an Ergast positionText to (race_pos, dnf, dsq).

    Digit → classified finisher at that position. 'D' → disqualified.
    Anything else ('R', 'W', 'E', 'N', 'F') → did-not-finish / did-not-start.
    """
    if position_text and position_text.isdigit():
        return int(position_text), False, False
    if position_text == "D":
        return None, False, True
    return None, True, False


def _generate_round(round_num: int, is_sprint: bool) -> list[dict]:
    """Deterministic placeholder for a round whose results could not be fetched.

    Produces a plausible classified order for the roster using a per-round
    seeded RNG. Rows built from this are flagged data_source='generated' so they
    can be replaced once real results are available. Only seeding uses it.
    """
    rng = random.Random(round_num)
    codes = list(ACTIVE_ROSTER_CODES)
    quali_order = rng.sample(codes, len(codes))
    race_order = rng.sample(codes, len(codes))
    sprint_order = rng.sample(codes, len(codes)) if is_sprint else None
    fl_winner = rng.choice(race_order[:6])

    rows = []
    for code in codes:
        quali_pos = quali_order.index(code) + 1
        race_pos = race_order.index(code) + 1
        positions_gained = quali_pos - race_pos
        rows.append({
            "code": code,
            "constructor_cid": None,  # resolved from current roster below
            "quali_pos": quali_pos,
            "q2_reached": quali_pos <= 15,
            "q3_reached": quali_pos <= 10,
            "race_pos": race_pos,
            "dnf": False,
            "dsq": False,
            "grid": quali_pos,
            "positions_gained_race": positions_gained,
            "overtakes": max(0, positions_gained // 2) if positions_gained > 0 else 0,
            "fastest_lap": code == fl_winner,
            "sprint_pos": (sprint_order.index(code) + 1) if sprint_order else None,
            "sprint_dnf": False,
            "data_source": "generated",
        })
    return rows


async def _fetch_round(
    season: int,
    round_num: int,
    *,
    is_sprint: bool,
    expected_date: str | None = None,
    strict: bool = False,
) -> list[dict]:
    """Fetch and normalise one round from Jolpica.

    Args:
        season: Season year.
        round_num: Jolpica round number.
        is_sprint: Whether the weekend has a sprint.
        expected_date: Date of the race the caller means. A mismatch with the
            race Jolpica returns for this round raises ValueError.
        strict: Used by the sync. Never invent data: if Jolpica is missing
            race, qualifying or (on a sprint weekend) sprint results, return []
            or raise instead of generating a placeholder or storing partial data.

    Returns:
        List of per-driver dicts (same shape as _generate_round). Unless
        strict, falls back to deterministic generation if the API returns nothing.

    Raises:
        ValueError: also if a classified driver has no three-letter code.
    """
    race = await get_race(season, round_num)
    results = race.get("Results", [])
    if not results:
        if strict:
            return []
        logger.warning("  R%d %d: no race results from API — using generated fallback", round_num, season)
        return _generate_round(round_num, is_sprint)
    if expected_date and race.get("date") != expected_date:
        raise ValueError(
            f"Jolpica R{round_num} is '{race.get('raceName')}' on {race.get('date')}, "
            f"expected the race on {expected_date}"
        )

    quali = await get_qualifying_results(season, round_num)
    if strict and not quali:
        raise ValueError("no qualifying results from Jolpica")
    quali_map: dict[str, dict] = {}
    for q in quali:
        code = q.get("Driver", {}).get("code", "")
        if code:
            quali_map[code] = {
                "pos": int(q["position"]) if q.get("position") else None,
                "q2": bool(q.get("Q2")),
                "q3": bool(q.get("Q3")),
            }

    sprint_map: dict[str, dict] = {}
    if is_sprint:
        sprint = await get_sprint_results(season, round_num)
        if strict and not sprint:
            raise ValueError("no sprint results from Jolpica on a sprint weekend")
        for s in sprint:
            code = s.get("Driver", {}).get("code", "")
            if code:
                s_pos, s_dnf, _ = _classify_finish(s.get("positionText", ""))
                sprint_map[code] = {"pos": s_pos, "dnf": s_dnf}

    rows = []
    for r in results:
        code = r.get("Driver", {}).get("code", "")
        if not code:
            who = r.get("Driver", {}).get("driverId", "unknown")
            raise ValueError(f"Jolpica has no three-letter code for driver '{who}'")
        race_pos, dnf, dsq = _classify_finish(r.get("positionText", ""))
        grid = int(r.get("grid", 0) or 0)
        grid_eff = grid if grid > 0 else 20  # pit-lane start treated as back of grid
        positions_gained = (grid_eff - race_pos) if race_pos is not None else 0
        q = quali_map.get(code)
        quali_pos = q["pos"] if q else None
        sp = sprint_map.get(code)
        rows.append({
            "code": code,
            "driver_name": f"{r['Driver'].get('givenName', '')} {r['Driver'].get('familyName', '')}".strip(),
            "nationality": r["Driver"].get("nationality", ""),
            "constructor_cid": r.get("Constructor", {}).get("constructorId"),
            "quali_pos": quali_pos,
            "q2_reached": q["q2"] if q else (quali_pos is not None and quali_pos <= 15),
            "q3_reached": q["q3"] if q else (quali_pos is not None and quali_pos <= 10),
            "race_pos": race_pos,
            "dnf": dnf,
            "dsq": dsq,
            "grid": grid_eff,
            "positions_gained_race": positions_gained,
            "overtakes": max(0, positions_gained // 2) if positions_gained > 0 else 0,
            "fastest_lap": r.get("FastestLap", {}).get("rank") == "1",
            "sprint_pos": sp["pos"] if sp else None,
            "sprint_dnf": sp["dnf"] if sp else False,
            "data_source": "jolpica",
        })
    return rows


# RaceResult fields sourced directly from Jolpica/generation — compared against
# a fresh fetch to detect a post-race amendment (steward penalty, DSQ overturned
# on appeal, reinstated position, etc.) to an already-real result.
_RESULT_FIELDS = (
    "qualifying_pos", "race_pos", "sprint_pos", "grid_pos", "dnf", "dsq",
    "fastest_lap", "positions_gained_race", "overtakes", "q2_reached", "q3_reached",
)


def _result_changed(existing: RaceResult, res: dict, constructor_id: int) -> bool:
    """True if a fresh fetch's values or team differ from what's already stored."""
    if existing.constructor_id != constructor_id:
        return True
    fresh = {
        "qualifying_pos": res["quali_pos"], "race_pos": res["race_pos"],
        "sprint_pos": res["sprint_pos"], "grid_pos": res["grid"],
        "dnf": res["dnf"], "dsq": res["dsq"], "fastest_lap": res["fastest_lap"],
        "positions_gained_race": res["positions_gained_race"], "overtakes": res["overtakes"],
        "q2_reached": res["q2_reached"], "q3_reached": res["q3_reached"],
    }
    return any(getattr(existing, f) != fresh[f] for f in _RESULT_FIELDS)


def _unknown_team_message(db: Session, driver_code: str, cid: str) -> str:
    """Say which team is missing and give the exact commands that add it."""
    code = cid.upper()[:10]
    path = db.get_bind().url.database
    return (
        f"Jolpica has {driver_code} driving for '{cid}', which is not in the constructors "
        f"table. Nothing was stored for this round.\n"
        f"  If an existing team has a new id, give its row the new code "
        f"(list the rows: sqlite3 {path} 'SELECT id, code, name FROM constructors'):\n"
        f"    sqlite3 {path} \"UPDATE constructors SET code='{code}' WHERE id=ROW_ID;\"\n"
        f"  If it is a new team, add it with its price in dollars:\n"
        f"    sqlite3 {path} \"INSERT INTO constructors (name, code, color_hex, price) "
        f"VALUES ('TEAM NAME', '{code}', '#888888', PRICE);\"\n"
        f"  Then run: {SYNC_COMMAND}"
    )


def _team_for(db: Session, res: dict) -> int | None:
    """
    The constructor a result was scored for: the one Jolpica names for that round.

    Returns None for a generated placeholder, which names none.

    Raises:
        ValueError: if a real result names no team, or one we do not have.
    """
    cid = res.get("constructor_cid")
    if not cid:
        if res["data_source"] in REAL_DATA_SOURCES:
            raise ValueError(f"Jolpica names no constructor for {res['code']}")
        return None
    team = db.query(Constructor).filter_by(code=cid.upper()[:10]).first()
    if not team:
        raise ValueError(_unknown_team_message(db, res["code"], cid))
    return team.id


def _create_driver(db: Session, res: dict, constructor_id: int) -> int:
    """
    Add a driver Jolpica has results for but the drivers table does not.

    Stored at price 0, so their results count (including in constructor figures)
    without them appearing in the optimizer or driver cards.
    """
    driver = Driver(
        name=res.get("driver_name") or res["code"], code=res["code"], team_id=constructor_id,
        price=0.0, nationality=res.get("nationality", ""),
    )
    db.add(driver)
    db.flush()
    logger.warning("  Added new driver %s [%s] at price 0", driver.name, driver.code)
    return driver.id


def update_current_teams(db: Session, season: int) -> list[str]:
    """
    Set each driver's team to the one they raced for in their latest round.

    Uses real results of `season` only, so a mid-season swap moves the driver's
    card with them. Does nothing if the roster loaded is for a later season, whose
    teams old results must not undo. Does NOT commit. Returns each change.
    """
    if season < ROSTER_SEASON:
        return []
    rows = (
        db.query(RaceResult.driver_id, RaceResult.constructor_id)
        .join(Race, Race.id == RaceResult.race_id)
        .filter(Race.season == season, RaceResult.data_source.in_(REAL_DATA_SOURCES))
        .order_by(Race.date)
        .all()
    )
    changes = []
    for driver_id, constructor_id in dict(rows).items():  # the latest race wins
        driver = db.get(Driver, driver_id)
        if driver.team_id != constructor_id:
            old, new = db.get(Constructor, driver.team_id), db.get(Constructor, constructor_id)
            changes.append(f"{driver.code}: {old.name if old else '?'} -> {new.name}")
            driver.team_id = constructor_id
    db.flush()
    return changes


def _find_result(db: Session, race_id: int, driver_id: int) -> RaceResult | None:
    """The stored result for one driver in one race, if any."""
    return db.query(RaceResult).filter_by(race_id=race_id, driver_id=driver_id).first()


def store_round(
    db: Session,
    race_id: int,
    rows: list[dict],
    driver_code_map: dict[str, int],
) -> int:
    """Store one round's normalised result rows as RaceResult + FantasyPoints.

    Shared by the initial seed (`seed_round_results`) and the post-race sync
    (`backend/scripts/sync_results.py`) so both use the exact same scoring
    pipeline. A pre-existing 'generated' placeholder (seeded before the round
    actually happened) is always replaced with real data. A pre-existing REAL
    result is replaced too, but only if the fresh fetch's values actually
    differ — this catches a post-race FIA amendment (steward penalty, a DSQ
    overturned on appeal, a reinstated position) landing after the round was
    first synced. Otherwise (real + unchanged) it's a no-op skip. A real result
    is never replaced by a generated placeholder.
    When `rows` are real, any 'generated' row for a driver who is not in them
    (they did not take part) is deleted along with its FantasyPoints.
    Each result is stored against the team Jolpica names for that round. A driver
    missing from `driver_code_map` is added at price 0 (and to the map). No row is
    ever skipped: an unknown team raises ValueError, and the caller must roll back.
    If another process stores the same driver and race first, the unique index on
    race_results turns this write into an update of that row.
    Does NOT commit; the caller commits. Returns the number of FantasyPoints
    rows inserted, amended or removed.
    """
    inserted = 0
    for res in rows:
        constructor_id = _team_for(db, res)
        driver_id = driver_code_map.get(res["code"])
        if not driver_id:
            if constructor_id is None:
                raise ValueError(f"Generated results name an unknown driver: {res['code']}")
            driver_id = _create_driver(db, res, constructor_id)
            driver_code_map[res["code"]] = driver_id
        if constructor_id is None:  # placeholder: the driver's roster team
            constructor_id = db.get(Driver, driver_id).team_id

        is_real = res["data_source"] in REAL_DATA_SOURCES
        existing = _find_result(db, race_id, driver_id)
        if existing and existing.data_source in REAL_DATA_SOURCES and (
            not is_real  # never replace real with a placeholder
            or not _result_changed(existing, res, constructor_id)
        ):
            continue

        values = {
            "constructor_id": constructor_id,
            "qualifying_pos": res["quali_pos"],
            "race_pos": res["race_pos"],
            "sprint_pos": res["sprint_pos"],
            "grid_pos": res["grid"],
            "dnf": res["dnf"],
            "dsq": res["dsq"],
            "fastest_lap": res["fastest_lap"],
            "driver_of_day": False,  # not exposed by Ergast/Jolpica
            "positions_gained_quali": 0,
            "positions_gained_race": res["positions_gained_race"],
            "overtakes": res["overtakes"],
            "q2_reached": res["q2_reached"],
            "q3_reached": res["q3_reached"],
            "data_source": res["data_source"],
        }
        if existing:
            for column, value in values.items():
                setattr(existing, column, value)
            db.flush()
        else:
            # Upsert: a concurrent run may have inserted this row since the lookup.
            statement = sqlite_insert(RaceResult).values(
                race_id=race_id, driver_id=driver_id, **values,
            ).on_conflict_do_update(
                set_=values,
                where=None if is_real else RaceResult.data_source.notin_(REAL_DATA_SOURCES),
            )
            if not db.execute(statement).rowcount:
                continue

        # Fantasy points via the scoring engine (same path as 2025 seeding).
        q_pts = qualifying_position_points(res["quali_pos"], res["dsq"])
        q_bonus = qualifying_bonus_points(0, 0)
        r_pts = race_position_points(res["race_pos"], res["dnf"], res["dsq"])
        r_bonus = race_bonus_points(
            res["positions_gained_race"], res["overtakes"], res["fastest_lap"], False,
        )
        s_pts = 0.0
        if res["sprint_pos"] is not None or res["sprint_dnf"]:
            s_pts = float(sprint_position_points(res["sprint_pos"], res["sprint_dnf"]))
            s_pts += float(sprint_bonus_points(0, 0))
        total = q_pts + q_bonus + r_pts + r_bonus + s_pts

        # Replace, never keep: stored points may predate this result.
        db.query(FantasyPoints).filter_by(race_id=race_id, driver_id=driver_id).delete()
        db.add(FantasyPoints(
            race_id=race_id,
            driver_id=driver_id,
            qualifying_pts=float(q_pts + q_bonus),
            sprint_pts=float(s_pts),
            race_pts=float(r_pts + r_bonus),
            total_pts=float(total),
            xp_score=0.0,
        ))
        db.flush()
        inserted += 1

    if rows and all(r["data_source"] in REAL_DATA_SOURCES for r in rows):
        entered = {driver_code_map.get(r["code"]) for r in rows}
        placeholders = (
            db.query(RaceResult)
            .filter(RaceResult.race_id == race_id, RaceResult.data_source == "generated")
            .all()
        )
        for row in placeholders:
            if row.driver_id not in entered:
                db.query(FantasyPoints).filter_by(race_id=race_id, driver_id=row.driver_id).delete()
                db.delete(row)
                inserted += 1
        db.flush()

    return inserted


async def seed_round_results(
    db: Session,
    season: int,
    race_round_map: dict[int, int],
    driver_code_map: dict[str, int],
) -> int:
    """Fetch the completed rounds of `season`, compute fantasy points, store them.

    Pulls qualifying + race (+ sprint on sprint weekends) from Jolpica, runs each
    driver through the scoring engine, and writes RaceResult + FantasyPoints rows
    tagged with their data source. Idempotent. If Jolpica cannot be reached,
    nothing is stored; the post-race sync fetches the rounds later.
    """
    try:
        completed = await get_latest_completed_round(season)
    except JolpicaUnavailable as exc:
        logger.warning("  %s — no %d results seeded; the sync will fetch them", exc, season)
        return 0

    inserted = 0
    for round_num in range(1, completed + 1):
        race_id = race_round_map.get(round_num)
        if not race_id:
            logger.warning("  R%d %d: not in the fallback calendar — the sync will add it", round_num, season)
            continue
        race = db.get(Race, race_id)
        rows = await _fetch_round(
            season, round_num, is_sprint=race.session_type == "sprint_race", expected_date=race.date,
        )
        inserted += store_round(db, race_id, rows, driver_code_map)
        db.commit()
        src = rows[0]["data_source"] if rows else "n/a"
        logger.info("  R%d %d (%s): %d drivers [%s]", round_num, season, race.name, len(rows), src)

    return inserted


def compute_xp_scores(db: Session):
    """Compute and store xP scores for all drivers based on their recent fantasy points."""
    drivers = db.query(Driver).filter(Driver.price > 0).all()
    for driver in drivers:
        fp_rows = driver_points(db, driver.id).all()
        recent_pts = [row.total_pts for row in fp_rows[-3:]]
        xp = calculate_xp(recent_pts, driver.code, "balanced")
        if fp_rows:
            fp_rows[-1].xp_score = xp
    db.commit()
    logger.info("  Computed xP scores for %d drivers", len(drivers))


def seed_circuit_profiles(db: Session) -> int:
    """
    Compute and store DriverCircuitProfile rows from all seeded race data.

    For each driver × circuit_type combination, calculates the average fantasy
    points across every seeded race of that type (2025 history + completed 2026
    rounds). Idempotent — deletes and rebuilds all rows on each run.
    """
    # Clear existing profiles to ensure idempotency
    db.query(DriverCircuitProfile).delete()
    db.commit()

    # Aggregate across all seeded seasons (2025 history + completed 2026 rounds)
    # so circuit-fit reflects every race a driver has on record.
    all_races = db.query(Race).all()
    race_by_id = {r.id: r for r in all_races}

    # Build: driver_id -> circuit_type -> [total_pts]
    from collections import defaultdict
    data: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))

    fp_rows = db.query(FantasyPoints).filter(
        FantasyPoints.race_id.in_(list(race_by_id.keys()))
    ).all()

    for fp in fp_rows:
        race = race_by_id.get(fp.race_id)
        if race:
            data[fp.driver_id][race.circuit_type].append(fp.total_pts)

    inserted = 0
    for driver_id, ct_map in data.items():
        for circuit_type, pts_list in ct_map.items():
            avg = sum(pts_list) / len(pts_list)
            profile = DriverCircuitProfile(
                driver_id=driver_id,
                circuit_type=circuit_type,
                avg_points=round(avg, 2),
                races_counted=len(pts_list),
            )
            db.add(profile)
            inserted += 1

    db.commit()
    return inserted


async def main(roster_only: bool = False):
    logger.info("=" * 60)
    logger.info("F1 Points Engine — Database Seed")
    logger.info("=" * 60)

    logger.info("\nInitialising database tables...")
    init_db()

    db: Session = SessionLocal()
    try:
        logger.info("\nSeeding constructors...")
        constructor_id_map = await seed_constructors(db)
        logger.info("  %d constructors seeded", len(constructor_id_map))

        logger.info("\nSeeding drivers...")
        driver_code_map = await seed_drivers(db, constructor_id_map)
        logger.info("  %d drivers seeded/updated", len(driver_code_map))

        if roster_only:
            logger.info("\nRoster only: calendars and results left as they are.")
            return

        logger.info("\nSeeding 2025 race calendar (24 rounds)...")
        race_round_map_2025 = await seed_races(db, FALLBACK_CALENDAR, 2025)
        logger.info("  %d races seeded for 2025", len(race_round_map_2025))

        # The calendar's own season, which a newer roster does not change.
        calendar_season = int(FALLBACK_CALENDAR_2026[0]["season"])
        logger.info("\nSeeding %d race calendar...", calendar_season)
        race_round_map = await seed_races(db, FALLBACK_CALENDAR_2026, calendar_season)
        logger.info("  %d races seeded for %d", len(race_round_map), calendar_season)

        logger.info("\nGenerating 2025 season results (24 rounds × 20 drivers)...")
        n_inserted = seed_results(db, race_round_map_2025, driver_code_map, constructor_id_map)
        logger.info("  %d fantasy point records inserted", n_inserted)

        logger.info("\nSeeding real %d results from Jolpica...", calendar_season)
        n_real = await seed_round_results(db, calendar_season, race_round_map, driver_code_map)
        logger.info("  %d %d fantasy point records inserted", n_real, calendar_season)
        if calendar_season == current_season(db):
            update_current_teams(db, calendar_season)
            db.commit()

        logger.info("\nComputing xP scores from recent history...")
        compute_xp_scores(db)

        logger.info("\nBuilding circuit profiles (driver avg pts per circuit type)...")
        n_profiles = seed_circuit_profiles(db)
        logger.info("  %d driver × circuit-type profiles seeded", n_profiles)

        logger.info("\n" + "=" * 60)
        logger.info("Seed complete! App is ready to use.")
        logger.info("  Start backend: uvicorn backend.main:app --reload --port 8000")
        logger.info("  API docs:      http://localhost:8000/docs")
        logger.info("=" * 60)

    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed the F1 Points Engine database.")
    parser.add_argument("--roster-only", action="store_true",
                        help="Only update teams, drivers and prices (a new season's data).")
    asyncio.run(main(roster_only=parser.parse_args().roster_only))
