"""HTTP endpoints that stand in for the retired fitbit.com scale API.

The scale talks plain HTTP to ``www.fitbit.com`` on port 80. Point that name at
a reverse proxy that forwards ``/scale/*`` to Home Assistant (see README).
"""

from __future__ import annotations

from http import HTTPStatus
from ipaddress import ip_address
import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import is_cloud_connection
from homeassistant.util.network import is_local

from .const import DOMAIN
from .hub import AriaHub, format_scale_mac
from .protocol import ProtocolError, parse_upload_request

_LOGGER = logging.getLogger(__name__)


def _loaded_hub(hass: HomeAssistant) -> AriaHub | None:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


def _is_from_home(hass: HomeAssistant, request: web.Request) -> bool:
    """Whether a request comes from the local network.

    The scale can't log in, and the reply to an upload holds personal details,
    so requests through remote access or a forwarded port are refused.
    """
    if is_cloud_connection(hass):
        return False
    try:
        return is_local(ip_address(request.remote or ""))
    except ValueError:
        return False


def _refuse(request: web.Request, reason: str) -> web.Response:
    _LOGGER.warning("Refused %s from %s: %s", request.path, request.remote, reason)
    return web.Response(status=HTTPStatus.FORBIDDEN)


class AriaUploadView(HomeAssistantView):
    """Receive weigh-ins and settings requests from the scale."""

    url = "/scale/upload"
    name = "api:aria_reborn:upload"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        """Handle an upload."""
        hass: HomeAssistant = request.app["hass"]
        if not _is_from_home(hass, request):
            return _refuse(request, "not on the local network")
        if (hub := _loaded_hub(hass)) is None:
            # The scale keeps unsent measurements and retries later.
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        try:
            upload = parse_upload_request(await request.read())
        except ProtocolError as err:
            _LOGGER.warning("Rejected upload from %s: %s", request.remote, err)
            return web.Response(status=HTTPStatus.BAD_REQUEST)

        if not hub.async_authorize_scale(format_scale_mac(upload.mac), upload.auth_code):
            return _refuse(request, f"scale {upload.mac} is not one of yours")

        if upload.crc_valid is False:
            _LOGGER.warning(
                "Upload from scale %s has a bad checksum; using it anyway",
                upload.mac,
            )
        _LOGGER.debug("Upload from %s: %d measurement(s)", request.remote, len(upload.measurements))

        body = hub.async_handle_upload(upload)
        return web.Response(body=body, content_type="application/octet-stream")


class AriaRegisterView(HomeAssistantView):
    """Accept the scale's registration after it joins a Wi-Fi network."""

    url = "/scale/register"
    name = "api:aria_reborn:register"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        """Handle a registration."""
        hass: HomeAssistant = request.app["hass"]
        if not _is_from_home(hass, request):
            return _refuse(request, "not on the local network")
        serial = request.query.get("serialNumber", "")
        _LOGGER.info(
            "Aria %s registered on network %r",
            serial,
            request.query.get("ssid"),
        )
        hub = _loaded_hub(hass)
        if hub is not None and len(serial) == 12:
            try:
                bytes.fromhex(serial)
            except ValueError:
                pass
            else:
                mac = format_scale_mac(serial)
                if not hub.async_authorize_scale(mac, None):
                    return _refuse(request, f"scale {serial} is not one of yours")
                hub.async_ensure_scale(mac)
        return web.Response(text="")


class AriaValidateView(HomeAssistantView):
    """Confirm the scale's token; anything is accepted."""

    url = "/scale/validate"
    name = "api:aria_reborn:validate"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        """Handle a validation check."""
        return web.Response(text="T")
