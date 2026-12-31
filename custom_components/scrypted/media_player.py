"""Media player entities for Scrypted intercom-capable devices.

Camera entities are snapshot-only (live view happens in the Scrypted NVR
cards), so two-way audio is exposed the HA-native way instead: each scrypted
Intercom device becomes a speaker media_player that plays URLs/TTS through the
camera or doorbell speaker.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import math
import os
from typing import Any
from urllib.parse import urlsplit

from scrypted_sdk import ScryptedInterface

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .entity import ScryptedDeviceEntity, async_setup_scrypted_platform, device_matches
from .hub import ScryptedClient

_LOGGER = logging.getLogger(__name__)

SPEAKER_DESCRIPTION = EntityDescription(key="speaker", name="Speaker")
_PROBE_SLOTS: HassKey[asyncio.Semaphore] = HassKey("scrypted_intercom_probe_slots")
_PROBE_TIMEOUT = 10
_COMPLETION_MARGIN = 0.25
_AUDIO_EXTENSIONS = (".aac", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav")
_PROBE_INPUT_OPTIONS = (
    "-protocol_whitelist",
    "http,https,tcp,tls",
    "-format_whitelist",
    "aac,flac,mov,mp3,ogg,wav",
)


async def _run_probe(*args: str) -> str:
    """Capture probe output and reap the process on cancellation or timeout."""
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    # Keep draining the pipe after killing the process so its transport can close.
    output = asyncio.create_task(process.communicate())
    try:
        stdout, _ = await asyncio.shield(output)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await asyncio.shield(output)

    return stdout.decode(errors="replace").strip() if process.returncode == 0 else ""


def _parse_duration(value: str, divisor: int = 1) -> float | None:
    """Parse a positive, finite duration in seconds."""
    try:
        duration = float(value) / divisor
    except ValueError:
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


async def _probe_duration(url: str, decode_tts: bool) -> float | None:
    """Read metadata and, for generated TTS, fall back to decoding audio."""
    input_options = _PROBE_INPUT_OPTIONS
    if url.lower().startswith("https://"):
        input_options += ("-tls_verify", "1")
        if ca_file := os.environ.get("SSL_CERT_FILE"):
            input_options += ("-ca_file", ca_file)

    output = ""
    with suppress(FileNotFoundError):
        output = await _run_probe(
            "ffprobe",
            "-v",
            "error",
            *input_options,
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            "-i",
            url,
        )
    duration = _parse_duration(output)
    if duration is not None or not decode_tts:
        return duration

    output = await _run_probe(
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *input_options,
        "-threads",
        "1",
        "-i",
        url,
        "-map",
        "0:a:0",
        "-progress",
        "pipe:1",
        "-nostats",
        "-f",
        "null",
        "-",
    )
    lines = output.splitlines()
    if not lines or lines[-1] != "progress=end":
        return None
    for line in reversed(lines[:-1]):
        if line == "progress=continue":
            break
        if line.startswith("out_time_us="):
            return _parse_duration(line.removeprefix("out_time_us="), 1_000_000)
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up scrypted intercom media players."""
    client = config_entry.runtime_data.client

    def _discover(device_id: str) -> list[ScryptedIntercom]:
        if not device_matches(client, device_id, ScryptedInterface.Intercom.value):
            return []
        return [ScryptedIntercom(client, config_entry, device_id, SPEAKER_DESCRIPTION)]

    await async_setup_scrypted_platform(
        hass, config_entry, async_add_entities, _discover
    )


class ScryptedIntercom(ScryptedDeviceEntity, MediaPlayerEntity):
    """Plays audio through a scrypted Intercom device's speaker."""

    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        | MediaPlayerEntityFeature.BROWSE_MEDIA
    )
    _attr_state = MediaPlayerState.IDLE

    def __init__(
        self,
        client: ScryptedClient,
        entry: ConfigEntry,
        device_id: str,
        description: EntityDescription,
    ) -> None:
        """Initialize playback state for this speaker."""
        super().__init__(client, entry, device_id, description)
        self._playback_lock = asyncio.Lock()
        self._completion_task: asyncio.Task[None] | None = None
        self._removed = False

    def _cancel_completion(self) -> asyncio.Task[None] | None:
        """Invalidate the previous tracker before canceling it."""
        task = self._completion_task
        self._completion_task = None
        if task is not None:
            task.cancel()
        return task

    async def _get_media_duration(self, url: str, is_tts: bool) -> float | None:
        """Estimate duration within one budget shared by both probes."""
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return None
            if not is_tts and not parsed.path.lower().endswith(_AUDIO_EXTENSIONS):
                return None
            slots = self.hass.data.setdefault(_PROBE_SLOTS, asyncio.Semaphore(2))
            async with asyncio.timeout(_PROBE_TIMEOUT), slots:
                return await _probe_duration(url, is_tts)
        except (OSError, TimeoutError, ValueError) as err:
            # Neither command output nor exception details should expose a signed URL.
            _LOGGER.debug("Intercom duration probe failed (%s)", type(err).__name__)
            return None

    def _set_idle(self) -> None:
        """Clear playback state and progress."""
        self._attr_state = MediaPlayerState.IDLE
        self._attr_media_duration = None
        self._attr_media_position = None
        self._attr_media_position_updated_at = None
        self.async_write_ha_state()

    async def _track_completion(self, url: str, is_tts: bool, started: float) -> None:
        """Estimate completion without stopping the Scrypted intercom session."""
        task = asyncio.current_task()
        try:
            duration = await self._get_media_duration(url, is_tts)
            if duration is None or self._completion_task is not task:
                return
            self._attr_media_duration = math.ceil(duration)
            self.async_write_ha_state()

            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0, duration - elapsed + _COMPLETION_MARGIN))
            if self._completion_task is task:
                self._set_idle()
        finally:
            if self._completion_task is task:
                self._completion_task = None

    async def async_added_to_hass(self) -> None:
        """Reset the removal guard when the entity is added."""
        self._removed = False
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel and drain duration work before removing the speaker."""
        self._removed = True
        if (task := self._cancel_completion()) is not None:
            await asyncio.wait((task,))
        await super().async_will_remove_from_hass()

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Resolve the media to a URL and play it through the intercom."""
        async with self._playback_lock:
            await self._async_play_media_locked(media_id)

    async def _async_play_media_locked(self, media_id: str) -> None:
        """Prepare and start playback while holding the playback lock."""
        if self._removed:
            return
        device = self.device
        sdk = self.client.sdk
        if device is None or sdk is None:
            raise HomeAssistantError(
                f"Scrypted device for {self.entity_id} is unavailable"
            )
        is_tts = False
        if media_source.is_media_source_id(media_id):
            is_tts = media_id.startswith("media-source://tts/")
            play_item = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = play_item.url
        # The scrypted server fetches the URL itself, so it must be absolute.
        media_id = async_process_play_media_url(self.hass, media_id)
        media_object = await sdk.mediaManager.createFFmpegMediaObject(
            {
                # Pace the output as well as the input to avoid clipping initial audio.
                "inputArguments": [
                    "-analyzeduration",
                    "0",
                    "-re",
                    "-i",
                    media_id,
                    "-af",
                    "arealtime",
                ],
            }
        )
        if self._removed:
            return

        # Clear residual intercom state from other clients before starting a new
        # session. Scrypted's stop call can also interrupt an active session.
        await device.stopIntercom()
        if self._removed:
            return
        self._cancel_completion()
        if self._attr_state == MediaPlayerState.PLAYING:
            self._set_idle()

        await device.startIntercom(media_object)
        if self._removed:
            return

        started = asyncio.get_running_loop().time()
        self._attr_state = MediaPlayerState.PLAYING
        self._attr_media_duration = None
        self._attr_media_position = 0
        self._attr_media_position_updated_at = dt_util.utcnow()
        self.async_write_ha_state()
        self._completion_task = self.entry.async_create_background_task(
            self.hass,
            self._track_completion(media_id, is_tts, started),
            name="scrypted_intercom_completion",
            eager_start=False,
        )

    async def async_media_stop(self) -> None:
        """Stop intercom playback."""
        async with self._playback_lock:
            if self._removed:
                return
            device = self.device
            if device is not None:
                await device.stopIntercom()
            if not self._removed:
                self._cancel_completion()
                self._set_idle()

    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """Browse audio from media sources (local media, TTS, etc.)."""
        return await media_source.async_browse_media(
            self.hass,
            media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"),
        )
