"""Whose weigh-in it was, and who may talk to the scale API."""

from __future__ import annotations

import time
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.aria_reborn.const import (
    CONF_ALLOW_NEW_SCALES,
    CONF_NOTIFY_ACTION,
    DOMAIN,
    EVENT_MEASUREMENT,
)
from custom_components.aria_reborn.matching import Decision, Fit, History, Status, decide, fit

from .conftest import make_upload
from .test_init import _profile, _setup, _users_in_response

USUAL = History([77_600, 76_410, 76_700, 75_970, 77_250, 76_220, 76_710], [500, 510, 495, 505])


@pytest.mark.parametrize(
    ("weight", "impedance", "expected"),
    [
        (77_010, 502, Fit.YES),
        (75_640, 540, Fit.YES),
        (76_700, 0, Fit.YES),  # socks: judged on weight alone
        (76_700, 620, Fit.UNSURE),  # right weight, wrong body
        (79_270, 420, Fit.NO),
        (79_270, 0, Fit.UNSURE),
        (74_130, 0, Fit.UNSURE),
        (83_310, 500, Fit.NO),
    ],
)
def test_fit(weight: int, impedance: int, expected: Fit) -> None:
    assert fit(weight, impedance, USUAL) is expected


def test_fit_after_a_long_absence() -> None:
    history = History([76_700], [500, 500, 500], days_since_last=30)
    assert fit(82_000, 510, history) is Fit.UNSURE
    assert fit(82_000, 700, history) is Fit.NO
    assert fit(86_000, 510, history) is Fit.NO


def test_decide_between_people() -> None:
    people = {1: History([77_000], [500] * 3), 2: History([78_000], [650] * 3)}
    # Similar weights are told apart by impedance.
    assert decide(77_500, 505, people, None) == Decision(Status.ACCEPTED, 1)
    assert decide(77_500, 640, people, None) == Decision(Status.ACCEPTED, 2)
    # The scale disagrees, or nothing separates them: ask.
    assert decide(77_500, 505, people, 2) == Decision(Status.PENDING, candidates=(1, 2))
    assert decide(77_500, 0, people, None) == Decision(Status.PENDING, candidates=(1, 2))
    assert decide(77_500, 0, people, 2) == Decision(Status.ACCEPTED, 2)
    # Never drop what the scale credited to someone.
    assert decide(100_000, 500, people, 1) == Decision(Status.PENDING, candidates=(1,))
    assert decide(100_000, 500, people, None) == Decision(Status.GUEST)
    assert decide(77_000, 500, {}, 7) == Decision(Status.GUEST)


async def _weigh(client, weight: int, impedance: int, ago: int, user: int = 1, fat: int = 15_700):
    now = int(time.time())
    row = (2, impedance, weight, now - ago, user, fat if user else 0, 900, fat if user else 0)
    response = await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now))
    assert response.status == 200
    return await response.read()


async def test_stranger_is_asked_about(hass: HomeAssistant, hass_client_no_auth) -> None:
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_NOTIFY_ACTION: "notify.mobile_app_phone"}
    )
    await hass.async_block_till_done()
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()
    day = 86_400
    for ago, weight in ((5, 75_970), (4, 77_250), (3, 76_220), (2, 76_710)):
        await _weigh(client, weight, 500, ago * day)
    assert [e.data["status"] for e in events] == ["accepted"] * 4
    assert events[-1].data["body_fat_percent"] == 15.7

    # The scale credited both of these to its regular user.
    events.clear()
    await _weigh(client, 74_130, 0, 3700)
    body = await _weigh(client, 79_270, 420, 3600, fat=12_300)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [(e.data["status"], e.data["user"]) for e in events] == [("pending", None)] * 2
    assert hass.states.get("sensor.alex_weight").state == "76.71"
    assert _users_in_response(body) == [(1, "ALEX", 72_710, 80_710)]
    assert len(sent) == 2
    actions = sent[1].data["data"]["actions"]
    assert [a["title"] for a in actions] == ["Yes, Alex", "Someone else"]

    # The questions survive a reload; answer one with the button.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    events.clear()
    hass.bus.async_fire("mobile_app_notification_action", {"action": actions[1]["action"]})
    await hass.async_block_till_done()
    assert [e.data["status"] for e in events] == ["dismissed"]
    # A second press, and other apps' buttons, change nothing.
    hass.bus.async_fire("mobile_app_notification_action", {"action": actions[1]["action"]})
    hass.bus.async_fire("mobile_app_notification_action", {"action": "SOMETHING_ELSE"})
    await hass.async_block_till_done()
    assert len(events) == 1

    # Far too heavy, and the scale called it a guest.
    await _weigh(client, 83_310, 450, 1800, user=0)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert events[-1].data["status"] == "guest"
    assert len(sent) == 2

    # Recorded as a guest, but clearly Alex.
    await _weigh(client, 75_800, 505, 60, user=0)
    await hass.async_block_till_done()
    assert (events[-1].data["status"], events[-1].data["user"]) == ("accepted", "Alex")
    assert events[-1].data["body_fat_percent"] is None
    assert hass.states.get("sensor.alex_weight").state == "75.8"
    assert hass.states.get("sensor.alex_body_fat").state == "15.7"


async def test_assign_with_an_action(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass, profiles=[_profile("Alex", 1, 80_000)])
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()
    await _weigh(client, 76_500, 500, 60)
    assert events[0].data["status"] == "pending"
    data = {"measurement_id": events[0].data["measurement_id"], "profile": "alex"}
    await hass.services.async_call(DOMAIN, "assign_measurement", data, blocking=True)
    await hass.async_block_till_done()
    assert (events[1].data["status"], events[1].data["weight_kg"]) == ("accepted", 76.5)
    # The new weight is now the usual one, for Home Assistant and the scale.
    assert _users_in_response(await _weigh(client, 76_300, 500, 30))[0][2:] == (72_300, 80_300)
    assert events[2].data["status"] == "accepted"

    for service, bad in (
        ("assign_measurement", data),
        ("assign_measurement", {**data, "profile": "nobody"}),
        ("dismiss_measurement", {"measurement_id": "nope"}),
    ):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, service, bad, blocking=True)


async def test_repeated_upload_counts_once(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()
    now = int(time.time())
    row = (2, 500, 76_500, now - 60, 1, 15_700, 900, 15_700)
    for later in (0, 30):
        upload = make_upload([row], scale_timestamp=now + later)
        assert (await client.post("/scale/upload", data=upload)).status == 200
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await client.post("/scale/upload", data=make_upload([row], scale_timestamp=now + 90))
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_only_from_home(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass, profiles=[_profile("Alex", 1, 76_700)])
    client = await hass_client_no_auth()
    http = "custom_components.aria_reborn.http"
    with patch(f"{http}.is_cloud_connection", return_value=True):
        assert (await client.post("/scale/upload", data=make_upload([]))).status == 403
        assert (await client.get("/scale/register?serialNumber=20F85E0A1B2C")).status == 403
    with patch(f"{http}.ip_address", return_value=__import__("ipaddress").ip_address("8.8.8.8")):
        response = await client.post("/scale/upload", data=make_upload([]))
        assert response.status == 403
        assert await response.read() == b""
    assert (await client.post("/scale/upload", data=make_upload([]))).status == 200


async def test_only_known_scales(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass)
    client = await hass_client_no_auth()

    async def post(**kwargs) -> int:
        return (await client.post("/scale/upload", data=make_upload([], **kwargs))).status

    other = bytes.fromhex("20F85EFFFFFF")
    assert await post() == 200
    assert await post(mac=other) == 403
    assert await post(auth_code=b"x" * 16) == 403
    assert (await client.get("/scale/register?serialNumber=20F85EFFFFFF")).status == 403
    # Setting the scale up again gives it a new code.
    assert (await client.get("/scale/register?serialNumber=20F85E0A1B2C")).status == 200
    assert await post(auth_code=b"x" * 16) == 200
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert await post() == 403
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ALLOW_NEW_SCALES: True}
    )
    await hass.async_block_till_done()
    assert await post(mac=other) == 200


async def test_matching_options(hass: HomeAssistant) -> None:
    async_mock_service(hass, "notify", "mobile_app_phone")
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "matching"}
    )
    form = {CONF_NOTIFY_ACTION: "notify.nothing", CONF_ALLOW_NEW_SCALES: False}
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["errors"] == {CONF_NOTIFY_ACTION: "unknown_notify_action"}
    form[CONF_NOTIFY_ACTION] = "notify.mobile_app_phone"
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["scale_unit"] == "lb"
    assert entry.options[CONF_NOTIFY_ACTION] == "notify.mobile_app_phone"
