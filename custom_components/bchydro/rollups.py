"""Pure helpers for daily rollups and cumulative statistics (no HA imports)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from typing import Any


def daily_totals(readings: Iterable[Any]) -> dict[dt.date, float]:
    """Sum hourly readings into local-calendar-day totals."""
    days: dict[dt.date, float] = {}
    for r in readings:
        d = r.timestamp.date()
        days[d] = days.get(d, 0.0) + float(r.kwh)
    return days


def window_total(
    daily: dict[dt.date, float], end: dt.date, days: int
) -> tuple[float, int]:
    """Total kWh for the `days` calendar days ending on `end` (inclusive).

    Returns (total, days_with_data) so callers can flag incomplete windows.
    """
    start = end - dt.timedelta(days=days - 1)
    vals = [v for d, v in daily.items() if start <= d <= end]
    return round(sum(vals), 3), len(vals)


def chain_cumulative(
    starts: Sequence[dt.datetime], readings: Sequence[Any], base: float
) -> list[dict[str, Any]]:
    """Cumulative statistic rows continuing from `base` (the sum before starts[0])."""
    total = base
    rows = []
    for start, r in zip(starts, readings):
        total += float(r.kwh)
        rows.append({"start": start, "state": total, "sum": total})
    return rows
