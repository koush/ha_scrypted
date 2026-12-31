"""Tests for the Scrypted sensor platform."""

from __future__ import annotations

from types import SimpleNamespace

from pytest_homeassistant.common import MockConfigEntry

from homeassistant.const import CONF_HOST
from homeassistant.helpers import entity_registry as er

from custom_components.scrypted import ScryptedRuntimeData, sensor
from custom_components.scrypted.const import DOMAIN
from custom_components.scrypted.sensor import SENSORS, ScryptedSensor
from tests.conftest import setup_entry
from tests.const import EXAMPLE_HOST


def test_token_sensor_unique_id():
    """The retired token sensor's ID is still known, so setup can remove it."""
    assert sensor.token_sensor_unique_id("abc") == "abc_token"


async def test_no_token_sensor(hass, fake_sdk):
    """The Scrypted token is not published as an entity."""
    await setup_entry(hass)

    assert not [
        state
        for state in hass.states.async_all("sensor")
        if "token" in state.entity_id or state.state == "token"
    ]


def test_entry_id_sensor_attributes():
    """The entry ID sensor carries the name the Scrypted docs point users to."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: EXAMPLE_HOST})
    entity = sensor.ScryptedEntryIdSensor(entry)
    assert entity.name == f"Scrypted entry ID: {EXAMPLE_HOST}"
    # Lowercase, to match the panel path the NVR builds from it.
    assert entity.native_value == entry.entry_id.lower()
    assert entity.unique_id == f"{entry.entry_id}_entry_id"
    assert entity.extra_state_attributes[CONF_HOST] == EXAMPLE_HOST


async def test_device_sensors_created(hass, fake_sdk):
    """Test case for test_device_sensors_created."""
    await setup_entry(hass)

    temp = hass.states.get("sensor.basement_basement_leak_temperature")
    assert temp is not None
    assert temp.state == "21.5"
    assert temp.attributes["device_class"] == "temperature"

    battery = hass.states.get("sensor.porch_front_door_cam_battery")
    assert battery is not None
    assert battery.state == "80"


async def test_sensor_updates_on_event(hass, fake_sdk):
    """Test case for test_sensor_updates_on_event."""
    await setup_entry(hass)
    fake_sdk.systemManager.set_property("leak1", "temperature", 25.0)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.basement_basement_leak_temperature").state == "25.0"


def test_sensor_native_value_none(fake_sdk):
    """Test case for test_sensor_native_value_none."""
    client = SimpleNamespace(sdk=fake_sdk, connected=True)
    entry = MockConfigEntry(domain=DOMAIN)
    description = next(d for d in SENSORS if d.key == "temperature")
    entry.runtime_data = ScryptedRuntimeData(
        token="token", client=client, hub_device_id="hub"
    )
    entity = ScryptedSensor(client, entry, "leak1", description)
    fake_sdk.systemManager.systemState["leak1"].pop("temperature")
    assert entity.native_value is None


async def test_sensor_units_and_display_precision(hass, fake_sdk, system_state):
    """UV index carries its unit; raw scrypted floats get a display precision."""
    system_state["leak1"]["interfaces"]["value"].append("UltravioletSensor")
    system_state["leak1"]["ultraviolet"] = {"value": 3.2}
    await setup_entry(hass)

    uv = hass.states.get("sensor.basement_basement_leak_uv_index")
    assert uv is not None
    assert uv.attributes["unit_of_measurement"] == "UV index"

    registry = er.async_get(hass)
    precision = {
        entity_id: registry.async_get(entity_id).options["sensor"][
            "suggested_display_precision"
        ]
        for entity_id in (
            "sensor.basement_basement_leak_temperature",
            "sensor.basement_basement_leak_humidity",
            "sensor.porch_front_door_cam_battery",
        )
    }
    assert precision == {
        "sensor.basement_basement_leak_temperature": 1,
        "sensor.basement_basement_leak_humidity": 0,
        "sensor.porch_front_door_cam_battery": 0,
    }
