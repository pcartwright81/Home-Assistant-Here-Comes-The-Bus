"""Tests for config flow."""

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
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from pytest_homeassistant.common import MockConfigEntry

from custom_components.here_comes_the_bus import async_reload_entry
from custom_components.here_comes_the_bus.config_flow import (
    CannotConnectError,
    HCBConfigFlowHandler,
    InvalidAuthError,
)
from custom_components.here_comes_the_bus.const import (
    CONF_ARRIVAL_ESTIMATES,
    CONF_DIRECTIONS,
    CONF_INFER_STOP,
    CONF_SCHOOL_CODE,
    CONF_START_TIME_OFFSET,
    CONF_STOP_ANNOUNCEMENTS,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
)
from custom_components.here_comes_the_bus.data import StudentData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# Mock data
MOCK_USER_INPUT = {
    CONF_USERNAME: "test_username",
    CONF_PASSWORD: "test_password",
    CONF_SCHOOL_CODE: "test_school_code",
    CONF_UPDATE_INTERVAL: 20,
    CONF_START_TIME_OFFSET: -30,
}


async def test_async_step_user_success(hass: HomeAssistant) -> None:
    """Test successful user step and duplicate unique_id prevention."""
    with (
        patch(
            "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
            return_value="test_account_id",
        ),
        patch(
            "custom_components.here_comes_the_bus.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=MOCK_USER_INPUT
        )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
        assert result["title"] == "Here Comes The Bus"
        assert result["data"] == MOCK_USER_INPUT

        # Attempting to add the same account a second time aborts
        duplicate = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        duplicate = await hass.config_entries.flow.async_configure(
            duplicate["flow_id"], user_input=MOCK_USER_INPUT
        )
        assert duplicate["type"] == data_entry_flow.FlowResultType.ABORT
        assert duplicate["reason"] == "already_configured"


async def test_async_step_user_invalid_auth(hass: HomeAssistant) -> None:
    """Test invalid authentication."""
    with patch(
        "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
        side_effect=InvalidAuthError,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=MOCK_USER_INPUT
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}


async def test_async_step_user_cannot_connect(hass: HomeAssistant) -> None:
    """Test connection error during authentication."""
    with patch(
        "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
        side_effect=CannotConnectError,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=MOCK_USER_INPUT
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "cannot_connect"}


async def test_async_step_user_unknown_error(hass: HomeAssistant) -> None:
    """Test unknown error during authentication."""
    with patch(
        "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=MOCK_USER_INPUT
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "unknown"}


async def test_credentials(hass: HomeAssistant) -> None:
    """Test the test_credentials method across valid, invalid, and network failures."""
    handler = HCBConfigFlowHandler()
    handler.hass = hass
    user_input = {
        "school_code": "test_school",
        "username": "test_user",
        "password": "test_password",
    }

    with patch(
        "custom_components.here_comes_the_bus.config_flow.HcbSoapClient"
    ) as mock_client:
        mock_client.return_value.get_school_id = AsyncMock(return_value="school_id")
        mock_client.return_value.get_parent_info = AsyncMock(
            return_value=MagicMock(account_id="account_id")
        )
        assert await handler.test_credentials(user_input) == "account_id"

        # Empty account_id must raise InvalidAuthError
        mock_client.return_value.get_parent_info = AsyncMock(
            return_value=MagicMock(account_id="")
        )
        with pytest.raises(InvalidAuthError):
            await handler.test_credentials(user_input)

        # Non-zero API status or invalid input raise InvalidAuthError
        for auth_exc in (
            HcbStatusError("bad login", api_status_code="1"),
            ValueError("invalid xml char"),
        ):
            mock_client.return_value.get_parent_info = AsyncMock(side_effect=auth_exc)
            with pytest.raises(InvalidAuthError):
                await handler.test_credentials(user_input)

        # SOAP Fault (no api_status_code), parse error, generic HcbApiError, and
        # transport errors raise CannotConnectError
        for conn_exc in (
            HcbStatusError("soap fault", api_status_code=None),
            HcbParseError("html maintenance page"),
            HcbApiError("generic api error"),
            HcbConnectionError("network error", error_kind="network"),
            aiohttp.ClientError("network down"),
        ):
            mock_client.return_value.get_parent_info = AsyncMock(side_effect=conn_exc)
            with pytest.raises(CannotConnectError):
                await handler.test_credentials(user_input)

        # Empty school_id raises InvalidAuthError
        mock_client.return_value.get_school_id = AsyncMock(return_value="")
        with pytest.raises(InvalidAuthError):
            await handler.test_credentials(user_input)

        # Network error on get_school_id raises CannotConnectError
        mock_client.return_value.get_school_id = AsyncMock(
            side_effect=TimeoutError("timeout")
        )
        with pytest.raises(CannotConnectError):
            await handler.test_credentials(user_input)

    # Blank whitespace fields raise InvalidAuthError immediately
    with pytest.raises(InvalidAuthError):
        await handler.test_credentials(
            {"school_code": "   ", "username": "u", "password": "p"}
        )


async def test_reauth_flow(hass: HomeAssistant) -> None:
    """Test reauth error handling, account mismatch abort, and credential update."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_USER_INPUT,
        unique_id="test_school_code_account1",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    reauth_input = {
        CONF_SCHOOL_CODE: "test_school_code",
        CONF_USERNAME: "new_user",
        CONF_PASSWORD: "new_password",
    }
    for exc, expected_error in (
        (CannotConnectError, "cannot_connect"),
        (InvalidAuthError, "invalid_auth"),
        (RuntimeError("boom"), "unknown"),
    ):
        with patch(
            "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
            side_effect=exc,
        ):
            failed = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                user_input=reauth_input,
            )
            assert failed["type"] == data_entry_flow.FlowResultType.FORM
            assert failed["errors"] == {"base": expected_error}

    # Reauthenticating against a different account aborts with wrong_account
    mismatch_flow = await entry.start_reauth_flow(hass)
    with patch(
        "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
        return_value="different_account",
    ):
        aborted = await hass.config_entries.flow.async_configure(
            mismatch_flow["flow_id"],
            user_input=reauth_input,
        )
        assert aborted["type"] == data_entry_flow.FlowResultType.ABORT
        assert aborted["reason"] == "wrong_account"

    with (
        patch(
            "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
            return_value="account1",
        ),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()),
    ):
        success = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input=reauth_input,
        )
        assert success["type"] == data_entry_flow.FlowResultType.ABORT
        assert success["reason"] == "reauth_successful"
        assert entry.data[CONF_SCHOOL_CODE] == "test_school_code"
        assert entry.data[CONF_USERNAME] == "new_user"
        assert entry.data[CONF_PASSWORD] == "new_password"


async def test_reauth_flow_legacy_entry_backfills_unique_id(
    hass: HomeAssistant,
) -> None:
    """Legacy entries without a unique_id can reauth and get unique_id backfilled."""
    legacy_entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_USER_INPUT,
        unique_id=None,
    )
    legacy_entry.add_to_hass(hass)
    flow = await legacy_entry.start_reauth_flow(hass)
    reauth_input = {
        CONF_SCHOOL_CODE: "test_school_code",
        CONF_USERNAME: "updated_user",
        CONF_PASSWORD: "updated_password",
    }
    with (
        patch(
            "custom_components.here_comes_the_bus.config_flow.HCBConfigFlowHandler.test_credentials",
            return_value="legacy_acct",
        ),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=reauth_input
        )
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert legacy_entry.unique_id == "test_school_code_legacy_acct"
    assert legacy_entry.data[CONF_USERNAME] == "updated_user"


async def test_inferred_stop_options(hass: HomeAssistant) -> None:
    """Inference is opt-in and can be enabled through an existing entry's options."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_USER_INPUT, version=HCBConfigFlowHandler.VERSION
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["data_schema"]({}) == {
        CONF_ARRIVAL_ESTIMATES: True,
        CONF_INFER_STOP: False,
        CONF_STOP_ANNOUNCEMENTS: True,
        CONF_UPDATE_INTERVAL: 20,
        CONF_START_TIME_OFFSET: -30,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_INFER_STOP: True}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_INFER_STOP] is True


async def test_start_time_offset_and_update_interval_options(
    hass: HomeAssistant,
) -> None:
    """Start time offset and update interval can be updated via options."""
    updated_offset = -45
    updated_interval = 45
    entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_USER_INPUT, version=HCBConfigFlowHandler.VERSION
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_START_TIME_OFFSET: updated_offset,
            CONF_UPDATE_INTERVAL: updated_interval,
        },
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_START_TIME_OFFSET] == updated_offset
    assert entry.options[CONF_UPDATE_INTERVAL] == updated_interval


async def test_per_student_direction_options(hass: HomeAssistant) -> None:
    """Changing one child's direction preserves other children, mid, and global opts."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_USER_INPUT,
        version=HCBConfigFlowHandler.VERSION,
        options={
            CONF_DIRECTIONS: {
                "other": {"am": "N", "pm": "S"},
                "s": {"mid": "NE"},
            }
        },
    )
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock(
        coordinator=MagicMock(
            data={
                "s": StudentData("Alice", "s"),
                "m": StudentData("Ben", "m", has_mid_stops=True),
            }
        )
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({})["student_id"] == ""
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_INFER_STOP: True,
            CONF_STOP_ANNOUNCEMENTS: True,
            "student_id": "s",
        },
    )
    assert result["step_id"] == "directions"
    assert result["data_schema"]({}) == {"am": "auto", "pm": "auto"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"am": "E", "pm": "W"}
    )
    assert entry.options[CONF_DIRECTIONS] == {
        "other": {"am": "N", "pm": "S"},
        "s": {"mid": "NE", "am": "E", "pm": "W"},
    }
    assert entry.options[CONF_INFER_STOP]

    # Students with mid-day stops also get a midday direction option
    mid_flow = await hass.config_entries.options.async_init(entry.entry_id)
    mid_flow = await hass.config_entries.options.async_configure(
        mid_flow["flow_id"], user_input={"student_id": "m"}
    )
    assert mid_flow["data_schema"]({}) == {"am": "auto", "mid": "auto", "pm": "auto"}


async def test_arrival_estimates_toggle_reloads_and_preserves_options(
    hass: HomeAssistant,
) -> None:
    """Disabling and re-enabling estimates reloads with other preferences intact."""
    directions = {"student1": {"am": "N", "pm": "S"}}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_USER_INPUT,
        version=HCBConfigFlowHandler.VERSION,
        options={CONF_DIRECTIONS: directions, CONF_INFER_STOP: True},
    )
    entry.add_to_hass(hass)
    entry.add_update_listener(async_reload_entry)
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        for enabled in (False, True):
            result = await hass.config_entries.options.async_init(entry.entry_id)
            assert result["data_schema"]({})[CONF_ARRIVAL_ESTIMATES] is not enabled
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input={CONF_ARRIVAL_ESTIMATES: enabled}
            )
            await hass.async_block_till_done()
            assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
            assert entry.options[CONF_ARRIVAL_ESTIMATES] is enabled
            assert entry.options[CONF_DIRECTIONS] == directions
            assert entry.options[CONF_INFER_STOP] is True
            reload.assert_awaited_once_with(entry.entry_id)
            reload.reset_mock()
