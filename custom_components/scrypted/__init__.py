"""The Scrypted integration."""

import asyncio
from dataclasses import dataclass
import logging
from typing import Any

from aiohttp import ClientConnectorError, ClientResponseError
from scrypted_sdk import ScryptedConnectionError

from homeassistant.components.frontend import (
    async_register_built_in_panel,
    async_remove_panel,
)
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    DOMAIN as LL_DOMAIN,
)
from homeassistant.components.lovelace.resources import (
    ResourceStorageCollection,
    ResourceYAMLCollection,
)
from homeassistant.components.persistent_notification import async_create
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_URL,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .config_flow import entry_unique_id
from .const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_SCRYPTED_NVR,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
)
from .entity import exposed_device
from .http import ScryptedView, retrieve_token
from .hub import ScryptedClient
from .sdk import get_base_url
from .sensor import token_sensor_unique_id


@dataclass
class ScryptedRuntimeData:
    """Objects for this config entry's lifetime."""

    token: str
    client: ScryptedClient | None
    # Registry id of the device representing the scrypted server. Device
    # entities link to it through via_device_id; None when entities are off.
    hub_device_id: str | None = None


PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.FAN,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.VACUUM,
]

_LOGGER = logging.getLogger(__name__)
_RESOURCE_TRACKER = f"{DOMAIN}_lovelace_resources"
_RESOURCE_LOCK = f"{DOMAIN}_lovelace_resources_lock"
_OPTION_DEFAULTS = {
    CONF_AUTO_REGISTER_RESOURCES: False,
    CONF_SCRYPTED_NVR: False,
    CONF_ENABLE_ENTITIES: True,
    CONF_DEVICE_TYPES: DEFAULT_DEVICE_TYPES,
}


def _get_card_resource_definitions(token: str) -> list[tuple[str, str]]:
    """Return the Lovelace resources that power the Scrypted cards."""
    base_url = f"/api/{DOMAIN}/{token}/endpoint/@scrypted/nvr/assets/web-components"
    return [
        ("module", f"{base_url}.js"),
        ("css", f"{base_url}.css"),
    ]


def _resource_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Serialize resource changes; HA sets up a domain's entries concurrently."""
    return hass.data.setdefault(_RESOURCE_LOCK, asyncio.Lock())


async def _async_get_resources(
    hass: HomeAssistant,
) -> ResourceStorageCollection | ResourceYAMLCollection | None:
    """Return the loaded Lovelace resource collection, if Lovelace has one."""
    lovelace_data = hass.data.get(LL_DOMAIN)
    if not lovelace_data or not lovelace_data.resources:
        return None
    resources: ResourceStorageCollection | ResourceYAMLCollection = (
        lovelace_data.resources
    )
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    return resources


async def _async_register_lovelace_resource(
    hass: HomeAssistant, token: str, entry_id: str
) -> None:
    """Register the Lovelace resources used by the custom cards, once.

    The NVR cards script defines its custom elements without checking whether
    they exist, and a page can define each element only once. Every entry's
    copy has its own token in the URL, so the browser would run a second copy
    and it would throw. Register them only when no loaded entry's token
    already serves them. URLs this entry creates are remembered so unload can
    hand them over or remove exactly those.
    """
    async with _resource_lock(hass):
        if (resources := await _async_get_resources(hass)) is None:
            return

        live_tokens = list(hass.data.get(DOMAIN, {}))
        tracker: dict[str, set[str]] = hass.data.setdefault(_RESOURCE_TRACKER, {})
        entry_tracker = tracker.setdefault(entry_id, set())
        items = resources.async_items()

        for index, (resource_type, resource_url) in enumerate(
            _get_card_resource_definitions(token)
        ):
            served_urls = {
                _get_card_resource_definitions(live_token)[index][1]
                for live_token in live_tokens
            }
            if existing := next(
                (data for data in items if data[CONF_URL] in served_urls), None
            ):
                _LOGGER.debug(
                    "Scrypted Lovelace resource already registered as %s",
                    existing[CONF_URL],
                )
                continue

            if isinstance(resources, ResourceYAMLCollection):
                _LOGGER.warning(
                    "Scrypted Lovelace resource can't automatically be registered "
                    "because this Home Assistant instance manages resources via YAML. "
                    "Please register the following resource manually:\n"
                    "  - url: %s\n    type: %s",
                    resource_url,
                    resource_type,
                )
                continue

            data = await resources.async_create_item(
                {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: resource_url}
            )
            entry_tracker.add(resource_url)
            _LOGGER.debug(
                "Registered Scrypted Lovelace resource (resource ID %s) for entry %s",
                data.get(CONF_ID),
                entry_id,
            )

        if not entry_tracker:
            tracker.pop(entry_id, None)
        if not tracker:
            hass.data.pop(_RESOURCE_TRACKER, None)


def _resource_successor(hass: HomeAssistant, entry_id: str) -> str | None:
    """Return the token of another loaded entry that registers resources."""
    return next(
        (
            token
            for token, entry in hass.data.get(DOMAIN, {}).items()
            if entry.entry_id != entry_id
            and entry.state is ConfigEntryState.LOADED
            and entry.options.get(CONF_AUTO_REGISTER_RESOURCES)
        ),
        None,
    )


async def _async_unregister_lovelace_resource(
    hass: HomeAssistant, token: str, entry_id: str
) -> None:
    """Hand over or remove the Lovelace resources this entry created.

    Only URLs created while the entry was active are touched, so manually
    registered resources stay. When another loaded entry registers resources
    too, the URLs move to its token, keeping the cards working without
    loading the script twice; otherwise they are removed.
    """
    async with _resource_lock(hass):
        tracker: dict[str, set[str]] | None = hass.data.get(_RESOURCE_TRACKER)
        if not tracker or not (tracked_urls := tracker.pop(entry_id, None)):
            if tracker is not None and not tracker:
                hass.data.pop(_RESOURCE_TRACKER, None)
            return

        if (resources := await _async_get_resources(hass)) is None or isinstance(
            resources, ResourceYAMLCollection
        ):
            # Gone, or switched to YAML mode after registration: nothing we
            # can change.
            if not tracker:
                hass.data.pop(_RESOURCE_TRACKER, None)
            return

        successor = _resource_successor(hass, entry_id)
        successor_urls = (
            dict(
                zip(
                    (url for _, url in _get_card_resource_definitions(token)),
                    (url for _, url in _get_card_resource_definitions(successor)),
                    strict=True,
                )
            )
            if successor
            else {}
        )
        items = {data[CONF_URL]: data[CONF_ID] for data in resources.async_items()}

        for resource_url in tracked_urls:
            if (resource_id := items.get(resource_url)) is None:
                _LOGGER.debug(
                    "Scrypted resource %s was not found while unloading entry %s",
                    resource_url,
                    entry_id,
                )
                continue

            if new_url := successor_urls.get(resource_url):
                await resources.async_update_item(resource_id, {CONF_URL: new_url})
                successor_entry = hass.data[DOMAIN][successor]
                tracker.setdefault(successor_entry.entry_id, set()).add(new_url)
                _LOGGER.debug(
                    "Handed Scrypted Lovelace resource (resource ID %s) to entry %s",
                    resource_id,
                    successor_entry.entry_id,
                )
                continue

            await resources.async_delete_item(resource_id)
            _LOGGER.debug(
                "Removed Scrypted Lovelace resource (resource ID %s) for entry %s",
                resource_id,
                entry_id,
            )

        if not tracker:
            hass.data.pop(_RESOURCE_TRACKER, None)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Auth setup."""
    session = async_get_clientsession(hass, verify_ssl=False)
    hass.http.register_view(ScryptedView(hass, session))

    if DOMAIN in config:
        async_create(
            hass,
            (
                "Your Scrypted configuration has been imported as a config entry and "
                "can safely be removed from your configuration.yaml."
            ),
            "Scrypted Config Import",
        )
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data=config[DOMAIN]
            )
        )
        return False
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate an entry to the current config entry version."""
    if config_entry.version > 1:
        # Downgraded from a future version this one cannot read.
        return False
    if config_entry.minor_version < 3:
        # The unique_id was the host alone (1), then a slug of host and user
        # (2) that could merge distinct pairs. Recompute it from the data so
        # the same server can be added once per Scrypted user.
        data = {**config_entry.options, **config_entry.data}
        unique_id = config_entry.unique_id
        if host := data.get(CONF_HOST):
            unique_id = entry_unique_id(data)

            # The token sensor was keyed by host too, so a second user's
            # sensor clashed with the first's.
            @callback
            def _migrate_token_sensor(
                entity_entry: er.RegistryEntry,
            ) -> dict[str, Any] | None:
                if entity_entry.domain == Platform.SENSOR and (
                    entity_entry.unique_id == host
                ):
                    return {
                        "new_unique_id": token_sensor_unique_id(config_entry.entry_id)
                    }
                return None

            await er.async_migrate_entries(
                hass, config_entry.entry_id, _migrate_token_sensor
            )
        hass.config_entries.async_update_entry(
            config_entry, unique_id=unique_id, minor_version=3
        )
    return True


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up a Scrypted config entry."""

    @callback
    def _reauth(data: dict[str, Any]) -> bool:
        """Start Reauth flow."""
        payload = {**config_entry.data, **config_entry.options, **data}
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={
                    "source": SOURCE_REAUTH,
                    "entry_id": config_entry.entry_id,
                    "data": payload,
                    "options": dict(config_entry.options),
                },
            )
        )
        return False

    if not config_entry.data:
        return _reauth(config_entry.options)

    changed = await _async_ensure_entry_options(hass, config_entry)
    if changed:
        hass.async_create_task(hass.config_entries.async_reload(config_entry.entry_id))
        return False

    session = async_get_clientsession(hass, verify_ssl=False)
    try:
        if not (token := await retrieve_token(config_entry.data, session)):
            return _reauth(config_entry.data)
    except Exception as e:
        if isinstance(e, ClientConnectorError):
            raise ConfigEntryNotReady(
                "ClientConnectorError. Is the Scrypted host down? Retrying."
            )
        if isinstance(e, ClientResponseError) and e.status in (401, 403):
            _LOGGER.warning(
                "Scrypted authentication failed (HTTP %s) for %s; starting reauth flow.",
                e.status,
                config_entry.title,
            )
            return _reauth(config_entry.data)
        raise e

    config_entry.async_on_unload(
        config_entry.add_update_listener(_async_update_listener)
    )

    client: ScryptedClient | None = None
    hub_device_id: str | None = None
    if config_entry.options.get(CONF_ENABLE_ENTITIES, True):
        client = ScryptedClient(hass, config_entry)
        try:
            await client.async_connect()
        except ScryptedConnectionError as err:
            # Token retrieval succeeded so the server is up; engine.io failing
            # is unexpected — retry the whole entry setup.
            raise ConfigEntryNotReady(
                f"Scrypted engine.io connect failed: {err}"
            ) from err

        device_registry = dr.async_get(hass)
        hub_device = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, config_entry.entry_id)},
            manufacturer="Scrypted",
            name=config_entry.data[CONF_NAME],
            configuration_url=get_base_url(config_entry.data[CONF_HOST]),
        )
        hub_device_id = hub_device.id
        _async_prune_hidden_devices(hass, config_entry, client)

    # Published only once setup can no longer fail: the proxy view and the
    # token sensor resolve entries through this mapping, and a failed setup
    # never reaches async_unload_entry to clean it up again.
    hass.data.setdefault(DOMAIN, {})[token] = config_entry
    config_entry.runtime_data = ScryptedRuntimeData(
        token=token, client=client, hub_device_id=hub_device_id
    )

    if config_entry.options.get(CONF_AUTO_REGISTER_RESOURCES):
        await _async_register_lovelace_resource(hass, token, config_entry.entry_id)

    custom_panel_config = {
        "name": "ha-panel-scrypted",
        # "embed_iframe": True,
        "trust_external": False,
        # The panel sizes itself against the viewport, so it has to own the
        # safe-area insets too. Without this HA also pads the panel container
        # and the two disagree, pushing the bottom of the iframe off-screen.
        "handle_safe_area": True,
        "module_url": f"/api/{DOMAIN}/{token}/entrypoint.js",
    }

    panel_conf = {
        "_panel_custom": custom_panel_config,
        "version": "1.0.0",
        # Every entry shares one panel element, so the element reads which
        # entry's page to show from here rather than from its own source.
        "iframe_url": f"/api/{DOMAIN}/{token}/entrypoint.html",
    }

    async_register_built_in_panel(
        hass,
        "custom",
        sidebar_title=config_entry.data[CONF_NAME],
        sidebar_icon=config_entry.data[CONF_ICON],
        frontend_url_path=f"{DOMAIN}_{token}",
        config=panel_conf,
        require_admin=False,
    )

    # Set up token sensor
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    return True


@callback
def _async_prune_hidden_devices(
    hass: HomeAssistant, config_entry: ConfigEntry, client: ScryptedClient
) -> None:
    """Remove devices scrypted still reports but the options now hide.

    Narrowing the device types or excluding a plugin would otherwise leave the
    entities already created for those devices behind as unavailable until
    deleted by hand. Runs only after a successful connect, so a dropped
    connection never removes anything. Devices scrypted no longer reports are
    left alone; removing those stays a manual choice in the UI (see
    async_remove_config_entry_device).
    """
    assert client.sdk is not None  # only called right after a connect
    device_registry = dr.async_get(hass)
    prefix = f"{config_entry.entry_id}_"
    for device_entry in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        for domain, identifier in device_entry.identifiers:
            if domain != DOMAIN or not identifier.startswith(prefix):
                continue
            device_id = identifier.removeprefix(prefix)
            if (
                client.sdk.systemManager.getDeviceById(device_id) is not None
                and exposed_device(client, device_id) is None
            ):
                device_registry.async_remove_device(device_entry.id)
            break


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device from the UI once scrypted stops exposing it.

    The hub device and any device that would still produce entities (present
    in the scrypted system state with an allowlisted type) stay protected.
    """
    # HA offers device removal regardless of entry state, and runtime_data only
    # exists while the entry is loaded.
    data = getattr(config_entry, "runtime_data", None)
    client = data.client if data else None
    prefix = f"{config_entry.entry_id}_"

    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if identifier == config_entry.entry_id:
            # The hub device representing the scrypted server itself.
            return False
        if not identifier.startswith(prefix):
            continue
        if exposed_device(client, identifier.removeprefix(prefix)) is not None:
            # Still exposed by the integration; deleting it would only have
            # it reappear on the next event or reload.
            return False
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )
    if not unload_ok:
        return False

    if (data := getattr(config_entry, "runtime_data", None)) and data.client:
        await data.client.async_disconnect()

    token = next(
        token
        for token, entry in hass.data[DOMAIN].items()
        if entry.entry_id == config_entry.entry_id
    )

    await _async_unregister_lovelace_resource(hass, token, config_entry.entry_id)

    hass.data[DOMAIN].pop(token)
    if not hass.data[DOMAIN]:
        hass.data.pop(DOMAIN)
    async_remove_panel(hass, f"{DOMAIN}_{token}")
    return True


async def _async_update_listener(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Ensure option keys stay in the options dict and reload on change."""
    await _async_ensure_entry_options(hass, config_entry)
    hass.async_create_task(hass.config_entries.async_reload(config_entry.entry_id))


async def _async_ensure_entry_options(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> bool:
    """Move option fields into options and ensure defaults exist."""
    data = dict(config_entry.data)
    options = dict(config_entry.options)
    changed = False

    for key, default in _OPTION_DEFAULTS.items():
        if key in data:
            if key not in options:
                options[key] = data[key]
            data.pop(key)
            changed = True

        if key not in options:
            options[key] = default
            changed = True

    if changed:
        hass.config_entries.async_update_entry(config_entry, data=data, options=options)

    return changed
