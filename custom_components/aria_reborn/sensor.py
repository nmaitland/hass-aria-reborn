"""Sensors for Fitbit Aria scales and the people who use them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfMass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import AriaConfigEntry
from .const import (
    DOMAIN,
    SIGNAL_ERASED,
    SIGNAL_NEW_SCALE,
    signal_profile_update,
    signal_scale_update,
    signal_weigh_in,
)
from .hub import AriaHub, Profile, Reading, ScaleReading
from .matching import Status

type Value = float | int | datetime | None


@dataclass(frozen=True, kw_only=True)
class ScaleSensorEntityDescription(SensorEntityDescription):
    """Describes a sensor of the scale itself."""

    value_fn: Callable[[ScaleReading], Value]


@dataclass(frozen=True, kw_only=True)
class ProfileSensorEntityDescription(SensorEntityDescription):
    """Describes a sensor of one person's weigh-ins."""

    value_fn: Callable[[Reading, Profile], Value]


def _weight(reading: Reading, _profile: Profile | None = None) -> Value:
    return reading.measurement.weight_kg if reading.measurement else None


def _bmi(reading: Reading, profile: Profile) -> Value:
    if reading.measurement is None:
        return None
    height_m = profile.height_mm / 1000
    return round(reading.measurement.weight_kg / height_m**2, 1)


SCALE_SENSORS: tuple[ScaleSensorEntityDescription, ...] = (
    ScaleSensorEntityDescription(
        key="latest_weight",
        translation_key="latest_weight",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        suggested_display_precision=1,
        value_fn=_weight,
    ),
    ScaleSensorEntityDescription(
        key="last_measurement",
        translation_key="last_measurement",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda r: r.measured_at,
    ),
    ScaleSensorEntityDescription(
        key="impedance",
        translation_key="impedance",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="Ω",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda r: r.measurement.impedance if r.measurement else None,
    ),
    ScaleSensorEntityDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda r: r.battery_percent,
    ),
)

PROFILE_SENSORS: tuple[ProfileSensorEntityDescription, ...] = (
    ProfileSensorEntityDescription(
        key="weight",
        translation_key="weight",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        suggested_display_precision=1,
        value_fn=_weight,
    ),
    ProfileSensorEntityDescription(
        key="body_fat",
        translation_key="body_fat",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda r, _: r.measurement.body_fat_percent if r.measurement else None,
    ),
    ProfileSensorEntityDescription(
        key="bmi",
        translation_key="bmi",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="kg/m²",
        suggested_display_precision=1,
        value_fn=_bmi,
    ),
    ProfileSensorEntityDescription(
        key="last_measurement",
        translation_key="last_measurement",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda r, _: r.measured_at,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AriaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors for scales and user profiles."""
    hub = entry.runtime_data

    for profile in hub.profiles.values():
        async_add_entities(
            (ProfileSensor(profile, description) for description in PROFILE_SENSORS),
            config_subentry_id=profile.subentry_id,
        )

    @callback
    def add_scale(mac: str) -> None:
        async_add_entities(ScaleSensor(mac, description) for description in SCALE_SENSORS)
        async_add_entities([LatestWeighInSensor(hub, mac)])

    for mac in hub.known_scales:
        add_scale(mac)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW_SCALE, add_scale))


class _AriaSensor(RestoreSensor):
    """Shared behaviour: restore the last value, update on new readings."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _signal: str

    async def async_added_to_hass(self) -> None:
        """Restore the last value and listen for uploads."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        self.async_on_remove(async_dispatcher_connect(self.hass, self._signal, self._handle))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_ERASED, self._erased))

    @callback
    def _erased(self, entity_ids: set[str]) -> None:
        if self.entity_id in entity_ids:
            self._attr_native_value = None
            self.async_write_ha_state()

    def _value(self, reading: Reading) -> Value:
        raise NotImplementedError

    @callback
    def _handle(self, reading: Reading) -> None:
        # Settings-only uploads carry no measurement; keep the last value.
        if (value := self._value(reading)) is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class ScaleSensor(_AriaSensor):
    """A value reported by a scale, whoever stepped on it."""

    entity_description: ScaleSensorEntityDescription

    def __init__(self, mac: str, description: ScaleSensorEntityDescription) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._signal = signal_scale_update(mac)
        self._attr_unique_id = f"{mac}_{description.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    def _value(self, reading: Reading) -> Value:
        assert isinstance(reading, ScaleReading)
        return self.entity_description.value_fn(reading)


class LatestWeighInSensor(SensorEntity):
    """The latest weigh-in in words.

    Activity leaves out sensors with a unit, so this is what shows who weighed
    what there.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "latest_weigh_in"

    def __init__(self, hub: AriaHub, mac: str) -> None:
        """Initialize the sensor."""
        self._hub = hub
        self._mac = mac
        self._attr_unique_id = f"{mac}_latest_weigh_in"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    async def async_added_to_hass(self) -> None:
        """Follow the stored weigh-ins."""
        for signal in (signal_weigh_in(self._mac), SIGNAL_ERASED):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self._changed))

    @callback
    def _changed(self, *_: object) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str | None:
        """Who weighed what, and when."""
        if (data := self._hub.latest_weigh_in(self._mac)) is None:
            return None
        who = {
            Status.PENDING: "Not sure who",
            Status.GUEST: "Guest",
            Status.DISMISSED: "Someone else",
        }.get(data["status"]) or data["user"]
        text = f"{who}: {self._hub.format_weight(data['weight_kg'])}"
        if (fat := data["body_fat_percent"]) is not None:
            text += f", {fat:.1f}% body fat"
        at = dt_util.as_local(datetime.fromisoformat(data["measured_at"]))
        # The time also makes a repeat of the same weight show up as a new one.
        return f"{text} ({at:%-d %b %H:%M:%S})"


class ProfileSensor(_AriaSensor):
    """A value from one person's weigh-ins, grouped under their name."""

    entity_description: ProfileSensorEntityDescription

    def __init__(self, profile: Profile, description: ProfileSensorEntityDescription) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._profile = profile
        self._signal = signal_profile_update(profile.subentry_id)
        self._attr_unique_id = f"{profile.subentry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={profile.device_identifier},
            name=profile.name,
            manufacturer="Aria Reborn",
            model="User profile",
        )

    def _value(self, reading: Reading) -> Value:
        return self.entity_description.value_fn(reading, self._profile)
