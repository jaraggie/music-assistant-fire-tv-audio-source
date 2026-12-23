"""Configure the capture sources for the Fire TV audio provider."""
from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.models.setup_flow import SetupFlowError

from . import (
    ADVERTISED_DEVICE_NAME,
    CONNECTED_SOURCES,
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
    errors = None
    while True:
        picker = connected_sources_entry(choices, selected)
        naming = advertised_device_name_entry(name_template)
        values = await session.form([picker, naming], step_id="sources", errors=errors, last_step=True)
        name_template = advertised_device_name_entry(values.get(ADVERTISED_DEVICE_NAME, naming.value)).value
        updates = {ADVERTISED_DEVICE_NAME: name_template}
        if choices:
            selected = connected_sources_entry(choices, values.get(CONNECTED_SOURCES, picker.value) or []).value
            updates[CONNECTED_SOURCES] = selected
        try:
            await session.finish({}, updates)
            return
        except SetupFlowError as error:
            errors = {"base": error}
