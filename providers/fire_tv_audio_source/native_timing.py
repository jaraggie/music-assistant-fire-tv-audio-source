"""Passive timing estimates for the native Fire TV Sendspin feed."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from array import array
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from math import isfinite, sqrt
from statistics import median
from sys import byteorder
from time import monotonic
from typing import TYPE_CHECKING

from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.sendspin.buffer_feedback import BufferFeedback
from music_assistant.providers.sendspin.source_controls import AdjustableSourceBridge, SourceHandoff
from music_assistant_models.auth import UserRole
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import ActionUnavailable, InsufficientPermissions

from . import FAMILY, NATIVE_TIMING_ONLY
from . import validation

if TYPE_CHECKING:
    from music_assistant.providers.sendspin.player import SendspinPlayer

FAMILY_FEED_NAME = "Family Room TV | FireTV Feed"
REFRESH = "sample_native_fire_tv_timing"
REFRESH_DIAGNOSTICS = "refresh_native_fire_tv_diagnostics"
START_DRIFT = "start_fire_tv_drift_monitor"
STOP_DRIFT = "stop_fire_tv_drift_monitor"
REFRESH_DRIFT = "refresh_fire_tv_drift_monitor"
HANDOFF_SOURCE_ID = "native_server_handoff_client_id"
ENABLE_BUFFER_CORRECTION = "enable_native_buffer_correction"
WINDOW_BINS = 36
STEP_US = 5_000
BIN_US = 2 * STEP_US
MAX_DELAY_US = 3_000_000
TV_STATUS_MAX_AGE = 15
DRIFT_INTERVAL_SECONDS = 10
DRIFT_DURATION_SECONDS = 300
DRIFT_THRESHOLD_US = 100_000
DRIFT_WINDOW = 4
DRIFT_REQUIRED_SAMPLES = 3
LOGGER = logging.getLogger(__name__)
TV_REASONS = {
    "app_changed": "The TV switched apps",
    "native_handoff_ready": "The new Fire TV app is eligible for capture",
    "app_unverified": "The TV could not verify the active app or input",
    "awaiting_confirmation": "Approve Start now on the TV. The share is still waiting.",
    "awaiting_sendspin_request": "Waiting for a Music Assistant share",
    "confirmation_canceled": "The TV capture confirmation was canceled",
    "confirmation_denied": "The TV capture confirmation was declined",
    "confirmation_expired": "The TV capture confirmation ran out of time",
    "fresh_scoped_audio": "Verified audio from the active app",
    "new_verified_power_session_required": "Capture needs a new TV power-on session",
    "no_recent_verified_audio": "The recorder has not verified recent audio",
    "record_audio_permission_denied": "Fire OS denied microphone permission",
    "sendspin_request_ended": "Music Assistant ended the share",
}


def ui_text(value: str) -> str:
    """Escape player names and other plain text inside diagnostic Markdown."""
    return re.sub(r"([&<>!\\`*_\[\]{}()#+\-|])", r"\\\1", " ".join(value.split()))


def tv_status_lines(snapshot: dict) -> list[str]:
    """Format allowlisted native TV measurements without retaining the raw response."""
    latest = snapshot.get("latest")
    if snapshot.get("source_entity") != FAMILY or not isinstance(latest, dict):
        return []
    lines = []
    if type(latest.get("grant_active")) is bool:
        grant = "Active" if latest["grant_active"] else "Inactive"
        lines.append(f"Android capture approval · {grant}")
    if type(latest.get("recorder_active")) is bool:
        recorder = "Active" if latest["recorder_active"] else "Off"
        lines.append(f"TV recorder · {recorder}")
    reason = latest.get("reason") or latest.get("state")
    if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,80}", reason):
        lines.append(f"Capture status · {TV_REASONS.get(reason, reason.replace('_', ' ').capitalize())}")
    for key, label, unit in (
        ("sendspin_recorder_bound_ms", "Recorder opened", " ms"),
        ("sendspin_first_verified_window_ms", "First verified TV audio", " ms"),
        ("sendspin_first_pcm_queued_ms", "First PCM queued for Sendspin", " ms"),
        ("sendspin_frames", "TV frames queued", ""),
        ("sendspin_timestamp_drops", "TV timestamp drops", ""),
        ("dropped_network_chunks", "TV network chunks dropped", ""),
    ):
        value = latest.get(key)
        if type(value) is int and value >= 0:
            lines.append(f"{label} · {value:,}{unit}")
    return lines


def energy_steps(pcm: bytes, fmt, *, floating: bool = False) -> tuple[float, ...]:
    """Make 5 ms amplitude summaries without keeping PCM in the diagnostics."""
    code = {16: "h", 24: "i", 32: "f" if floating else "i"}.get(fmt.bit_depth)
    if fmt.channels not in (1, 2) or fmt.sample_rate not in (44_100, 48_000, 96_000) or code is None:
        return ()
    if fmt.bit_depth == 24:
        # Sign-extend packed little-endian PCM to the array's 32-bit element width.
        pcm = b"".join(pcm[i:i + 3] + bytes((255 if pcm[i + 2] & 128 else 0,))
                       for i in range(0, len(pcm) - 2, 3))
    values = array(code)
    if len(pcm) % values.itemsize:
        return ()
    values.frombytes(pcm)
    if byteorder != "little":
        values.byteswap()
    frames = len(values) // fmt.channels
    steps = (frames * 1_000_000 + fmt.sample_rate - 1) // (fmt.sample_rate * STEP_US)
    energy = []
    for n in range(steps):
        first = n * fmt.sample_rate * STEP_US // 1_000_000
        end = (n + 1) * fmt.sample_rate * STEP_US // 1_000_000
        if end > frames:
            break
        window = values[first * fmt.channels:end * fmt.channels]
        scale = 1 if code == "f" else 1 << (fmt.bit_depth - 1)
        value = sum(abs(x) for x in window) / (len(window) * scale)
        if not isfinite(value):
            return ()
        energy.append(value)
    return tuple(energy)


def normalized(levels: tuple[float, ...]) -> tuple[float, ...]:
    """Reject silence and windows without a distinctive amplitude pattern."""
    mean = sum(levels) / len(levels)
    centered = tuple(x - mean for x in levels)
    length = sqrt(sum(x * x for x in centered))
    if mean < 0.001 or length < mean * sqrt(len(levels)) * 0.18:
        return ()
    return tuple(x / length for x in centered)


@dataclass(frozen=True)
class Window:
    start_us: int
    energy: tuple[float, ...]


def find_delay(source: Window, output: list[Window]) -> int | None:
    """Find a unique matching window on the scheduled server timeline."""
    reference = normalized(tuple(a + b for a, b in zip(source.energy[::2], source.energy[1::2], strict=True)))
    if not reference:
        return None
    width = len(source.energy)
    scores = []
    for span in output:
        for index in range(len(span.energy) - width + 1):
            delay_us = span.start_us + index * STEP_US - source.start_us
            if not 0 <= delay_us <= MAX_DELAY_US:
                continue
            levels = span.energy[index:index + width]
            candidate = normalized(tuple(a + b for a, b in zip(levels[::2], levels[1::2], strict=True)))
            if candidate:
                score = sum(a * b for a, b in zip(reference, candidate, strict=True))
                scores.append((score, delay_us))
    if not scores:
        return None
    score, delay_us = max(scores)
    # Adjacent positions can describe the same hit. A second separated hit is ambiguous.
    if score < 0.94 or any(other >= score - 0.045 for other, delay in scores
                           if abs(delay - delay_us) >= 30_000):
        return None
    return delay_us


def capture_window(bridge, now_us: int) -> Window | None:
    """Estimate the capture times of samples near the source buffer's tail."""
    if not bridge._primed or bridge._anchor_us is None or bridge._catch_up_lead_us is not None:
        return None
    end_us = (bridge._anchor_us + bridge._frames_since_anchor * 1_000_000 // bridge._in.sample_rate
              + bridge._timestamp_skew_us)
    if not 0 <= now_us - end_us < 250_000:
        return None
    target_us = WINDOW_BINS * BIN_US
    if bridge.occupancy_us < target_us:
        return None
    fmt = bridge._out
    frames = target_us * fmt.sample_rate // 1_000_000
    byte_count = frames * bridge._out_stride
    levels = energy_steps(bytes(bridge._buffer[-byte_count:]), fmt)
    if len(levels) != WINDOW_BINS * 2:
        return None
    return Window(end_us - target_us, levels)


def read_scheduled_energy(history, capture_us: int, samples: dict[int, Window]) -> None:
    """Retain only bounded amplitude summaries of already scheduled chunks."""
    for chunk in history:
        if (chunk.start_time_us + chunk.duration_us < capture_us
                or chunk.start_time_us > capture_us + MAX_DELAY_US + WINDOW_BINS * BIN_US):
            continue
        if chunk.start_time_us in samples:
            continue
        fmt = chunk.pcm_format
        levels = energy_steps(chunk.pcm, fmt, floating=fmt.bit_depth == 32)
        if not levels or abs(len(levels) * STEP_US - chunk.duration_us) > 100:
            continue
        samples[chunk.start_time_us] = Window(chunk.start_time_us, levels)


def contiguous_spans(samples: dict[int, Window]) -> list[Window]:
    """Merge scheduled chunks without counting gaps as continuous playback."""
    spans: list[Window] = []
    for start_us, window in sorted(samples.items()):
        if spans and abs(start_us - spans[-1].start_us - len(spans[-1].energy) * STEP_US) < 1000:
            previous = spans.pop()
            spans.append(Window(previous.start_us, previous.energy + window.energy))
        else:
            spans.append(window)
    return spans


@dataclass(frozen=True)
class LivePath:
    source: object
    generation: int
    bridge: object
    playback: object
    stream: object
    output: SendspinPlayer
    output_name: str

    @property
    def identity(self) -> tuple:
        return (getattr(self.source, "stream_session_id", None),
                id(self.source), self.generation, id(self.bridge), id(self.stream))


@dataclass
class DriftMonitor:
    """Track a baseline and recent reliable estimates for a single playback session."""

    output_name: str
    identity: tuple
    started_at: float = field(default_factory=monotonic)
    recent: deque[int | None] = field(default_factory=lambda: deque(maxlen=DRIFT_WINDOW))
    baseline_us: int | None = None
    accepted: int = 0
    rejected: int = 0
    latest_us: int | None = None
    latest_at: float | None = None
    outcome: str | None = None

    def observe(self, value: int | None, now: float) -> None:
        self.recent.append(value)
        if value is None:
            self.rejected += 1
            return
        self.accepted += 1
        self.latest_us, self.latest_at = value, now
        if self.baseline_us is not None:
            return
        valid = [sample for sample in self.recent if sample is not None][-DRIFT_REQUIRED_SAMPLES:]
        if len(valid) == DRIFT_REQUIRED_SAMPLES and max(valid) - min(valid) < DRIFT_THRESHOLD_US:
            self.baseline_us = int(median(valid))
            self.recent.clear()

    def confirmed_shift_us(self) -> int | None:
        if self.baseline_us is None:
            return None
        changes = [sample - self.baseline_us for sample in self.recent if sample is not None]
        if not changes or abs(changes[-1]) < DRIFT_THRESHOLD_US:
            return None
        sign = 1 if changes[-1] > 0 else -1
        matching = [change for change in changes if sign * change >= DRIFT_THRESHOLD_US]
        return int(median(matching)) if len(matching) >= DRIFT_REQUIRED_SAMPLES else None

    def label(self, now: float) -> str:
        elapsed = min(DRIFT_DURATION_SECONDS, int(now - self.started_at))
        status = self.outcome or f"Monitoring {ui_text(self.output_name)} · {elapsed}/{DRIFT_DURATION_SECONDS} s"
        metrics = [f"Reliable estimates · {self.accepted} · Unmatched windows · {self.rejected}"]
        if self.baseline_us is None:
            metrics.append("Waiting for three consistent estimates to establish a baseline.")
        else:
            metrics.append(f"Session baseline · {self.baseline_us / 1000:.0f} ms")
            if self.latest_us is not None and self.latest_at is not None:
                age = now - self.latest_at
                metrics.append(f"Last reliable estimate · {self.latest_us / 1000:.0f} ms · {int(age)} s ago")
                shift = self.confirmed_shift_us()
                if shift is not None:
                    label = "Last confirmed shift" if self.outcome or age > DRIFT_INTERVAL_SECONDS * 2 else "Confirmed shift"
                    metrics.append(f"{label} · {shift / 1000:+.0f} ms")
                elif not self.outcome:
                    metrics.append(f"Waiting for three readings that agree on a shift of at least "
                                   f"{DRIFT_THRESHOLD_US / 1000:.0f} ms.")
        return "**" + status + "**\n\n" + "\n".join(f"- {line}" for line in metrics)


class NativeTimingProvider(PluginProvider):
    """Show timing in Configuration for the existing native source."""

    def __init__(self, *args):
        super().__init__(*args)
        self._timing_lock = asyncio.Lock()
        self._readings = deque(maxlen=8)
        self._status = None
        self._identity = None
        self._tv_snapshot = None
        self._tv_lock = asyncio.Lock()
        self._tv_checked = False
        self._drift_monitor: DriftMonitor | None = None
        self._drift_task: asyncio.Task[None] | None = None
        self._unregister_handoff = None
        self._feedback: BufferFeedback | None = None
        self._validation = validation.ValidationRun(self)

    async def loaded_in_mass(self) -> None:
        """Register controls for one explicitly configured paired source."""
        source_id = self.config.get_value(HANDOFF_SOURCE_ID)
        sendspin = self.mass.get_provider("sendspin")
        if not isinstance(source_id, str) or not source_id or sendspin is None:
            return
        self._unregister_handoff = sendspin.sources.register_source_handoff(
            source_id, SourceHandoff(self._identify_capture, self._await_handoff)
        )

    async def _read_scope(self) -> dict:
        hass = self.mass.get_provider("hass")
        if hass is None:
            return {}
        try:
            async with asyncio.timeout(2):
                result = await hass.hass.send_command(
                    "call_service", domain="fire_tv_snapshot", service="audio_pilot_sample_native",
                    service_data={}, return_response=True,
                )
        except Exception:
            return {}
        snapshot = result.get("response", result)
        age = snapshot.get("sample_age_seconds")
        latest = snapshot.get("latest")
        if snapshot.get("source_entity") != FAMILY or not isinstance(latest, dict):
            return {}
        if type(age) not in (int, float) or not 0 <= age < 3:
            return {}
        return latest

    async def _identify_capture(self, source_id: str | None = None) -> str | None:
        source_id = source_id or self.config.get_value(HANDOFF_SOURCE_ID)
        provider = self.mass.get_provider("sendspin")
        sources = await provider.sources.get_audio_sources() if provider else []
        if not any(source.item_id == source_id and source.name == FAMILY_FEED_NAME for source in sources):
            return None
        deadline = monotonic() + 4
        while monotonic() < deadline:
            latest = await self._read_scope()
            reference = latest.get("selection_ref")
            if (
                latest.get("state") == "verified_pcm"
                and latest.get("recorder_active") is True
                and latest.get("grant_active") is True
                and isinstance(reference, str)
                and re.fullmatch(r"[a-f0-9]{16}", reference)
            ):
                return reference
            await asyncio.sleep(0.25)
        return None

    async def _await_handoff(self, reference: str) -> bool:
        deadline = monotonic() + 4
        while monotonic() < deadline:
            latest = await self._read_scope()
            if latest:
                if latest.get("selection_ref") != reference or latest.get("grant_active") is not True:
                    return False
                if latest.get("recorder_active") is False:
                    reason = latest.get("reason")
                    if reason == "native_handoff_ready":
                        return True
                    if reason != "app_changed":
                        return False
            await asyncio.sleep(0.25)
        return False

    async def get_audio_sources(self):
        """The timing panel does not own an audio source."""
        return []

    async def _inspect_feed(self, *, allow_group: bool = False) -> tuple[LivePath | None, list[str]]:
        """Read the current Sendspin request and the latest scheduled output."""
        provider = self.mass.get_provider("sendspin")
        if provider is None:
            return None, ["Sendspin · Unavailable in Music Assistant"]
        try:
            sources = provider.sources
            matches = [source for source in await sources.get_audio_sources()
                       if source.name == FAMILY_FEED_NAME]
            if len(matches) != 1:
                return None, ["Family Room feed · Unavailable. Check the TV’s Sendspin connection."]
            source = sources._get_session(matches[0].item_id)
            if source is None:
                return None, ["Request · Idle. No share is running."]
            lines = ["Request · Music Assistant has requested the feed"]
            age = monotonic() - getattr(source, "last_pcm_monotonic", float("-inf"))
            bridge = source.bridge
            if bridge is None or (hasattr(source, "pcm_received") and not source.pcm_received.is_set()):
                elapsed = f" ({age:.1f} s since last source activity)" if isfinite(age) and age >= 0 else ""
                lines.append(f"Digital audio · Waiting for the first TV frames{elapsed}. Keep this request open.")
                return None, lines
            if age > 2 and isfinite(age):
                lines.append(f"Digital audio · Interrupted. Last TV frames received {age:.1f} s ago.")
                return None, lines
            lines.append("Digital audio · Music Assistant is receiving TV frames")
            if type(buffer_us := getattr(bridge, "occupancy_us", None)) is int:
                lines.append(f"Music Assistant input buffer · {buffer_us / 1000:.0f} ms")
            if type(underruns := getattr(bridge, "_window_underruns", None)) is int:
                lines.append(f"Input underruns in the current buffer window · {underruns}")
            output = self.mass.players.get_protocol(source.player_id)
            if output is None or not output.available:
                lines.append("Output · Unavailable")
                return None, lines
            lines.append(f"Output · {ui_text(output.name)}")
            playback = output.playback_session
            stream = playback._push_stream
            details = playback._item_streamdetails
            clients = tuple(output.api.group.clients)
            if (stream is None or stream.is_stopped or not stream.is_live
                    or details is None or details.item_id != source.client_id
                    or details.provider != provider.instance_id):
                lines.append("Playback · Waiting for the Sendspin output schedule")
                return None, lines
            if getattr(playback, "_history", ()):
                lines.append("Playback · Music Assistant has scheduled TV audio")
            else:
                lines.append("Playback · Output stream open. Waiting for scheduled audio.")
            if not allow_group and (len(clients) != 1 or clients[0].client_id != output.protocol_id):
                lines.append("Delay measurement · Select a single Sendspin output")
                return None, lines
            if playback._announcement is not None:
                lines.append("Delay measurement · Wait for the announcement to finish")
                return None, lines
            return LivePath(source=source, generation=source.generation, bridge=bridge,
                            playback=playback, stream=stream, output=output, output_name=output.name), lines
        except (AttributeError, TypeError, IndexError):
            # These read-only internals are version-dependent. Unsupported server builds
            # should leave timing unavailable and continue regular Sendspin playback.
            return None, ["Sendspin diagnostics · Unavailable on this server"]

    async def _active_path(self) -> LivePath | None:
        path, _ = await self._inspect_feed()
        return path

    async def _refresh_tv_diagnostics(self) -> None:
        if self._tv_lock.locked():
            return
        async with self._tv_lock:
            self._tv_snapshot = None
            self._tv_checked = True
            hass = self.mass.get_provider("hass")
            if hass is None:
                return
            try:
                async with asyncio.timeout(5):
                    result = await hass.hass.send_command(
                        "call_service", domain="fire_tv_snapshot", service="audio_pilot_sample_native",
                        service_data={}, return_response=True,
                    )
                snapshot = result.get("response", result)
                lines = tv_status_lines(snapshot)
            except Exception:
                # A missing service, denied read or unavailable TV leaves the MA stages usable.
                return
            if lines:
                age = snapshot.get("sample_age_seconds")
                if not (type(age) in (int, float) and 0 <= age < TV_STATUS_MAX_AGE):
                    return
                self._tv_snapshot = monotonic() - age, lines

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        path, diagnostics = await self._inspect_feed()
        if self._tv_snapshot is not None:
            sampled_at, tv_lines = self._tv_snapshot
            age = monotonic() - sampled_at
            if age < TV_STATUS_MAX_AGE:
                diagnostics.extend([f"TV status sampled {int(age)} s ago", *tv_lines])
            else:
                diagnostics.append("TV status · Sample expired. Select Refresh diagnostics.")
        elif self._tv_lock.locked():
            diagnostics.append("TV status · Reading Fire OS capture status")
        elif self._tv_checked:
            diagnostics.append("TV status · Home Assistant could not read the TV. "
                               "Music Assistant status is shown above.")
        else:
            diagnostics.append("TV status · Refresh diagnostics to check Fire OS capture status.")
        status = "Play **Family Room TV | FireTV Feed** on a single Sendspin output to measure timing."
        if path is not None:
            status = "Select **Measure streaming delay** while the program is playing."
            if self._identity == path.identity and self._status is not None:
                status = self._status
                if self._readings:
                    _, age_origin, delay_us = self._readings[-1]
                    status += f"\n\n**Last estimate** · {delay_us / 1000:.0f} ms · {int(monotonic() - age_origin)} s ago"
        history = "\n".join(f"- {delay / 1000:.0f} ms" for identity, _, delay in reversed(self._readings)
                            if path is not None and identity == path.identity)
        monitor = self._drift_monitor
        show_monitor = monitor is not None and (path is None or monitor.identity == path.identity)
        tracking = self._drift_task is not None
        if show_monitor:
            drift_status = monitor.label(monotonic())
        elif tracking:
            drift_status = "Playback changed. Monitoring will end on the next check."
        else:
            drift_status = "Start monitoring during playback to compare stream delay against a session baseline."
        drift_actions = []
        if tracking:
            drift_actions = [(STOP_DRIFT, "Stop drift monitoring"), (REFRESH_DRIFT, "Refresh drift status")]
        elif path is not None:
            drift_actions = [(START_DRIFT, "Start drift monitoring")]
        correction_entries: tuple[ConfigEntry, ...] = ()
        feedback = self._feedback
        if feedback is not None and path is not None and feedback.path.identity == path.identity:
            correction_entries = (ConfigEntry(
                key="native_buffer_correction_state", type=ConfigEntryType.LABEL,
                label=(f"{feedback.reason}\n\n"
                       f"**Input buffer target** · {feedback.bridge.target_ms} ms\n\n"
                       f"**Minimum input buffer target** · {feedback.bridge.min_target_ms} ms"),
            ),)
        return (
            ConfigEntry(key=NATIVE_TIMING_ONLY, type=ConfigEntryType.BOOLEAN,
                        label="Native Sendspin diagnostics only", default_value=True, hidden=True),
            ConfigEntry(key=HANDOFF_SOURCE_ID, type=ConfigEntryType.STRING, required=False,
                        label="Verified Fire TV Sendspin source ID",
                        description="Opt this paired Fire TV into app handoff after provider reload."),
            ConfigEntry(key=ENABLE_BUFFER_CORRECTION, type=ConfigEntryType.BOOLEAN,
                        label="Automatic buffer correction", default_value=False,
                        description="Allow measured corrections during a manually started drift check."),
            *correction_entries,
            ConfigEntry(key="native_feed_heading", type=ConfigEntryType.DIVIDER,
                        label="Family Room TV feed diagnostics"),
            ConfigEntry(key="native_feed_status", type=ConfigEntryType.LABEL,
                        label="\n".join(f"- {line}" for line in diagnostics)),
            ConfigEntry(key=REFRESH_DIAGNOSTICS, type=ConfigEntryType.ACTION,
                        label="Refresh diagnostics", action=REFRESH_DIAGNOSTICS, action_label="Refresh diagnostics"),
            ConfigEntry(key="native_timing_heading", type=ConfigEntryType.DIVIDER,
                        label="Family Room TV streaming delay"),
            ConfigEntry(key="native_timing_status", type=ConfigEntryType.LABEL, label=status + (
                "\n\nMeasures from TV audio capture to Music Assistant's playback schedule. "
                "Family Room picture and ARC speaker timing are unavailable."
            )),
            ConfigEntry(key=REFRESH, type=ConfigEntryType.ACTION, label="Measure streaming delay",
                        action=REFRESH, action_label="Measure streaming delay"),
            *((ConfigEntry(key="native_timing_history", type=ConfigEntryType.LABEL,
                           label="**Recent estimates for this stream**\n\n" + history),) if history else ()),
            ConfigEntry(key="native_drift_heading", type=ConfigEntryType.DIVIDER, label="Streaming drift"),
            ConfigEntry(key="native_drift_status", type=ConfigEntryType.LABEL, label=drift_status),
            *(ConfigEntry(key=key, type=ConfigEntryType.ACTION, label=title, action=key, action_label=title)
              for key, title in drift_actions),
            ConfigEntry(key="validation_heading", type=ConfigEntryType.DIVIDER, label="LAN validation"),
            ConfigEntry(key=validation.PLAYER, type=ConfigEntryType.STRING, required=False,
                        label="Authorized test player or group"),
            ConfigEntry(key=validation.RECEIVERS, type=ConfigEntryType.STRING, required=False,
                        multi_value=True, label="Receiver evidence mappings",
                        description="One protocol ID|TV entity|Android route entry per test output."),
            ConfigEntry(key=validation.YOUTUBE, type=ConfigEntryType.STRING, required=False,
                        label="Approved YouTube test watch link"),
            ConfigEntry(key=validation.LIVE, type=ConfigEntryType.STRING, required=False,
                        label="Approved YouTube TV test watch link"),
            ConfigEntry(key=validation.CORRECTION, type=ConfigEntryType.BOOLEAN, default_value=False,
                        label="Include the live buffer correction trial"),
            ConfigEntry(key="validation_status", type=ConfigEntryType.LABEL,
                        label=self._validation.summary()),
            *(ConfigEntry(key=key, type=ConfigEntryType.ACTION, label=title, action=key, action_label=title)
              for key, title in ((validation.START, "Run LAN validation"),
                                 (validation.CANCEL, "Cancel LAN validation"),
                                 ("refresh_fire_tv_validation", "Refresh validation status"))),
        )

    async def handle_config_action(self, action: str) -> tuple[ConfigEntry, ...]:
        if action in (validation.START, validation.CANCEL, validation.REPORT, "refresh_fire_tv_validation"):
            user = get_current_user()
            if user is not None and user.role != UserRole.ADMIN:
                raise InsufficientPermissions("Only a Music Assistant administrator may run LAN validation")
        if action == validation.START:
            if self._drift_task is not None:
                raise ActionUnavailable("Stop the current drift check before starting LAN validation")
            self._validation.start()
            return await self.get_config_entries()
        if action == validation.CANCEL:
            await self._validation.cancel()
            return await self.get_config_entries()
        if action == "refresh_fire_tv_validation":
            return await self.get_config_entries()
        if action == validation.REPORT:
            return (ConfigEntry(key=validation.REPORT, type=ConfigEntryType.LABEL,
                                label=json.dumps(self._validation.result)),)
        if action in (START_DRIFT, STOP_DRIFT) and self._validation.task and not self._validation.task.done():
            raise ActionUnavailable("LAN validation owns its drift check while it is running")
        if action == REFRESH_DIAGNOSTICS:
            await self._refresh_tv_diagnostics()
            return await self.get_config_entries()
        if action == START_DRIFT:
            path = await self._active_path()
            if self._drift_task is None and path is not None:
                monitor = self._drift_monitor = DriftMonitor(path.output_name, path.identity)
                self._drift_task = asyncio.create_task(self._monitor_drift(path, monitor))
            return await self.get_config_entries()
        if action == STOP_DRIFT:
            await self._stop_drift_monitor()
            return await self.get_config_entries()
        if action == REFRESH_DRIFT:
            return await self.get_config_entries()
        if action != REFRESH:
            raise ActionUnavailable("Unknown Fire TV native timing action")
        if self._timing_lock.locked():
            return await self.get_config_entries()
        path = await self._active_path()
        if path is not None and not self._timing_lock.locked():
            await self._measure(path)
        return await self.get_config_entries()

    async def _measure(self, path: LivePath) -> tuple[bool, int | None]:
        """Measure one window and discard it if the active playback has changed."""
        async with self._timing_lock:
            current = await self._active_path()
            if current is None or current.identity != path.identity:
                return False, None
            if self._identity != path.identity:
                self._readings.clear()
                self._identity = path.identity
            self._status = "Measuring the active stream."
            delay = None
            try:
                # Snapshot an existing capture window, then wait for its scheduled copy.
                window = capture_window(path.bridge, path.stream.now_us())
                if window is not None:
                    delay = await self._match(path, window)
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass
            except asyncio.CancelledError:
                self._status = "Measurement stopped."
                raise
            latest = await self._active_path()
            if latest is None or latest.identity != path.identity:
                return False, None
            if delay is None:
                self._status = "No reliable match. Try again during continuous, varied program audio."
            else:
                self._status = f"Scheduled output · {ui_text(path.output_name)}"
                self._readings.append((path.identity, monotonic(), delay))
            return True, delay

    async def _monitor_drift(self, path: LivePath, monitor: DriftMonitor) -> None:
        feedback = (
            BufferFeedback(path) if self.config.get_value(ENABLE_BUFFER_CORRECTION) is True
            and self.config.get_value(HANDOFF_SOURCE_ID) == path.source.client_id
            and isinstance(path.bridge, AdjustableSourceBridge) else None
        )
        self._feedback = feedback
        try:
            async with asyncio.timeout(DRIFT_DURATION_SECONDS):
                while True:
                    started = monotonic()
                    same_stream, delay = await self._measure(path)
                    if not same_stream:
                        monitor.outcome = "Monitoring ended. The stream stopped or changed."
                        return
                    monitor.observe(delay, monotonic())
                    if feedback is not None:
                        previous_reason = feedback.reason
                        feedback.observe(delay, monitor.baseline_us, monitor.confirmed_shift_us())
                        if feedback.reason != previous_reason:
                            self.logger.info("Fire TV buffer target %d ms. %s",
                                             feedback.bridge.target_ms, feedback.reason)
                    await asyncio.sleep(max(0.0, started + DRIFT_INTERVAL_SECONDS - monotonic()))
        except TimeoutError:
            monitor.outcome = "Monitoring completed."
        except asyncio.CancelledError:
            monitor.outcome = "Monitoring stopped."
            raise
        except Exception as error:
            monitor.outcome = "Monitoring ended because timing data became unavailable."
            LOGGER.warning("Fire TV drift monitoring ended with %s", type(error).__name__)
        finally:
            if feedback is not None:
                if path.source.generation == path.generation and path.source.bridge is feedback.bridge:
                    previous_target = feedback.bridge.target_ms
                    feedback.bridge.restore_target()
                    if feedback.bridge.target_ms != previous_target:
                        self.logger.info("Fire TV monitoring ended. Restored input buffer target to %d ms.",
                                         feedback.bridge.target_ms)
                self._feedback = None
            self._drift_task = None

    async def _stop_drift_monitor(self) -> None:
        if (task := self._drift_task) is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if self._drift_task is task:  # A task canceled before its first tick never enters finally.
                self._drift_task = None
                if self._drift_monitor is not None:
                    self._drift_monitor.outcome = "Monitoring stopped."

    async def unload(self, is_removed: bool = False) -> None:
        await self._validation.cancel()
        await self._stop_drift_monitor()
        if self._unregister_handoff is not None:
            self._unregister_handoff()
            self._unregister_handoff = None

    async def _match(self, path: LivePath, window: Window, *, allow_group: bool = False) -> int | None:
        # This range is deliberately bounded. Wait until plausible competing hits have
        # been committed before accepting a peak, with no extra stream or reader.
        deadline = window.start_us + MAX_DELAY_US + WINDOW_BINS * BIN_US
        samples: dict[int, Window] = {}
        for _ in range(12):
            latest, _ = await self._inspect_feed(allow_group=True) if allow_group else (await self._active_path(), [])
            if latest is None or latest.identity != path.identity:
                return None
            history = path.playback._history
            read_scheduled_energy(history, window.start_us, samples)
            if history and history[-1].start_time_us + history[-1].duration_us >= deadline:
                break
            if path.stream.now_us() >= deadline:
                break
            await asyncio.sleep(0.25)
        return find_delay(window, contiguous_spans(samples))
