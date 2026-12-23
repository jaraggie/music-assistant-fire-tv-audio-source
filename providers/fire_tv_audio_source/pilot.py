"""Music Assistant owns the output while Home Assistant owns TV capture."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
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
LIVE_SAMPLE_INTERVAL = 5
STARTUP_HISTORY = 16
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
    "capture_start_timeout": "Timed out waiting for Family Room TV capture to start.",
    "record_audio_permission_denied": "Allow the TV companion’s record-audio permission.",
    "unavailable": "Family Room TV has no verified audio from the current app.",
    "failed": "Family Room capture or bridge transport failed. Check the feed diagnostics.",
}

NEXT_ACTIONS = {
    "stopped": "Play a program on Family Room TV, then select this source on an output in Music Assistant.",
    "starting": "Leave the program playing while the TV opens and verifies its audio feed.",
    "awaiting_confirmation": "Select Start now on Family Room TV and leave the program playing.",
    "live": "Listen on the selected output and check that it matches the program on Family Room TV.",
    "expired": "Select Family Room TV again in Music Assistant to start a new check.",
    "new_verified_power_session_required": "Turn Family Room TV off and back on, then select the source again.",
    "confirmation_denied": "Restart the TV's power-on session before trying the approval again.",
    "confirmation_expired": "Restart the TV's power-on session before trying the approval again.",
    "record_audio_permission_denied": "Allow audio recording for the companion in the TV's app settings.",
    "capture_start_timeout": "Confirm the program is audible on the TV. Check the last stage reached before retrying.",
    "unavailable": "Open a media app and confirm that the program is audible on the TV before trying again.",
    "failed": "Use the last completed stage below to locate the failure, then retry once the feed is ready.",
}

REASON_ACTIONS = {
    "home_foreground": "Open a media app on Family Room TV and start a program.",
    "ambient_foreground": "Exit Ambient on Family Room TV and resume a program.",
    "external_input_foreground": "Open a Fire TV media app from the TV's Home screen to test software capture.",
    "recorder_silenced_by_platform": "The TV silenced this capture. Try a different program or media app.",
    "bridge_transport_unavailable": "The TV reported audio. Check the Family Room audio bridge in Home Assistant.",
    "bridge_transport_ended": "The TV lost its feed to the bridge. Check the bridge and TV LAN connection.",
    "bridge_reader_failed": "Music Assistant lost the feed from the bridge. Check that the bridge is running.",
}


@dataclass
class Selection:
    requested_at: float
    id: str = field(default_factory=lambda: uuid4().hex)
    owners: dict[str, str] = field(default_factory=dict)
    startup: asyncio.Task[None] | None = None
    sampling: asyncio.Task[None] | None = None
    sample_after: float | None = None
    timing: dict[str, str | int] = field(default_factory=lambda: {
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "outcome": "starting",
    })

    def elapsed_ms(self):
        return round((monotonic() - self.requested_at) * 1000)


class FamilyRoomPilotProvider(FireTvAudioSourceProvider):
    def __init__(self, *args):
        super().__init__(*args)
        self._pilot: Selection | None = None
        self._pilot_cleanup: asyncio.Task[None] | None = None
        self._last_state = {"state": "stopped"}
        self._last_state_at: float | None = None
        self._startup_history = deque(maxlen=STARTUP_HISTORY)
        self._attempt_number = 0

    def _remember_status(self, status):
        self._last_state = status
        self._last_state_at = asyncio.get_running_loop().time()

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
            self._remember_status(status)
            return status
        return {"state": "stopped"}

    async def _wait_live(self, lease, seconds=None):
        async with asyncio.timeout(seconds):
            while self._pilot is lease:
                status = await self._status(lease)
                state = status.get("state")
                if state == "live":
                    return status
                if state not in PENDING:
                    raise ProviderUnavailableError(MESSAGES.get(state, "Fire TV capture is unavailable"))
                if not status.get("waited_for_bridge"):
                    await asyncio.sleep(1)
        raise ProviderUnavailableError("The Fire TV capture selection ended")

    async def _start_capture(self, lease, prior_cleanup):
        try:
            async with asyncio.timeout(START_TIMEOUT):
                if prior_cleanup is not None:
                    # HA still validates bridge ownership if the old cleanup failed.
                    with suppress(Exception):
                        await asyncio.shield(prior_cleanup)
                await self._command("acquire", lease)
                lease.timing["request_to_capture_start_reply_ms"] = lease.elapsed_ms()
                ready = await self._wait_live(lease)
        except TimeoutError:
            self._finish_startup(lease, "timed_out")
            if self._pilot is lease:
                self._remember_status({"state": "capture_start_timeout"})
            raise ProviderUnavailableError(MESSAGES["capture_start_timeout"]) from None
        except asyncio.CancelledError:
            self._finish_startup(lease, "canceled")
            raise
        except Exception:
            self._finish_startup(lease, "failed")
            if self._pilot is lease and self._last_state.get("state") in PENDING:
                self._remember_status({"state": "failed"})
            raise
        else:
            if type(ready.get("native_approval_wait_ms")) is int:
                lease.timing["approval_wait_ms"] = ready["native_approval_wait_ms"]
            self._finish_startup(lease, "verified", ready.get("first_frame_monotonic_s"))

    def _finish_startup(self, lease, outcome, first_frame=None):
        if lease.timing["outcome"] != "starting":
            return
        elapsed = lease.elapsed_ms()
        lease.timing.update(outcome=outcome, elapsed_ms=elapsed)
        if outcome == "verified":
            lease.timing["request_to_verified_audio_ms"] = elapsed
            lease.timing["capture_start_reply_to_verified_audio_ms"] = (
                elapsed - int(lease.timing["request_to_capture_start_reply_ms"])
            )
            if type(first_frame) in (int, float) and lease.requested_at <= first_frame <= monotonic():
                first_ms = round((first_frame - lease.requested_at) * 1000)
                if first_ms <= elapsed:
                    lease.timing["request_to_first_bridge_pcm_ms"] = first_ms
                    lease.timing["bridge_to_ma_observation_ms"] = elapsed - first_ms
                    lease.sample_after = asyncio.get_running_loop().time() + LIVE_SAMPLE_INTERVAL
        self._startup_history.appendleft(lease.timing)

    async def on_source_selected(self, source_id, player_id, owner_player_id, stream_session_id):
        if source_id != ITEM:
            raise MediaNotFoundError("Only Family Room TV is enabled for pilot capture")
        requested_at = monotonic()
        await self._source_state(FAMILY)
        async with self._selection_lock:
            lease = self._pilot
            if lease is None:
                lease = Selection(requested_at)
                self._attempt_number += 1
                lease.timing["attempt"] = self._attempt_number
                self._pilot = lease
                self._remember_status({"state": "starting"})
            lease.owners[owner_player_id] = stream_session_id

    async def on_source_unselected(self, source_id, owner_player_id, stream_session_id):
        async with self._selection_lock:
            lease = self._pilot
            if source_id != ITEM or lease is None or lease.owners.get(owner_player_id) != stream_session_id:
                return
            del lease.owners[owner_player_id]
            if lease.owners:
                return
            self._finish_startup(lease, "canceled")
            self._pilot = None
            if self._last_state.get("state") in {"live", *PENDING}:
                self._remember_status({"state": "stopped"})
            cleanup = None
            if lease.startup is not None:
                cleanup = asyncio.create_task(self._release_pilot(lease, self._pilot_cleanup))
                self._pilot_cleanup = cleanup
        if cleanup is not None:
            await asyncio.shield(cleanup)

    async def _release_pilot(self, lease, prior_cleanup):
        try:
            if lease.sampling is not None:
                lease.sampling.cancel()
                with suppress(asyncio.CancelledError):
                    await lease.sampling
            lease.startup.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await lease.startup
            if prior_cleanup is not None:
                with suppress(Exception):
                    await asyncio.shield(prior_cleanup)
            await self._command("release", lease)
        finally:
            if self._pilot_cleanup is asyncio.current_task():
                self._pilot_cleanup = None

    async def on_source_released(self, source_id, player_id):
        # The owner-only callback cannot distinguish a reconnect from its old stream.
        # Release is handled by on_source_unselected with the exact session token.
        return None

    async def get_audio_stream(self, streamdetails, seek_position=0):
        async with self._selection_lock:
            lease = self._pilot
            if streamdetails.item_id != ITEM or lease is None:
                raise ProviderUnavailableError("Select Family Room TV before opening its audio stream")
            # Music Assistant claims the request after on_source_selected returns. Keep
            # slow TV startup on the owned stream so its claim deadline cannot end it.
            if lease.startup is None:
                lease.startup = asyncio.create_task(self._start_capture(lease, self._pilot_cleanup))
        await asyncio.shield(lease.startup)
        url = f"{READER_BASE}/pilot/{lease.id}.pcm"
        clock = asyncio.get_running_loop().time
        deadline = clock() + APP_CHANGE_TIMEOUT
        while self._pilot is lease:
            try:
                async with self.mass.http_session.get(url, timeout=ClientTimeout(sock_connect=5, sock_read=6)) as stream:
                    if stream.status == 200:
                        async for chunk in stream.content.iter_chunked(4096):
                            if self._pilot is not lease:
                                return
                            now = clock()
                            if chunk:
                                if "request_to_ma_pcm_ms" not in lease.timing:
                                    lease.timing["request_to_ma_pcm_ms"] = lease.elapsed_ms()
                                if (lease.sample_after is not None and now >= lease.sample_after
                                        and (lease.sampling is None or lease.sampling.done())):
                                    lease.sample_after = now + LIVE_SAMPLE_INTERVAL
                                    lease.sampling = asyncio.create_task(self._sample_live(lease))
                            deadline = now + APP_CHANGE_TIMEOUT
                            yield chunk
                    elif stream.status != 503:
                        self._remember_reader_failure(lease)
                        raise ProviderUnavailableError("The private Fire TV audio feed is unavailable")
            except (ClientError, TimeoutError):
                self._remember_reader_failure(lease)
                raise ProviderUnavailableError("Music Assistant lost the private Fire TV audio feed") from None
            if clock() >= deadline:
                self._remember_reader_failure(lease)
                raise ProviderUnavailableError("The private Fire TV audio feed stopped delivering audio")
            if self._pilot is lease:
                await asyncio.sleep(1)
                try:
                    await self._wait_live(lease, deadline - clock())
                except TimeoutError:
                    self._remember_reader_failure(lease)
                    raise ProviderUnavailableError(
                        "Waiting for audio from the current Fire TV app timed out") from None

    def _remember_reader_failure(self, lease):
        if self._pilot is lease:
            self._remember_status({"state": "failed", "reason": "bridge_reader_failed"})

    async def _sample_live(self, lease):
        # The active stream drives the shared observation. Status readers never poll the TV.
        previous = self._last_state
        try:
            async with asyncio.timeout(LIVE_SAMPLE_INTERVAL):
                status = await self._command("status", lease)
        except Exception:
            # The page keeps the last successful snapshot and shows how old it is.
            return
        if (self._pilot is lease and self._last_state is previous and previous.get("state") == "live"
                and status.get("state") == "live"):
            self._remember_status(status)

    async def handle_page_request(self, request, path):
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        if path == "status":
            lease = self._pilot
            status = self._last_state
            recent = list(self._startup_history)
            state = status.get("state") or "failed"
            sample_age = None if self._last_state_at is None else (
                asyncio.get_running_loop().time() - self._last_state_at
            )
            program = status.get("program")
            if (state != "live" or sample_age is None or not isinstance(program, dict)
                    or type(program.get("valid_for_seconds")) not in (int, float)
                    or not 0 <= sample_age < program["valid_for_seconds"]):
                program = None
            return web.json_response({
                "state": state, "message": MESSAGES.get(state, MESSAGES["failed"]),
                "app": status.get("source_package"),
                "program": program,
                "capture_rms": status.get("qualifying_window_rms") if status.get("qualifying_window_rms") is not None
                else status.get("window_rms"),
                "qualification_level": status.get("qualifying_window_rms") is not None,
                "bridge_frames": status.get("bridge_frames"), "bridge_drops": status.get("bridge_queue_drops"),
                "bridge_gaps": status.get("bridge_sequence_gaps"), "bridge_readers": status.get("bridge_readers"),
                "bridge_reader_queue_depth_chunks": status.get("bridge_reader_queue_depth_chunks"),
                "bridge_slow_readers_disconnected": status.get("bridge_slow_readers_disconnected"),
                "next_action": REASON_ACTIONS.get(
                    status.get("reason"), NEXT_ACTIONS.get(state, NEXT_ACTIONS["failed"])
                ),
                "sample_age_s": round(sample_age) if sample_age is not None else None,
                "bridge_frame_age_s": status.get("bridge_sample_age_seconds"),
                "native_timing_ms": {key: status.get("native_" + key + "_ms") for key in (
                    "recorder_bound", "first_verified_window", "publisher_connected",
                )},
                "startup": lease.timing if lease is not None else (recent[0] if recent else None),
                "recent_startups": recent,
            })
        if path == "status.js":
            return web.Response(text=STATUS_JS, content_type="application/javascript")
        if path == "status.css":
            return web.Response(text=STATUS_CSS, content_type="text/css")
        if path:
            raise web.HTTPNotFound()
        return web.Response(text=STATUS_HTML, content_type="text/html")


STATUS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Family Room TV audio</title><link rel="stylesheet" href="./status.css"></head>
<body><main>
<header><h1>Family Room TV audio</h1><p id="state" role="status">Checking capture status…</p>
<p id="next-action"></p></header>
<div class="program" id="program" hidden><img id="program-art" alt="" referrerpolicy="no-referrer" hidden>
<div><p><strong id="program-title"></strong></p><p class="muted" id="program-subtitle"></p></div></div>
<section aria-labelledby="feed-heading">
<h2 id="feed-heading">Playback check</h2>
<details><summary>How to run the check</summary><ol>
<li>Play an audible program on Family Room TV.</li>
<li>In Music Assistant, choose an output, then select <strong>Family Room TV</strong> under
<strong>Live sources</strong>. Approve the TV prompt if it appears.</li>
<li>Listen on the selected output and record what you hear below. Stop playback in Music Assistant when finished.</li>
</ol></details>
<dl class="stages"><dt>Music Assistant requested the stream</dt><dd id="capture-request">—</dd>
<dt>TV capture start replied</dt><dd id="capture-reply">—</dd>
<dt>Time awaiting TV approval</dt><dd id="approval-wait">—</dd>
<dt id="verified-label">Verified bridge audio reported</dt><dd id="verified-audio">—</dd>
<dt>Music Assistant received audio</dt><dd id="ma-pcm">—</dd></dl>
<p class="muted">Times run from the Music Assistant stream request. The listening result stays in this tab.</p>
<div class="actions"><button id="heard" type="button" disabled>Heard matching audio</button>
<button id="audio-issue" type="button" disabled>Audio issue</button></div>
<p id="listening-result" role="status"></p>
</section>
<details><summary>Capture metrics</summary><p class="muted" id="sample-age"></p>
<dl><dt>Playback app</dt><dd id="app">—</dd><dt id="level-label">Capture level (PCM RMS)</dt><dd id="level">—</dd>
<dt>Bridge frames</dt><dd id="frames">—</dd><dt>Bridge queue drops</dt><dd id="drops">—</dd>
<dt>Bridge sequence gaps</dt><dd id="gaps">—</dd><dt>Bridge readers</dt><dd id="readers">—</dd>
<dt>Deepest reader queue (chunks)</dt><dd id="reader-queue-depth">—</dd>
<dt>Slow readers disconnected</dt><dd id="slow-readers">—</dd>
<dt>Bridge readiness to Music Assistant observation</dt><dd id="bridge-observation">—</dd>
<dt>Start reply to readiness observed</dt><dd id="audio-after-reply">—</dd></dl>
<h2>On the TV</h2><p class="muted">Elapsed time from the TV's capture command.</p>
<dl><dt>Recorder bound to the app</dt><dd id="recorder-bound">—</dd>
<dt>First qualifying audio window</dt><dd id="verified-window">—</dd>
<dt>Publisher connected</dt><dd id="publisher-connected">—</dd></dl></details>
<details><summary>Recent attempts</summary><div class="table-scroll">
<table><thead><tr><th scope="col">Started</th><th scope="col">Start reply</th><th scope="col">TV approval wait</th>
<th scope="col">First bridge frame</th><th scope="col">Readiness observed</th><th scope="col">Outcome</th></tr></thead>
<tbody id="startup-history"></tbody></table></div></details>
</main><script src="./status.js"></script></body></html>"""

STATUS_CSS = """html { color-scheme: light dark; font: 100%/1.5 system-ui, sans-serif; }
body { margin: 0; background: Canvas; color: CanvasText; }
main { max-width: 44rem; margin: auto; padding: clamp(1rem, 4vw, 2.5rem); }
h1, h2, p { margin: 0 0 .5rem; }
h1 { font-size: 1.8rem; }
h2 { font-size: 1.2rem; }
.program:not([hidden]) { display: flex; align-items: center; gap: .75rem; margin-top: .9rem; }
.program img { width: 5.5rem; aspect-ratio: 16/9; object-fit: cover; border-radius: .3rem; }
section, main > details { margin-top: 1.25rem; border-top: 1px solid GrayText; padding-top: 1rem; }
summary { cursor: pointer; font-weight: 600; }
ol { padding-inline-start: 1.5rem; }
li + li { margin-top: .35rem; }
dl { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: .4rem 1rem; margin: 1rem 0; }
dd { margin: 0; text-align: end; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.muted { color: GrayText; font-size: .9rem; }
.actions { display: flex; gap: .5rem; flex-wrap: wrap; margin: .9rem 0 .5rem; }
button { font: inherit; padding: .45rem .75rem; cursor: pointer; min-height: 2.75rem; }
button:disabled { cursor: default; }
.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; margin-top: .5rem; text-align: start; }
th, td { text-align: start; padding: .35rem .5rem .35rem 0; }
"""

STATUS_JS = """function duration(ms) {
    if (typeof ms !== 'number') return '—';
    return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

let lastAttempt = null;
const heard = document.getElementById('heard');
const issue = document.getElementById('audio-issue');
const result = document.getElementById('listening-result');
heard.addEventListener('click', () => {
    result.textContent = 'Listening check passed for this attempt.';
});
issue.addEventListener('click', () => {
    result.textContent = 'Audio issue. Check the selected output and the last stage reached above.';
});

function showStartup(startup, attempts) {
    const key = startup ? `${startup.started_at}/${startup.attempt}` : null;
    if (key !== lastAttempt) {
        result.textContent = '';
        lastAttempt = key;
    }
    document.getElementById('capture-request').textContent = startup ? 'Received' : '—';
    document.getElementById('verified-label').textContent = typeof startup?.request_to_first_bridge_pcm_ms === 'number'
        ? 'First verified bridge frame' : 'Verified bridge audio reported';
    document.getElementById('verified-audio').textContent =
        duration(startup?.request_to_first_bridge_pcm_ms ?? startup?.request_to_verified_audio_ms);
    document.getElementById('bridge-observation').textContent =
        duration(startup?.bridge_to_ma_observation_ms);
    document.getElementById('capture-reply').textContent =
        duration(startup?.request_to_capture_start_reply_ms);
    document.getElementById('approval-wait').textContent = duration(startup?.approval_wait_ms);
    document.getElementById('audio-after-reply').textContent =
        duration(startup?.capture_start_reply_to_verified_audio_ms);
    document.getElementById('ma-pcm').textContent = duration(startup?.request_to_ma_pcm_ms);
    const outcomes = {verified: 'Verified', timed_out: 'Timed out', failed: 'Failed', canceled: 'Canceled'};
    const rows = attempts.map(attempt => {
        const row = document.createElement('tr');
        const outcome = outcomes[attempt.outcome] ?? '—';
        const values = [new Date(attempt.started_at).toLocaleString(),
            duration(attempt.request_to_capture_start_reply_ms), duration(attempt.approval_wait_ms),
            duration(attempt.request_to_first_bridge_pcm_ms),
            duration(attempt.request_to_verified_audio_ms),
            attempt.outcome === 'verified' ? outcome : `${outcome} after ${duration(attempt.elapsed_ms)}`];
        for (const value of values) row.insertCell().textContent = value;
        return row;
    });
    document.getElementById('startup-history').replaceChildren(...rows);
}

function showProgram(program) {
    const available = Boolean(program?.title);
    const artwork = document.getElementById('program-art');
    document.getElementById('program').hidden = !available;
    document.getElementById('program-title').textContent = program?.title ?? '';
    document.getElementById('program-subtitle').textContent = program?.subtitle ?? '';
    artwork.hidden = !available || !program.artwork_url;
    if (artwork.hidden) artwork.removeAttribute('src');
    else if (artwork.getAttribute('src') !== program.artwork_url) artwork.src = program.artwork_url;
}

async function update() {
    try {
        const response = await fetch('./status', {cache: 'no-store'});
        if (!response.ok) throw new Error('Status unavailable');
        const status = await response.json();
        showProgram(status.program);
        document.getElementById('state').textContent = status.message;
        document.getElementById('next-action').textContent = status.next_action;
        document.getElementById('sample-age').textContent = status.sample_age_s == null
            ? '' : `Capture snapshot sampled ${status.sample_age_s} s ago.` + (status.bridge_frame_age_s == null
                ? '' : ` Latest bridge frame was ${duration(Math.round(status.bridge_frame_age_s * 1000))} old at sampling.`);
        document.getElementById('app').textContent = status.app ?? '—';
        document.getElementById('level-label').textContent = status.qualification_level
            ? 'Qualifying audio level (PCM RMS)' : 'Capture level (PCM RMS)';
        document.getElementById('level').textContent = status.capture_rms ?? '—';
        document.getElementById('frames').textContent = status.bridge_frames ?? '—';
        document.getElementById('drops').textContent = status.bridge_drops ?? '—';
        document.getElementById('gaps').textContent = status.bridge_gaps ?? '—';
        document.getElementById('readers').textContent = status.bridge_readers ?? '—';
        document.getElementById('reader-queue-depth').textContent = status.bridge_reader_queue_depth_chunks ?? '—';
        document.getElementById('slow-readers').textContent = status.bridge_slow_readers_disconnected ?? '—';
        document.getElementById('recorder-bound').textContent = duration(status.native_timing_ms.recorder_bound);
        document.getElementById('verified-window').textContent = duration(status.native_timing_ms.first_verified_window);
        document.getElementById('publisher-connected').textContent = duration(status.native_timing_ms.publisher_connected);
        showStartup(status.startup, status.recent_startups);
        heard.disabled = status.state !== 'live' || typeof status.startup?.request_to_ma_pcm_ms !== 'number';
        issue.disabled = !status.startup;
    } catch {
        showProgram(null);
        document.getElementById('state').textContent = 'Capture status is unavailable.';
        document.getElementById('next-action').textContent = 'Reopen Family Room TV audio from Music Assistant if this persists.';
        heard.disabled = true;
        issue.disabled = true;
    }
    setTimeout(update, 2000);
}
update();"""
