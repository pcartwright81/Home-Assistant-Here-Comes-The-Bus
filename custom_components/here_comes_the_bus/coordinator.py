"""Coordinator file for Here comes the bus Home assistant integration."""

from __future__ import annotations

import asyncio
from calendar import SATURDAY
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import aiohttp
from hcb_soap_client import (
    HcbApiError,
    HcbParseError,
    HcbSoapClient,
    HcbStatusError,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    API_TIMEOUT_SECONDS,
    CONF_SCHOOL_CODE,
    CONF_START_TIME_OFFSET,
    CONF_UPDATE_INTERVAL,
    DEFAULT_START_TIME_OFFSET,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LOGGER,
    MAX_START_TIME_OFFSET,
    MAX_UPDATE_INTERVAL,
    MIN_START_TIME_OFFSET,
    MIN_UPDATE_INTERVAL,
    TRANSIENT_ERRORS,
    read_clamped_int,
)
from .data import HCBConfigEntry, PeriodSchedule, StudentData, VehicleTelemetry
from .eta import Stop, valid_coordinates
from .eta_manager import ETAManager

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    from hcb_soap_client import StopResponse, StudentStop, VehicleLocation
    from homeassistant.core import HomeAssistant

    from .eta_history import History

MAX_CONCURRENT_REQUESTS = 4
IDLE_UPDATE_INTERVAL = timedelta(minutes=15)
SCHEDULE_RETRY_INTERVAL = timedelta(minutes=15)
SCHEDULE_REFRESH_LEAD_MINUTES = 60
DEFAULT_SCHEDULE_REFRESH_TIME = time(5, 0)
_REF_DATE = date(2000, 1, 1)
_REDACT_VISIBLE_CHARS = 4


def _redact_id(value: str) -> str:
    """Return a redacted identifier safe for warning/error logs."""
    if len(value) <= _REDACT_VISIBLE_CHARS:
        return "***"
    return f"...{value[-_REDACT_VISIBLE_CHARS:]}"


class TimeOfDay(StrEnum):
    """Default time of day identifiers from HCB service."""

    AM = HcbSoapClient.AM_ID
    MID = HcbSoapClient.MID_ID
    PM = HcbSoapClient.PM_ID


async def _async_call_setup[T](coro: Awaitable[T], auth_message: str) -> T:
    """Run a setup SOAP call, separating connectivity errors from auth rejections."""
    try:
        async with asyncio.timeout(API_TIMEOUT_SECONDS):
            return await coro
    except HcbStatusError as err:
        if err.api_status_code is not None:
            raise ConfigEntryAuthFailed(auth_message) from err
        msg = f"Unable to connect to Here Comes The Bus: {err}"
        raise UpdateFailed(msg) from err
    except ValueError as err:
        raise ConfigEntryAuthFailed(auth_message) from err
    except (*TRANSIENT_ERRORS, HcbParseError, HcbApiError) as err:
        msg = f"Unable to connect to Here Comes The Bus: {err}"
        raise UpdateFailed(msg) from err


class HCBDataCoordinator(DataUpdateCoordinator[dict[str, StudentData]]):
    """Define a data coordinator."""

    config_entry: HCBConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: HCBConfigEntry,
        client: HcbSoapClient | None = None,
    ) -> None:
        """Initialize the coordinator."""
        interval = read_clamped_int(
            config_entry,
            CONF_UPDATE_INTERVAL,
            DEFAULT_UPDATE_INTERVAL,
            MIN_UPDATE_INTERVAL,
            MAX_UPDATE_INTERVAL,
        )
        self._base_update_interval = timedelta(seconds=interval)
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=self._base_update_interval,
            always_update=False,
        )
        self._client = client
        self._school_id: str = ""
        self._parent_id: str = ""
        self.data: dict[str, StudentData] = {}
        self.eta = ETAManager(hass, config_entry)
        self._setup_just_completed = False
        self._schedule_day: date | None = None
        self._schedules_incomplete = False
        self._schedule_retry_after: datetime | None = None
        self._known_active_students: set[str] = set()
        self._period_to_tod_id: dict[str, str] = {
            "am": TimeOfDay.AM,
            "mid": TimeOfDay.MID,
            "pm": TimeOfDay.PM,
        }
        self._tod_id_to_period: dict[str, str] = {
            tod_id.casefold(): period
            for period, tod_id in self._period_to_tod_id.items()
        }

    @property
    def _api_client(self) -> HcbSoapClient:
        """Return the injected SOAP client, falling back to entry runtime_data."""
        if self._client is not None:
            return self._client
        return self.config_entry.runtime_data.client

    @property
    def eta_enabled(self) -> bool:
        """Return whether arrival estimates are enabled."""
        return self.eta.enabled

    @property
    def eta_history(self) -> History | None:
        """Return the ETA history loader when estimates are enabled."""
        return self.eta.history

    def _register_time_of_day_ids(self, times: Sequence[Any]) -> None:
        """Map district-reported TimeOfDay entries, preferring exact over suffix."""
        exact_matched: set[str] = set()
        for entry in times:
            tod_id = getattr(entry, "id", None)
            if not isinstance(tod_id, str) or not tod_id:
                continue
            name = getattr(entry, "name", None)
            period: str | None = None
            is_exact = False
            if isinstance(name, str):
                lowered = name.strip().lower()
                for candidate in ("am", "mid", "pm"):
                    if lowered == candidate:
                        period, is_exact = candidate, True
                        break
                    if lowered.endswith(f"_{candidate}"):
                        period = candidate
            if period is None:
                period = self._tod_id_to_period.get(tod_id.casefold())
            if period is not None:
                self._tod_id_to_period[tod_id.casefold()] = period
                if is_exact or period not in exact_matched:
                    self._period_to_tod_id[period] = tod_id
                    if is_exact:
                        exact_matched.add(period)

    def _resolve_period_for_tod(self, tod_id: str) -> str | None:
        """Resolve a TimeOfDay ID to a canonical period name case-insensitively."""
        return self._tod_id_to_period.get(tod_id.casefold())

    async def _async_fetch_schedules(self, now: datetime) -> dict[str, StudentData]:
        """Fetch account metadata and stop schedules for all students."""
        if not self._school_id:
            self._school_id = await _async_call_setup(
                self._api_client.get_school_id(
                    self.config_entry.data[CONF_SCHOOL_CODE]
                ),
                "Invalid Here Comes The Bus school code",
            )
        if not self._school_id:
            msg = "Invalid Here Comes The Bus school code"
            raise ConfigEntryAuthFailed(msg)

        user_info = await _async_call_setup(
            self._api_client.get_parent_info(
                self._school_id,
                self.config_entry.data[CONF_USERNAME],
                self.config_entry.data[CONF_PASSWORD],
            ),
            "Invalid Here Comes The Bus credentials",
        )
        if not user_info or not user_info.account_id:
            msg = "Invalid Here Comes The Bus credentials"
            raise ConfigEntryAuthFailed(msg)

        self._parent_id = user_info.account_id
        self._register_time_of_day_ids(user_info.times)
        canonical_times: list[Any] = []
        seen_periods: set[str] = set()
        for tod in user_info.times:
            tod_id = getattr(tod, "id", None)
            if not isinstance(tod_id, str):
                continue
            period = self._resolve_period_for_tod(tod_id)
            if (
                period is not None
                and period not in seen_periods
                and tod_id.casefold() == self._period_to_tod_id[period].casefold()
            ):
                canonical_times.append(tod)
                seen_periods.add(period)
        students: dict[str, StudentData] = {
            student.student_id: (
                self.data[student.student_id].snapshot()
                if student.student_id in self.data
                else StudentData(student.first_name, student.student_id)
            )
            for student in user_info.students
        }
        active_tod = self._get_time_of_day_id(now.time())
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        results = await asyncio.gather(
            *(
                self._async_load_student_schedule(
                    student, canonical_times, active_tod, semaphore
                )
                for student in students.values()
            )
        )
        if students and canonical_times and not any(ok for ok, _, _ in results):
            msg = "Unable to load Here Comes The Bus schedules for any student"
            raise UpdateFailed(msg)
        for student_id, (_, _, has_stops) in zip(students, results, strict=True):
            if has_stops:
                self._known_active_students.add(student_id)
        missing_stops = bool(
            students
            and canonical_times
            and (
                not any(has_stops for _, _, has_stops in results)
                or any(
                    student_id in self._known_active_students and not has_stops
                    for student_id, (_, _, has_stops) in zip(
                        students, results, strict=True
                    )
                )
            )
        )
        self._schedule_day = now.date()
        self._schedules_incomplete = bool(
            students
            and canonical_times
            and (not all(full for _, full, _ in results) or missing_stops)
        )
        self._schedule_retry_after = (
            now + SCHEDULE_RETRY_INTERVAL if self._schedules_incomplete else None
        )
        return students

    async def _async_setup(self) -> None:
        """Initialize school/parent identifiers and discover student schedules once."""
        if self.eta_enabled:
            await self.eta.async_load_completion()
        self.data = await self._async_fetch_schedules(dt_util.now())
        self._setup_just_completed = True
        LOGGER.debug("Initialization Complete")

    async def _async_load_student_schedule(
        self,
        student_data: StudentData,
        times: Sequence[Any],
        active_tod: str,
        semaphore: asyncio.Semaphore,
    ) -> tuple[bool, bool, bool]:
        """Load AM/MID/PM stop schedules concurrently with fault isolation."""
        redacted_student = _redact_id(student_data.student_id)
        prev_has_mid_stops = student_data.has_mid_stops

        async def _fetch_period(time_of_day: Any) -> StopResponse | None:
            try:
                async with semaphore, asyncio.timeout(API_TIMEOUT_SECONDS):
                    return await self._api_client.get_stop_info(
                        self._school_id,
                        self._parent_id,
                        student_data.student_id,
                        time_of_day.id,
                    )
            except ValueError as err:
                LOGGER.error(
                    "Failed fetching %s stops for %s: %s",
                    time_of_day.id,
                    redacted_student,
                    err,
                )
            except (HcbApiError, aiohttp.ClientError, TimeoutError, OSError) as err:
                LOGGER.warning(
                    "Temporary error fetching %s stops for %s: %s",
                    time_of_day.id,
                    redacted_student,
                    err,
                )
            return None

        responses = await asyncio.gather(*(_fetch_period(tod) for tod in times))
        fallback_location: VehicleLocation | None = None
        active_location_set = False
        fetched = 0
        valid = 0
        loaded_stops = False
        for time_of_day, stop_response in zip(times, responses, strict=True):
            if stop_response is None:
                continue
            fetched += 1
            if (
                time_of_day.id.casefold() == active_tod.casefold()
                and stop_response.vehicle_location is not None
            ):
                self._update_vehicle_location(
                    student_data, stop_response.vehicle_location
                )
                active_location_set = True
            elif (
                fallback_location is None and stop_response.vehicle_location is not None
            ):
                fallback_location = stop_response.vehicle_location

            period = self._resolve_period_for_tod(time_of_day.id)
            if period == "mid":
                student_data.has_mid_stops = any(stop_response.student_stops)
            if not stop_response.student_stops:
                if period is not None:
                    student_data.schedules[period] = replace(
                        student_data.schedules[period],
                        has_stops=False,
                        school_arrival_time=None,
                        stop_arrival_time=None,
                    )
                    student_data.eta_stops.pop(period, None)
                valid += 1
                continue
            try:
                self._update_stops(student_data, stop_response.student_stops)
            except ValueError as err:
                LOGGER.error(
                    "Invalid %s stop payload for %s: %s",
                    time_of_day.id,
                    redacted_student,
                    err,
                )
            else:
                valid += 1
                loaded_stops = True
        if not loaded_stops and student_data.student_id in self._known_active_students:
            student_data.has_mid_stops = prev_has_mid_stops
        if not active_location_set and fallback_location is not None:
            self._update_vehicle_location(student_data, fallback_location)
        return fetched > 0, valid == len(times), loaded_stops

    def _schedule_refresh_time(self) -> time:
        """Return the local time when daily schedule refresh should begin."""
        starts = [
            student.schedules[period].start_time
            for student in self.data.values()
            for period in (
                ("am", "mid", "pm") if student.has_mid_stops else ("am", "pm")
            )
            if student.schedules[period].has_stops
        ]
        if starts:
            return self._adjust_time(min(starts), -SCHEDULE_REFRESH_LEAD_MINUTES)
        return DEFAULT_SCHEDULE_REFRESH_TIME

    def _adjust_update_interval(
        self, students: dict[str, StudentData], now: datetime
    ) -> None:
        """Use configured polling interval while active; back off when idle."""
        if any(self._student_is_moving(student, now) for student in students.values()):
            self.update_interval = self._base_update_interval
            return
        if now.weekday() < SATURDAY:
            upcoming = [
                student.schedules[period].start_time
                for student in students.values()
                for period in (
                    ("am", "mid", "pm") if student.has_mid_stops else ("am", "pm")
                )
                if student.schedules[period].has_stops
                and student.schedules[period].start_time > now.time()
            ]
            if upcoming:
                next_start = datetime.combine(now.date(), min(upcoming), now.tzinfo)
                wait = dt_util.as_utc(next_start) - dt_util.as_utc(now)
                if wait > timedelta(0):
                    self.update_interval = max(
                        self._base_update_interval, min(IDLE_UPDATE_INTERVAL, wait)
                    )
                    return
        self.update_interval = max(self._base_update_interval, IDLE_UPDATE_INTERVAL)

    async def _async_maybe_refresh_schedules(
        self, now: datetime
    ) -> tuple[dict[str, StudentData], bool, bool]:
        """Refresh schedules before the weekday morning window or on retry."""
        if self._schedule_day is None or now.weekday() >= SATURDAY:
            return self.data, False, False
        if self._schedule_retry_after is not None and now < self._schedule_retry_after:
            return self.data, False, False
        is_new_day = now.date() > self._schedule_day
        if not (is_new_day or self._schedules_incomplete):
            return self.data, False, False
        if is_new_day and now.time() < self._schedule_refresh_time():
            return self.data, False, False
        try:
            refreshed = await self._async_fetch_schedules(now)
        except UpdateFailed as err:
            self._schedule_retry_after = now + SCHEDULE_RETRY_INTERVAL
            LOGGER.warning("Schedule refresh failed; using cached schedules: %s", err)
            return self.data, False, False
        old_shape = {(sid, s.has_mid_stops) for sid, s in self.data.items()}
        new_shape = {(sid, s.has_mid_stops) for sid, s in refreshed.items()}
        return (
            refreshed,
            True,
            not self._schedules_incomplete and old_shape != new_shape,
        )

    async def _async_update_data(self) -> dict[str, StudentData]:
        """Refresh moving students concurrently and return fresh data snapshots."""
        now = dt_util.now()
        if self._setup_just_completed:
            self._setup_just_completed = False
            updated = {sid: student.snapshot() for sid, student in self.data.items()}
            for student in updated.values():
                await self._async_update_eta(student, now=now)
            self._adjust_update_interval(updated, now)
            return updated

        (
            source_data,
            refreshed_schedules,
            needs_reload,
        ) = await self._async_maybe_refresh_schedules(now)
        if needs_reload:
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            return source_data

        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        moving_attempted = 0
        moving_failed = 0

        async def _refresh_student(
            student_id: str, current: StudentData
        ) -> tuple[str, StudentData]:
            nonlocal moving_attempted, moving_failed
            snapshot = current.snapshot()
            active = (
                self._active_period(snapshot, now.time())
                if self._student_is_moving(snapshot, now)
                else None
            )
            moving = active is not None
            if moving and not refreshed_schedules:
                moving_attempted += 1
                period_name, tod_id = active
                try:
                    async with semaphore, asyncio.timeout(API_TIMEOUT_SECONDS):
                        stops = await self._api_client.get_stop_info(
                            self._school_id,
                            self._parent_id,
                            snapshot.student_id,
                            tod_id,
                        )
                    candidate = snapshot.snapshot()
                    self._update_vehicle_location(candidate, stops.vehicle_location)
                    self._update_stops(candidate, stops.student_stops)
                    snapshot = candidate
                except (
                    HcbApiError,
                    aiohttp.ClientError,
                    TimeoutError,
                    OSError,
                    ValueError,
                ) as err:
                    moving_failed += 1
                    LOGGER.warning(
                        "Unable to refresh bus data for %s: %s",
                        _redact_id(snapshot.student_id),
                        err,
                    )
            else:
                period_name = (
                    active[0] if active is not None else self._period_name(now.time())
                )
            await self._async_update_eta(
                snapshot, now=now, moving=moving, period=period_name
            )
            return student_id, snapshot

        pairs = await asyncio.gather(
            *(_refresh_student(sid, s) for sid, s in source_data.items())
        )
        if moving_attempted and moving_failed == moving_attempted:
            self.update_interval = self._base_update_interval
            msg = "Unable to refresh Here Comes The Bus data for any active student"
            raise UpdateFailed(msg)
        updated = dict(pairs)
        self._adjust_update_interval(updated, now)
        return updated

    async def _async_update_eta(
        self,
        student: StudentData,
        *,
        now: datetime | None = None,
        moving: bool | None = None,
        period: str | None = None,
    ) -> None:
        """Delegate ETA update for a student snapshot to ETAManager."""
        current_time = now if now is not None else dt_util.now()
        active = (
            self._active_period(student, current_time.time())
            if current_time.weekday() < SATURDAY
            else None
        )
        is_moving = moving if moving is not None else active is not None
        resolved_period = (
            period
            if period is not None
            else (
                active[0]
                if active is not None
                else self._period_name(current_time.time())
            )
        )
        await self.eta.async_update_student(
            student, moving=is_moving, period=resolved_period, now=current_time
        )

    def _active_period(
        self, student_data: StudentData, time_now: time
    ) -> tuple[str, str] | None:
        """Match the scheduled period window covering time_now."""
        windows = ("am", "mid", "pm") if student_data.has_mid_stops else ("am", "pm")
        for name in windows:
            schedule = student_data.schedules[name]
            if (
                schedule.has_stops
                and schedule.start_time <= time_now <= schedule.end_time
            ):
                return name, self._period_to_tod_id[name]
        return None

    def _student_is_moving(
        self, student_data: StudentData, now: datetime | None = None
    ) -> bool:
        """Check to see if the student should be moving on the bus."""
        dt_now = now if now is not None else dt_util.now()
        if dt_now.weekday() >= SATURDAY:
            return False
        return self._active_period(student_data, dt_now.time()) is not None

    def _localize_log_time(self, log_time: datetime | None) -> datetime | None:
        """Attach or convert log_time into the local HA timezone safely."""
        if log_time is None:
            return None
        if log_time.tzinfo is not None:
            return dt_util.as_local(log_time)
        return log_time.replace(tzinfo=dt_util.get_default_time_zone())

    def _update_vehicle_location(
        self, student_data: StudentData, vehicle_location: VehicleLocation | None
    ) -> None:
        """Update student data with the provided vehicle location information."""
        student_data.telemetry = (
            VehicleTelemetry(
                address=vehicle_location.address,
                bus_name=vehicle_location.name,
                display_on_map=vehicle_location.display_on_map,
                heading=vehicle_location.heading,
                ignition=vehicle_location.ignition,
                latent=vehicle_location.latent,
                latitude=vehicle_location.latitude,
                longitude=vehicle_location.longitude,
                log_time=self._localize_log_time(vehicle_location.log_time),
                message_code=vehicle_location.message_code,
                speed=vehicle_location.speed,
            )
            if vehicle_location
            else VehicleTelemetry()
        )

    def _update_stops(
        self, student_data: StudentData, stops: Sequence[StudentStop]
    ) -> None:
        """Update student data with information from the provided stops."""
        if not stops:
            LOGGER.debug("No stops assigned for student; skipping stop-time update")
            return
        first_tod = stops[0].time_of_day_id.casefold()
        if any(stop.time_of_day_id.casefold() != first_tod for stop in stops):
            msg = "Time of day must match for this function to work"
            raise ValueError(msg)
        period = self._resolve_period_for_tod(stops[0].time_of_day_id)
        if period is None:
            msg = "Invalid time of day ID. Cannot update stops."
            raise ValueError(msg)
        start_time = self._get_start_time(stops)
        end_time = self._get_end_time(stops)
        if self.eta_enabled:
            self._update_eta_stop(
                student_data, stops, window=(period, start_time, end_time)
            )
        student_data.schedules[period] = PeriodSchedule(
            start_time=start_time,
            end_time=end_time,
            school_arrival_time=self._get_stop_time(stops, "School"),
            stop_arrival_time=self._get_stop_time(stops, "Stop"),
            has_stops=True,
        )

    def _update_eta_stop(
        self,
        student: StudentData,
        stops: Sequence[StudentStop],
        window: tuple[str, time, time] | None = None,
    ) -> None:
        """Keep destination identity separate from reported actual arrival times."""
        period = (
            window[0]
            if window is not None
            else self._resolve_period_for_tod(stops[0].time_of_day_id)
        )
        if period is None:
            return
        destination = next((stop for stop in stops if stop.stop_type == "Stop"), None)
        if destination is None:
            student.eta_stops.pop(period, None)
            return
        stop_id = (
            str(destination.stop_id).strip() if destination.stop_id is not None else ""
        )
        if (
            not stop_id
            or isinstance(destination.latitude, bool)
            or isinstance(destination.longitude, bool)
            or not isinstance(destination.latitude, int | float)
            or not isinstance(destination.longitude, int | float)
            or not valid_coordinates(destination.latitude, destination.longitude)
        ):
            student.eta_stops.pop(period, None)
            return
        start_time = window[1] if window is not None else self._get_start_time(stops)
        end_time = window[2] if window is not None else self._get_end_time(stops)
        student.eta_stops[period] = Stop(
            stop_id,
            destination.latitude,
            destination.longitude,
            start_time,
            end_time,
        )

    def _period_name(self, check_time: time) -> str:
        """Return 'am', 'mid', or 'pm' for a local time."""
        if self._is_am(check_time):
            return "am"
        if self._is_mid(check_time):
            return "mid"
        return "pm"

    def _get_time_of_day_id(self, check_time: time) -> str:
        """Get the time of day ID based on the given time."""
        return self._period_to_tod_id[self._period_name(check_time)]

    def _adjust_time(self, base_time: time, delta_minutes: int) -> time:
        """Adjust a time by delta_minutes, clamped to the same local day."""
        adjusted = datetime.combine(_REF_DATE, base_time) + timedelta(
            minutes=delta_minutes
        )
        day_start = datetime.combine(_REF_DATE, time.min)
        day_end = datetime.combine(_REF_DATE, time(23, 59, 59))
        return min(max(adjusted, day_start), day_end).time()

    @property
    def _start_time_offset(self) -> int:
        """Return the configured start time offset in minutes."""
        return read_clamped_int(
            self.config_entry,
            CONF_START_TIME_OFFSET,
            DEFAULT_START_TIME_OFFSET,
            MIN_START_TIME_OFFSET,
            MAX_START_TIME_OFFSET,
        )

    def _valid_start_times(self, stops: Sequence[StudentStop]) -> list[time]:
        """Return non-null stop start times or raise ValueError if none exist."""
        start_times = [stop.start_time for stop in stops if stop.start_time is not None]
        if not start_times:
            msg = "No valid stop start times in stop payload."
            raise ValueError(msg)
        return start_times

    def _get_start_time(
        self, stops: Sequence[StudentStop], delta_minutes: int | None = None
    ) -> time:
        earliest = min(self._valid_start_times(stops))
        if delta_minutes is None:
            delta_minutes = self._start_time_offset
        return min(
            self._adjust_time(earliest, delta_minutes), self._get_end_time(stops)
        )

    def _get_end_time(self, stops: Sequence[StudentStop]) -> time:
        latest = max(self._valid_start_times(stops))
        return self._adjust_time(latest, 30)

    def _get_stop_time(
        self, stops: Sequence[StudentStop], stop_type: str
    ) -> time | None:
        match = next((stop for stop in stops if stop.stop_type == stop_type), None)
        return self._fix_time(match.arrival_time) if match is not None else None

    def _is_am(self, check_time: time) -> bool:
        """Return True if the time is between midnight and 10:00 AM, False otherwise."""
        return time(0) <= check_time < time(10)

    def _is_mid(self, check_time: time) -> bool:
        """Return True if the time is between 10:00 AM and 1:30 PM, False otherwise."""
        return time(10) <= check_time < time(13, 30)

    def _fix_time(self, input_time: time | None) -> time | None:
        """
        Make the time better for a sensor.

        If input_time is None or 00:00:00, return None.
        Otherwise, return input_time with microseconds set to 0.
        """
        if input_time is None or input_time == time(0):
            return None
        return input_time.replace(microsecond=0)
