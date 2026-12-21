"""Payload-size budget enforcement and raw-distributor-dump scrubbing for MCP (M6)."""

from __future__ import annotations

import copy
from typing import Any

import orjson

DEFAULT_MAX_PAYLOAD_BYTES = 65_536
MIN_MAX_PAYLOAD_BYTES = 4_096
MAX_MAX_PAYLOAD_BYTES = 524_288

FORBIDDEN_RAW_KEYS: frozenset[str] = frozenset(
    {
        "raw_payload",
        "raw_json",
        "raw_response",
        "raw_product",
        "ProductVariations",
    }
)

_SHRINKABLE_LIST_KEYS: tuple[str, ...] = (
    "results",
    "pins",
    "pages",
    "matches",
    "lines",
    "all_flags",
    "bus_findings",
    "candidates",
    "tiers",
    "conflicts",
    "driver_hits",
    "whence_hits",
    "offers",
    "claims",
    "defects",
)

_SHRINKABLE_TEXT_KEYS: tuple[str, ...] = (
    "raw_text",
    "text",
    "excerpt",
    "snippet",
    "markdown",
)


def strip_raw_keys(obj: Any) -> Any:
    """Recursively remove forbidden raw distributor payload keys from dicts/lists."""
    if isinstance(obj, dict):
        return {
            k: strip_raw_keys(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and k in FORBIDDEN_RAW_KEYS)
        }
    if isinstance(obj, list):
        return [strip_raw_keys(item) for item in obj]
    if isinstance(obj, tuple):
        return [strip_raw_keys(item) for item in obj]
    return obj


def _serialized_size(payload: dict[str, Any]) -> int:
    return len(orjson.dumps(payload, option=orjson.OPT_SORT_KEYS))


def _shrink_strings_recursive(obj: Any, *, max_len: int, truncated_fields: set[str]) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and k in _SHRINKABLE_TEXT_KEYS and isinstance(v, str):
                if len(v) > max_len:
                    out[k] = v[:max_len] + "...[truncated]"
                    truncated_fields.add(k)
                else:
                    out[k] = v
            else:
                out[k] = _shrink_strings_recursive(
                    v, max_len=max_len, truncated_fields=truncated_fields
                )
        return out
    if isinstance(obj, list):
        return [
            _shrink_strings_recursive(item, max_len=max_len, truncated_fields=truncated_fields)
            for item in obj
        ]
    return obj


def _truncate_largest_list(obj: Any, *, truncated_fields: set[str], path: str = "") -> bool:
    """Find the longest shrinkable list (or nested list) and halve its length."""
    candidates: list[tuple[int, dict[str, Any], str, str]] = []

    def _walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if (
                    isinstance(k, str)
                    and k in _SHRINKABLE_LIST_KEYS
                    and isinstance(v, list)
                    and len(v) > 1
                ):
                    candidates.append((len(v), node, k, key_path))
                else:
                    _walk(v, key_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{prefix}[{idx}]")

    _walk(obj, path)
    if not candidates:
        return False

    # Prefer halving the longest list to converge deterministically in O(log N) passes.
    candidates.sort(key=lambda entry: (-entry[0], entry[3]))
    length, parent, key, key_path = candidates[0]
    new_len = max(1, length // 2)
    parent[key] = parent[key][:new_len]
    truncated_fields.add(key_path)
    return True


def _truncate_any_longest_string(obj: Any, *, max_len: int, truncated_fields: set[str]) -> bool:
    """Last-resort truncation of any string value longer than ``max_len``."""
    changed = False

    def _walk(node: Any, prefix: str) -> Any:
        nonlocal changed
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if k in ("truncated", "truncated_fields"):
                    out[k] = v
                elif isinstance(v, str) and len(v) > max_len:
                    out[k] = v[:max_len] + "...[truncated]"
                    truncated_fields.add(key_path)
                    changed = True
                else:
                    out[k] = _walk(v, key_path)
            return out
        if isinstance(node, list):
            return [_walk(item, f"{prefix}[{i}]") for i, item in enumerate(node)]
        return node

    mutated = _walk(obj, "")
    if changed and isinstance(obj, dict) and isinstance(mutated, dict):
        obj.clear()
        obj.update(mutated)
    return changed


def _drop_list_to_empty(obj: Any, *, truncated_fields: set[str]) -> bool:
    """If still over budget when shrinkable lists are length 1, empty the largest list."""
    candidates: list[tuple[int, dict[str, Any], str, str]] = []

    def _walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if (
                    isinstance(k, str)
                    and k in _SHRINKABLE_LIST_KEYS
                    and isinstance(v, list)
                    and len(v) >= 1
                ):
                    approx = len(orjson.dumps(v))
                    candidates.append((approx, node, k, key_path))
                else:
                    _walk(v, key_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{prefix}[{idx}]")

    _walk(obj, "")
    if not candidates:
        return False
    candidates.sort(key=lambda entry: (-entry[0], entry[3]))
    _approx, parent, key, key_path = candidates[0]
    parent[key] = []
    truncated_fields.add(key_path)
    return True


def _cap_truncated_fields(truncated_fields: set[str], max_items: int = 12) -> list[str]:
    """Bound truncated-field names so fallback metadata never exceeds payload limits."""
    shortened = sorted(
        {(name[:45] + "...") if len(name) > 48 else name for name in truncated_fields}
    )
    if len(shortened) <= max_items:
        return shortened
    extra = len(shortened) - max_items
    return [*shortened[:max_items], f"...(+{extra} more)"]


def _trim_large_dicts(obj: Any, *, max_keys: int, truncated_fields: set[str]) -> bool:
    """Trim oversized mapping values (e.g. large metadata dicts) to at most ``max_keys``."""
    changed = False

    def _walk(node: Any, prefix: str) -> Any:
        nonlocal changed
        if isinstance(node, dict):
            if prefix and len(node) > max_keys:
                changed = True
                truncated_fields.add(prefix)
                keys = sorted(node.keys())[:max_keys]
                return {k: _walk(node[k], f"{prefix}.{k}") for k in keys}
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k in ("truncated", "truncated_fields"):
                    out[k] = v
                else:
                    kp = f"{prefix}.{k}" if prefix else str(k)
                    out[k] = _walk(v, kp)
            return out
        if isinstance(node, list):
            return [_walk(item, f"{prefix}[{i}]") for i, item in enumerate(node)]
        return node

    mutated = _walk(obj, "")
    if changed and isinstance(obj, dict) and isinstance(mutated, dict):
        obj.clear()
        obj.update(mutated)
    return changed


def _mark_truncated(envelope: dict[str, Any], truncated_fields: set[str], max_bytes: int) -> None:
    capped = _cap_truncated_fields(truncated_fields, max_items=12)
    data = envelope.get("data")
    if isinstance(data, dict):
        data["truncated"] = True
        data["truncated_fields"] = capped
    warnings = envelope.get("warnings")
    msg = (
        f"PAYLOAD_TRUNCATED: MCP response exceeded max_payload_bytes={max_bytes}; "
        f"trimmed fields: {', '.join(capped)}."
    )
    if isinstance(warnings, list):
        replaced = False
        for idx, existing in enumerate(warnings):
            if isinstance(existing, str) and existing.startswith("PAYLOAD_TRUNCATED:"):
                warnings[idx] = msg
                replaced = True
                break
        if not replaced:
            warnings.append(msg)
    else:
        envelope["warnings"] = [msg]


def enforce_payload_budget(
    envelope: dict[str, Any],
    *,
    max_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Scrub raw distributor keys and deterministically bound serialized JSON size."""
    if not (MIN_MAX_PAYLOAD_BYTES <= max_bytes <= MAX_MAX_PAYLOAD_BYTES):
        raise ValueError(
            f"max_bytes must be between {MIN_MAX_PAYLOAD_BYTES} and {MAX_MAX_PAYLOAD_BYTES}, "
            f"got {max_bytes}"
        )

    cleaned: dict[str, Any] = strip_raw_keys(copy.deepcopy(envelope))
    if _serialized_size(cleaned) <= max_bytes:
        return cleaned

    truncated_fields: set[str] = set()

    # Phase 1: shrink known verbose text fields progressively.
    for max_len in (2000, 1000, 400, 160):
        data = cleaned.get("data")
        if isinstance(data, dict):
            cleaned["data"] = _shrink_strings_recursive(
                data, max_len=max_len, truncated_fields=truncated_fields
            )
        if truncated_fields:
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        if _serialized_size(cleaned) <= max_bytes:
            return cleaned

    # Phase 2: halve the largest shrinkable lists until within budget.
    for _ in range(48):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if not _truncate_largest_list(data, truncated_fields=truncated_fields):
            break
        _mark_truncated(cleaned, truncated_fields, max_bytes)
        if _serialized_size(cleaned) <= max_bytes:
            return cleaned

    # Phase 3: shrink any remaining long strings anywhere in data.
    for max_len in (500, 200, 80, 32):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if _truncate_any_longest_string(data, max_len=max_len, truncated_fields=truncated_fields):
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        if _serialized_size(cleaned) <= max_bytes:
            return cleaned

    # Phase 3b: trim oversized nested dicts (e.g., huge metadata maps).
    for max_keys in (16, 4, 0):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if _trim_large_dicts(data, max_keys=max_keys, truncated_fields=truncated_fields):
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        if _serialized_size(cleaned) <= max_bytes:
            return cleaned

    # Phase 4: empty the largest remaining shrinkable lists so the envelope stays valid JSON.
    for _ in range(24):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if not _drop_list_to_empty(data, truncated_fields=truncated_fields):
            break
        _mark_truncated(cleaned, truncated_fields, max_bytes)
        if _serialized_size(cleaned) <= max_bytes:
            return cleaned

    # Final fallback: strictly bounded metadata and constant-size emergency envelope guarantee.
    if _serialized_size(cleaned) > max_bytes:
        raw_meta = cleaned.get("meta")
        schema_ver = str(raw_meta.get("schema_version", "1")) if isinstance(raw_meta, dict) else "1"
        fallback_fields = _cap_truncated_fields(truncated_fields or {"data"}, max_items=8)
        cleaned = {
            "ok": bool(cleaned.get("ok", False)),
            "data": {
                "truncated": True,
                "truncated_fields": fallback_fields,
                "summary": "Response truncated to satisfy MCP payload budget.",
            },
            "warnings": [
                f"PAYLOAD_TRUNCATED: MCP response exceeded max_payload_bytes={max_bytes}."
            ],
            "meta": {"schema_version": schema_ver},
        }
    if _serialized_size(cleaned) > max_bytes:
        cleaned = {
            "ok": bool(cleaned.get("ok", False)),
            "data": {"truncated": True, "truncated_fields": ["data"]},
            "warnings": ["PAYLOAD_TRUNCATED"],
            "meta": {"schema_version": "1"},
        }
    assert _serialized_size(cleaned) <= max_bytes
    return cleaned
