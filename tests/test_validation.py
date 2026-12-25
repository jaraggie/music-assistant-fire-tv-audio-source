import asyncio
import importlib
import unittest
from types import SimpleNamespace
from time import monotonic
from unittest.mock import AsyncMock

import test_provider

validation = importlib.import_module("fire_tv_audio_source.validation")


class ValidationSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_lan_validation_entries_form_an_advanced_section(self):
        entries = validation.config_entries("No validation run has been started.")
        self.assertTrue(entries)
        self.assertEqual(entries[0].type, "divider")
        self.assertEqual(entries[0].label, "Advanced · LAN validation")
        self.assertTrue(all(entry.advanced is True for entry in entries))
        self.assertEqual(
            {entry.key for entry in entries},
            {
                validation.PLAYER, validation.RECEIVERS, validation.YOUTUBE,
                validation.LIVE, validation.CORRECTION, "validation_status",
                validation.START, validation.CANCEL, "refresh_fire_tv_validation",
                "validation_heading",
            },
        )

    def test_source_context_allows_only_idle_launcher_or_owned_test_app(self):
        self.assertTrue(validation.source_context_safe("com.amazon.tv.launcher", False))
        self.assertFalse(validation.source_context_safe("com.amazon.tv.launcher", True))
        self.assertFalse(validation.source_context_safe("com.other.videoapp", False))
        self.assertFalse(validation.source_context_safe(None, False))
        self.assertTrue(validation.source_context_safe(
            "com.amazon.firetv.youtube", True, owned_package="com.amazon.firetv.youtube"
        ))
        self.assertFalse(validation.source_context_safe(
            "com.other.videoapp", True, owned_package="com.amazon.firetv.youtube"
        ))

    async def test_pause_requires_paused_local_media_session(self):
        provider = SimpleNamespace(mass=SimpleNamespace())
        run = validation.ValidationRun(provider)
        run.started = monotonic()
        run.media_app = "youtube"
        run._device = AsyncMock(return_value={"active": True, "playing": True})
        self.assertFalse(await run._playback_paused())
        run._device = AsyncMock(return_value={"active": True, "playing": False})
        self.assertTrue(await run._playback_paused())
        run._device = AsyncMock(return_value={"active": False, "playing": False})
        self.assertFalse(await run._playback_paused())

    async def test_preflight_blocks_busy_or_unrecognized_tv_before_opening_test_media(self):
        provider = SimpleNamespace(
            mass=SimpleNamespace(),
            _read_scope=AsyncMock(return_value={
                "grant_active": True,
                "recorder_active": False,
                "boot_count": 3,
                "consent_session_started_ms": 1700,
            }),
        )
        run = validation.ValidationRun(provider)
        run.started = monotonic()
        run.case = {"stage": "starting", "timeline": []}
        run.result = {"cases": []}
        run.receivers = []
        run.media_app = None
        run._device = AsyncMock(return_value={
            "foreground": "com.other.videoapp", "playing": True,
        })
        with self.assertRaises(validation.Blocked):
            await run._preflight()
        run._device.assert_awaited_once_with("media_player.family_room_tv_session", "readiness")

    def test_report_correlation_changes_with_tv_session_and_selection(self):
        first = validation.correlation_metadata((3, 1700), "selection-one", ["kitchen", "group"])
        same = validation.correlation_metadata((3, 1700), "selection-one", ["kitchen", "group"])
        new_tv = validation.correlation_metadata((4, 1900), "selection-one", ["kitchen", "group"])
        new_selection = validation.correlation_metadata((3, 1700), "selection-two", ["kitchen", "group"])
        self.assertEqual(first, same)
        self.assertNotEqual(first["tv_session_ref"], new_tv["tv_session_ref"])
        self.assertNotEqual(first["source_selection_ref"], new_selection["source_selection_ref"])
        self.assertEqual(first["outputs"], ["kitchen", "group"])


if __name__ == "__main__":
    unittest.main()
