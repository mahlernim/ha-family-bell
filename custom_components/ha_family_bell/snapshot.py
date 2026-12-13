"""Pure schedule reads over a single published generation of the manager."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .const import STORE_VERSION
from .schedule import build_conversion_preview, next_occurrence, next_weekday_occurrence, sort_key


def timezone_key(timezone) -> str:
    """Return the configured name for any Home Assistant default tzinfo."""
    return getattr(timezone, "key", str(timezone))


@dataclass(frozen=True, slots=True)
class ScheduleView:
    """Capture clock and volatile state on the loop, without passing HA to a worker.

    Committed records are copy-on-write. The dictionaries in a view are read-only
    and may be shared until the result is serialized or detached for a caller.
    """

    data: dict[str, Any]
    timezone: ZoneInfo
    now: datetime
    in_flight: frozenset[str]
    stopping: bool
    activity: tuple[dict, ...]

    @property
    def global_enabled(self) -> bool:
        return self.data.get("global_enabled", False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema_version": STORE_VERSION,
            "revision": self.data.get("revision", 0),
            "global_enabled": self.global_enabled,
            "settings": self.data["settings"],
            "bells": sorted(self.data["bells"], key=sort_key),
            "routines": self.data["routines"],
            "message_sets": self.data["message_sets"],
            "routine_occurrences": self._routine_occurrences(),
            "history": self.data["history"][-50:],
            "activity": list(self.activity),
            "next_bell": self.next_bell(),
            "timezone": timezone_key(self.timezone),
        }

    def export_data(self) -> dict:
        return {
            "version": 2,
            "timezone": timezone_key(self.timezone),
            "settings": self.data["settings"],
            **{key: self.data[key] for key in ("bells", "routines", "message_sets")},
        }

    def _routine_occurrences(self) -> list[dict]:
        # Sort each step once, then expand in weekday order. Equal keys retain
        # the same routine and step order as a stable sort of all occurrences.
        steps = sorted(
            ((routine, step) for routine in self.data["routines"] for step in routine["steps"]),
            key=lambda pair: (pair[1]["time"], pair[0]["name"]),
        )
        days: list[list[dict]] = [[] for _ in range(7)]
        for routine, step in steps:
            row = {
                "routine_id": routine["id"],
                "routine_name": routine["name"],
                "step_id": step["id"],
                "step_name": step["name"],
                "enabled": routine["enabled"] and step["enabled"],
                "time": step["time"],
                "message_source": step["message_source"],
                "speakers": step["speakers"],
            }
            for day in step["weekdays"]:
                days[day].append(row)
        return [{**row, "weekday": day} for day, rows in enumerate(days) for row in rows]

    def conversion_preview(self, bell_ids, name):
        return {
            **build_conversion_preview(self.data["bells"], bell_ids, name),
            "revision": self.data.get("revision", 0),
        }

    def targets(self) -> Iterator[tuple[str, dict]]:
        for bell in self.data["bells"]:
            yield f"bell:{bell['id']}", bell
        for routine in self.data["routines"]:
            for step in routine["steps"]:
                yield f"routine:{routine['id']}:{step['id']}", routine_target(routine, step)

    def occurrence(self, target: dict) -> datetime | None:
        now = self.now
        if not target["enabled"] or not target.get("routine_enabled", True):
            return None
        if target["type"] == "one_time" and target["id"] in self.data["pending_runs"]:
            return None
        if target["type"] == "routine":
            return next_weekday_occurrence(target["weekdays"], target["time"], now, self.timezone)
        occurrence = next_occurrence(target, now, self.timezone)
        if target["type"] == "one_time" and target["status"] == "pending" and occurrence is None:
            age = (now - datetime.fromisoformat(target["datetime"])).total_seconds()
            if 0 <= age <= self.data["settings"]["one_time_grace_seconds"]:
                return now + timedelta(seconds=1)
        return occurrence

    def next_bell(self) -> dict | None:
        if not self.global_enabled or self.stopping:
            return None
        # Duplicate times (including steps in different routines) share one
        # calendar calculation for this instant only. Never cache event status.
        recurring = {}
        best = None
        for key, target in self.targets():
            if (
                key in self.in_flight
                or not target["enabled"]
                or not target.get("routine_enabled", True)
            ):
                continue
            if target["type"] == "one_time":
                at = self.occurrence(target)
            else:
                days = (
                    tuple(target["weekdays"])
                    if target["type"] == "routine"
                    else (target["weekday"],)
                )
                slot = days, target["time"]
                if slot not in recurring:
                    recurring[slot] = self.occurrence(target)
                at = recurring[slot]
            if at is not None and (best is None or at < best[0]):
                best = (at, target)
        if best is None:
            return None
        return {"bell": best[1], "occurrence": best[0].isoformat()}


def routine_target(routine: dict, step: dict) -> dict:
    """Expose the same step fields to timers, audio and the panel."""
    return {
        **step,
        "id": f"{routine['id']}:{step['id']}",
        "type": "routine",
        "routine_id": routine["id"],
        "routine_name": routine["name"],
        "step_id": step["id"],
        "routine_enabled": routine["enabled"],
    }
