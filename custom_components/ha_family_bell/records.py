"""Pure record checks and backup preparation. No Home Assistant state or templates."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from itertools import chain
from typing import Any
from uuid import uuid4

from .schedule import (
    BellValidationError,
    build_conversion_preview,
    normalize_bell,
    normalize_message_set,
    normalize_routine,
)
from .snapshot import timezone_key

COLLECTIONS = ("bells", "routines", "message_sets")
# Per-collection guard for the resulting schedule, including merged records.
# The existing per-routine/per-set limits (1,000) and text limits still apply.
# This is not a latency guarantee for every combination of nested records.
_MAX_RECORDS = 2000


def normalize_record(collection: str, raw: dict, timezone, *, fresh: bool = False) -> dict:
    """Normalizers build new records, including their nested lists and sources."""
    if not isinstance(raw, dict):
        raise BellValidationError("Records must be objects")
    if fresh:
        raw = {**raw, "id": None}
    if collection == "bells":
        result = normalize_bell(raw, timezone)
    elif collection == "routines":
        result = normalize_routine(raw)
    else:
        result = normalize_message_set(raw)
    revision = 1 if fresh else raw.get("revision", 1)
    if type(revision) is not int or revision < 1:
        raise BellValidationError("Invalid record revision")
    result["revision"] = revision
    return result


def prepare_import(raw_bells: list, timezone, existing: int) -> list[dict]:
    """Reject oversized legacy imports before processing any rows."""
    if len(raw_bells) + existing > _MAX_RECORDS:
        raise BellValidationError(f"Too many bells; limit is {_MAX_RECORDS}")
    return [
        normalize_record("bells", {**raw, "enabled": False}, timezone, fresh=True)
        for raw in raw_bells
    ]


def prepare_conversion(bells: list, bell_ids: list, name: str, timezone):
    """Build the routine and new sets together, isolated from committed bells."""
    preview = build_conversion_preview(bells, bell_ids, name)
    created_sets = [
        normalize_record("message_sets", item, timezone, fresh=True)
        for item in preview["message_sets"]
    ]
    mapping = {
        raw["key"]: item["id"]
        for raw, item in zip(preview["message_sets"], created_sets, strict=True)
    }
    for step in preview["routine"]["steps"]:
        if key := step["message_source"].pop("set_key", None):
            step["message_source"]["set_id"] = mapping[key]
    routine = normalize_record("routines", preview["routine"], timezone, fresh=True)
    return routine, created_sets


def template_texts(records: dict) -> list[str]:
    """Check IDs and links, collecting distinct templates in validation order."""
    for collection in COLLECTIONS:
        items = records[collection]
        if len(items) > _MAX_RECORDS:
            raise BellValidationError(f"Too many {collection}; limit is {_MAX_RECORDS}")
        if len(items) != len({item["id"] for item in items}):
            raise BellValidationError(f"Duplicate IDs in {collection}")
    valid_sets = {item["id"] for item in records["message_sets"]}
    texts = dict.fromkeys(
        item["text"] for message_set in records["message_sets"] for item in message_set["messages"]
    )
    steps = (step for routine in records["routines"] for step in routine["steps"])
    for target in chain(records["bells"], steps):
        source = target["message_source"]
        texts[source["template"]] = None
        if source["kind"] == "message_set":
            if source["set_id"] not in valid_sets:
                raise BellValidationError("A referenced message set does not exist")
            if not re.search(
                r"(?:{{|{%)[\s\S]*?\brandom_message\b[\s\S]*?(?:}}|%})", source["template"]
            ):
                raise BellValidationError(
                    "Use the Random message placeholder in the linked template"
                )
    return list(texts)


@dataclass(slots=True)
class PreparedRestore:
    """A validated structure, still awaiting HA's own template checks."""

    records: dict[str, list[dict[str, Any]]]
    templates: list[str]
    fingerprint: str

    @property
    def counts(self) -> dict[str, int]:
        return {key: len(items) for key, items in self.records.items()}


def prepare_restore(
    payload, mode, include_settings, timezone, revision, existing_counts, fingerprint
) -> PreparedRestore:
    """Build only incoming records. Preview never needs replacement IDs or a store copy."""
    if not isinstance(payload, dict) or payload.get("version") not in (1, 2):
        raise BellValidationError("Unsupported backup version")
    if mode not in ("merge", "replace"):
        raise BellValidationError("Choose merge or replace")
    zone = payload.get("timezone", timezone_key(timezone))
    if not isinstance(zone, str):
        raise BellValidationError("Invalid backup time zone")
    if zone != timezone_key(timezone):
        raise BellValidationError(
            "Backup time zone differs from Home Assistant. Convert its times before importing."
        )
    if include_settings and "settings" not in payload:
        raise BellValidationError("This backup does not contain announcement settings")
    for key in COLLECTIONS:
        raw = payload.get(key, [])
        if not isinstance(raw, list) or len(raw) > _MAX_RECORDS:
            raise BellValidationError("Invalid or oversized backup")
        if mode == "merge" and existing_counts[key] + len(raw) > _MAX_RECORDS:
            raise BellValidationError(f"Too many {key}; limit is {_MAX_RECORDS}")
    value = json.dumps([payload, mode, include_settings, revision], sort_keys=True)
    digest = hashlib.sha256(value.encode()).hexdigest()
    if fingerprint is not None and fingerprint != digest:
        raise BellValidationError("The schedule changed. Preview the restore again.")
    records = {
        key: [normalize_record(key, raw, timezone) for raw in payload.get(key, [])]
        for key in COLLECTIONS
    }
    # A backup must be self-contained, even if a missing ID exists in the live schedule.
    templates = template_texts(records)
    if fingerprint is not None:
        _remap_disabled(records)
    return PreparedRestore(records, templates, digest)


def _remap_disabled(records: dict) -> None:
    """Only change IDs, links and enabled flags on normalized, private records."""
    mapping = {item["id"]: str(uuid4()) for item in records["message_sets"]}
    for item in records["message_sets"]:
        item["id"] = mapping[item["id"]]
        item["revision"] = 1
        for message in item["messages"]:
            message["id"] = str(uuid4())
    for collection in ("bells", "routines"):
        for item in records[collection]:
            item.update(id=str(uuid4()), enabled=False, revision=1)
            targets = item["steps"] if collection == "routines" else [item]
            for target in targets:
                if collection == "routines":
                    target.update(id=str(uuid4()), enabled=False)
                source = target["message_source"]
                if source["kind"] == "message_set":
                    source["set_id"] = mapping[source["set_id"]]
