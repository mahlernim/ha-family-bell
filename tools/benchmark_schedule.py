"""Measure handler-to-JSON latency and event-loop gaps using fictional schedules.

Run with python -m tools.benchmark_schedule. Only the temporary HA store is used.
"""

import argparse
import asyncio
import json
import statistics
import tempfile
from time import perf_counter
from types import SimpleNamespace

from homeassistant.components.websocket_api.messages import message_to_json_bytes, result_message
from homeassistant.core import HomeAssistant

from custom_components.ha_family_bell import websocket
from custom_components.ha_family_bell.const import DATA_MANAGER, DOMAIN
from custom_components.ha_family_bell.manager import FamilyBellManager


def fixture(bells, routines, steps, sets, messages):
    """Produce enabled records with a mix of literal and HA templates."""
    common = {"time": "07:30", "speakers": ["media_player.example"]}
    return {
        "version": 2,
        "bells": [
            {
                **common,
                "id": f"b{i}",
                "type": "weekly",
                "weekday": i % 7,
                "message": f"Bell {i} " + "{{ ['A', 'B'] | random }}",
            }
            for i in range(bells)
        ],
        "routines": [
            {
                "id": f"r{i}",
                "name": f"Routine {i}",
                "steps": [
                    {
                        **common,
                        "id": f"s{j}",
                        "name": f"Step {j}",
                        "weekdays": [0, 1, 2, 3, 4],
                        "message": f"Step {j} " + "{{ now().hour }}",
                    }
                    for j in range(steps)
                ],
            }
            for i in range(routines)
        ],
        "message_sets": [
            {"id": f"m{i}", "name": f"Set {i}", "messages": [f"Text {j}" for j in range(messages)]}
            for i in range(sets)
        ],
    }


async def measure(hass, handler, **request):
    """Include HA command validation and response serialization, without network I/O."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True),
        send_result=lambda i, result: done.set_result(
            message_to_json_bytes(result_message(i, result))
        ),
        send_message=done.set_result,
        send_error=lambda _id, _code, reason: done.set_exception(ValueError(reason)),
        async_handle_exception=lambda _msg, exc: done.set_exception(exc),
    )
    stamps = []
    timer: asyncio.TimerHandle

    def tick():
        nonlocal timer
        stamps.append(perf_counter())
        timer = loop.call_later(0.001, tick)

    tick()
    try:
        msg = {"id": 1, "type": handler._ws_command, **request}
        if callable(handler._ws_schema):
            msg = handler._ws_schema(msg)
        handler(hass, connection, msg)
        response = await done
        stamps.append(perf_counter())
    finally:
        timer.cancel()
    gap = max(b - a for a, b in zip(stamps, stamps[1:], strict=False))
    return (stamps[-1] - stamps[0]) * 1000, gap * 1000, response


async def profile(folder, name, sizes):
    hass = HomeAssistant(folder)
    manager = FamilyBellManager(hass)
    hass.data[DOMAIN] = {DATA_MANAGER: manager}
    data = fixture(*sizes)
    await manager._store.async_save({**manager.empty_data(), **data, "global_enabled": True})
    await manager.async_initialize(start=False)
    ids = [bell["id"] for bell in data["bells"]]
    request = {"payload": data, "mode": "replace"}
    print(f"{name}  {len(json.dumps(data).encode()):,} bytes", flush=True)
    peak_gap = 0
    for command, params in (
        (websocket.ws_list, {}),
        (websocket.ws_export, {}),
        (websocket.ws_conversion_preview, {"bell_ids": ids}),
        (websocket.ws_restore_preview, request),
        (websocket.ws_restore, request),
    ):
        samples = []
        for _ in range(4):
            if command is websocket.ws_restore:
                _, _, encoded = await measure(hass, websocket.ws_restore_preview, **request)
                params = {**request, "fingerprint": json.loads(encoded)["result"]["fingerprint"]}
            duration, gap, _reply = await measure(hass, command, **params)
            samples.append((duration, gap))
        total, longest = (statistics.median(column) for column in zip(*samples[1:], strict=True))
        peak_gap = max(peak_gap, longest)
        print(f"  {command.__name__:24} {total:8.2f} ms   max gap {longest:7.2f} ms", flush=True)
    await manager.async_shutdown()
    return peak_gap


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail above a 100 ms median peak gap.")
    args = parser.parse_args()
    peak_gap = 0
    for name, sizes in (
        ("household", (36, 4, 3, 2, 6)),
        ("nested", (100, 250, 20, 25, 100)),
        ("2000 weekly", (2000, 0, 0, 0, 0)),
    ):
        with tempfile.TemporaryDirectory() as folder:
            peak_gap = max(peak_gap, await profile(folder, name, sizes))
    if args.check and peak_gap > 100:
        raise SystemExit(f"Event-loop gap of {peak_gap:.2f} ms exceeds 100 ms")


if __name__ == "__main__":
    asyncio.run(main())
