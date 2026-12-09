"""
Custom integration to integrate Here comes the bus with Home Assistant.

For more details about this integration, please refer to
https://github.com/pcartwright81/Home-Assistant-Here-Comes-The-Bus
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hcb_soap_client import HcbSoapClient
from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_loaded_integration

from .const import BUS, DOMAIN, ETA_ENTITY_KEYS, LOGGER
from .coordinator import HCBDataCoordinator
from .data import HCBData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .data import HCBConfigEntry

PLATFORMS = [Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.SENSOR]
CONFIG_ENTRY_VERSION = 2


async def async_migrate_entry(hass: HomeAssistant, entry: HCBConfigEntry) -> bool:
    """Migrate v1 entries from first_name-based to student_id-based unique IDs."""
    if entry.version >= CONFIG_ENTRY_VERSION:
        return True

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    marker = f"_{BUS.lower()}_"

    for entity_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity_entry.device_id is None or marker not in entity_entry.unique_id:
            continue
        device = dev_reg.async_get(entity_entry.device_id)
        if device is None:
            continue
        student_id = next(
            (ident for domain, ident in device.identifiers if domain == DOMAIN),
            None,
        )
        if student_id is None:
            continue
        _, key = entity_entry.unique_id.split(marker, 1)
        new_unique_id = f"{student_id}_{key}".lower()
        if new_unique_id != entity_entry.unique_id:
            if ent_reg.async_get_entity_id(entity_entry.domain, DOMAIN, new_unique_id):
                LOGGER.warning(
                    "Skipping migration for %s; target unique_id %s already exists",
                    entity_entry.entity_id,
                    new_unique_id,
                )
                continue
            LOGGER.debug(
                "Migrating entity %s unique_id from %s to %s",
                entity_entry.entity_id,
                entity_entry.unique_id,
                new_unique_id,
            )
            ent_reg.async_update_entity(
                entity_entry.entity_id, new_unique_id=new_unique_id
            )

    hass.config_entries.async_update_entry(entry, version=CONFIG_ENTRY_VERSION)
    return True


def _remove_disabled_eta_entities(hass: HomeAssistant, entry_id: str) -> None:
    """Remove orphaned ETA entities when arrival estimates are turned off."""
    ent_reg = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
        if any(entity_entry.unique_id.endswith(f"_{key}") for key in ETA_ENTITY_KEYS):
            ent_reg.async_remove(entity_entry.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: HCBConfigEntry) -> bool:
    """Set up Here Comes the Bus integration from a config entry."""
    client = HcbSoapClient(session=async_get_clientsession(hass))
    coordinator = HCBDataCoordinator(hass, entry, client=client)
    entry.runtime_data = HCBData(
        client=client,
        integration=async_get_loaded_integration(hass, entry.domain),
        coordinator=coordinator,
    )
    await coordinator.async_config_entry_first_refresh()
    if not coordinator.eta_enabled:
        _remove_disabled_eta_entities(hass, entry.entry_id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: HCBConfigEntry,
) -> bool:
    """Handle unloading of an entry."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None and hasattr(runtime, "coordinator"):
        await runtime.coordinator.eta.async_flush_completion()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant,
    entry: HCBConfigEntry,
) -> None:
    """Delete persisted ETA storage when a config entry is removed."""
    for key in (
        f"{DOMAIN}.eta_completed.{entry.entry_id}",
        f"{DOMAIN}.eta_trips.{entry.entry_id}",
    ):
        await Store(hass, 1, key).async_remove()


async def async_reload_entry(
    hass: HomeAssistant,
    entry: HCBConfigEntry,
) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)
