import asyncio
import importlib.util
import sys
import types
import unittest
from dataclasses import dataclass
from pathlib import Path


def install_stubs():
    modules = {
        name: types.ModuleType(name)
        for name in (
            "music_assistant", "music_assistant.models", "music_assistant.models.plugin",
            "music_assistant_models", "music_assistant_models.config_entries",
            "music_assistant_models.enums", "music_assistant_models.errors",
            "music_assistant_models.media_items", "music_assistant_models.media_items.audio_format",
            "music_assistant_models.streamdetails",
        )
    }

    class ProviderFeature:
        AUDIO_SOURCE = "audio_source"

    class MediaType:
        AUDIO_SOURCE = "audio_source"

    class ContentType:
        MP3 = "audio/mpeg"

    class StreamType:
        HTTP = "http"

    class PlaybackState:
        IDLE = "idle"

    class ConfigEntryType:
        ACTION = "action"
        BOOLEAN = "boolean"
        DIVIDER = "divider"
        LABEL = "label"
        STRING = "string"

    class ConfigEntry:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class ConfigValueOption:
        def __init__(self, value, **kwargs):
            self.value = value
            self.__dict__.update(kwargs)

    class MusicError(Exception):
        pass

    class ActionUnavailable(MusicError):
        pass

    class PluginProvider:
        def __init__(self, mass, manifest, config, features):
            self.mass = mass
            self.manifest = manifest
            self.config = config
            self.supported_features = features
            self.instance_id = "fire_tv_audio_source"
            self.domain = "fire_tv_audio_source"

        def get_config_value(self, key):
            return None

    @dataclass(frozen=True)
    class ProviderMapping:
        item_id: str
        provider_domain: str
        provider_instance: str
        audio_format: object = None

    class AudioSource:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class AudioFormat:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class StreamMetadata:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class StreamDetails:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    modules["music_assistant.models.plugin"].PluginProvider = PluginProvider
    modules["music_assistant_models"].__path__ = []
    modules["music_assistant_models.config_entries"].ConfigEntry = ConfigEntry
    modules["music_assistant_models.config_entries"].ConfigValueOption = ConfigValueOption
    modules["music_assistant_models.enums"].ConfigEntryType = ConfigEntryType
    modules["music_assistant_models.enums"].ProviderFeature = ProviderFeature
    modules["music_assistant_models.enums"].MediaType = MediaType
    modules["music_assistant_models.enums"].ContentType = ContentType
    modules["music_assistant_models.enums"].StreamType = StreamType
    modules["music_assistant_models.enums"].PlaybackState = PlaybackState
    modules["music_assistant_models.errors"].MediaNotFoundError = MusicError
    modules["music_assistant_models.errors"].ProviderUnavailableError = MusicError
    modules["music_assistant_models.errors"].ActionUnavailable = ActionUnavailable
    modules["music_assistant_models.media_items"].AudioSource = AudioSource
    modules["music_assistant_models.media_items"].ProviderMapping = ProviderMapping
    modules["music_assistant_models.media_items.audio_format"].AudioFormat = AudioFormat
    modules["music_assistant_models.streamdetails"].StreamDetails = StreamDetails
    modules["music_assistant_models.streamdetails"].StreamMetadata = StreamMetadata
    sys.modules.update(modules)
    return MediaType


install_stubs()
module_path = Path(__file__).parents[1] / "providers/fire_tv_audio_source/__init__.py"
spec = importlib.util.spec_from_file_location(
    "fire_tv_audio_source", module_path, submodule_search_locations=[str(module_path.parent)]
)
provider_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = provider_module
spec.loader.exec_module(provider_module)


class FakeHaClient:
    def __init__(self, states):
        self.states = states
        self.calls = []

    async def send_command(self, command, **kwargs):
        self.assert_command = command
        self.return_response = kwargs.get("return_response")
        domain = kwargs["domain"]
        service = kwargs["service"]
        service_data = kwargs["service_data"]
        self.calls.append((domain, service, service_data))
        for state in self.states:
            if state["entity_id"] == service_data.get("player_entity_id"):
                sharing = state["attributes"].get("audio_sharing", {})
                if service == "audio_share_start":
                    sharing.update({"state": "capturing", "generation": "g1"})
                if service == "audio_share_stop":
                    sharing.update({"state": "idle", "generation": None})


class FakeHassProvider:
    def __init__(self, client):
        self.hass = client

    async def get_states(self, *, domains):
        return self.hass.states


class Player:
    def __init__(self, name, identifiers=None):
        self.name = name
        self.player_id = name.lower().replace(" ", "-")
        self.device_info = types.SimpleNamespace(identifiers=identifiers or {})


class Players:
    def get_player(self, player_id):
        return {
            "kitchen-player": Player("Kitchen Echo"),
            "master-player": Player("Master Echo"),
            "metadata-player": Player("Amazon AFTA", {"hass": "media_player.kitchen_echo"}),
        }.get(player_id)


class Mass:
    def __init__(self, hass):
        self.players = Players()
        self.hass = hass

    def get_provider(self, name):
        return self.hass if name == "hass" else None


def state(entity_id, name, destinations):
    return {
        "entity_id": entity_id,
        "state": "idle",
        "attributes": {
            "friendly_name": name,
            "audio_sharing": {
                "state": "idle",
                "generation": None,
                "available_destinations": destinations,
                "stream_path": "/fire-tv/" + entity_id.removeprefix("media_player.") + ".mp3",
            },
        },
    }


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.states = [
            state("media_player.family_room_tv_session", "Family Room TV", [
                {"entity_id": "media_player.kitchen_echo", "name": "Kitchen Echo"},
                {"entity_id": "media_player.master_echo", "name": "Master Echo Show"},
            ]),
            state("media_player.movie_room_tv_session", "Movie Room TV", [
                {"entity_id": "media_player.master_echo", "name": "Master Echo Show"},
            ]),
            {"entity_id": "media_player.disabled_tv_session", "state": "idle", "attributes": {}},
        ]
        self.client = FakeHaClient(self.states)
        self.provider = provider_module.FireTvAudioSourceProvider(
            Mass(FakeHassProvider(self.client)), object(), object(), {"audio_source"}
        )

    async def test_enabled_sources_and_probes_are_side_effect_free(self):
        sources = await self.provider.get_audio_sources()
        self.assertEqual([item.item_id for item in sources], [
            "fire_tv:media_player.family_room_tv_session",
            "fire_tv:media_player.movie_room_tv_session",
        ])
        self.assertTrue(all(item.can_initiate for item in sources))
        details = await self.provider.get_stream_details(
            sources[0].item_id, provider_module.MediaType.AUDIO_SOURCE
        )
        self.assertEqual(details.path, "http://127.0.0.1:8099/fire-tv/family_room_tv_session.mp3")
        self.assertEqual(self.client.calls, [])

    async def test_source_rejects_another_sources_reader_path(self):
        self.states[0]["attributes"]["audio_sharing"]["stream_path"] = (
            "/fire-tv/movie_room_tv_session.mp3"
        )
        with self.assertRaises(provider_module.ProviderUnavailableError):
            await self.provider.get_stream_details(
                "fire_tv:media_player.family_room_tv_session", provider_module.MediaType.AUDIO_SOURCE
            )

    async def test_unknown_session_state_with_audio_sharing_remains_available(self):
        self.states[0]["state"] = "unknown"
        sources = await self.provider.get_audio_sources()
        self.assertIn(
            "fire_tv:media_player.family_room_tv_session",
            [item.item_id for item in sources],
        )

    async def test_same_source_reuse_and_source_isolation(self):
        family = "fire_tv:media_player.family_room_tv_session"
        movie = "fire_tv:media_player.movie_room_tv_session"
        await self.provider.on_source_selected(family, "ignored", "kitchen-player", "s1")
        await self.provider.on_source_selected(family, "ignored", "master-player", "s2")
        with self.assertRaises(Exception):
            await self.provider.on_source_selected(movie, "ignored", "master-player", "s3")
        starts = [call for call in self.client.calls if call[1] == "audio_share_start"]
        self.assertEqual(len(starts), 2)
        await self.provider.on_source_unselected(family, "kitchen-player", "s1")
        self.assertFalse(any(call[1] == "audio_share_stop" for call in self.client.calls))
        await self.provider.on_source_unselected(family, "master-player", "s2")
        self.assertEqual([call[1] for call in self.client.calls].count("audio_share_stop"), 1)

    async def test_post_expiry_selection_and_rejections(self):
        family = "fire_tv:media_player.family_room_tv_session"
        await self.provider.on_source_selected(family, "ignored", "kitchen-player", "s1")
        self.assertEqual(
            {
                "player_entity_id": "media_player.family_room_tv_session",
                "destinations": ["media_player.kitchen_echo"],
                "activation_context": "music_assistant_source",
            },
            self.client.calls[0][2],
        )
        self.states[0]["attributes"]["audio_sharing"].update({"state": "idle", "generation": None})
        await self.provider.on_source_selected(family, "ignored", "master-player", "s2")
        with self.assertRaises(Exception):
            await self.provider.on_source_selected(
                "fire_tv:media_player.disabled_tv_session", "ignored", "master-player", "s3"
            )
        with self.assertRaises(Exception):
            await self.provider.on_source_selected(
                "fire_tv:media_player.movie_room_tv_session", "ignored", "kitchen-player", "s4"
            )

    async def test_destination_uses_player_metadata_identity(self):
        family = "fire_tv:media_player.family_room_tv_session"
        await self.provider.on_source_selected(family, "ignored", "metadata-player", "s1")
        self.assertEqual(
            self.client.calls[0][2]["destinations"], ["media_player.kitchen_echo"]
        )
        self.assertFalse(self.client.return_response)


if __name__ == "__main__":
    unittest.main()
