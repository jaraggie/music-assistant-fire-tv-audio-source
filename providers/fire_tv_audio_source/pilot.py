"""Music Assistant owns the output while Home Assistant owns TV capture."""
from __future__ import annotations

import asyncio
import re
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

from aiohttp import ClientError, ClientTimeout
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType, StreamType
from music_assistant_models.errors import (
    ActionUnavailable,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from . import FAMILY, FireTvAudioSourceProvider, READER_BASE, SOURCE_PREFIX

ITEM = SOURCE_PREFIX + FAMILY
START_TIMEOUT = 125
APP_CHANGE_TIMEOUT = 18
LIVE_SAMPLE_INTERVAL = 5
STARTUP_HISTORY = 16
REFRESH_DIAGNOSTICS = "refresh_fire_tv_diagnostics"
LISTENING_ACTIONS = {
    "fire_tv_matching_audio": "Matching audio reported",
    "fire_tv_audio_issue": "Audio issue reported",
}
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
    "failed": "The Family Room share ended before playback could continue.",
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
    "failed": "Review the failed stage below before retrying.",
}

REASON_ACTIONS = {
    "home_foreground": "Open a media app on Family Room TV and start a program.",
    "ambient_foreground": "Exit Ambient on Family Room TV and resume a program.",
    "external_input_foreground": "Open a Fire TV media app from the TV's Home screen to test software capture.",
    "recorder_silenced_by_platform": "The TV silenced this capture. Try a different program or media app.",
    "record_audio_permission_denied": "Allow audio recording for the companion in the TV's app settings.",
    "bridge_transport_unavailable": "The TV reported audio. Check the Family Room audio bridge in Home Assistant.",
    "bridge_transport_ended": "The TV lost its feed to the bridge. Check the bridge and TV LAN connection.",
    "bridge_reader_failed": "Music Assistant lost the feed from the bridge. Check that the bridge is running.",
    "capture_selection_busy": "A previous Family Room capture blocked this request. Wait for that capture to stop or expire before retrying.",
}

ATTEMPT_STAGES = {
    "stream_claim": "Music Assistant stream claim",
    "capture_start": "Start Family Room capture",
    "approval": "TV capture approval",
    "verify_audio": "Verify Family Room audio at the bridge",
    "read_audio": "Deliver bridge audio to Music Assistant",
    "output": "Play audio on the selected output",
}
CAPTURE_COUNTERS = ("bridge_frames", "bridge_queue_drops", "bridge_sequence_gaps", "bridge_readers",
                    "bridge_reader_queue_depth_chunks", "bridge_slow_readers_disconnected", "dropped_network_chunks")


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
        "stage": "stream_claim",
    })

    def elapsed_ms(self):
        return round((monotonic() - self.requested_at) * 1000)


class FamilyRoomPilotProvider(FireTvAudioSourceProvider):
    _pilot_mode = True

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
        if self._pilot is not None:
            for metric in CAPTURE_COUNTERS:
                if type(value := status.get(metric)) is int:
                    self._pilot.timing[metric] = value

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
            if lease.timing["outcome"] == "starting":
                state = status.get("state")
                if state in {"awaiting_confirmation", "confirmation_denied", "confirmation_expired",
                             "confirmation_canceled", "new_verified_power_session_required",
                             "record_audio_permission_denied"}:
                    lease.timing["stage"] = "approval"
                else:
                    lease.timing["stage"] = "verify_audio"
                if state == "awaiting_confirmation" and "approval_observed_ms" not in lease.timing:
                    lease.timing["approval_observed_ms"] = lease.elapsed_ms()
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
                lease.timing["stage"] = "verify_audio"
                ready = await self._wait_live(lease)
        except TimeoutError:
            self._finish_startup(lease, "timed_out")
            if self._pilot is lease:
                self._remember_status({"state": "capture_start_timeout"})
            raise ProviderUnavailableError(MESSAGES["capture_start_timeout"]) from None
        except asyncio.CancelledError:
            self._finish_startup(lease, "canceled")
            raise
        except Exception as error:
            reason = None
            if self._pilot is lease:
                if (lease.timing["stage"] == "capture_start"
                        and "Family Room capture already has a selection" in str(error)):
                    reason = "capture_selection_busy"
                else:
                    reason = self._last_state.get("reason") or self._last_state.get("state")
            if reason in REASON_ACTIONS or (reason in MESSAGES and reason not in PENDING):
                lease.timing["failure_reason"] = reason
            self._finish_startup(lease, "failed")
            if self._pilot is lease and self._last_state.get("state") in PENDING:
                self._remember_status({"state": "failed", "reason": lease.timing.get("failure_reason")})
            raise
        else:
            if type(ready.get("native_approval_wait_ms")) is int:
                lease.timing["approval_wait_ms"] = ready["native_approval_wait_ms"]
            lease.timing["stage"] = "read_audio"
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
            names = []
            for owner in lease.owners:
                player = self.mass.players.get_player(owner)
                if isinstance(name := getattr(player, "name", None), str):
                    names.append(name)
            if names:
                lease.timing["outputs"] = ", ".join(names)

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
                lease.timing["request_to_stream_claim_ms"] = lease.elapsed_ms()
                lease.timing["stage"] = "capture_start"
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
                                    lease.timing["stage"] = "output"
                                    self._sample_output(lease)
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
                except ProviderUnavailableError:
                    if self._pilot is lease and self._last_state.get("state") not in {"expired", "stopped"}:
                        lease.timing.update(failure_stage="verify_audio", failure_elapsed_ms=lease.elapsed_ms())
                    raise

    def _remember_reader_failure(self, lease):
        if self._pilot is lease:
            lease.timing.update(failure_stage="read_audio", failure_reason="bridge_reader_failed",
                                failure_elapsed_ms=lease.elapsed_ms())
            self._remember_status({"state": "failed", "reason": "bridge_reader_failed"})

    def _sample_output(self, lease):
        if "request_to_ma_pcm_ms" not in lease.timing or "output_playing_ms" in lease.timing:
            return
        uri = f"{self.instance_id}://audio_source/{ITEM}"
        for owner in lease.owners:
            player = self.mass.players.get_player(owner)
            if (getattr(player, "playback_state", None) == "playing"
                    and getattr(player, "active_source", None) == uri):
                lease.timing["output_playing_ms"] = lease.elapsed_ms()
                break

    async def _sample_live(self, lease):
        # The active stream drives the shared observation. Status readers never poll the TV.
        previous = self._last_state
        self._sample_output(lease)
        try:
            async with asyncio.timeout(LIVE_SAMPLE_INTERVAL):
                status = await self._command("status", lease)
        except Exception:
            # The page keeps the last successful snapshot and shows how old it is.
            return
        if (self._pilot is lease and self._last_state is previous and previous.get("state") == "live"
                and status.get("state") == "live"):
            self._remember_status(status)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        return (*await super().get_config_entries(), *self._diagnostic_entries())

    async def handle_config_action(self, action: str) -> tuple[ConfigEntry, ...]:
        if action == REFRESH_DIAGNOSTICS:
            return await self.get_config_entries()
        if action not in LISTENING_ACTIONS:
            raise ActionUnavailable("Unknown Fire TV audio configuration action")
        lease = self._pilot
        if (lease is None or self._last_state.get("state") != "live"
                or "request_to_ma_pcm_ms" not in lease.timing):
            raise ActionUnavailable("Start a Family Room TV share and wait for audio first")
        lease.timing["listening_result"] = LISTENING_ACTIONS[action]
        return await self.get_config_entries()

    def _diagnostic_entries(self) -> list[ConfigEntry]:
        snapshot = self.diagnostic_snapshot()
        startup = snapshot["startup"] or {}
        native = snapshot["native_timing_ms"]
        program = snapshot["program"] or {}

        def label(key, text):
            return ConfigEntry(key=key, type=ConfigEntryType.LABEL, label=text)

        def action(key, title):
            return ConfigEntry(key=key, type=ConfigEntryType.ACTION, label=title,
                               action=key, action_label=title)

        def duration(value):
            if type(value) not in (int, float):
                return "—"
            return f"{value:g} ms" if value < 1000 else f"{value / 1000:.2f} s"

        def literal(value):
            return re.sub(r"([&<>!\\`*_[\]{}()#+\-|])", r"\\\1", " ".join(str(value).split()))

        def timeline(heading, events):
            measured = sorted(((name, value) for name, value in events if type(value) in (int, float)),
                              key=lambda event: event[1])
            if not measured:
                return []
            return ["", f"**{heading}**", "", *[f"- {duration(value)} · {name}" for name, value in measured]]

        lines = [f"**Request** · {snapshot['activity']}", snapshot["message"], snapshot["next_action"]]
        if program.get("title"):
            lines.append("**Program** · " + literal(program["title"]))
            if program.get("subtitle"):
                lines.append(literal(program["subtitle"]))
        if snapshot["sample_age_s"] is not None:
            lines.append(f"**Status sampled** · {snapshot['sample_age_s']} s ago")
        entries = [ConfigEntry(key="fire_tv_diagnostics_heading", type=ConfigEntryType.DIVIDER,
                               label="Family Room TV audio"),
                   label("fire_tv_diagnostics_status", "\n\n".join(lines)),
                   action(REFRESH_DIAGNOSTICS, "Refresh diagnostics")]

        stage = ATTEMPT_STAGES.get(startup.get("failure_stage", startup.get("stage")))
        elapsed = startup.get("failure_elapsed_ms", startup.get("elapsed_ms"))
        observed_approval = startup.get("approval_observed_ms")
        approval_pending = snapshot["state"] == "awaiting_confirmation"
        request_events = [
            ("Music Assistant opened the stream", startup.get("request_to_stream_claim_ms")),
            ("TV start reply", startup.get("request_to_capture_start_reply_ms")),
            ("First verified bridge frame", startup.get("request_to_first_bridge_pcm_ms")),
            ("Music Assistant observed verified bridge audio", startup.get("request_to_verified_audio_ms")),
            ("First audio at Music Assistant", startup.get("request_to_ma_pcm_ms")),
            ("Music Assistant first showed the output playing", startup.get("output_playing_ms")),
        ]
        tv_events = (
            ("Recorder bound", native["recorder_bound"]),
            ("First qualifying audio window", native["first_verified_window"]),
            ("Publisher connected", native["publisher_connected"]),
        )
        intervals = [
            ("Time awaiting TV approval", startup.get("approval_wait_ms")),
            ("Bridge readiness to Music Assistant observation", startup.get("bridge_to_ma_observation_ms")),
        ]
        if startup:
            timing_lines = []
            if startup.get("outputs"):
                timing_lines.append("- Requested output · " + literal(startup["outputs"]))
            if snapshot["pending_elapsed_ms"] is not None:
                age = snapshot["pending_elapsed_ms"]
                timing_lines.append(f"- Time since share request · {duration(age)}")
                if approval_pending and isinstance(observed_approval, int):
                    intervals.append(("Waiting for approval since first observed", age - observed_approval))
            elif (startup["outcome"] in {"failed", "timed_out", "canceled"}
                  and isinstance(observed_approval, int) and isinstance(elapsed, int)):
                intervals.append(("Observed approval wait before this request ended", elapsed - observed_approval))
            if stage and (startup["outcome"] in {"failed", "timed_out"} or startup.get("failure_stage")):
                request_events.append((f"Stopped at {stage}", elapsed))
            reason = startup.get("failure_reason")
            if reason == "record_audio_permission_denied":
                timing_lines.append("- TV audio permission · Denied")
            elif "request_to_verified_audio_ms" in startup:
                timing_lines.append("- TV audio permission · Capture verified")
            elif approval_pending:
                timing_lines.append("- TV capture approval · Waiting for Start now")
            else:
                timing_lines.append("- TV audio permission · Unverified for this request")
            if "request_to_verified_audio_ms" in startup and "request_to_ma_pcm_ms" not in startup:
                timing_lines.append("- Bridge audio verified · Waiting for Music Assistant to receive PCM"
                                    if snapshot["pending_elapsed_ms"] is not None else
                                    "- Bridge audio verified · No PCM arrival recorded in Music Assistant")
            if "request_to_verified_audio_ms" not in startup:
                timing_lines.append("- Fresh TV audio at the bridge · Unverified")
            if "output_playing_ms" not in startup:
                timing_lines.append("- Output playback with audio · Unverified")
            timing_lines.extend(timeline("Elapsed since share request", request_events))
            timing_lines.extend(timeline("Elapsed on TV since capture command", tv_events))
            interval_lines = [f"- {name} · {duration(value)}" for name, value in intervals if value is not None]
            if interval_lines:
                timing_lines.extend(["", "**Time between stages**", "", *interval_lines])
            if timing_lines:
                entries.append(label("fire_tv_diagnostics_timing", "**Playback check**\n\n" + "\n".join(timing_lines)))
        counters = (
            ("Playback app", snapshot["app"]),
            ("Qualifying audio level (PCM RMS)" if snapshot["qualification_level"] else "Capture level (PCM RMS)",
             snapshot["capture_rms"]),
            ("Bridge frames", snapshot["bridge_frames"]), ("TV-to-bridge PCM sequence gaps", snapshot["bridge_gaps"]),
            ("TV publisher dropped chunks", snapshot["publisher_drops"]),
            ("Bridge queue drops", snapshot["bridge_drops"]), ("Bridge readers", snapshot["bridge_readers"]),
            ("Deepest reader queue (chunks)", snapshot["bridge_reader_queue_depth_chunks"]),
            ("Slow readers disconnected", snapshot["bridge_slow_readers_disconnected"]),
        )
        if any(value is not None for _, value in counters):
            heading = "Capture metrics" if snapshot["state"] == "live" else "Last recorded capture metrics"
            entries.append(label("fire_tv_diagnostics_metrics", f"**{heading}**\n\n" + "\n".join(
                f"- {name} · {literal(value)}" for name, value in counters if value is not None)))
        if snapshot["state"] == "live" and "request_to_ma_pcm_ms" in startup:
            entries.extend(action(key, title) for key, title in LISTENING_ACTIONS.items())
        if startup.get("listening_result"):
            entries.append(label("fire_tv_diagnostics_listening", startup["listening_result"]))
        if snapshot["recent_startups"]:
            summaries = []
            for attempt in snapshot["recent_startups"]:
                failed_stage = attempt.get("failure_stage")
                outcome = "failed" if failed_stage else attempt["outcome"]
                prefix = f"- {literal(attempt['started_at'])} · "
                if outcome in {"failed", "timed_out", "canceled"}:
                    phase = ATTEMPT_STAGES.get(failed_stage or attempt.get("stage"))
                    waited = attempt.get("failure_elapsed_ms", attempt.get("elapsed_ms"))
                    summary = f"{outcome.replace('_', ' ').title()} after {duration(waited)}"
                    if phase:
                        summary += f" · {phase}"
                    if reason := REASON_ACTIONS.get(attempt.get("failure_reason")):
                        summary += f" · {reason}"
                else:
                    bridge = attempt.get("request_to_first_bridge_pcm_ms", attempt.get("request_to_verified_audio_ms"))
                    summary = f"Bridge verified in {duration(bridge)}"
                    if "request_to_ma_pcm_ms" in attempt:
                        summary += f" · Music Assistant PCM in {duration(attempt['request_to_ma_pcm_ms'])}"
                summaries.append(prefix + summary)
            entries.append(label("fire_tv_diagnostics_history", "**Recent attempts**\n\n" + "\n".join(summaries)))
        return entries

    def diagnostic_snapshot(self):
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
        pending_elapsed = None
        if self._pilot_cleanup is not None and not self._pilot_cleanup.done():
            activity = "Waiting for the previous selection to close. Wait before retrying."
        elif lease is not None and state in PENDING:
            pending_elapsed = lease.elapsed_ms()
            if state == "awaiting_confirmation":
                activity = "Waiting for approval on Family Room TV. Approve there to continue this request."
            else:
                activity = f"In progress · {ATTEMPT_STAGES[lease.timing['stage']]}. Wait before retrying."
        elif lease is not None and state == "live":
            self._sample_output(lease)
            if "request_to_ma_pcm_ms" not in lease.timing:
                pending_elapsed = lease.elapsed_ms()
                activity = "Connecting Music Assistant to verified bridge audio. Wait before retrying."
            elif "output_playing_ms" not in lease.timing:
                pending_elapsed = lease.elapsed_ms()
                activity = "Music Assistant is receiving audio. Waiting for output playback to be reported. Wait before retrying."
            else:
                activity = "Music Assistant received audio and reported the output playing."
        elif lease is not None:
            activity = "The attempt ended. Waiting for Music Assistant to release it."
        else:
            activity = "Idle · No share request is running."
        startup = lease.timing if lease is not None else (recent[0] if recent else None)
        metrics = startup or {}
        return {
            "state": state, "message": MESSAGES.get(state, MESSAGES["failed"]),
            "activity": activity, "pending_elapsed_ms": pending_elapsed,
            "app": status.get("source_package"),
            "program": program,
            "capture_rms": status.get("qualifying_window_rms") if status.get("qualifying_window_rms") is not None
            else status.get("window_rms"),
            "qualification_level": status.get("qualifying_window_rms") is not None,
            "bridge_frames": metrics.get("bridge_frames"), "bridge_drops": metrics.get("bridge_queue_drops"),
            "publisher_drops": metrics.get("dropped_network_chunks"),
            "bridge_gaps": metrics.get("bridge_sequence_gaps"), "bridge_readers": metrics.get("bridge_readers"),
            "bridge_reader_queue_depth_chunks": metrics.get("bridge_reader_queue_depth_chunks"),
            "bridge_slow_readers_disconnected": metrics.get("bridge_slow_readers_disconnected"),
            "next_action": REASON_ACTIONS.get(
                status.get("reason"), NEXT_ACTIONS.get(state, NEXT_ACTIONS["failed"])
            ),
            "sample_age_s": round(sample_age) if sample_age is not None else None,
            "bridge_frame_age_s": status.get("bridge_sample_age_seconds"),
            "native_timing_ms": {key: status.get("native_" + key + "_ms") for key in (
                "recorder_bound", "first_verified_window", "publisher_connected",
            )},
            "startup": startup,
            "recent_startups": recent,
        }
