"""Music Assistant owns the output while Home Assistant owns TV capture."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from uuid import uuid4

from aiohttp import ClientError, ClientTimeout, web
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from . import FireTvAudioSourceProvider, READER_BASE, SOURCE_PREFIX

FAMILY = "media_player.family_room_tv_session"
ITEM = SOURCE_PREFIX + FAMILY
START_TIMEOUT = 125
APP_CHANGE_TIMEOUT = 18
PENDING = {"starting", "awaiting_confirmation"}
AUDIO_FORMAT = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000,
                           bit_depth=16, channels=2)

MESSAGES = {
    "stopped": "Choose Family Room TV in Live sources to start sharing.",
    "starting": "Waiting for digital playback audio from Family Room TV.",
    "awaiting_confirmation": "Approve capture on Family Room TV.",
    "live": "Family Room capture is live. Check the selected player for output status.",
    "expired": "The capture time limit ended. Select Family Room TV again to share.",
    "new_verified_power_session_required": "Turn Family Room TV off and back on before sharing again.",
    "confirmation_denied": "Android capture approval was declined.",
    "confirmation_expired": "Android capture approval expired.",
    "confirmation_canceled": "The playback selection ended before approval.",
    "record_audio_permission_denied": "Allow the TV companion’s record-audio permission.",
    "unavailable": "Family Room TV has no verified audio from the current app.",
    "failed": "Family Room capture or bridge transport failed. Check the feed diagnostics.",
}


@dataclass
class Selection:
    id: str = field(default_factory=lambda: uuid4().hex)
    owners: dict[str, str] = field(default_factory=dict)


class FamilyRoomPilotProvider(FireTvAudioSourceProvider):
    def __init__(self, *args):
        super().__init__(*args)
        self._pilot: Selection | None = None
        self._last_state = {"state": "stopped"}

    async def _source_states(self):
        states = await self._hass_provider().get_states(domains=["media_player"])
        return {
            FAMILY: state for state in states
            if state.get("entity_id") == FAMILY and state.get("state") != "unavailable"
            and (state.get("attributes") or {}).get("audio_pilot_enabled") is True
        }

    async def get_audio_sources(self):
        sources = await super().get_audio_sources()
        for item in sources:
            item.exclusive = False
        return sources

    async def get_stream_details(self, item_id, media_type):
        if item_id != ITEM:
            raise MediaNotFoundError("Only Family Room TV is enabled for pilot capture")
        await self._source_state(FAMILY)
        return StreamDetails(provider=self.instance_id, item_id=ITEM, audio_format=AUDIO_FORMAT,
                             media_type=MediaType.AUDIO_SOURCE, stream_type=StreamType.CUSTOM)

    async def _command(self, operation, lease):
        result = await self._hass_provider().hass.send_command(
            "call_service", domain="fire_tv_snapshot", service=f"audio_pilot_{operation}",
            service_data={"player_entity_id": FAMILY, "selection_id": lease.id},
            return_response=True,
        )
        if isinstance(result, dict):
            result = result.get("response", result)
            if isinstance(result, dict):
                return result
        raise ProviderUnavailableError("Home Assistant did not return a Fire TV capture response")

    async def _status(self, lease):
        if self._pilot is not lease:
            return {"state": "stopped"}
        status = await self._command("status", lease)
        if self._pilot is lease:
            self._last_state = status
            return status
        return {"state": "stopped"}

    async def _wait_live(self, lease, seconds):
        async with asyncio.timeout(seconds):
            while self._pilot is lease:
                status = await self._status(lease)
                state = status.get("state")
                if state == "live":
                    return
                if state not in PENDING:
                    raise ProviderUnavailableError(MESSAGES.get(state, "Fire TV capture is unavailable"))
                await asyncio.sleep(1)
        raise ProviderUnavailableError("The Fire TV capture selection ended")

    async def on_source_selected(self, source_id, player_id, owner_player_id, stream_session_id):
        if source_id != ITEM:
            raise MediaNotFoundError("Only Family Room TV is enabled for pilot capture")
        await self._source_state(FAMILY)
        async with self._selection_lock:
            lease = self._pilot
            if lease is None:
                lease = Selection()
                try:
                    await self._command("acquire", lease)
                except BaseException:
                    with suppress(Exception):
                        await self._command("release", lease)
                    raise
                self._pilot = lease
                self._last_state = {"state": "starting"}
            lease.owners[owner_player_id] = stream_session_id
        try:
            await self._wait_live(lease, START_TIMEOUT)
        except BaseException:
            await self.on_source_unselected(source_id, owner_player_id, stream_session_id)
            raise

    async def on_source_unselected(self, source_id, owner_player_id, stream_session_id):
        async with self._selection_lock:
            lease = self._pilot
            if source_id != ITEM or lease is None or lease.owners.get(owner_player_id) != stream_session_id:
                return
            del lease.owners[owner_player_id]
            if not lease.owners:
                await self._release_pilot(lease)

    async def _release_pilot(self, lease):
        try:
            await self._command("release", lease)
        finally:
            self._pilot = None
            if self._last_state.get("state") in {"live", *PENDING}:
                self._last_state = {"state": "stopped"}

    async def on_source_released(self, source_id, player_id):
        # The owner-only callback cannot distinguish a reconnect from its old stream.
        # Release is handled by on_source_unselected with the exact session token.
        return None

    async def get_audio_stream(self, streamdetails, seek_position=0):
        lease = self._pilot
        if streamdetails.item_id != ITEM or lease is None:
            raise ProviderUnavailableError("Select Family Room TV before opening its audio stream")
        url = f"{READER_BASE}/pilot/{lease.id}.pcm"
        clock = asyncio.get_running_loop().time
        deadline = clock() + APP_CHANGE_TIMEOUT
        while self._pilot is lease:
            try:
                await self._wait_live(lease, deadline - clock())
            except TimeoutError:
                raise ProviderUnavailableError("Waiting for audio from the current Fire TV app timed out") from None
            try:
                async with self.mass.http_session.get(url, timeout=ClientTimeout(sock_connect=5, sock_read=6)) as stream:
                    if stream.status == 200:
                        async for chunk in stream.content.iter_chunked(4096):
                            if self._pilot is not lease:
                                return
                            deadline = clock() + APP_CHANGE_TIMEOUT
                            yield chunk
                    elif stream.status != 503:
                        raise ProviderUnavailableError("The private Fire TV audio feed is unavailable")
            except ClientError:
                raise ProviderUnavailableError("Music Assistant lost the private Fire TV audio feed") from None
            if clock() >= deadline:
                raise ProviderUnavailableError("The private Fire TV audio feed stopped delivering audio")
            if self._pilot is lease:
                await asyncio.sleep(1)

    async def handle_page_request(self, request, path):
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        if path == "status":
            lease = self._pilot
            status = await self._status(lease) if lease is not None else self._last_state
            state = status.get("state") or "failed"
            return web.json_response({
                "state": state, "message": MESSAGES.get(state, MESSAGES["failed"]),
                "app": status.get("source_package"), "capture_rms": status.get("window_rms"),
                "bridge_frames": status.get("bridge_frames"), "bridge_drops": status.get("bridge_queue_drops"),
            })
        if path == "status.js":
            return web.Response(text=STATUS_JS, content_type="application/javascript")
        if path:
            raise web.HTTPNotFound()
        return web.Response(text=STATUS_HTML, content_type="text/html")


STATUS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Family Room TV audio</title></head>
<body><main><h1>Family Room TV audio</h1><p id="state" role="status">Checking capture status…</p>
<dl><dt>Playback app</dt><dd id="app">—</dd><dt>Capture level (PCM RMS)</dt><dd id="level">—</dd>
<dt>Bridge frames</dt><dd id="frames">—</dd><dt>Bridge queue drops</dt><dd id="drops">—</dd></dl>
</main><script src="./status.js"></script></body></html>"""

STATUS_JS = """async function update() {
    try {
        const response = await fetch('./status', {cache: 'no-store'});
        if (!response.ok) throw new Error('Status unavailable');
        const status = await response.json();
        document.getElementById('state').textContent = status.message;
        document.getElementById('app').textContent = status.app ?? '—';
        document.getElementById('level').textContent = status.capture_rms ?? '—';
        document.getElementById('frames').textContent = status.bridge_frames ?? '—';
        document.getElementById('drops').textContent = status.bridge_drops ?? '—';
    } catch {
        document.getElementById('state').textContent = 'Capture status is unavailable.';
    }
    setTimeout(update, 2000);
}
update();"""
