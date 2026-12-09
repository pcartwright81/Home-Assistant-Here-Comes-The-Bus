"""Load only the bus's own recorder history off the event loop."""

from __future__ import annotations

import math
from bisect import bisect_right
from calendar import SATURDAY
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import BUS, DOMAIN, LOGGER
from .eta import (
    MAX_AGE,
    MAX_GAP,
    Point,
    Stop,
    Trip,
    completed_trip,
    recorder_points,
    reported_trip,
)
from .eta_archive import Archive, archive_key

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant

    from .data import StudentData

HISTORY_DAYS = 14
MAX_TRIPS = 10

type HistoryKey = tuple[
    str, str, Stop, str | None, float | None, str | None, str | None
]


class History:
    """Cache reconstructed routes until the next local day or stop change."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize a per-entry cache."""
        self.hass = hass
        self.entry_id = entry_id
        self.cache: dict[HistoryKey, list[Trip]] = {}
        self.day: date | None = None
        self.retry_after: dict[HistoryKey, datetime] = {}
        self.archive = Archive(hass, entry_id)

    async def async_trips(
        self,
        student: StudentData,
        period: str,
        stop: Stop,
        now: datetime,
        direction: float | None = None,
    ) -> list[Trip]:
        """Resolve renamed entities through the registry and load bounded history."""
        if self.day != now.date():
            self.cache.clear()
            self.retry_after.clear()
            self.day = now.date()
        entity_id = self._entity_id("device_tracker", student, "location")
        if entity_id is None:
            return []
        saved_key = archive_key(student.student_id, period, stop)
        try:
            await self.archive.async_load()
        except OSError, HomeAssistantError:
            LOGGER.warning("Unable to read bus ETA archive", exc_info=True)
        archived = self.archive.trips(saved_key, now, stop=stop, direction=direction)
        if "recorder" not in self.hass.config.components:
            return archived
        # Recorder installs its database dependencies when it starts.
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from sqlalchemy.exc import SQLAlchemyError  # noqa: PLC0415

        log_id = self._entity_id("sensor", student, "log_time")
        speed_id = self._entity_id("sensor", student, "speed")
        arrival_id = self._entity_id("sensor", student, f"{period}_stop_arrival_time")
        key: HistoryKey = (
            entity_id,
            period,
            stop,
            log_id,
            direction,
            speed_id,
            arrival_id,
        )
        if now < self.retry_after.get(key, now):
            return archived
        if key not in self.cache:
            known_days = {trip.arrival.date() for trip in archived}
            try:
                learned = await get_instance(self.hass).async_add_executor_job(
                    self._load,
                    entity_id,
                    stop,
                    now,
                    log_id,
                    direction,
                    speed_id,
                    arrival_id,
                    known_days,
                )
                await self.archive.async_merge(saved_key, learned, now)
                self.cache[key] = self.archive.trips(
                    saved_key, now, stop=stop, direction=direction
                )
            except SQLAlchemyError, OSError, HomeAssistantError:
                self.retry_after[key] = now + timedelta(minutes=15)
                LOGGER.warning(
                    "Unable to refresh bus ETA history; using available archived trips",
                    exc_info=True,
                )
                return self.archive.trips(
                    saved_key, now, stop=stop, direction=direction
                )
            # A changed stop must never reuse the previous destination's model.
            for old in list(self.cache):
                if old[:2] == key[:2] and old != key:
                    del self.cache[old]
        return self.cache[key]

    def _entity_id(self, domain: str, student: StudentData, key: str) -> str | None:
        """Resolve this entry's entity using student_id, falling back to legacy IDs."""
        registry = er.async_get(self.hass)
        for unique_id in (
            f"{student.student_id}_{key}".lower(),
            f"{student.first_name}_{BUS}_{key}".lower(),
        ):
            entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
            entry = registry.async_get(entity_id) if entity_id else None
            if entry and entry.config_entry_id == self.entry_id:
                return entity_id
        return None

    async def async_remember(  # noqa: PLR0913, PLR0917
        self,
        student: StudentData,
        period: str,
        stop: Stop,
        now: datetime,
        trip: Trip,
        direction: float | None = None,
    ) -> None:
        """Archive live completion without adding today's outcome to today's model."""
        try:
            await self.archive.async_merge(
                archive_key(student.student_id, period, stop, direction), [trip], now
            )
        except OSError, HomeAssistantError:
            LOGGER.warning("Unable to save bus ETA trip", exc_info=True)

    def _load(  # noqa: PLR0913, PLR0917
        self,
        entity_id: str,
        stop: Stop,
        now: datetime,
        log_id: str | None = None,
        direction: float | None = None,
        speed_id: str | None = None,
        arrival_id: str | None = None,
        known_days: set[date] | None = None,
    ) -> list[Trip]:
        """Load each missing completed weekday window from Recorder."""
        local_tz = dt_util.get_default_time_zone()
        skip_days = known_days or set()
        trips: list[Trip] = []
        for offset in range(1, HISTORY_DAYS + 1):
            day = now.date() - timedelta(days=offset)
            if day.weekday() >= SATURDAY or day in skip_days:
                continue
            local_start = datetime.combine(day, stop.start, local_tz)
            start = dt_util.as_utc(local_start)
            end = dt_util.as_utc(datetime.combine(day, stop.end, local_tz))
            points, arrival_states = self._day_data(
                entity_id, start, end, log_id, speed_id, arrival_id
            )
            trip = None
            if arrival_states:
                arrival = reported_arrival(arrival_states, local_start)
                if arrival is not None:
                    trip = reported_trip(points, stop, arrival, direction)
            if trip is None:
                trip = completed_trip(points, stop, direction)
            if trip is not None:
                trips.append(trip)
            if len(trips) == MAX_TRIPS:
                break
        return trips

    def _day_data(  # noqa: PLR0913, PLR0917
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        log_id: str | None,
        speed_id: str | None,
        arrival_id: str | None,
    ) -> tuple[list[Point], list[State]]:
        """Query one service window at once and materialize bounded points."""
        from homeassistant.components.recorder.history import (  # noqa: PLC0415
            get_significant_states,
        )

        entity_ids = [
            item for item in (entity_id, log_id, speed_id, arrival_id) if item
        ]
        states = get_significant_states(
            self.hass,
            start,
            end,
            entity_ids,
            include_start_time_state=False,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=False,
        )
        locations = states.get(entity_id, [])
        speeds = states.get(speed_id, []) if speed_id else []
        logs = states.get(log_id, []) if log_id else []
        has_modern_attrs = any(
            "eta_log_time" in state.attributes for state in locations
        )
        source = (
            locations
            if has_modern_attrs or not (log_id and logs)
            else align_legacy_fixes(locations, logs, speeds)
        )
        points = list(recorder_points(source))
        arrival_states = states.get(arrival_id, []) if arrival_id else []
        return points, arrival_states


def reported_arrival(states: list[State], day: datetime) -> datetime | None:
    """Accept one new arrival value recorded promptly on the same local day."""
    arrivals = set()
    for state in states:
        try:
            arrival = datetime.combine(
                day.date(), time.fromisoformat(state.state), day.tzinfo
            )
        except ValueError:
            continue
        if timedelta(0) <= state.last_changed - arrival <= MAX_GAP:
            arrivals.add(arrival)
    return next(iter(arrivals)) if len(arrivals) == 1 else None


def align_legacy_fixes(
    locations: list[State], logs: list[State], speeds: list[State] | None = None
) -> Iterable[State]:
    """
    Use recorded GPS log times to recover stationary fixes from older versions.

    Legacy trackers did not change attributes while stopped. The companion log-time
    sensor still recorded fresh fixes. Allow one second for platform callback order.
    """
    timestamps = [state.last_updated for state in locations]
    speeds = speeds or []
    speed_times = [state.last_updated for state in speeds]
    for log in logs:
        index = bisect_right(timestamps, log.last_updated + timedelta(seconds=1)) - 1
        if index < 0:
            continue
        location = locations[index]
        if log.last_updated - location.last_updated > MAX_AGE:
            continue
        attributes = {**location.attributes, "eta_log_time": log.state}
        speed_index = (
            bisect_right(speed_times, log.last_updated + timedelta(seconds=1)) - 1
        )
        if speed_index >= 0 and attributes.get("eta_speed") is None:
            with suppress(ValueError):
                parsed_speed = float(speeds[speed_index].state)
                if math.isfinite(parsed_speed):
                    attributes["eta_speed"] = parsed_speed
        yield State(
            location.entity_id,
            location.state,
            attributes,
            last_updated=max(location.last_updated, log.last_updated),
        )
