"""Show every weigh-in in Home Assistant's Activity."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.components.logbook import LOGBOOK_ENTRY_MESSAGE, LOGBOOK_ENTRY_NAME
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EVENT_MEASUREMENT, scale_unit
from .matching import Status
from .protocol import format_weight

# A weigh-in that arrived later than this also shows when it was taken.
LATE = timedelta(minutes=5)


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    """Describe weigh-in events."""

    @callback
    def describe(event: Event) -> dict[str, str]:
        data: dict[str, Any] = event.data
        status = data.get("status")
        entry = next(iter(hass.config_entries.async_entries(DOMAIN)), None)
        weight = format_weight(data["weight_kg"], scale_unit(entry.options if entry else {}))
        if (fat := data.get("body_fat_percent")) is not None:
            weight += f", {fat:.1f}% body fat"

        measured_at = dt_util.parse_datetime(data["measured_at"])
        # Activity's events don't have the time they were fired.
        received_at = dt_util.parse_datetime(data.get("received_at") or data["measured_at"])
        if measured_at and received_at and received_at - measured_at > LATE:
            local = dt_util.as_local(measured_at)
            same_day = local.date() == dt_util.as_local(received_at).date()
            weight += local.strftime(", weighed at %H:%M" if same_day else ", weighed %-d %b %H:%M")

        if status == Status.ACCEPTED:
            name = data["user"]
            message = f"assigned: {weight}" if data.get("assigned") else f"weighed {weight}"
        elif status == Status.PENDING:
            name, message = "Not sure whose weigh-in", weight
        elif status == Status.DISMISSED:
            name, message = "Someone else", f"weighed {weight}"
        else:
            name, message = "Guest", f"weighed {weight}"
        return {LOGBOOK_ENTRY_NAME: name, LOGBOOK_ENTRY_MESSAGE: message}

    async_describe_event(DOMAIN, EVENT_MEASUREMENT, describe)
