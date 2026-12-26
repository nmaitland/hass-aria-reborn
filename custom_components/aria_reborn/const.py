"""Constants for the Aria Reborn integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from .protocol import Unit

DOMAIN: Final = "aria_reborn"

CONF_SCALE_UNIT: Final = "scale_unit"
DEFAULT_SCALE_UNIT: Final = "kg"

SCALE_UNITS: Final[dict[str, Unit]] = {
    "kg": Unit.KILOGRAMS,
    "lb": Unit.POUNDS,
    "st": Unit.STONE,
}

EVENT_MEASUREMENT: Final = f"{DOMAIN}_measurement"
SIGNAL_NEW_SCALE: Final = f"{DOMAIN}_new_scale"
# Sent with the entity ids whose values were erased.
SIGNAL_ERASED: Final = f"{DOMAIN}_erased"
DATA_VIEWS_REGISTERED: Final = f"{DOMAIN}_views_registered"


def scale_unit(options: Mapping[str, Any]) -> Unit:
    """Return the unit chosen for the scale's display."""
    return SCALE_UNITS[options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)]


def signal_scale_update(mac: str) -> str:
    """Return the dispatcher signal for updates from one scale."""
    return f"{DOMAIN}_update_{mac}"


SUBENTRY_PROFILE: Final = "profile"

# Accept scales other than those already known, or a known one that was reset.
CONF_ALLOW_NEW_SCALES: Final = "allow_new_scales"
# A notify action ("notify.mobile_app_x") to ask about uncertain weigh-ins.
CONF_NOTIFY_ACTION: Final = "notify_action"

ATTR_MEASUREMENT_ID: Final = "measurement_id"
ATTR_PROFILE: Final = "profile"
SERVICE_ASSIGN: Final = "assign_measurement"
SERVICE_DISMISS: Final = "dismiss_measurement"
SERVICE_LIST: Final = "get_measurements"

NOTIFICATION_ACTION_EVENT: Final = "mobile_app_notification_action"
ACTION_ASSIGN: Final = "ARIA_REBORN_ASSIGN"
ACTION_DISMISS: Final = "ARIA_REBORN_DISMISS"

MAX_SEEN: Final = 200
# Weigh-ins kept so they can be assigned later: decades of daily use.
MAX_LOG: Final = 20000

CONF_USER_ID: Final = "user_id"
CONF_SCALE_NAME: Final = "scale_name"
CONF_BIRTH_DATE: Final = "birth_date"
CONF_GENDER: Final = "gender"
CONF_HEIGHT_MM: Final = "height_mm"
CONF_WEIGHT_G: Final = "weight_g"

GENDERS: Final = ("female", "male")

# The scale credits a weigh-in to a profile when it falls within this many
# grams of the profile's last known weight.
WEIGHT_TOLERANCE_G: Final = 4000

STORAGE_VERSION: Final = 1


def signal_weigh_in(mac: str) -> str:
    """Return the dispatcher signal for a new or changed weigh-in on one scale."""
    return f"{DOMAIN}_weigh_in_{mac}"


def signal_profile_update(subentry_id: str) -> str:
    """Return the dispatcher signal for new weigh-ins of one user profile."""
    return f"{DOMAIN}_profile_{subentry_id}"


def profile_device_id(subentry_id: str) -> str:
    """Return the device identifier of a user profile."""
    return f"profile_{subentry_id}"


# The Aria Reborn Wi-Fi Bridge add-on's API; it shares the host network with Home Assistant.
BRIDGE_URL: Final = "http://127.0.0.1:8732"
