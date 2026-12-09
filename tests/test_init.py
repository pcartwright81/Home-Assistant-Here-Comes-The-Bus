"""Test the init module."""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.here_comes_the_bus import (
    CONFIG_ENTRY_VERSION,
    async_migrate_entry,
    async_reload_entry,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.here_comes_the_bus.const import API_TIMEOUT_SECONDS, DOMAIN
from custom_components.here_comes_the_bus.data import StudentData

if TYPE_CHECKING:
    from collections.abc import Generator

    from homeassistant.core import HomeAssistant


@pytest.fixture(autouse=True)
def skip_first_refresh() -> Generator:
    """Skip the first refresh."""
    with patch(
        "custom_components.here_comes_the_bus.coordinator.HCBDataCoordinator.async_config_entry_first_refresh",
        return_value=None,
    ):
        yield


async def test_async_setup_entry(hass: HomeAssistant) -> None:
    """Test the async_setup_entry function."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="setup-entry", data={})
    entry.add_to_hass(hass)
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry.add_update_listener = MagicMock()

    with (
        patch(
            "custom_components.here_comes_the_bus.HCBDataCoordinator"
        ) as mock_coordinator,
        patch(
            "custom_components.here_comes_the_bus.async_get_loaded_integration"
        ) as mock_get_loaded_integration,
        patch("custom_components.here_comes_the_bus.HcbSoapClient") as mock_client,
        patch(
            "custom_components.here_comes_the_bus.async_get_clientsession"
        ) as mock_session,
    ):
        mock_coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.return_value.eta_enabled = True
        mock_coordinator.return_value.data = {}
        mock_get_loaded_integration.return_value = MagicMock()
        result = await async_setup_entry(hass, entry)
        assert result is True
        mock_client.assert_called_once_with(
            session=mock_session.return_value,
            timeout=aiohttp.ClientTimeout(total=API_TIMEOUT_SECONDS),
        )
        mock_coordinator.assert_called_once_with(
            hass, entry, client=mock_client.return_value
        )
        mock_coordinator.return_value.async_config_entry_first_refresh.assert_called_once()
        hass.config_entries.async_forward_entry_setups.assert_called_once_with(
            entry, [Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.SENSOR]
        )
        entry.add_update_listener.assert_called_once_with(async_reload_entry)


async def test_async_setup_entry_removes_disabled_eta_entities(
    hass: HomeAssistant,
) -> None:
    """Disabling arrival estimates removes orphaned ETA entities from registry."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="eta-off", data={})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    eta_entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "student1_stop_eta", config_entry=entry
    )
    bus_entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "student1_bus_name", config_entry=entry
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    with (
        patch(
            "custom_components.here_comes_the_bus.HCBDataCoordinator"
        ) as mock_coordinator,
        patch("custom_components.here_comes_the_bus.async_get_loaded_integration"),
        patch("custom_components.here_comes_the_bus.HcbSoapClient"),
    ):
        mock_coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.return_value.eta_enabled = False
        assert await async_setup_entry(hass, entry) is True

    assert ent_reg.async_get(eta_entity.entity_id) is None
    assert ent_reg.async_get(bus_entity.entity_id) is not None


async def test_async_setup_entry_removes_orphaned_mid_entities(
    hass: HomeAssistant,
) -> None:
    """Students without mid-day stops have stale mid entities removed."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="mid-prune", data={})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    stale_mid = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "student1_mid_stop_arrival_time", config_entry=entry
    )
    active_mid = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "student2_mid_stop_arrival_time", config_entry=entry
    )
    keep_am = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "student1_am_stop_arrival_time", config_entry=entry
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    with (
        patch(
            "custom_components.here_comes_the_bus.HCBDataCoordinator"
        ) as mock_coordinator,
        patch("custom_components.here_comes_the_bus.async_get_loaded_integration"),
        patch("custom_components.here_comes_the_bus.HcbSoapClient"),
    ):
        mock_coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        mock_coordinator.return_value.eta_enabled = True
        mock_coordinator.return_value.data = {
            "student1": StudentData("Alice", "student1", has_mid_stops=False),
            "student2": StudentData("Bob", "student2", has_mid_stops=True),
        }
        assert await async_setup_entry(hass, entry) is True

    assert ent_reg.async_get(stale_mid.entity_id) is None
    assert ent_reg.async_get(active_mid.entity_id) is not None
    assert ent_reg.async_get(keep_am.entity_id) is not None


async def test_async_unload_entry(hass: HomeAssistant) -> None:
    """Test the async_unload_entry function flushes pending saves."""
    entry = MagicMock()
    entry.runtime_data.coordinator.eta.async_flush_completion = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    result = await async_unload_entry(hass, entry)
    assert result is True
    entry.runtime_data.coordinator.eta.async_flush_completion.assert_awaited_once()
    hass.config_entries.async_unload_platforms.assert_awaited_once_with(
        entry, [Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.SENSOR]
    )


async def test_async_reload_entry(hass: HomeAssistant) -> None:
    """Test the async_reload_entry function."""
    entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    await async_reload_entry(hass, entry)
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_async_migrate_entry_v1_to_v2(hass: HomeAssistant) -> None:
    """Migrate v1 first_name unique IDs to immutable student_id unique IDs."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="migrate-v1", version=1)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "student1")},
        name="Alice Bus",
    )
    other_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("other_domain", "other")},
        name="Other",
    )
    migrated = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "alice_bus_speed",
        config_entry=entry,
        device_id=device.id,
    )
    already_same = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "student1_bus_heading",
        config_entry=entry,
        device_id=device.id,
    )
    no_device = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "alice_bus_address",
        config_entry=entry,
    )
    wrong_domain_device = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "alice_bus_ignition",
        config_entry=entry,
        device_id=other_device.id,
    )
    ghost_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "ghost")},
        name="Ghost Bus",
    )
    missing_device = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "alice_bus_log_time",
        config_entry=entry,
        device_id=ghost_device.id,
    )

    real_get = dev_reg.async_get

    def get_device(device_id: str) -> dr.DeviceEntry | None:
        if device_id == ghost_device.id:
            return None
        return real_get(device_id)

    with patch.object(dev_reg, "async_get", side_effect=get_device):
        assert await async_migrate_entry(hass, entry) is True

    assert entry.version == CONFIG_ENTRY_VERSION
    assert ent_reg.async_get(migrated.entity_id).unique_id == "student1_speed"
    assert ent_reg.async_get(already_same.entity_id).unique_id == "student1_heading"
    assert ent_reg.async_get(no_device.entity_id).unique_id == "alice_bus_address"
    assert (
        ent_reg.async_get(wrong_domain_device.entity_id).unique_id
        == "alice_bus_ignition"
    )
    assert ent_reg.async_get(missing_device.entity_id).unique_id == "alice_bus_log_time"

    # Already-migrated entry returns True immediately
    assert await async_migrate_entry(hass, entry) is True

    # Unsupported future version returns False instead of silently proceeding
    future_entry = MockConfigEntry(
        domain=DOMAIN, entry_id="future-v", version=CONFIG_ENTRY_VERSION + 1
    )
    assert await async_migrate_entry(hass, future_entry) is False


async def test_async_migrate_entry_skips_colliding_unique_id(
    hass: HomeAssistant,
) -> None:
    """Skip renaming when the target v2 unique_id is already registered."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="migrate-collision", version=1)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "student1")},
        name="Alice Bus",
    )
    legacy = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "alice_bus_speed",
        config_entry=entry,
        device_id=device.id,
    )
    existing_v2 = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "student1_speed",
        config_entry=entry,
        device_id=device.id,
    )

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == CONFIG_ENTRY_VERSION
    assert ent_reg.async_get(legacy.entity_id).unique_id == "alice_bus_speed"
    assert ent_reg.async_get(existing_v2.entity_id).unique_id == "student1_speed"


async def test_async_remove_entry_cleans_storage(hass: HomeAssistant) -> None:
    """Removing a config entry deletes both ETA storage files."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="remove-me")
    with patch("custom_components.here_comes_the_bus.Store") as mock_store:
        mock_store.return_value.async_remove = AsyncMock()
        await async_remove_entry(hass, entry)
    expected_store_count = 2
    assert mock_store.call_count == expected_store_count
    assert mock_store.return_value.async_remove.await_count == expected_store_count
