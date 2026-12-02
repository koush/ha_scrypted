"""Tests for scrypted fans."""

from tests.conftest import setup_entry

TYPES = ["Camera", "Doorbell", "Fan"]


async def test_fan_discovered_with_speed_and_presets(
    hass, fake_sdk, enable_custom_integrations
):
    """Fan discovered with speed and presets."""
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("fan.attic_fan")
    assert state is not None
    assert state.state == "on"  # speed 2 of 4
    assert state.attributes["percentage"] == 50
    assert state.attributes["preset_modes"] == ["Manual", "Auto"]
    assert state.attributes["preset_mode"] == "Manual"


async def test_fan_commands(hass, fake_sdk, enable_custom_integrations):
    """Fan commands."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": "fan.attic_fan", "percentage": 75},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 3})

    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 0})

    # turn_on restores the last observed non-zero speed
    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 0,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()
    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 2})

    await hass.services.async_call(
        "fan",
        "set_preset_mode",
        {"entity_id": "fan.attic_fan", "preset_mode": "Auto"},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"mode": "Auto"})


async def test_fan_turn_on_with_preset_mode(hass, fake_sdk, enable_custom_integrations):
    """turn_on with a preset_mode argument sets the mode without forcing a speed."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "turn_on",
        {"entity_id": "fan.attic_fan", "preset_mode": "Auto"},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"mode": "Auto"})


async def test_fan_turn_on_with_percentage(hass, fake_sdk, enable_custom_integrations):
    """turn_on with a percentage argument sets the speed directly."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "turn_on",
        {"entity_id": "fan.attic_fan", "percentage": 25},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 1})


async def test_fan_percentage_clamped_when_maxspeed_missing(
    hass, fake_sdk, enable_custom_integrations
):
    """A pushed FanStatus missing maxSpeed (defaults to 1) must not exceed 100%."""
    await setup_entry(hass, device_types=TYPES)

    fake_sdk.systemManager.set_property("fan1", "fan", {"speed": 2})
    await hass.async_block_till_done()

    state = hass.states.get("fan.attic_fan")
    assert state is not None
    assert state.attributes["percentage"] == 100


async def test_fan_turn_on_remembers_speed_from_push_update(
    hass, fake_sdk, enable_custom_integrations
):
    """A push update carrying a non-zero speed is remembered for turn_on."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 3,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 0})

    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 0,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 3})


async def test_stopped_fan_is_off_despite_reporting_a_mode(
    hass, fake_sdk, enable_custom_integrations
):
    """Scrypted always reports a mode, so a mode alone must not mean on."""
    await setup_entry(hass, device_types=TYPES)

    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {"active": False, "speed": 0, "maxSpeed": 4, "mode": "Manual"},
    )
    await hass.async_block_till_done()
    assert hass.states.get("fan.attic_fan").state == "off"

    # Without the active flag, speed decides.
    fake_sdk.systemManager.set_property(
        "fan1", "fan", {"speed": 0, "maxSpeed": 4, "mode": "Auto"}
    )
    await hass.async_block_till_done()
    assert hass.states.get("fan.attic_fan").state == "off"

    # No speed reported: no percentage either.
    fake_sdk.systemManager.set_property(
        "fan1", "fan", {"active": False, "mode": "Auto"}
    )
    await hass.async_block_till_done()
    assert hass.states.get("fan.attic_fan").attributes["percentage"] is None


async def test_fan_without_max_speed_is_on_off(
    hass, fake_sdk, system_state, enable_custom_integrations
):
    """Without maxSpeed, speed is 0 or 1, so any non-zero percentage runs it."""
    system_state["fan1"]["fan"] = {"value": {"speed": 1, "mode": "Manual"}}
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("fan.attic_fan")
    assert state.state == "on"
    assert state.attributes["percentage"] == 100
    assert state.attributes["percentage_step"] == 100
    # Mode is reported but the fan offers no preset modes.
    assert state.attributes.get("preset_mode") is None

    device = fake_sdk.systemManager.getDeviceById("fan1")
    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": "fan.attic_fan", "percentage": 30},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 1})


async def test_three_speed_fan_percentage_round_trips(
    hass, fake_sdk, system_state, enable_custom_integrations
):
    """A percentage read from the fan must map back to the same speed."""
    system_state["fan1"]["fan"] = {
        "value": {"active": True, "speed": 2, "maxSpeed": 3, "mode": "Manual"}
    }
    await setup_entry(hass, device_types=TYPES)
    percentage = hass.states.get("fan.attic_fan").attributes["percentage"]
    assert percentage == 66

    device = fake_sdk.systemManager.getDeviceById("fan1")
    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": "fan.attic_fan", "percentage": percentage},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 2})
