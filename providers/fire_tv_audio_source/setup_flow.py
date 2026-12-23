"""Configure the capture sources for the Fire TV audio provider."""
from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.models.setup_flow import SetupFlowError

from . import CONNECTED_SOURCES, connected_source_options, connected_sources_entry

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Offer the native source picker when adding or reconfiguring the provider."""
    choices = await connected_source_options(session.mass, session.context.values.get("family_room_pilot") is True)
    if not choices:
        await session.finish({})
        return
    selected = session.context.values.get(CONNECTED_SOURCES)
    errors = None
    while True:
        entry = connected_sources_entry(choices, selected)
        values = await session.form([entry], step_id="sources", errors=errors, last_step=True)
        submitted = values.get(CONNECTED_SOURCES)
        selected = [source for source in choices if isinstance(submitted, list) and source in submitted]
        try:
            await session.finish({}, {CONNECTED_SOURCES: selected})
            return
        except SetupFlowError as error:
            errors = {"base": error}
