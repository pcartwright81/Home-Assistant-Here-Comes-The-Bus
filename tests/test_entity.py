"""Tests the entity module."""

from unittest.mock import MagicMock, patch

from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import EntityDescription

from custom_components.here_comes_the_bus.const import BUS, DOMAIN, HERE_COMES_THE_BUS
from custom_components.here_comes_the_bus.data import StudentData, VehicleTelemetry
from custom_components.here_comes_the_bus.entity import HCBEntity


async def test_hcb_entity_properties() -> None:
    """Test the properties of the HCBEntity class."""
    coordinator = MagicMock()
    coordinator.last_update_success = True
    student = StudentData(first_name="Alice", student_id="student1")
    coordinator.data = {student.student_id: student}
    description = EntityDescription(key="test_sensor", name="Test Sensor")
    entity = HCBEntity(coordinator, student, description)

    assert entity.has_entity_name is True
    assert entity.name == "Test Sensor"
    assert entity.unique_id == f"{student.student_id}_{description.key}".lower()
    assert entity.icon == "mdi:bus"
    assert entity.available is True
    assert entity.device_info == {
        "entry_type": DeviceEntryType.SERVICE,
        "identifiers": {(DOMAIN, student.student_id)},
        "manufacturer": HERE_COMES_THE_BUS,
        "name": f"{student.first_name} {BUS}",
    }

    updated = StudentData(
        first_name="Alice",
        student_id="student1",
        telemetry=VehicleTelemetry(speed=30),
    )
    coordinator.data = {student.student_id: updated}
    assert entity.student is updated

    coordinator.data = None
    assert entity.available is False
    with patch.object(entity, "async_write_ha_state") as mock_write:
        entity._handle_coordinator_update()
        mock_write.assert_called_once()
