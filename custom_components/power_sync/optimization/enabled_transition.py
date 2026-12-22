"""Serialize optimizer enable/disable requests from the switch and settings API."""

from __future__ import annotations

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)
_TRANSITION_TASK = "_optimization_settings_transition_task"
_TRANSITION_TARGET = "_optimization_settings_target_enabled"


def queue_enabled_transition(hass, entry_data, enabled, apply):
    """Queue the whole operation, including its persistence, in request order."""
    previous = entry_data.get(_TRANSITION_TASK)

    async def run():
        if previous is not None:
            await _wait_for_transition(previous)
        await apply()

    task = hass.async_create_task(run())
    entry_data[_TRANSITION_TASK] = task
    entry_data[_TRANSITION_TARGET] = enabled

    def clear(completed):
        if entry_data.get(_TRANSITION_TASK) is completed:
            entry_data.pop(_TRANSITION_TASK, None)
            entry_data.pop(_TRANSITION_TARGET, None)

    task.add_done_callback(clear)
    return task


async def _wait_for_transition(task):
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
    except Exception as err:
        _LOGGER.warning("Previous optimizer settings transition failed: %s", err)


async def wait_for_enabled_transitions(entry_data):
    """Let queued toggle writes settle before the options listener reloads."""
    while (task := entry_data.get(_TRANSITION_TASK)) is not None and not task.done():
        await _wait_for_transition(task)
