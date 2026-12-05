"""Manage ETA runtime state, estimation orchestration, and completion persistence."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARRIVAL_ESTIMATES,
    CONF_DIRECTIONS,
    CONF_INFER_STOP,
    CONF_STOP_ANNOUNCEMENTS,
    DEFAULT_ETA_OPTIONS,
    DOMAIN,
    LOGGER,
)
from .eta import (
    DIRECTION_DEGREES,
    MAX_AGE,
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
from .eta_history import History

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import HCBConfigEntry, StudentData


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
        self._journeys: dict[tuple, Journey] = {}
        self._suppressed: set[str] = set()
        self._arrived: set[str] = set()
        self._reported: set[str] = set()
        self._reports: dict[str, time | None] = {}
        self._store = (
            Store(hass, 1, f"{DOMAIN}.eta_completed.{config_entry.entry_id}")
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
            saved = await self._store.async_load() or {}
        except OSError:
            LOGGER.warning("Unable to read bus ETA completion state", exc_info=True)
            return
        today = dt_util.now().date()
        if saved.get("day") == today.isoformat():
            self._day = today
            self._arrived = set(saved.get("visits", []))
            self._reported = set(saved.get("reported", []))
            self._suppressed = set(saved.get("suppressed", []))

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
            self._save_pending = True
            try:
                await self._store.async_save(
                    {
                        "day": now.date().isoformat(),
                        "visits": sorted(self._arrived),
                        "reported": sorted(self._reported),
                        "suppressed": sorted(self._suppressed),
                    }
                )
            except OSError:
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
        override = DIRECTION_DEGREES.get(
            self.config_entry.options.get(CONF_DIRECTIONS, {})
            .get(student.student_id, {})
            .get(period)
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

    def position_reason(
        self,
        student: StudentData,
        stop: Stop,
        now: datetime,
        *,
        moving: bool,
    ) -> str | None:
        """Distinguish service, visibility, validity, and freshness failures."""
        stamp = student.log_time
        if not moving or (
            stamp is not None and not stop.start <= stamp.time() <= stop.end
        ):
            return "outside_service_window"
        if student.display_on_map is not True:
            return "gps_hidden"
        if (
            student.latent is not False
            or student.latitude is None
            or student.longitude is None
            or not valid_coordinates(student.latitude, student.longitude)
        ):
            return "gps_invalid"
        if stamp is None or not timedelta(0) <= now - stamp <= MAX_AGE:
            return "gps_stale"
        return None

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
        key = (student.student_id, resolved_period, stop)
        completion_key = json.dumps(
            (
                student.student_id,
                resolved_period,
                stop.stop_id,
                stop.latitude,
                stop.longitude,
            )
        )
        infer_stop, stop_announcements, override = self._options(
            student, resolved_period
        )
        await self._async_reported_completion(
            student, resolved_period, stop, now, completion_key, key, override
        )
        if completion_key in self._reported or (
            infer_stop and completion_key in self._arrived
        ):
            self.set_done(
                student,
                reported=completion_key in self._reported,
                period=resolved_period,
            )
            return
        suppressed = stop_announcements and completion_key in self._suppressed
        reason = self.position_reason(student, stop, now, moving=moving)
        if reason is not None:
            self._apply_state(
                student,
                eta_status="passed" if suppressed else "unknown",
                eta_estimate=Estimate(reason=reason),
                eta_period=resolved_period,
            )
            return
        await self._async_evaluate_position(
            student,
            period=resolved_period,
            stop=stop,
            now=now,
            key=key,
            completion_key=completion_key,
            infer_stop=infer_stop,
            stop_announcements=stop_announcements,
            override=override,
        )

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

    async def _async_evaluate_position(  # noqa: PLR0913
        self,
        student: StudentData,
        *,
        period: str,
        stop: Stop,
        now: datetime,
        key: tuple,
        completion_key: str,
        infer_stop: bool,
        stop_announcements: bool,
        override: float | None,
    ) -> None:
        """Match a validated GPS fix against history and publish the final ETA state."""
        point = Point(
            student.log_time,  # type: ignore[arg-type]
            student.latitude,  # type: ignore[arg-type]
            student.longitude,  # type: ignore[arg-type]
            student.speed,
            street_name(student.address),
        )
        journey = self._journeys.setdefault(key, Journey())
        if (
            journey.visit.last is not None
            and point.timestamp < journey.visit.last.timestamp
        ):
            self._apply_state(
                student,
                eta_status="passed"
                if stop_announcements and completion_key in self._suppressed
                else "unknown",
                eta_estimate=Estimate(reason="gps_out_of_order"),
                eta_period=period,
            )
            return
        trips = await self.history.async_trips(student, period, stop, now, override)
        result, stopped, passed = journey.observe(point, stop, trips, override)
        inferred_flag = False if infer_stop else None
        if infer_stop and stopped:
            await self._async_inferred_completion(
                student,
                period,
                stop,
                now,
                journey,
                override,
                completion_key,
                suppress=stop_announcements,
            )
            self.set_done(student, len(trips), period=period)
            return
        if stop_announcements and (passed or completion_key in self._suppressed):
            if completion_key not in self._suppressed:
                self._suppressed.add(completion_key)
                await self.async_save_completion(now)
            self._apply_state(
                student,
                eta_status="passed",
                eta_estimate=Estimate(
                    source="final_approach_passed",
                    trips=len(trips),
                    available_trips=len(trips),
                    reason="passed",
                ),
                eta_period=period,
                stop_visit_inferred=inferred_flag,
            )
            return
        self.set_estimate(
            student,
            result,
            now=now,
            period=period,
            stop_visit_inferred=inferred_flag,
        )

    async def _async_inferred_completion(  # noqa: PLR0913, PLR0917
        self,
        student: StudentData,
        period: str,
        stop: Stop,
        now: datetime,
        journey: Journey,
        direction: float | None,
        completion_key: str,
        *,
        suppress: bool,
    ) -> None:
        """Archive an inferred approach and persist its independent completion latch."""
        trip = completed_trip(journey.recorded, stop, direction)
        if trip is not None and self.history is not None:
            await self.history.async_remember(
                student, period, stop, now, trip, direction
            )
        self._arrived.add(completion_key)
        if suppress:
            self._suppressed.add(completion_key)
        await self.async_save_completion(now)

    async def _async_reported_completion(  # noqa: PLR0913, PLR0917
        self,
        student: StudentData,
        period: str,
        stop: Stop,
        now: datetime,
        completion_key: str,
        journey_key: tuple,
        direction: float | None,
    ) -> None:
        """Require a new report and recent approach, never yesterday's time alone."""
        if completion_key in self._reported:
            return
        report = getattr(student, f"{period}_stop_arrival_time")
        changed = (
            completion_key in self._reports and self._reports[completion_key] != report
        )
        self._reports[completion_key] = report
        if not changed or report is None:
            return
        arrival = datetime.combine(now.date(), report, now.tzinfo)
        journey = self._journeys.get(journey_key)
        if journey is None or not timedelta(0) <= now - arrival <= MAX_GAP:
            return
        trip = reported_trip(journey.recorded, stop, arrival, direction)
        if trip is None:
            return
        self._reported.add(completion_key)
        await self.async_save_completion(now)
        if self.history is not None:
            await self.history.async_remember(
                student, period, stop, now, trip, direction
            )
