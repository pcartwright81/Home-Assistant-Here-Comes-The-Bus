"""HCB class."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BUS, DOMAIN, HERE_COMES_THE_BUS
from .coordinator import HCBDataCoordinator

if TYPE_CHECKING:
    from homeassistant.helpers.entity import EntityDescription

    from .data import StudentData


class HCBEntity(CoordinatorEntity[HCBDataCoordinator]):
    """Base entity for Here Comes The Bus."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HCBDataCoordinator,
        student: StudentData,
        description: EntityDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._student = student
        self._student_id = student.student_id
        self.entity_description = description
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, student.student_id)},
            manufacturer=HERE_COMES_THE_BUS,
            name=f"{student.first_name} {BUS}",
        )

    @property
    def student(self) -> StudentData:
        """Return the latest student snapshot from the coordinator."""
        if self.coordinator.data and self._student_id in self.coordinator.data:
            self._student = self.coordinator.data[self._student_id]
        return self._student

    @property
    def available(self) -> bool:
        """Return True when the coordinator has current data for this student."""
        return (
            super().available
            and self.coordinator.data is not None
            and self._student_id in self.coordinator.data
        )

    @property
    def unique_id(self) -> str:
        """Return a stable unique identifier keyed on immutable student_id."""
        return f"{self._student_id}_{self.entity_description.key}".lower()

    @property
    def icon(self) -> str | None:
        """Return the icon to use in the frontend."""
        return "mdi:bus"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        if self.coordinator.data and self._student_id in self.coordinator.data:
            self._student = self.coordinator.data[self._student_id]
            self.async_write_ha_state()
