"""DataUpdateCoordinator for BC Hydro."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from homeassistant.components.recorder.models.statistics import (
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)

from .client import BCHydroExport
from .exceptions import BCHydroAuthError, BCHydroExportError

from .const import DEFAULT_LOOKBACK_DAYS, DOMAIN
from .rollups import chain_cumulative, daily_totals, window_total

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.totals"

HOURLY_STAT_ID = "bchydro:hourly_kwh"
TOTAL_STAT_ID = "bchydro:total_kwh"

HOURLY_META = StatisticMetaData(
    statistic_id=HOURLY_STAT_ID,
    name="BC Hydro Hourly Consumption",
    source="bchydro",
    unit_of_measurement="kWh",
    unit_class="energy",
    mean_type=StatisticMeanType.NONE,
    has_sum=False,
)
TOTAL_META = StatisticMetaData(
    statistic_id=TOTAL_STAT_ID,
    name="BC Hydro Total kWh",
    source="bchydro",
    unit_of_measurement="kWh",
    unit_class="energy",
    mean_type=StatisticMeanType.NONE,
    has_sum=True,
)


def _to_utc_starts(readings, tz):
    """Convert naive local timestamps to UTC, disambiguating DST fall-back.

    BC Hydro's CSV uses naive local time and does not flag the repeated
    01:00-01:59 hour on fall-back day. We detect duplicate consecutive
    local timestamps in the sorted reading list and mark the second
    occurrence with fold=1 so it maps to a distinct UTC instant.
    """
    starts: list[dt.datetime] = []
    seen_local: dict[dt.datetime, int] = {}
    for r in readings:
        local = r.timestamp
        fold = 1 if seen_local.get(local) else 0
        seen_local[local] = seen_local.get(local, 0) + 1
        aware = local.replace(tzinfo=tz, fold=fold)
        starts.append(aware.astimezone(dt.timezone.utc))
    return starts


class BCHydroCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that fetches BC Hydro data daily."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=dt.timedelta(hours=24),
        )
        self._email = entry.data["email"]
        self._password = entry.data["password"]
        self._lookback = entry.options.get("lookback_days", DEFAULT_LOOKBACK_DAYS)
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._cumulative_total: float = 0.0
        self._last_processed_date: str = ""

    async def async_load_stored_totals(self) -> None:
        """Load persisted cumulative total from storage."""
        data = await self._store.async_load()
        if data:
            self._cumulative_total = float(data.get("cumulative_total", 0.0))
            self._last_processed_date = data.get("last_processed_date", "")

    async def _async_save_totals(self) -> None:
        await self._store.async_save(
            {
                "cumulative_total": self._cumulative_total,
                "last_processed_date": self._last_processed_date,
            }
        )

    async def _async_fetch(self, from_date: dt.date, to_date: dt.date) -> list:
        try:
            client = BCHydroExport(self._email, self._password)
            return await self.hass.async_add_executor_job(
                client.fetch_consumption, from_date, to_date
            )
        except BCHydroAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except BCHydroExportError as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _async_sum_before(self, before: dt.datetime) -> float:
        """Last cumulative sum recorded strictly before `before` (0 if none)."""
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            before - dt.timedelta(days=3650),
            before,
            {TOTAL_STAT_ID},
            "day",
            None,
            {"sum"},
        )
        series = rows.get(TOTAL_STAT_ID) or []
        if not series or series[-1].get("sum") is None:
            return 0.0
        return float(series[-1]["sum"])

    async def _async_import(self, readings: list, tz) -> None:
        """Write hourly + cumulative statistics for a contiguous fetch window.

        The cumulative series is re-chained from the last sum before the window,
        so re-fetching a window (daily lookback or backfill) fills any gaps in it
        and keeps every later hour consistent. The window must run through the
        latest available day, otherwise rows after it would keep stale sums.
        """
        if not readings:
            return
        sorted_r = sorted(readings, key=lambda r: r.timestamp)
        starts = _to_utc_starts(sorted_r, tz)

        hourly_stats = [
            {"start": s, "state": float(r.kwh)} for s, r in zip(starts, sorted_r)
        ]
        for i in range(0, len(hourly_stats), 500):
            async_add_external_statistics(
                self.hass, HOURLY_META, hourly_stats[i : i + 500]
            )

        base = await self._async_sum_before(starts[0])
        cum_stats = chain_cumulative(starts, sorted_r, base)
        for i in range(0, len(cum_stats), 500):
            async_add_external_statistics(
                self.hass, TOTAL_META, cum_stats[i : i + 500]
            )

        self._cumulative_total = cum_stats[-1]["sum"]
        self._last_processed_date = sorted_r[-1].timestamp.date().isoformat()
        await self._async_save_totals()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from BC Hydro."""
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Vancouver")
        now = dt.datetime.now(tz)
        yesterday = now.date() - dt.timedelta(days=1)
        from_date = yesterday - dt.timedelta(days=self._lookback - 1)

        readings = await self._async_fetch(from_date, yesterday)
        await self._async_import(readings, tz)

        yesterday_readings = [r for r in readings if r.timestamp.date() == yesterday]
        yesterday_kwh = sum(r.kwh for r in yesterday_readings)
        yesterday_hourly = [
            {"t": r.timestamp.strftime("%H:%M"), "kwh": round(r.kwh, 3)}
            for r in sorted(yesterday_readings, key=lambda r: r.timestamp)
        ]

        daily = daily_totals(readings)
        last_7, days_7 = window_total(daily, yesterday, 7)
        last_30, days_30 = window_total(daily, yesterday, 30)

        return {
            "yesterday_kwh": round(yesterday_kwh, 3),
            "yesterday_hourly": yesterday_hourly,
            "cumulative_total": round(self._cumulative_total, 3),
            "last_7_days_kwh": last_7,
            "last_7_days_count": days_7,
            "last_30_days_kwh": last_30,
            "last_30_days_count": days_30,
            "window_end": yesterday.isoformat(),
            "last_updated": now.isoformat(),
        }

    async def async_backfill(self, from_date: dt.date, to_date: dt.date | None = None) -> int:
        """Backfill historical data from `from_date` onward.

        Always fetches through yesterday (regardless of `to_date`) so the
        cumulative series can be re-chained across every later hour; a shorter
        window would leave later sums stale and spike the Energy dashboard.
        Returns the number of readings imported.
        """
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Vancouver")
        yesterday = dt.datetime.now(tz).date() - dt.timedelta(days=1)
        end = max(to_date or yesterday, yesterday)

        readings = await self._async_fetch(from_date, end)
        await self._async_import(readings, tz)
        # Imports are queued; wait so the refresh chains from the sums just
        # written, not stale ones. (Not done in the update path: during startup
        # the recorder isn't draining its queue yet, so this would deadlock.)
        await get_instance(self.hass).async_block_till_done()
        await self.async_request_refresh()
        return len(readings)
