"""Bookkeeping for scales and user profiles."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
import hashlib
import logging
from statistics import median
import time
from typing import Any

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
    CONF_SCALE_UNIT,
    CONF_USER_ID,
    CONF_WEIGHT_G,
    DEFAULT_SCALE_UNIT,
    DOMAIN,
    EVENT_MEASUREMENT,
    MAX_PENDING,
    MAX_SEEN,
    NOTIFICATION_ACTION_EVENT,
    SCALE_UNITS,
    SIGNAL_ERASED,
    SIGNAL_NEW_SCALE,
    STORAGE_VERSION,
    SUBENTRY_PROFILE,
    WEIGHT_TOLERANCE_G,
    profile_device_id,
    signal_profile_update,
    signal_scale_update,
)
from .matching import (
    HISTORY_LENGTH,
    NEAR_WEIGHT_G,
    Decision,
    History,
    Status,
    decide,
)
from .protocol import Gender, Measurement, ScaleUser, UploadRequest, build_upload_response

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
    """Storage for known scales, handled measurements and open questions."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.readings", private=True)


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
        self.pending: dict[str, dict[str, Any]] = {}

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
        self.pending = readings.get("pending", {})

    async def async_unload(self) -> None:
        """Write out learned weights before the entry goes away."""
        if self._dirty:
            await self._store.async_save(self._last_weights)
            self._dirty = False
        if self._readings_dirty:
            await self._readings_store.async_save(self._readings_to_save())

    @callback
    def _save_readings(self) -> None:
        self._readings_dirty = True
        self._readings_store.async_delay_save(self._readings_to_save, 1)

    @callback
    def _readings_to_save(self) -> dict[str, Any]:
        self._readings_dirty = False
        return {"scales": self._scales, "seen": self._seen, "pending": self.pending}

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
        ]

        erased_ids = {p.user_id for p in self.profiles.values() if p.subentry_id in subentry_ids}
        self.pending = {
            key: item
            for key, item in self.pending.items()
            if not include_scales and not erased_ids.issuperset(item["candidates"])
        }
        self._save_readings()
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
            if key in self._seen:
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
            if decision.status is Status.ACCEPTED:
                self._accept(key, mac, measurement, measured_at, self.profiles[decision.user_id])
                continue
            self._fire(key, mac, measurement, measured_at, decision.status, None)
            if decision.status is Status.PENDING:
                self._ask(key, mac, measurement, measured_at, decision)

        scale_reading = ScaleReading(
            measurement=latest.measurement,
            measured_at=latest.measured_at,
            mac=mac,
            battery_percent=request.battery_percent,
            firmware_version=request.firmware_version,
        )
        async_dispatcher_send(self.hass, signal_scale_update(mac), scale_reading)

        unit = SCALE_UNITS[self.entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)]
        return build_upload_response(
            timestamp=int(time.time()),
            unit=unit,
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
    def _fire(
        self,
        key: str,
        mac: str,
        measurement: Measurement,
        measured_at: datetime,
        status: Status,
        profile: Profile | None,
    ) -> None:
        # The scale works out body fat for the person it recognized, so it only
        # applies to them.
        recognized = profile is not None and profile.user_id == measurement.user_id
        self.hass.bus.async_fire(
            EVENT_MEASUREMENT,
            {
                ATTR_MEASUREMENT_ID: key,
                "status": status.value,
                "mac": mac,
                "user": profile.name if profile else None,
                "profile_id": profile.subentry_id if profile else None,
                "weight_kg": measurement.weight_kg,
                "body_fat_percent": measurement.body_fat_percent if recognized else None,
                "impedance": measurement.impedance,
                "measured_at": measured_at.isoformat(),
            },
        )

    @callback
    def _accept(
        self,
        key: str,
        mac: str,
        measurement: Measurement,
        measured_at: datetime,
        profile: Profile,
    ) -> None:
        """Credit a measurement to a person."""
        if self._remember_weight(profile, measurement, measured_at):
            shown = measurement
            if measurement.user_id != profile.user_id:
                shown = replace(measurement, user_id=0, fat1=0, fat2=0)
            async_dispatcher_send(
                self.hass, signal_profile_update(profile.subentry_id), Reading(shown, measured_at)
            )
        self._fire(key, mac, measurement, measured_at, Status.ACCEPTED, profile)

    @callback
    def _remember_weight(
        self, profile: Profile, measurement: Measurement, measured_at: datetime
    ) -> bool:
        """Add to a person's history; True if this is their newest weigh-in."""
        previous = self._last_weights.get(profile.subentry_id, {})
        weights = list(previous.get("weights_g") or [])
        impedances = list(previous.get("impedances") or [])
        usual = median(weights) if weights else profile.initial_weight_g
        if abs(measurement.weight_g - usual) > NEAR_WEIGHT_G:
            # Someone confirmed a real change, so compare with the new weight.
            weights, impedances = [], []
        weights = [*weights, measurement.weight_g][-HISTORY_LENGTH:]
        if measurement.impedance > 0:
            impedances = [*impedances, measurement.impedance][-HISTORY_LENGTH:]

        timestamp = measured_at.timestamp()
        newest = not previous or previous["measured_at"] < timestamp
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
        mac: str,
        measurement: Measurement,
        measured_at: datetime,
        decision: Decision,
    ) -> None:
        """Keep an uncertain weigh-in until someone says whose it is."""
        self.pending[key] = {
            "mac": mac,
            "measurement": asdict(measurement),
            "measured_at": measured_at.isoformat(),
            "candidates": list(decision.candidates),
        }
        while len(self.pending) > MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))
        self._save_readings()

        target = self.entry.options.get(CONF_NOTIFY_ACTION, "")
        if not target:
            _LOGGER.info("Not sure whose weigh-in %s is; assign it with an action", key)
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
                    "message": f"{measurement.weight_kg:.1f} kg at {when}.",
                    "data": {"tag": f"aria_reborn_{key}", "actions": actions},
                },
            ),
            "aria_reborn notification",
        )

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
    def _take_pending(self, key: str) -> tuple[str, Measurement, datetime]:
        if (item := self.pending.pop(key, None)) is None:
            raise ServiceValidationError(f"There is no open question about weigh-in {key}")
        self._save_readings()
        return (
            item["mac"],
            Measurement(**item["measurement"]),
            datetime.fromisoformat(item["measured_at"]),
        )

    @callback
    def async_assign(self, key: str, user_id: int) -> None:
        """Credit an uncertain weigh-in to a person."""
        if (profile := self.profiles.get(user_id)) is None:
            raise ServiceValidationError("That person has no user profile")
        mac, measurement, measured_at = self._take_pending(key)
        self._accept(key, mac, measurement, measured_at, profile)

    @callback
    def async_dismiss(self, key: str) -> None:
        """Record that an uncertain weigh-in was someone else's."""
        mac, measurement, measured_at = self._take_pending(key)
        self._fire(key, mac, measurement, measured_at, Status.DISMISSED, None)

    @callback
    def _data_to_save(self) -> dict[str, dict[str, Any]]:
        self._dirty = False
        return self._last_weights


def _keep_newest(reading: Reading, measurement: Measurement, measured_at: datetime) -> None:
    if reading.measured_at is None or measured_at > reading.measured_at:
        reading.measurement = measurement
        reading.measured_at = measured_at
