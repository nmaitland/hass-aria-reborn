"""Bookkeeping for scales and user profiles."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
import hashlib
import logging
from statistics import median
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_ASSIGN,
    ACTION_DISMISS,
    ATTR_MEASUREMENT_ID,
    CONF_ALLOW_NEW_SCALES,
    CONF_BIRTH_DATE,
    CONF_GENDER,
    CONF_HEIGHT_MM,
    CONF_NOTIFY_ACTION,
    CONF_SCALE_NAME,
    CONF_USER_ID,
    CONF_WEIGHT_G,
    DOMAIN,
    EVENT_MEASUREMENT,
    MAX_LOG,
    MAX_SEEN,
    NOTIFICATION_ACTION_EVENT,
    SIGNAL_ERASED,
    SIGNAL_NEW_SCALE,
    STORAGE_VERSION,
    SUBENTRY_PROFILE,
    WEIGHT_TOLERANCE_G,
    profile_device_id,
    scale_unit,
    signal_profile_update,
    signal_scale_update,
    signal_weigh_in,
)
from .matching import (
    HISTORY_LENGTH,
    NEAR_WEIGHT_G,
    Decision,
    History,
    Status,
    decide,
)
from .protocol import (
    Gender,
    Measurement,
    ScaleUser,
    UploadRequest,
    build_upload_response,
    format_weight,
)

_LOGGER = logging.getLogger(__name__)


def format_scale_mac(mac: str) -> str:
    """Turn ``20F85E0A1B2C`` into ``20:f8:5e:0a:1b:2c``."""
    return dr.format_mac(":".join(mac[i : i + 2] for i in range(0, 12, 2)))


def age_on(birth_date: date, today: date) -> int:
    """Return someone's age in whole years."""
    had_birthday = (today.month, today.day) >= (birth_date.month, birth_date.day)
    return today.year - birth_date.year - (0 if had_birthday else 1)


@dataclass(slots=True)
class Reading:
    """The newest weigh-in for a scale or a profile."""

    measurement: Measurement | None
    measured_at: datetime | None


@dataclass(slots=True)
class ScaleReading(Reading):
    """The latest data received from one scale."""

    mac: str
    battery_percent: int
    firmware_version: int


@dataclass(frozen=True, slots=True)
class Profile:
    """A person the scale tells apart from others by their weight."""

    subentry_id: str
    user_id: int
    name: str
    scale_name: str
    birth_date: date
    gender: Gender
    height_mm: int
    initial_weight_g: int

    @classmethod
    def from_subentry(cls, subentry: ConfigSubentry) -> Profile:
        """Build a profile from its config subentry."""
        data = subentry.data
        return cls(
            subentry_id=subentry.subentry_id,
            user_id=data[CONF_USER_ID],
            name=subentry.title,
            scale_name=data.get(CONF_SCALE_NAME) or subentry.title,
            birth_date=date.fromisoformat(data[CONF_BIRTH_DATE]),
            gender=Gender.MALE if data[CONF_GENDER] == "male" else Gender.FEMALE,
            height_mm=data[CONF_HEIGHT_MM],
            initial_weight_g=data[CONF_WEIGHT_G],
        )

    @property
    def device_identifier(self) -> tuple[str, str]:
        """Identifier of the device that groups this person's sensors."""
        return (DOMAIN, profile_device_id(self.subentry_id))


def profile_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, dict[str, Any]]]:
    """Storage for the last known weight of each profile."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.profiles")


def readings_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Storage for known scales and handled measurements."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.readings", private=True)


def log_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, dict[str, Any]]]:
    """Storage for every weigh-in, whoever it was."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.weigh_ins", private=True)


def measurement_key(mac: str, measurement: Measurement) -> str:
    """Identify a measurement, so one the scale sends again is recognized.

    The timestamp is the scale's own, which doesn't change between attempts.
    """
    raw = f"{mac}|{measurement.timestamp}|{measurement.weight_g}|{measurement.impedance}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class AriaHub:
    """Receives uploads from scales and fans them out to entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.entry = entry
        self.profiles: dict[int, Profile] = {
            profile.user_id: profile
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_PROFILE
            for profile in (Profile.from_subentry(subentry),)
        }
        # Last known weight per profile, so the scale's matching window
        # follows each person's weight over time.
        self._store = profile_store(hass, entry.entry_id)
        self._last_weights: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._checkin_waiters: list[tuple[str, asyncio.Future[str]]] = []
        self._readings_store = readings_store(hass, entry.entry_id)
        self._readings_dirty = False
        # MAC address -> the code the scale signs its uploads with.
        self._scales: dict[str, str | None] = {}
        self._seen: list[str] = []
        # Every weigh-in by its key, oldest first, so one can be assigned later.
        self._log_store = log_store(hass, entry.entry_id)
        self._log_dirty = False
        self._log: dict[str, dict[str, Any]] = {}

    async def async_load(self) -> None:
        """Load stored profile weights."""
        stored = await self._store.async_load() or {}
        # A weight entered in the profile since the last weigh-in wins, so
        # editing the profile can fix a person the scale no longer recognizes.
        self._last_weights = {
            p.subentry_id: last
            for p in self.profiles.values()
            if (last := stored.get(p.subentry_id))
            and last.get("profile_weight_g") == p.initial_weight_g
        }
        readings = await self._readings_store.async_load() or {}
        self._scales = {mac: None for mac in self.known_scales} | readings.get("scales", {})
        self._seen = readings.get("seen", [])
        self._log = await self._log_store.async_load() or {}
        # Version 0.4.0 kept only the open questions.
        for key, item in readings.get("pending", {}).items():
            self._log.setdefault(key, item | {"status": Status.PENDING.value})
            self._save_log()

    async def async_unload(self) -> None:
        """Write out learned weights before the entry goes away."""
        self._withdraw_questions(k for k, i in self._log.items() if i["status"] == Status.PENDING)
        if self._dirty:
            await self._store.async_save(self._last_weights)
            self._dirty = False
        if self._readings_dirty:
            await self._readings_store.async_save(self._readings_to_save())
        if self._log_dirty:
            await self._log_store.async_save(self._log_to_save())

    @callback
    def _save_readings(self) -> None:
        self._readings_dirty = True
        self._readings_store.async_delay_save(self._readings_to_save, 1)

    @callback
    def _readings_to_save(self) -> dict[str, Any]:
        self._readings_dirty = False
        return {"scales": self._scales, "seen": self._seen}

    @callback
    def _save_log(self) -> None:
        self._log_dirty = True
        self._log_store.async_delay_save(self._log_to_save, 1)

    @callback
    def _log_to_save(self) -> dict[str, dict[str, Any]]:
        self._log_dirty = False
        return self._log

    @callback
    def async_authorize_scale(self, mac: str, auth_code: str | None) -> bool:
        """Accept the first scale seen, and after that only known ones.

        ``auth_code`` is None for a registration, after which the scale may use
        a new code.
        """
        allow_new = self.entry.options.get(CONF_ALLOW_NEW_SCALES, False)
        if mac not in self._scales:
            if self._scales and not allow_new:
                return False
        elif auth_code is not None and self._scales[mac] not in (None, auth_code):
            if not allow_new:
                return False
        if mac not in self._scales or self._scales[mac] != auth_code:
            self._scales[mac] = auth_code
            self._save_readings()
        return True

    def expected_weight_g(self, profile: Profile) -> int:
        """The weight the scale should expect from a person."""
        if last := self._last_weights.get(profile.subentry_id):
            return int(last["weight_g"])
        return profile.initial_weight_g

    def scale_users(self, today: date) -> list[ScaleUser]:
        """User profiles to send to the scale."""
        users = []
        for profile in self.profiles.values():
            weight = self.expected_weight_g(profile)
            users.append(
                ScaleUser(
                    user_id=profile.user_id,
                    name=profile.scale_name,
                    min_weight_g=max(weight - WEIGHT_TOLERANCE_G, 0),
                    max_weight_g=weight + WEIGHT_TOLERANCE_G,
                    age=age_on(profile.birth_date, today),
                    gender=profile.gender,
                    height_mm=profile.height_mm,
                )
            )
        return users

    async def async_erase(self, subentry_ids: set[str], include_scales: bool) -> list[str]:
        """Erase recorded weigh-ins and return the entity ids that were cleared.

        Clears the sensors' history and long-term statistics, their current
        values, and the weights learned for the chosen profiles (the scale
        then expects each person at the weight in their profile again).
        Profiles, settings and pairing are kept.
        """
        registry = er.async_get(self.hass)
        entity_ids = [
            entity.entity_id
            for entity in er.async_entries_for_config_entry(registry, self.entry.entry_id)
            if entity.config_subentry_id in subentry_ids
            or (include_scales and entity.config_subentry_id is None)
            # It names whoever stepped on the scale.
            or (subentry_ids and entity.unique_id.endswith("_latest_weigh_in"))
        ]

        # Weigh-ins credited to nobody go with the scale's own data.
        kept = {
            key: item
            for key, item in self._log.items()
            if (
                item["profile_id"] not in subentry_ids
                if item.get("profile_id")
                else not include_scales
            )
        }
        self._withdraw_questions(self._log.keys() - kept.keys())
        self._log = kept
        self._save_log()
        for subentry_id in subentry_ids:
            self._last_weights.pop(subentry_id, None)
        await self._store.async_save(self._last_weights)
        self._dirty = False

        async_dispatcher_send(self.hass, SIGNAL_ERASED, set(entity_ids))

        if entity_ids and "recorder" in self.hass.config.components:
            from homeassistant.components.recorder import get_instance

            await self.hass.services.async_call(
                "recorder",
                "purge_entities",
                {"entity_id": entity_ids, "keep_days": 0},
                blocking=True,
            )
            get_instance(self.hass).async_clear_statistics(entity_ids)

        _LOGGER.info("Erased the recorded data of %s", ", ".join(entity_ids) or "nothing")
        return entity_ids

    @property
    def known_scales(self) -> list[str]:
        """MAC addresses (``aa:bb:..``) of scales registered to this entry."""
        registry = dr.async_get(self.hass)
        return [
            identifier
            for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN and not identifier.startswith(profile_device_id(""))
        ]

    @callback
    def async_ensure_scale(self, mac: str, firmware_version: int | None = None) -> None:
        """Register a scale's device, announcing it if it is new."""
        is_new = mac not in self.known_scales
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, mac)},
            connections={(dr.CONNECTION_NETWORK_MAC, mac)},
            manufacturer="Fitbit",
            model="Aria (1st generation)",
            name=f"Aria {mac[-8:].replace(':', '').upper()}",
            sw_version=str(firmware_version) if firmware_version else None,
        )
        if is_new:
            _LOGGER.info("Discovered new Aria scale %s", mac)
            async_dispatcher_send(self.hass, SIGNAL_NEW_SCALE, mac)
        suffix = mac.replace(":", "")[-6:]
        for wanted, future in self._checkin_waiters:
            if wanted == suffix and not future.done():
                future.set_result(mac)

    async def async_wait_for_scale(self, mac_suffix: str, timeout: float) -> str | None:
        """Wait for a scale whose MAC ends in ``mac_suffix`` to check in.

        Scales name their setup network after the last 6 hex digits of their
        MAC address ("Aria 0A1B2C"), which is all we know while pairing.
        """
        future: asyncio.Future[str] = self.hass.loop.create_future()
        waiter = (mac_suffix.lower(), future)
        self._checkin_waiters.append(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await future
        except TimeoutError:
            return None
        finally:
            self._checkin_waiters.remove(waiter)

    @callback
    def async_handle_upload(self, request: UploadRequest) -> bytes:
        """Process an upload and return the response to send to the scale."""
        now = time.time()
        mac = format_scale_mac(request.mac)
        self.async_ensure_scale(mac, request.firmware_version)

        latest = Reading(None, None)
        # Oldest first, so each person's history grows in order.
        for measurement in sorted(request.measurements, key=lambda m: m.timestamp):
            key = measurement_key(mac, measurement)
            if key in self._seen or key in self._log:
                _LOGGER.debug("Ignoring measurement %s, which was sent before", key)
                continue
            self._seen = [*self._seen, key][-MAX_SEEN:]
            self._save_readings()
            measured_at = datetime.fromtimestamp(request.measured_at(measurement, now), UTC)
            _keep_newest(latest, measurement, measured_at)

            decision = decide(
                measurement.weight_g,
                measurement.impedance,
                self._histories(measured_at.timestamp()),
                measurement.user_id or None,
            )
            self._log[key] = {
                "mac": mac,
                "measurement": asdict(measurement),
                "measured_at": measured_at.isoformat(),
                "candidates": list(decision.candidates),
            }
            while len(self._log) > MAX_LOG:
                self._log.pop(next(iter(self._log)))
            if decision.status is Status.ACCEPTED:
                self._accept(key, self.profiles[decision.user_id])
                continue
            self._settle(key, decision.status, None)
            if decision.status is Status.PENDING:
                self._ask(key, measurement, measured_at, decision)

        scale_reading = ScaleReading(
            measurement=latest.measurement,
            measured_at=latest.measured_at,
            mac=mac,
            battery_percent=request.battery_percent,
            firmware_version=request.firmware_version,
        )
        async_dispatcher_send(self.hass, signal_scale_update(mac), scale_reading)

        return build_upload_response(
            timestamp=int(time.time()),
            unit=scale_unit(self.entry.options),
            users=self.scale_users(dt_util.now().date()),
        )

    def _histories(self, at: float) -> dict[int, History]:
        """Each person's recent weigh-ins, as of a moment."""
        histories = {}
        for profile in self.profiles.values():
            last = self._last_weights.get(profile.subentry_id)
            if last is None:
                histories[profile.user_id] = History([profile.initial_weight_g])
                continue
            histories[profile.user_id] = History(
                last.get("weights_g") or [last["weight_g"]],
                last.get("impedances") or [],
                max(0.0, (at - last["measured_at"]) / 86400),
            )
        return histories

    @callback
    def _settle(
        self, key: str, status: Status, profile: Profile | None, assigned: bool = False
    ) -> None:
        """Record what became of a weigh-in and announce it."""
        item = self._log[key]
        measurement = Measurement(**item["measurement"])
        # The scale works out body fat for the person it recognized, so it only
        # applies to them.
        recognized = profile is not None and profile.user_id == measurement.user_id
        item |= {
            "status": status.value,
            "user": profile.name if profile else None,
            "profile_id": profile.subentry_id if profile else None,
            "body_fat_percent": measurement.body_fat_percent if recognized else None,
        }
        self._save_log()
        if status is not Status.PENDING:
            self._withdraw_questions([key])

        data = self._describe(key, item)
        data["received_at"] = dt_util.utcnow().isoformat()
        if assigned:
            data["assigned"] = True
        # These let Activity show the weigh-in with the scale and the person.
        device = next(
            (
                d
                for d in dr.async_entries_for_config_entry(
                    dr.async_get(self.hass), self.entry.entry_id
                )
                if (DOMAIN, item["mac"]) in d.identifiers
            ),
            None,
        )
        if device:
            data["device_id"] = device.id
        if profile and (
            entity_id := er.async_get(self.hass).async_get_entity_id(
                "sensor", DOMAIN, f"{profile.subentry_id}_weight"
            )
        ):
            data["entity_id"] = entity_id
        self.hass.bus.async_fire(EVENT_MEASUREMENT, data)
        async_dispatcher_send(self.hass, signal_weigh_in(item["mac"]))

    @staticmethod
    def _describe(key: str, item: dict[str, Any]) -> dict[str, Any]:
        measurement = Measurement(**item["measurement"])
        return {
            ATTR_MEASUREMENT_ID: key,
            "status": item["status"],
            "mac": item["mac"],
            "user": item.get("user"),
            "profile_id": item.get("profile_id"),
            "weight_kg": measurement.weight_kg,
            "body_fat_percent": item.get("body_fat_percent"),
            "impedance": measurement.impedance,
            "measured_at": item["measured_at"],
        }

    def latest_weigh_in(self, mac: str) -> dict[str, Any] | None:
        """The most recent stored weigh-in on one scale."""
        items = [(key, i) for key, i in self._log.items() if i["mac"] == mac and "status" in i]
        if not items:
            return None
        key, item = max(items, key=lambda pair: datetime.fromisoformat(pair[1]["measured_at"]))
        return self._describe(key, item)

    def weigh_ins(self, statuses: set[str] | None, since: datetime | None) -> list[dict[str, Any]]:
        """Stored weigh-ins, oldest first."""
        found = [
            self._describe(key, item)
            for key, item in self._log.items()
            if (not statuses or item["status"] in statuses)
            and (since is None or datetime.fromisoformat(item["measured_at"]) >= since)
        ]
        return sorted(found, key=lambda data: datetime.fromisoformat(data["measured_at"]))

    @callback
    def _accept(self, key: str, profile: Profile, assigned: bool = False) -> None:
        """Credit a measurement to a person."""
        item = self._log[key]
        measurement = Measurement(**item["measurement"])
        measured_at = datetime.fromisoformat(item["measured_at"])
        if self._remember_weight(profile, measurement, measured_at):
            shown = measurement
            if measurement.user_id != profile.user_id:
                shown = replace(measurement, user_id=0, fat1=0, fat2=0)
            async_dispatcher_send(
                self.hass, signal_profile_update(profile.subentry_id), Reading(shown, measured_at)
            )
        self._settle(key, Status.ACCEPTED, profile, assigned)

    @callback
    def _remember_weight(
        self, profile: Profile, measurement: Measurement, measured_at: datetime
    ) -> bool:
        """Add to a person's history; True if this is their newest weigh-in."""
        previous = self._last_weights.get(profile.subentry_id, {})
        weights = list(previous.get("weights_g") or [])
        impedances = list(previous.get("impedances") or [])
        timestamp = measured_at.timestamp()
        newest = not previous or previous["measured_at"] < timestamp
        usual = median(weights) if weights else profile.initial_weight_g
        near = abs(measurement.weight_g - usual) <= NEAR_WEIGHT_G
        if newest:
            if not near:
                # Someone confirmed a real change, so compare with the new weight.
                weights, impedances = [], []
            weights = [*weights, measurement.weight_g][-HISTORY_LENGTH:]
            if measurement.impedance > 0:
                impedances = [*impedances, measurement.impedance][-HISTORY_LENGTH:]
        elif near:
            # An older one assigned later: it may fill the history, not replace it.
            weights = [measurement.weight_g, *weights][-HISTORY_LENGTH:]
            if measurement.impedance > 0:
                impedances = [measurement.impedance, *impedances][-HISTORY_LENGTH:]
        self._last_weights[profile.subentry_id] = {
            "weight_g": measurement.weight_g if newest else previous["weight_g"],
            "measured_at": timestamp if newest else previous["measured_at"],
            "profile_weight_g": profile.initial_weight_g,
            "weights_g": weights,
            "impedances": impedances,
        }
        self._dirty = True
        self._store.async_delay_save(self._data_to_save, 1)
        return newest

    @callback
    def _ask(
        self,
        key: str,
        measurement: Measurement,
        measured_at: datetime,
        decision: Decision,
    ) -> None:
        """Ask whose an uncertain weigh-in was."""
        self._show_question(key)
        target = self.entry.options.get(CONF_NOTIFY_ACTION, "")
        if not target:
            return
        people = [self.profiles[uid] for uid in decision.candidates]
        when = dt_util.as_local(measured_at).strftime("%H:%M")
        actions = [
            {"action": f"{ACTION_ASSIGN}|{key}|{p.user_id}", "title": f"Yes, {p.name}"}
            for p in people
        ]
        actions.append({"action": f"{ACTION_DISMISS}|{key}", "title": "Someone else"})
        self.entry.async_create_background_task(
            self.hass,
            self._async_notify(
                target,
                {
                    "title": "Whose weigh-in was this?",
                    "message": f"{self.format_weight(measurement.weight_kg)} at {when}.",
                    "data": {
                        "tag": f"aria_reborn_{key}",
                        "actions": actions,
                        # Android may hold a normal one back while the phone is idle.
                        "ttl": 0,
                        "priority": "high",
                        "channel": "Weigh-ins",
                        "importance": "high",
                    },
                },
            ),
            "aria_reborn notification",
        )

    def format_weight(self, weight_kg: float) -> str:
        """Write a weight in the unit the scale shows."""
        return format_weight(weight_kg, scale_unit(self.entry.options))

    @callback
    def async_show_questions(self) -> None:
        """Show the open questions again after a restart."""
        for key, item in self._log.items():
            if item["status"] == Status.PENDING:
                self._show_question(key)

    @callback
    def _show_question(self, key: str) -> None:
        """Keep a question in Home Assistant's notifications until it's answered."""
        item = self._log[key]
        weight = self.format_weight(Measurement(**item["measurement"]).weight_kg)
        at = dt_util.as_local(datetime.fromisoformat(item["measured_at"]))
        names = [self.profiles[uid].name for uid in item["candidates"] if uid in self.profiles]
        maybe = f" Maybe {' or '.join(names)}." if names else ""
        persistent_notification.async_create(
            self.hass,
            f"{weight} on {at:%-d %b at %H:%M}.{maybe}\n\n"
            "Answer with the **Assign measurement** or **Dismiss measurement** action. "
            f"The measurement ID is `{key}`.",
            title="Whose weigh-in was this?",
            notification_id=f"{DOMAIN}_{key}",
        )

    @callback
    def _withdraw_questions(self, keys: Iterable[str]) -> None:
        for key in keys:
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{key}")

    async def _async_notify(self, target: str, data: dict[str, Any]) -> None:
        domain, _, service = target.partition(".")
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception:
            _LOGGER.exception("Could not send a notification with %s", target)

    @callback
    def async_listen_for_answers(self) -> Callable[[], None]:
        """Handle the buttons on notifications."""

        @callback
        def answered(event: Event) -> None:
            action, *args = str(event.data.get("action", "")).split("|")
            try:
                if action == ACTION_ASSIGN and len(args) == 2:
                    self.async_assign(args[0], int(args[1]))
                elif action == ACTION_DISMISS and len(args) == 1:
                    self.async_dismiss(args[0])
            except (ServiceValidationError, ValueError) as err:
                _LOGGER.warning("Could not use the answer about a weigh-in: %s", err)

        return self.hass.bus.async_listen(NOTIFICATION_ACTION_EVENT, answered)

    @callback
    def async_assign(self, key: str, user_id: int) -> None:
        """Credit any stored weigh-in to a person, however long ago it was."""
        if (profile := self.profiles.get(user_id)) is None:
            raise ServiceValidationError("That person has no user profile")
        if (item := self._log.get(key)) is None:
            raise ServiceValidationError(f"There is no weigh-in {key}")
        owners = {p.subentry_id for p in self.profiles.values()}
        if item["status"] == Status.ACCEPTED and item.get("profile_id") in owners:
            raise ServiceValidationError(f"Weigh-in {key} already belongs to {item['user']}")
        self._accept(key, profile, assigned=True)

    @callback
    def async_dismiss(self, key: str) -> None:
        """Record that an uncertain weigh-in was someone else's."""
        if self._log.get(key, {}).get("status") != Status.PENDING:
            raise ServiceValidationError(f"There is no open question about weigh-in {key}")
        self._settle(key, Status.DISMISSED, None)

    @callback
    def _data_to_save(self) -> dict[str, dict[str, Any]]:
        self._dirty = False
        return self._last_weights


def _keep_newest(reading: Reading, measurement: Measurement, measured_at: datetime) -> None:
    if reading.measured_at is None or measured_at > reading.measured_at:
        reading.measurement = measurement
        reading.measured_at = measured_at
