"""Adds config flow for Here comes the bus."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import aiohttp
import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from hcb_soap_client import (
    HcbApiError,
    HcbParseError,
    HcbSoapClient,
    HcbStatusError,
)
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_TIMEOUT_SECONDS,
    CONF_DIRECTIONS,
    CONF_SCHOOL_CODE,
    CONF_START_TIME_OFFSET,
    CONF_UPDATE_INTERVAL,
    DEFAULT_ETA_OPTIONS,
    DEFAULT_START_TIME_OFFSET,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    HERE_COMES_THE_BUS,
    LOGGER,
    MAX_START_TIME_OFFSET,
    MAX_UPDATE_INTERVAL,
    MIN_START_TIME_OFFSET,
    MIN_UPDATE_INTERVAL,
    TRANSIENT_ERRORS,
    read_clamped_int,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Mapping


class CannotConnectError(HomeAssistantError):
    """Error to indicate we cannot connect to Here Comes The Bus."""


class InvalidAuthError(HomeAssistantError):
    """Error to indicate invalid Here Comes The Bus credentials."""


async def _async_call_auth[T](coro: Awaitable[T]) -> T:
    """Execute an auth SOAP call and classify transient vs credential errors."""
    try:
        async with asyncio.timeout(API_TIMEOUT_SECONDS):
            return await coro
    except HcbStatusError as err:
        if err.api_status_code is not None:
            raise InvalidAuthError from err
        raise CannotConnectError from err
    except ValueError as err:
        raise InvalidAuthError from err
    except (*TRANSIENT_ERRORS, HcbParseError, HcbApiError) as err:
        raise CannotConnectError from err


DIRECTION_CHOICES = {
    "auto": "Automatic",
    "N": "North",
    "NE": "Northeast",
    "E": "East",
    "SE": "Southeast",
    "S": "South",
    "SW": "Southwest",
    "W": "West",
    "NW": "Northwest",
}

TITLE = HERE_COMES_THE_BUS
PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
UPDATE_INTERVAL_VALIDATOR = vol.All(
    vol.Coerce(int),
    vol.Range(min=MIN_UPDATE_INTERVAL, max=MAX_UPDATE_INTERVAL),
)
START_TIME_OFFSET_VALIDATOR = vol.All(
    vol.Coerce(int),
    vol.Range(min=MIN_START_TIME_OFFSET, max=MAX_START_TIME_OFFSET),
)
DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): selector.TextSelector(),
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Required(CONF_SCHOOL_CODE): selector.TextSelector(),
        vol.Optional(
            CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL
        ): UPDATE_INTERVAL_VALIDATOR,
        vol.Optional(
            CONF_START_TIME_OFFSET, default=DEFAULT_START_TIME_OFFSET
        ): START_TIME_OFFSET_VALIDATOR,
    }
)


class HCBConfigFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Here Comes The Bus."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> HCBOptionsFlow:
        """Offer arrival estimate settings."""
        return HCBOptionsFlow()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        if user_input is not None:
            cleaned = {
                **user_input,
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_SCHOOL_CODE: user_input[CONF_SCHOOL_CODE].strip(),
            }
            try:
                account_id = await self.test_credentials(cleaned)
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(
                    f"{cleaned[CONF_SCHOOL_CODE].lower()}_{account_id}"
                )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=TITLE,
                    data=cleaned,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, _entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle reauthentication when credentials become invalid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm updated credentials for an existing entry."""
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            updated = {
                CONF_SCHOOL_CODE: user_input[CONF_SCHOOL_CODE].strip(),
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            try:
                account_id = await self.test_credentials(
                    {**reauth_entry.data, **updated}
                )
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except InvalidAuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected exception during reauth")
                errors["base"] = "unknown"
            else:
                unique_id = f"{updated[CONF_SCHOOL_CODE].lower()}_{account_id}"
                await self.async_set_unique_id(unique_id)
                if reauth_entry.unique_id is not None:
                    self._abort_if_unique_id_mismatch(reason="wrong_account")
                else:
                    self._abort_if_unique_id_configured()
                    self.hass.config_entries.async_update_entry(
                        reauth_entry, unique_id=unique_id
                    )
                return self.async_update_reload_and_abort(
                    reauth_entry, data_updates=updated
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCHOOL_CODE,
                        default=reauth_entry.data.get(CONF_SCHOOL_CODE, ""),
                    ): selector.TextSelector(),
                    vol.Required(
                        CONF_USERNAME,
                        default=reauth_entry.data.get(CONF_USERNAME, ""),
                    ): selector.TextSelector(),
                    vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def test_credentials(self, user_input: dict[str, Any]) -> str:
        """Validate credentials and return the verified account ID."""
        school_code = user_input[CONF_SCHOOL_CODE].strip()
        username = user_input[CONF_USERNAME].strip()
        password = user_input[CONF_PASSWORD]
        if not school_code or not username or not password:
            raise InvalidAuthError
        client = HcbSoapClient(
            session=async_get_clientsession(self.hass),
            timeout=aiohttp.ClientTimeout(total=API_TIMEOUT_SECONDS),
        )
        school_id = await _async_call_auth(client.get_school_id(school_code))
        if not school_id:
            raise InvalidAuthError
        account_info = await _async_call_auth(
            client.get_parent_info(
                school_id=school_id,
                username=username,
                password=password,
            )
        )
        if not account_info or not account_info.account_id:
            raise InvalidAuthError
        return account_info.account_id


class HCBOptionsFlow(config_entries.OptionsFlow):
    """Configure arrival estimates and announcement controls."""

    def __init__(self) -> None:
        """Keep pending options local until all requested steps are complete."""
        self._options: dict[str, Any] = {}
        self._student_id = ""

    def _students(self) -> dict[str, Any]:
        """Return currently loaded coordinator students, or an empty dict."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        students = getattr(getattr(runtime, "coordinator", None), "data", None)
        return students if isinstance(students, dict) else {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Configure independent completion and announcement controls."""
        if user_input is not None:
            self._options = {**self.config_entry.options, **user_input}
            self._student_id = self._options.pop("student_id", "")
            if self._student_id:
                return await self.async_step_directions()
            return self.async_create_entry(title="", data=self._options)
        schema: dict[vol.Marker, Any] = {
            vol.Optional(
                key, default=self.config_entry.options.get(key, default)
            ): cv.boolean
            for key, default in DEFAULT_ETA_OPTIONS.items()
        }
        schema[
            vol.Optional(
                CONF_UPDATE_INTERVAL,
                default=read_clamped_int(
                    self.config_entry,
                    CONF_UPDATE_INTERVAL,
                    DEFAULT_UPDATE_INTERVAL,
                    MIN_UPDATE_INTERVAL,
                    MAX_UPDATE_INTERVAL,
                ),
            )
        ] = UPDATE_INTERVAL_VALIDATOR
        schema[
            vol.Optional(
                CONF_START_TIME_OFFSET,
                default=read_clamped_int(
                    self.config_entry,
                    CONF_START_TIME_OFFSET,
                    DEFAULT_START_TIME_OFFSET,
                    MIN_START_TIME_OFFSET,
                    MAX_START_TIME_OFFSET,
                ),
            )
        ] = START_TIME_OFFSET_VALIDATOR
        students = self._students()
        if students:
            schema[vol.Optional("student_id", default="")] = vol.In(
                {
                    "": "No changes",
                    **{
                        student.student_id: student.first_name
                        for student in students.values()
                    },
                }
            )
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    async def async_step_directions(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Set separate approach directions for the selected student's periods."""
        raw_directions = self._options.get(CONF_DIRECTIONS)
        existing_directions = raw_directions if isinstance(raw_directions, dict) else {}
        raw_current = existing_directions.get(self._student_id)
        current = raw_current if isinstance(raw_current, dict) else {}
        if user_input is not None:
            directions = {
                **existing_directions,
                self._student_id: {**current, **user_input},
            }
            return self.async_create_entry(
                title="", data={**self._options, CONF_DIRECTIONS: directions}
            )
        student = self._students().get(self._student_id)
        periods = (
            ("am", "mid", "pm")
            if student is not None and student.has_mid_stops
            else ("am", "pm")
        )
        return self.async_show_form(
            step_id="directions",
            data_schema=vol.Schema(
                {
                    vol.Optional(period, default=current.get(period, "auto")): vol.In(
                        DIRECTION_CHOICES
                    )
                    for period in periods
                }
            ),
        )
