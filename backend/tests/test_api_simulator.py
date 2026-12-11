"""
Integration tests for POST /api/simulator/title-odds (Phase-3 Monte Carlo).

The championship-points baseline is mocked: backend.api.routes.simulator
._fetch_wdc_points is monkeypatched to return a fixed ({code: points}, round),
so the test never depends on real Jolpica/WDC network calls. A small simulation
count keeps the test fast.
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.routes import simulator
from backend.data.models import Constructor, Driver, Race
from backend.db.database import Base


def _post(client, **body):
    base = {"season": 2026, "simulations": 200, "pace_multipliers": []}
    base.update(body)
    return client.post("/api/simulator/title-odds", json=base)


class TestTitleOdds:
    def _mock_wdc(self, monkeypatch):
        # raising=False: the helper may be supplied by a parallel agent; if it
        # is wired into the route, current_points will reflect these values.
        def fake_wdc(*args, **kwargs):
            return {"VER": 100.0, "LEC": 50.0}, 0

        monkeypatch.setattr(simulator, "_fetch_wdc_points", fake_wdc, raising=False)

    def test_success_envelope(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        r = _post(client)
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert "data" in body

    def test_odds_is_list(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        assert isinstance(data["odds"], list)
        assert len(data["odds"]) >= 1

    def test_entry_shape(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        entry = data["odds"][0]
        required = {
            "driver_code", "win_probability",
            "current_points", "simulated_avg_final",
        }
        assert required.issubset(entry.keys())

    def test_win_probability_in_range(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        for entry in data["odds"]:
            assert 0.0 <= entry["win_probability"] <= 1.0

    def test_win_probabilities_sum_to_about_one(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        total = sum(e["win_probability"] for e in data["odds"])
        # Exactly one champion per simulation, so probabilities sum to ~1.
        assert 0.95 <= total <= 1.05

    def test_current_points_numeric(self, client, monkeypatch):
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        for entry in data["odds"]:
            assert isinstance(entry["current_points"], (int, float))

    def test_ver_current_points_reflects_mock_if_wired(self, client, monkeypatch):
        # If the route uses _fetch_wdc_points as its baseline, VER's
        # current_points must reflect the mocked 100.0. If the helper is not
        # yet wired into the module, assert defensively that the value is still
        # numeric. (Check existence BEFORE patching, since monkeypatch with
        # raising=False would otherwise create the attribute.)
        helper_present = hasattr(simulator, "_fetch_wdc_points")
        self._mock_wdc(monkeypatch)
        data = _post(client).json()["data"]
        ver = next((e for e in data["odds"] if e["driver_code"] == "VER"), None)
        assert ver is not None
        if helper_present:
            # Helper exists and is mocked — baseline should be the mocked value.
            assert ver["current_points"] == 100.0
        else:
            assert isinstance(ver["current_points"], (int, float))


# ── End of season ─────────────────────────────────────────────────────────────

@pytest.fixture
def season_db(monkeypatch):
    """Own database: a three-round season, with NOR no longer selectable (price 0)."""
    monkeypatch.setattr(simulator, "_cache", {})
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Constructor(id=1, name="Team", code="TEAM", color_hex="#000000", price=1.0))
    for i, (code, price) in enumerate([("VER", 30e6), ("LEC", 20e6), ("NOR", 0.0)], start=1):
        db.add(Driver(id=i, name=f"Driver {code}", code=code, team_id=1, price=price))
    yield db
    db.close()
    engine.dispose()


def _calendar(db, *dates):
    for rnd, day in enumerate(dates, start=1):
        db.add(Race(name=f"Race {rnd}", circuit="c", country="c", date=day,
                    round_number=rnd, season=2031, circuit_type="balanced"))
    db.commit()


def _standings(monkeypatch, points, rnd):
    monkeypatch.setattr(simulator, "_fetch_wdc_points", lambda season: (points, rnd))


def _odds(db):
    req = simulator.TitleOddsRequest(season=2031, simulations=100)
    return simulator.title_odds(req, db)


PAST = ("2000-01-01", "2000-01-08", "2000-01-15")
FUTURE = ("2999-01-01", "2999-01-08", "2999-01-15")


class TestSeasonOver:
    def test_last_round_not_in_standings_yet(self, season_db, monkeypatch):
        # Race day, or the standings lagging: dates say done, the points do not.
        _calendar(season_db, *PAST)
        _standings(monkeypatch, {"VER": 50.0, "LEC": 40.0}, 2)
        data = _odds(season_db)["data"]
        assert data["remaining_races"] == 1
        assert "won the" not in data["scenario_summary"]

    def test_champion_once_standings_include_last_round(self, season_db, monkeypatch):
        # Tied on points: the standings order (countback) decides.
        _calendar(season_db, *PAST)
        _standings(monkeypatch, {"LEC": 50.0, "VER": 50.0}, 3)
        data = _odds(season_db)["data"]
        assert data["remaining_races"] == 0
        assert [(e["driver_code"], e["win_probability"]) for e in data["odds"]] == [
            ("LEC", 1.0), ("VER", 0.0)]
        assert data["odds"][0]["simulated_avg_final"] == 50.0
        assert data["scenario_summary"] == "Driver LEC won the 2031 championship with 50 points."

    def test_champion_who_is_no_longer_selectable(self, season_db, monkeypatch):
        _calendar(season_db, *PAST)
        _standings(monkeypatch, {"NOR": 60.0, "VER": 50.0}, 3)
        top = _odds(season_db)["data"]["odds"][0]
        assert (top["driver_code"], top["win_probability"]) == ("NOR", 1.0)

    def test_no_champion_without_standings(self, season_db, monkeypatch):
        _calendar(season_db, *PAST)
        _standings(monkeypatch, {}, 0)
        body = _odds(season_db)
        assert body["success"] is False
        assert body["data"] is None

    def test_before_round_one_there_are_no_standings(self, season_db, monkeypatch):
        _calendar(season_db, *FUTURE)
        _standings(monkeypatch, {}, 0)
        data = _odds(season_db)["data"]
        assert data["remaining_races"] == 3

    def test_failed_standings_mid_season_are_not_cached(self, season_db, monkeypatch):
        _calendar(season_db, PAST[0], *FUTURE[:2])
        _standings(monkeypatch, {}, 0)
        _odds(season_db)
        _standings(monkeypatch, {"VER": 25.0}, 2)
        assert _odds(season_db)["data"]["remaining_races"] == 1

    def test_result_before_round_one_is_cached(self, season_db, monkeypatch):
        # Months without standings: every visit must not rerun the simulation.
        _calendar(season_db, *FUTURE)
        _standings(monkeypatch, {}, 0)
        first = _odds(season_db)["data"]
        assert _odds(season_db)["data"] is first
