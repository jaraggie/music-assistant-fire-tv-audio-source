"""Bounded Fire TV LAN checks using device evidence and owned Music Assistant sessions."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import re
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, PlaybackState
from music_assistant_models.errors import ActionUnavailable

from . import FAMILY

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .native_timing import LivePath, NativeTimingProvider, Window

START = "start_fire_tv_validation"
CANCEL = "cancel_fire_tv_validation"
REPORT = "fire_tv_validation_report"
PLAYER = "validation_player"
RECEIVERS = "validation_receivers"
YOUTUBE = "validation_youtube_program"
LIVE = "validation_youtube_tv_program"
CORRECTION = "validation_check_correction"
APPS = {"youtube": "com.amazon.firetv.youtube", "youtube_tv": "com.amazon.firetv.youtube.tv"}
MAX_RUN_SECONDS = 255
ROOMS = {"media_player.kitchen_tv_session", "media_player.game_room_cube_session"}
IDLE_PACKAGE = "com.amazon.tv.launcher"


class Blocked(Exception):
    """A required readiness check was unavailable."""


@dataclass(frozen=True)
class Receiver:
    protocol: str
    entity: str
    route: int


def source_context_safe(foreground: str | None, playing: bool | None,
                        *, owned_package: str | None = None) -> bool:
    """Allow only an idle launcher or the test app already opened by this run."""
    if type(playing) is not bool:
        return False
    if owned_package is not None:
        return foreground == owned_package
    return foreground == IDLE_PACKAGE and playing is False


def correlation_metadata(tv_session: tuple[int, int], selection_id: str | None,
                         outputs: list[str]) -> dict[str, Any]:
    """Return stable report references without exporting opaque session identifiers."""
    boot_count, consent_started_ms = tv_session
    tv_ref = sha256(f"{boot_count}:{consent_started_ms}".encode()).hexdigest()[:16]
    selection_ref = (sha256(selection_id.encode()).hexdigest()[:16]
                     if isinstance(selection_id, str) and selection_id else None)
    return {"tv_session_ref": tv_ref, "source_selection_ref": selection_ref,
            "outputs": list(outputs)}


def config_entries(status: str) -> tuple[ConfigEntry, ...]:
    """Group LAN validation controls under Music Assistant's Advanced settings."""
    entries = [
        ConfigEntry(key="validation_heading", type=ConfigEntryType.DIVIDER,
                    label="Advanced · LAN validation", advanced=True),
        ConfigEntry(key=PLAYER, type=ConfigEntryType.STRING, required=False,
                    label="Authorized test player or group", advanced=True),
        ConfigEntry(key=RECEIVERS, type=ConfigEntryType.STRING, required=False,
                    multi_value=True, label="Receiver evidence mappings",
                    description="One protocol ID|TV entity|Android route entry per test output.",
                    advanced=True),
        ConfigEntry(key=YOUTUBE, type=ConfigEntryType.STRING, required=False,
                    label="Approved YouTube test watch link", advanced=True),
        ConfigEntry(key=LIVE, type=ConfigEntryType.STRING, required=False,
                    label="Approved YouTube TV test watch link", advanced=True),
        ConfigEntry(key=CORRECTION, type=ConfigEntryType.BOOLEAN, default_value=False,
                    label="Include the live buffer correction trial", advanced=True),
        ConfigEntry(key="validation_status", type=ConfigEntryType.LABEL,
                    label=status, advanced=True),
    ]
    entries.extend(
        ConfigEntry(key=key, type=ConfigEntryType.ACTION, label=title, action=key,
                    action_label=title, advanced=True)
        for key, title in ((START, "Run LAN validation"),
                           (CANCEL, "Cancel LAN validation"),
                           ("refresh_fire_tv_validation", "Refresh validation status"))
    )
    return tuple(entries)


class ValidationRun:
    def __init__(self, provider: NativeTimingProvider) -> None:
        self.provider = provider
        self.mass = provider.mass
        self.task: asyncio.Task[None] | None = None
        self.result: dict[str, Any] = {}

    def start(self) -> None:
        if self.task and not self.task.done():
            raise ActionUnavailable("A Fire TV validation run is already active")
        self.run_id = uuid4().hex
        self.started = monotonic()
        self.result = {"run": self.run_id, "status": "running", "cases": [],
                       "cleanup": "pending", "acoustic_playback": "unmeasured"}
        self.task = asyncio.create_task(self._run())

    async def cancel(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            if self.result.get("status") == "running":
                self.result.update(status="canceled", cleanup="no_changes")

    def summary(self) -> str:
        if not self.result:
            return "No validation run has been started."
        return "\n\n".join([
            f"**Validation** · {self.result['status'].capitalize()}",
            *([self.result['reason']] if self.result.get('reason') else []),
            *(f"- {case['case']} · {case['status']} · {case['stage']}"
              + (f" · {case['reason']}" if case.get('reason') else "") for case in self.result['cases']),
            f"**Cleanup** · {self.result['cleanup']}",
        ])

    async def _run(self) -> None:
        self.owner = None
        self.owner_id = None
        self.armed: list[Receiver] = []
        self.unregister = None
        self.case: dict[str, Any] | None = None
        try:
            async with asyncio.timeout(MAX_RUN_SECONDS):
                await self._configure()
                await self._case("readiness", self._preflight)
                ordinary = await self._independent_case("ordinary YouTube", lambda: self._play_case("youtube"))
                live = await self._independent_case("YouTube TV", lambda: self._play_case("youtube_tv"))
                if ordinary and live:
                    await self._independent_case("same-selection handoff", self._handoff)
                else:
                    self.result['cases'].append({'case': 'same-selection handoff', 'status': 'blocked',
                        'stage': 'prerequisites', 'reason': 'Both apps must play independently first'})
                if ordinary:
                    await self._independent_case("source loss and reconnect", self._reconnect)
                if self.check_correction:
                    if ordinary:
                        await self._independent_case("live buffer correction", self._correction)
                    else:
                        self.result['cases'].append({'case': 'live buffer correction', 'status': 'blocked',
                            'stage': 'prerequisites', 'reason': 'Verified ordinary YouTube playback is required'})
                statuses = {case['status'] for case in self.result['cases']}
                self.result['status'] = 'failed' if 'failed' in statuses else 'blocked' if 'blocked' in statuses else 'passed'
        except Blocked as error:
            self._end_case('blocked', str(error))
        except TimeoutError:
            self._end_case('failed', 'Run deadline expired')
        except asyncio.CancelledError:
            self._end_case('canceled', 'Operator canceled the run')
        except Exception:
            self._end_case('failed', 'Device or Music Assistant request failed')
        finally:
            try:
                await self._cleanup()
            finally:
                self.result['elapsed_ms'] = self._elapsed()

    def _elapsed(self) -> int:
        return round((monotonic() - self.started) * 1000)

    def _stage(self, stage: str) -> None:
        if self.case is not None and self.case['stage'] != stage:
            elapsed_ms = self._elapsed()
            self.case.update(stage=stage, elapsed_ms=elapsed_ms)
            self.case['timeline'].append({'stage': stage, 'elapsed_ms': elapsed_ms})

    async def _case(self, name: str, action: Callable[[], Awaitable[None]]) -> None:
        self.case = {'case': name, 'status': 'running', 'stage': 'starting', 'elapsed_ms': self._elapsed(),
                     'timeline': []}
        self.result['cases'].append(self.case)
        await action()
        self.case.update(status='passed', elapsed_ms=self._elapsed())
        self.case = None

    async def _independent_case(self, name: str, action: Callable[[], Awaitable[None]]) -> bool:
        try:
            await self._case(name, action)
        except Blocked as error:
            self._end_case('blocked', str(error))
        except (RuntimeError, TimeoutError):
            self._end_case('failed', 'Playback transition or safety check failed')
        else:
            return True
        finally:
            if self._owned():
                await self._stop(verify_arc=False)
                await self._wait(self._capture_idle, 10, 'The prior capture did not release safely')
        self.case = None
        return False

    def _end_case(self, state: str, reason: str) -> None:
        self.result.update(status=state, reason=reason)
        if self.case is not None:
            self.case.update(status=state, reason=reason, elapsed_ms=self._elapsed())

    async def _configure(self) -> None:
        config = self.provider.config
        self.player_id = config.get_value(PLAYER)
        self.programs = {"youtube": config.get_value(YOUTUBE), "youtube_tv": config.get_value(LIVE)}
        self.check_correction = config.get_value(CORRECTION) is True
        rows = config.get_value(RECEIVERS)
        if not isinstance(self.player_id, str) or not self.player_id or not all(self.programs.values()):
            raise Blocked('Select an authorized output and configure both approved test programs')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
            raise Blocked('Configure device feedback for every test output')
        self.receivers = []
        for row in rows:
            if not isinstance(row, str):
                raise Blocked('Invalid receiver mapping')
            fields = row.split('|')
            if len(fields) != 3 or fields[1] not in ROOMS or re.fullmatch(r'\d{1,2}', fields[2]) is None:
                raise Blocked('Use protocol ID, authorized TV entity, and numeric Android route')
            self.receivers.append(Receiver(fields[0], fields[1], int(fields[2])))
        if any(len({getattr(r, field) for r in self.receivers}) != len(rows) for field in ('protocol', 'entity')):
            raise Blocked('Each output and receiver must be unique')
        sendspin = self.mass.get_provider('sendspin')
        self.sources = sendspin.sources if sendspin else None
        if self.sources is None:
            raise Blocked('Sendspin is unavailable')
        entries = [item for item in await self.sources.get_audio_sources()
                   if item.name == 'Family Room TV | FireTV Feed']
        if len(entries) != 1:
            raise Blocked('One paired Family Room feed must be available after Android approval')
        self.feed = entries[0]
        self.result['server_version'] = self.mass.version
        self.result['provider_revision'] = 'unattended-validator-v1'
        self.output_ids = [receiver.protocol for receiver in self.receivers]
        self.result['outputs'] = self.output_ids

    async def _device(self, target: str, operation: str, **data: str) -> dict:
        hass = self.mass.get_provider('hass')
        if hass is None:
            raise Blocked('Home Assistant is unavailable')
        try:
            async with asyncio.timeout(12):
                result = await hass.hass.send_command('call_service', domain='fire_tv_snapshot',
                    service='audio_pilot_validation_device',
                    service_data={'target': target, 'operation': operation, **data}, return_response=True)
        except Exception:
            raise Blocked(f'LAN device feedback unavailable during {operation}') from None
        return result.get('response', result) if isinstance(result, dict) else {}

    async def _preflight(self) -> None:
        self._stage('Android approval')
        tv = await self.provider._read_scope()
        if not tv.get('grant_active'):
            raise Blocked('A valid Android approval is required at the source TV')
        if tv.get('recorder_active') is not False:
            raise Blocked('The source TV is already in use or its capture state is unknown')
        self.grant = (tv.get('boot_count'), tv.get('consent_session_started_ms'))
        if any(value is None for value in self.grant):
            raise Blocked('TV session identity is unavailable')
        context = await self._device(FAMILY, 'readiness')
        if not source_context_safe(context.get('foreground'), context.get('playing')):
            raise Blocked('The source TV is busy or not at its idle launcher; leave its current session alone')
        self.media_owned = False
        self.media_app = None
        self.result.update(correlation_metadata(self.grant, None, self.output_ids))
        self._stage('ARC route and idle outputs')
        self.arc = await self._device(FAMILY, 'arc')
        if self.arc.get('route') != 'arc' or self.arc.get('muted') is not False:
            raise Blocked('The expected Family Room ARC route is unavailable or muted')
        self._require_idle_outputs()
        self._stage('receiver telemetry readiness')
        source_version = await self._device(FAMILY, 'version')
        if not source_version:
            raise Blocked('Source companion version could not be verified')
        self.result['device_revisions'] = {'source': source_version, 'receivers': []}
        for receiver in self.receivers:
            version = await self._device(receiver.entity, 'version')
            if not version:
                raise Blocked('Receiver version could not be verified')
            self.result['device_revisions']['receivers'].append(version)
            self.armed.append(receiver)
            reply = await self._device(receiver.entity, 'arm', run=self.run_id)
            if reply.get('accepted') is not True:
                raise Blocked('An authorized receiver does not provide the evidence endpoint')
        if self.provider._unregister_handoff is None:
            from music_assistant.providers.sendspin.source_controls import SourceHandoff

            self.unregister = self.sources.register_source_handoff(self.feed.item_id,
                SourceHandoff(lambda: self.provider._identify_capture(self.feed.item_id),
                              self.provider._await_handoff))
        elif self.provider.config.get_value('native_server_handoff_client_id') != self.feed.item_id:
            raise Blocked('Handoff is registered for another source')

    def _require_idle_outputs(self) -> None:
        players = self.mass.players
        player = players.get_player(self.player_id)
        if (player is None or not player.available or not player.enabled
                or player.synced_to or player.active_group):
            raise Blocked('Select an available standalone player or an idle group')
        ids = set(player.group_members or ()) | set(player.static_group_members or ()) | {self.player_id}
        for player_id in ids:
            member = players.get_player(player_id)
            if (member is None or not member.available or not member.enabled
                    or member.playback_state != PlaybackState.IDLE):
                raise Blocked('A selected output is busy or unavailable')
            if players.audio_sources.get(player_id) is not None:
                raise Blocked('A selected output belongs to another source')
        configured = {receiver.protocol for receiver in self.receivers}
        selected = {protocol.protocol_id for key in ids
                    if (member := players.get_player(key)) is not None
                    and (protocol := member.own_protocol) is not None
                    and protocol.provider.domain == 'sendspin'}
        if selected != configured:
            raise Blocked('The authorized receiver list does not match the idle destination')

    async def _open(self, app: str) -> None:
        self._stage('open approved program')
        if not self._owned():
            if self.sources._get_session(self.feed.item_id) is not None or not await self._capture_idle():
                raise Blocked('Family Room is already in use or its capture state is unknown')
        context = await self._device(FAMILY, 'readiness')
        if not source_context_safe(context.get('foreground'), context.get('playing'),
                                   owned_package=self.media_app if self.media_owned else None):
            raise Blocked('The source TV session changed; leaving it untouched')
        if (await self._device(FAMILY, 'open', app=app, media=self.programs[app])).get('accepted') is not True:
            raise Blocked('The TV app could not open the configured test program')
        self.media_owned = True
        self.media_app = APPS[app]
        await self._wait(lambda: self._foreground(app), 12, 'Expected TV app did not come to the foreground')
        self._stage('wait for local TV playback')
        await self._wait(lambda: self._local_playing(app), 12, 'The TV did not report an active local media session')

    async def _foreground(self, app: str) -> bool:
        return (await self._device(FAMILY, 'activity')).get('foreground') == APPS[app]

    async def _local_playing(self, app: str) -> bool:
        return (await self._device(FAMILY, 'playback', app=app)).get('playing') is True

    async def _select(self) -> None:
        self._stage('Music Assistant selection')
        players = self.mass.players
        async with players.get_group_and_player_lock(self.player_id):
            self._require_idle_outputs()
            try:
                await players.select_source(self.player_id, self.feed.uri)
            finally:
                possible = players.audio_sources.get(self.player_id)
                if possible is not None and possible.source_id == self.feed.item_id:
                    self.owner = possible
                    self.owner_id = possible.playback_session_id
        if self.owner is None:
            raise Blocked('Music Assistant did not establish the requested source selection')
        self.result['source_selection_ref'] = correlation_metadata(
            self.grant, self.owner_id, self.output_ids
        )['source_selection_ref']

    def _owned(self) -> bool:
        return (self.owner is not None and self.owner.playback_session_id == self.owner_id
                and self.mass.players.audio_sources.get(self.player_id) is self.owner)

    async def _stop(self, *, verify_arc: bool = True) -> None:
        if self._owned():
            player_id = self.owner.player_id
            await self.mass.players.deselect_source(player_id, provider_instance_id=self.owner.provider_instance_id,
                source_id=self.owner.source_id, playback_session_id=self.owner_id)
            if self._owned():
                raise RuntimeError('Owned selection remained after stop')
        self.owner = None
        self.owner_id = None
        if verify_arc:
            if await self._device(FAMILY, 'arc') != self.arc:
                raise RuntimeError('ARC route, volume or mute changed during sharing')

    async def _play_case(self, app: str) -> None:
        await self._open(app)
        await self._select()
        await self._verify(app)
        if app == 'youtube':
            self._stage('pause and verified resume')
            if not self._owned() or (await self._device(FAMILY, 'pause', app=app)).get('accepted') is not True:
                raise Blocked('The selected app could not be paused')
            await self._wait(self._playback_paused, 8, 'Pause did not reach the active Fire TV feed')
            if (await self._device(FAMILY, 'resume', app=app)).get('accepted') is not True:
                raise Blocked('The selected app could not be resumed')
            if not self._owned():
                await self._select()
            await self._verify(app)
        self._stage('stop and release')
        await self._stop()
        await self._wait(self._capture_idle, 10, 'Capture did not release after stopping')
        await self._wait(lambda: self._local_playing(app), 5, 'Local TV playback did not continue after stop')

    async def _capture_idle(self) -> bool:
        return (await self.provider._read_scope()).get('recorder_active') is False

    async def _playback_paused(self) -> bool:
        if self.media_app is None:
            return False
        playback = await self._device(FAMILY, 'playback', app=('youtube_tv'
                                                               if self.media_app == APPS['youtube_tv']
                                                               else 'youtube'))
        return playback.get('active') is True and playback.get('playing') is False

    async def _handoff(self) -> None:
        await self._open('youtube')
        await self._select()
        before, epochs = await self._verify('youtube')
        await self._open('youtube_tv')
        self._stage('handoff under the same selection')
        generation, _ = await self._verify('youtube_tv', before=before, previous_epochs=epochs)
        if generation == before or not self._owned():
            raise Blocked('The new app did not play on the original selection')
        self._stage('stop and release')
        await self._stop()
        await self._wait(self._capture_idle, 10, 'Handoff capture did not release after stopping')
        await self._wait(lambda: self._local_playing('youtube_tv'), 5,
                         'Local YouTube TV playback did not continue after stop')

    async def _reconnect(self) -> None:
        await self._open('youtube')
        await self._select()
        generation, _ = await self._verify('youtube')
        self._stage('source loss and reconnect')
        if (await self._device(FAMILY, 'home', app='youtube')).get('accepted') is not True:
            raise Blocked('Could not exercise source loss on the expected app')
        await self._wait(self._capture_idle, 12, 'The lost source did not release its recorder')
        await self._stop()
        await self._open('youtube')
        await self._select()
        await self._verify('youtube', before=generation)
        await self._stop()
        await self._wait(self._capture_idle, 10, 'Reconnected capture did not release')

    async def _verify(self, app: str, before: str | None = None,
                      previous_epochs: dict[str, int] | None = None) -> tuple[str, dict[str, int]]:
        self._stage('wait for verified Fire TV capture')
        return await self._wait(lambda: self._audio(app, before, previous_epochs), 28,
                               'Matching rendered audio did not verify before the deadline')

    async def _wait(self, check: Callable[[], Awaitable[Any]], seconds: int, reason: str) -> Any:
        try:
            async with asyncio.timeout(seconds):
                while True:
                    result = await check()
                    if result:
                        return result
                    await asyncio.sleep(0.6)
        except TimeoutError:
            raise Blocked(reason) from None

    async def _audio(self, app: str, before: str | None, previous_epochs: dict[str, int] | None):
        from .native_timing import capture_window

        if not self._owned():
            raise Blocked('The original Music Assistant selection ended')
        tv = await self.provider._read_scope()
        if tv.get('grant_active') is False or (tv and (tv.get('boot_count'), tv.get('consent_session_started_ms')) != self.grant):
            raise Blocked('The TV approval or power-on session changed')
        generation = tv.get('generation_ref')
        if (tv.get('state') != 'verified_pcm' or tv.get('source_package') != APPS[app]
                or not generation or generation == before):
            return None
        if self.case['stage'] == 'wait for verified Fire TV capture':
            self._stage('wait for matching scheduled Sendspin audio')
        path, _ = await self.provider._inspect_feed(allow_group=True)
        if path is None or path.source.owner_player_id != self.player_id:
            return None
        if {item.client_id for item in path.output.api.group.clients} != {r.protocol for r in self.receivers}:
            raise Blocked('The output group changed during the run')
        capture = capture_window(path.bridge, path.stream.now_us())
        if capture is None:
            return None
        estimated = await self.provider._match(path, capture, allow_group=True)
        if estimated is None:
            return None
        self._stage('wait for matching audio at every receiver')
        try:
            async with asyncio.timeout(4):
                while not (verified := await self._renderer_matches(path, capture, previous_epochs)):
                    if not self._owned():
                        return None
                    await asyncio.sleep(0.35)
        except TimeoutError:
            return None
        now_tv = await self.provider._read_scope()
        if not self._owned() or now_tv.get('generation_ref') != generation:
            return None
        if await self._device(FAMILY, 'arc') != self.arc:
            raise RuntimeError('ARC route or volume changed')
        if not await self._local_playing(app):
            return None
        self.case.update(capture_generation=generation, scheduled_delay_ms=round(estimated / 1000),
                         verified_receivers=len(verified),
                         renderer_delay_ms=[round(delay / 1000) for _, delay in verified.values()],
                         tv_session_ref=self.result.get('tv_session_ref'),
                         source_selection_ref=self.result.get('source_selection_ref'),
                         outputs=self.output_ids,
                         arc=self.arc, local_playback='playing',
                         source_dropped_chunks=now_tv.get('dropped_network_chunks'),
                         sendspin_underruns=getattr(path.bridge, 'underruns', None),
                         elapsed_ms=self._elapsed())
        self._stage('receiver audio verified')
        return generation, {protocol: epoch for protocol, (epoch, _) in verified.items()}

    async def _renderer_matches(self, path: LivePath, capture: Window, previous: dict[str, int] | None):
        async def observe(receiver):
            start = path.stream.now_us()
            sample = await self._device(receiver.entity, 'sample', run=self.run_id)
            end = path.stream.now_us()
            return sample, end, end - start

        samples = await asyncio.gather(*(observe(r) for r in self.receivers))
        evidence = {}
        for receiver, (sample, now_us, elapsed) in zip(self.receivers, samples, strict=True):
            if not sample or sample.get('route') != receiver.route:
                return None
            epoch = sample.get('epoch')
            if previous is not None and (type(epoch) is not int or epoch <= previous[receiver.protocol]):
                return None
            delay = rendered_delay(capture, {**sample, 'request_elapsed_us': elapsed}, now_us)
            if delay is None:
                return None
            evidence[receiver.protocol] = (epoch, delay)
        return evidence

    async def _correction(self) -> None:
        if (len(self.receivers) != 1 or not self.provider.config.get_value('enable_native_buffer_correction')
                or self.provider.config.get_value('native_server_handoff_client_id') != self.feed.item_id):
            raise Blocked('Live correction requires one receiver and explicit opt-in for this source')
        await self._open('youtube')
        await self._select()
        await self._verify('youtube')
        path, _ = await self.provider._inspect_feed()
        self._stage('measured live buffer adjustment')
        if path is None:
            raise Blocked('No eligible playback path for correction')
        from .native_timing import DriftMonitor

        monitor = DriftMonitor(path.output_name, path.identity)
        self.provider._drift_monitor = monitor
        task = asyncio.create_task(self.provider._monitor_drift(path, monitor))
        self.provider._drift_task = task
        try:
            await self._wait(self._accepted_correction, 95, 'No qualified correction step during the live run')
            await self._verify('youtube')
            self.case['verified_adjustment'] = True
        finally:
            await self.provider._stop_drift_monitor()
        await self._stop()

    async def _accepted_correction(self) -> bool:
        if not self._owned() or self.provider._drift_task is None:
            raise Blocked('Live correction monitoring ended before a step verified')
        feedback = self.provider._feedback
        return feedback is not None and feedback.reason.startswith('Accepted the ')

    async def _cleanup(self) -> None:
        ok = True
        try:
            async with asyncio.timeout(18):
                try:
                    owned = self._owned()
                    await self._stop(verify_arc=False)
                    if owned:
                        await self._wait(self._capture_idle, 9, 'Capture release could not be verified')
                except Exception:
                    ok = False
                for receiver in reversed(self.armed):
                    try:
                        result = await self._device(receiver.entity, 'disarm', run=self.run_id)
                        ok &= result.get('accepted') is True
                    except Exception:
                        ok = False
        except TimeoutError:
            ok = False
        finally:
            if self.unregister is not None:
                self.unregister()
            self.result['cleanup'] = 'verified' if ok else 'unverified'
            if not ok and self.result['status'] == 'passed':
                self.result.update(status='failed', reason='Cleanup could not be verified')


def rendered_delay(capture: Window, report: dict, now_us: int) -> int | None:
    """Match the source window to frames already consumed by the device renderer."""
    from .native_timing import STEP_US, Window, contiguous_spans, find_delay

    age = report.get('head_age_us', -1)
    request = report.get('request_elapsed_us', -1)
    rate = report.get('sample_rate')
    if not 0 <= request <= 700_000 or not 0 <= age <= 1_000_000 or rate not in (44100, 48000, 96000):
        return None
    windows = {}
    for window in report.get('windows', []):
        if window['end_frame'] > report['head_frame']:
            return None
        end_age = (report['head_frame'] - window['end_frame']) * 1_000_000 // rate
        levels = tuple(window['levels'])
        start = now_us - age - request // 2 - end_age - STEP_US * len(levels)
        windows[start] = Window(start, levels)
    return find_delay(capture, contiguous_spans(windows))
