"""Test arrival labels, archive boundaries, and estimate uncertainty."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.here_comes_the_bus.const import DOMAIN
from custom_components.here_comes_the_bus.coordinator import HCBDataCoordinator
from custom_components.here_comes_the_bus.data import (
    PeriodSchedule,
    StudentData,
    VehicleTelemetry,
)
from custom_components.here_comes_the_bus.eta import (
    Estimate,
    completed_trip,
    estimate,
    reported_trip,
)
from custom_components.here_comes_the_bus.eta_archive import (
    ARCHIVE_TRIPS,
    Archive,
    archive_key,
    decode_trip,
    encode_trip,
)
from custom_components.here_comes_the_bus.eta_history import History, reported_arrival
from custom_components.here_comes_the_bus.sensor import ENTITY_DESCRIPTIONS, HCBSensor

from .test_eta import BASE, STOP, approach, trips


def test_reported_arrival_recovers_missed_stationary_fix() -> None:
    """A reported endpoint may label a slow approach without claiming a GPS stop."""
    points = [replace(p, speed=4) for p in approach()]
    arrival = points[4].timestamp
    assert completed_trip(points, STOP) is None
    trip = reported_trip([*points, points[-1]], STOP, arrival)
    assert trip.source == "reported_arrival"
    assert trip.arrival == arrival
    assert trip.direction == 180
    assert len(trip.points) == 5


@pytest.mark.parametrize(
    "mode", ["empty", "gap", "far", "away", "stationary", "direction", "other_day"]
)
def test_reported_arrival_needs_corroboration(mode: str) -> None:
    """An arrival string alone cannot label unrelated, stale, or reversing GPS."""
    points = approach()[:3]
    arrival = approach()[4].timestamp
    direction = None
    if mode == "empty":
        points = []
    elif mode == "gap":
        arrival += timedelta(minutes=5)
    elif mode == "far":
        points = [replace(p, longitude=-81) for p in points]
    elif mode == "away":
        points = [replace(p, latitude=35.004 + i * 0.002) for i, p in enumerate(points)]
    elif mode == "stationary":
        points = [replace(p, latitude=35.002) for p in points]
    elif mode == "direction":
        direction = 0
    else:
        arrival += timedelta(days=1)
    assert reported_trip(points, STOP, arrival, direction) is None


def test_reported_labels_exclude_old_and_conflicting_times() -> None:
    """Only a new same-day value, recorded near arrival, is a usable endpoint."""
    arrival = BASE + timedelta(minutes=4)
    valid = State(
        "sensor.arrival", "07:04:00", last_changed=arrival + timedelta(seconds=5)
    )
    stale = State("sensor.arrival", "07:04:00", last_changed=BASE - timedelta(days=1))
    invalid = State("sensor.arrival", "unknown", last_changed=BASE)
    assert reported_arrival([invalid, stale], BASE) is None
    assert reported_arrival([invalid, stale, valid], BASE) == arrival
    other = State(
        "sensor.arrival", "07:05:00", last_changed=BASE + timedelta(minutes=5)
    )
    assert reported_arrival([valid, other], BASE) is None
    disconnected = [
        *approach()[:2],
        replace(approach()[2], timestamp=BASE + timedelta(minutes=5)),
    ]
    assert reported_trip(disconnected, STOP, BASE + timedelta(minutes=5)) is None


async def test_reported_completion_persists_without_inferred_boarding(
    hass: HomeAssistant,
) -> None:
    """A new service arrival completes the trip even after map tracking is hidden."""
    hass.config.components.add("recorder")
    entry = MagicMock(data={"update_interval": 20}, entry_id="reported", options={})
    coordinator = HCBDataCoordinator(hass, entry)
    coordinator.eta_history.async_trips = AsyncMock(return_value=trips())
    coordinator.eta_history.async_remember = AsyncMock()
    student = StudentData(
        "Alice",
        "s",
        eta_stops={"am": STOP},
        telemetry=VehicleTelemetry(display_on_map=True, latent=False),
    )
    for point in approach()[:3]:
        student.telemetry = replace(
            student.telemetry,
            latitude=point.latitude,
            longitude=point.longitude,
            log_time=point.timestamp,
        )
        with patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=point.timestamp,
        ):
            await coordinator._async_update_eta(student)
    arrival = approach()[4].timestamp
    student.schedules["am"] = replace(
        student.schedules["am"], stop_arrival_time=arrival.time()
    )
    student.telemetry = replace(student.telemetry, display_on_map=False)
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=arrival,
    ):
        await coordinator._async_update_eta(student)
        assert student.eta_status == "done"
        assert student.stop_eta == 0
        assert student.stop_visit_inferred is None
        assert student.eta_estimate.source == "reported_arrival"
        assert not student.eta_announcements_allowed
        coordinator.eta_history.async_remember.assert_awaited_once()
        restarted = HCBDataCoordinator(hass, entry)
        with patch(
            "custom_components.here_comes_the_bus.eta_manager.dt_util.now",
            return_value=arrival,
        ):
            await restarted.eta.async_load_completion()
        await restarted._async_update_eta(student)
        assert student.eta_status == "done"
        assert student.eta_estimate.source == "reported_arrival"
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=arrival + timedelta(days=1),
    ):
        await restarted._async_update_eta(student)
    assert student.eta_status == "unknown"


@pytest.mark.parametrize(
    "mode", ["unchanged", "future", "expired", "far", "no_journey"]
)
async def test_live_report_rejects_uncorroborated_values(
    hass: HomeAssistant, mode: str
) -> None:
    """Do not infer completion from a carried-over time or an unrelated journey."""
    hass.config.components.add("recorder")
    coordinator = HCBDataCoordinator(
        hass, MagicMock(data={}, entry_id="reject", options={})
    )
    coordinator.eta_history.async_trips = AsyncMock(return_value=[])
    student = StudentData(
        "Alice",
        "s",
        eta_stops={"am": STOP},
        telemetry=VehicleTelemetry(display_on_map=True, latent=False),
    )
    arrival = approach()[4].timestamp
    if mode == "unchanged":
        student.schedules["am"] = replace(
            student.schedules["am"], stop_arrival_time=arrival.time()
        )
    for point in approach()[:3]:
        student.telemetry = replace(
            student.telemetry,
            latitude=point.latitude,
            longitude=(-81 if mode == "far" else point.longitude),
            log_time=point.timestamp,
            display_on_map=(mode != "no_journey"),
        )
        with patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=point.timestamp,
        ):
            await coordinator._async_update_eta(student)
    if mode == "future":
        report_time = (arrival + timedelta(minutes=5)).time()
    elif mode == "expired":
        report_time = (arrival - timedelta(minutes=5)).time()
    else:
        report_time = arrival.time()
    student.schedules["am"] = replace(
        student.schedules["am"], stop_arrival_time=report_time
    )
    with patch(
        "custom_components.here_comes_the_bus.coordinator.dt_util.now",
        return_value=arrival,
    ):
        await coordinator._async_update_eta(student)
    assert student.eta_status != "done"


async def test_same_poll_reported_arrival_and_retry_after_clock_skew(
    hass: HomeAssistant,
) -> None:
    """Same-poll GPS fix and arrival time corroborate without premature consumption."""
    hass.config.components.add("recorder")
    entry = MagicMock(data={"update_interval": 20}, entry_id="same-poll", options={})
    coordinator = HCBDataCoordinator(hass, entry)
    coordinator.eta_history.async_trips = AsyncMock(return_value=trips())
    coordinator.eta_history.async_remember = AsyncMock()
    points = approach()
    student = StudentData(
        "Alice",
        "s",
        eta_stops={"am": STOP},
        telemetry=VehicleTelemetry(display_on_map=True, latent=False),
    )
    # First point establishes baseline report=None and initial GPS position
    student.telemetry = replace(
        student.telemetry,
        latitude=points[0].latitude,
        longitude=points[0].longitude,
        log_time=points[0].timestamp,
    )
    await coordinator._async_update_eta(student, now=points[0].timestamp)
    # Second poll delivers BOTH the arrival-corroborating fix and arrival time,
    # initially 1 minute in the future (rejected without consuming the report)
    arrival = points[4].timestamp
    student.schedules["am"] = PeriodSchedule(
        STOP.start, STOP.end, stop_arrival_time=arrival.time()
    )
    student.telemetry = replace(
        student.telemetry,
        latitude=points[3].latitude,
        longitude=points[3].longitude,
        log_time=points[3].timestamp,
    )
    await coordinator._async_update_eta(student, now=arrival - timedelta(minutes=1))
    assert student.eta_status != "done"
    # On the next poll when local clock catches up, the report still triggers completion
    student.telemetry = replace(
        student.telemetry,
        latitude=points[4].latitude,
        longitude=points[4].longitude,
        log_time=points[4].timestamp,
    )
    await coordinator._async_update_eta(student, now=arrival)
    assert student.eta_status == "done"
    assert student.eta_estimate.source == "reported_arrival"


async def test_archive_survives_reload_and_bounds_training(hass: HomeAssistant) -> None:
    """Persist capped examples, replace inference with reports, and exclude today."""
    archive = Archive(hass, "archive")
    key = archive_key("s", "am", STOP)
    # Changing window must keep the same physical archive key
    shifted_stop = replace(STOP, start=STOP.start.replace(hour=5))
    assert archive_key("s", "am", shifted_stop) == key
    examples = [
        completed_trip(approach(BASE - timedelta(days=i)), STOP) for i in range(-1, 66)
    ]
    await archive.async_merge(key, examples, BASE + timedelta(hours=2))
    assert len(archive.records[key]) == ARCHIVE_TRIPS
    assert len(archive.trips(key, BASE)) == ARCHIVE_TRIPS - 1
    reported = replace(examples[2], source="reported_arrival")
    await archive.async_merge(key, [reported], BASE)
    await archive.async_merge(key, [examples[2]], BASE)
    await archive.async_merge(
        key, [replace(reported, points=reported.points[1:])], BASE
    )
    restored = Archive(hass, "archive")
    await restored.async_load()
    assert (
        next(t for t in restored.records[key] if t.arrival == reported.arrival).source
        == "reported_arrival"
    )
    assert restored.records == archive.records
    assert (
        next(t for t in restored.records[key] if t.arrival == reported.arrival).points
        == reported.points
    )
    assert restored.trips(key, BASE + timedelta(days=100)) == []
    # Empty merge for a new stop must not wipe existing archived history
    changed = archive_key("s", "am", replace(STOP, stop_id="new"))
    await restored.async_merge(changed, [], BASE)
    assert key in restored.records
    await restored.async_merge(changed, [reported], BASE)
    assert key not in restored.records
    assert len(restored.records[changed]) == 1
    await restored.async_merge(changed, [], BASE + timedelta(days=100))
    assert restored.records == {}


async def test_archive_skips_corrupt_records(hass: HomeAssistant) -> None:
    """Ignore malformed identities/trips while preserving valid sibling trips."""
    import json  # noqa: PLC0415

    archive = Archive(hass, "corrupt")
    key = archive_key("s", "am", STOP)
    legacy_key = json.dumps(
        [
            "s",
            "am",
            STOP.stop_id,
            STOP.latitude,
            STOP.longitude,
            "06:00:00",
            "09:00:00",
            None,
        ]
    )
    valid = encode_trip(trips()[0])
    bad = {**valid, "points": [["bad", 0, 0, 0]]}
    bad_speed = {
        **valid,
        "points": [[*valid["points"][0][:3], "fast", None], *valid["points"][1:]],
    }
    bad_coord = {
        **valid,
        "points": [[valid["points"][0][0], True, -80.0, 0, None], *valid["points"][1:]],
    }
    legacy_key_two = json.dumps(
        [
            "s",
            "am",
            STOP.stop_id,
            STOP.latitude,
            STOP.longitude,
            "06:30:00",
            "09:30:00",
            180.0,
        ]
    )
    archive.store.async_load = AsyncMock(
        return_value={
            "bad json": [],
            "[]": [],
            json.dumps([None, "am", "stop", 35.0, -80.0]): [valid],
            json.dumps(["s", "am", "stop", True, -80.0]): [valid],
            json.dumps(["s", "am", "stop", 0.0, 0.0]): [valid],
            legacy_key: [bad, valid],
            legacy_key_two: [valid],
        }
    )
    await archive.async_load()
    # Valid trip survives alongside corrupt sibling, migrates legacy 8-field keys,
    # and deduplicates collapsed legacy keys by service day.
    assert archive.records == {key: [trips()[0]]}
    with pytest.raises(ValueError, match="Invalid archived trip"):
        decode_trip(bad)
    with pytest.raises(ValueError, match="Invalid archived speed"):
        decode_trip(bad_speed)
    with pytest.raises(TypeError, match="Invalid archived coordinate"):
        decode_trip(bad_coord)
    assert decode_trip(valid) == trips()[0]
    archive.loaded = False
    archive.records.clear()
    archive.store.async_load = AsyncMock(return_value=["broken"])
    await archive.async_load()
    assert archive.records == {}


async def test_history_uses_archive_when_recorder_is_missing(
    hass: HomeAssistant,
) -> None:
    """Recorder failures and disabled recorder do not erase learned routes."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="offline")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "device_tracker", DOMAIN, "alice_bus_location", config_entry=entry
    )
    history = History(hass, "offline")
    student = StudentData("Alice", "s")
    key = archive_key("s", "am", STOP)
    await history.archive.async_merge(key, trips(), BASE)
    assert len(await history.async_trips(student, "am", STOP, BASE)) == 2
    hass.config.components.add("recorder")
    arrival = registry.async_get_or_create(
        "sensor", DOMAIN, "alice_bus_am_stop_arrival_time", config_entry=entry
    )
    worker = AsyncMock(return_value=trips())
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=MagicMock(async_add_executor_job=worker),
    ):
        assert len(await history.async_trips(student, "am", STOP, BASE)) == 2
    assert worker.call_args.args[7] == arrival.entity_id
    assert worker.call_args.args[8] == {t.arrival.date() for t in trips()}
    history.cache.clear()
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=MagicMock(
            async_add_executor_job=AsyncMock(side_effect=HomeAssistantError("corrupt"))
        ),
    ):
        assert len(await history.async_trips(student, "am", STOP, BASE)) == 2
        assert len(await history.async_trips(student, "am", STOP, BASE)) == 2
    history.archive.store.async_save = AsyncMock(
        side_effect=HomeAssistantError("save failed")
    )
    await history.async_remember(
        student, "am", STOP, BASE, completed_trip(approach(), STOP)
    )
    history.archive.async_load = AsyncMock(side_effect=HomeAssistantError("bad json"))
    assert len(await history.async_trips(student, "am", STOP, BASE)) == 2


def test_recorder_training_uses_reported_arrivals_and_skips_known_days(
    hass: HomeAssistant,
) -> None:
    """Recover historical routes in one batched query and skip archived days."""
    dt_util.set_default_time_zone(UTC)
    history = History(hass, "labels")

    def span_data(
        _entity: str,
        _start: datetime,
        _end: datetime,
        target_days: set,
        *_args: object,
    ) -> dict:
        result = {}
        for day in target_days:
            day_start = datetime(day.year, day.month, day.day, 7, 0, tzinfo=UTC)
            arrival = day_start.replace(minute=4)
            points = [replace(p, speed=4) for p in approach(day_start)]
            states = [
                State(
                    "sensor.arrival",
                    "07:04:00",
                    last_changed=arrival + timedelta(seconds=5),
                )
            ]
            result[day] = (points, states)
        return result

    with patch.object(history, "_span_data_by_day", side_effect=span_data) as span_mock:
        learned = history._load(
            "device_tracker.bus", STOP, BASE, arrival_id="sensor.arrival"
        )
        assert len(learned) == 10
        assert all(t.source == "reported_arrival" for t in learned)
        assert span_mock.call_count == 1
        span_mock.reset_mock()
        known = {t.arrival.date() for t in learned[:8]}
        partial = history._load(
            "device_tracker.bus",
            STOP,
            BASE,
            arrival_id="sensor.arrival",
            known_days=known,
        )
        assert len(partial) == 2
        assert span_mock.call_count == 1
        assert len(span_mock.call_args.args[3]) == 2
        span_mock.reset_mock()
        all_known = {t.arrival.date() for t in learned}
        assert (
            history._load(
                "device_tracker.bus",
                STOP,
                BASE,
                arrival_id="sensor.arrival",
                known_days=all_known,
            )
            == []
        )
        span_mock.assert_not_called()


def test_uncertainty_and_diagnostics(hass: HomeAssistant) -> None:
    """Expose disagreement without labeling a descriptive range as a probability."""
    before, point = approach()[1:3]
    history = trips()
    result = estimate(history, point, before)
    assert result.confidence == "limited"
    assert result.available_trips == result.matching_trips == 2
    divergent = estimate(
        [
            history[0],
            replace(history[1], arrival=history[1].arrival + timedelta(minutes=6)),
        ],
        point,
        before,
    )
    assert divergent.confidence == "divergent"
    assert divergent.latest_arrival - divergent.earliest_arrival == timedelta(minutes=6)
    student = StudentData("Alice", "s")
    coordinator = HCBDataCoordinator(hass, MagicMock(data={}, entry_id="confidence"))
    coordinator.eta.set_estimate(student, divergent, now=point.timestamp)
    assert student.eta_status == "tracking"
    assert not student.eta_announcements_allowed
    sensor = HCBSensor(
        coordinator,
        next(d for d in ENTITY_DESCRIPTIONS if d.key == "stop_eta"),
        student,
    )
    assert sensor.extra_state_attributes["confidence"] == "divergent"
    assert sensor.extra_state_attributes["earliest_arrival"] is not None
    assert estimate([], point, before).reason == "insufficient_history"
    assert (
        estimate(history, replace(point, longitude=-81), before).reason
        == "insufficient_matches"
    )
    coordinator.eta.set_estimate(
        student, Estimate(BASE - timedelta(seconds=1)), now=BASE
    )
    assert student.eta_estimate.reason == "prediction_expired"
    student.telemetry = VehicleTelemetry(
        latitude=0, longitude=0, display_on_map=True, latent=False
    )
    assert (
        coordinator.eta.validate_position(student, STOP, BASE, moving=True)
        == "gps_invalid"
    )


async def test_archive_retries_failed_save_without_losing_previous_partition(
    hass: HomeAssistant,
) -> None:
    """A failed write must not make an unsaved replacement look persisted."""
    archive = Archive(hass, "retry")
    old_key = archive_key("s", "am", STOP)
    await archive.async_merge(old_key, trips(), BASE)
    previous = dict(archive.records)
    new_key = archive_key("s", "am", replace(STOP, stop_id="new"))
    archive.store.async_save = AsyncMock(side_effect=[OSError("disk full"), None])

    with pytest.raises(OSError, match="disk full"):
        await archive.async_merge(new_key, trips(), BASE)
    assert archive.records == previous

    await archive.async_merge(new_key, trips(), BASE)
    assert archive.store.async_save.await_count == 2
    assert old_key not in archive.records
    assert archive.records[new_key] == previous[old_key]
    assert archive.store.async_save.call_args.args[0] == {
        new_key: [encode_trip(trip) for trip in archive.records[new_key]]
    }


async def test_history_refreshes_when_arrival_entity_changes(
    hass: HomeAssistant,
) -> None:
    """Registering or renaming the report sensor invalidates its cached model."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="arrival-rename")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "device_tracker", DOMAIN, "alice_bus_location", config_entry=entry
    )
    hass.config.components.add("recorder")
    history = History(hass, entry.entry_id)
    student = StudentData("Alice", "s")
    worker = AsyncMock(return_value=trips())
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=MagicMock(async_add_executor_job=worker),
    ):
        await history.async_trips(student, "am", STOP, BASE)
        assert worker.call_args.args[7] is None
        arrival = registry.async_get_or_create(
            "sensor", DOMAIN, "alice_bus_am_stop_arrival_time", config_entry=entry
        )
        await history.async_trips(student, "am", STOP, BASE)
        assert worker.call_args.args[7] == arrival.entity_id
        registry.async_update_entity(
            arrival.entity_id, new_entity_id="sensor.renamed_arrival"
        )
        await history.async_trips(student, "am", STOP, BASE)
        assert worker.call_args.args[7] == "sensor.renamed_arrival"
        assert worker.await_count == 3
        assert len(history.cache) == 1


async def test_history_deduplicates_concurrent_cache_misses(
    hass: HomeAssistant,
) -> None:
    """Concurrent async_trips calls for the same key share a single Recorder load."""
    import asyncio  # noqa: PLC0415

    entry = MockConfigEntry(domain=DOMAIN, entry_id="singleflight")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "device_tracker", DOMAIN, "s_location", config_entry=entry
    )
    hass.config.components.add("recorder")
    history = History(hass, entry.entry_id)
    student = StudentData("Alice", "s")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_load(*_args: object) -> list:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return trips()

    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=MagicMock(async_add_executor_job=slow_load),
    ):
        t1 = asyncio.create_task(history.async_trips(student, "am", STOP, BASE))
        await started.wait()
        t2 = asyncio.create_task(history.async_trips(student, "am", STOP, BASE))
        await asyncio.sleep(0)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
    assert calls == 1
    assert len(r1) == len(r2) == 2

    # Concurrent calls on failure also deduplicate via retry_after inside the lock
    history.cache.clear()
    started.clear()
    release.clear()
    err_calls = 0

    async def slow_fail(*_args: object) -> list:
        nonlocal err_calls
        err_calls += 1
        started.set()
        await release.wait()
        msg = "db offline"
        raise HomeAssistantError(msg)

    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=MagicMock(async_add_executor_job=slow_fail),
    ):
        t1 = asyncio.create_task(history.async_trips(student, "am", STOP, BASE))
        await started.wait()
        t2 = asyncio.create_task(history.async_trips(student, "am", STOP, BASE))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2)
    assert err_calls == 1


async def test_archive_enriches_existing_trips_with_street_labels(
    hass: HomeAssistant,
) -> None:
    """Reconstructed street information upgrades an otherwise identical old trip."""
    archive = Archive(hass, "street-upgrade")
    key = archive_key("s", "am", STOP)
    original = trips()[0]
    await archive.async_merge(key, [original], BASE)
    enriched = replace(
        original,
        points=tuple(replace(point, street="main street") for point in original.points),
    )
    await archive.async_merge(key, [enriched], BASE)
    await archive.async_merge(key, [original], BASE)
    restored = Archive(hass, "street-upgrade")
    await restored.async_load()
    assert restored.records[key] == [enriched]


async def test_completion_storage_failure_keeps_polling_and_retries(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A disk or corrupt JSON error must not break polling or lose pending saves."""
    hass.config.components.add("recorder")
    coordinator = HCBDataCoordinator(
        hass, MagicMock(data={}, options={}, entry_id="completion-retry")
    )
    coordinator.eta._store.async_load = AsyncMock(
        side_effect=HomeAssistantError("corrupt json")
    )
    await coordinator.eta.async_load_completion()
    assert "Unable to read bus ETA completion state" in caplog.text
    # Non-dict JSON payload is safely ignored
    coordinator.eta._store.async_load = AsyncMock(return_value=["malformed"])
    await coordinator.eta.async_load_completion()
    coordinator.eta.reset_cycle(BASE)
    coordinator.eta._arrived.add("completed-visit")
    coordinator.eta._store.async_save = AsyncMock(
        side_effect=[HomeAssistantError("save failed"), None]
    )
    await coordinator.eta.async_save_completion(BASE)
    assert coordinator.eta._save_pending
    assert "will retry next update" in caplog.text
    student = StudentData(
        "Alice",
        "s",
        telemetry=VehicleTelemetry(bus_name="123", speed=15),
    )
    coordinator.data = {student.student_id: student}
    with (
        patch(
            "custom_components.here_comes_the_bus.coordinator.dt_util.now",
            return_value=BASE,
        ),
        patch.object(coordinator, "_student_is_moving", return_value=False),
    ):
        result = await coordinator._async_update_data()
        assert not coordinator.eta._save_pending
        coordinator.eta._store.async_save.assert_awaited_with(
            {
                "day": BASE.date().isoformat(),
                "visits": ["completed-visit"],
                "reported": [],
                "suppressed": [],
            }
        )
        coordinator.eta._store.async_save.reset_mock()
        await coordinator._async_update_data()
        coordinator.eta._store.async_save.assert_not_awaited()
    assert result["s"].telemetry.bus_name == "123"
    assert result["s"].telemetry.speed == 15

    # Flushing on the same day persists cleanly on unload
    coordinator.eta._save_pending = True
    coordinator.eta._store.async_save = AsyncMock()
    with patch(
        "custom_components.here_comes_the_bus.eta_manager.dt_util.now",
        return_value=BASE,
    ):
        await coordinator.eta.async_flush_completion()
    coordinator.eta._store.async_save.assert_awaited_once()

    # Flushing after midnight drops stale latches instead of corrupting today
    coordinator.eta._save_pending = True
    coordinator.eta._store.async_save.reset_mock()
    with patch(
        "custom_components.here_comes_the_bus.eta_manager.dt_util.now",
        return_value=BASE + timedelta(days=1),
    ):
        await coordinator.eta.async_flush_completion()
    coordinator.eta._store.async_save.assert_not_awaited()
    assert not coordinator.eta._save_pending

    # Disabled ETAManager safely no-ops load/save/flush without a Store
    disabled = HCBDataCoordinator(
        hass,
        MagicMock(
            data={},
            options={"arrival_estimates": False},
            entry_id="disabled-eta",
        ),
    )
    await disabled.eta.async_load_completion()
    await disabled.eta.async_save_completion(BASE)
    await disabled.eta.async_flush_completion()


async def test_archive_evicts_oldest_keys_beyond_limit(hass: HomeAssistant) -> None:
    """Exceeding MAX_ARCHIVE_KEYS evicts the stalest routes and retains newest ones."""
    from custom_components.here_comes_the_bus.eta_archive import (  # noqa: PLC0415
        MAX_ARCHIVE_KEYS,
    )

    archive = Archive(hass, "evict")
    base_trip = trips()[0]
    oldest_key = archive_key("oldest", "am", STOP)
    archive.records[oldest_key] = [
        replace(base_trip, arrival=BASE - timedelta(days=30))
    ]
    for idx in range(MAX_ARCHIVE_KEYS - 1):
        k = archive_key(f"student_{idx}", "am", STOP)
        archive.records[k] = [replace(base_trip, arrival=BASE - timedelta(days=5))]
    archive.loaded = True

    newest_key = archive_key("newest", "am", STOP)
    newest_trip = replace(base_trip, arrival=BASE - timedelta(days=1))
    await archive.async_merge(newest_key, [newest_trip], BASE)
    assert len(archive.records) == MAX_ARCHIVE_KEYS
    assert newest_key in archive.records
    assert oldest_key not in archive.records


async def test_corrupt_completion_lists_and_history_archive_fallback(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ignore corrupt completion lists and keep learned trips on save error."""
    hass.config.components.add("recorder")
    entry = MagicMock(data={}, options={}, entry_id="fallback-entry")
    coordinator = HCBDataCoordinator(hass, entry)
    coordinator.eta._store.async_load = AsyncMock(
        return_value={
            "day": BASE.date().isoformat(),
            "visits": 123,
            "reported": True,
            "suppressed": "not-a-list",
        }
    )
    with patch(
        "custom_components.here_comes_the_bus.eta_manager.dt_util.now",
        return_value=BASE,
    ):
        await coordinator.eta.async_load_completion()
    assert coordinator.eta._arrived == set()
    assert coordinator.eta._reported == set()
    assert coordinator.eta._suppressed == set()

    reg = er.async_get(hass)
    reg.async_get_or_create("device_tracker", DOMAIN, "s_location", config_entry=None)
    history = History(hass, "fallback-entry")
    student = StudentData("Alice", "s")
    learned = trips()
    history.archive.loaded = True
    history.archive.async_merge = AsyncMock(side_effect=OSError("disk full"))
    with (
        patch.object(history, "_entity_id", return_value="device_tracker.bus"),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=MagicMock(
                async_add_executor_job=AsyncMock(return_value=learned)
            ),
        ),
    ):
        result = await history.async_trips(student, "am", STOP, BASE)
        second = await history.async_trips(
            student, "am", STOP, BASE + timedelta(seconds=20)
        )
    assert result == learned
    assert second == learned
    assert "Unable to persist bus ETA archive" in caplog.text

    # Midnight rollover during an in-flight load does not poison the new day's cache
    history2 = History(hass, "rollover-entry")
    history2.archive.loaded = True

    async def load_across_midnight(*_args: object) -> list:
        history2.day = (BASE + timedelta(days=1)).date()
        return learned

    with (
        patch.object(history2, "_entity_id", return_value="device_tracker.bus"),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=MagicMock(async_add_executor_job=load_across_midnight),
        ),
    ):
        result2 = await history2.async_trips(student, "am", STOP, BASE)
    assert len(result2) == len(learned)
    assert history2.cache == {}
