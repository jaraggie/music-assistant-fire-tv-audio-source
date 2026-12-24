"""Music Assistant plugin exposing enabled Fire TV audio sources."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from music_assistant.models.plugin import PluginProvider
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType, ProviderFeature, StreamType
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError
from music_assistant_models.media_items import AudioSource, ProviderMapping
from music_assistant_models.media_items.audio_format import AudioFormat
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest


DOMAIN = "fire_tv_audio_source"
FAMILY = "media_player.family_room_tv_session"
NATIVE_TIMING_ONLY = "native_timing_only"
CONNECTED_SOURCES = "connected_sources"
ADVERTISED_DEVICE_NAME = "advertised_device_name"
PLAYER_NAME = "player_name"
PLAYER_NAME_WITH_FEED = "player_name_firetv_feed"
SOURCE_PREFIX = "fire_tv:"
READER_BASE = "http://127.0.0.1:8099"
SUPPORTED_FEATURES = {ProviderFeature.AUDIO_SOURCE}
SOURCE_ENTITY = re.compile(r"media_player\.[a-z0-9_]+\Z")


def connected_sources_entry(choices: list[ConfigValueOption], saved: Any) -> ConfigEntry:
    """Offer Fire TV capture sources in the native multi-select."""
    if not choices:
        return ConfigEntry(key=CONNECTED_SOURCES, type=ConfigEntryType.LABEL,
                           label="No Fire TV capture sources are available in Home Assistant.")
    enabled = [option.value for option in choices if not option.disabled]
    selected = [source for source in enabled if not isinstance(saved, list) or source in saved]
    return ConfigEntry(
        key=CONNECTED_SOURCES, type=ConfigEntryType.STRING, label="Connected players",
        description="Choose Fire TV feeds to list in Live sources.",
        value=selected, default_value=enabled, multi_value=True, required=False,
        options=choices,
    )


def advertised_device_name_entry(saved: Any) -> ConfigEntry:
    return ConfigEntry(
        key=ADVERTISED_DEVICE_NAME, type=ConfigEntryType.STRING, label="Advertised device name",
        value=PLAYER_NAME if saved == PLAYER_NAME else PLAYER_NAME_WITH_FEED,
        default_value=PLAYER_NAME_WITH_FEED,
        options=[
            ConfigValueOption(PLAYER_NAME_WITH_FEED, title="Player Name | FireTV Feed"),
            ConfigValueOption(PLAYER_NAME, title="Player Name"),
        ],
    )


def source_name(state: dict[str, Any], source: str) -> str:
    attributes = state.get("attributes") or {}
    return str(attributes.get("friendly_name") or source)


async def fire_tv_source_catalog(
    mass: MusicAssistant, pilot: bool
) -> dict[str, tuple[dict[str, Any], bool]]:
    """Discover Fire TV sessions and evaluate their capture configuration."""
    hass = mass.get_provider("hass")
    if hass is None:
        raise ProviderUnavailableError("Home Assistant provider is unavailable")
    states = await hass.get_states(domains=["media_player"])
    catalog = {}
    for state in states:
        entity_id = state.get("entity_id")
        if not isinstance(entity_id, str) or not SOURCE_ENTITY.fullmatch(entity_id):
            continue
        attributes = state.get("attributes") or {}
        if pilot:
            enabled = entity_id == FAMILY and attributes.get("audio_pilot_enabled") is True
        else:
            enabled = isinstance(attributes.get("audio_sharing"), dict) and not attributes.get("audio_sharing_error")
        fire_tv_session = (
            attributes.get("session_player_version") is not None
            and attributes.get("player_entity_id") == entity_id
        )
        if fire_tv_session or enabled:
            catalog[entity_id] = (state, bool(enabled))
    return catalog


async def connected_source_options(mass: MusicAssistant, pilot: bool) -> list[ConfigValueOption]:
    try:
        catalog = await fire_tv_source_catalog(mass, pilot)
    except (ProviderUnavailableError, TimeoutError):
        return []
    return [
        ConfigValueOption(source, title=source_name(state, source), disabled=not enabled,
                          disabled_reason=None if enabled else "Capture is not enabled for this Fire TV.")
        for source, (state, enabled) in sorted(catalog.items())
    ]


def source_item_id(source_entity: str) -> str:
    """Return the stable MA item id for one HA source entity."""
    if not SOURCE_ENTITY.fullmatch(source_entity):
        raise ValueError("invalid_fire_tv_source_entity")
    return SOURCE_PREFIX + source_entity


def source_entity(item_id: str) -> str:
    """Resolve an MA item id without accepting arbitrary URLs or entities."""
    if not isinstance(item_id, str) or not item_id.startswith(SOURCE_PREFIX):
        raise MediaNotFoundError("Unknown Fire TV audio source")
    value = item_id.removeprefix(SOURCE_PREFIX)
    if not SOURCE_ENTITY.fullmatch(value):
        raise MediaNotFoundError("Unknown Fire TV audio source")
    return value


def stream_path(source: str) -> str:
    """Return the source-scoped loopback reader path."""
    return "/fire-tv/" + source.removeprefix("media_player.") + ".mp3"


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider."""
    # A disabled MA provider cannot save its reconfigure flow before first load.
    # The native release therefore starts safely in diagnostics mode when the option is absent.
    if config.get_value(NATIVE_TIMING_ONLY) is not False:
        from .native_timing import NativeTimingProvider

        return NativeTimingProvider(mass, manifest, config, set())
    if config.get_value("family_room_pilot") is True:
        from .pilot import FamilyRoomPilotProvider

        return FamilyRoomPilotProvider(mass, manifest, config, SUPPORTED_FEATURES)
    return FireTvAudioSourceProvider(mass, manifest, config, SUPPORTED_FEATURES)


class FireTvAudioSourceProvider(PluginProvider):
    """One MA source item per explicitly enabled Fire TV."""

    _pilot_mode = False

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._selection_lock = asyncio.Lock()
        self._sessions: dict[str, tuple[str, str]] = {}
        self._active_source: str | None = None
        self._owns_activation = False

    async def get_config_entries(self) -> tuple[Any, ...]:
        """The source catalog comes from HA integration state, not provider secrets."""
        return (
            ConfigEntry(key="family_room_pilot", type=ConfigEntryType.BOOLEAN,
                        label="Use the Family Room capture pilot", default_value=False),
            connected_sources_entry(await connected_source_options(self.mass, self._pilot_mode),
                                    self.get_config_value(CONNECTED_SOURCES)),
            advertised_device_name_entry(self.get_config_value(ADVERTISED_DEVICE_NAME)),
        )

    def _hass_provider(self):
        provider = self.mass.get_provider("hass")
        if provider is None:
            raise ProviderUnavailableError("Home Assistant provider is unavailable")
        return provider

    async def _source_states(self) -> dict[str, dict[str, Any]]:
        """Read source state without calling a service or opening consent."""
        catalog = await fire_tv_source_catalog(self.mass, self._pilot_mode)
        saved = self.get_config_value(CONNECTED_SOURCES)
        return {source: state for source, (state, enabled) in catalog.items()
                if enabled and state.get("state") != "unavailable"
                and (not isinstance(saved, list) or source in saved)}

    def _advertised_source_name(self, state: dict[str, Any], source: str) -> str:
        name = source_name(state, source)
        if self.get_config_value(ADVERTISED_DEVICE_NAME) == PLAYER_NAME:
            return name
        return f"{name} | FireTV Feed"

    async def _source_state(self, source: str) -> dict[str, Any]:
        state = (await self._source_states()).get(source)
        if state is None:
            raise MediaNotFoundError("Fire TV audio source is disabled or unavailable")
        return state

    async def get_audio_sources(self) -> list[AudioSource]:
        """List only enabled, available Fire TV sources."""
        sources = []
        for source, state in sorted((await self._source_states()).items()):
            item_id = source_item_id(source)
            audio_format = AudioFormat(content_type=ContentType.MP3)
            sources.append(
                AudioSource(
                    item_id=item_id,
                    provider=self.instance_id,
                    name=self._advertised_source_name(state, source),
                    provider_mappings={
                        ProviderMapping(
                            item_id=item_id,
                            provider_domain=self.domain,
                            provider_instance=self.instance_id,
                            audio_format=audio_format,
                        )
                    },
                    can_play_pause=False,
                    can_seek=False,
                    can_next_previous=False,
                    exclusive=True,
                    can_initiate=True,
                    allow_external_trigger=False,
                )
            )
        logger = getattr(self, "logger", None)
        if logger:
            logger.info("Fire TV source catalog returned %d sources", len(sources))
        return sources

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Resolve a loopback feed without starting capture or requesting consent."""
        source = source_entity(item_id)
        state = await self._source_state(source)
        sharing = (state.get("attributes") or {}).get("audio_sharing") or {}
        configured_path = sharing.get("stream_path")
        path = configured_path if isinstance(configured_path, str) else stream_path(source)
        if not re.fullmatch(r"/fire-tv/[a-z0-9_]+\.mp3\Z", path):
            raise ProviderUnavailableError("Fire TV audio reader path is unavailable")
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=ContentType.MP3),
            media_type=MediaType.AUDIO_SOURCE,
            stream_type=StreamType.HTTP,
            path=READER_BASE + path,
            stream_metadata=StreamMetadata(title=self._advertised_source_name(state, source)),
        )

    @staticmethod
    def _compact(value: str) -> str:
        return "".join(character for character in value.lower() if character.isalnum())

    @classmethod
    def _player_identity_candidates(cls, owner_player_id: str, player: Any) -> list[str]:
        candidates = [owner_player_id]
        for attribute in ("name", "display_name", "player_id"):
            value = getattr(player, attribute, None)
            if isinstance(value, str):
                candidates.append(value)
        device_info = getattr(player, "device_info", None)
        identifiers = getattr(device_info, "identifiers", None)
        if isinstance(identifiers, dict):
            candidates.extend(
                value
                for value in (*identifiers.keys(), *identifiers.values())
                if isinstance(value, str)
            )
        return list(dict.fromkeys(candidates))

    def _destination(self, owner_player_id: str, state: dict[str, Any]) -> str:
        sharing = (state.get("attributes") or {}).get("audio_sharing") or {}
        allowed = {
            item.get("entity_id"): item.get("name", "")
            for item in sharing.get("available_destinations", [])
            if isinstance(item, dict) and isinstance(item.get("entity_id"), str)
        }
        if owner_player_id in allowed:
            return owner_player_id
        player = self.mass.players.get_player(owner_player_id)
        for candidate in self._player_identity_candidates(owner_player_id, player):
            compact = self._compact(candidate)
            for entity_id, name in allowed.items():
                if candidate == entity_id:
                    return entity_id
                target = self._compact(str(name))
                if compact == target or compact.removesuffix("show") == target.removesuffix("show"):
                    return entity_id
        raise MediaNotFoundError("Selected MA player is not an authorized Fire TV destination")

    async def _call_service(
        self, service: str, service_data: dict[str, Any]
    ) -> None:
        hass = self._hass_provider()
        await hass.hass.send_command(
            "call_service",
            domain="fire_tv_snapshot",
            service=service,
            service_data=service_data,
            return_response=False,
        )

    async def _call_start(self, source: str, destination: str) -> None:
        await self._call_service(
            "audio_share_start",
            {
                "player_entity_id": source,
                "destinations": [destination],
                "activation_context": "music_assistant_source",
            },
        )

    async def _wait_ready(self, source: str) -> None:
        for _ in range(90):
            state = await self._source_state(source)
            sharing = (state.get("attributes") or {}).get("audio_sharing") or {}
            if sharing.get("state") == "capturing" and sharing.get("generation"):
                return
            if sharing.get("state") == "failed":
                raise ProviderUnavailableError("Fire TV capture activation failed")
            await asyncio.sleep(1)
        raise ProviderUnavailableError("Fire TV capture consent or readiness timed out")

    async def on_source_selected(
        self, source_id: str, player_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """Start capture only for an explicit native MA selection."""
        source = source_entity(source_id)
        async with self._selection_lock:
            state = await self._source_state(source)
            sharing = (state.get("attributes") or {}).get("audio_sharing") or {}
            if self._active_source and self._active_source != source and self._sessions:
                raise MediaNotFoundError("Only one Fire TV audio source may be active")
            destination = self._destination(owner_player_id, state)
            cold = sharing.get("state") not in ("awaiting_approval", "capturing")
            await self._call_start(source, destination)
            await self._wait_ready(source)
            self._active_source = source
            self._owns_activation = self._owns_activation or cold
            self._sessions[stream_session_id] = (source, owner_player_id)

    async def _release(self, source: str) -> None:
        if any(item[0] == source for item in self._sessions.values()):
            return
        if self._active_source != source or not self._owns_activation:
            return
        await self._call_service("audio_share_stop", {"player_entity_id": source})
        self._active_source = None
        self._owns_activation = False

    async def on_source_unselected(
        self, source_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """Release only the matching stream session; stale callbacks are ignored."""
        source = source_entity(source_id)
        async with self._selection_lock:
            if self._sessions.get(stream_session_id) != (source, owner_player_id):
                return
            self._sessions.pop(stream_session_id, None)
            await self._release(source)

    async def on_source_released(self, source_id: str, player_id: str) -> None:
        """Treat a player release as a source-session release."""
        source = source_entity(source_id)
        async with self._selection_lock:
            for session_id, value in list(self._sessions.items()):
                if value == (source, player_id):
                    self._sessions.pop(session_id, None)
            if not self._sessions:
                await self._release(source)
