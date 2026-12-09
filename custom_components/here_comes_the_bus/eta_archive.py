"""Persist bounded completed trips independently of recorder retention."""

from __future__ import annotations

import asyncio
import json
import math
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import LOGGER, STORAGE_VERSION, eta_trips_storage_key
from .eta import (
    MAX_HEADING_DIFFERENCE,
    MAX_POINTS,
    MIN_APPROACH_POINTS,
    Point,
    Stop,
    Trip,
    angle_difference,
    valid_coordinates,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

ARCHIVE_DAYS = 60
ARCHIVE_TRIPS = 30
MAX_ARCHIVE_KEYS = 64
IDENTITY_FIELDS = 5
LEGACY_IDENTITY_FIELDS = 8
LEGACY_POINT_FIELDS = 4
POINT_FIELDS = 5


def archive_key(
    student_id: str,
    period: str,
    stop: Stop,
) -> str:
    """Partition by student, service, and physical destination identity."""
    return json.dumps(
        [
            student_id,
            period,
            stop.stop_id,
            stop.latitude,
            stop.longitude,
        ]
    )


def _decode_speed(raw: object) -> float | None:
    """Validate optional speed values before storing them on a Point."""
    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or not math.isfinite(raw)
    ):
        msg = "Invalid archived speed"
        raise ValueError(msg)
    return float(raw)


def _decode_coordinate(raw: object) -> float:
    """Validate a coordinate value, rejecting booleans."""
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        msg = "Invalid archived coordinate"
        raise TypeError(msg)
    return float(raw)


def encode_trip(trip: Trip) -> dict[str, Any]:
    """Serialize only the bounded route and its arrival provenance."""
    return {
        "arrival": trip.arrival.isoformat(),
        "direction": trip.direction,
        "source": trip.source,
        "points": [
            [p.timestamp.isoformat(), p.latitude, p.longitude, p.speed, p.street]
            for p in trip.points
        ],
    }


def decode_trip(value: dict[str, Any]) -> Trip:
    """Validate persisted data before using it for predictions."""
    raw_points = value["points"]
    if not isinstance(raw_points, list) or not (
        MIN_APPROACH_POINTS <= len(raw_points) <= MAX_POINTS
    ):
        msg = "Invalid archived trip"
        raise ValueError(msg)
    arrival = dt_util.parse_datetime(value["arrival"])
    if any(
        not isinstance(row, list) or len(row) not in (LEGACY_POINT_FIELDS, POINT_FIELDS)
        for row in raw_points
    ):
        msg = "Invalid archived point"
        raise ValueError(msg)
    points = tuple(
        Point(
            dt_util.parse_datetime(row[0]),
            _decode_coordinate(row[1]),
            _decode_coordinate(row[2]),
            _decode_speed(row[3]),
            row[4] if len(row) == POINT_FIELDS and isinstance(row[4], str) else None,
        )
        for row in raw_points
    )
    direction = value["direction"]
    if (
        arrival is None
        or arrival.tzinfo is None
        or any(
            p.timestamp is None
            or p.timestamp.tzinfo is None
            or not valid_coordinates(p.latitude, p.longitude)
            for p in points
        )
        or any(a.timestamp >= b.timestamp for a, b in pairwise(points))
        or points[-1].timestamp > arrival
        or value["source"] not in ("inferred_stop", "reported_arrival")
        or (
            direction is not None
            and (
                isinstance(direction, bool)
                or not isinstance(direction, int | float)
                or not math.isfinite(direction)
            )
        )
    ):
        msg = "Invalid archived trip"
        raise ValueError(msg)
    return Trip(
        points,
        arrival,
        float(direction) if direction is not None else None,
        value["source"],
    )


def trip_quality(trip: Trip) -> tuple[datetime, int, int]:
    """Prefer a longer approach, then more samples and usable street labels."""
    return (
        trip.points[0].timestamp,
        -len(trip.points),
        -sum(point.street is not None for point in trip.points),
    )


def _deduplicate_by_day(
    trips: list[Trip],
    *,
    min_day: date | None = None,
    max_day: date | None = None,
) -> list[Trip]:
    """Retain one highest-quality trip per service day, capped at ARCHIVE_TRIPS."""
    by_day: dict[date, Trip] = {}
    for trip in trips:
        day = trip.arrival.date()
        if (min_day is not None and day < min_day) or (
            max_day is not None and day > max_day
        ):
            continue
        previous = by_day.get(day)
        if (
            previous is None
            or (
                trip.source == "reported_arrival"
                and previous.source != "reported_arrival"
            )
            or (
                trip.source == previous.source
                and trip.arrival == previous.arrival
                and trip_quality(trip) < trip_quality(previous)
            )
        ):
            by_day[day] = trip
    return sorted(by_day.values(), key=lambda t: t.arrival, reverse=True)[
        :ARCHIVE_TRIPS
    ]


def _normalize_archive_key(raw_key: str) -> str | None:
    """Accept valid 5-field keys and migrate legacy 8-field keys cleanly."""
    try:
        identity = json.loads(raw_key)
    except ValueError:
        return None
    if not isinstance(identity, list) or len(identity) not in (
        IDENTITY_FIELDS,
        LEGACY_IDENTITY_FIELDS,
    ):
        return None
    student_id, period, stop_id, raw_lat, raw_lon = identity[:IDENTITY_FIELDS]
    if not (
        isinstance(student_id, str)
        and isinstance(period, str)
        and isinstance(stop_id, str)
        and student_id
        and period
        and stop_id
    ):
        return None
    try:
        lat, lon = _decode_coordinate(raw_lat), _decode_coordinate(raw_lon)
    except TypeError:
        return None
    if not valid_coordinates(lat, lon):
        return None
    return json.dumps([student_id, period, stop_id, lat, lon])


class Archive:
    """Keep at most 30 trips per active destination for at most 60 days."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Use HA's versioned storage and atomic writes."""
        self.store = Store(hass, STORAGE_VERSION, eta_trips_storage_key(entry_id))
        self.records: dict[str, list[Trip]] = {}
        self.loaded = False
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Skip malformed routes without disabling the integration."""
        async with self._lock:
            await self._async_load_locked()

    async def _async_load_locked(self) -> None:
        """Load persisted records while holding the archive lock."""
        if self.loaded:
            return
        saved = await self.store.async_load() or {}
        if not isinstance(saved, dict):
            LOGGER.warning("Ignoring malformed bus ETA archive")
            saved = {}
        for raw_key, values in list(saved.items())[:MAX_ARCHIVE_KEYS]:
            key = _normalize_archive_key(raw_key)
            if key is None or not isinstance(values, list):
                LOGGER.warning("Ignoring malformed bus ETA archive identity")
                continue
            decoded: list[Trip] = []
            for value in values[:ARCHIVE_TRIPS]:
                try:
                    decoded.append(decode_trip(value))
                except KeyError, TypeError, ValueError:
                    LOGGER.warning("Ignoring malformed bus ETA archive record")
            if decoded:
                self.records.setdefault(key, []).extend(decoded)
        self.records = {
            key: _deduplicate_by_day(trips) for key, trips in self.records.items()
        }
        self.loaded = True

    def trips(
        self,
        key: str,
        now: datetime,
        *,
        stop: Stop | None = None,
        direction: float | None = None,
    ) -> list[Trip]:
        """Never train on today's trip, future records, or expired examples."""
        return [
            t
            for t in self.records.get(key, [])
            if now.date() - timedelta(days=ARCHIVE_DAYS)
            <= t.arrival.date()
            < now.date()
            and (stop is None or stop.start <= t.arrival.time() <= stop.end)
            and (
                direction is None
                or (
                    t.direction is not None
                    and angle_difference(t.direction, direction)
                    <= MAX_HEADING_DIFFERENCE
                )
            )
        ]

    async def async_merge(self, key: str, trips: list[Trip], now: datetime) -> None:
        """Prefer reported endpoints and retain one example per service day."""
        async with self._lock:
            await self._async_load_locked()
            records = dict(self.records)
            scope = json.loads(key)[:2]
            if trips:
                for old in list(records):
                    if old != key and json.loads(old)[:2] == scope:
                        del records[old]
            min_day = now.date() - timedelta(days=ARCHIVE_DAYS)
            max_day = now.date()
            records[key] = _deduplicate_by_day(
                [*records.get(key, []), *trips],
                min_day=min_day,
                max_day=max_day,
            )
            records = {
                k: [t for t in ts if min_day <= t.arrival.date() <= max_day]
                for k, ts in records.items()
            }
            records = {k: ts for k, ts in records.items() if ts}
            if len(records) > MAX_ARCHIVE_KEYS:
                keep = sorted(
                    records,
                    key=lambda k: max(t.arrival for t in records[k]),
                    reverse=True,
                )[:MAX_ARCHIVE_KEYS]
                records = {k: records[k] for k in keep}
            if records != self.records:
                await self.store.async_save(
                    {k: [encode_trip(trip) for trip in ts] for k, ts in records.items()}
                )
                self.records = records
