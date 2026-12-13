"""Exercise HA setup boundaries and real WebSocket decorators."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized

from custom_components.ha_family_bell import async_setup_entry, websocket
from custom_components.ha_family_bell.const import DATA_MANAGER, DOMAIN
from custom_components.ha_family_bell.schedule import BellValidationError
from custom_components.ha_family_bell.sensor import FamilyBellNextSensor
from custom_components.ha_family_bell.switch import FamilyBellMasterSwitch


@pytest.mark.parametrize("command", websocket.COMMANDS)
def test_every_websocket_command_rejects_non_admin(command):
    connection = SimpleNamespace(user=SimpleNamespace(is_admin=False))
    with pytest.raises(Unauthorized):
        command(Mock(), connection, {"id": 1, "type": command._ws_command})


def test_websocket_update_validates_protocol_and_preserves_record_revision(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        manager = SimpleNamespace(async_update=AsyncMock(return_value={"revision": 4}))
        hass.data[DOMAIN] = {DATA_MANAGER: manager}
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=True), send_result=Mock(), send_error=Mock()
        )
        payload = websocket.ws_update._ws_schema(
            {
                "id": 7,
                "type": "ha_family_bell/update",
                "bell_id": "example",
                "changes": {"enabled": False},
                "expected_revision": 3,
            }
        )
        websocket.ws_update(hass, connection, payload)
        await hass.async_block_till_done(wait_background_tasks=True)
        manager.async_update.assert_awaited_once_with("example", {"enabled": False}, 3)
        connection.send_result.assert_called_once_with(7, {"revision": 4})
        connection.send_error.assert_not_called()

    asyncio.run(run())


def test_websocket_delete_finished_uses_snapshot_revision(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        manager = SimpleNamespace(
            async_delete_finished_events=AsyncMock(return_value={"deleted": 2})
        )
        hass.data[DOMAIN] = {DATA_MANAGER: manager}
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=True), send_result=Mock(), send_error=Mock()
        )
        payload = websocket.ws_delete_finished._ws_schema(
            {
                "id": 8,
                "type": "ha_family_bell/delete_finished",
                "expected_revision": 4,
                "bell_ids": ["old", "missed"],
            }
        )
        for invalid in ({"bell_ids": []}, {}):
            with pytest.raises(vol.Invalid):
                websocket.ws_delete_finished._ws_schema(
                    {
                        "id": 8,
                        "type": "ha_family_bell/delete_finished",
                        "expected_revision": 4,
                        **invalid,
                    }
                )
        websocket.ws_delete_finished(hass, connection, payload)
        await hass.async_block_till_done(wait_background_tasks=True)
        manager.async_delete_finished_events.assert_awaited_once_with(4, ["old", "missed"])
        connection.send_result.assert_called_once_with(8, {"deleted": 2})
        connection.send_error.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error,code",
    [
        (OSError("disk unavailable"), "save_failed"),
        (BellValidationError("Invalid bell"), "invalid_bell"),
    ],
)
def test_websocket_failed_save_has_actionable_response(error, code):
    async def run():
        connection = SimpleNamespace(send_result=Mock(), send_error=Mock())
        await websocket._run(connection, {"id": 2}, AsyncMock(side_effect=error))
        assert connection.send_error.call_args.args[:2] == (2, code)
        connection.send_result.assert_not_called()

    asyncio.run(run())


def test_unloaded_websocket_does_not_crash(tmp_path):
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True), send_result=Mock(), send_error=Mock()
    )

    async def run():
        hass = HomeAssistant(str(tmp_path))
        websocket.ws_list(hass, connection, {"id": 3})
        await hass.async_block_till_done(wait_background_tasks=True)

    asyncio.run(run())
    assert connection.send_error.call_args.args[:2] == (3, "invalid_bell")


def test_failed_setup_shuts_down_manager_and_removes_panel():
    async def run():
        manager = SimpleNamespace(async_initialize=AsyncMock(), async_shutdown=AsyncMock())
        entry = SimpleNamespace(async_on_unload=Mock(), data={})
        hass = SimpleNamespace(
            data={DOMAIN: {}},
            http=SimpleNamespace(async_register_static_paths=AsyncMock()),
            config_entries=SimpleNamespace(
                async_forward_entry_setups=AsyncMock(
                    side_effect=RuntimeError("platform setup failed")
                )
            ),
        )
        with (
            patch("custom_components.ha_family_bell.FamilyBellManager", return_value=manager),
            patch(
                "custom_components.ha_family_bell.panel_custom.async_register_panel",
                new_callable=AsyncMock,
            ),
            patch("custom_components.ha_family_bell.ha_frontend.async_remove_panel") as remove,
        ):
            with pytest.raises(RuntimeError, match="platform setup failed"):
                await async_setup_entry(hass, entry)
            manager.async_initialize.assert_awaited_once_with(
                start=False, initial_settings=None, require_saved_data=False
            )
            manager.async_shutdown.assert_awaited_once()
            assert DATA_MANAGER not in hass.data[DOMAIN]
            remove.assert_called_once()

    asyncio.run(run())


def test_entities_keep_unique_ids_without_polling():
    sensor = FamilyBellNextSensor(Mock())
    switch = FamilyBellMasterSwitch(Mock())
    assert sensor.unique_id == "ha_family_bell_next"
    assert switch.unique_id == "ha_family_bell_schedule"
    assert not sensor.should_poll and not switch.should_poll


def test_next_sensor_uses_one_occurrence_per_update_and_clears_when_paused(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        manager = Mock()
        manager.next_bell.side_effect = [
            {
                "occurrence": f"2030-01-01T08:{minute}:00+00:00",
                "bell": {
                    "id": name,
                    "type": "weekly",
                    "message_source": {"template": name},
                    "speakers": ["media_player.example"],
                },
            }
            for name, minute in (("first", "00"), ("second", "30"))
        ] + [None]
        sensor = FamilyBellNextSensor(manager)
        sensor.hass = hass
        with patch.object(sensor, "async_write_ha_state") as write:
            await sensor.async_added_to_hass()
            assert sensor.native_value.minute == 0
            assert sensor.extra_state_attributes["bell_id"] == "first"
            assert manager.next_bell.call_count == 1
            await sensor._handle_update(None)
            assert sensor.extra_state_attributes["bell_id"] == "second"
            assert sensor.native_value.minute == 30
            assert manager.next_bell.call_count == 2
            await sensor._handle_update(None)
            assert sensor.native_value is None and sensor.extra_state_attributes == {}
            assert manager.next_bell.call_count == 3
            assert write.call_count == 2

    asyncio.run(run())
