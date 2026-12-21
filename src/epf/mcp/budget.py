"""Payload-size budget enforcement and raw-distributor-dump scrubbing for MCP (M6)."""

from __future__ import annotations

import re
from typing import Any

import orjson

DEFAULT_MAX_PAYLOAD_BYTES = 65_536
MIN_MAX_PAYLOAD_BYTES = 4_096
MAX_MAX_PAYLOAD_BYTES = 524_288
MAX_JSON_DEPTH = 32
MAX_SANITIZE_NODES = 25_000

_DATA_IMAGE_URI_RE = re.compile(r"data:image/[^\s\"'<>]*", re.IGNORECASE)
_DATA_IMAGE_PLACEHOLDER = "[omitted: inline image data URI]"

_PROTECTED_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "pin_number",
        "pin_name",
        "ball_coord",
        "mpn",
        "mpn_norm",
        "base_electrical_key",
        "package_code",
        "scope",
        "pin_total",
        "pin_offset",
        "pin_returned",
        "pin_limit",
        "pins_truncated",
        "next_pin_offset",
        "truncated",
        "truncated_fields",
    }
)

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


def _sanitize_value(
    obj: Any,
    *,
    max_depth: int | None,
    max_nodes: int | None = MAX_SANITIZE_NODES,
    truncated_fields: set[str] | None,
) -> Any:
    """Iteratively clone containers, strip forbidden keys, scrub data URIs, and cap depth/nodes."""

    def _scrub_str(val: str) -> str:
        if "data:image/" in val.lower():
            return _DATA_IMAGE_URI_RE.sub(_DATA_IMAGE_PLACEHOLDER, val)
        return val

    if isinstance(obj, str):
        return _scrub_str(obj)
    if not isinstance(obj, (dict, list, tuple)):
        return obj

    if isinstance(obj, dict):
        root: Any = {}
        stack: list[tuple[Any, Any, int, str, frozenset[int]]] = [
            (obj, root, 0, "", frozenset({id(obj)}))
        ]
    else:
        root = []
        stack = [(obj, root, 0, "", frozenset({id(obj)}))]

    visited_containers = 1

    while stack:
        src, dst, depth, prefix, ancestors = stack.pop()
        if isinstance(src, dict):
            orig_str_keys = {k for k in src if isinstance(k, str)}
            for k, v in src.items():
                if isinstance(k, str) and k in FORBIDDEN_RAW_KEYS:
                    continue
                if isinstance(k, str):
                    safe_k: Any = _scrub_str(k)
                    if safe_k != k:
                        if safe_k in dst or safe_k in orig_str_keys:
                            suffix = 2
                            while f"{safe_k}_{suffix}" in dst or f"{safe_k}_{suffix}" in (
                                orig_str_keys - {k}
                            ):
                                suffix += 1
                            safe_k = f"{safe_k}_{suffix}"
                    elif safe_k in dst:
                        suffix = 2
                        while f"{safe_k}_{suffix}" in dst:
                            suffix += 1
                        safe_k = f"{safe_k}_{suffix}"
                else:
                    safe_k = k
                kp = f"{prefix}.{safe_k}" if prefix else str(safe_k)
                if isinstance(v, str):
                    dst[safe_k] = _scrub_str(v)
                elif isinstance(v, (dict, list, tuple)):
                    if id(v) in ancestors:
                        dst[safe_k] = "[truncated: cyclic reference]"
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    elif max_depth is not None and depth + 1 > max_depth:
                        dst[safe_k] = "[truncated: max depth exceeded]"
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    elif max_nodes is not None and visited_containers >= max_nodes:
                        dst[safe_k] = "[truncated: node budget exceeded]"
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    else:
                        visited_containers += 1
                        child: Any = {} if isinstance(v, dict) else []
                        dst[safe_k] = child
                        stack.append((v, child, depth + 1, kp, ancestors | {id(v)}))
                else:
                    dst[safe_k] = v
        else:
            for idx, item in enumerate(src):
                kp = f"{prefix}[{idx}]"
                if isinstance(item, str):
                    dst.append(_scrub_str(item))
                elif isinstance(item, (dict, list, tuple)):
                    if id(item) in ancestors:
                        dst.append("[truncated: cyclic reference]")
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    elif max_depth is not None and depth + 1 > max_depth:
                        dst.append("[truncated: max depth exceeded]")
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    elif max_nodes is not None and visited_containers >= max_nodes:
                        dst.append("[truncated: node budget exceeded]")
                        if truncated_fields is not None:
                            truncated_fields.add(kp)
                    else:
                        visited_containers += 1
                        child = {} if isinstance(item, dict) else []
                        dst.append(child)
                        stack.append((item, child, depth + 1, kp, ancestors | {id(item)}))
                else:
                    dst.append(item)
    return root


def strip_raw_keys(obj: Any) -> Any:
    """Recursively (iteratively) remove forbidden raw distributor keys and inline image URIs."""
    return _sanitize_value(
        obj,
        max_depth=None,
        max_nodes=MAX_SANITIZE_NODES,
        truncated_fields=None,
    )


def _try_serialized_size(payload: dict[str, Any]) -> int | None:
    try:
        return len(orjson.dumps(payload, option=orjson.OPT_SORT_KEYS))
    except (TypeError, ValueError, RecursionError):
        return None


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
        if isinstance(node, str):
            if len(node) > max_len:
                truncated_fields.add(prefix or "text")
                changed = True
                return node[:max_len] + "...[truncated]"
            return node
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
            protected = [k for k in sorted(node.keys()) if k in _PROTECTED_IDENTITY_KEYS]
            other = [k for k in sorted(node.keys()) if k not in _PROTECTED_IDENTITY_KEYS]
            if prefix and len(other) > max_keys:
                changed = True
                truncated_fields.add(prefix)
                keep_keys = protected + other[:max_keys]
                return {k: _walk(node[k], f"{prefix}.{k}") for k in keep_keys}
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

    truncated_fields: set[str] = set()
    cleaned: dict[str, Any] = _sanitize_value(
        envelope, max_depth=MAX_JSON_DEPTH, truncated_fields=truncated_fields
    )
    if truncated_fields:
        _mark_truncated(cleaned, truncated_fields, max_bytes)
    size = _try_serialized_size(cleaned)
    if size is not None and size <= max_bytes:
        return cleaned

    # Phase 1: shrink known verbose text fields progressively.
    for max_len in (2000, 1000, 400, 160):
        data = cleaned.get("data")
        if isinstance(data, dict):
            cleaned["data"] = _shrink_strings_recursive(
                data, max_len=max_len, truncated_fields=truncated_fields
            )
        if truncated_fields:
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        size = _try_serialized_size(cleaned)
        if size is not None and size <= max_bytes:
            return cleaned

    # Phase 2: halve the largest shrinkable lists until within budget.
    for _ in range(48):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if not _truncate_largest_list(data, truncated_fields=truncated_fields):
            break
        _mark_truncated(cleaned, truncated_fields, max_bytes)
        size = _try_serialized_size(cleaned)
        if size is not None and size <= max_bytes:
            return cleaned

    # Phase 3: shrink any remaining long strings anywhere in data (including list elements).
    for max_len in (500, 200, 80, 32):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if _truncate_any_longest_string(data, max_len=max_len, truncated_fields=truncated_fields):
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        size = _try_serialized_size(cleaned)
        if size is not None and size <= max_bytes:
            return cleaned

    # Phase 3b: trim oversized nested dicts (preserving identity keys).
    for max_keys in (16, 4, 0):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if _trim_large_dicts(data, max_keys=max_keys, truncated_fields=truncated_fields):
            _mark_truncated(cleaned, truncated_fields, max_bytes)
        size = _try_serialized_size(cleaned)
        if size is not None and size <= max_bytes:
            return cleaned

    # Phase 4: empty the largest remaining shrinkable lists so the envelope stays valid JSON.
    for _ in range(24):
        data = cleaned.get("data")
        if not isinstance(data, dict):
            break
        if not _drop_list_to_empty(data, truncated_fields=truncated_fields):
            break
        _mark_truncated(cleaned, truncated_fields, max_bytes)
        size = _try_serialized_size(cleaned)
        if size is not None and size <= max_bytes:
            return cleaned

    # Final fallback: strictly bounded metadata and constant-size emergency envelope guarantee.
    size = _try_serialized_size(cleaned)
    if size is None or size > max_bytes:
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
    size = _try_serialized_size(cleaned)
    if size is None or size > max_bytes:
        cleaned = {
            "ok": bool(cleaned.get("ok", False)),
            "data": {"truncated": True, "truncated_fields": ["data"]},
            "warnings": ["PAYLOAD_TRUNCATED"],
            "meta": {"schema_version": "1"},
        }
    assert _serialized_size(cleaned) <= max_bytes
    return cleaned
