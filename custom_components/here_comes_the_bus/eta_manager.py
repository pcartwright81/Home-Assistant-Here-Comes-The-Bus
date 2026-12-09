"""Manage ETA runtime state, estimation orchestration, and completion persistence."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARRIVAL_ESTIMATES,
    CONF_DIRECTIONS,
    CONF_INFER_STOP,
    CONF_STOP_ANNOUNCEMENTS,
    DEFAULT_ETA_OPTIONS,
    LOGGER,
    STORAGE_VERSION,
    eta_completed_storage_key,
)
from .eta import (
    DIRECTION_DEGREES,
    MAX_AGE,
    MAX_CLOCK_SKEW,
    MAX_GAP,
    Estimate,
    Journey,
    Point,
    Stop,
    completed_trip,
    reported_trip,
    street_name,
    valid_coordinates,
)
from .eta_archive import archive_key
from .eta_history import History

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import HCBConfigEntry, StudentData


def _decode_string_set(raw: object) -> set[str]:
    """Decode a persisted list of string keys, ignoring malformed values."""
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, str)}


@dataclass(frozen=True, slots=True)
class _EvaluationContext:
    """Grouped context for evaluating a single student's ETA update."""

    student: StudentData
    period: str
    stop: Stop
    now: datetime
    completion_key: str
    infer_stop: bool
    stop_announcements: bool
    override: float | None
    history: History


class ETAManager:
    """Coordinate per-student ETA journeys, history, and persisted completion state."""

    def __init__(self, hass: HomeAssistant, config_entry: HCBConfigEntry) -> None:
        """Initialize ETA tracking state for a config entry."""
        self.hass = hass
        self.config_entry = config_entry
        self.enabled = (
            config_entry.options.get(
                CONF_ARRIVAL_ESTIMATES, DEFAULT_ETA_OPTIONS[CONF_ARRIVAL_ESTIMATES]
            )
            is not False
        )
        self.history = History(hass, config_entry.entry_id) if self.enabled else None
        self._journeys: dict[str, Journey] = {}
        self._suppressed: set[str] = set()
        self._arrived: set[str] = set()
        self._reported: set[str] = set()
        self._reports: dict[str, time | None] = {}
        self._store = (
            Store(
                hass,
                STORAGE_VERSION,
                eta_completed_storage_key(config_entry.entry_id),
            )
            if self.enabled
            else None
        )
        self._day: date | None = None
        self._save_pending = False
        self._save_lock = asyncio.Lock()

    async def async_load_completion(self) -> None:
        """Restore today's completed visits so restarts cannot rearm alerts."""
        if self._store is None:
            return
        try:
            saved = await self._store.async_load()
        except OSError, HomeAssistantError:
            LOGGER.warning("Unable to read bus ETA completion state", exc_info=True)
            return
        if not isinstance(saved, dict):
            return
        today = dt_util.now().date()
        if saved.get("day") == today.isoformat():
            self._day = today
            self._arrived = _decode_string_set(saved.get("visits"))
            self._reported = _decode_string_set(saved.get("reported"))
            self._suppressed = _decode_string_set(saved.get("suppressed"))

    def reset_cycle(self, now: datetime) -> None:
        """Drop runtime state at the next local day."""
        if self._day != now.date():
            self._journeys.clear()
            self._suppressed.clear()
            self._arrived.clear()
            self._reported.clear()
            self._reports.clear()
            self._day = now.date()

    async def async_save_completion(
        self, now: datetime, *, retry: bool = False
    ) -> None:
        """Persist completion latches safely under a lock."""
        if self._store is None:
            return
        async with self._save_lock:
            if retry and not self._save_pending:
                return
            save_day = self._day or now.date()
            if save_day != now.date():
                self._save_pending = False
                return
            self._save_pending = True
            try:
                await self._store.async_save(
                    {
                        "day": save_day.isoformat(),
                        "visits": sorted(self._arrived),
                        "reported": sorted(self._reported),
                        "suppressed": sorted(self._suppressed),
                    }
                )
            except OSError, HomeAssistantError:
                LOGGER.warning(
                    "Unable to save bus ETA completion state; will retry next update",
                    exc_info=True,
                )
            else:
                self._save_pending = False

    async def async_flush_completion(self) -> None:
        """Flush any unsaved completion latches on unload."""
        if self._save_pending:
            await self.async_save_completion(dt_util.now(), retry=True)

    def _options(
        self, student: StudentData, period: str
    ) -> tuple[bool, bool, float | None]:
        """Resolve shared switches and this student's period-specific direction."""
        infer_stop = (
            self.config_entry.options.get(
                CONF_INFER_STOP, DEFAULT_ETA_OPTIONS[CONF_INFER_STOP]
            )
            is True
        )
        stop_announcements = (
            self.config_entry.options.get(
                CONF_STOP_ANNOUNCEMENTS, DEFAULT_ETA_OPTIONS[CONF_STOP_ANNOUNCEMENTS]
            )
            is True
        )
        raw_directions = self.config_entry.options.get(CONF_DIRECTIONS)
        student_directions = (
            raw_directions.get(student.student_id)
            if isinstance(raw_directions, dict)
            else None
        )
        raw_override = (
            student_directions.get(period)
            if isinstance(student_directions, dict)
            else None
        )
        override = (
            DIRECTION_DEGREES.get(raw_override)
            if isinstance(raw_override, str)
            else None
        )
        return infer_stop, stop_announcements, override

    def _apply_state(  # noqa: PLR0913
        self,
        student: StudentData,
        *,
        stop_eta: float | None = None,
        eta_status: str = "unknown",
        announcements_allowed: bool = False,
        eta_estimate: Estimate | None = None,
        eta_period: str | None = None,
        stop_visit_inferred: bool | None = None,
    ) -> None:
        """Apply all ETA fields to a student snapshot atomically."""
        student.stop_eta = stop_eta
        student.eta_status = eta_status
        student.eta_announcements_allowed = announcements_allowed
        student.eta_estimate = eta_estimate if eta_estimate is not None else Estimate()
        student.eta_period = eta_period
        student.stop_visit_inferred = stop_visit_inferred

    def set_done(
        self,
        student: StudentData,
        trips: int = 0,
        *,
        reported: bool = False,
        period: str | None = None,
    ) -> None:
        """Expose a latched completion separately from an unknown ETA."""
        self._apply_state(
            student,
            stop_eta=0.0,
            eta_status="done",
            announcements_allowed=False,
            eta_estimate=Estimate(
                source="reported_arrival" if reported else "inferred_stop",
                trips=trips,
                available_trips=trips,
                reason="completed",
            ),
            eta_period=period if period is not None else student.eta_period,
            stop_visit_inferred=None if reported else True,
        )

    def set_estimate(
        self,
        student: StudentData,
        result: Estimate,
        now: datetime | None = None,
        *,
        period: str | None = None,
        stop_visit_inferred: bool | None = None,
    ) -> None:
        """Publish the estimate while withholding divergent voice predictions."""
        current_time = now if now is not None else dt_util.now()
        minutes = result.minutes(current_time)
        final_estimate = (
            replace(result, reason="prediction_expired")
            if result.arrival is not None and minutes is None
            else result
        )
        status = "unknown"
        announcements = False
        if minutes is not None:
            status = (
                "projecting" if final_estimate.reason == "projected" else "tracking"
            )
            announcements = minutes > 0 and final_estimate.confidence not in (
                "divergent",
                "projected",
            )
        self._apply_state(
            student,
            stop_eta=minutes,
            eta_status=status,
            announcements_allowed=announcements,
            eta_estimate=final_estimate,
            eta_period=period if period is not None else student.eta_period,
            stop_visit_inferred=stop_visit_inferred,
        )

    def validate_position(
        self,
        student: StudentData,
        stop: Stop,
        now: datetime,
        *,
        moving: bool,
    ) -> Point | str:
        """Validate live telemetry and construct a Point or return a failure reason."""
        telemetry = student.telemetry
        stamp = telemetry.log_time
        if not moving or (
            stamp is not None and not stop.start <= stamp.time() <= stop.end
        ):
            return "outside_service_window"
        if telemetry.display_on_map is not True:
            return "gps_hidden"
        lat = telemetry.latitude
        lon = telemetry.longitude
        if (
            telemetry.latent is not False
            or lat is None
            or lon is None
            or not valid_coordinates(lat, lon)
        ):
            return "gps_invalid"
        if stamp is None:
            return "gps_stale"
        age = dt_util.as_utc(now) - dt_util.as_utc(stamp)
        if not -MAX_CLOCK_SKEW <= age <= MAX_AGE:
            return "gps_stale"
        return Point(stamp, lat, lon, telemetry.speed, street_name(telemetry.address))

    async def async_update_student(
        self,
        student: StudentData,
        *,
        moving: bool,
        period: str,
        now: datetime,
    ) -> None:
        """Compute the active trip countdown without exposing torn state."""
        if not self.enabled or self.history is None:
            return
        if "recorder" not in self.hass.config.components:
            self._apply_state(
                student, eta_estimate=Estimate(reason="recorder_disabled")
            )
            return
        self.reset_cycle(now)
        await self.async_save_completion(now, retry=True)
        resolved_period = self._resolve_period(student, period, now, moving=moving)
        stop = student.eta_stops.get(resolved_period)
        if stop is None:
            self._apply_state(student, eta_estimate=Estimate(reason="no_destination"))
            return
        infer_stop, stop_announcements, override = self._options(
            student, resolved_period
        )
        ctx = _EvaluationContext(
            student=student,
            period=resolved_period,
            stop=stop,
            now=now,
            completion_key=archive_key(student.student_id, resolved_period, stop),
            infer_stop=infer_stop,
            stop_announcements=stop_announcements,
            override=override,
            history=self.history,
        )
        position = self.validate_position(student, stop, now, moving=moving)
        if isinstance(position, Point) and ctx.completion_key not in self._reported:
            self._journeys.setdefault(ctx.completion_key, Journey()).record(position)
        await self._async_reported_completion(ctx)
        if ctx.completion_key in self._reported or (
            ctx.infer_stop and ctx.completion_key in self._arrived
        ):
            self.set_done(
                student,
                reported=ctx.completion_key in self._reported,
                period=ctx.period,
            )
            return
        suppressed = ctx.stop_announcements and ctx.completion_key in self._suppressed
        if isinstance(position, str):
            self._apply_state(
                student,
                eta_status="passed" if suppressed else "unknown",
                eta_estimate=Estimate(reason=position),
                eta_period=ctx.period,
            )
            return
        await self._async_evaluate_position(ctx, position)

    def _resolve_period(
        self, student: StudentData, period: str, now: datetime, *, moving: bool
    ) -> str:
        """Keep the most recently started stop period when outside moving hours."""
        if not moving:
            elapsed = [
                (stop.start, name)
                for name, stop in student.eta_stops.items()
                if stop.start <= now.time()
            ]
            if elapsed:
                return max(elapsed)[1]
        return period

    async def _async_evaluate_position(
        self, ctx: _EvaluationContext, point: Point
    ) -> None:
        """Match a validated GPS fix against history and publish the final ETA state."""
        journey = self._journeys.setdefault(ctx.completion_key, Journey())
        if (
            journey.visit.last is not None
            and point.timestamp < journey.visit.last.timestamp
        ):
            self._apply_state(
                ctx.student,
                eta_status="passed"
                if ctx.stop_announcements and ctx.completion_key in self._suppressed
                else "unknown",
                eta_estimate=Estimate(reason="gps_out_of_order"),
                eta_period=ctx.period,
            )
            return
        trips = await ctx.history.async_trips(
            ctx.student, ctx.period, ctx.stop, ctx.now, ctx.override
        )
        result, stopped, passed = journey.observe(point, ctx.stop, trips, ctx.override)
        inferred_flag = False if ctx.infer_stop else None
        if ctx.infer_stop and stopped:
            await self._async_inferred_completion(ctx, journey)
            self.set_done(ctx.student, len(trips), period=ctx.period)
            return
        if ctx.stop_announcements and (
            passed or ctx.completion_key in self._suppressed
        ):
            if ctx.completion_key not in self._suppressed:
                self._suppressed.add(ctx.completion_key)
                await self.async_save_completion(ctx.now)
            self._apply_state(
                ctx.student,
                eta_status="passed",
                eta_estimate=Estimate(
                    source="final_approach_passed",
                    trips=len(trips),
                    available_trips=len(trips),
                    reason="passed",
                ),
                eta_period=ctx.period,
                stop_visit_inferred=inferred_flag,
            )
            return
        self.set_estimate(
            ctx.student,
            result,
            now=ctx.now,
            period=ctx.period,
            stop_visit_inferred=inferred_flag,
        )

    async def _async_inferred_completion(
        self, ctx: _EvaluationContext, journey: Journey
    ) -> None:
        """Archive an inferred approach and persist its independent completion latch."""
        trip = completed_trip(journey.recorded, ctx.stop, ctx.override)
        if trip is not None:
            await ctx.history.async_remember(
                ctx.student, ctx.period, ctx.stop, ctx.now, trip
            )
        self._arrived.add(ctx.completion_key)
        if ctx.stop_announcements:
            self._suppressed.add(ctx.completion_key)
        await self.async_save_completion(ctx.now)

    async def _async_reported_completion(self, ctx: _EvaluationContext) -> None:
        """Require a new report and recent approach, never yesterday's time alone."""
        if ctx.completion_key in self._reported:
            return
        report = ctx.student.schedules[ctx.period].stop_arrival_time
        if ctx.completion_key not in self._reports:
            self._reports[ctx.completion_key] = report
            return
        if report is None or self._reports[ctx.completion_key] == report:
            return
        arrival = datetime.combine(ctx.now.date(), report, ctx.now.tzinfo)
        delta = dt_util.as_utc(ctx.now) - dt_util.as_utc(arrival)
        if delta > MAX_GAP:
            self._reports[ctx.completion_key] = report
            return
        journey = self._journeys.get(ctx.completion_key)
        if delta < -MAX_CLOCK_SKEW or journey is None:
            return
        trip = reported_trip(journey.recorded, ctx.stop, arrival, ctx.override)
        if trip is None:
            return
        self._reports[ctx.completion_key] = report
        self._reported.add(ctx.completion_key)
        await self.async_save_completion(ctx.now)
        await ctx.history.async_remember(
            ctx.student, ctx.period, ctx.stop, ctx.now, trip
        )
