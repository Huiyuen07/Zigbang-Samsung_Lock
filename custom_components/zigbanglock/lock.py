"""Lock entity: remote lock and unlock for locks that do not auto-relock.

The cloud's `open` request takes `open: true` to unlock and `open: false` to
lock (confirmed on an SHP-A30). The existing unlock button is kept as is.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import ZigbangConfigEntry
from .const import CONF_DEVICE_ID, CONF_NAME, DEFAULT_NAME
from .entity import ZigbangEntity
from .parsing import ZigbangApiError

# The lock takes roughly 9-16 s to report a new state, so poll sooner than usual.
_FOLLOW_UPS = (4, 10, 20)
# Never show "locking"/"unlocking" for longer than this after a command.
_TRANSITION_TIMEOUT = 30


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZigbangConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    did = entry.data[CONF_DEVICE_ID]
    name = entry.data.get(CONF_NAME, DEFAULT_NAME)
    async_add_entities([DoorlockLock(entry.runtime_data, did, name)])


class DoorlockLock(ZigbangEntity, LockEntity):
    """State always comes from the polled status, never assumed from a command."""

    _attr_name = "Lock"

    def __init__(self, coordinator, device_id, name):
        super().__init__(coordinator, device_id, name)
        self._attr_unique_id = f"{device_id}_lock_control"
        self._target: bool | None = None
        self._timers: list[CALLBACK_TYPE] = []

    @property
    def is_locked(self) -> bool | None:
        return self.coordinator.data.status.locked

    async def async_lock(self, **kwargs: Any) -> None:
        await self._send(self.coordinator.client.async_lock, "Lock", True)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._send(self.coordinator.client.async_open, "Unlock", False)

    async def _send(
        self, command: Callable[[], Awaitable[None]], action: str, target: bool
    ) -> None:
        self._cancel_timers()
        self._set_target(target)
        self.async_write_ha_state()
        try:
            await command()
        except BaseException as err:
            self._set_target(None)
            self.async_write_ha_state()
            if isinstance(err, ZigbangApiError):
                raise HomeAssistantError(f"{action} failed: {err}") from err
            raise
        self._cancel_timers()
        self._timers = [
            async_call_later(self.hass, delay, self._follow_up)
            for delay in _FOLLOW_UPS
        ]
        self._timers.append(
            async_call_later(self.hass, _TRANSITION_TIMEOUT, self._transition_expired)
        )
        self.coordinator.request_history_burst()
        await self.coordinator.async_request_refresh()

    def _set_target(self, target: bool | None) -> None:
        self._target = target
        self._attr_is_locking = target is True
        self._attr_is_unlocking = target is False

    async def _follow_up(self, _now: datetime) -> None:
        # Not async_request_refresh: its 10 s cooldown would delay the first one.
        if self._target is not None:
            await self.coordinator.async_refresh()

    @callback
    def _transition_expired(self, _now: datetime) -> None:
        self._set_target(None)
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._target is not None and self.is_locked is self._target:
            self._set_target(None)
        super()._handle_coordinator_update()

    def _cancel_timers(self) -> None:
        while self._timers:
            self._timers.pop()()

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_timers()
        await super().async_will_remove_from_hass()
