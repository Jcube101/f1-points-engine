"""Configuration constants for F1 Points Engine."""

F1_FANTASY_BASE_URL = "https://fantasy.formula1.com/feeds"

# The current season is not configured here: see backend.data.queries.current_season.

# How to run a sync by hand without overlapping the timers; quoted in error messages.
SYNC_COMMAND = (
    "flock -w 900 /run/lock/f1-points-engine-sync.lock "
    ".venv/bin/python backend/scripts/sync_results.py"
)

BUDGET_CAP = 100_000_000  # $100M

# Scoring tables
QUALIFYING_POINTS = {1: 10, 2: 9, 3: 8, 4: 7, 5: 6, 6: 5, 7: 4, 8: 3, 9: 2, 10: 1}
SPRINT_POINTS = {1: 8, 2: 7, 3: 6, 4: 5, 5: 4, 6: 3, 7: 2, 8: 1}
RACE_POINTS = {1: 25, 2: 18, 3: 15, 4: 12, 5: 10, 6: 8, 7: 6, 8: 4, 9: 2, 10: 1}
