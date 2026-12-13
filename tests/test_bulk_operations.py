"""Responsiveness and snapshot consistency for large WebSocket commands."""

import asyncio
import json
from threading import get_ident
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_family_bell import manager as manager_module
from custom_components.ha_family_bell import websocket
from custom_components.ha_family_bell.const import DATA_MANAGER, DOMAIN
from custom_components.ha_family_bell.manager import FamilyBellManager
from custom_components.ha_family_bell.schedule import BellValidationError
from tools.benchmark_schedule import fixture, measure


async def setup_manager(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    manager = FamilyBellManager(hass)
    hass.data[DOMAIN] = {DATA_MANAGER: manager}
    await manager.async_initialize(start=False)
    return manager


def test_ceiling_restore_yields_and_uses_the_ha_thread(tmp_path):
    """Check work per loop turn deterministically, independent of CI clock speed."""

    async def run():
        manager = await setup_manager(tmp_path)
        payload = fixture(2000, 2, 1000, 2, 1000)
        for i, bell in enumerate(payload["bells"]):
            bell["message"] = f"Hello {i}"
        owner = get_ident()
        batches = []
        pending = False
        loop = asyncio.get_running_loop()
        validate = manager._validate_template

        def next_turn():
            nonlocal pending
            pending = False

        def record(text):
            nonlocal pending
            assert get_ident() == owner
            if not pending:
                batches.append(0)
                pending = True
                loop.call_soon(next_turn)
            batches[-1] += 1
            validate(text)

        args = {"payload": payload, "mode": "replace"}
        with patch.object(manager, "_validate_template", record):
            for handler in (websocket.ws_restore_preview, websocket.ws_restore):
                batches.clear()
                _, _, encoded = await measure(manager.hass, handler, **args)
                reply = json.loads(encoded)
                assert reply["success"]
                assert max(batches) <= 32
                assert sum(batches) == 4000  # each distinct text exactly once
                if handler is websocket.ws_restore_preview:
                    args["fingerprint"] = reply["result"]["fingerprint"]
                    assert not manager._data["bells"]
                else:
                    assert reply["result"] == {"bells": 2000, "routines": 2, "message_sets": 2}
        assert not manager.global_enabled
        assert all(not bell["enabled"] for bell in manager._data["bells"])
        assert all(
            not step["enabled"]
            for routine in manager._data["routines"]
            for step in routine["steps"]
        )
        with pytest.raises(BellValidationError, match="Too many bells"):
            await manager.async_restore_preview(fixture(1, 0, 0, 0, 0), "merge")
        await manager.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(("length", "seconds", "expected"), [(10, 0.002, 3), (10000, 0, 6)])
def test_template_batches_also_yield_by_time_and_text(tmp_path, length, seconds, expected):
    async def run():
        manager = await setup_manager(tmp_path)
        clock = 0
        calls = []
        first_turn = []
        loop = asyncio.get_running_loop()

        def validate(_text):
            nonlocal clock
            if not calls:
                loop.call_soon(lambda: first_turn.append(len(calls)))
            calls.append(1)
            clock += seconds

        with (
            patch.object(manager, "_validate_template", validate),
            patch.object(manager_module, "perf_counter", lambda: clock),
        ):
            await manager._async_validate_templates(["a" * length] * 30)
        assert first_turn == [expected]

    asyncio.run(run())


def test_read_responses_pin_generation_and_do_work_off_loop(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        bell = await manager.async_create(fixture(1, 0, 0, 0, 0)["bells"][0])
        await manager.async_set_global_enabled(True)
        expected = manager.snapshot()
        exported = manager.export_data()
        owner = get_ident()
        encode = websocket._encode_read
        entered = asyncio.Event()
        resume = asyncio.Event()
        executor = manager.hass.async_add_executor_job

        async def delayed(job, *args):
            if job is encode_in_worker:
                entered.set()
                await resume.wait()
            return await executor(job, *args)

        def encode_in_worker(*args):
            assert get_ident() != owner
            return encode(*args)

        with (
            patch.object(websocket, "_encode_read", encode_in_worker),
            patch.object(manager.hass, "async_add_executor_job", delayed),
        ):
            pending = asyncio.create_task(measure(manager.hass, websocket.ws_list))
            await asyncio.wait_for(entered.wait(), 5)
            await manager.async_update(bell["id"], {"message_source": "Changed"})
            resume.set()
            _, _, encoded = await pending
            result = json.loads(encoded)["result"]
            assert result == expected
            assert manager.snapshot()["revision"] == expected["revision"] + 1
            _, _, encoded = await measure(manager.hass, websocket.ws_export)
            assert json.loads(encoded)["result"] == manager.export_data() != exported
            _, _, encoded = await measure(
                manager.hass, websocket.ws_conversion_preview, bell_ids=[bell["id"]]
            )
            conversion = json.loads(encoded)["result"]
            assert conversion["revision"] == expected["revision"] + 1
            assert conversion["routine"]["steps"][0]["message_source"]["template"] == "Changed"
            with pytest.raises(ValueError, match="select at least one"):
                await measure(manager.hass, websocket.ws_conversion_preview, bell_ids=[])
        assert exported["bells"][0]["message_source"]["template"] != "Changed"
        await manager.async_shutdown()

    asyncio.run(run())


def test_restore_rechecks_under_lock_after_waiting_writer(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        payload = fixture(2, 0, 0, 0, 0)
        preview = await manager.async_restore_preview(payload)
        prepared = asyncio.Event()
        prepare = manager._async_prepare_restore

        async def track(*args):
            result = await prepare(*args)
            prepared.set()
            return result

        with patch.object(manager, "_async_prepare_restore", track):
            async with manager._mutation_lock:
                first = asyncio.create_task(manager.async_set_global_enabled(True))
                restore = asyncio.create_task(
                    manager.async_restore(payload, "merge", False, preview["fingerprint"])
                )
                await asyncio.wait_for(prepared.wait(), 5)
            await first
            with pytest.raises(BellValidationError, match="Preview"):
                await restore
        assert manager.global_enabled
        assert manager._data["bells"] == []
        await manager.async_shutdown()

    asyncio.run(run())


def test_restore_detects_timezone_change_and_uses_ha_validation(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        payload = fixture(1, 0, 0, 0, 0)
        payload["version"] = 1
        payload["bells"][0]["message"] = "{{ broken("
        with pytest.raises(BellValidationError, match="Invalid message template"):
            await manager.async_restore_preview(payload)
        payload["bells"][0]["message"] = "{{ now().hour }}"

        async def change_zone(_texts):
            manager.timezone = ZoneInfo("Asia/Seoul")

        manager.timezone = ZoneInfo("UTC")
        with (
            patch.object(manager, "_async_validate_templates", change_zone),
            pytest.raises(BellValidationError, match="Preview"),
        ):
            await manager.async_restore_preview(payload)
        preview = await manager.async_restore_preview(payload)
        await manager.async_restore(payload, "merge", False, preview["fingerprint"])
        assert len(manager._data["bells"]) == 1
        await manager.async_shutdown()

    asyncio.run(run())


def test_import_and_conversion_preserve_revision_and_private_records(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        bells = fixture(3, 0, 0, 0, 0)["bells"]
        with pytest.raises(BellValidationError, match="Too many bells"):
            await manager.async_import([bells[0]] * 2001)
        imported = await manager.async_import(bells)
        assert all(not item["enabled"] for item in imported)
        imported[0]["speakers"].clear()
        ids = [item["id"] for item in imported]
        _, _, encoded = await measure(manager.hass, websocket.ws_conversion_preview, bell_ids=ids)
        preview = json.loads(encoded)["result"]
        assert len(preview["message_sets"]) == 1
        assert len(preview["routine"]["steps"]) == 3
        revision = preview["revision"]
        with pytest.raises(BellValidationError, match="changed elsewhere"):
            await manager.async_commit_conversion(ids, expected_revision=revision - 1)
        created = await manager.async_commit_conversion(ids, expected_revision=revision)
        created["routine"]["steps"].clear()
        saved = manager.export_data()
        assert not saved["bells"]
        assert len(saved["routines"][0]["steps"]) == 3
        for step in saved["routines"][0]["steps"]:
            assert step["speakers"] == ["media_player.example"]
            assert step["message_source"]["set_id"] == saved["message_sets"][0]["id"]
        await manager.async_shutdown()

    asyncio.run(run())


def test_restore_limits_reject_invalid_uploads_without_saving(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        original = manager.snapshot()
        for invalid in (
            fixture(2001, 0, 0, 0, 0),
            fixture(0, 1, 1001, 0, 0),
            fixture(0, 0, 0, 1, 1001),
        ):
            with pytest.raises(BellValidationError):
                await manager.async_restore_preview(invalid, "replace")
        assert manager.snapshot() == original
        await manager.async_shutdown()

    asyncio.run(run())


def test_large_weekly_view_keeps_stable_order_and_escapes_text(tmp_path):
    async def run():
        manager = await setup_manager(tmp_path)
        for i, routine in enumerate(fixture(0, 3, 40, 0, 0)["routines"]):
            routine["name"] = "Same" if i != 1 else "Earlier"
            routine["enabled"] = i != 0
            for j, step in enumerate(routine["steps"]):
                step["name"] = f'Line "{i}:{j}"\n한글, [1]'
                step["time"] = f"07:{j % 3:02d}"
            await manager.async_create_routine(routine)
        expected = sorted(
            (
                (day, step["time"], routine["name"], step["name"], routine["enabled"])
                for routine in manager.export_data()["routines"]
                for step in routine["steps"]
                for day in step["weekdays"]
            ),
            key=lambda row: row[:3],
        )
        _, _, encoded = await measure(manager.hass, websocket.ws_list)
        result = json.loads(encoded)["result"]
        assert len(result["routine_occurrences"]) == 600
        assert [
            (row["weekday"], row["time"], row["routine_name"], row["step_name"], row["enabled"])
            for row in result["routine_occurrences"]
        ] == expected
        assert result == manager.snapshot()
        await manager.async_shutdown()

    asyncio.run(run())
