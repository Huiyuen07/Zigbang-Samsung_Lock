"""Lock entity: commands, transitional state and follow-up refreshes."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.zigbanglock.const import DOMAIN
from custom_components.zigbanglock.parsing import LockStatus, ZigbangApiError


class FakeClient:
    """Cloud stand-in: `reported` is what status returns, commands are recorded."""

    def __init__(self, *args, **kwargs) -> None:
        self.reported = True
        self.apply_at_once = True
        self.fail = False
        self.commands: list[str] = []

    def can_login(self) -> bool:
        return True

    def set_locale(self, locale: str) -> None:
        pass

    async def async_get_status(self) -> LockStatus:
        return LockStatus(locked=self.reported, battery=50, wifi_connected=True, raw={})

    async def async_get_history(self):
        return []

    async def _command(self, name: str, locked: bool) -> None:
        self.commands.append(name)
        if self.fail:
            raise ZigbangApiError("timeout after 25s")
        if self.apply_at_once:
            self.reported = locked

    async def async_open(self) -> None:
        await self._command("open", False)

    async def async_lock(self) -> None:
        await self._command("lock", True)


@pytest.fixture
async def lock(hass: HomeAssistant):
    client = FakeClient()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="dev-aaaa",
        data={"login_id": "tester", "password": "pw", "device_id": "dev-aaaa", "name": "Front Door"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.zigbanglock.ZigbangLockClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    entity_id = er.async_get(hass).async_get_entity_id("lock", DOMAIN, "dev-aaaa_lock_control")
    assert entity_id
    yield client, entity_id
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def _call(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call("lock", service, {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_state_follows_reported_status(hass: HomeAssistant, lock) -> None:
    _client, entity_id = lock
    assert hass.states.get(entity_id).state == "locked"


async def test_unlock_then_lock(hass: HomeAssistant, lock) -> None:
    client, entity_id = lock
    await _call(hass, "unlock", entity_id)
    assert client.commands == ["open"]
    assert hass.states.get(entity_id).state == "unlocked"
    await _call(hass, "lock", entity_id)
    assert client.commands == ["open", "lock"]
    # The refresh right after a second command is debounced by the coordinator,
    # so the first follow-up refresh is what picks up the new state.
    await _advance(hass, 5)
    assert hass.states.get(entity_id).state == "locked"


async def test_transitional_state_until_lock_reports(hass: HomeAssistant, lock) -> None:
    client, entity_id = lock
    client.apply_at_once = False
    await _call(hass, "unlock", entity_id)
    assert hass.states.get(entity_id).state == "unlocking"
    client.reported = False
    await _advance(hass, 5)
    assert hass.states.get(entity_id).state == "unlocked"


async def test_transitional_state_expires(hass: HomeAssistant, lock) -> None:
    client, entity_id = lock
    client.apply_at_once = False
    await _call(hass, "unlock", entity_id)
    assert hass.states.get(entity_id).state == "unlocking"
    await _advance(hass, 31)
    assert hass.states.get(entity_id).state == "locked"


async def test_failed_command_raises_and_keeps_reported_state(hass: HomeAssistant, lock) -> None:
    client, entity_id = lock
    client.fail = True
    with pytest.raises(HomeAssistantError):
        await _call(hass, "unlock", entity_id)
    assert hass.states.get(entity_id).state == "locked"
