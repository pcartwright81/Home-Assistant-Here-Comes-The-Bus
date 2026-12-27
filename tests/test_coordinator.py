"""Tests for the Here Comes the Bus coordinator."""

import logging
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from hcb_soap_client import (
    HcbApiError,
    HcbConnectionError,
    HcbParseError,
    HcbStatusError,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.here_comes_the_bus.const import (
    CONF_ARRIVAL_ESTIMATES,
    CONF_SCHOOL_CODE,
    CONF_START_TIME_OFFSET,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    MAX_START_TIME_OFFSET,
    MAX_UPDATE_INTERVAL,
    MIN_START_TIME_OFFSET,
    MIN_UPDATE_INTERVAL,
)
from custom_components.here_comes_the_bus.coordinator import (
    DEFAULT_SCHEDULE_REFRESH_TIME,
    IDLE_UPDATE_INTERVAL,
    HCBDataCoordinator,
    TimeOfDay,
)
from custom_components.here_comes_the_bus.data import PeriodSchedule, StudentData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

TIME_OF_DAY_COUNT = 3


def _schedules(
    *,
    am: tuple[time, time] = (time(6, 0), time(9, 0)),
    mid: tuple[time, time] = (time(11, 0), time(13, 0)),
    pm: tuple[time, time] = (time(14, 0), time(16, 0)),
) -> dict[str, PeriodSchedule]:
    """Build a schedules mapping for coordinator tests."""
    return {
        "am": PeriodSchedule(*am),
        "mid": PeriodSchedule(*mid),
        "pm": PeriodSchedule(*pm),
    }


STUDENT_STOPS = [
    MagicMock(
        stop_type="School",
        time_of_day_id=TimeOfDay.AM,
        tier_start_time=time(6, 0),
        start_time=time(7, 15),
        arrival_time=time(7, 0),
    ),
    MagicMock(
        stop_type="Stop",
        time_of_day_id=TimeOfDay.AM,
        tier_start_time=time(6, 0),
        start_time=time(7, 30),
        arrival_time=time(7, 15),
    ),
]

LATITUDE = 37.7749
LONGITUDE = -122.4194
SPEED = 25


def _make_entry(
    *,
    data: dict | None = None,
    options: dict | None = None,
    client: MagicMock | None = None,
) -> MagicMock:
    """Create a mock ConfigEntry ready for async_config_entry_first_refresh."""
    entry = MagicMock()
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.entry_id = "test_entry"
    entry.data = (
        data
        if data is not None
        else {
            CONF_SCHOOL_CODE: "test_school",
            CONF_USERNAME: "test_user",
            CONF_PASSWORD: "test_password",
        }
    )
    entry.options = options if options is not None else {}
    entry.runtime_data = MagicMock(client=client if client is not None else MagicMock())
    return entry


async def test_coordinator_init(hass: HomeAssistant) -> None:
    """Test coordinator initialization reads update_interval from options or data."""
    config_entry = _make_entry(
        data={
            CONF_SCHOOL_CODE: "test_school",
            CONF_USERNAME: "test_user",
            CONF_PASSWORD: "test_password",
            CONF_UPDATE_INTERVAL: 30,
        }
    )
    coordinator = HCBDataCoordinator(hass, config_entry)
    assert coordinator.name == DOMAIN
    assert coordinator.update_interval == timedelta(seconds=30)
    assert coordinator.always_update is False

    override_entry = _make_entry(
        data={CONF_UPDATE_INTERVAL: 30},
        options={CONF_UPDATE_INTERVAL: 45},
    )
    override_coordinator = HCBDataCoordinator(hass, override_entry)
    assert override_coordinator.update_interval == timedelta(seconds=45)


async def test_async_config_entry_first_refresh(hass: HomeAssistant) -> None:
    """Test the async_config_entry_first_refresh method."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    assert coordinator._school_id == "school_id"
    assert coordinator._parent_id == "parent_id"
    expected_student_count = 2
    assert len(coordinator.data) == expected_student_count


async def test_async_config_entry_first_refresh_skips_school_id_when_already_set(
    hass: HomeAssistant,
) -> None:
    """Test first refresh does not request school id when already set."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "existing_school_id"

    config_entry.runtime_data.client.get_school_id = AsyncMock(
        side_effect=AssertionError("get_school_id should not be called")
    )
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[MagicMock(id=TimeOfDay.AM)],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    assert coordinator._school_id == "existing_school_id"
    assert coordinator._parent_id == "parent_id"
    assert config_entry.runtime_data.client.get_school_id.call_count == 0


async def test_async_config_entry_first_refresh_handles_existing_parent_id(
    hass: HomeAssistant,
) -> None:
    """Test first refresh handles when parent_id is already set."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(first_name="Alice", student_id="student1")
    }

    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    assert config_entry.runtime_data.client.get_parent_info.call_count == 1
    assert (
        config_entry.runtime_data.client.get_stop_info.call_count == TIME_OF_DAY_COUNT
    )


async def test_async_config_entry_first_refresh_initializes_data_when_parent_id_exists(
    hass: HomeAssistant,
) -> None:
    """Test first refresh initializes data when parent_id exists but data is missing."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"

    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    assert coordinator.data["student1"].first_name == "Alice"
    assert config_entry.runtime_data.client.get_parent_info.call_count == 1
    assert (
        config_entry.runtime_data.client.get_stop_info.call_count == TIME_OF_DAY_COUNT
    )


async def test_async_update_data(hass: HomeAssistant) -> None:
    """Test the _async_update_data method returns updated snapshots without mutation."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(
            first_name="Alice",
            student_id="student1",
            has_mid_stops=True,
            schedules=_schedules(
                am=(time(7, 0), time(8, 0)),
                mid=(time(11, 0), time(12, 0)),
                pm=(time(15, 0), time(16, 0)),
            ),
        )
    }
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    for hour in (7, 11, 15):
        with patch(
            "homeassistant.util.dt.now",
            return_value=dt_util.now().replace(
                month=10, day=31, year=2024, hour=hour, minute=30
            ),
        ):
            updated = await coordinator._async_update_data()
            assert updated["student1"].telemetry.log_time is not None
            coordinator.data = updated


def test_update_vehicle_location_with_data(hass: HomeAssistant) -> None:
    """Test _update_vehicle_location with aware, naive, and None log_time values."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=_make_entry(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    dt_now = dt_util.now()
    vehicle_location = MagicMock(
        address="123 Main St",
        display_on_map=True,
        heading="N",
        ignition=True,
        latent=False,
        latitude=LATITUDE,
        longitude=LONGITUDE,
        log_time=dt_now,
        message_code=1,
        speed=SPEED,
    )
    vehicle_location.configure_mock(name="Bus 123")
    coordinator._update_vehicle_location(student_data, vehicle_location)
    telemetry = student_data.telemetry
    assert telemetry.address == "123 Main St"
    assert telemetry.bus_name == "Bus 123"
    assert telemetry.display_on_map is True
    assert telemetry.heading == "N"
    assert telemetry.ignition is True
    assert telemetry.latent is False
    assert telemetry.latitude == LATITUDE
    assert telemetry.longitude == LONGITUDE
    assert telemetry.log_time == dt_util.as_local(dt_now)
    assert telemetry.message_code == 1
    assert telemetry.speed == SPEED

    # Naive log_time receives default HA timezone
    vehicle_location.log_time = datetime(2026, 9, 2, 7, 15)  # noqa: DTZ001
    coordinator._update_vehicle_location(student_data, vehicle_location)
    assert student_data.telemetry.log_time.tzinfo == dt_util.get_default_time_zone()

    # None log_time does not raise AttributeError
    vehicle_location.log_time = None
    coordinator._update_vehicle_location(student_data, vehicle_location)
    assert student_data.telemetry.log_time is None


def test_update_vehicle_location_no_data(hass: HomeAssistant) -> None:
    """Test _update_vehicle_location with empty vehicle_location data."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=_make_entry(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")

    coordinator._update_vehicle_location(student_data, None)
    telemetry = student_data.telemetry
    assert telemetry.address is None
    assert telemetry.bus_name is None
    assert telemetry.display_on_map is None
    assert telemetry.heading is None
    assert telemetry.ignition is None
    assert telemetry.latent is None
    assert telemetry.latitude is None
    assert telemetry.longitude is None
    assert telemetry.log_time is None
    assert telemetry.message_code is None
    assert telemetry.speed is None


def test_fix_time(hass: HomeAssistant) -> None:
    """Test the _fix_time method."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )

    # Test with None input
    assert coordinator._fix_time(None) is None

    # Test with time(0) input
    assert coordinator._fix_time(time(0)) is None

    # Test with a valid time object
    input_time = time(10, 30, 15, 123456)
    expected_time = time(10, 30, 15)
    assert coordinator._fix_time(input_time) == expected_time


def test_get_time_of_day_id(hass: HomeAssistant) -> None:
    """Test the _get_time_of_day_id method."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )

    # Test AM time
    assert coordinator._get_time_of_day_id(time(7, 0)) == TimeOfDay.AM

    # Test MID time
    assert coordinator._get_time_of_day_id(time(12, 0)) == TimeOfDay.MID

    # Test PM time
    assert coordinator._get_time_of_day_id(time(15, 0)) == TimeOfDay.PM


def test_get_start_time(hass: HomeAssistant) -> None:
    """Test the _get_start_time method including clamping positive offsets."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    stops = [
        MagicMock(start_time=time(7, 30)),
        MagicMock(start_time=time(7, 15)),
    ]

    # Test with default delta_minutes (-30)
    assert (
        coordinator._get_start_time(stops)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=30)
        ).time()
    )

    # Test with configured start_time_offset in options
    coordinator_with_options = HCBDataCoordinator(
        hass=hass,
        config_entry=MagicMock(
            options={CONF_START_TIME_OFFSET: -45},
            data={"update_interval": 20},
        ),
    )
    assert (
        coordinator_with_options._get_start_time(stops)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=45)
        ).time()
    )

    # Test with configured start_time_offset in data fallback
    coordinator_with_data = HCBDataCoordinator(
        hass=hass,
        config_entry=MagicMock(
            options={},
            data={"update_interval": 20, CONF_START_TIME_OFFSET: -20},
        ),
    )
    assert (
        coordinator_with_data._get_start_time(stops)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=20)
        ).time()
    )

    # Test invalid start_time_offset in options falling back to data, then default
    coordinator_invalid_options = HCBDataCoordinator(
        hass=hass,
        config_entry=MagicMock(
            options={CONF_START_TIME_OFFSET: "invalid"},
            data={"update_interval": 20, CONF_START_TIME_OFFSET: -20},
        ),
    )
    assert (
        coordinator_invalid_options._get_start_time(stops)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=20)
        ).time()
    )

    coordinator_invalid_both = HCBDataCoordinator(
        hass=hass,
        config_entry=MagicMock(
            options={CONF_START_TIME_OFFSET: None},
            data={"update_interval": 20, CONF_START_TIME_OFFSET: "bad"},
        ),
    )
    assert (
        coordinator_invalid_both._get_start_time(stops)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=30)
        ).time()
    )

    # Test with explicit delta_minutes parameter
    assert (
        coordinator._get_start_time(stops, delta_minutes=-15)
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=15)
        ).time()
    )

    # Large positive offset is clamped so start_time never exceeds end_time (08:00)
    assert coordinator._get_start_time(stops, delta_minutes=120) == time(8, 0)


def test_update_stops_no_stops(hass: HomeAssistant) -> None:
    """Test _update_stops with no stops."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    coordinator._update_stops(student_data, [])
    assert student_data.schedules["am"].start_time == time(6, 00)
    assert student_data.schedules["am"].end_time == time(9, 00)
    assert student_data.schedules["mid"].start_time == time(11, 00)
    assert student_data.schedules["mid"].end_time == time(13, 00)
    assert student_data.schedules["pm"].start_time == time(14, 00)
    assert student_data.schedules["pm"].end_time == time(16, 00)


def test_update_stops_mismatched_time_of_day(hass: HomeAssistant) -> None:
    """Test _update_stops with mismatched time_of_day_id."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    stops = [
        MagicMock(time_of_day_id=TimeOfDay.AM),
        MagicMock(time_of_day_id=TimeOfDay.MID),
    ]
    with pytest.raises(
        ValueError, match="Time of day must match for this function to work"
    ):
        coordinator._update_stops(student_data, stops)  # type: ignore This is magic mock


def test_update_stops_am(hass: HomeAssistant) -> None:
    """Test _update_stops with AM stops."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    stops = [
        MagicMock(
            time_of_day_id=TimeOfDay.AM,
            tier_start_time=time(7, 0),
            start_time=time(7, 15),
            stop_type="School",
            arrival_time=time(7, 30),
        ),
        MagicMock(
            time_of_day_id=TimeOfDay.AM,
            tier_start_time=time(7, 5),
            start_time=time(7, 20),
            stop_type="Stop",
            arrival_time=time(7, 45),
        ),
    ]
    coordinator._update_stops(student_data, stops)  # type: ignore This is magic mock
    assert (
        student_data.schedules["am"].start_time
        == (
            datetime.combine(dt_util.now().date(), time(7, 15)) - timedelta(minutes=30)
        ).time()
    )
    assert (
        student_data.schedules["am"].end_time
        == (
            datetime.combine(dt_util.now().date(), time(7, 20)) + timedelta(minutes=30)
        ).time()
    )
    assert student_data.schedules["am"].school_arrival_time == time(7, 30)
    assert student_data.schedules["am"].stop_arrival_time == time(7, 45)


def test_update_stops_mid(hass: HomeAssistant) -> None:
    """Test _update_stops with MID stops."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    stops = [
        MagicMock(
            time_of_day_id=TimeOfDay.MID,
            tier_start_time=time(12, 0),
            start_time=time(12, 15),
            stop_type="School",
            arrival_time=time(12, 30),
        ),
        MagicMock(
            time_of_day_id=TimeOfDay.MID,
            tier_start_time=time(12, 5),
            start_time=time(12, 20),
            stop_type="Stop",
            arrival_time=time(12, 45),
        ),
    ]
    coordinator._update_stops(student_data, stops)  # type: ignore This is magic mock
    assert (
        student_data.schedules["mid"].start_time
        == (
            datetime.combine(dt_util.now().date(), time(12, 15)) - timedelta(minutes=30)
        ).time()
    )
    assert (
        student_data.schedules["mid"].end_time
        == (
            datetime.combine(dt_util.now().date(), time(12, 20)) + timedelta(minutes=30)
        ).time()
    )
    assert student_data.schedules["mid"].school_arrival_time == time(12, 30)
    assert student_data.schedules["mid"].stop_arrival_time == time(12, 45)


def test_update_stops_pm(hass: HomeAssistant) -> None:
    """Test _update_stops with PM stops."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    stops = [
        MagicMock(
            time_of_day_id=TimeOfDay.PM,
            tier_start_time=time(15, 0),
            start_time=time(15, 15),
            stop_type="School",
            arrival_time=time(15, 30),
        ),
        MagicMock(
            time_of_day_id=TimeOfDay.PM,
            tier_start_time=time(15, 5),
            start_time=time(15, 20),
            stop_type="Stop",
            arrival_time=time(15, 45),
        ),
    ]
    coordinator._update_stops(student_data, stops)  # type: ignore This is magic mock
    assert (
        student_data.schedules["pm"].start_time
        == (
            datetime.combine(dt_util.now().date(), time(15, 15)) - timedelta(minutes=30)
        ).time()
    )
    assert (
        student_data.schedules["pm"].end_time
        == (
            datetime.combine(dt_util.now().date(), time(15, 20)) + timedelta(minutes=30)
        ).time()
    )
    assert student_data.schedules["pm"].school_arrival_time == time(15, 30)
    assert student_data.schedules["pm"].stop_arrival_time == time(15, 45)


def test_update_stops_unknown_time_of_day(hass: HomeAssistant) -> None:
    """Test _update_stops when time_of_day_id is not AM, MID, or PM."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    student_data = StudentData(first_name="Alice", student_id="student1")
    stops = [
        MagicMock(
            time_of_day_id="UNKNOWN",
            tier_start_time=time(15, 0),
            start_time=time(15, 15),
            stop_type="School",
            arrival_time=time(15, 30),
        ),
        MagicMock(
            time_of_day_id="UNKNOWN",
            tier_start_time=time(15, 5),
            start_time=time(15, 20),
            stop_type="Stop",
            arrival_time=time(15, 45),
        ),
    ]

    with pytest.raises(
        ValueError, match=r"Invalid time of day ID\. Cannot update stops\."
    ):
        coordinator._update_stops(student_data, stops)  # type: ignore This is magic mock

    assert student_data.schedules["am"].start_time == time(6, 0)
    assert student_data.schedules["am"].end_time == time(9, 0)
    assert student_data.schedules["mid"].start_time == time(11, 0)
    assert student_data.schedules["mid"].end_time == time(13, 0)
    assert student_data.schedules["pm"].start_time == time(14, 0)
    assert student_data.schedules["pm"].end_time == time(16, 0)
    assert student_data.schedules["am"].school_arrival_time is None
    assert student_data.schedules["pm"].school_arrival_time is None
    # Unknown time_of_day_id passed directly to _update_eta_stop is a safe no-op
    coordinator._update_eta_stop(student_data, stops)  # type: ignore[arg-type]


def test_is_am(hass: HomeAssistant) -> None:
    """Test the _is_am method."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    assert coordinator._is_am(time(7, 0)) is True
    assert coordinator._is_am(time(10, 0)) is False
    assert coordinator._is_am(time(12, 0)) is False


def test_is_mid(hass: HomeAssistant) -> None:
    """Test the _is_mid method."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=MagicMock(data={"update_interval": 20})
    )
    assert coordinator._is_mid(time(7, 0)) is False
    assert coordinator._is_mid(time(10, 0)) is True
    assert coordinator._is_mid(time(12, 0)) is True
    assert coordinator._is_mid(time(13, 30)) is False
    assert coordinator._is_mid(time(15, 0)) is False


def test_adjust_time_clamps_within_day_and_missing_stop_type(
    hass: HomeAssistant,
) -> None:
    """Clamping prevents midnight wrap-around and missing stop types return None."""
    coordinator = HCBDataCoordinator(
        hass=hass, config_entry=_make_entry(data={"update_interval": 20})
    )
    assert coordinator._adjust_time(time(0, 15), -30) == time(0, 0)
    assert coordinator._adjust_time(time(23, 45), 30) == time(23, 59, 59)
    assert coordinator._get_stop_time([STUDENT_STOPS[0]], "Stop") is None
    assert coordinator._get_stop_time([STUDENT_STOPS[1]], "School") is None


def test_student_is_moving_weekend(hass: HomeAssistant) -> None:
    """Test the _student_is_moving method on a weekend."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        has_mid_stops=True,
        schedules=_schedules(
            am=(time(7, 0), time(8, 0)),
            mid=(time(11, 0), time(12, 0)),
            pm=(time(15, 0), time(16, 0)),
        ),
    )

    # Calculate the number of days to shift to get the desired weekday (6 for Saturday)
    days_to_shift = (6 - dt_util.now().weekday()) % 7
    mock_datetime = dt_util.now() + timedelta(days=days_to_shift)

    with patch("homeassistant.util.dt.now", return_value=mock_datetime):  # Saturday
        assert not coordinator._student_is_moving(student_data)


def test_student_is_moving_am(hass: HomeAssistant) -> None:
    """Test the _student_is_moving method within AM time range."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        schedules=_schedules(am=(time(7, 0), time(8, 0))),
    )

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(
            month=10, day=31, year=2024, hour=7, minute=30
        ),
    ):
        assert coordinator._student_is_moving(student_data)


def test_student_is_moving_mid(hass: HomeAssistant) -> None:
    """Test the _student_is_moving method within MID time range."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        has_mid_stops=True,
        schedules=_schedules(mid=(time(11, 0), time(12, 0))),
    )

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(
            month=10, day=31, year=2024, hour=11, minute=30
        ),
    ):
        assert coordinator._student_is_moving(student_data)


def test_student_is_moving_mid_no_mid_stops(hass: HomeAssistant) -> None:
    """Test the _student_is_moving method ignores MID when has_mid_stops is False."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        has_mid_stops=False,
        schedules=_schedules(mid=(time(11, 0), time(12, 0))),
    )

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(
            month=10, day=31, year=2024, hour=11, minute=30
        ),
    ):
        assert not coordinator._student_is_moving(student_data)


def test_student_is_moving_pm_and_early_dismissal(hass: HomeAssistant) -> None:
    """Test PM windows match even when pm_start_time precedes 13:30."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        has_mid_stops=False,
        schedules=_schedules(pm=(time(13, 15), time(16, 0))),
    )

    for hour, minute in ((13, 20), (15, 30)):
        with patch(
            "homeassistant.util.dt.now",
            return_value=dt_util.now().replace(
                month=10, day=31, year=2024, hour=hour, minute=minute
            ),
        ):
            assert coordinator._student_is_moving(student_data)
            assert coordinator._active_period(student_data, time(hour, minute)) == (
                "pm",
                TimeOfDay.PM,
            )


def test_student_is_not_moving_outside_time_ranges(hass: HomeAssistant) -> None:
    """Test the _student_is_moving method outside of all time ranges."""
    config_entry = MagicMock()
    config_entry.data = {CONF_UPDATE_INTERVAL: 30}
    config_entry.runtime_data = MagicMock(client=MagicMock())
    coordinator = HCBDataCoordinator(hass, config_entry)
    student_data = StudentData(
        first_name="Alice",
        student_id="student1",
        has_mid_stops=True,
        schedules=_schedules(
            am=(time(7, 0), time(8, 0)),
            mid=(time(11, 0), time(12, 0)),
            pm=(time(15, 0), time(16, 0)),
        ),
    )

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(hour=9, minute=0),
    ):
        assert not coordinator._student_is_moving(student_data)


async def test_async_config_entry_first_refresh_initializes_school_and_parent_id(
    hass: HomeAssistant,
) -> None:
    """Test that async_config_entry_first_refresh inits school_id and parent_id."""
    config_entry = _make_entry()
    client = config_entry.runtime_data.client
    coordinator = HCBDataCoordinator(hass, config_entry, client=client)

    client.get_school_id = AsyncMock(return_value="school_id")
    client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    assert coordinator._school_id == "school_id"
    assert coordinator._parent_id == "parent_id"
    expected_student_count = 2
    assert len(coordinator.data) == expected_student_count


async def test_async_config_entry_first_refresh_updates_vehicle_location(
    hass: HomeAssistant,
) -> None:
    """Test that async_config_entry_first_refresh updates vehicle location."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    vehicle_location = MagicMock(
        address="123 Main St",
        display_on_map=True,
        heading="N",
        ignition=True,
        latent=False,
        latitude=LATITUDE,
        longitude=LONGITUDE,
        log_time=dt_util.now(),
        message_code=1,
        speed=SPEED,
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=vehicle_location,
            student_stops=STUDENT_STOPS,
        )
    )

    await coordinator.async_config_entry_first_refresh()

    student_data = coordinator.data["student1"]
    telemetry = student_data.telemetry
    assert telemetry.address == "123 Main St"
    assert telemetry.bus_name == vehicle_location.name
    assert telemetry.display_on_map is True
    assert telemetry.heading == "N"
    assert telemetry.ignition is True
    assert telemetry.latent is False
    assert telemetry.latitude == LATITUDE
    assert telemetry.longitude == LONGITUDE
    assert telemetry.log_time == dt_util.as_local(vehicle_location.log_time)
    assert telemetry.message_code == 1
    assert telemetry.speed == SPEED


async def test_async_config_entry_first_refresh_logs_value_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Raise ConfigEntryNotReady when all schedule loads fail during setup."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[MagicMock(id=TimeOfDay.AM), MagicMock(id=TimeOfDay.PM)],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        side_effect=[
            ValueError("Stop lookup failed"),
            aiohttp.ClientError("Transient failure"),
        ]
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ConfigEntryNotReady),
    ):
        await coordinator.async_config_entry_first_refresh()

    assert coordinator._school_id == "school_id"
    assert coordinator._parent_id == "parent_id"
    assert "Stop lookup failed" in caplog.text
    assert "Transient failure" in caplog.text


async def test_async_config_entry_first_refresh_handles_no_mid_stops(
    hass: HomeAssistant,
) -> None:
    """Test that async_config_entry_first_refresh handles no mid stops."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )

    async def stop_info(
        _school: str, _parent: str, _student: str, tod: str
    ) -> MagicMock:
        return MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=[] if tod == TimeOfDay.MID else STUDENT_STOPS,
        )

    config_entry.runtime_data.client.get_stop_info = AsyncMock(side_effect=stop_info)

    await coordinator.async_config_entry_first_refresh()

    student_data = coordinator.data["student1"]
    assert student_data.has_mid_stops is False


async def test_async_config_entry_first_refresh_handles_no_stops_returned(
    hass: HomeAssistant,
) -> None:
    """Test that async_config_entry_first_refresh handles empty stops cleanly."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[
                MagicMock(id=TimeOfDay.AM),
                MagicMock(id=TimeOfDay.MID),
                MagicMock(id=TimeOfDay.PM),
            ],
        )
    )
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=None,
            student_stops=[],
        )
    )
    await coordinator.async_config_entry_first_refresh()


async def test_async_config_entry_first_refresh_continues_after_unassigned_student(
    hass: HomeAssistant,
) -> None:
    """Test that one student without stops does not abort other students."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)

    config_entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    config_entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[MagicMock(id=TimeOfDay.AM)],
        )
    )

    async def stop_info(
        _school: str, _parent: str, student_id: str, _tod: str
    ) -> MagicMock:
        return MagicMock(
            vehicle_location=None,
            student_stops=[] if student_id == "student1" else STUDENT_STOPS,
        )

    config_entry.runtime_data.client.get_stop_info = AsyncMock(side_effect=stop_info)

    await coordinator.async_config_entry_first_refresh()

    assert config_entry.runtime_data.client.get_stop_info.await_count == len(
        coordinator.data
    )
    assert coordinator.data["student2"].schedules["am"].start_time == time(6, 45)


async def test_async_config_entry_first_refresh_handles_invalid_stops(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log invalid stop data and still initialize each student's ETA state."""
    hass.config.components.add("recorder")
    config_entry = _make_entry()
    client = config_entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=[MagicMock(id=TimeOfDay.AM)],
        )
    )
    client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=None,
            student_stops=[
                MagicMock(time_of_day_id=TimeOfDay.AM),
                MagicMock(time_of_day_id=TimeOfDay.PM),
            ],
        )
    )
    coordinator = HCBDataCoordinator(hass, config_entry)

    await coordinator.async_config_entry_first_refresh()

    assert "Time of day must match for this function to work" in caplog.text
    assert set(coordinator.data) == {"student1", "student2"}
    for student in coordinator.data.values():
        assert student.eta_status == "unknown"
        assert student.eta_estimate.reason == "no_destination"


async def test_async_setup_auth_and_connection_errors(hass: HomeAssistant) -> None:
    """Verify setup maps network errors to NotReady and bad auth to AuthFailed."""
    # Network failure on get_school_id -> ConfigEntryNotReady
    entry = _make_entry()
    entry.runtime_data.client.get_school_id = AsyncMock(
        side_effect=aiohttp.ClientError("offline")
    )
    coordinator = HCBDataCoordinator(hass, entry)
    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()

    # Empty school_id -> ConfigEntryAuthFailed
    entry = _make_entry()
    entry.runtime_data.client.get_school_id = AsyncMock(return_value="")
    coordinator = HCBDataCoordinator(hass, entry)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator.async_config_entry_first_refresh()

    # Network failure on get_parent_info -> ConfigEntryNotReady
    entry = _make_entry()
    entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    entry.runtime_data.client.get_parent_info = AsyncMock(
        side_effect=TimeoutError("timed out")
    )
    coordinator = HCBDataCoordinator(hass, entry)
    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()

    # Empty account_id -> ConfigEntryAuthFailed
    entry = _make_entry()
    entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(account_id="")
    )
    coordinator = HCBDataCoordinator(hass, entry)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator.async_config_entry_first_refresh()


async def test_async_setup_uses_fallback_location_when_active_period_absent(
    hass: HomeAssistant,
) -> None:
    """Fall back to available vehicle_location when active period is absent/None."""
    entry = _make_entry()
    entry.runtime_data.client.get_school_id = AsyncMock(return_value="school_id")
    entry.runtime_data.client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[MagicMock(id=TimeOfDay.PM), MagicMock(id=TimeOfDay.AM)],
        )
    )
    fallback_vehicle = MagicMock(
        address="Fallback Rd",
        name="Bus 9",
        display_on_map=True,
        heading="S",
        ignition=True,
        latent=False,
        latitude=LATITUDE,
        longitude=LONGITUDE,
        log_time=datetime(2026, 9, 2, 15, 0, tzinfo=UTC),
        message_code=1,
        speed=10,
    )
    entry.runtime_data.client.get_stop_info = AsyncMock(
        side_effect=[
            MagicMock(vehicle_location=None, student_stops=[]),
            MagicMock(vehicle_location=fallback_vehicle, student_stops=STUDENT_STOPS),
        ]
    )
    coordinator = HCBDataCoordinator(hass, entry)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 2, 15, 0, tzinfo=UTC),
    ):
        await coordinator.async_config_entry_first_refresh()
    assert coordinator.data["student1"].telemetry.address == "Fallback Rd"


async def test_async_update_data_student_not_moving(hass: HomeAssistant) -> None:
    """Test the _async_update_data method when student is not moving."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(
            first_name="Alice",
            student_id="student1",
            has_mid_stops=True,
            schedules=_schedules(
                am=(time(7, 0), time(8, 0)),
                mid=(time(11, 0), time(12, 0)),
                pm=(time(15, 0), time(16, 0)),
            ),
        )
    }
    config_entry.runtime_data.client.get_stop_info = AsyncMock()

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(hour=9, minute=0),
    ):
        data = await coordinator._async_update_data()

    assert config_entry.runtime_data.client.get_stop_info.call_count == 0
    assert data["student1"].student_id == "student1"
    assert data is not coordinator.data


async def test_async_update_data_student_moving(hass: HomeAssistant) -> None:
    """Test the _async_update_data method when student is moving."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(
            first_name="Alice",
            student_id="student1",
            has_mid_stops=True,
            schedules=_schedules(
                am=(time(7, 0), time(8, 0)),
                mid=(time(11, 0), time(12, 0)),
                pm=(time(15, 0), time(16, 0)),
            ),
        )
    }
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        return_value=MagicMock(
            vehicle_location=MagicMock(log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )
    )

    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(
            month=10, day=31, year=2024, hour=7, minute=30
        ),
    ):
        data = await coordinator._async_update_data()

    assert config_entry.runtime_data.client.get_stop_info.call_count == 1
    assert data["student1"].telemetry.log_time is not None


async def test_async_update_data_avoids_torn_snapshot_and_preserves_valid_stop(
    hass: HomeAssistant,
) -> None:
    """Invalid stops discard staged telemetry, and bad coords keep valid eta_stops."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(
            first_name="Alice",
            student_id="student1",
            schedules=_schedules(am=(time(7, 0), time(8, 0))),
        ),
        "student2": StudentData(
            first_name="Bob",
            student_id="student2",
            schedules=_schedules(am=(time(7, 0), time(8, 0))),
        ),
    }

    async def stop_info(
        _school: str, _parent: str, student_id: str, _tod: str
    ) -> MagicMock:
        if student_id == "student1":
            return MagicMock(
                vehicle_location=MagicMock(
                    address="New Torn Addr", log_time=dt_util.now()
                ),
                student_stops=[
                    MagicMock(time_of_day_id=TimeOfDay.AM),
                    MagicMock(time_of_day_id=TimeOfDay.PM),
                ],
            )
        return MagicMock(
            vehicle_location=MagicMock(address="Good Addr", log_time=dt_util.now()),
            student_stops=STUDENT_STOPS,
        )

    config_entry.runtime_data.client.get_stop_info = AsyncMock(side_effect=stop_info)
    with patch(
        "homeassistant.util.dt.now",
        return_value=dt_util.now().replace(
            month=10, day=31, year=2024, hour=7, minute=30
        ),
    ):
        updated = await coordinator._async_update_data()
    # student1 failed _update_stops, so staged vehicle_location must not leak
    assert updated["student1"].telemetry.address is None
    assert updated["student2"].telemetry.address == "Good Addr"

    # Transient (0, 0) coordinates must preserve an already-known valid eta_stop
    valid_stop = MagicMock(
        stop_type="Stop",
        time_of_day_id=TimeOfDay.AM,
        latitude=35.0,
        longitude=-80.0,
        stop_id="stop1",
        start_time=time(7, 0),
    )
    bad_coords_stop = MagicMock(
        stop_type="Stop",
        time_of_day_id=TimeOfDay.AM,
        latitude=0.0,
        longitude=0.0,
        stop_id="stop1",
        start_time=time(7, 0),
    )
    student = StudentData("Alice", "student1")
    coordinator._update_eta_stop(student, [valid_stop])
    assert "am" in student.eta_stops
    coordinator._update_eta_stop(student, [bad_coords_stop])
    assert "am" not in student.eta_stops
    coordinator._update_eta_stop(student, [valid_stop])
    blank_id_stop = MagicMock(
        stop_type="Stop",
        time_of_day_id=TimeOfDay.AM,
        latitude=35.0,
        longitude=-80.0,
        stop_id="   ",
        start_time=time(7, 0),
    )
    coordinator._update_eta_stop(student, [blank_id_stop])
    assert "am" not in student.eta_stops


async def test_async_update_data_raises_update_failed_when_all_moving_fail(
    hass: HomeAssistant,
) -> None:
    """All moving student API failures raise UpdateFailed."""
    config_entry = _make_entry()
    coordinator = HCBDataCoordinator(hass, config_entry)
    coordinator._school_id = "school_id"
    coordinator._parent_id = "parent_id"
    coordinator.data = {
        "student1": StudentData(
            first_name="Alice",
            student_id="student1",
            schedules=_schedules(am=(time(7, 0), time(8, 0))),
        )
    }
    config_entry.runtime_data.client.get_stop_info = AsyncMock(
        side_effect=aiohttp.ClientError("service unavailable")
    )
    with (
        patch(
            "homeassistant.util.dt.now",
            return_value=dt_util.now().replace(
                month=10, day=31, year=2024, hour=7, minute=30
            ),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


async def test_disabled_estimates_skip_history_and_keep_reported_data(
    hass: HomeAssistant,
) -> None:
    """Disabled estimates never initialize history, even during active polling."""
    entry = _make_entry(
        data={CONF_SCHOOL_CODE: "school", CONF_USERNAME: "user", CONF_PASSWORD: "pass"},
        options={CONF_ARRIVAL_ESTIMATES: False},
    )
    client = entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=[MagicMock(id=TimeOfDay.AM)],
        )
    )
    client.get_stop_info = AsyncMock(
        return_value=MagicMock(vehicle_location=None, student_stops=STUDENT_STOPS)
    )
    with (
        patch("custom_components.here_comes_the_bus.eta_manager.History") as history,
        patch("custom_components.here_comes_the_bus.eta_manager.Store") as store,
    ):
        coordinator = HCBDataCoordinator(hass, entry)
        await coordinator.async_config_entry_first_refresh()
        with patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=datetime(2026, 9, 2, 7, 15, tzinfo=UTC),
        ):
            result = await coordinator._async_update_data()
        with patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=datetime(2026, 9, 2, 10, 0, tzinfo=UTC),
        ):
            await coordinator._async_update_data()
        history.assert_not_called()
        store.assert_not_called()
    expected_stop_requests = 2  # Initial refresh and active polling only.
    assert client.get_stop_info.await_count == expected_stop_requests
    assert result["student1"].schedules["am"].start_time == time(6, 45)
    assert result["student1"].eta_stops == {}
    assert result["student1"].eta_estimate is None
    assert coordinator.eta._journeys == {}
    assert coordinator.eta_history is None


def test_period_name_deterministic(hass: HomeAssistant) -> None:
    """Test deterministic AM, MID, and PM period name resolution."""
    coordinator = HCBDataCoordinator(hass, _make_entry())
    assert coordinator._period_name(time(7, 0)) == "am"
    assert coordinator._period_name(time(11, 30)) == "mid"
    assert coordinator._period_name(time(15, 0)) == "pm"


def test_clamped_update_interval_and_start_time_offset(hass: HomeAssistant) -> None:
    """Out-of-range, bool, and non-numeric interval/offset values are clamped safely."""
    low = HCBDataCoordinator(
        hass,
        _make_entry(
            data={CONF_UPDATE_INTERVAL: 1, CONF_START_TIME_OFFSET: -999},
            options={CONF_UPDATE_INTERVAL: True},
        ),
    )
    assert low.update_interval == timedelta(seconds=MIN_UPDATE_INTERVAL)
    assert low._start_time_offset == MIN_START_TIME_OFFSET

    high = HCBDataCoordinator(
        hass,
        _make_entry(options={CONF_UPDATE_INTERVAL: 99999, CONF_START_TIME_OFFSET: 999}),
    )
    assert high.update_interval == timedelta(seconds=MAX_UPDATE_INTERVAL)
    assert high._start_time_offset == MAX_START_TIME_OFFSET


def test_update_stops_handles_none_start_time(hass: HomeAssistant) -> None:
    """Missing StudentStop.start_time raises ValueError rather than TypeError."""
    coordinator = HCBDataCoordinator(hass, _make_entry())
    student = StudentData("Alice", "student1")
    mixed_stops = (
        MagicMock(
            stop_type="School",
            time_of_day_id=TimeOfDay.AM.lower(),
            start_time=None,
            arrival_time=None,
            latitude=None,
            longitude=None,
        ),
        MagicMock(
            stop_type="Stop",
            time_of_day_id=TimeOfDay.AM.lower(),
            start_time=time(7, 30),
            arrival_time=None,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="stop1",
        ),
    )
    coordinator._update_stops(student, mixed_stops)
    assert student.schedules["am"].start_time == time(7, 0)
    assert student.schedules["am"].end_time == time(8, 0)

    all_none = (
        MagicMock(
            stop_type="Stop",
            time_of_day_id=TimeOfDay.AM,
            start_time=None,
            arrival_time=None,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="stop1",
        ),
    )
    with pytest.raises(ValueError, match="No valid stop start times"):
        coordinator._update_stops(student, all_none)


def test_localize_log_time_uses_local_ha_timezone(hass: HomeAssistant) -> None:
    """Naive log_time uses HA local timezone and ignores Synovia's server offset."""
    coordinator = HCBDataCoordinator(hass, _make_entry())
    naive = datetime(2026, 9, 2, 7, 15)  # noqa: DTZ001
    vehicle = MagicMock(
        address="123 Main St",
        display_on_map=True,
        heading="N",
        ignition=True,
        latent=False,
        latitude=LATITUDE,
        longitude=LONGITUDE,
        log_time=naive,
        time_zone_offset=-1,
        message_code=1,
        speed=SPEED,
    )
    vehicle.configure_mock(name="Bus 1")
    student = StudentData("Alice", "student1")
    coordinator._update_vehicle_location(student, vehicle)
    assert student.telemetry.log_time == naive.replace(
        tzinfo=dt_util.get_default_time_zone()
    )


async def test_setup_classifies_auth_and_connectivity_errors(
    hass: HomeAssistant,
) -> None:
    """Status/value errors trigger reauth; parse/fault/net errors raise UpdateFailed."""
    for auth_exc in (
        HcbStatusError("invalid login", api_status_code="1"),
        ValueError("invalid xml"),
    ):
        entry = _make_entry()
        entry.runtime_data.client.get_school_id = AsyncMock(side_effect=auth_exc)
        coordinator = HCBDataCoordinator(hass, entry)
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_setup()

    for transient_exc in (
        HcbStatusError("soap fault", api_status_code=None),
        HcbParseError("maintenance html"),
        HcbApiError("generic api error"),
        HcbConnectionError("timeout", error_kind="timeout"),
    ):
        entry = _make_entry()
        entry.runtime_data.client.get_school_id = AsyncMock(side_effect=transient_exc)
        coordinator = HCBDataCoordinator(hass, entry)
        with pytest.raises(UpdateFailed):
            await coordinator._async_setup()


def test_register_time_of_day_ids_prefers_exact_match(hass: HomeAssistant) -> None:
    """Exact period names win over suffix matches and blank IDs are ignored."""
    coordinator = HCBDataCoordinator(hass, _make_entry())
    exact_am = MagicMock(id="exact-am-id")
    exact_am.name = "AM"
    suffix_am = MagicMock(id="suffix-am-id")
    suffix_am.name = "LookupItem_AM"
    ignored = MagicMock(id="")
    ignored.name = "Unknown"
    coordinator._register_time_of_day_ids((exact_am, suffix_am, ignored))
    assert coordinator._period_to_tod_id["am"] == "exact-am-id"
    assert coordinator._resolve_period_for_tod("suffix-am-id") == "am"


async def test_daily_schedule_refresh_and_idle_backoff(
    hass: HomeAssistant,
) -> None:
    """District TimeOfDay IDs, daily schedule refresh, retry backoff, and idle work."""
    custom_am, custom_mid, custom_pm = "custom-am-id", "custom-mid-id", "custom-pm-id"
    entry = _make_entry(options={CONF_ARRIVAL_ESTIMATES: False})
    client = entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    tods = []
    for tod_id, name in (
        (custom_am, "AM"),
        ("suffix-am-id", "LookupItem_AM"),
        (custom_mid, "MID"),
        (custom_pm, "PM"),
    ):
        tod = MagicMock(id=tod_id)
        tod.name = name
        tods.append(tod)
    bad_tod = MagicMock(id=None)
    bad_tod.name = "Broken"
    parent = MagicMock(
        account_id="parent_id",
        students=[MagicMock(first_name="Alice", student_id="student1")],
        times=(*tods, bad_tod),
    )
    client.get_parent_info = AsyncMock(return_value=parent)

    am_stops = (
        MagicMock(
            stop_type="Stop",
            time_of_day_id=custom_am,
            start_time=time(7, 30),
            arrival_time=time(7, 32),
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="am1",
        ),
    )
    pm_stops = (
        MagicMock(
            stop_type="Stop",
            time_of_day_id=custom_pm,
            start_time=time(15, 30),
            arrival_time=None,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="pm1",
        ),
    )
    by_tod = {custom_am: am_stops, custom_pm: pm_stops}
    client.get_stop_info = AsyncMock(
        side_effect=lambda _s, _p, _sid, tid: MagicMock(
            vehicle_location=None, student_stops=by_tod.get(tid, ())
        )
    )
    coordinator = HCBDataCoordinator(hass, entry)

    day1_early = datetime(2026, 9, 2, 6, 0, tzinfo=UTC)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day1_early,
    ):
        await coordinator.async_config_entry_first_refresh()
    assert coordinator.update_interval == IDLE_UPDATE_INTERVAL

    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 2, 6, 55, tzinfo=UTC),
    ):
        await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(minutes=5)

    # Failed day rollover keeps cached schedule intact and backs off retries
    day2_evening = datetime(2026, 9, 3, 20, 0, tzinfo=UTC)
    client.get_parent_info = AsyncMock(
        side_effect=HcbConnectionError("offline", error_kind="network")
    )
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day2_evening,
    ):
        updated = await coordinator._async_update_data()
    assert updated["student1"].schedules["am"].stop_arrival_time == time(7, 32)
    assert client.get_parent_info.await_count == 1

    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day2_evening + timedelta(minutes=1),
    ):
        await coordinator._async_update_data()
    assert client.get_parent_info.await_count == 1

    # Subsequent rollover in active window reloads schedules without double poll
    day3_morning = datetime(2026, 9, 4, 7, 15, tzinfo=UTC)
    client.get_parent_info = AsyncMock(return_value=parent)
    client.get_stop_info.reset_mock()
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day3_morning,
    ):
        refreshed = await coordinator._async_update_data()
    assert refreshed["student1"].schedules["am"].stop_arrival_time == time(7, 32)
    assert client.get_stop_info.await_count == TIME_OF_DAY_COUNT
    assert coordinator.update_interval == coordinator._base_update_interval


async def test_redact_id_and_reload_on_student_shape_change(
    hass: HomeAssistant,
) -> None:
    """Short/long IDs redact safely and student shape changes trigger entry reload."""
    from custom_components.here_comes_the_bus.coordinator import (  # noqa: PLC0415
        _redact_id,
    )

    assert _redact_id("abc") == "***"
    assert _redact_id("student1234") == "...1234"

    entry = _make_entry(options={CONF_ARRIVAL_ESTIMATES: False})
    client = entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    am_tod = MagicMock(id=TimeOfDay.AM)
    am_tod.name = "AM"
    client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[MagicMock(first_name="Alice", student_id="student1")],
            times=(am_tod,),
        )
    )
    client.get_stop_info = AsyncMock(
        return_value=MagicMock(vehicle_location=None, student_stops=STUDENT_STOPS)
    )
    coordinator = HCBDataCoordinator(hass, entry)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 2, 6, 0, tzinfo=UTC),
    ):
        await coordinator.async_config_entry_first_refresh()

    # Day 2 adds a second student -> triggers async_reload for the config entry
    client.get_parent_info = AsyncMock(
        return_value=MagicMock(
            account_id="parent_id",
            students=[
                MagicMock(first_name="Alice", student_id="student1"),
                MagicMock(first_name="Bob", student_id="student2"),
            ],
            times=(am_tod,),
        )
    )
    with (
        patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=datetime(2026, 9, 3, 6, 0, tzinfo=UTC),
        ),
        patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload,
    ):
        refreshed = await coordinator._async_update_data()
    mock_schedule_reload.assert_called_once_with(entry.entry_id)
    assert set(refreshed) == {"student1", "student2"}

    # Empty AM stops mark the period inactive so default AM windows are not polled
    client.get_stop_info = AsyncMock(
        return_value=MagicMock(vehicle_location=None, student_stops=[])
    )
    coordinator2 = HCBDataCoordinator(
        hass, _make_entry(options={CONF_ARRIVAL_ESTIMATES: False})
    )
    coordinator2._client = client
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 2, 7, 0, tzinfo=UTC),
    ):
        await coordinator2.async_config_entry_first_refresh()
    student = coordinator2.data["student1"]
    assert student.schedules["am"].has_stops is False
    assert coordinator2._active_period(student, time(7, 0)) is None


async def test_daily_schedule_refresh_waits_for_weekday_morning_window(
    hass: HomeAssistant,
) -> None:
    """Defer daily schedule refresh on weekends and overnight until morning."""
    entry = _make_entry(options={CONF_ARRIVAL_ESTIMATES: False})
    client = entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    am_tod = MagicMock(id=TimeOfDay.AM)
    am_tod.name = "AM"
    pm_tod = MagicMock(id=TimeOfDay.PM)
    pm_tod.name = "PM"
    parent = MagicMock(
        account_id="parent_id",
        students=[MagicMock(first_name="Alice", student_id="student1")],
        times=(am_tod, pm_tod),
    )
    client.get_parent_info = AsyncMock(return_value=parent)
    am_stops = (
        MagicMock(
            stop_type="Stop",
            time_of_day_id=TimeOfDay.AM,
            start_time=time(7, 30),
            arrival_time=None,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="am1",
        ),
    )
    pm_stops = (
        MagicMock(
            stop_type="Stop",
            time_of_day_id=TimeOfDay.PM,
            start_time=time(15, 30),
            arrival_time=None,
            latitude=LATITUDE,
            longitude=LONGITUDE,
            stop_id="pm1",
        ),
    )
    by_tod = {TimeOfDay.AM: am_stops, TimeOfDay.PM: pm_stops}
    client.get_stop_info = AsyncMock(
        side_effect=lambda _s, _p, _sid, tid: MagicMock(
            vehicle_location=None, student_stops=by_tod.get(tid, ())
        )
    )
    coordinator = HCBDataCoordinator(hass, entry)

    # Friday afternoon setup -> AM polling starts at 07:00, refresh opens at 06:00
    friday_pm = datetime(2026, 9, 4, 15, 0, tzinfo=UTC)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=friday_pm,
    ):
        await coordinator.async_config_entry_first_refresh()
    client.get_parent_info.reset_mock()
    client.get_stop_info.reset_mock()

    # Saturday morning and Monday overnight (00:05, 05:59) must not hit the API
    for skipped_time in (
        datetime(2026, 9, 5, 7, 0, tzinfo=UTC),
        datetime(2026, 9, 7, 0, 5, tzinfo=UTC),
        datetime(2026, 9, 7, 5, 59, tzinfo=UTC),
    ):
        with patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=skipped_time,
        ):
            await coordinator._async_update_data()
    assert client.get_parent_info.await_count == 0
    assert client.get_stop_info.await_count == 0

    # Monday at 06:00 (1 hour before AM window) refreshes schedules
    monday_refresh = datetime(2026, 9, 7, 6, 0, tzinfo=UTC)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=monday_refresh,
    ):
        await coordinator._async_update_data()
    assert client.get_parent_info.await_count == 1
    assert client.get_stop_info.await_count == len(parent.times)


async def test_empty_schedule_refresh_retries_and_recovers(
    hass: HomeAssistant,
) -> None:
    """Retry empty schedule responses without losing MID shape or polling all day."""
    entry = _make_entry(options={CONF_ARRIVAL_ESTIMATES: False})
    client = entry.runtime_data.client
    client.get_school_id = AsyncMock(return_value="school_id")
    tods = []
    for tod_id, name in (
        (TimeOfDay.AM, "AM"),
        (TimeOfDay.MID, "MID"),
        (TimeOfDay.PM, "PM"),
    ):
        tod = MagicMock(id=tod_id)
        tod.name = name
        tods.append(tod)
    parent = MagicMock(
        account_id="parent_id",
        students=[MagicMock(first_name="Alice", student_id="student1")],
        times=tuple(tods),
    )
    client.get_parent_info = AsyncMock(return_value=parent)
    populated = {
        TimeOfDay.AM: (
            MagicMock(
                stop_type="Stop",
                time_of_day_id=TimeOfDay.AM,
                start_time=time(7, 30),
                arrival_time=None,
                latitude=LATITUDE,
                longitude=LONGITUDE,
                stop_id="am1",
            ),
        ),
        TimeOfDay.MID: (
            MagicMock(
                stop_type="Stop",
                time_of_day_id=TimeOfDay.MID,
                start_time=time(11, 30),
                arrival_time=None,
                latitude=LATITUDE,
                longitude=LONGITUDE,
                stop_id="mid1",
            ),
        ),
        TimeOfDay.PM: (
            MagicMock(
                stop_type="Stop",
                time_of_day_id=TimeOfDay.PM,
                start_time=time(15, 30),
                arrival_time=None,
                latitude=LATITUDE,
                longitude=LONGITUDE,
                stop_id="pm1",
            ),
        ),
    }
    current_stops: dict[str, tuple[MagicMock, ...]] = dict(populated)
    client.get_stop_info = AsyncMock(
        side_effect=lambda _s, _p, _sid, tid: MagicMock(
            vehicle_location=None, student_stops=current_stops.get(tid, ())
        )
    )
    coordinator = HCBDataCoordinator(hass, entry)

    day1 = datetime(2026, 9, 2, 15, 0, tzinfo=UTC)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day1,
    ):
        await coordinator.async_config_entry_first_refresh()
    assert coordinator.data["student1"].has_mid_stops is True

    # Day 2 at 06:00: API temporarily returns empty stops for all periods
    current_stops.clear()
    day2_empty = datetime(2026, 9, 3, 6, 0, tzinfo=UTC)
    with (
        patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=day2_empty,
        ),
        patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload,
    ):
        coordinator.data = await coordinator._async_update_data()
    student = coordinator.data["student1"]
    assert student.schedules["am"].has_stops is False
    assert student.has_mid_stops is True
    assert coordinator._schedules_incomplete is True
    assert coordinator._schedule_refresh_time() == DEFAULT_SCHEDULE_REFRESH_TIME
    mock_schedule_reload.assert_not_called()

    # Backoff prevents immediate retry at 06:05
    client.get_parent_info.reset_mock()
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=day2_empty + timedelta(minutes=5),
    ):
        await coordinator._async_update_data()
    assert client.get_parent_info.await_count == 0

    # Once stops publish at 06:15, retry recovers without spurious reload
    current_stops.update(populated)
    with (
        patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=day2_empty + timedelta(minutes=15),
        ),
        patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload,
    ):
        coordinator.data = await coordinator._async_update_data()
    recovered = coordinator.data["student1"]
    assert recovered.schedules["am"].has_stops is True
    assert recovered.schedules["pm"].has_stops is True
    assert recovered.has_mid_stops is True
    assert coordinator._schedules_incomplete is False
    mock_schedule_reload.assert_not_called()

    # Bus resumes normal active polling inside the morning window
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 3, 7, 5, tzinfo=UTC),
    ):
        await coordinator._async_update_data()
    assert coordinator.update_interval == coordinator._base_update_interval
