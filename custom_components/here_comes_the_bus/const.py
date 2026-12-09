"""Constants for Here Comes the Bus custom component."""

from logging import Logger, getLogger

import aiohttp
from hcb_soap_client import (
    HcbConnectionError,
    HcbHttpError,
    HcbResponseTooLargeError,
)

LOGGER: Logger = getLogger(__package__)

DOMAIN = "here_comes_the_bus"
HERE_COMES_THE_BUS = "Here Comes The Bus"
BUS = "Bus"

# configuration
CONF_SCHOOL_CODE = "school_code"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_INFER_STOP = "infer_stop_visits"
CONF_STOP_ANNOUNCEMENTS = "stop_announcements_after_pass"
CONF_DIRECTIONS = "stop_directions"
CONF_ARRIVAL_ESTIMATES = "arrival_estimates"
CONF_START_TIME_OFFSET = "start_time_offset"

DEFAULT_START_TIME_OFFSET = -30
MIN_START_TIME_OFFSET = -180
MAX_START_TIME_OFFSET = 180
DEFAULT_UPDATE_INTERVAL = 20
MIN_UPDATE_INTERVAL = 10
MAX_UPDATE_INTERVAL = 3600
API_TIMEOUT_SECONDS = 20
STORAGE_VERSION = 1
TRANSIENT_ERRORS = (
    HcbConnectionError,
    HcbHttpError,
    HcbResponseTooLargeError,
    aiohttp.ClientError,
    TimeoutError,
    OSError,
)
DEFAULT_ETA_OPTIONS = {
    CONF_ARRIVAL_ESTIMATES: True,
    CONF_INFER_STOP: False,
    CONF_STOP_ANNOUNCEMENTS: True,
}
ETA_ENTITY_KEYS = frozenset(
    {
        "stop_eta",
        "eta_status",
        "eta_details",
        "stop_visit_inferred",
        "eta_announcements_allowed",
    }
)
MID_ENTITY_KEYS = frozenset({"mid_school_arrival_time", "mid_stop_arrival_time"})


def eta_completed_storage_key(entry_id: str) -> str:
    """Return the storage key for persisted daily ETA completion latches."""
    return f"{DOMAIN}.eta_completed.{entry_id}"


def eta_trips_storage_key(entry_id: str) -> str:
    """Return the storage key for persisted historical ETA trips."""
    return f"{DOMAIN}.eta_trips.{entry_id}"


def read_clamped_int(
    config_entry: object,
    key: str,
    default: int,
    low: int,
    high: int,
) -> int:
    """Read an integer option/data value safely, clamped to [low, high]."""
    for source in (
        getattr(config_entry, "options", None),
        getattr(config_entry, "data", None),
    ):
        if isinstance(source, dict) and key in source:
            raw = source[key]
            if isinstance(raw, bool):
                continue
            try:
                value = int(raw)
            except ValueError, TypeError:
                continue
            return max(low, min(high, value))
    return default
