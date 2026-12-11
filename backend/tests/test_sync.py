"""
Tests for the post-race sync logic (backend.scripts.sync_results.run_sync).

The Jolpica API is fully mocked: `get_current_season`,
`get_latest_completed_round` (how many rounds are done), `get_race_calendar` (the
schedule) and `_fetch_round` (per-round normalised rows) are monkeypatched,
so no network call is made. A self-contained in-memory DB is seeded with a
calendar and a pre-existing round-1 result tagged data_source='jolpica' to prove
already-synced rounds are skipped and new ones are stored.
"""

import asyncio
import re
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.database import Base
from backend.data.models import (
    Constructor, Driver, Race, RaceResult, FantasyPoints,
)
from backend import seed
from backend.data import ergast_client
from backend.scripts import check_sync_drift, sync_results

AUSTRALIA = ("Australian Grand Prix", "2026-03-08")
CHINA = ("Chinese Grand Prix", "2026-03-15")
SEPANG = ("Bahrain Grand Prix in Malaysia", "2026-03-22")
JAPAN = ("Japanese Grand Prix", "2026-03-29")
CALENDAR = [AUSTRALIA, CHINA, JAPAN]   # matches the `db` fixture


def _schedule(races, sprints=()):
    """Jolpica-shaped calendar for (name, date) pairs, numbered 1..N."""
    out = []
    for i, (name, date) in enumerate(races, start=1):
        race = {"round": str(i), "raceName": name, "date": date,
                "Circuit": {"circuitName": f"{name} circuit", "Location": {"country": "X"}}}
        if name in sprints:
            race["Sprint"] = {"date": date}
        out.append(race)
    return out


def _row(code, constructor_cid, quali, race, grid, *, fastest_lap=False,
         dnf=False, sprint_pos=None):
    """Build one normalised result row in the shape _fetch_round returns."""
    gained = (grid - race) if (race is not None and not dnf) else 0
    return {
        "code": code,
        "constructor_cid": constructor_cid,
        "quali_pos": quali,
        "q2_reached": quali <= 15,
        "q3_reached": quali <= 10,
        "race_pos": None if dnf else race,
        "dnf": dnf,
        "dsq": False,
        "grid": grid,
        "positions_gained_race": gained,
        "overtakes": max(0, gained // 2) if gained > 0 else 0,
        "fastest_lap": fastest_lap,
        "sprint_pos": sprint_pos,
        "sprint_dnf": False,
        "data_source": "jolpica",
    }


@pytest.fixture()
def db():
    """In-memory DB: 2 constructors, 3 drivers, 3x 2026 races, R1 already synced."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()

    session.add_all([
        Constructor(id=1, name="Red Bull Racing", code="RED_BULL", price=28_000_000),
        Constructor(id=2, name="McLaren", code="MCLAREN", price=28_000_000),
    ])
    session.flush()
    session.add_all([
        Driver(id=1, name="Max Verstappen", code="VER", team_id=1, price=27_000_000),
        Driver(id=2, name="Lando Norris", code="NOR", team_id=2, price=27_000_000),
        Driver(id=3, name="Oscar Piastri", code="PIA", team_id=2, price=25_000_000),
    ])
    session.add_all([
        Race(id=1, name="Australian Grand Prix", circuit="Albert Park", country="Australia",
             date="2026-03-08", round_number=1, season=2026, circuit_type="street"),
        Race(id=2, name="Chinese Grand Prix", circuit="Shanghai", country="China",
             date="2026-03-15", round_number=2, season=2026, circuit_type="balanced"),
        Race(id=3, name="Japanese Grand Prix", circuit="Suzuka", country="Japan",
             date="2026-03-29", round_number=3, season=2026, circuit_type="power"),
    ])
    session.flush()
    # R1 already synced from real data — must be skipped by the sync.
    session.add(RaceResult(race_id=1, driver_id=1, constructor_id=1, qualifying_pos=1,
                           race_pos=1, grid_pos=1, data_source="jolpica"))
    session.add(FantasyPoints(race_id=1, driver_id=1, total_pts=35.0))
    session.commit()
    try:
        yield session
    finally:
        session.close()


def _r1_unchanged_row():
    """Mirrors the R1 RaceResult already seeded by the `db` fixture exactly, so
    a recheck fetch against it is a no-op (not a false-positive amendment)."""
    return {
        "code": "VER", "constructor_cid": "red_bull",
        "quali_pos": 1, "q2_reached": False, "q3_reached": False,
        "race_pos": 1, "dnf": False, "dsq": False, "grid": 1,
        "positions_gained_race": 0, "overtakes": 0, "fastest_lap": False,
        "sprint_pos": None, "sprint_dnf": False, "data_source": "jolpica",
    }


def _patch_jolpica(monkeypatch, latest_round, round_rows, calendar=CALENDAR, sprints=(),
                   current=2026, next_calendar=()):
    """
    Mock Jolpica. Returns a dict recording the kwargs of each round fetch.

    `calendar` is 2026's and `next_calendar` 2027's. `latest_round` and
    `round_rows` may be dicts keyed by season; a plain value belongs to 2026.
    """
    fetched = {}
    latest = latest_round if isinstance(latest_round, dict) else {2026: latest_round}
    rows = round_rows if any(key > 2000 for key in round_rows) else {2026: round_rows}

    async def fake_current_season():
        return current

    async def fake_latest_round(season):
        return latest.get(season, 0)  # standings 'round' = latest completed round

    async def fake_calendar(season):
        if season == 2026:
            return _schedule(calendar, sprints)
        return _schedule(next_calendar) if season == 2027 else []

    async def fake_fetch_round(season, round_num, **kwargs):
        fetched[round_num] = kwargs
        return rows.get(season, {}).get(round_num, [])

    monkeypatch.setattr(sync_results, "get_current_season", fake_current_season)
    monkeypatch.setattr(sync_results, "get_latest_completed_round", fake_latest_round)
    monkeypatch.setattr(sync_results, "get_race_calendar", fake_calendar)
    monkeypatch.setattr(check_sync_drift, "get_race_calendar", fake_calendar)
    monkeypatch.setattr(sync_results, "_fetch_round", fake_fetch_round)
    monkeypatch.setattr(sync_results, "RETRY_DELAY", 0)
    return fetched


def _calendar_rows(db):
    return [(r.round_number, r.name) for r in
            db.query(Race).filter_by(season=2026).order_by(Race.round_number)]


def _run(db, **kwargs):
    return asyncio.run(sync_results.run_sync(db, **kwargs))


class TestRunSync:
    def test_new_round_stored_existing_skipped(self, db, monkeypatch):
        # R1 & R2 completed; R1 already in DB, R2 is new; R3 not completed.
        round2_rows = [
            _row("VER", "red_bull", quali=2, race=2, grid=2),
            _row("NOR", "mclaren", quali=1, race=1, grid=1, fastest_lap=True),
        ]
        _patch_jolpica(monkeypatch, latest_round=2,
                       round_rows={1: [_r1_unchanged_row()], 2: round2_rows})

        summary = asyncio.run(sync_results.run_sync(db, dry_run=False))

        assert summary["success"] is True
        assert summary["errors"] == []
        assert summary["already_synced"] == [1]
        assert summary["new_rounds"] == [2]          # R1 skipped, R3 not completed
        assert summary["synced_rounds"] == [2]
        assert summary["amended_rounds"] == []       # R1 recheck found no change
        assert summary["drivers_updated"] == 2

        # R2 now has both drivers stored as jolpica…
        r2 = db.query(RaceResult).filter_by(race_id=2).all()
        assert {r.driver_id for r in r2} == {1, 2}
        assert all(r.data_source == "jolpica" for r in r2)
        # …and R1 was not duplicated.
        assert db.query(RaceResult).filter_by(race_id=1).count() == 1
        # R3 (not completed) was not touched.
        assert db.query(RaceResult).filter_by(race_id=3).count() == 0

    def test_dry_run_writes_nothing(self, db, monkeypatch):
        round2_rows = [_row("VER", "red_bull", quali=2, race=2, grid=2)]
        _patch_jolpica(monkeypatch, latest_round=2, round_rows={2: round2_rows})

        before = db.query(RaceResult).count()
        summary = asyncio.run(sync_results.run_sync(db, dry_run=True))

        assert summary["new_rounds"] == [2]
        assert summary["synced_rounds"] == []        # dry run stores nothing
        assert db.query(RaceResult).count() == before

    def test_up_to_date_when_no_new_rounds(self, db, monkeypatch):
        # Only R1 completed, and R1 is already synced → nothing new, but it's
        # still within the recheck window so it gets re-verified (no-op).
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={1: [_r1_unchanged_row()]})
        summary = asyncio.run(sync_results.run_sync(db, dry_run=False))
        assert summary["new_rounds"] == []
        assert summary["synced_rounds"] == []
        assert summary["recheck_rounds"] == [1]
        assert summary["amended_rounds"] == []
        assert summary["success"] is True

    def test_amended_round_is_detected_and_replaced(self, db, monkeypatch):
        # R1 was originally synced as VER P1. A later FIA decision (e.g. a
        # steward penalty) demotes VER to P2 — simulate that as a changed
        # fresh fetch and confirm the recheck catches and applies it.
        amended_row = {
            "code": "VER", "constructor_cid": "red_bull",
            "quali_pos": 1, "q2_reached": True, "q3_reached": True,
            "race_pos": 2, "dnf": False, "dsq": False, "grid": 1,
            "positions_gained_race": -1, "overtakes": 0, "fastest_lap": False,
            "sprint_pos": None, "sprint_dnf": False, "data_source": "jolpica",
        }
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={1: [amended_row]})

        summary = asyncio.run(sync_results.run_sync(db, dry_run=False))

        assert summary["success"] is True
        assert summary["recheck_rounds"] == [1]
        assert summary["amended_rounds"] == [1]
        assert summary["drivers_updated"] == 1

        r1 = db.query(RaceResult).filter_by(race_id=1, driver_id=1).one()
        assert r1.race_pos == 2                      # updated from the amended fetch
        assert db.query(RaceResult).filter_by(race_id=1).count() == 1  # no duplicate row

    def test_api_unreachable_is_failure(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={})

        async def unreachable(season):
            raise ergast_client.JolpicaUnavailable("No reply from Jolpica")
        monkeypatch.setattr(sync_results, "get_latest_completed_round", unreachable)

        summary = asyncio.run(sync_results.run_sync(db, dry_run=False))
        assert summary["success"] is False
        assert summary["errors"]


def _add_result(db, race_id, driver_id, pos, source="jolpica", pts=10.0):
    db.add(RaceResult(race_id=race_id, driver_id=driver_id, constructor_id=1,
                      race_pos=pos, grid_pos=pos, data_source=source))
    db.add(FantasyPoints(race_id=race_id, driver_id=driver_id, total_pts=pts))
    db.commit()


class TestRaceAddedMidSeason:
    NEW_CALENDAR = [AUSTRALIA, CHINA, SEPANG, JAPAN]

    def test_race_is_created_and_later_rounds_renumbered(self, db, monkeypatch):
        _add_result(db, race_id=3, driver_id=2, pos=1)   # Japan, stored as R3
        sepang_rows = [_row("PIA", "mclaren", quali=1, race=1, grid=1)]
        japan_rows = [_row("NOR", "mclaren", quali=1, race=1, grid=1)]
        fetched = _patch_jolpica(
            monkeypatch, latest_round=4, calendar=self.NEW_CALENDAR,
            round_rows={
                1: [_r1_unchanged_row()],
                2: [_row("VER", "red_bull", quali=1, race=1, grid=1)],
                3: sepang_rows, 4: japan_rows,
            },
        )

        summary = _run(db)

        assert summary["errors"] == []
        assert _calendar_rows(db) == [
            (1, AUSTRALIA[0]), (2, CHINA[0]), (3, SEPANG[0]), (4, JAPAN[0]),
        ]
        # Japan's result moved with its row; nothing was re-attached by number.
        assert summary["already_synced"] == [1, 4]
        assert db.query(RaceResult).filter_by(race_id=3).one().driver_id == 2
        sepang = db.query(Race).filter_by(name=SEPANG[0]).one()
        assert (sepang.date, sepang.country, sepang.circuit_type) == (SEPANG[1], "X", "balanced")
        assert db.query(RaceResult).filter_by(race_id=sepang.id).one().driver_id == 3
        assert fetched[3]["expected_date"] == SEPANG[1]
        assert fetched[3]["strict"] is True
        assert any(c.startswith("create R3") for c in summary["calendar_changes"])

    def test_sprint_comes_from_schedule_not_round_number(self, db, monkeypatch):
        fetched = _patch_jolpica(
            monkeypatch, latest_round=4, calendar=self.NEW_CALENDAR,
            sprints=(JAPAN[0],), round_rows={},
        )
        _run(db)
        assert fetched[4]["is_sprint"] is True
        assert fetched[3]["is_sprint"] is False
        assert db.query(Race).filter_by(name=JAPAN[0]).one().session_type == "sprint_race"

    def test_dry_run_reports_without_writing(self, db, monkeypatch):
        _add_result(db, race_id=3, driver_id=2, pos=1)
        _patch_jolpica(monkeypatch, latest_round=4, calendar=self.NEW_CALENDAR, round_rows={})

        summary = _run(db, dry_run=True)

        assert any("renumber Japanese" in c for c in summary["calendar_changes"])
        assert summary["already_synced"] == [1, 4]   # judged by race, not number
        assert summary["new_rounds"] == [2, 3]
        assert _calendar_rows(db) == [(1, AUSTRALIA[0]), (2, CHINA[0]), (3, JAPAN[0])]

    def test_xp_follows_race_date_not_row_id(self, db, monkeypatch):
        """The inserted race has the highest id but is not the latest race."""
        _add_result(db, race_id=3, driver_id=2, pos=1)
        _patch_jolpica(
            monkeypatch, latest_round=4, calendar=self.NEW_CALENDAR,
            round_rows={3: [_row("NOR", "mclaren", quali=2, race=2, grid=2)]},
        )
        _run(db)

        japan_fp = db.query(FantasyPoints).filter_by(race_id=3, driver_id=2).one()
        sepang_fp = db.query(FantasyPoints).filter(FantasyPoints.race_id > 3).one()
        assert japan_fp.xp_score > 0
        assert sepang_fp.xp_score == 0


class TestRaceRemovedMidSeason:
    NEW_CALENDAR = [AUSTRALIA, JAPAN]

    def test_unrun_race_is_removed_and_later_rounds_renumbered(self, db, monkeypatch):
        _add_result(db, race_id=3, driver_id=2, pos=1)
        _patch_jolpica(monkeypatch, latest_round=2, calendar=self.NEW_CALENDAR,
                       round_rows={1: [_r1_unchanged_row()]})

        summary = _run(db, dry_run=True)
        assert summary["calendar_changes"][0].startswith("remove R2 Chinese")

        _patch_jolpica(monkeypatch, latest_round=2, calendar=self.NEW_CALENDAR, round_rows={})
        _run(db)
        assert _calendar_rows(db) == [(1, AUSTRALIA[0]), (2, JAPAN[0])]
        assert db.query(RaceResult).filter_by(race_id=3).one().driver_id == 2

    def test_race_with_results_is_never_deleted(self, db, monkeypatch):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        fetched = _patch_jolpica(monkeypatch, latest_round=2, calendar=self.NEW_CALENDAR,
                                 round_rows={})

        summary = _run(db)

        assert summary["success"] is False
        assert "stored results" in summary["errors"][0]
        assert fetched == {}
        assert _calendar_rows(db) == [(1, AUSTRALIA[0]), (2, CHINA[0]), (3, JAPAN[0])]


class TestCalendarGuards:
    @pytest.mark.parametrize("changed", [
        ("Chinese Grand Prix", "2026-03-16"),    # same name, new date
        ("Some Other Grand Prix", "2026-03-15"),  # same date, new name
    ])
    def test_name_or_date_disagreement_fails_without_writing(self, db, monkeypatch, changed):
        fetched = _patch_jolpica(
            monkeypatch, latest_round=3, calendar=[AUSTRALIA, changed, JAPAN], round_rows={},
        )
        summary = _run(db)
        assert summary["success"] is False
        assert "name/date disagree" in summary["errors"][0]
        assert fetched == {}
        assert _calendar_rows(db) == [(1, AUSTRALIA[0]), (2, CHINA[0]), (3, JAPAN[0])]

    def test_empty_calendar_fails_without_deleting(self, db, monkeypatch):
        _patch_jolpica(monkeypatch, latest_round=1, calendar=[], round_rows={})
        summary = _run(db)
        assert summary["success"] is False
        assert db.query(Race).count() == 3


class TestDriftCheckCalendar:
    @pytest.fixture()
    def drift(self, db, monkeypatch):
        """Run check_sync_drift.main() against the test DB."""
        monkeypatch.setattr(check_sync_drift, "SessionLocal", lambda: db)
        monkeypatch.setattr(check_sync_drift, "init_db", lambda: None)

        def run(*args):
            monkeypatch.setattr("sys.argv", ["check_sync_drift.py", *args])
            return check_sync_drift.main()
        return run

    def test_missing_race_is_drift_even_when_results_look_complete(
        self, db, monkeypatch, drift, capsys,
    ):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        _add_result(db, race_id=3, driver_id=2, pos=1)
        _patch_jolpica(monkeypatch, latest_round=3,
                       calendar=[AUSTRALIA, CHINA, SEPANG, JAPAN], round_rows={})

        assert drift() == 1
        out = capsys.readouterr().out
        assert "create R3" in out and "renumber Japanese" in out
        assert db.query(Race).count() == 3   # report only

    def test_fix_creates_and_syncs_the_race(self, db, monkeypatch, drift):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        _add_result(db, race_id=3, driver_id=2, pos=1)
        rows = {rnd: [_row("PIA", "mclaren", quali=1, race=1, grid=1)] for rnd in (1, 2, 3, 4)}
        _patch_jolpica(monkeypatch, latest_round=4,
                       calendar=[AUSTRALIA, CHINA, SEPANG, JAPAN], round_rows=rows)

        assert drift("--fix") == 0
        assert [r for r, _ in _calendar_rows(db)] == [1, 2, 3, 4]

    def test_clean_calendar_passes(self, db, monkeypatch, drift):
        _patch_jolpica(monkeypatch, latest_round=1, round_rows={})
        assert drift() == 0


class TestStoredRows:
    def test_placeholder_never_overwrites_a_real_result(self, db):
        fake = _row("VER", "red_bull", quali=9, race=9, grid=9)
        fake["data_source"] = "generated"
        assert seed.store_round(db, 1, [fake], {"VER": 1}) == 0
        assert db.query(RaceResult).filter_by(race_id=1).one().race_pos == 1

    def test_placeholder_for_absent_driver_is_removed(self, db):
        _add_result(db, race_id=2, driver_id=3, pos=2, source="generated")
        changed = seed.store_round(
            db, 2, [_row("VER", "red_bull", quali=1, race=1, grid=1)], {"VER": 1, "PIA": 3},
        )
        db.commit()
        assert changed == 2
        assert [r.driver_id for r in db.query(RaceResult).filter_by(race_id=2)] == [1]
        assert db.query(FantasyPoints).filter_by(race_id=2, driver_id=3).count() == 0

    def test_unknown_driver_is_added_at_price_zero(self, db, monkeypatch):
        row = _row("HIR", "mclaren", quali=1, race=10, grid=1)
        row.update(driver_name="Ryo Hirakawa", nationality="Japanese")
        _patch_jolpica(monkeypatch, latest_round=2,
                       round_rows={1: [_r1_unchanged_row()], 2: [row]})

        summary = _run(db)

        assert summary["errors"] == []
        driver = db.query(Driver).filter_by(code="HIR").one()
        assert (driver.name, driver.price, driver.team_id) == ("Ryo Hirakawa", 0.0, 2)
        assert db.query(RaceResult).filter_by(race_id=2, driver_id=driver.id).count() == 1


class TestStrictFetch:
    def _patch_api(self, monkeypatch, race, quali=(), sprint=()):
        async def get_race(season, rnd):
            return race

        async def get_quali(season, rnd):
            return list(quali)

        async def get_sprint(season, rnd):
            return list(sprint)

        monkeypatch.setattr(seed, "get_race", get_race)
        monkeypatch.setattr(seed, "get_qualifying_results", get_quali)
        monkeypatch.setattr(seed, "get_sprint_results", get_sprint)

    RACE = {"raceName": JAPAN[0], "date": JAPAN[1], "Results": [
        {"Driver": {"code": "VER"}, "positionText": "1", "grid": "1"},
    ]}
    QUALI = [{"Driver": {"code": "VER"}, "position": "1"}]

    def test_no_results_never_generates_data(self, monkeypatch):
        self._patch_api(monkeypatch, race={})
        assert asyncio.run(seed._fetch_round(2026, 3, is_sprint=False, strict=True)) == []

    def test_wrong_race_for_round_raises(self, monkeypatch):
        self._patch_api(monkeypatch, race=self.RACE, quali=self.QUALI)
        with pytest.raises(ValueError, match="expected the race on"):
            asyncio.run(seed._fetch_round(
                2026, 3, is_sprint=False, expected_date=SEPANG[1], strict=True))

    @pytest.mark.parametrize("quali,is_sprint", [((), False), (QUALI, True)])
    def test_partial_data_raises(self, monkeypatch, quali, is_sprint):
        self._patch_api(monkeypatch, race=self.RACE, quali=quali)
        with pytest.raises(ValueError, match="results from Jolpica"):
            asyncio.run(seed._fetch_round(2026, 3, is_sprint=is_sprint, strict=True))


class TestRateLimit:
    def test_429_is_retried_after_the_advertised_delay(self, monkeypatch):
        responses = [httpx.Response(429, headers={"retry-after": "7"}),
                     httpx.Response(200, json={"ok": True})]
        waits = []

        async def fake_get(self, url, **kwargs):
            response = responses.pop(0)
            response.request = httpx.Request("GET", url)
            return response

        async def fake_sleep(seconds):
            waits.append(seconds)

        monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
        monkeypatch.setattr(ergast_client.asyncio, "sleep", fake_sleep)

        assert asyncio.run(ergast_client._get("/2026")) == {"ok": True}
        assert waits == [7.0]


class TestTimeouts:
    @pytest.mark.parametrize("failures,result", [(2, {"ok": True}), (3, None)])
    def test_a_timeout_is_retried_twice(self, monkeypatch, failures, result):
        calls = []

        async def fake_get(self, url, **kwargs):
            calls.append(url)
            if len(calls) <= failures:
                raise httpx.ReadTimeout("")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", url))

        async def fake_sleep(seconds):
            pass

        monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
        monkeypatch.setattr(ergast_client.asyncio, "sleep", fake_sleep)

        assert asyncio.run(ergast_client._get("/2026")) == result
        assert len(calls) == 3


class TestConcurrentWrite:
    """Another process stores the same driver/race between our lookup and insert."""

    @pytest.fixture()
    def racing(self, tmp_path, monkeypatch):
        """File DB (two real connections) where a rival writes first. Returns a Session."""
        engine = create_engine(f"sqlite:///{tmp_path}/race.db")
        Base.metadata.create_all(bind=engine)
        make = sessionmaker(bind=engine, autoflush=False)
        with make() as setup:
            setup.add(Constructor(id=1, name="Red Bull Racing", code="RED_BULL", price=1))
            setup.add(Driver(id=1, name="Max Verstappen", code="VER", team_id=1, price=1))
            setup.add(Race(id=1, name=AUSTRALIA[0], circuit="x", country="x",
                           date=AUSTRALIA[1], round_number=1, season=2026))
            setup.commit()
        lookup = seed._find_result

        def rival_writes_after_lookup(db, race_id, driver_id):
            found = lookup(db, race_id, driver_id)
            with make() as rival:
                _add_result(rival, race_id=1, driver_id=1, pos=5, pts=999.0)
            return found

        monkeypatch.setattr(seed, "_find_result", rival_writes_after_lookup)
        with make() as session:
            yield session

    def test_conflict_updates_the_row_and_recomputes_points(self, racing):
        rows = [_row("VER", "red_bull", quali=1, race=1, grid=1)]

        assert seed.store_round(racing, 1, rows, {"VER": 1}) == 1
        racing.commit()

        assert racing.query(RaceResult).one().race_pos == 1
        assert racing.query(FantasyPoints).one().total_pts == 35.0   # P1 quali + P1 race

    def test_conflicting_placeholder_leaves_the_real_row(self, racing):
        fake = _row("VER", "red_bull", quali=9, race=9, grid=9)
        fake["data_source"] = "generated"

        assert seed.store_round(racing, 1, [fake], {"VER": 1}) == 0
        racing.commit()

        assert racing.query(RaceResult).one().race_pos == 5
        assert racing.query(FantasyPoints).one().total_pts == 999.0


def test_database_refuses_a_second_result_for_the_same_driver_and_race(db):
    with pytest.raises(IntegrityError):
        _add_result(db, race_id=1, driver_id=1, pos=2)


class TestRescheduleMessage:
    def _run_fix(self, db, message):
        """Execute the UPDATE/DELETE statements the message tells the user to run."""
        sql = re.search(r'^    sqlite3 \S+ "((?:UPDATE|DELETE).*)"$', message, re.M).group(1)
        for statement in filter(str.strip, sql.split(";")):
            db.execute(text(statement))
        db.commit()

    @pytest.mark.parametrize("changed,command", [
        (("Chinese Grand Prix", "2026-03-16"),
         "UPDATE races SET date='2026-03-16' WHERE id=2;"),
        (("People's Grand Prix", "2026-03-15"),
         "UPDATE races SET name='People''s Grand Prix' WHERE id=2;"),
    ])
    def test_message_names_the_row_and_its_command_fixes_it(
        self, db, monkeypatch, changed, command,
    ):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        calendar = [AUSTRALIA, changed, JAPAN]
        _patch_jolpica(monkeypatch, latest_round=1, calendar=calendar,
                       round_rows={1: [_r1_unchanged_row()], 2: [_row("NOR", "mclaren", 1, 1, 1)]})

        [message] = _run(db)["errors"]

        assert "races id=2:" in message and "1 results" in message
        assert command in message
        assert 'mkdir -p "$HOME/backups/f1-points-engine"' in message
        assert ".backup $HOME/backups/f1-points-engine/" in message and "flock" in message

        self._run_fix(db, message)
        summary = _run(db)
        assert summary["errors"] == []
        assert db.query(Race).filter_by(id=2).one().name == changed[0]
        assert db.query(RaceResult).filter_by(race_id=2).count() == 1

    def test_vanished_race_with_results_gives_delete_command_for_that_row(self, db, monkeypatch):
        _add_result(db, race_id=2, driver_id=2, pos=1)
        _patch_jolpica(monkeypatch, latest_round=2, calendar=[AUSTRALIA, JAPAN],
                       round_rows={1: [_r1_unchanged_row()],
                                   2: [_row("NOR", "mclaren", 1, 1, 1)]})

        [message] = _run(db)["errors"]
        assert "races id=2 (1 results)" in message
        assert "DELETE FROM races WHERE id=2;" in message

        delete = message[message.index("If the race never happened"):]
        self._run_fix(db, delete)
        assert _run(db)["errors"] == []
        assert _calendar_rows(db) == [(1, AUSTRALIA[0]), (2, JAPAN[0])]


class TestSystemdUnits:
    UNITS = Path(__file__).resolve().parents[2] / "systemd"

    def test_both_jobs_share_one_flock(self):
        locks = set()
        for name in ("f1-sync", "check-sync-drift"):
            unit = (self.UNITS / f"{name}.service").read_text()
            [line] = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
            locks.add(re.match(r"ExecStart=/usr/bin/flock -w \d+ (\S+) ", line).group(1))
        assert len(locks) == 1

    def test_timers_do_not_start_their_service_when_they_start(self):
        for name in ("f1-sync", "check-sync-drift"):
            assert "Requires=" not in (self.UNITS / f"{name}.timer").read_text()


def test_seeded_prices_and_availability():
    """Re-seeding must keep the official opening prices and Ocon unavailable."""
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    with sessionmaker(bind=engine, autoflush=False)() as session:
        teams = asyncio.run(seed.seed_constructors(session))
        asyncio.run(seed.seed_drivers(session, teams))
        price = {d.code: d.price for d in session.query(Driver)}
    assert (price["LAW"], price["BOR"], price["BOT"]) == (6_500_000, 6_400_000, 5_900_000)
    assert price["OCO"] == 0
    assert price["BEA"] > 0
