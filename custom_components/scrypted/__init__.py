"""The Scrypted integration."""

import asyncio
from dataclasses import dataclass
import logging
import re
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
from homeassistant.config_entries import SOURCE_IMPORT, SOURCE_REAUTH, ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_URL,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .config_flow import entry_unique_id
from .const import (
    CARDS_JS_FILENAME,
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_SCRYPTED_NVR,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
)
from .entity import exposed_device
from .http import (
    ScryptedSessions,
    ScryptedSessionView,
    ScryptedView,
    proxy_entry_id,
    retrieve_token,
)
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
    # Whether this entry manages the card resources. Fixed at setup: unload
    # sees options already changed by the reload, so it can't ask them.
    manages_resources: bool = False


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
_RESOURCE_LOCK = f"{DOMAIN}_lovelace_resources_lock"
# Any entry's copy of the NVR cards, as _get_card_resource_definitions builds it.
_CARD_RESOURCE_URL = re.compile(
    rf"^/api/{DOMAIN}/(?P<entry_id>[^/]+)/{re.escape(CARDS_JS_FILENAME)}$"
)
# The cards as registered before the proxy was keyed by entry: the script and
# stylesheet directly, under a URL holding the entry's Scrypted token.
_LEGACY_CARD_RESOURCE_URL = re.compile(
    rf"^/api/{DOMAIN}/(?P<token>[^/]+)"
    r"/endpoint/@scrypted/nvr/assets/web-components\.(?P<ext>js|css)$"
)
_OPTION_DEFAULTS = {
    CONF_AUTO_REGISTER_RESOURCES: False,
    CONF_SCRYPTED_NVR: False,
    CONF_ENABLE_ENTITIES: True,
    CONF_DEVICE_TYPES: DEFAULT_DEVICE_TYPES,
}


def _get_card_resource_definitions(entry_id: str) -> list[tuple[str, str]]:
    """Return the Lovelace resources that power the Scrypted cards.

    One module: it loads the cards' script and stylesheet once the browser
    holds a proxy session (see nvr-cards.js). The URL uses the lowercased
    entry ID, like every browser-facing proxy URL; the Scrypted NVR UI
    derives the panel path from it.
    """
    return [("module", f"/api/{DOMAIN}/{proxy_entry_id(entry_id)}/{CARDS_JS_FILENAME}")]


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


async def _async_reconcile_card_resources(hass: HomeAssistant) -> None:
    """Keep exactly one copy of the NVR card resources, served by a live entry.

    The NVR cards script defines its custom elements without checking whether
    they exist, and a page can define each element only once, so a second
    copy under another entry's URL throws in the browser. Rather than track
    which entry added what (lost on restart, and racy while entries set up and
    unload concurrently), derive the wanted state from what is stored and
    which entries are live, and fix whatever differs. Running it in any order,
    any number of times, ends in the same state.

    Live entries are those in hass.data[DOMAIN]: added during setup before
    this runs, removed during unload before this runs.
    """
    async with _resource_lock(hass):
        if (resources := await _async_get_resources(hass)) is None:
            return

        entries: dict[str, ConfigEntry] = hass.data.get(DOMAIN, {})
        # Compare stored and configured IDs in their browser URL form, since
        # config entry IDs are uppercase while the URLs are lowercased.
        live = {proxy_entry_id(entry_id) for entry_id in entries}
        managing = [
            proxy_entry_id(entry_id)
            for entry_id, entry in entries.items()
            if entry.options.get(CONF_AUTO_REGISTER_RESOURCES)
        ]
        # Copies of the cards module, by the entry serving them. Legacy
        # copies count too, so a live one is moved rather than duplicated;
        # by now _async_migrate_legacy_card_resources has moved those of
        # live entries, and what is left is orphaned.
        copies: list[tuple[dict, str | None]] = []
        for item in resources.async_items():
            if match := _CARD_RESOURCE_URL.match(item[CONF_URL]):
                copies.append((item, proxy_entry_id(match["entry_id"])))
            elif _LEGACY_CARD_RESOURCE_URL.match(item[CONF_URL]):
                copies.append((item, None))

        # Keep a live copy where there is one (including a manually added
        # one), so cards don't move between users needlessly; otherwise use
        # an entry that registers resources. With neither, the copies left
        # point at entries nothing serves.
        owner = next(
            (entry_id for _, entry_id in copies if entry_id in live),
            managing[0] if managing else None,
        )

        if isinstance(resources, ResourceYAMLCollection):
            if owner is not None and not any(
                entry_id == owner for _, entry_id in copies
            ):
                _LOGGER.warning(
                    "Scrypted Lovelace resources can't automatically be registered "
                    "because this Home Assistant instance manages resources via "
                    "YAML. Please register the following resources manually:\n%s",
                    _format_yaml_resources(owner),
                )
            return

        keep = None
        if owner is not None:
            keep = next(
                (item for item, entry_id in copies if entry_id == owner),
                copies[0][0] if copies else None,
            )
            ((resource_type, url),) = _get_card_resource_definitions(owner)
            if keep is None:
                data = await resources.async_create_item(
                    {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: url}
                )
                _LOGGER.debug(
                    "Registered Scrypted Lovelace resource %s (ID %s)",
                    url,
                    data.get(CONF_ID),
                )
            elif keep[CONF_URL] != url:
                await resources.async_update_item(
                    keep[CONF_ID], {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: url}
                )
                _LOGGER.debug(
                    "Moved Scrypted Lovelace resource (ID %s) to %s",
                    keep[CONF_ID],
                    url,
                )
        for item, _ in copies:
            if item is not keep:
                await resources.async_delete_item(item[CONF_ID])
                # Not the URL: a legacy one holds a Scrypted token.
                _LOGGER.debug(
                    "Removed duplicate or orphaned Scrypted Lovelace resource (ID %s)",
                    item[CONF_ID],
                )


def _format_yaml_resources(entry_id: str) -> str:
    """Return the card resources as configuration.yaml lines."""
    return "\n".join(
        f"  - url: {url}\n    type: {resource_type}"
        for resource_type, url in _get_card_resource_definitions(entry_id)
    )


async def _async_migrate_legacy_card_resources(
    hass: HomeAssistant, entry: ConfigEntry, token: str
) -> None:
    """Move this entry's cards off the URLs that held its Scrypted token.

    Runs for every entry, managing resources or not: a hand-registered copy
    holds the token just the same. The script becomes the cards module and
    the stylesheet goes, as the module loads it.
    """
    async with _resource_lock(hass):
        if (resources := await _async_get_resources(hass)) is None:
            return
        legacy = [
            (item, match["ext"])
            for item in resources.async_items()
            if (match := _LEGACY_CARD_RESOURCE_URL.match(item[CONF_URL]))
            and match["token"] == token
        ]
        if not legacy:
            return
        if isinstance(resources, ResourceYAMLCollection):
            _LOGGER.warning(
                "The Scrypted card resources in your Lovelace YAML include the "
                "Scrypted login token for %s, which is no longer used. Replace "
                "them with:\n%s\nthen change that Scrypted user's password, "
                "which issues a new token",
                entry.title,
                _format_yaml_resources(entry.entry_id),
            )
            return
        ((resource_type, url),) = _get_card_resource_definitions(entry.entry_id)
        moved = False
        for item, ext in legacy:
            if ext == "js" and not moved:
                await resources.async_update_item(
                    item[CONF_ID], {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: url}
                )
                moved = True
            else:
                await resources.async_delete_item(item[CONF_ID])
        _LOGGER.info(
            "Moved the Scrypted card resources for %s off their token URLs",
            entry.title,
        )


async def _async_remove_token_sensor(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the retired token sensor and the token history it recorded.

    It published the Scrypted token as its state, so the recorder kept it.
    """
    entity_registry = er.async_get(hass)
    if not (
        entity_id := entity_registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, token_sensor_unique_id(entry.entry_id)
        )
    ):
        return
    if hass.services.has_service("recorder", "purge_entities"):
        try:
            await hass.services.async_call(
                "recorder",
                "purge_entities",
                {"entity_id": [entity_id], "keep_days": 0},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not purge the recorded history of %s: %s", entity_id, err
            )
    entity_registry.async_remove(entity_id)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Auth setup."""
    session = async_get_clientsession(hass, verify_ssl=False)
    sessions = ScryptedSessions()
    hass.http.register_view(ScryptedSessionView(sessions))
    hass.http.register_view(ScryptedView(hass, session, sessions))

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

    # Published only once setup can no longer fail: the proxy view resolves
    # entries through this mapping, and a failed setup never reaches
    # async_unload_entry to clean it up again.
    hass.data.setdefault(DOMAIN, {})[config_entry.entry_id] = config_entry
    manages_resources = bool(config_entry.options.get(CONF_AUTO_REGISTER_RESOURCES))
    config_entry.runtime_data = ScryptedRuntimeData(
        token=token,
        client=client,
        hub_device_id=hub_device_id,
        manages_resources=manages_resources,
    )

    await _async_remove_token_sensor(hass, config_entry)
    await _async_migrate_legacy_card_resources(hass, config_entry, token)
    if manages_resources:
        await _async_reconcile_card_resources(hass)

    custom_panel_config = {
        "name": "ha-panel-scrypted",
        # "embed_iframe": True,
        "trust_external": False,
        # The panel sizes itself against the viewport, so it has to own the
        # safe-area insets too. Without this HA also pads the panel container
        # and the two disagree, pushing the bottom of the iframe off-screen.
        "handle_safe_area": True,
        "module_url": (
            f"/api/{DOMAIN}/{proxy_entry_id(config_entry.entry_id)}/entrypoint.js"
        ),
    }

    panel_conf = {
        "_panel_custom": custom_panel_config,
        "version": "1.0.0",
        # Every entry shares one panel element, so the element reads which
        # entry's page to show from here rather than from its own source.
        "iframe_url": (
            f"/api/{DOMAIN}/{proxy_entry_id(config_entry.entry_id)}/entrypoint.html"
        ),
    }

    async_register_built_in_panel(
        hass,
        "custom",
        sidebar_title=config_entry.data[CONF_NAME],
        sidebar_icon=config_entry.data[CONF_ICON],
        frontend_url_path=_panel_url_path(config_entry),
        config=panel_conf,
        require_admin=False,
    )

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    return True


def _panel_url_path(config_entry: ConfigEntry) -> str:
    """Return the panel's address; browser history keeps it, so no token."""
    return f"{DOMAIN}_{proxy_entry_id(config_entry.entry_id)}"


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

    hass.data[DOMAIN].pop(config_entry.entry_id)
    if not hass.data[DOMAIN]:
        hass.data.pop(DOMAIN)
    if data and data.manages_resources:
        # Hand the cards to another entry, or remove them if none is left.
        await _async_reconcile_card_resources(hass)
    async_remove_panel(hass, _panel_url_path(config_entry))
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
