"""
Tests for season rollover, pre-season syncs, team changes and constructor line-ups.

Reuses the in-memory sync database and Jolpica mocks from test_sync: 2026 holds
Australia (already synced), China and Japan; "today" is passed in explicitly.
"""

import asyncio
import re
from datetime import date

import pytest
from sqlalchemy import text

from backend import seed
from backend.api.routes import drivers as driver_routes
from backend.api.routes import seasons as season_routes
from backend.api.routes import sync as sync_routes
from backend.data import ergast_client
from backend.data.models import (
    Constructor, Driver, FantasyPoints, Race, RaceResult, SyncLog,
)
from backend.data.queries import constructor_lineup, current_season
from backend.scripts import check_sync_drift, sync_results
from backend.tests.test_sync import (  # noqa: F401 — `db` is a fixture
    CALENDAR, _add_result, _patch_jolpica, _r1_unchanged_row, _row, db,
)

RED_BULL, MCLAREN = 1, 2
CALENDAR_2027 = [("Australian Grand Prix", "2027-03-07"), ("New City Grand Prix", "2027-03-14")]
IN_SEASON = date(2026, 4, 1)       # three days after the last 2026 race
OFF_SEASON = date(2026, 5, 15)     # 47 days after it
BEFORE_2027 = date(2027, 2, 1)
AFTER_2027_R1 = date(2027, 3, 9)


def _sync(db, **kwargs):
    return asyncio.run(sync_results.run_sync(db, **kwargs))


def _run_main(db, monkeypatch, module, *args, today=BEFORE_2027):
    """Run a script's main() against the test DB on `today`; returns its exit code."""
    class FixedDate(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(sync_results, "date", FixedDate)
    monkeypatch.setattr(check_sync_drift, "date", FixedDate)
    monkeypatch.setattr(module, "SessionLocal", lambda: db)
    monkeypatch.setattr(module, "init_db", lambda: None)
    monkeypatch.setattr("sys.argv", [module.__name__, *args])
    return module.main()


def _season_rows(db, season):
    return [(r.round_number, r.name) for r in
            db.query(Race).filter_by(season=season).order_by(Race.round_number)]


def _team_of(db, season, code):
    """constructor_id stored for each round of `season` a driver has a result in."""
    return {
        rnd: cid for rnd, cid in db.query(Race.round_number, RaceResult.constructor_id)
        .join(RaceResult, RaceResult.race_id == Race.id)
        .join(Driver, Driver.id == RaceResult.driver_id)
        .filter(Race.season == season, Driver.code == code)
    }


def _move_to_2027(db, monkeypatch, latest_2027=0, rows_2027=None, today=BEFORE_2027):
    """Run the rollover, with `latest_2027` rounds of 2027 completed."""
    _patch_jolpica(
        monkeypatch, current=2027, next_calendar=CALENDAR_2027,
        latest_round={2026: 1, 2027: latest_2027},
        round_rows={2026: {1: [_r1_unchanged_row()]}, 2027: rows_2027 or {}},
    )
    return _sync(db, today=today)


# ── Jolpica client ───────────────────────────────────────────────────────────

class TestUnreachableIsNotEmpty:
    CALLS = [
        (ergast_client.get_race_calendar, (2027,),
         {"MRData": {"RaceTable": {"Races": []}}}, []),
        (ergast_client.get_latest_completed_round, (2027,),
         {"MRData": {"StandingsTable": {"round": None, "StandingsLists": []}}}, 0),
    ]

    @pytest.mark.parametrize("call,args,reply,expected", CALLS)
    def test_empty_reply_is_an_answer_and_no_reply_raises(
        self, monkeypatch, call, args, reply, expected,
    ):
        async def answer(path, params=None):
            return reply

        async def silence(path, params=None):
            return None

        monkeypatch.setattr(ergast_client, "_get", answer)
        assert asyncio.run(call(*args)) == expected
        monkeypatch.setattr(ergast_client, "_get", silence)
        with pytest.raises(ergast_client.JolpicaUnavailable):
            asyncio.run(call(*args))

    def test_current_season_raises_when_unreachable(self, monkeypatch):
        async def silence(path, params=None):
            return None
        monkeypatch.setattr(ergast_client, "_get", silence)
        with pytest.raises(ergast_client.JolpicaUnavailable):
            asyncio.run(ergast_client.get_current_season())


# ── Before round 1 ───────────────────────────────────────────────────────────

class TestPreRoundOne:
    def test_calendar_ready_with_no_completed_rounds_succeeds(self, db, monkeypatch, capsys):
        _move_to_2027(db, monkeypatch)
        capsys.readouterr()

        assert _run_main(db, monkeypatch, sync_results) == 0

        out = capsys.readouterr().out
        assert "season 2027" in out and "Calendar ready, no completed rounds." in out
        assert db.query(SyncLog).one().success is True

    def test_calendar_is_refreshed_even_with_nothing_completed(self, db, monkeypatch):
        db.query(Race).filter_by(round_number=3).delete()
        db.commit()
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={1: [_r1_unchanged_row()]})
        _sync(db, today=IN_SEASON)
        assert [r for r, _ in _season_rows(db, 2026)] == [1, 2, 3]

    def test_no_results_long_after_the_first_race_is_a_failure(self, db, monkeypatch):
        _move_to_2027(db, monkeypatch)
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round=0, round_rows={})
        summary = _sync(db, today=date(2027, 3, 20))
        assert summary["success"] is False
        assert "first 2027 race was on 2027-03-07" in summary["errors"][0]

    def test_results_vanishing_mid_season_is_a_failure(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, latest_round=0, round_rows={})
        summary = _sync(db, today=IN_SEASON)
        assert summary["success"] is False
        assert "already stored" in summary["errors"][0]

    def test_unreachable_for_the_season_check_is_a_failure(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={1: [_r1_unchanged_row()]})

        async def unreachable():
            raise ergast_client.JolpicaUnavailable("No reply from Jolpica")
        monkeypatch.setattr(sync_results, "get_current_season", unreachable)

        summary = _sync(db, today=IN_SEASON)
        assert summary["success"] is False
        assert "could not check for a newer season" in summary["errors"][0]


# ── Season rollover ──────────────────────────────────────────────────────────

class TestSeasonRollover:
    def test_newer_season_moves_the_app_and_exits_1_once(self, db, monkeypatch, capsys):
        _patch_jolpica(
            monkeypatch, current=2027, next_calendar=CALENDAR_2027,
            latest_round={2026: 1, 2027: 0}, round_rows={2026: {1: [_r1_unchanged_row()]}},
        )

        assert current_season(db) == 2026
        assert _run_main(db, monkeypatch, sync_results) == 1
        out = capsys.readouterr().out
        assert "the 2026 season is over; moved to 2027" in out
        assert "still 2026's" in out
        assert current_season(db) == 2027
        assert _season_rows(db, 2027) == [(1, CALENDAR_2027[0][0]), (2, CALENDAR_2027[1][0])]
        assert [r for r, _ in _season_rows(db, 2026)] == [1, 2, 3]   # untouched
        assert db.query(SyncLog).one().success is False

        assert _run_main(db, monkeypatch, sync_results) == 0

    def test_circuit_type_carries_over_from_the_same_race(self, db, monkeypatch):
        _move_to_2027(db, monkeypatch)
        types = {r.name: r.circuit_type for r in db.query(Race).filter_by(season=2027)}
        assert types == {"Australian Grand Prix": "street", "New City Grand Prix": "balanced"}

    def test_finished_season_moves_once_the_next_calendar_is_published(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2026, next_calendar=CALENDAR_2027,
                       latest_round=1, round_rows={1: [_r1_unchanged_row()]})

        summary = _sync(db, today=OFF_SEASON)

        assert summary["season"] == 2027 and summary["success"] is False
        assert current_season(db) == 2027

    def test_running_season_does_not_move_for_a_published_calendar(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2026, next_calendar=CALENDAR_2027,
                       latest_round=1, round_rows={1: [_r1_unchanged_row()]})
        summary = _sync(db, today=IN_SEASON)
        assert summary["success"] is True
        assert current_season(db) == 2026

    def test_newer_season_without_a_calendar_fails_every_run(self, db, monkeypatch, capsys):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=(),
                       latest_round=1, round_rows={1: [_r1_unchanged_row()]})

        for _ in range(2):
            assert _run_main(db, monkeypatch, sync_results) == 1
            assert "could not be loaded" in capsys.readouterr().out
        assert current_season(db) == 2026

    def test_old_season_is_finished_before_moving(self, db, monkeypatch):
        _patch_jolpica(
            monkeypatch, current=2027, next_calendar=CALENDAR_2027,
            latest_round={2026: 2, 2027: 0},
            round_rows={2026: {1: [_r1_unchanged_row()],
                               2: [_row("NOR", "mclaren", 1, 1, 1)]}},
        )
        summary = _sync(db, today=BEFORE_2027)
        assert summary["previous"]["synced_rounds"] == [2]
        assert sync_results.rounds_touched(summary) == 1
        assert current_season(db) == 2027

    def test_unfinished_old_season_is_not_abandoned(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round=2, round_rows={1: [_r1_unchanged_row()]})  # R2 fetch fails

        summary = _sync(db, today=BEFORE_2027)

        assert current_season(db) == 2026
        assert any("Staying on 2026" in e for e in summary["errors"])

    def test_failed_recheck_is_reported_but_does_not_block_the_move(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round={2026: 1, 2027: 0}, round_rows={})  # R1 recheck fails

        summary = _sync(db, today=BEFORE_2027)

        assert current_season(db) == 2027
        assert summary["errors"][0].startswith("R1:")
        assert any("moved to 2027" in e for e in summary["errors"])

    def test_results_without_that_seasons_prices_keep_failing(self, db, monkeypatch):
        rows = {1: [_row("NOR", "mclaren", 1, 1, 1)]}
        _move_to_2027(db, monkeypatch, latest_2027=1, rows_2027=rows, today=AFTER_2027_R1)

        summary = _sync(db, today=AFTER_2027_R1)
        assert summary["success"] is False
        assert "prices are still 2026's" in summary["errors"][0]
        assert db.query(RaceResult).join(Race).filter(Race.season == 2027).count() == 1

        monkeypatch.setattr(sync_results, "ROSTER_SEASON", 2027)
        assert _sync(db, today=AFTER_2027_R1)["success"] is True

    def test_dry_run_writes_nothing(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round={2026: 1, 2027: 0}, round_rows={})
        summary = _sync(db, dry_run=True, today=BEFORE_2027)
        assert any("would move to 2027" in e for e in summary["errors"])
        assert current_season(db) == 2026

    def test_drift_check_raises_and_fixes_a_season_change(self, db, monkeypatch, capsys):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round={2026: 1, 2027: 0},
                       round_rows={2026: {1: [_r1_unchanged_row()]}})

        assert _run_main(db, monkeypatch, check_sync_drift) == 1
        assert "moved on to 2027" in capsys.readouterr().out
        assert current_season(db) == 2026                          # report only
        assert _run_main(db, monkeypatch, check_sync_drift, "--fix") == 1
        assert current_season(db) == 2027
        assert _run_main(db, monkeypatch, check_sync_drift, "--fix") == 0

    def test_status_and_season_endpoints_follow(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, current=2027, next_calendar=CALENDAR_2027,
                       latest_round={2026: 1, 2027: 0},
                       round_rows={2026: {1: [_r1_unchanged_row()]}})
        _run_main(db, monkeypatch, sync_results)

        status = asyncio.run(sync_routes.sync_status(db))["data"]
        assert (status["season"], status["status"]) == (2027, "sync_failing")
        assert asyncio.run(season_routes.get_seasons(db))["data"] == {
            "current": 2027, "seasons": [2026, 2027],
        }


# ── Team changes ─────────────────────────────────────────────────────────────

class TestMidSeasonSwap:
    def test_result_is_stored_against_that_rounds_team(self, db, monkeypatch):
        # NOR drives R2 for Red Bull, then R3 back at McLaren.
        _patch_jolpica(monkeypatch, latest_round=2, round_rows={
            1: [_r1_unchanged_row()],
            2: [_row("NOR", "red_bull", 1, 1, 1), _row("PIA", "mclaren", 2, 2, 2)],
        })
        summary = _sync(db, today=IN_SEASON)

        assert summary["errors"] == []
        assert _team_of(db, 2026, "NOR") == {2: RED_BULL}
        assert db.query(Driver).filter_by(code="NOR").one().team_id == RED_BULL
        assert summary["team_changes"] == ["NOR: McLaren -> Red Bull Racing"]

        _patch_jolpica(monkeypatch, latest_round=3, round_rows={
            1: [_r1_unchanged_row()],
            2: [_row("NOR", "red_bull", 1, 1, 1), _row("PIA", "mclaren", 2, 2, 2)],
            3: [_row("NOR", "mclaren", 1, 1, 1)],
        })
        _sync(db, today=IN_SEASON)

        assert _team_of(db, 2026, "NOR") == {2: RED_BULL, 3: MCLAREN}
        assert db.query(Driver).filter_by(code="NOR").one().team_id == MCLAREN

    def test_recheck_corrects_a_wrong_team_and_nothing_else(self, db, monkeypatch):
        stored = db.query(RaceResult).one()
        stored.constructor_id = MCLAREN   # what the old roster-team fallback wrote
        db.commit()
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={1: [_r1_unchanged_row()]})

        summary = _sync(db, today=IN_SEASON)

        assert summary["amended_rounds"] == [1]
        assert db.query(RaceResult).one().constructor_id == RED_BULL


class TestTeamChangeAcrossSeasons:
    def test_each_season_keeps_its_own_team(self, db, monkeypatch):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        db.query(RaceResult).filter_by(race_id=2).update({"constructor_id": MCLAREN})
        db.commit()
        _patch_jolpica(
            monkeypatch, current=2027, next_calendar=CALENDAR_2027,
            latest_round={2026: 2, 2027: 1},
            round_rows={
                2026: {1: [_r1_unchanged_row()], 2: [_row("NOR", "mclaren", 1, 1, 1)]},
                2027: {1: [_row("NOR", "red_bull", 1, 1, 1)]},
            },
        )

        _sync(db, today=AFTER_2027_R1)

        assert _team_of(db, 2026, "NOR") == {2: MCLAREN}
        assert _team_of(db, 2027, "NOR") == {1: RED_BULL}
        assert db.query(Driver).filter_by(code="NOR").one().team_id == RED_BULL


class TestUnknownTeamAndDriver:
    def test_new_driver_and_unknown_team_store_nothing_until_added(self, db, monkeypatch):
        rows = [_row("VER", "red_bull", 2, 2, 2), _row("NEW", "brand_new", 1, 1, 1)]
        _patch_jolpica(monkeypatch, latest_round=2,
                       round_rows={1: [_r1_unchanged_row()], 2: rows})

        summary = _sync(db, today=IN_SEASON)

        [message] = summary["errors"]
        assert "'brand_new'" in message and "Nothing was stored" in message
        assert db.query(RaceResult).filter_by(race_id=2).count() == 0
        assert db.query(FantasyPoints).filter_by(race_id=2).count() == 0
        assert db.query(Driver).filter_by(code="NEW").count() == 0

        # Running the command it prints (with a name and price) fixes it.
        sql = re.search(r'^    sqlite3 \S+ "(INSERT.*)"$', message, re.M).group(1)
        db.execute(text(sql.replace("TEAM NAME", "Brand New").replace("PRICE", "5000000")))
        db.commit()

        assert _sync(db, today=IN_SEASON)["errors"] == []
        new = db.query(Driver).filter_by(code="NEW").one()
        assert (new.price, new.constructor.name) == (0.0, "Brand New")
        assert db.query(RaceResult).filter_by(race_id=2).count() == 2


# ── Loading a new season's data ──────────────────────────────────────────────

class TestRosterLoad:
    def test_old_results_do_not_undo_a_newer_roster(self, db, monkeypatch):
        _drove(db, 2, 2, RED_BULL)   # NOR raced for Red Bull in 2026
        monkeypatch.setattr(seed, "ROSTER_SEASON", 2027)
        assert seed.update_current_teams(db, 2026) == []
        assert db.get(Driver, 2).team_id == MCLAREN

    def test_roster_only_unprices_leavers_and_adds_no_races(self, db, monkeypatch):
        db.add(Driver(id=9, name="Retired Racer", code="OLD", team_id=MCLAREN, price=5_000_000))
        db.commit()
        monkeypatch.setattr(seed, "SessionLocal", lambda: db)
        monkeypatch.setattr(seed, "init_db", lambda: None)

        asyncio.run(seed.main(roster_only=True))

        assert db.query(Driver).filter_by(code="OLD").one().price == 0
        assert db.query(Race).count() == 3
        assert db.query(RaceResult).count() == 1


# ── Constructor figures ──────────────────────────────────────────────────────

def _codes(db, constructor_id, season=2026):
    return [d.code for d in constructor_lineup(db, constructor_id, season)]


def _drove(db, race_id, driver_id, constructor_id):
    db.add(RaceResult(race_id=race_id, driver_id=driver_id, constructor_id=constructor_id,
                      qualifying_pos=driver_id, race_pos=driver_id, data_source="jolpica"))
    db.add(FantasyPoints(race_id=race_id, driver_id=driver_id, total_pts=10.0))
    db.commit()


class TestConstructorLineup:
    def test_counts_who_raced_latest_not_who_has_a_price(self, db):
        db.add(Driver(id=4, name="Stand In", code="STA", team_id=MCLAREN, price=0.0))
        db.commit()
        _drove(db, 2, 2, MCLAREN)   # NOR and PIA at R2 ...
        _drove(db, 2, 3, MCLAREN)
        _drove(db, 3, 2, MCLAREN)   # ... NOR and the stand-in at R3
        _drove(db, 3, 4, MCLAREN)

        assert _codes(db, MCLAREN) == ["NOR", "STA"]

    def test_before_racing_a_season_the_roster_is_used(self, db):
        _drove(db, 2, 2, MCLAREN)
        assert _codes(db, MCLAREN, season=2027) == ["NOR", "PIA"]

    def test_short_roster_falls_back_to_who_raced_last(self, db):
        db.add(Driver(id=4, name="Stand In", code="STA", team_id=MCLAREN, price=0.0))
        db.get(Driver, 3).price = 0.0   # PIA no longer selectable
        db.commit()
        _drove(db, 3, 2, MCLAREN)
        _drove(db, 3, 4, MCLAREN)

        assert _codes(db, MCLAREN, season=2027) == ["NOR", "STA"]


class TestTeammateStats:
    def test_uses_the_latest_season_both_have_raced(self, db):
        _drove(db, 3, 2, MCLAREN)
        _drove(db, 3, 3, MCLAREN)
        db.add(Race(id=20, name="Old Grand Prix", circuit="x", country="x",
                    date="2025-05-01", round_number=1, season=2025))
        db.commit()
        _drove(db, 20, 2, MCLAREN)
        _drove(db, 20, 3, RED_BULL)   # not teammates then

        stats = driver_routes._compute_teammate_stats(
            db.get(Driver, 2), db.get(Driver, 3), MCLAREN, db)

        assert (stats["season"], stats["h2h_qualifying_races"]) == (2026, 1)

    def test_driver_without_a_price_has_no_points_per_million(self, db):
        _drove(db, 3, 2, MCLAREN)
        _drove(db, 3, 3, MCLAREN)
        db.get(Driver, 3).price = 0.0
        db.commit()

        stats = driver_routes._compute_teammate_stats(
            db.get(Driver, 2), db.get(Driver, 3), MCLAREN, db)

        assert stats["driver_2"]["pts_per_million"] is None
