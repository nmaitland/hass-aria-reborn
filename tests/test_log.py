"""The stored weigh-ins and their Activity entries."""

from __future__ import annotations

from datetime import timedelta
import time

from homeassistant.components import persistent_notification
from homeassistant.components.logbook.models import LazyEventPartialState, async_event_to_row
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.aria_reborn.const import (
    CONF_NOTIFY_ACTION,
    DOMAIN,
    EVENT_MEASUREMENT,
)
from custom_components.aria_reborn.hub import log_store, readings_store
from custom_components.aria_reborn.logbook import async_describe_events

from .conftest import make_upload
from .test_init import _profile, _scale_device, _setup, _users_in_response


async def _list(hass: HomeAssistant, **data) -> list[dict]:
    response = await hass.services.async_call(
        DOMAIN, "get_measurements", data, blocking=True, return_response=True
    )
    return response["measurements"]


async def test_assign_guests_to_someone_added_later(
    hass: HomeAssistant, hass_client_no_auth
) -> None:
    entry = await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    client = await hass_client_no_auth()
    now = int(time.time())
    rows = [
        (2, 0, 29_150, now - 7200, 0, 0, 0, 0),
        (2, 610, 59_400, now - 3600, 0, 0, 0, 0),
        (2, 500, 76_500, now - 1800, 1, 15_700, 900, 15_700),
        (2, 615, 59_900, now - 60, 0, 0, 0, 0),
    ]
    await client.post("/scale/upload", data=make_upload(rows, scale_timestamp=now))
    await hass.async_block_till_done()
    stored = await _list(hass)
    assert [(m["status"], m["weight_kg"]) for m in stored] == [
        ("guest", 29.15),
        ("guest", 59.4),
        ("accepted", 76.5),
        ("guest", 59.9),
    ]

    # Adding a profile reloads the integration, as in the UI.
    form = {
        "name": "Sam",
        "birth_year": 1990,
        "birth_month": "6",
        "birth_day": 1,
        "gender": "female",
        "height": 165,
        "weight": 62,
    }
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "profile"), context={"source": "user"}
    )
    await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    await hass.async_block_till_done()

    guests = await _list(hass, status="guest")
    assert len(guests) == 3
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    for guest in guests[1:]:
        data = {"measurement_id": guest["measurement_id"], "profile": "Sam"}
        await hass.services.async_call(DOMAIN, "assign_measurement", data, blocking=True)
    await hass.async_block_till_done()
    assert [e.data["measured_at"] for e in events] == [g["measured_at"] for g in guests[1:]]
    assert all(e.data["status"] == "accepted" and e.data["assigned"] for e in events)
    assert hass.states.get("sensor.sam_weight").state == "59.9"
    users = _users_in_response(
        await (await client.post("/scale/upload", data=make_upload([]))).read()
    )
    assert users[1] == (2, "SAM", 55_900, 63_900)

    # Once credited, it stays with that person.
    with pytest.raises(ServiceValidationError, match="already belongs to Sam"):
        await hass.services.async_call(
            DOMAIN, "assign_measurement", {**data, "profile": "Alex"}, blocking=True
        )
    since = guests[2]["measured_at"]
    assert [m["user"] for m in await _list(hass, since=since)] == ["Sam"]


async def test_older_assignment_keeps_current_weight(
    hass: HomeAssistant, hass_client_no_auth
) -> None:
    await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    client = await hass_client_no_auth()
    now = int(time.time())
    rows = [
        (2, 500, 90_000, now - 9000, 0, 0, 0, 0),
        (2, 500, 76_500, now - 60, 1, 15_700, 900, 15_700),
    ]
    await client.post("/scale/upload", data=make_upload(rows, scale_timestamp=now))
    await hass.async_block_till_done()
    (guest,) = await _list(hass, status=["guest"])
    data = {"measurement_id": guest["measurement_id"], "profile": "Alex"}
    await hass.services.async_call(DOMAIN, "assign_measurement", data, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.alex_weight").state == "76.5"
    # The usual weight didn't move, so a normal one is still accepted.
    row = (2, 500, 76_900, now - 30, 1, 15_700, 900, 15_700)
    body = await (
        await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now))
    ).read()
    assert _users_in_response(body) == [(1, "ALEX", 72_900, 80_900)]
    assert (await _list(hass))[-1]["status"] == "accepted"


async def test_log_is_kept_upgraded_and_erased(
    hass: HomeAssistant, hass_client_no_auth, hass_storage
) -> None:
    entry = await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    assert await hass.config_entries.async_unload(entry.entry_id)
    # An open question stored by 0.4.0.
    measurement = {
        "measurement_id": 2,
        "impedance": 0,
        "weight_g": 79_300,
        "timestamp": 1_700_000_000,
        "user_id": 1,
        "fat1": 12_300,
        "covariance": 0,
        "fat2": 12_300,
    }
    old = {
        "mac": "20:f8:5e:0a:1b:2c",
        "measurement": measurement,
        "measured_at": "2026-12-20T07:00:00+00:00",
        "candidates": [1],
    }
    await readings_store(hass, entry.entry_id).async_save(
        {"scales": {}, "seen": ["abc"], "pending": {"abc": old}}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [m["status"] for m in await _list(hass)] == ["pending"]
    await hass.services.async_call(
        DOMAIN, "dismiss_measurement", {"measurement_id": "abc"}, blocking=True
    )
    client = await hass_client_no_auth()
    now = int(time.time())
    row = (2, 500, 76_500, now - 60, 1, 15_700, 900, 15_700)
    await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert [m["status"] for m in await _list(hass)] == ["dismissed", "accepted"]

    hub = entry.runtime_data
    await hub.async_erase(set(), include_scales=True)
    assert [m["user"] for m in await _list(hass)] == ["Alex"]
    await hub.async_erase({hub.profiles[1].subentry_id}, include_scales=False)
    assert await _list(hass) == []
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert log_store(hass, entry.entry_id).key not in hass_storage


async def test_activity(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass, unit="kg", profiles=[_profile("Alex", 1, 76_700)])
    await hass.async_block_till_done()
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()
    now = int(time.time())
    rows = [
        (2, 0, 29_150, now - 40, 0, 0, 0, 0),
        (2, 500, 76_500, now - 30, 1, 15_700, 900, 15_700),
        (2, 420, 79_270, now - 20, 1, 12_300, 900, 12_300),
    ]
    await client.post("/scale/upload", data=make_upload(rows, scale_timestamp=now))
    await hass.async_block_till_done()
    key = events[2].data["measurement_id"]
    await hass.services.async_call(
        DOMAIN, "dismiss_measurement", {"measurement_id": key}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "assign_measurement", {"measurement_id": key, "profile": "Alex"}, blocking=True
    )
    describers = {}
    async_describe_events(
        hass, lambda domain, event, describe: describers.update({(domain, event): describe})
    )

    def describe(event: Event) -> dict[str, str]:
        """Describe an event in the form Activity passes it."""
        row = async_event_to_row(event)
        return describers[(DOMAIN, EVENT_MEASUREMENT)](LazyEventPartialState(row, {}))

    lines = [" ".join(describe(e).values()) for e in events]
    assert lines == [
        f"Guest weighed {29.15:.1f} kg",
        "Alex weighed 76.5 kg, 15.7% body fat",
        "Not sure whose weigh-in 79.3 kg",
        "Someone else weighed 79.3 kg",
        "Alex assigned: 79.3 kg, 12.3% body fat",
    ]
    # One that arrives late shows when it was taken.
    noon = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    for ago, text in ((timedelta(hours=1), ", weighed at 11:00"), (timedelta(days=1), " 12:00")):
        times = {"measured_at": (noon - ago).isoformat(), "received_at": noon.isoformat()}
        event = Event(EVENT_MEASUREMENT, {**events[0].data, **times})
        assert describe(event)["message"].endswith(text)
    # Version 0.5.0 didn't record when it arrived.
    old = {key: value for key, value in events[0].data.items() if key != "received_at"}
    assert describe(Event(EVENT_MEASUREMENT, old))["name"] == "Guest"
    # They show up with the scale, and an accepted one with the person.
    device = _scale_device(hass, entry)
    assert {e.data["device_id"] for e in events} == {device.id}
    assert events[1].data["entity_id"] == "sensor.alex_weight"
    assert "entity_id" not in events[0].data


async def test_latest_weigh_in_in_words(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass, unit="kg", profiles=[_profile("Alex", 1, 76_700)])
    client = await hass_client_no_auth()
    now = int(time.time())
    seen: list[str] = []
    entity_id = "sensor.aria_0a1b2c_latest_weigh_in"

    def words() -> str:
        return hass.states.get(entity_id).state.split(" (")[0]

    for row in [
        (2, 0, 29_150, now - 50, 0, 0, 0, 0),
        (2, 500, 76_500, now - 40, 1, 15_700, 900, 15_700),
        (2, 500, 76_500, now - 30, 1, 15_700, 900, 15_700),
        (2, 420, 79_300, now - 20, 1, 12_300, 900, 12_300),
    ]:
        await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now))
        await hass.async_block_till_done()
        seen.append(hass.states.get(entity_id).state)
    assert [text.split(" (")[0] for text in seen] == [
        f"Guest: {29.15:.1f} kg",
        "Alex: 76.5 kg, 15.7% body fat",
        "Alex: 76.5 kg, 15.7% body fat",
        "Not sure who: 79.3 kg",
    ]
    assert len(set(seen)) == 4

    key = (await _list(hass, status="pending"))[0]["measurement_id"]
    await hass.services.async_call(
        DOMAIN, "dismiss_measurement", {"measurement_id": key}, blocking=True
    )
    await hass.async_block_till_done()
    assert words() == "Someone else: 79.3 kg"
    # It's there again after a restart, and gone once erased.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert words() == "Someone else: 79.3 kg"
    hub = entry.runtime_data
    await hub.async_erase({hub.profiles[1].subentry_id}, include_scales=True)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unknown"


def _questions(hass: HomeAssistant) -> dict[str, str]:
    notices = hass.data.get(persistent_notification.DOMAIN, {})
    return {key: n["message"] for key, n in notices.items() if key.startswith(DOMAIN)}


async def test_question_stays_until_answered(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass, unit="kg", profiles=[_profile("Alex", 1, 76_700)])
    client = await hass_client_no_auth()
    now = int(time.time())
    rows = [
        (2, 0, 29_150, now - 40, 0, 0, 0, 0),
        (2, 500, 76_500, now - 30, 1, 15_700, 900, 15_700),
        (2, 420, 79_300, now - 20, 1, 12_300, 900, 12_300),
        (2, 420, 79_400, now - 10, 1, 12_300, 900, 12_300),
    ]
    await client.post("/scale/upload", data=make_upload(rows, scale_timestamp=now))
    await hass.async_block_till_done()
    # Only the uncertain ones are asked about, even without a notify action.
    first, second = [m["measurement_id"] for m in await _list(hass, status="pending")]
    questions = _questions(hass)
    assert questions.keys() == {f"{DOMAIN}_{first}", f"{DOMAIN}_{second}"}
    assert questions[f"{DOMAIN}_{first}"].startswith("79.3 kg on ")
    assert "Maybe Alex." in questions[f"{DOMAIN}_{first}"]
    assert first in questions[f"{DOMAIN}_{first}"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert _questions(hass) == {}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _questions(hass) == questions

    await hass.services.async_call(
        DOMAIN, "dismiss_measurement", {"measurement_id": first}, blocking=True
    )
    assert _questions(hass).keys() == {f"{DOMAIN}_{second}"}
    await entry.runtime_data.async_erase(set(), include_scales=True)
    assert _questions(hass) == {}


@pytest.mark.parametrize(
    ("unit", "weight"), [("kg", "79.3 kg"), ("lb", "174.8 lb"), ("st", "12 st 6.8 lb")]
)
async def test_text_uses_the_scales_unit(
    hass: HomeAssistant, hass_client_no_auth, unit: str, weight: str
) -> None:
    entry = await _setup(hass, unit=unit, profiles=[_profile("Alex", 1, 76_700)])
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    options = {CONF_NOTIFY_ACTION: "notify.mobile_app_phone"}
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()
    now = int(time.time())
    row = (2, 420, 79_300, now - 20, 1, 12_300, 900, 12_300)
    await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sent[0].data["message"].startswith(f"{weight} at ")
    assert [m.split(" on ")[0] for m in _questions(hass).values()] == [weight]
    state = hass.states.get("sensor.aria_0a1b2c_latest_weigh_in").state
    assert state.startswith(f"Not sure who: {weight} (")
    describers = {}
    async_describe_events(hass, lambda *args: describers.update({args[1]: args[2]}))
    row = async_event_to_row(events[0])
    event = LazyEventPartialState(row, {})
    assert describers[EVENT_MEASUREMENT](event)["message"] == weight
