"""Custom types for here comes the bus."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import time
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry

if TYPE_CHECKING:
    from datetime import datetime

    from hcb_soap_client import HcbSoapClient
    from homeassistant.loader import Integration

    from .coordinator import HCBDataCoordinator
    from .eta import Estimate, Stop

type HCBConfigEntry = ConfigEntry[HCBData]


@dataclass
class HCBData:
    """Data for the Here comes the bus integration."""

    client: HcbSoapClient
    coordinator: HCBDataCoordinator
    integration: Integration


@dataclass(frozen=True, slots=True)
class PeriodSchedule:
    """Schedule window and reported arrival times for one service period."""

    start_time: time
    end_time: time
    school_arrival_time: time | None = None
    stop_arrival_time: time | None = None
    has_stops: bool = True


@dataclass(frozen=True, slots=True)
class VehicleTelemetry:
    """Live telemetry snapshot reported for a student's assigned bus."""

    bus_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    log_time: datetime | None = None
    ignition: bool | None = None
    latent: bool | None = None
    heading: str | None = None
    speed: int | None = None
    address: str | None = None
    message_code: int | None = None
    display_on_map: bool | None = None


def default_schedules() -> dict[str, PeriodSchedule]:
    """Return default service windows for AM, MID, and PM periods."""
    return {
        "am": PeriodSchedule(time(6, 0), time(9, 0)),
        "mid": PeriodSchedule(time(11, 0), time(13, 0)),
        "pm": PeriodSchedule(time(14, 0), time(16, 0)),
    }


@dataclass
class StudentData:
    """Student data entity."""

    first_name: str
    student_id: str
    telemetry: VehicleTelemetry = field(default_factory=VehicleTelemetry)
    schedules: dict[str, PeriodSchedule] = field(default_factory=default_schedules)
    has_mid_stops: bool = False
    eta_stops: dict[str, Stop] = field(default_factory=dict)
    stop_eta: float | None = None
    eta_status: str = "unknown"
    eta_announcements_allowed: bool = False
    stop_visit_inferred: bool | None = None
    eta_estimate: Estimate | None = None
    eta_period: str | None = None

    def snapshot(self) -> StudentData:
        """Return an isolated copy safe for concurrent refresh mutations."""
        return replace(
            self,
            schedules=dict(self.schedules),
            eta_stops=dict(self.eta_stops),
        )
