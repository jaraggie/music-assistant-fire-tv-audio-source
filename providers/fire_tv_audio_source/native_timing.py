"""Passive timing estimates for the native Fire TV Sendspin feed."""

from __future__ import annotations

import asyncio
from array import array
from collections import deque
from dataclasses import dataclass
from math import isfinite, sqrt
from sys import byteorder
from time import monotonic

from music_assistant.models.plugin import PluginProvider
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import ActionUnavailable

from . import NATIVE_TIMING_ONLY

FAMILY_FEED_NAME = "Family Room TV | FireTV Feed"
REFRESH = "sample_native_fire_tv_timing"
WINDOW_BINS = 36
STEP_US = 5_000
BIN_US = 2 * STEP_US
MAX_DELAY_US = 3_000_000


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
    output_name: str

    @property
    def identity(self) -> tuple:
        return id(self.source), self.generation, id(self.bridge), id(self.stream)


class NativeTimingProvider(PluginProvider):
    """Show timing in Configuration for the existing native source."""

    def __init__(self, *args):
        super().__init__(*args)
        self._timing_lock = asyncio.Lock()
        self._readings = deque(maxlen=8)
        self._status = None
        self._identity = None

    async def get_audio_sources(self):
        """The timing panel does not own an audio source."""
        return []

    async def _active_path(self) -> LivePath | None:
        provider = self.mass.get_provider("sendspin")
        if provider is None:
            return None
        try:
            sources = provider.sources
            matches = [source for source in await sources.get_audio_sources()
                       if source.name == FAMILY_FEED_NAME]
            if len(matches) != 1:
                return None
            source = sources._get_session(matches[0].item_id)
            if source is None or source.bridge is None:
                return None
            output = self.mass.players.get_protocol(source.player_id)
            playback = output.playback_session
            stream = playback._push_stream
            details = playback._item_streamdetails
            clients = tuple(output.api.group.clients)
            if (not output.available or stream is None or stream.is_stopped or not stream.is_live
                    or details is None or details.item_id != source.client_id
                    or details.provider != provider.instance_id
                    or len(clients) != 1 or clients[0].client_id != output.protocol_id
                    or playback._announcement is not None):
                return None
            return LivePath(source, source.generation, source.bridge, playback, stream, output.name)
        except (AttributeError, TypeError, IndexError):
            # These read-only internals are version-dependent. Unsupported server builds
            # should leave timing unavailable and continue regular Sendspin playback.
            return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        path = await self._active_path()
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
        return (
            ConfigEntry(key=NATIVE_TIMING_ONLY, type=ConfigEntryType.BOOLEAN,
                        label="Native Sendspin diagnostics only", default_value=True, hidden=True),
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
        )

    async def handle_config_action(self, action: str) -> tuple[ConfigEntry, ...]:
        if action != REFRESH:
            raise ActionUnavailable("Unknown Fire TV native timing action")
        if self._timing_lock.locked():
            return await self.get_config_entries()
        async with self._timing_lock:
            path = await self._active_path()
            if path is not None:
                if self._identity != path.identity:
                    self._readings.clear()
                    self._identity = path.identity
                self._status = "Measuring the active stream."
                try:
                    # Snapshot an existing capture window, then wait for its scheduled copy.
                    window = capture_window(path.bridge, path.stream.now_us())
                    delay = await self._match(path, window) if window else None
                except (AttributeError, TypeError, ValueError, OverflowError):
                    delay = None
                latest = await self._active_path()
                if latest is not None and latest.identity == path.identity:
                    if delay is None:
                        self._status = "No reliable match. Try again during continuous, varied program audio."
                    else:
                        output = path.output_name.replace("\n", " ")
                        self._status = f"Scheduled output · {output}"
                        self._readings.append((path.identity, monotonic(), delay))
        return await self.get_config_entries()

    async def _match(self, path: LivePath, window: Window) -> int | None:
        # This range is deliberately bounded. Wait until plausible competing hits have
        # been committed before accepting a peak, with no extra stream or reader.
        deadline = window.start_us + MAX_DELAY_US + WINDOW_BINS * BIN_US
        samples: dict[int, Window] = {}
        for _ in range(12):
            latest = await self._active_path()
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
