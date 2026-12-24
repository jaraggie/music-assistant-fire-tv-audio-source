"""Configure the capture sources for the Fire TV audio provider."""
from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.models.setup_flow import SetupFlowError
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from . import (
    ADVERTISED_DEVICE_NAME,
    CONNECTED_SOURCES,
    NATIVE_TIMING_ONLY,
    advertised_device_name_entry,
    connected_source_options,
    connected_sources_entry,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Offer the native source picker when adding or reconfiguring the provider."""
    choices = await connected_source_options(session.mass, session.context.values.get("family_room_pilot") is True)
    selected = session.context.values.get(CONNECTED_SOURCES)
    name_template = session.context.values.get(ADVERTISED_DEVICE_NAME)
    timing_only = session.context.values.get(NATIVE_TIMING_ONLY) is not False
    errors = None
    while True:
        picker = connected_sources_entry(choices, selected)
        naming = advertised_device_name_entry(name_template)
        timing_mode = ConfigEntry(key=NATIVE_TIMING_ONLY, type=ConfigEntryType.BOOLEAN,
                                  label="Native Sendspin diagnostics only", value=timing_only,
                                  description="Show timing for the native feed without listing a second Live source.")
        values = await session.form([picker, naming, timing_mode], step_id="sources", errors=errors, last_step=True)
        name_template = advertised_device_name_entry(values.get(ADVERTISED_DEVICE_NAME, naming.value)).value
        updates = {ADVERTISED_DEVICE_NAME: name_template}
        if NATIVE_TIMING_ONLY in values:
            timing_only = values[NATIVE_TIMING_ONLY] is True
            updates[NATIVE_TIMING_ONLY] = timing_only
        if choices:
            selected = connected_sources_entry(choices, values.get(CONNECTED_SOURCES, picker.value) or []).value
            updates[CONNECTED_SOURCES] = selected
        try:
            await session.finish({}, updates)
            return
        except SetupFlowError as error:
            errors = {"base": error}
