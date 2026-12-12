"""Tests for scrypted intercom media players."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.scrypted import media_player
from custom_components.scrypted.media_player import _run_probe
from tests.conftest import setup_entry


@pytest.fixture(autouse=True)
def mock_probe():
    """Keep speaker tests from fetching media over the network."""
    with patch.object(media_player, "_run_probe", AsyncMock(return_value="")) as probe:
        yield probe


async def test_intercom_media_player_created(hass, fake_sdk):
    """Intercom media player created."""
    await setup_entry(hass)
    state = hass.states.get("media_player.doorbell_speaker")
    assert state is not None
    assert state.state == "idle"
    # cam1 has no Intercom interface -> no media player
    assert hass.states.get("media_player.porch_front_door_cam_speaker") is None


async def test_play_media_url_starts_intercom(hass, fake_sdk):
    """Play media url starts intercom."""
    await setup_entry(hass)
    device = fake_sdk.systemManager.getDeviceById("bell1")
    intercom = Mock()
    intercom.attach_mock(device.stopIntercom, "stop")
    intercom.attach_mock(device.startIntercom, "start")
    await hass.services.async_call(
        "media_player",
        "play_media",
        {
            "entity_id": "media_player.doorbell_speaker",
            "media_content_type": "music",
            "media_content_id": "http://example/announcement.mp3",
        },
        blocking=True,
    )
    fake_sdk.mediaManager.createFFmpegMediaObject.assert_awaited_once_with(
        {
            "inputArguments": [
                "-analyzeduration",
                "0",
                "-re",
                "-i",
                "http://example/announcement.mp3",
                "-af",
                "arealtime",
            ]
        }
    )
    assert intercom.mock_calls == [
        call.stop(),
        call.start(fake_sdk.mediaManager.createFFmpegMediaObject.return_value),
    ]
    assert hass.states.get("media_player.doorbell_speaker").state == "playing"

    await hass.services.async_call(
        "media_player",
        "media_stop",
        {"entity_id": "media_player.doorbell_speaker"},
        blocking=True,
    )
    assert device.stopIntercom.await_count == 2
    assert hass.states.get("media_player.doorbell_speaker").state == "idle"


async def test_play_media_after_entity_is_readded_on_rename(hass, fake_sdk):
    """A registry rename removes and re-adds the same intercom instance."""
    await setup_entry(hass)
    original_id = "media_player.doorbell_speaker"
    renamed_id = "media_player.front_door_speaker"
    component = hass.data["media_player"]
    entity = component.get_entity(original_id)
    assert entity is not None

    er.async_get(hass).async_update_entity(original_id, new_entity_id=renamed_id)
    await hass.async_block_till_done()

    assert hass.states.get(original_id) is None
    assert component.get_entity(renamed_id) is entity
    await hass.services.async_call(
        "media_player",
        "play_media",
        {
            "entity_id": renamed_id,
            "media_content_type": "music",
            "media_content_id": "http://example.test/announcement.mp3",
        },
        blocking=True,
    )

    device = fake_sdk.systemManager.getDeviceById("bell1")
    device.startIntercom.assert_awaited_once_with(
        fake_sdk.mediaManager.createFFmpegMediaObject.return_value
    )
    assert hass.states.get(renamed_id).state == "playing"


async def test_play_media_resolves_media_source(hass, fake_sdk):
    """Play media resolves media source."""
    await setup_entry(hass)
    resolved = SimpleNamespace(url="/local/tts.mp3", mime_type="audio/mpeg")
    with patch(
        "custom_components.scrypted.media_player.media_source.async_resolve_media",
        AsyncMock(return_value=resolved),
    ):
        await hass.services.async_call(
            "media_player",
            "play_media",
            {
                "entity_id": "media_player.doorbell_speaker",
                "media_content_type": "music",
                "media_content_id": "media-source://tts/cloud?message=hi",
                "announce": True,
            },
            blocking=True,
        )
    arguments = fake_sdk.mediaManager.createFFmpegMediaObject.await_args.args[0][
        "inputArguments"
    ]
    url = arguments[arguments.index("-i") + 1]
    # relative URL is made absolute (and auth-signed) for the scrypted server
    assert "/local/tts.mp3" in url
    assert url.startswith("http")


async def test_play_media_unavailable_device_raises(hass, fake_sdk):
    """Play media unavailable device raises."""
    await setup_entry(hass)
    component = hass.data["media_player"]
    entity = component.get_entity("media_player.doorbell_speaker")
    fake_sdk.systemManager.systemState.pop("bell1")
    with pytest.raises(HomeAssistantError):
        await entity.async_play_media("music", "http://example/x.mp3")
    # stop on missing device is a quiet no-op
    await entity.async_media_stop()


async def test_browse_media_delegates_to_media_source(hass, fake_sdk):
    """Browse media delegates to media source."""
    await setup_entry(hass)
    sentinel = object()
    with patch(
        "custom_components.scrypted.media_player.media_source.async_browse_media",
        AsyncMock(return_value=sentinel),
    ) as browse:
        component = hass.data["media_player"]
        entity = component.get_entity("media_player.doorbell_speaker")
        result = await entity.async_browse_media(None, None)
    assert result is sentinel
    browse.assert_awaited()


@pytest.mark.parametrize(
    ("is_tts", "outputs", "expected"),
    [
        (False, ["42.008345"], 42.008345),
        (False, ["nan"], None),
        (False, ["N/A"], None),
        (True, ["N/A", "out_time_us=4597551\nprogress=end"], 4.597551),
        (True, [FileNotFoundError, "out_time_us=500000\nprogress=end"], 0.5),
        (True, ["0", "out_time_us=999999\nprogress=continue"], None),
        (True, ["", "out_time_us=999999\nprogress=continue\nprogress=end"], None),
        (True, ["", "out_time_us=N/A\nprogress=end"], None),
        (True, ["", ""], None),
    ],
)
async def test_duration_probe_selection(
    mock_probe, monkeypatch, is_tts, outputs, expected
):
    """Use a successful final audio timestamp only on the TTS fallback."""
    url = "https://example.test/announcement.mp3?authSig=test"
    monkeypatch.setenv("SSL_CERT_FILE", "/example/certs.pem")
    mock_probe.side_effect = outputs
    assert await media_player._probe_duration(url, is_tts) == expected
    assert mock_probe.await_count == len(outputs)
    commands = [call.args for call in mock_probe.await_args_list]
    assert [args[0] for args in commands] == ["ffprobe", "ffmpeg"][: len(outputs)]
    for args in commands:
        assert args[args.index("-i") + 1] == url
        assert args[args.index("-protocol_whitelist") + 1] == "http,https,tcp,tls"
        assert args[args.index("-tls_verify") + 1] == "1"
        assert args[args.index("-ca_file") + 1] == "/example/certs.pem"


@pytest.mark.parametrize(
    ("url", "is_tts"),
    [
        ("file:///tmp/audio.mp3", False),
        ("http:///missing-host.mp3", False),
        ("http://[invalid/audio.mp3", False),
        ("https://example.test/radio.m3u8", False),
        ("https://example.test/radio", False),
    ],
)
async def test_unsuitable_media_skips_local_probe(hass, mock_probe, url, is_tts):
    """Leave unsupported URLs and likely live streams alone."""
    await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    assert await entity._get_media_duration(url, is_tts) is None
    mock_probe.assert_not_awaited()


async def test_probe_timeout_includes_fallback(hass, mock_probe, monkeypatch):
    """Apply the same time budget to metadata and fallback decoding."""
    await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    monkeypatch.setattr(media_player, "_PROBE_TIMEOUT", 0.01)
    deadline_reached = asyncio.Event()

    async def probe(executable, *args):
        if executable == "ffprobe":
            return "N/A"
        try:
            await asyncio.Future()
        finally:
            deadline_reached.set()

    mock_probe.side_effect = probe
    assert (
        await entity._get_media_duration("https://example.test/api/tts_proxy/abc", True)
        is None
    )
    assert deadline_reached.is_set()


@pytest.mark.parametrize(("returncode", "expected"), [(0, "42.5"), (1, "")])
async def test_probe_process_result(monkeypatch, returncode, expected):
    """Use output from successful processes and discard errors."""
    process = SimpleNamespace(
        returncode=returncode, communicate=AsyncMock(return_value=(b"42.5\n", None))
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await _run_probe("ffprobe") == expected
    process.communicate.assert_awaited_once()


@pytest.mark.parametrize("exit_race", [False, True])
async def test_cancel_probe_drains_process(monkeypatch, exit_race):
    """Kill an in-flight subprocess and drain its pipes before returning."""
    started = asyncio.Event()
    reaped = asyncio.Event()
    exited = asyncio.Event()

    async def communicate():
        started.set()
        await exited.wait()
        process.returncode = -9
        reaped.set()
        return b"", None

    def kill():
        exited.set()
        if exit_race:
            raise ProcessLookupError

    process = SimpleNamespace(returncode=None, communicate=communicate, kill=kill)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    task = asyncio.create_task(_run_probe("ffmpeg"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reaped.is_set()


async def test_tts_completion_is_estimated_without_stopping_intercom(
    hass, fake_sdk, mock_probe
):
    """Track uncached TTS with an extensionless URL and expose progress."""
    await setup_entry(hass)
    entity_id = "media_player.doorbell_speaker"
    entity = hass.data["media_player"].get_entity(entity_id)
    device = fake_sdk.systemManager.getDeviceById("bell1")
    decode_finished = asyncio.Event()

    async def probe(executable, *args):
        if executable == "ffprobe":
            return "N/A"
        decode_finished.set()
        return "out_time_us=100000\nprogress=end"

    mock_probe.side_effect = probe
    with patch.object(
        media_player.media_source,
        "async_resolve_media",
        AsyncMock(return_value=SimpleNamespace(url="/api/tts_proxy/abc")),
    ):
        await entity.async_play_media("music", "media-source://tts/piper?cache=false")
    assert hass.states.get(entity_id).state == "playing"
    task = entity._completion_task
    async with asyncio.timeout(2):
        await decode_finished.wait()
        state = hass.states.get(entity_id)
        assert state.attributes["media_duration"] == 1
        assert state.attributes["media_position"] == 0
        assert state.attributes["media_position_updated_at"].utcoffset() is not None
        await task
    state = hass.states.get(entity_id)
    assert state.state == "idle"
    assert "media_duration" not in state.attributes
    device.stopIntercom.assert_awaited_once()


@pytest.mark.parametrize("failure", ["prepare", "reset", "manual_stop"])
async def test_failed_replacement_preserves_existing_tracker(
    hass, fake_sdk, mock_probe, failure
):
    """Keep tracking the prior item when an action fails before confirming a stop."""
    await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    device = fake_sdk.systemManager.getDeviceById("bell1")
    mock_probe.return_value = "60"
    await entity.async_play_media("music", "http://example.test/old.mp3")
    tracker = entity._completion_task
    if failure == "prepare":
        fake_sdk.mediaManager.createFFmpegMediaObject.side_effect = RuntimeError("prep")
    else:
        device.stopIntercom.side_effect = RuntimeError("stop")
    with pytest.raises(RuntimeError):
        if failure == "manual_stop":
            await entity.async_media_stop()
        else:
            await entity.async_play_media("music", "http://example.test/new.mp3")
    assert entity._completion_task is tracker
    assert entity.state == "playing"
    device.stopIntercom.side_effect = None
    await entity.async_media_stop()
    await asyncio.wait((tracker,))
    assert tracker.cancelled()
    assert entity.state == "idle"


async def test_failed_start_after_reset_leaves_speaker_idle(hass, fake_sdk, mock_probe):
    """Clear old playback once reset succeeds even if the replacement fails."""
    await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    device = fake_sdk.systemManager.getDeviceById("bell1")
    mock_probe.return_value = "60"
    await entity.async_play_media("music", "http://example.test/old.mp3")
    tracker = entity._completion_task
    device.startIntercom.side_effect = RuntimeError("start")
    with pytest.raises(RuntimeError, match="start"):
        await entity.async_play_media("music", "http://example.test/new.mp3")
    await asyncio.wait((tracker,))
    assert tracker.cancelled()
    assert entity._completion_task is None
    assert entity.state == "idle"


async def test_replacement_and_unload_cancel_probes(hass, mock_probe):
    """Cancel a stale probe on replacement and drain the current one on unload."""
    entry = await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    running = asyncio.Queue()
    cleaned_up = []

    async def probe(*args):
        url = args[-1]
        running.put_nowait(url)
        try:
            await asyncio.Future()
        finally:
            cleaned_up.append(url)

    mock_probe.side_effect = probe
    first_url = "http://example.test/first.mp3"
    second_url = "http://example.test/second.mp3"
    async with asyncio.timeout(2):
        await entity.async_play_media("music", first_url)
        assert await running.get() == first_url
        await entity.async_play_media("music", second_url)
        assert await running.get() == second_url
        assert cleaned_up == [first_url]
        assert entity.state == "playing"
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert cleaned_up == [first_url, second_url]
    assert entity._completion_task is None


@pytest.mark.parametrize("during", ["prepare", "reset", "start", "stop"])
async def test_no_playback_state_updates_after_removal(hass, fake_sdk, during):
    """Allow unload during a request without starting new background work."""
    entry = await setup_entry(hass)
    entity = hass.data["media_player"].get_entity("media_player.doorbell_speaker")
    device = fake_sdk.systemManager.getDeviceById("bell1")
    pending = asyncio.Event()
    finished = asyncio.Event()

    async def rpc(*args):
        pending.set()
        await finished.wait()

    if during == "prepare":
        fake_sdk.mediaManager.createFFmpegMediaObject.side_effect = rpc
    elif during == "start":
        device.startIntercom.side_effect = rpc
    else:
        device.stopIntercom.side_effect = rpc
    request = (
        entity.async_media_stop()
        if during == "stop"
        else entity.async_play_media("music", "http://example.test/announcement.mp3")
    )
    task = asyncio.create_task(request)
    async with asyncio.timeout(2):
        await pending.wait()
        assert await hass.config_entries.async_unload(entry.entry_id)
        unloaded_state = hass.states.get(entity.entity_id)
        finished.set()
        await task
    await entity.async_play_media("music", "http://example.test/announcement.mp3")
    await entity.async_media_stop()
    if during in ("prepare", "reset"):
        device.startIntercom.assert_not_awaited()
    assert entity._completion_task is None
    assert hass.states.get(entity.entity_id) is unloaded_state
