"""Configure the default outputs for the Fire TV audio provider."""
from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.helpers.config_entries import CONF_CONNECTED_PLAYERS
from music_assistant.models.setup_flow import SetupFlowError

from . import connected_players_entry

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Offer the native player picker when adding or reconfiguring the provider."""
    selected = session.context.values.get(CONF_CONNECTED_PLAYERS)
    errors = None
    while True:
        entry = connected_players_entry(session.mass, selected)
        if not entry.options:
            await session.finish({})
            return
        values = await session.form([entry], step_id="players", errors=errors, last_step=True)
        selected = values.get(CONF_CONNECTED_PLAYERS) or []
        try:
            await session.finish({}, {CONF_CONNECTED_PLAYERS: selected})
            return
        except SetupFlowError as error:
            errors = {"base": error}
