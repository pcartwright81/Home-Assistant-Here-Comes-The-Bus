"""Coordinator file for Here comes the bus Home assistant integration."""

from __future__ import annotations

import asyncio
from calendar import SATURDAY
from datetime import datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import aiohttp
from hcb_soap_client import HcbApiError, HcbSoapClient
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
)
from .data import HCBConfigEntry, PeriodSchedule, StudentData, VehicleTelemetry
from .eta import Stop, valid_coordinates
from .eta_manager import ETAManager

if TYPE_CHECKING:
    from hcb_soap_client import StudentStop, VehicleLocation
    from homeassistant.core import HomeAssistant

    from .eta_history import History

MAX_CONCURRENT_REQUESTS = 4


class TimeOfDay(StrEnum):
    """Time of day identifiers from HCB service."""

    AM = "55632A13-35C5-4169-B872-F5ABDC25DF6A"
    MID = "27AADCA0-6D7E-4247-A80F-7847C448EEED"
    PM = "6E7A050E-0295-4200-8EDC-3611BB5DE1C1"


PERIOD_BY_TIME_OF_DAY: dict[str, str] = {
    TimeOfDay.AM: "am",
    TimeOfDay.MID: "mid",
    TimeOfDay.PM: "pm",
}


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
        options = getattr(config_entry, "options", None)
        interval = (
            options.get(CONF_UPDATE_INTERVAL) if isinstance(options, dict) else None
        )
        if interval is None:
            interval = config_entry.data.get(
                CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
            )
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
            always_update=False,
        )
        self._client = client
        self._school_id: str = ""
        self._parent_id: str = ""
        self.data: dict[str, StudentData] = {}
        self.eta = ETAManager(hass, config_entry)
        self._setup_just_completed = False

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

    async def _async_setup(self) -> None:
        """Initialize school/parent identifiers and discover student schedules once."""
        if self.eta_enabled:
            await self.eta.async_load_completion()
        try:
            if not self._school_id:
                async with asyncio.timeout(API_TIMEOUT_SECONDS):
                    self._school_id = await self._api_client.get_school_id(
                        self.config_entry.data[CONF_SCHOOL_CODE]
                    )
        except (HcbApiError, aiohttp.ClientError, TimeoutError, OSError) as err:
            msg = f"Unable to connect to Here Comes The Bus: {err}"
            raise UpdateFailed(msg) from err

        if not self._school_id:
            msg = "Invalid Here Comes The Bus school code"
            raise ConfigEntryAuthFailed(msg)

        try:
            async with asyncio.timeout(API_TIMEOUT_SECONDS):
                user_info = await self._api_client.get_parent_info(
                    self._school_id,
                    self.config_entry.data[CONF_USERNAME],
                    self.config_entry.data[CONF_PASSWORD],
                )
        except (HcbApiError, aiohttp.ClientError, TimeoutError, OSError) as err:
            msg = f"Unable to connect to Here Comes The Bus: {err}"
            raise UpdateFailed(msg) from err

        if not user_info or not user_info.account_id:
            msg = "Invalid Here Comes The Bus credentials"
            raise ConfigEntryAuthFailed(msg)

        self._parent_id = user_info.account_id
        students: dict[str, StudentData] = {
            student.student_id: (
                self.data[student.student_id].snapshot()
                if student.student_id in self.data
                else StudentData(student.first_name, student.student_id)
            )
            for student in user_info.students
        }
        active_tod = self._get_time_of_day_id(dt_util.now().time())
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        results = await asyncio.gather(
            *(
                self._async_load_student_schedule(
                    student, user_info.times, active_tod, semaphore
                )
                for student in students.values()
            )
        )
        if students and user_info.times and not any(results):
            msg = "Unable to load Here Comes The Bus schedules for any student"
            raise UpdateFailed(msg)
        self.data = students
        self._setup_just_completed = True
        LOGGER.debug("Initialization Complete")

    async def _async_load_student_schedule(
        self,
        student_data: StudentData,
        times: list[Any],
        active_tod: str,
        semaphore: asyncio.Semaphore,
    ) -> bool:
        """Load AM/MID/PM stop schedules for a single student with fault isolation."""
        fallback_location: VehicleLocation | None = None
        active_location_set = False
        succeeded = 0
        for time_of_day in times:
            try:
                async with semaphore, asyncio.timeout(API_TIMEOUT_SECONDS):
                    stop_response = await self._api_client.get_stop_info(
                        self._school_id,
                        self._parent_id,
                        student_data.student_id,
                        time_of_day.id,
                    )
            except ValueError as err:
                LOGGER.error(
                    "Failed fetching %s stops for %s: %s",
                    time_of_day.id,
                    student_data.student_id,
                    err,
                )
                continue
            except (HcbApiError, aiohttp.ClientError, TimeoutError, OSError) as err:
                LOGGER.warning(
                    "Temporary error fetching %s stops for %s: %s",
                    time_of_day.id,
                    student_data.student_id,
                    err,
                )
                continue

            succeeded += 1
            if (
                time_of_day.id == active_tod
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

            if time_of_day.id == TimeOfDay.MID:
                student_data.has_mid_stops = any(stop_response.student_stops)
                if not student_data.has_mid_stops:
                    continue
            try:
                self._update_stops(student_data, stop_response.student_stops)
            except ValueError as err:
                LOGGER.error(
                    "Invalid %s stop payload for %s: %s",
                    time_of_day.id,
                    student_data.student_id,
                    err,
                )
        if not active_location_set and fallback_location is not None:
            self._update_vehicle_location(student_data, fallback_location)
        return succeeded > 0

    async def _async_update_data(self) -> dict[str, StudentData]:
        """Refresh moving students concurrently and return fresh data snapshots."""
        now = dt_util.now()
        if self._setup_just_completed:
            self._setup_just_completed = False
            updated = {sid: student.snapshot() for sid, student in self.data.items()}
            for student in updated.values():
                await self._async_update_eta(student, now=now)
            return updated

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
            if moving:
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
                        snapshot.student_id,
                        err,
                    )
            else:
                period_name = self._period_name(now.time())
            await self._async_update_eta(
                snapshot, now=now, moving=moving, period=period_name
            )
            return student_id, snapshot

        pairs = await asyncio.gather(
            *(_refresh_student(sid, s) for sid, s in self.data.items())
        )
        if moving_attempted and moving_failed == moving_attempted:
            msg = "Unable to refresh Here Comes The Bus data for any active student"
            raise UpdateFailed(msg)
        return dict(pairs)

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
    ) -> tuple[str, TimeOfDay] | None:
        """Match the scheduled period window covering time_now."""
        windows: list[tuple[str, TimeOfDay]] = [("am", TimeOfDay.AM)]
        if student_data.has_mid_stops:
            windows.append(("mid", TimeOfDay.MID))
        windows.append(("pm", TimeOfDay.PM))
        for name, tod in windows:
            schedule = student_data.schedules[name]
            if schedule.start_time <= time_now <= schedule.end_time:
                return name, tod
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
        self, student_data: StudentData, stops: list[StudentStop]
    ) -> None:
        """Update student data with information from the provided stops."""
        if not stops:
            LOGGER.debug(
                "No stops assigned for student %s; skipping stop-time update",
                student_data.first_name,
            )
            return
        if any(stop.time_of_day_id != stops[0].time_of_day_id for stop in stops):
            msg = "Time of day must match for this function to work"
            raise ValueError(msg)
        period = PERIOD_BY_TIME_OF_DAY.get(stops[0].time_of_day_id)
        if period is None:
            msg = "Invalid time of day ID. Cannot update stops."
            raise ValueError(msg)
        if self.eta_enabled:
            self._update_eta_stop(student_data, stops)
        student_data.schedules[period] = PeriodSchedule(
            start_time=self._get_start_time(stops),
            end_time=self._get_end_time(stops),
            school_arrival_time=self._get_stop_time(stops, "School"),
            stop_arrival_time=self._get_stop_time(stops, "Stop"),
        )

    def _update_eta_stop(self, student: StudentData, stops: list[StudentStop]) -> None:
        """Keep destination identity separate from reported actual arrival times."""
        period = PERIOD_BY_TIME_OF_DAY.get(stops[0].time_of_day_id)
        if period is None:
            return
        destination = next((stop for stop in stops if stop.stop_type == "Stop"), None)
        if destination is None:
            student.eta_stops.pop(period, None)
            return
        if (
            isinstance(destination.latitude, bool)
            or isinstance(destination.longitude, bool)
            or not isinstance(destination.latitude, int | float)
            or not isinstance(destination.longitude, int | float)
            or not valid_coordinates(destination.latitude, destination.longitude)
        ):
            return
        student.eta_stops[period] = Stop(
            str(destination.stop_id),
            destination.latitude,
            destination.longitude,
            self._get_start_time(stops),
            self._get_end_time(stops),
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
        if self._is_am(check_time):
            return TimeOfDay.AM
        if self._is_mid(check_time):
            return TimeOfDay.MID
        return TimeOfDay.PM

    def _adjust_time(self, base_time: time, delta_minutes: int) -> time:
        """Adjust a time by delta_minutes, clamped to the same local day."""
        dummy_date = dt_util.now().date()
        adjusted = datetime.combine(dummy_date, base_time) + timedelta(
            minutes=delta_minutes
        )
        day_start = datetime.combine(dummy_date, time.min)
        day_end = datetime.combine(dummy_date, time(23, 59, 59))
        return min(max(adjusted, day_start), day_end).time()

    @property
    def _start_time_offset(self) -> int:
        """Return the configured start time offset in minutes."""
        for source in (
            getattr(self.config_entry, "options", None),
            getattr(self.config_entry, "data", None),
        ):
            if isinstance(source, dict) and CONF_START_TIME_OFFSET in source:
                try:
                    return int(source[CONF_START_TIME_OFFSET])
                except ValueError, TypeError:
                    pass
        return DEFAULT_START_TIME_OFFSET

    def _get_start_time(
        self, stops: list[StudentStop], delta_minutes: int | None = None
    ) -> time:
        earliest = min(stop.start_time for stop in stops)
        if delta_minutes is None:
            delta_minutes = self._start_time_offset
        return min(
            self._adjust_time(earliest, delta_minutes), self._get_end_time(stops)
        )

    def _get_end_time(self, stops: list[StudentStop]) -> time:
        latest = max(stop.start_time for stop in stops)
        return self._adjust_time(latest, 30)

    def _get_stop_time(self, stops: list[StudentStop], stop_type: str) -> time | None:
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
