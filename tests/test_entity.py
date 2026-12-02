"""Tests for discovery helpers."""

from dataclasses import dataclass
import importlib
import importlib.util
import pkgutil
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.climate import ClimateEntity
from homeassistant.const import CONF_HOST, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import EntityDescription

from custom_components import scrypted
from custom_components.scrypted import ScryptedRuntimeData
from custom_components.scrypted.const import (
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
    SIGNAL_NEW_DEVICE,
)
from custom_components.scrypted.entity import (
    ScryptedDeviceEntity,
    ScryptedEntityDescriptionMixin,
    async_setup_scrypted_platform,
    device_matches,
)
from tests.conftest import setup_entry, state


@dataclass(frozen=True, kw_only=True)
class MotionDescription(ScryptedEntityDescriptionMixin, EntityDescription):
    """Minimal description for exercising the base entity."""


MOTION_DESCRIPTION = MotionDescription(
    key="motion", interface="MotionSensor", state_property="motionDetected"
)


def make_client(fake_sdk, device_types=None, excluded_plugins=None):
    """Build a minimal client stand-in exposing the fake SDK and options."""
    options = {}
    if device_types is not None:
        options["device_types"] = device_types
    if excluded_plugins is not None:
        options["excluded_plugins"] = excluded_plugins
    return SimpleNamespace(sdk=fake_sdk, entry=SimpleNamespace(options=options))


def test_device_matches_interface(fake_sdk):
    """Device matches interface."""
    client = make_client(fake_sdk)
    assert device_matches(client, "cam1", "MotionSensor")
    assert not device_matches(client, "cam1", "FloodSensor")


def test_device_matches_without_sdk(fake_sdk):
    """Device matches is False when the client has no SDK connection."""
    client = make_client(fake_sdk)
    client.sdk = None
    assert device_matches(client, "cam1", "VideoCamera") is False


def test_device_matches_missing_device(fake_sdk):
    """Device matches missing device."""
    assert not device_matches(make_client(fake_sdk), "nope", "MotionSensor")


def test_default_allowlist_is_cameras_and_doorbells(fake_sdk):
    """Default allowlist is cameras and doorbells."""
    client = make_client(fake_sdk)
    # leak1 is type Sensor: excluded by default, included when selected
    assert not device_matches(client, "leak1", "FloodSensor")
    assert device_matches(
        make_client(fake_sdk, ["Camera", "Doorbell", "Sensor"]), "leak1", "FloodSensor"
    )
    # plugin1 is type API (plumbing, never offered in the selector)
    assert not device_matches(client, "plugin1", "Online")


def add_smart_sensor(fake_sdk):
    """Add an object detection plugin Smart Motion Sensor (type Sensor)."""
    fake_sdk.systemManager.systemState["smart1"] = state(
        name="Front Smart Motion Sensor",
        type="Sensor",
        info={},
        pluginId="@scrypted/objectdetector",
        interfaces=["Camera", "MotionSensor", "Settings", "Readme"],
        motionDetected=False,
    )


def test_smart_sensors_bypass_the_type_allowlist(fake_sdk):
    """Smart sensors exist only in scrypted, so they are exposed whatever types are selected."""
    add_smart_sensor(fake_sdk)
    assert device_matches(make_client(fake_sdk), "smart1", "MotionSensor")
    assert device_matches(make_client(fake_sdk, []), "smart1", "MotionSensor")


def test_object_detector_plumbing_stays_hidden(fake_sdk):
    """The plugin's own Internal devices (frame generators etc.) are not smart sensors."""
    fake_sdk.systemManager.systemState["ffmpeg1"] = state(
        name="FFmpeg Frame Generator",
        type="Internal",
        info={},
        pluginId="@scrypted/objectdetector",
        interfaces=["VideoFrameGenerator"],
    )
    assert not device_matches(make_client(fake_sdk), "ffmpeg1", "VideoFrameGenerator")


async def test_smart_motion_sensor_gets_a_motion_entity(
    hass, fake_sdk, enable_custom_integrations
):
    """With default options a Smart Motion Sensor becomes a motion binary sensor."""
    add_smart_sensor(fake_sdk)
    await setup_entry(hass, device_types=DEFAULT_DEVICE_TYPES)
    state_ = hass.states.get("binary_sensor.front_smart_motion_sensor_motion")
    assert state_ is not None
    assert state_.state == "off"


def test_excluded_plugins_hide_their_devices(fake_sdk):
    """An excluded plugin's devices are hidden even when their type is selected."""
    for device_id, plugin_id in (
        ("ring1", "@scrypted/ring"),
        ("unifi1", "@scrypted/unifi-protect"),
    ):
        fake_sdk.systemManager.systemState[device_id] = state(
            name=device_id,
            type="Sensor",
            info={},
            pluginId=plugin_id,
            interfaces=["FloodSensor"],
            flooded=False,
        )
    client = make_client(
        fake_sdk,
        device_types=["Camera", "Doorbell", "Sensor"],
        excluded_plugins=["@scrypted/ring"],
    )
    assert not device_matches(client, "ring1", "FloodSensor")
    assert device_matches(client, "unifi1", "FloodSensor")


def test_excluding_object_detector_opts_out_of_smart_sensors(fake_sdk):
    """Plugin exclusion wins over the smart sensor exception."""
    add_smart_sensor(fake_sdk)
    client = make_client(fake_sdk, excluded_plugins=["@scrypted/objectdetector"])
    assert not device_matches(client, "smart1", "MotionSensor")


def test_entity_handles_missing_device_and_values(fake_sdk):
    """Entities degrade gracefully when state or devices disappear."""
    client = SimpleNamespace(sdk=fake_sdk, connected=True)
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = ScryptedRuntimeData(
        token="token", client=client, hub_device_id="hub"
    )
    entity = ScryptedDeviceEntity(client, entry, "cam1", MOTION_DESCRIPTION)

    # missing property value -> unknown
    fake_sdk.systemManager.systemState["cam1"].pop("motionDetected")
    assert entity.raw_value is None

    # device reports offline via the Online interface -> unavailable
    fake_sdk.systemManager.set_property("cam1", "online", False)
    assert entity.available is False
    fake_sdk.systemManager.set_property("cam1", "online", True)
    assert entity.available is True

    # device disappears -> no value, unavailable
    fake_sdk.systemManager.systemState.pop("cam1")
    assert entity.raw_value is None
    assert entity.available is False

    # client disconnected -> unavailable
    client.connected = False
    assert entity.available is False

    # no sdk -> no device
    client.sdk = None
    assert entity.device is None


async def test_ha_imported_devices_are_excluded(
    hass, fake_sdk, enable_custom_integrations
):
    """Devices provided by @scrypted/homeassistant never round-trip into HA."""
    await setup_entry(hass)
    # haimport1 has VideoCamera + allowlisted type, but must produce nothing
    assert not [
        s for s in hass.states.async_all() if "imported_ha_light" in s.entity_id
    ]


async def test_setup_scrypted_platform_dedups_and_discovers_new(
    hass, fake_sdk, enable_custom_integrations
):
    """Setup scrypted platform dedups and discovers new."""
    entry = await setup_entry(hass)
    added: list = []
    calls: list[str] = []

    class FakeEntity:
        def __init__(self, uid):
            self._attr_unique_id = uid

        @property
        def unique_id(self):
            return self._attr_unique_id

    async def discover(device_id):  # async discover_fn is supported
        calls.append(device_id)
        return [FakeEntity("same-uid")]

    await async_setup_scrypted_platform(hass, entry, added.extend, discover)
    assert calls  # swept existing devices
    assert len(added) == 1  # duplicates suppressed across devices

    async_dispatcher_send(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), "cam1")
    await hass.async_block_till_done()
    assert len(added) == 1  # same uid still suppressed


async def test_setup_scrypted_platform_no_client(hass, enable_custom_integrations):
    """Setup scrypted platform no client."""
    entry = SimpleNamespace(runtime_data=SimpleNamespace(client=None))
    await async_setup_scrypted_platform(hass, entry, lambda _: None, lambda d: [])
    # no exception is the assertion


async def test_device_command_wraps_errors(hass, fake_sdk, enable_custom_integrations):
    """Device command wraps errors."""
    entry = await setup_entry(hass)
    client = entry.runtime_data.client
    entity = ScryptedDeviceEntity(client, entry, "cam1", MOTION_DESCRIPTION)
    entity.entity_id = "camera.test"
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.side_effect = RuntimeError(
        "boom"
    )
    with pytest.raises(HomeAssistantError, match="takePicture"):
        await entity._async_device_command("takePicture")

    client.sdk = None  # device gone -> HomeAssistantError, not AttributeError
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await entity._async_device_command("takePicture")
    client.sdk = fake_sdk

    # a HomeAssistantError raised by the device method itself propagates
    # unwrapped, rather than being re-wrapped with a duplicated message.
    fake_sdk.systemManager.getDeviceById(
        "cam1"
    ).takePicture.side_effect = HomeAssistantError("already user-friendly")
    with pytest.raises(HomeAssistantError, match="already user-friendly"):
        await entity._async_device_command("takePicture")


async def test_new_device_while_disconnected_does_not_raise(
    hass, fake_sdk, enable_custom_integrations
):
    """A new-device signal arriving after the SDK dropped is ignored quietly."""
    entry = await setup_entry(
        hass,
        device_types=[
            "Camera",
            "Doorbell",
            "Sensor",
            "Thermostat",
            "Vacuum",
            "Fan",
            "Light",
            "Garage",
            "Lock",
            "Switch",
            "Outlet",
        ],
    )
    before = len(hass.states.async_all())

    # Every platform's discovery runs on this signal; none may touch the
    # dropped SDK.
    entry.runtime_data.client.sdk = None
    async_dispatcher_send(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), "thermo1")
    await hass.async_block_till_done()

    assert len(hass.states.async_all()) == before


async def test_remove_device_without_runtime_data(hass, fake_sdk):
    """Device removal works while the entry is not loaded."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example"})
    entry.add_to_hass(hass)
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_ghost")},
    )
    # Entry never set up, so HA never assigned runtime_data.
    assert not hasattr(entry, "runtime_data")
    assert await scrypted.async_remove_config_entry_device(hass, entry, device_entry)


async def test_device_entities_are_grouped_under_the_hub(
    hass, fake_sdk, enable_custom_integrations
):
    """Each scrypted device links to the hub device representing the server."""
    entry = await setup_entry(hass)
    registry = dr.async_get(hass)

    hub = registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    cam = registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )

    assert hub is not None and cam is not None
    assert entry.runtime_data.hub_device_id == hub.id
    assert cam.via_device_id == hub.id


async def test_setup_does_not_use_deprecated_via_device(
    hass, fake_sdk, enable_custom_integrations, caplog
):
    """Regression for #63: link devices by registry id, not identifier tuple."""
    await setup_entry(hass)

    assert "deprecated `via_device`" not in caplog.text


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (
            {"serialNumber": 123456},
            {"serial_number": "123456"},
        ),
        (
            # JSON numbers can decode as floats; keep whole numbers integral.
            {"serialNumber": 123456.0},
            {"serial_number": "123456"},
        ),
        (
            {"manufacturer": 42, "model": 3220, "version": 2},
            {"manufacturer": "42", "model": "3220", "sw_version": "2"},
        ),
        (
            {"firmware": 1.5},
            {"sw_version": "1.5"},
        ),
        (
            {"serialNumber": True},
            {"serial_number": None},
        ),
    ],
)
async def test_numeric_info_is_registered_as_text(
    hass, system_state, enable_custom_integrations, info, expected
):
    """Regression for #73: the registry rejects non-string info from 2026.12."""
    cam_info = system_state["cam1"]["info"]["value"]
    for key in ("manufacturer", "model", "version", "firmware", "serialNumber"):
        cam_info.pop(key, None)
    cam_info.update(info)
    entry = await setup_entry(hass)

    cam = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )

    assert cam is not None
    for attr, value in expected.items():
        assert getattr(cam, attr) == value


DEPRECATED_MEMBER_LOG = "provides the deprecated"


def _integration_modules() -> list[str]:
    """Names of every module in the integration, across all platforms."""
    return sorted(
        f"{scrypted.__name__}.{module_info.name}"
        for module_info in pkgutil.iter_modules(scrypted.__path__)
    )


def test_deprecated_member_check_detects_old_attributes(caplog):
    """The check below relies on HA logging deprecated members per class."""
    type(
        "OldClimate",
        (ClimateEntity,),
        {"_attr_temperature_unit": UnitOfTemperature.CELSIUS},
    )

    assert DEPRECATED_MEMBER_LOG in caplog.text


@pytest.mark.parametrize("module_name", _integration_modules())
def test_entity_classes_use_current_attributes(module_name, caplog):
    """Regression for #85: no platform provides members HA has deprecated."""
    # HA checks each entity class once, when it is defined, and migrates it
    # in place, so subclassing the imported class would hide the problem.
    # Run the module again into a fresh, unregistered module instead.
    # Import it normally first so its dependencies are loaded, then let the
    # fresh copy stand in for it while it runs (dataclasses look it up).
    importlib.import_module(module_name)
    spec = importlib.util.find_spec(module_name)
    assert spec is not None
    assert spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {module_name: fresh}):
        spec.loader.exec_module(fresh)

    assert DEPRECATED_MEMBER_LOG not in caplog.text
