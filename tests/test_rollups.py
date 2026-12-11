import datetime as dt
import importlib.util
import pathlib
from dataclasses import dataclass

# Load rollups.py directly so the test doesn't need Home Assistant installed.
_p = pathlib.Path(__file__).parents[1] / "custom_components" / "bchydro" / "rollups.py"
_spec = importlib.util.spec_from_file_location("rollups", _p)
rollups = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rollups)


@dataclass
class R:
    timestamp: dt.datetime
    kwh: float


def _day(d, kwh_per_hour=1.0):
    return [R(dt.datetime(d.year, d.month, d.day, h), kwh_per_hour) for h in range(24)]


def test_daily_totals_groups_by_local_day():
    rs = _day(dt.date(2026, 12, 9), 0.5) + _day(dt.date(2026, 12, 10), 1.0)
    assert rollups.daily_totals(rs) == {dt.date(2026, 12, 9): 12.0, dt.date(2026, 12, 10): 24.0}


def test_window_total_is_inclusive_and_counts_days():
    end = dt.date(2026, 12, 10)
    daily = {end - dt.timedelta(days=i): 10.0 for i in range(35)}
    assert rollups.window_total(daily, end, 7) == (70.0, 7)
    assert rollups.window_total(daily, end, 30) == (300.0, 30)


def test_window_total_reports_missing_days():
    end = dt.date(2026, 12, 10)
    daily = {end: 5.0, end - dt.timedelta(days=3): 5.0, end - dt.timedelta(days=40): 99.0}
    assert rollups.window_total(daily, end, 30) == (10.0, 2)


def test_chain_cumulative_continues_from_base():
    rs = [R(dt.datetime(2026, 11, 4, h), 1.5) for h in range(3)]
    starts = [dt.datetime(2026, 11, 4, h, tzinfo=dt.timezone.utc) for h in range(3)]
    rows = rollups.chain_cumulative(starts, rs, base=8217.5)
    assert [r["sum"] for r in rows] == [8219.0, 8220.5, 8222.0]
    assert all(r["state"] == r["sum"] for r in rows)
    assert rows[0]["start"] == starts[0]


def test_chain_cumulative_empty():
    assert rollups.chain_cumulative([], [], base=10.0) == []
