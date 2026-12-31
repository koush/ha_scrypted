"""Tests for the Scrypted integration setup logic."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from scrypted_sdk import ScryptedConnectionError

from homeassistant.components.frontend import DATA_PANELS
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    DOMAIN as LL_DOMAIN,
)
from homeassistant.components.lovelace.resources import (
    ResourceStorageCollection,
    ResourceYAMLCollection,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components import scrypted
from custom_components.scrypted.config_flow import entry_unique_id
from custom_components.scrypted.const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_SCRYPTED_NVR,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
)
from custom_components.scrypted.sensor import token_sensor_unique_id
from tests.conftest import setup_entry
from tests.const import EXAMPLE_HOST


class FakeStorageResources(ResourceStorageCollection):
    """Storage-backed fake resources used in tests."""

    def __init__(self, items: list[dict] | None = None) -> None:
        self._items = list(items or [])
        self.loaded = False
        self.created: list[dict] = []
        self.deleted: list[int] = []

    async def async_load(self):
        self.loaded = True

    def async_items(self):
        return list(self._items)

    async def async_create_item(self, data):
        item_id = len(self._items) + 1
        item = {CONF_ID: item_id, **data}
        self._items.append(item)
        self.created.append(item)
        return item

    async def async_update_item(self, resource_id, updates):
        for item in self._items:
            if item[CONF_ID] == resource_id:
                item.update(updates)
                return item
        raise KeyError(resource_id)

    async def async_delete_item(self, resource_id):
        self._items = [item for item in self._items if item[CONF_ID] != resource_id]
        self.deleted.append(resource_id)


class FakeYAMLResources(ResourceYAMLCollection):
    """YAML-backed fake resources used in tests."""

    def __init__(self, items: list[dict] | None = None) -> None:
        super().__init__(items or [])
        self.deleted: list[int] = []


def test_get_card_resource_definitions():
    """One module, served under the entry's ID, loads the cards."""
    assert scrypted._get_card_resource_definitions("abc") == [
        ("module", "/api/scrypted/abc/nvr-cards.js")
    ]


def test_get_card_resource_definitions_lowercases_entry_id():
    """Regression: entry IDs are uppercase ULIDs; resource URLs are lowercase.

    The NVR card script derives the sidebar panel path from its own URL, and
    the panel is registered lowercased.
    """
    entry = MockConfigEntry(domain=DOMAIN)
    assert entry.entry_id == entry.entry_id.upper()
    assert scrypted._get_card_resource_definitions(entry.entry_id) == [
        ("module", f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js")
    ]


def _card_urls(entry_id: str) -> list[str]:
    return [url for _, url in scrypted._get_card_resource_definitions(entry_id)]


def _card_items(entry_id: str, first_id: int = 1) -> list[dict]:
    return [
        {CONF_ID: first_id + offset, CONF_URL: url, "type": resource_type}
        for offset, (resource_type, url) in enumerate(
            scrypted._get_card_resource_definitions(entry_id)
        )
    ]


def _legacy_items(token: str, first_id: int = 1) -> list[dict]:
    """Return the script and stylesheet as stored before entry-keyed URLs."""
    base = f"/api/scrypted/{token}/endpoint/@scrypted/nvr/assets/web-components"
    return [
        {CONF_ID: first_id, CONF_URL: f"{base}.js", "type": "module"},
        {CONF_ID: first_id + 1, CONF_URL: f"{base}.css", "type": "css"},
    ]


def _urls(resources: FakeStorageResources) -> list[str]:
    return [item[CONF_URL] for item in resources.async_items()]


def _live_entry(
    hass,
    entry_id: str,
    auto_register: bool = True,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> MockConfigEntry:
    """Add an entry that is live, as setup publishes it; its token is <id>-token."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        options={CONF_AUTO_REGISTER_RESOURCES: auto_register},
        state=state,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = scrypted.ScryptedRuntimeData(
        token=f"{entry_id}-token", client=None
    )
    hass.data.setdefault(DOMAIN, {})[entry_id] = entry
    return entry


def _storage(hass, items: list[dict] | None = None) -> FakeStorageResources:
    resources = FakeStorageResources(items)
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    return resources


async def test_reconcile_without_lovelace_is_noop(hass):
    """Nothing to do when Lovelace has no resource collection."""
    _live_entry(hass, "tok")
    await scrypted._async_reconcile_card_resources(hass)


async def test_reconcile_creates_cards_for_a_managing_entry(hass):
    """A managing entry with no copy stored gets one, under its ID."""
    resources = _storage(hass)
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert resources.loaded
    assert _urls(resources) == _card_urls("tok")


async def test_reconcile_keeps_an_existing_copy(hass):
    """A stored copy under a live entry is left alone."""
    resources = _storage(hass, _card_items("tok"))
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert not resources.deleted
    assert _urls(resources) == _card_urls("tok")


async def test_reconcile_lowercases_a_stored_capitalized_entry_url(hass):
    """A copy stored under a capitalized entry ID is moved to the lowercase URL."""
    entry_id = MockConfigEntry(domain=DOMAIN).entry_id
    assert entry_id == entry_id.upper()
    resources = _storage(
        hass,
        [
            {
                CONF_ID: 1,
                CONF_URL: f"/api/scrypted/{entry_id}/nvr-cards.js",
                "type": "module",
                CONF_RESOURCE_TYPE_WS: "module",
            }
        ],
    )
    _live_entry(hass, entry_id)

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert not resources.deleted
    assert _urls(resources) == [f"/api/scrypted/{entry_id.lower()}/nvr-cards.js"]


async def test_reconcile_replaces_an_orphaned_legacy_copy(hass):
    """A token-URL copy nothing serves becomes the module; its stylesheet goes."""
    resources = _storage(hass, _legacy_items("stale-token"))
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert resources.deleted == [2]
    assert resources.async_items() == [
        {
            CONF_ID: 1,
            CONF_URL: _card_urls("tok")[0],
            "type": "module",
            CONF_RESOURCE_TYPE_WS: "module",
        }
    ]


async def test_reconcile_leaves_other_resources_alone(hass):
    """Only the NVR card resources are touched."""
    other = {CONF_ID: 99, CONF_URL: "/local/other-card.js", "type": "module"}
    resources = _storage(hass, [other, *_card_items("old"), *_legacy_items("x", 5)])

    await scrypted._async_reconcile_card_resources(hass)

    assert resources.async_items() == [other]


async def test_reconcile_skips_cards_another_entry_serves(hass):
    """Regression: the cards script must load once, whichever entry serves it.

    It defines its custom elements without checking, so a second copy under
    another entry's URL throws in the browser.
    """
    resources = _storage(hass, _card_items("full"))
    _live_entry(hass, "full")
    _live_entry(hass, "guest")

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert _urls(resources) == _card_urls("full")


async def test_reconcile_after_restart_when_the_stored_owner_starts_last(hass):
    """Regression: a stored copy from before a restart is not duplicated.

    The copy points at an entry that hasn't set up yet. The first entry to
    set up takes it over, and the stored owner keeps that when it follows.
    """
    resources = _storage(hass, _card_items("full"))
    _live_entry(hass, "guest")

    await scrypted._async_reconcile_card_resources(hass)
    assert _urls(resources) == _card_urls("guest")

    _live_entry(hass, "full")
    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert not resources.deleted
    assert _urls(resources) == _card_urls("guest")


async def test_reconcile_moves_a_stale_copy_to_a_live_entry(hass):
    """A copy under an entry nothing serves is moved, keeping its ID."""
    resources = _storage(hass, _card_items("old"))
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.created
    assert not resources.deleted
    assert resources.async_items() == [
        {
            CONF_ID: 1,
            CONF_URL: _card_urls("tok")[0],
            "type": "module",
            CONF_RESOURCE_TYPE_WS: "module",
        }
    ]


async def test_reconcile_removes_duplicates(hass):
    """Copies under several entries, live or not, shrink to one."""
    resources = _storage(
        hass,
        [
            *_card_items("full"),
            *_card_items("guest", 2),
            *_card_items("old", 3),
            *_legacy_items("stale-token", 4),
        ],
    )
    _live_entry(hass, "full")
    _live_entry(hass, "guest")

    await scrypted._async_reconcile_card_resources(hass)

    assert sorted(resources.deleted) == [2, 3, 4, 5]
    assert _urls(resources) == _card_urls("full")


async def test_concurrent_reconcile_creates_the_cards_once(hass):
    """HA sets up a domain's entries concurrently; only one copy results."""
    resources = _storage(hass)
    _live_entry(hass, "full")
    _live_entry(hass, "guest")

    await asyncio.gather(
        scrypted._async_reconcile_card_resources(hass),
        scrypted._async_reconcile_card_resources(hass),
    )

    assert len(resources.created) == 1
    assert _urls(resources) == _card_urls("full")


async def test_reconcile_hands_the_cards_to_another_entry(hass):
    """Unloading the entry that serves the cards moves them, not removes them."""
    resources = _storage(hass, _card_items("full"))
    _live_entry(hass, "guest")  # "full" has unloaded

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.deleted
    assert _urls(resources) == _card_urls("guest")


async def test_reconcile_hands_over_to_an_entry_still_setting_up(hass):
    """Regression: an entry that is published but isn't LOADED counts.

    If one entry sets up while the owner unloads, the cards go to it rather
    than being removed.
    """
    resources = _storage(hass, _card_items("full"))
    _live_entry(hass, "guest", state=ConfigEntryState.SETUP_IN_PROGRESS)

    await scrypted._async_reconcile_card_resources(hass)

    assert _urls(resources) == _card_urls("guest")


async def test_reconcile_removes_cards_nothing_manages(hass):
    """Only an entry that registers resources itself can take them over."""
    resources = _storage(hass, _card_items("full"))
    _live_entry(hass, "guest", auto_register=False)

    await scrypted._async_reconcile_card_resources(hass)

    assert resources.deleted == [1]
    assert not resources.async_items()


async def test_reconcile_keeps_a_manual_copy_under_a_live_entry(hass):
    """A copy the user added for a live entry stays, even unmanaged."""
    resources = _storage(hass, _card_items("guest"))
    _live_entry(hass, "guest", auto_register=False)

    await scrypted._async_reconcile_card_resources(hass)

    assert not resources.deleted
    assert _urls(resources) == _card_urls("guest")


async def test_reconcile_yaml_warns_when_the_cards_are_missing(hass, caplog):
    """YAML resources are read-only; list what to add instead."""
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=FakeYAMLResources())
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert "can't automatically be registered" in caplog.text
    assert _card_urls("tok")[0] in caplog.text


async def test_reconcile_yaml_is_quiet_when_the_cards_are_listed(hass, caplog):
    """No warning when the YAML resources already list the cards."""
    resources = FakeYAMLResources(_card_items("tok"))
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    _live_entry(hass, "tok")

    await scrypted._async_reconcile_card_resources(hass)

    assert "can't automatically be registered" not in caplog.text
    assert not resources.deleted


# ---------------------------------------------------------------------------
# Moving cards off the token URLs
# ---------------------------------------------------------------------------


async def test_migrate_legacy_without_lovelace_is_noop(hass):
    """Nothing to do when Lovelace has no resource collection."""
    entry = _live_entry(hass, "tok", auto_register=False)
    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")


async def test_migrate_legacy_moves_the_entrys_cards(hass, caplog):
    """The script becomes the cards module, the stylesheet goes, the IDs stay."""
    other = {CONF_ID: 99, CONF_URL: "/local/other-card.js", "type": "module"}
    theirs = _legacy_items("other-token", 10)
    resources = _storage(hass, [*_legacy_items("tok-token"), other, *theirs])
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert not resources.created
    assert resources.deleted == [2]
    assert resources.async_items() == [
        {
            CONF_ID: 1,
            CONF_URL: _card_urls("tok")[0],
            "type": "module",
            CONF_RESOURCE_TYPE_WS: "module",
        },
        other,
        *theirs,
    ]
    # Logged without the token.
    assert "tok-token" not in caplog.text


async def test_migrate_legacy_keeps_one_module_from_duplicates(hass):
    """Several copies of the legacy script collapse into one module."""
    resources = _storage(
        hass, [*_legacy_items("tok-token"), *_legacy_items("tok-token", 3)]
    )
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert sorted(resources.deleted) == [2, 3, 4]
    assert _urls(resources) == _card_urls("tok")


async def test_migrate_legacy_moves_a_lone_stylesheet_away(hass):
    """A stylesheet without its script is removed; the module loads it now."""
    resources = _storage(hass, _legacy_items("tok-token")[1:])
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert resources.deleted == [2]
    assert not resources.async_items()


async def test_migrate_legacy_leaves_other_tokens_alone(hass):
    """Only resources holding this entry's token are this entry's to move."""
    items = [*_card_items("tok"), *_legacy_items("other-token", 2)]
    resources = _storage(hass, items)
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert not resources.created
    assert not resources.deleted
    assert resources.async_items() == items


async def test_migrate_legacy_yaml_warns(hass, caplog):
    """YAML resources are read-only: say what to replace, and to rotate the token."""
    resources = FakeYAMLResources(_legacy_items("tok-token"))
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert "no longer used" in caplog.text
    assert _card_urls("tok")[0] in caplog.text
    assert "change that Scrypted user's password" in caplog.text
    assert "tok-token" not in caplog.text


async def test_migrate_legacy_yaml_quiet_without_legacy(hass, caplog):
    """No warning when the YAML resources hold no token URL for this entry."""
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=FakeYAMLResources())
    entry = _live_entry(hass, "tok", auto_register=False)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok-token")

    assert "no longer used" not in caplog.text


# ---------------------------------------------------------------------------
# Retiring the token sensor
# ---------------------------------------------------------------------------


def _register_token_sensor(hass, entry: MockConfigEntry) -> str:
    return (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            DOMAIN,
            token_sensor_unique_id(entry.entry_id),
            config_entry=entry,
        )
        .entity_id
    )


async def test_remove_token_sensor_purges_and_removes(hass):
    """The sensor's history is purged, then its registry entry removed."""
    entry = _live_entry(hass, "tok")
    entity_id = _register_token_sensor(hass, entry)
    calls = []
    hass.services.async_register(
        "recorder", "purge_entities", lambda call: calls.append(call.data)
    )

    await scrypted._async_remove_token_sensor(hass, entry)

    assert calls == [{"entity_id": [entity_id], "keep_days": 0}]
    assert er.async_get(hass).async_get(entity_id) is None


async def test_remove_token_sensor_without_recorder(hass):
    """Without the recorder there is no history, but the sensor still goes."""
    entry = _live_entry(hass, "tok")
    entity_id = _register_token_sensor(hass, entry)

    await scrypted._async_remove_token_sensor(hass, entry)

    assert er.async_get(hass).async_get(entity_id) is None


async def test_remove_token_sensor_when_purge_fails(hass, caplog):
    """A failed purge is logged and the sensor is removed anyway."""
    entry = _live_entry(hass, "tok")
    entity_id = _register_token_sensor(hass, entry)

    def _fail(call):
        raise HomeAssistantError("recorder busy")

    hass.services.async_register("recorder", "purge_entities", _fail)

    await scrypted._async_remove_token_sensor(hass, entry)

    assert "Could not purge the recorded history" in caplog.text
    assert er.async_get(hass).async_get(entity_id) is None


async def test_remove_token_sensor_without_one_is_noop(hass):
    """An entry that never had the sensor needs nothing done."""
    entry = _live_entry(hass, "tok")
    calls = []
    hass.services.async_register(
        "recorder", "purge_entities", lambda call: calls.append(call.data)
    )

    await scrypted._async_remove_token_sensor(hass, entry)

    assert not calls


async def test_async_setup_without_domain_config(hass, mock_scrypted_view):
    """Test case for test_async_setup_without_domain_config."""
    registered = []
    hass.http = SimpleNamespace(register_view=registered.append)
    result = await scrypted.async_setup(hass, {})
    assert result is True
    session_view, proxy_view = registered
    assert isinstance(session_view, scrypted.ScryptedSessionView)
    assert proxy_view == "view"
    # Both views share one session store: the cookie one issues is the one
    # the proxy accepts.
    _, _, sessions = mock_scrypted_view.call_args.args
    assert session_view._sessions is sessions


async def test_async_setup_imports_yaml_config(
    hass, mock_scrypted_view, mock_async_create_notification, mock_flow_async_init
):
    """Test case for test_async_setup_imports_yaml_config."""
    hass.http = SimpleNamespace(register_view=lambda view: None)
    result = await scrypted.async_setup(hass, {DOMAIN: {"host": EXAMPLE_HOST}})
    await hass.async_block_till_done()
    assert result is False
    mock_flow_async_init.assert_awaited()
    assert (
        "Your Scrypted configuration"
        in mock_async_create_notification.notifications["created"][0][1]
    )


async def test_async_setup_entry_registers_resources_and_panel(
    hass,
    mock_reconcile_card_resources,
    mock_register_built_in_panel,
    mock_forward_entry_setups,
    mock_async_reload,
):
    """Test case for test_async_setup_entry_registers_resources_and_panel."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: True,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert result is True
    mock_reconcile_card_resources.assert_awaited()
    mock_forward_entry_setups.assert_awaited()
    assert hass.data[DOMAIN] == {entry.entry_id: entry}
    assert entry.runtime_data.token == "token"
    assert entry.options[CONF_SCRYPTED_NVR] is False
    assert CONF_SCRYPTED_NVR not in entry.data
    assert not mock_async_reload.called


async def test_async_setup_entry_moves_auto_register_flag(
    hass,
    mock_reconcile_card_resources,
    mock_register_built_in_panel,
    mock_forward_entry_setups,
    mock_async_reload,
):
    """Test case for test_async_setup_entry_moves_auto_register_flag."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
            CONF_AUTO_REGISTER_RESOURCES: True,
            CONF_SCRYPTED_NVR: True,
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is False
    mock_async_reload.assert_called_once_with(entry.entry_id)
    assert CONF_AUTO_REGISTER_RESOURCES not in entry.data
    assert CONF_SCRYPTED_NVR not in entry.data
    assert entry.options[CONF_AUTO_REGISTER_RESOURCES] is True
    assert entry.options[CONF_SCRYPTED_NVR] is True


async def test_async_setup_entry_without_data_triggers_reauth(
    hass, mock_flow_async_init
):
    """Test case for test_async_setup_entry_without_data_triggers_reauth."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert result is False
    assert mock_flow_async_init.await_count == 1
    assert mock_flow_async_init.call_args.kwargs["context"]["source"] == SOURCE_REAUTH
    assert (
        mock_flow_async_init.call_args.kwargs["context"]["entry_id"] == entry.entry_id
    )


async def test_update_listener_moves_option_keys(hass, mock_async_reload):
    """Test case for test_update_listener_moves_option_keys."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
            CONF_AUTO_REGISTER_RESOURCES: True,
            CONF_SCRYPTED_NVR: True,
        },
        options={},
    )
    entry.add_to_hass(hass)
    await scrypted._async_update_listener(hass, entry)
    assert CONF_AUTO_REGISTER_RESOURCES not in entry.data
    assert CONF_SCRYPTED_NVR not in entry.data
    assert entry.options[CONF_AUTO_REGISTER_RESOURCES] is True
    assert entry.options[CONF_SCRYPTED_NVR] is True
    mock_async_reload.assert_called_once_with(entry.entry_id)


async def test_ensure_entry_options_no_changes(hass, mock_async_update_entry):
    """Test case for test_ensure_entry_options_no_changes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    changed = await scrypted._async_ensure_entry_options(hass, entry)
    assert changed is False
    mock_async_update_entry.assert_not_called()


async def test_ensure_entry_options_adds_defaults(hass, mock_async_update_entry):
    """Test case for test_ensure_entry_options_adds_defaults."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={},
    )
    entry.add_to_hass(hass)
    changed = await scrypted._async_ensure_entry_options(hass, entry)
    assert changed is True
    mock_async_update_entry.assert_called_once()
    assert (
        mock_async_update_entry.call_args.kwargs["options"][
            CONF_AUTO_REGISTER_RESOURCES
        ]
        is True
    )


async def test_async_setup_entry_handles_missing_token(
    hass, mock_flow_async_init, mock_retrieve_token_none
):
    """Test case for test_async_setup_entry_handles_missing_token."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert result is False
    assert mock_flow_async_init.call_args.kwargs["context"]["source"] == SOURCE_REAUTH


@pytest.mark.parametrize("status", [401, 403])
async def test_async_setup_entry_auth_error_triggers_reauth(
    hass, mock_flow_async_init, patch_retrieve_token, status
):
    """Test case for test_async_setup_entry_auth_error_triggers_reauth."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    async def _raise(*args, **kwargs):
        raise ClientResponseError(MagicMock(), (), status=status)

    with patch_retrieve_token(_raise):
        result = await scrypted.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert result is False
    assert mock_flow_async_init.call_args.kwargs["context"]["source"] == SOURCE_REAUTH


async def test_async_setup_entry_client_connector_error(
    hass, mock_retrieve_token_client_error
):
    """Test case for test_async_setup_entry_client_connector_error."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryNotReady):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_setup_entry_other_exception_propagates(
    hass, mock_retrieve_token_runtime_error
):
    """Test case for test_async_setup_entry_other_exception_propagates."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(RuntimeError):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_unload_entry(
    hass, mock_reconcile_card_resources, mock_remove_panel
):
    """Test case for test_async_unload_entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    entry.runtime_data = scrypted.ScryptedRuntimeData(
        token="token", client=None, manages_resources=True
    )
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    mock_reconcile_card_resources.assert_awaited_once_with(hass)
    assert mock_remove_panel.removed_panels == [f"{DOMAIN}_{entry.entry_id.lower()}"]
    assert DOMAIN not in hass.data


async def test_async_unload_entry_leaves_resources_it_does_not_manage(
    hass, mock_reconcile_card_resources, mock_remove_panel
):
    """An entry that didn't manage the cards doesn't touch them on unload."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    entry.runtime_data = scrypted.ScryptedRuntimeData(token="token", client=None)
    assert await scrypted.async_unload_entry(hass, entry)
    mock_reconcile_card_resources.assert_not_awaited()


async def test_async_unload_entry_after_auto_register_turned_off(
    hass, mock_remove_panel
):
    """Turning auto-register off removes the cards the entry added.

    The reload that applies the option unloads with the new options already
    in place, so unload goes by what the entry did at setup.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, options={CONF_AUTO_REGISTER_RESOURCES: False}
    )
    resources = _storage(hass, _card_items(entry.entry_id))
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    entry.runtime_data = scrypted.ScryptedRuntimeData(
        token="token", client=None, manages_resources=True
    )

    assert await scrypted.async_unload_entry(hass, entry)

    assert not resources.async_items()


async def test_panel_registered_by_entry(
    hass, mock_register_built_in_panel, mock_forward_entry_setups
):
    """The panel's address, kept in browser history, names the entry, not the token."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    kwargs = mock_register_built_in_panel.captured_kwargs
    assert kwargs["frontend_url_path"] == f"{DOMAIN}_{entry.entry_id.lower()}"
    config = kwargs["config"]
    assert config["_panel_custom"]["module_url"] == (
        f"/api/{DOMAIN}/{entry.entry_id.lower()}/entrypoint.js"
    )
    assert "token" not in str(kwargs)


async def test_panel_unregistered_by_entry(
    hass, mock_reconcile_card_resources, mock_remove_panel
):
    """The panel is unregistered under the same entry-based URL path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    assert mock_remove_panel.removed_panels == [f"{DOMAIN}_{entry.entry_id.lower()}"]


async def test_panel_reload_uses_consistent_url_path(hass, mock_panel_lifecycle):
    """Test that panel can be reloaded without 'Overwriting panel' errors.

    This verifies that both registration and unregistration use the same
    entry-based URL path, allowing clean reloads.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    panel = f"{DOMAIN}_{entry.entry_id.lower()}"

    # First setup
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    assert panel in mock_panel_lifecycle["registered"]

    # Unload
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    assert panel not in mock_panel_lifecycle["registered"]

    # Second setup (simulating reload) - should not raise ValueError
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    assert panel in mock_panel_lifecycle["registered"]


async def test_setup_entry_creates_client_and_unloads(hass):
    """Entities enabled: client connects on setup and disconnects on unload."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "1.2.3.4",
            "username": "u",
            "password": "p",
            "name": "Scrypted",
            "icon": "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = entry.runtime_data.client
    assert client is not None
    assert client.connected

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert client.connected is False


async def test_setup_entry_entities_disabled(hass):
    """Entities disabled: no client, panel-only setup still succeeds."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "1.2.3.4",
            "username": "u",
            "password": "p",
            "name": "Scrypted",
            "icon": "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.client is None


async def test_setup_entry_auth_error_starts_reauth(hass):
    """HTTP 401 from token retrieval starts the reauth flow."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "example", CONF_USERNAME: "u"},
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    async def _raise(data, session):
        raise ClientResponseError(request_info=MagicMock(), history=(), status=401)

    flow_init = AsyncMock()
    with (
        patch.object(scrypted, "retrieve_token", _raise),
        patch.object(hass.config_entries.flow, "async_init", flow_init),
    ):
        result = await scrypted.async_setup_entry(hass, entry)
        await hass.async_block_till_done()
        assert result is False
        flow_init.assert_awaited()


async def test_setup_entry_not_ready_on_engineio_failure(hass):
    """engine.io connect failure raises ConfigEntryNotReady (setup retry)."""

    async def _fail(self):
        raise ScryptedConnectionError("nope")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_USERNAME: "u",
            CONF_NAME: "Scrypted",
            CONF_ICON: "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with patch.object(scrypted.ScryptedClient, "async_connect", _fail):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload_entry_fails_when_platforms_fail(hass):
    """Unload aborts when platform unload fails."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example"})
    entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        AsyncMock(return_value=False),
    ):
        assert await scrypted.async_unload_entry(hass, entry) is False


async def test_remove_config_entry_device(hass, fake_sdk):
    """Devices are only removable once scrypted stops exposing them."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    cam = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    bell = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_bell1"), entry.entry_id
    )
    assert hub and cam and bell

    # hub and still-exposed devices are not removable
    assert not await scrypted.async_remove_config_entry_device(hass, entry, hub)
    assert not await scrypted.async_remove_config_entry_device(hass, entry, cam)

    # device gone from scrypted -> removable
    fake_sdk.systemManager.systemState.pop("cam1")
    assert await scrypted.async_remove_config_entry_device(hass, entry, cam)

    # device still in scrypted but type no longer in the allowlist -> removable
    fake_sdk.systemManager.systemState["bell1"]["type"]["value"] = "Vacuum"
    assert await scrypted.async_remove_config_entry_device(hass, entry, bell)


async def test_remove_config_entry_device_entities_disabled(hass, fake_sdk):
    """With entities disabled, any leftover device is removable."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "x"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(client=None)
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={
            ("other_domain", "irrelevant"),
            (DOMAIN, "other_entry_device"),
            (DOMAIN, f"{entry.entry_id}_ghost"),
        },
    )
    assert await scrypted.async_remove_config_entry_device(hass, entry, device_entry)


async def test_reload_prunes_devices_the_options_now_hide(hass, fake_sdk):
    """Narrowing the options removes devices scrypted still reports."""
    entry = await setup_entry(hass)  # Camera, Doorbell, Sensor
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    leak_identifier = (DOMAIN, f"{entry.entry_id}_leak1")
    leak = device_registry.async_get_device_by_identifier(
        leak_identifier, entry.entry_id
    )
    assert leak
    leak_entity_ids = [
        e.entity_id for e in er.async_entries_for_device(entity_registry, leak.id)
    ]
    assert leak_entity_ids

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "device_types": ["Camera", "Doorbell"]}
    )
    await hass.async_block_till_done()

    assert (
        device_registry.async_get_device_by_identifier(leak_identifier, entry.entry_id)
        is None
    )
    assert not [e for e in leak_entity_ids if entity_registry.async_get(e)]
    # still-exposed devices and the hub survive
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )


async def test_reload_keeps_devices_scrypted_no_longer_reports(hass, fake_sdk):
    """A device scrypted forgot is left for manual removal, not pruned."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    ghost = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={
            ("other_domain", "irrelevant"),
            (DOMAIN, "other_entry_device"),
            (DOMAIN, f"{entry.entry_id}_ghost"),
        },
    )

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get(ghost.id) is not None


async def test_failed_connect_does_not_publish_token(hass, mock_forward_entry_setups):
    """A setup that cannot connect leaves no token mapping behind."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            scrypted.ScryptedClient,
            "async_connect",
            AsyncMock(side_effect=ScryptedConnectionError("nope")),
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await scrypted.async_setup_entry(hass, entry)

    # The proxy view resolves entries through hass.data; a token left there
    # would keep serving an entry that never loaded.
    assert not hass.data.get(DOMAIN)


async def test_panel_opts_out_of_automatic_safe_area_padding(
    hass, mock_register_built_in_panel, mock_forward_entry_setups
):
    """The panel handles safe-area insets itself, so HA must not also pad it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_setup_entry(hass, entry)

    # entrypoint.js sizes :host against the viewport and subtracts the insets
    # itself. If HA also padded the container the two boxes would disagree and
    # the bottom of the iframe would land off-screen on a device with a home
    # indicator.
    panel_custom = mock_register_built_in_panel.captured_kwargs["config"][
        "_panel_custom"
    ]
    assert panel_custom["handle_safe_area"] is True


async def test_panel_config_names_its_own_entry(
    hass, mock_register_built_in_panel, mock_forward_entry_setups
):
    """Each panel's config carries its entry's page, not a shared one."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_setup_entry(hass, entry)

    # All entries share the ha-panel-scrypted element, which reads this to
    # decide which entry's Scrypted page to show.
    config = mock_register_built_in_panel.captured_kwargs["config"]
    assert config["iframe_url"] == (
        f"/api/{DOMAIN}/{entry.entry_id.lower()}/entrypoint.html"
    )


def _user_entry(username: str) -> MockConfigEntry:
    """Create an entry for one Scrypted user on the shared test server."""
    data = {
        CONF_HOST: "1.2.3.4",
        CONF_USERNAME: username,
        CONF_PASSWORD: "p",
        CONF_NAME: f"Scrypted {username}",
        CONF_ICON: "mdi:memory",
    }
    return MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            CONF_DEVICE_TYPES: DEFAULT_DEVICE_TYPES,
        },
        unique_id=entry_unique_id(data),
        minor_version=3,
    )


async def test_two_users_on_one_server_keep_separate_panels(
    hass, fake_sdk, patch_retrieve_token
):
    """Regression for #20: one server added once per Scrypted user."""

    async def _token_per_user(data, session):
        return f"token_{data[CONF_USERNAME]}"

    full = _user_entry("full")
    restricted = _user_entry("restricted")
    with patch_retrieve_token(_token_per_user):
        for entry in (full, restricted):
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Each entry proxies with its own user's token.
        assert full.runtime_data.token == "token_full"
        assert restricted.runtime_data.token == "token_restricted"

        # Each user's entry ID sensor reports its own entry, for linking
        # the companion app.
        registry = er.async_get(hass)
        for entry in (full, restricted):
            entry_id_sensor = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_entry_id"
            )
            state = hass.states.get(entry_id_sensor).state
            assert state == entry.entry_id.lower()
            assert f"{DOMAIN}_{state}" in hass.data[DATA_PANELS]

        panels = hass.data[DATA_PANELS]
        for entry in (full, restricted):
            panel = panels[f"{DOMAIN}_{entry.entry_id.lower()}"]
            assert panel.config["iframe_url"] == (
                f"/api/{DOMAIN}/{entry.entry_id.lower()}/entrypoint.html"
            )

        # Disabling the restricted entry (e.g. outside guest mode) leaves the
        # full one alone, and enabling it again restores its panel.
        assert await hass.config_entries.async_unload(restricted.entry_id)
        assert f"{DOMAIN}_{restricted.entry_id.lower()}" not in panels
        assert f"{DOMAIN}_{full.entry_id.lower()}" in panels
        assert full.state is ConfigEntryState.LOADED
        assert hass.data[DOMAIN] == {full.entry_id: full}

        assert await hass.config_entries.async_setup(restricted.entry_id)
        await hass.async_block_till_done()
        assert restricted.state is ConfigEntryState.LOADED
        assert f"{DOMAIN}_{restricted.entry_id.lower()}" in panels
        assert full.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("minor_version", "old_unique_id"),
    [(1, "1_2_3_4"), (2, "1_2_3_4_ha_full")],
    ids=["host_only", "slugified_host_and_user"],
)
async def test_migration_rekeys_by_host_and_user(hass, minor_version, old_unique_id):
    """Earlier unique_ids are recomputed from the host and username."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "1.2.3.4", CONF_USERNAME: "ha-full"},
        unique_id=old_unique_id,
        minor_version=minor_version,
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_migrate_entry(hass, entry)
    assert entry.unique_id == "1.2.3.4/ha-full"
    assert entry.minor_version == 3


async def test_migration_gives_the_token_sensor_an_entry_specific_id(hass):
    """The token sensor's host unique_id moves to one per entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "1.2.3.4", CONF_USERNAME: "full"},
        unique_id="1_2_3_4_full",
        minor_version=2,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    token = registry.async_get_or_create(
        "sensor", DOMAIN, "1.2.3.4", config_entry=entry
    )
    camera = registry.async_get_or_create(
        "camera", DOMAIN, "1.2.3.4", config_entry=entry
    )

    assert await scrypted.async_migrate_entry(hass, entry)

    migrated = registry.async_get(token.entity_id)
    assert migrated.unique_id == token_sensor_unique_id(entry.entry_id)
    # Same entity_id, so dashboards and cards using it keep working.
    assert migrated.entity_id == token.entity_id
    # Only the token sensor moves.
    assert registry.async_get(camera.entity_id).unique_id == "1.2.3.4"


async def test_migration_keeps_legacy_entries_without_credentials(hass):
    """Entries from before credentials were stored keep their unique_id."""
    with_host = MockConfigEntry(
        domain=DOMAIN, options={CONF_HOST: "1.2.3.4"}, unique_id="1_2_3_4"
    )
    without_host = MockConfigEntry(domain=DOMAIN, unique_id="legacy")
    for entry in (with_host, without_host):
        entry.add_to_hass(hass)
        assert await scrypted.async_migrate_entry(hass, entry)
        assert entry.minor_version == 3

    assert with_host.unique_id == "1_2_3_4"
    assert without_host.unique_id == "legacy"


async def test_migration_rejects_a_newer_version(hass):
    """An entry from a newer major version cannot be read."""
    entry = MockConfigEntry(domain=DOMAIN, version=2)
    entry.add_to_hass(hass)

    assert not await scrypted.async_migrate_entry(hass, entry)


async def test_setup_scrubs_the_token_from_sensor_and_cards(hass, fake_sdk):
    """Upgrading removes the token sensor and moves cards off the token URLs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "p",
            CONF_NAME: "Scrypted",
            CONF_ICON: "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            CONF_DEVICE_TYPES: DEFAULT_DEVICE_TYPES,
        },
        minor_version=3,
    )
    entry.add_to_hass(hass)
    entity_id = _register_token_sensor(hass, entry)
    # Lovelace is a dependency; set it up first so its data isn't replaced.
    assert await async_setup_component(hass, LL_DOMAIN, {})
    resources = _storage(hass, _legacy_items("token"))

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(entity_id) is None
    assert _urls(resources) == _card_urls(entry.entry_id)
