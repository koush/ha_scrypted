"""Base entity for Scrypted devices."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import inspect
import logging
from typing import Any

from scrypted_sdk import ScryptedInterface

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEVICE_TYPES,
    CONF_EXCLUDED_PLUGINS,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
    HA_PLUGIN_ID,
    SIGNAL_CONNECTION,
    SIGNAL_DETECTIONS,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
    SMART_SENSOR_PLUGIN_ID,
    SMART_SENSOR_TYPE,
)
from .hub import ScryptedClient

_LOGGER = logging.getLogger(__name__)


def _registry_text(value: Any) -> str | None:
    """Coerce a plugin-reported info field to the text the device registry needs.

    Plugins fill ``info`` with whatever their API returns, so model numbers,
    firmware versions and serials can arrive as numbers. The device registry
    only accepts strings from HA 2026.12 on.
    """
    if value is None or isinstance(value, bool):
        return None
    # JSON has no int type, so a numeric serial can arrive as 123456.0.
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# systemState property backing the Online interface.
ONLINE_PROPERTY = "online"

# scrypted reports motion as a detection class (its motion pipeline rides the
# ObjectDetector interface); HA already exposes that signal via the motion
# binary_sensor, so detection entities only handle classified objects.
MOTION_CLASS = "motion"


@dataclass(frozen=True, kw_only=True)
class ScryptedEntityDescriptionMixin:
    """Scrypted-specific description fields.

    interface: the ScryptedInterface that must be present for discovery.
    state_property: the systemState property backing this entity's value.
    value_fn: converts the raw scrypted value to the HA native value.
    """

    interface: str
    state_property: str | None = None
    value_fn: Callable[[Any], Any] = lambda value: value


def exposed_device(client: ScryptedClient | None, device_id: str) -> Any:
    """Return the DeviceProxy when this device should produce entities.

    A device is exposed when the connection is live, scrypted still knows the
    device, it is not one Home Assistant itself exported to scrypted, its
    plugin is not excluded in the options, and its type is in the configured
    allowlist (default: cameras and doorbells) or it is an object detection
    plugin smart sensor.
    Returns None otherwise, so callers never touch a dropped SDK.
    """
    if client is None or client.sdk is None:
        return None
    device = client.sdk.systemManager.getDeviceById(device_id)
    if device is None:
        return None
    if device.pluginId == HA_PLUGIN_ID:
        return None
    if device.pluginId in client.entry.options.get(CONF_EXCLUDED_PLUGINS, ()):
        return None
    if device.pluginId == SMART_SENSOR_PLUGIN_ID and device.type == SMART_SENSOR_TYPE:
        return device
    allowed_types = client.entry.options.get(CONF_DEVICE_TYPES, DEFAULT_DEVICE_TYPES)
    if (device.type or "Unknown") not in allowed_types:
        return None
    return device


async def async_detection_classes(device) -> list[str]:
    """Return the detection classes the device reports, minus scrypted's motion class.

    The object detection plugin appends its model's classes to the camera's
    own, so a class can be listed twice.
    """
    try:
        object_types = await device.getObjectTypes()
        classes = list((object_types or {}).get("classes") or [])
    except Exception:  # noqa: BLE001 - some detectors don't implement this
        _LOGGER.debug("getObjectTypes failed for %s", device.id, exc_info=True)
        classes = []
    return [name for name in dict.fromkeys(classes) if name != MOTION_CLASS]


def device_matches(client: ScryptedClient, device_id: str, interface: str) -> bool:
    """Return True if the device should produce an entity for interface."""
    device = exposed_device(client, device_id)
    return device is not None and interface in (device.interfaces or [])


async def async_setup_scrypted_platform(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    discover_fn: Callable[[str], list[Entity] | Awaitable[list[Entity]]],
) -> None:
    """Shared platform setup: initial sweep + new-device discovery.

    discover_fn(device_id) returns a list of entities (may be a coroutine).
    Entities whose unique_id was already produced are dropped, so platforms
    keep no bookkeeping.
    """
    client = config_entry.runtime_data.client
    if client is None:
        return
    known: set[str] = set()

    async def _discover(device_id: str) -> None:
        result = discover_fn(device_id)
        if inspect.isawaitable(result):
            result = await result
        entities = [e for e in (result or []) if e.unique_id not in known]
        if entities:
            known.update(e.unique_id for e in entities)
            async_add_entities(entities)

    for device_id in client.device_ids:
        await _discover(device_id)

    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_NEW_DEVICE.format(config_entry.entry_id), _discover
        )
    )


class ScryptedDeviceEntity(Entity):
    """Common behavior: device info, availability, push updates."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        client: ScryptedClient,
        entry: ConfigEntry,
        device_id: str,
        description,
    ) -> None:
        """Initialize the entity for a scrypted device."""
        self.client = client
        self.entry = entry
        self.device_id = device_id
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{device_id}_{description.key}"

        sdk = client.sdk
        assert sdk is not None  # entities are only created while connected
        device = sdk.systemManager.getDeviceById(device_id)
        info = device.info or {}
        # via_device took an identifier tuple, which the registry had to guess
        # how to resolve since identifiers are not unique across config
        # entries. It is deprecated in favour of the hub's registry id.
        hub_device_id = entry.runtime_data.hub_device_id
        assert hub_device_id is not None  # registered alongside the client
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{device_id}")},
            name=device.name,
            manufacturer=_registry_text(info.get("manufacturer")),
            model=_registry_text(info.get("model")),
            sw_version=_registry_text(info.get("version") or info.get("firmware")),
            serial_number=_registry_text(info.get("serialNumber")),
            suggested_area=device.room,
            via_device_id=hub_device_id,
            configuration_url=_registry_text(info.get("managementUrl")),
        )

    @property
    def device(self):
        """Live DeviceProxy; property reads are local dict lookups."""
        if not self.client.sdk:
            return None
        return self.client.sdk.systemManager.getDeviceById(self.device_id)

    @property
    def raw_value(self) -> Any:
        """Raw scrypted value of this entity's backing property."""
        device = self.device
        prop = self.entity_description.state_property
        if device is None or prop is None:
            return None
        return getattr(device, prop)

    @property
    def available(self) -> bool:
        """Return True when connected and the device is present and online.

        An entity whose own value is the online property stays available while
        the device is offline, so it can report that state instead of
        disappearing.
        """
        if not self.client.connected:
            return False
        device = self.device
        if device is None:
            return False
        if getattr(self.entity_description, "state_property", None) == ONLINE_PROPERTY:
            return True
        if (
            ScryptedInterface.Online.value in (device.interfaces or [])
            and device.online is False
        ):
            return False
        return True

    async def async_added_to_hass(self) -> None:
        """Subscribe to device and connection updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATE.format(self.entry.entry_id, self.device_id),
                self._handle_device_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CONNECTION.format(self.entry.entry_id),
                self._handle_connection_change,
            )
        )

    @callback
    def _async_listen_detections(self, handler: Callable[[dict], None]) -> None:
        """Route the device's ObjectsDetected payloads to handler until removal."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DETECTIONS.format(self.entry.entry_id, self.device_id),
                handler,
            )
        )
        self.async_on_remove(self.client.async_subscribe_detections(self.device_id))

    @callback
    def _handle_device_update(self, event_details: dict, value: Any) -> None:
        self.async_write_ha_state()

    @callback
    def _handle_connection_change(self, connected: bool) -> None:
        self.async_write_ha_state()

    async def _async_device_command(self, method: str, *args):
        """Invoke a DeviceProxy RPC, surfacing failures as service-call errors."""
        device = self.device
        if device is None:
            raise HomeAssistantError(f"Scrypted device {self.device_id} is unavailable")
        try:
            return await getattr(device, method)(*args)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(
                f"{method} failed for {self.entity_id}: {err}"
            ) from err
