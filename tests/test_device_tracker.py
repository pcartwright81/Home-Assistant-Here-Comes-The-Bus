"""Test the device tracker module."""

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from custom_components.here_comes_the_bus.data import (
    StudentData,
    VehicleTelemetry,
)
from custom_components.here_comes_the_bus.device_tracker import (
    DEVICE_TRACKERS,
    HCBTracker,
    async_setup_entry,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_device_tracker_setup_entry(hass: HomeAssistant) -> None:
    """Test the async_setup_entry function."""
    entry = MagicMock()
    coordinator = MagicMock()
    coordinator.data = {
        "student1": StudentData(first_name="Alice", student_id="student1"),
        "student2": StudentData(first_name="Bob", student_id="student2"),
    }
    entry.runtime_data = MagicMock(coordinator=coordinator)
    async_add_entities = MagicMock()

    await async_setup_entry(hass, entry, async_add_entities)

    # Convert the generator expression to a list before checking its length
    entities = list(async_add_entities.call_args[0][0])

    # Assert that async_add_entities was called with the expected device trackers
    assert async_add_entities.call_count == 1
    assert len(entities) == len(DEVICE_TRACKERS) * len(coordinator.data)


async def test_device_tracker_properties() -> None:
    """Test the properties of the HCBTracker class."""
    coordinator = MagicMock()
    student = StudentData(
        first_name="Alice",
        student_id="student1",
        telemetry=VehicleTelemetry(
            latitude=37.7749,
            longitude=-122.4194,
            address="123 Main St",
        ),
    )

    description = DEVICE_TRACKERS[0]
    tracker = HCBTracker(coordinator, student, description)

    # location_name override was removed (deprecated on TrackerEntity,
    # unsupported from HA 2027.7); the address is reported by the
    # dedicated address sensor instead.
    assert "location_name" not in HCBTracker.__dict__
    assert tracker.latitude == student.telemetry.latitude
    assert tracker.longitude == student.telemetry.longitude
    assert tracker.location_accuracy == 100  # noqa: PLR2004

    # Test with empty coordinator data
    coordinator.data = {}
    with patch.object(tracker, "async_write_ha_state") as mock_write_state:
        tracker._handle_coordinator_update()
        mock_write_state.assert_called_once()

    # Test with coordinator data containing the student
    coordinator.data = {student.student_id: student}
    with patch.object(tracker, "async_write_ha_state") as mock_write_state:
        tracker._handle_coordinator_update()
        mock_write_state.assert_called_once()

    # Test with coordinator data not containing the student
    coordinator.data = {
        "student2": StudentData(first_name="Bob", student_id="student2")
    }
    with patch.object(tracker, "async_write_ha_state") as mock_write_state:
        tracker._handle_coordinator_update()
        mock_write_state.assert_called_once()
