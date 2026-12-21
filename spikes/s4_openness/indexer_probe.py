#!/usr/bin/env python3
"""Spike S4 — Upstream Mainline Driver & linux-firmware/WHENCE Indexer Probe.

Compiles shallow/sparse checkouts of:
  - torvalds/linux (Documentation/devicetree/bindings + key phone driver subtrees)
  - libcamera (src/libcamera/sensor + src/ipa + src/libcamera/pipeline)
  - linux-firmware (WHENCE)
  - u-boot (doc/device-tree-bindings + targeted drivers)
  - zephyr (dts/bindings + targeted drivers)

into a local SQLite WAL + FTS5 metadata store, benchmarks lookup latency across
9 open-phone test chips, estimates full-Linux-drivers/ sizing, and emits a small
(< 50 KB) golden JSON sample fixture for M4 verification.

Run:
  uv run --python 3.12 --with pyyaml python spikes/s4_openness/indexer_probe.py \
      --root /tmp/epf-spike-s4 \
      --db /tmp/epf-spike-s4/upstream.sqlite \
      --out tests/fixtures/spikes/openness/golden_sample.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

try:
    YAML_LOADER: Any = yaml.CSafeLoader
except AttributeError:  # pragma: no cover
    YAML_LOADER = yaml.SafeLoader

TEST_CHIPS = [
    "imx219",
    "ov5640",
    "gt911",
    "rk809",
    "bq25895",
    "wm8960",
    "wcn3990",
    "qcm6490",
    "s6e3fa7",
]

LINUX_SPARSE_DRIVER_SUBTREES = [
    "drivers/media/i2c",
    "drivers/gpu/drm/panel",
    "drivers/mfd",
    "drivers/regulator",
    "drivers/input/touchscreen",
    "drivers/net/wireless",
    "sound/soc/codecs",
]

# Full-tree Linux .c counts measured via `git ls-tree -r --name-only HEAD` (no blob fetch).
# Fallback defaults are replaced live if the git repo is available.
DEFAULT_LINUX_FULL_COUNTS = {
    "drivers_c_files": 22659,
    "sound_c_files": 1918,
}

# --- C match table regexes ---
MATCH_TABLE_HEADER_RE = re.compile(
    r"\bstruct\s+"
    r"(of_device_id|i2c_device_id|spi_device_id|platform_device_id|"
    r"pci_device_id|usb_device_id|acpi_device_id|sdio_device_id|udevice_id)"
    r"\s+(\w+)\s*\[\s*\]\s*=",
    re.MULTILINE,
)

OF_COMPAT_ENTRY_RE = re.compile(r'\.compatible\s*=\s*"([^"]+)"')
ID_ENTRY_RE = re.compile(r'(?:\{\s*\.name\s*=\s*"([^"]+)"|\{\s*\.id\s*=\s*"([^"]+)"|\{\s*"([^"]+)"\s*[,}])')
PCI_VENDOR_DEV_RE = re.compile(
    r"PCI_(?:DEVICE|VDEVICE|DEVICE_SUB|DEVICE_CLASS)\s*\(\s*([^,)]+)\s*,\s*([^,)]+)"
)
USB_DEVICE_RE = re.compile(
    r"USB_(?:DEVICE|DEVICE_VER|DEVICE_AND_INTERFACE_INFO|DEVICE_INTERFACE_CLASS)\s*\(\s*([^,)]+)\s*,\s*([^,)]+)"
)
MAKEFILE_OBJ_RE = re.compile(r"obj-\$\((CONFIG_[A-Za-z0-9_]+)\)\s*\+=\s*(.+)")
# libcamera sensorProps entries: { "imx219", {
LIBCAMERA_SENSOR_RE = re.compile(r'^\t\t\{\s*"([a-zA-Z0-9_.-]+)"\s*,\s*\{', re.MULTILINE)
# Zephyr driver compat macro: #define DT_DRV_COMPAT vendor_part
ZEPHYR_DRV_COMPAT_RE = re.compile(r"^\s*#define\s+DT_DRV_COMPAT\s+([a-zA-Z0-9_]+)", re.MULTILINE)
# Simple YAML fast-path fallback regex for compatible strings
YAML_COMPAT_FALLBACK_RE = re.compile(r"""(?:const|enum):\s*["']?([a-z0-9][a-z0-9,._+-]+)["']?|-\s*["']?([a-z0-9]+,[a-z0-9._+-]+)["']?""")
# WHENCE field line
WHENCE_FIELD_RE = re.compile(r"^([A-Z][A-Za-z-]+):\s*(.*)$")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS repo_meta (
    repo TEXT PRIMARY KEY,
    commit_sha TEXT NOT NULL,
    url TEXT,
    files_scanned INTEGER NOT NULL,
    entries_indexed INTEGER NOT NULL,
    index_seconds REAL NOT NULL,
    sync_seconds REAL,
    checkout_bytes_du INTEGER
);

CREATE TABLE IF NOT EXISTS driver_entries (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_range TEXT NOT NULL,
    compatible_string TEXT,
    subsystem TEXT NOT NULL,
    driver_symbol TEXT,
    bus_or_match_type TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_driver_compat ON driver_entries(compatible_string);
CREATE INDEX IF NOT EXISTS idx_driver_repo_type ON driver_entries(repo, bus_or_match_type);
CREATE INDEX IF NOT EXISTS idx_driver_symbol ON driver_entries(driver_symbol);

CREATE VIRTUAL TABLE IF NOT EXISTS driver_entries_fts USING fts5(
    compatible_string,
    driver_symbol,
    file_path,
    subsystem,
    content='driver_entries',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS whence_firmware (
    id INTEGER PRIMARY KEY,
    commit_sha TEXT NOT NULL,
    driver_name TEXT NOT NULL,
    driver_desc TEXT,
    firmware_files TEXT NOT NULL,
    firmware_count INTEGER NOT NULL,
    license_summary TEXT,
    spdx_ids TEXT NOT NULL,
    redistributable_class TEXT NOT NULL,
    line_range TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_whence_driver ON whence_firmware(driver_name);
CREATE INDEX IF NOT EXISTS idx_whence_class ON whence_firmware(redistributable_class);

CREATE VIRTUAL TABLE IF NOT EXISTS whence_fts USING fts5(
    driver_name,
    driver_desc,
    firmware_files,
    license_summary,
    content='whence_firmware',
    content_rowid='id',
    tokenize='unicode61'
);
"""


def git_rev_parse(repo: Path) -> str:
    p = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, text=True, capture_output=True)
    return p.stdout.strip() if p.returncode == 0 else "unknown"


def git_c_file_count(repo: Path, prefix: str) -> int | None:
    p = subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD", prefix], cwd=repo, text=True, capture_output=True)
    if p.returncode != 0:
        return None
    return sum(1 for line in p.stdout.splitlines() if line.endswith(".c"))


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def find_table_end(text: str, open_brace: int) -> int:
    """Find matching closing brace of a C initializer array, ignoring strings/comments."""
    depth = 0
    i = open_brace
    n = len(text)
    in_str = False
    in_chr = False
    in_line_cmt = False
    in_blk_cmt = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_cmt:
            if ch == "\n":
                in_line_cmt = False
        elif in_blk_cmt:
            if ch == "*" and nxt == "/":
                in_blk_cmt = False
                i += 1
        elif in_str:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_str = False
        elif in_chr:
            if ch == "\\":
                i += 1
            elif ch == "'":
                in_chr = False
        else:
            if ch == "/" and nxt == "/":
                in_line_cmt = True
                i += 1
            elif ch == "/" and nxt == "*":
                in_blk_cmt = True
                i += 1
            elif ch == '"':
                in_str = True
            elif ch == "'":
                in_chr = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return min(n - 1, open_brace + 4096)


def parse_makefile_kconfigs(directory: Path) -> dict[str, str]:
    """Map .c stem (e.g. 'imx219') -> CONFIG_* symbol from sibling Makefile."""
    mk = directory / "Makefile"
    mapping: dict[str, str] = {}
    if not mk.is_file():
        return mapping
    txt = mk.read_text(errors="replace")
    # Join backslash continuations
    txt = re.sub(r"\\\n\s*", " ", txt)
    for m in MAKEFILE_OBJ_RE.finditer(txt):
        cfg = m.group(1)
        for tok in m.group(2).split():
            if tok.endswith(".o"):
                mapping.setdefault(tok[:-2], cfg)
    return mapping


def extract_yaml_compatibles(node: Any, out: set[str]) -> None:
    """Recursively collect compatible strings from a parsed DT binding YAML subtree."""
    if isinstance(node, str):
        if "," in node or re.match(r"^[a-z][a-z0-9._+-]+$", node):
            if len(node) <= 100 and " " not in node and "/" not in node:
                out.add(node)
    elif isinstance(node, dict):
        for k, v in node.items():
            if k in ("const", "enum", "items", "contains", "oneOf", "anyOf", "allOf"):
                extract_yaml_compatibles(v, out)
    elif isinstance(node, list):
        for item in node:
            extract_yaml_compatibles(item, out)


def find_compatible_nodes(obj: Any, found: list[Any]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "compatible":
                if isinstance(v, (dict, str, list)):
                    found.append(v)
            else:
                find_compatible_nodes(v, found)
    elif isinstance(obj, list):
        for item in obj:
            find_compatible_nodes(item, found)


def parse_dt_yaml_file(
    repo_name: str,
    commit_sha: str,
    file_path: Path,
    repo_root: Path,
    subsystem: str,
    match_type: str,
    stats: Counter[str],
) -> list[tuple[Any, ...]]:
    rel = file_path.relative_to(repo_root).as_posix()
    text = file_path.read_text(errors="replace")
    lines = text.splitlines()
    compat_set: set[str] = set()
    used_fallback = False

    # Fast check: skip YAML files that don't mention compatible at all
    if "compatible:" not in text:
        return []

    try:
        doc = yaml.load(text, Loader=YAML_LOADER)
        nodes: list[Any] = []
        find_compatible_nodes(doc, nodes)
        for node in nodes:
            extract_yaml_compatibles(node, compat_set)
        # Filter out pure JSON Schema type tokens
        compat_set -= {
            "string", "array", "object", "boolean", "integer", "number",
            "true", "false", "null", "deprecated",
        }
        # Also ignore bare generic words unless comma-separated vendor,part
        cleaned = set()
        for c in compat_set:
            if "," in c or match_type == "zephyr_dt_binding":
                cleaned.add(c)
        compat_set = cleaned
        stats["yaml_ok"] += 1
    except Exception:
        used_fallback = True
        stats["yaml_parse_error"] += 1
        in_compat = False
        compat_indent = 0
        for line in lines:
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if stripped.startswith("compatible:"):
                in_compat = True
                compat_indent = indent
                continue
            if in_compat:
                if stripped and not stripped.startswith("#") and indent <= compat_indent:
                    in_compat = False
                    continue
                for m in YAML_COMPAT_FALLBACK_RE.finditer(stripped):
                    val = m.group(1) or m.group(2)
                    if val and "," in val:
                        compat_set.add(val)

    if used_fallback:
        stats["yaml_fallback_extracted"] += len(compat_set)

    # Locate exact line number for each compatible string, preferring lines
    # after the `compatible:` key (avoiding `$id:` or filename comments).
    rows: list[tuple[Any, ...]] = []
    compat_start_line = 1
    for idx, ln in enumerate(lines, 1):
        if re.match(r"^\s*compatible:\s*", ln):
            compat_start_line = idx
            break

    line_index: dict[str, int] = {}
    for idx in range(compat_start_line, len(lines) + 1):
        ln = lines[idx - 1]
        for c in compat_set:
            if c not in line_index and c in ln:
                line_index[c] = idx
    # Fallback scan from line 1 if not found after first `compatible:`
    if len(line_index) < len(compat_set):
        for idx, ln in enumerate(lines, 1):
            for c in compat_set:
                if c not in line_index and c in ln:
                    line_index[c] = idx

    for c in sorted(compat_set):
        ln_no = line_index.get(c, 1)
        rows.append((
            repo_name,
            commit_sha,
            rel,
            f"{ln_no}-{ln_no}",
            c,
            subsystem,
            None,
            match_type,
        ))
    return rows


def parse_c_match_tables(
    repo_name: str,
    commit_sha: str,
    file_path: Path,
    repo_root: Path,
    subsystem: str,
    kconfig_map: dict[str, str],
    prefix: str = "",
) -> list[tuple[Any, ...]]:
    rel = file_path.relative_to(repo_root).as_posix()
    text = file_path.read_text(errors="replace")
    if "device_id" not in text and "udevice_id" not in text:
        return []

    rows: list[tuple[Any, ...]] = []
    cfg_sym = kconfig_map.get(file_path.stem)

    for m in MATCH_TABLE_HEADER_RE.finditer(text):
        struct_type = m.group(1)
        table_sym = m.group(2)
        brace_pos = text.find("{", m.end())
        if brace_pos == -1 or brace_pos - m.end() > 80:
            continue
        end_pos = find_table_end(text, brace_pos)
        body = text[brace_pos : end_pos + 1]
        base_offset = brace_pos
        tbl_start_line = line_of(text, m.start())
        tbl_end_line = line_of(text, end_pos)
        driver_sym = cfg_sym or table_sym
        match_type = f"{prefix}{struct_type}"

        if struct_type in ("of_device_id", "udevice_id"):
            for cm in OF_COMPAT_ENTRY_RE.finditer(body):
                ln = line_of(text, base_offset + cm.start())
                rows.append((
                    repo_name, commit_sha, rel, f"{ln}-{ln}",
                    cm.group(1), subsystem, driver_sym, match_type,
                ))
        elif struct_type == "pci_device_id":
            for pm in PCI_VENDOR_DEV_RE.finditer(body):
                ln = line_of(text, base_offset + pm.start())
                ident = f"pci:{pm.group(1).strip()}:{pm.group(2).strip()}"
                rows.append((
                    repo_name, commit_sha, rel, f"{ln}-{ln}",
                    ident, subsystem, driver_sym, match_type,
                ))
        elif struct_type == "usb_device_id":
            for um in USB_DEVICE_RE.finditer(body):
                ln = line_of(text, base_offset + um.start())
                ident = f"usb:{um.group(1).strip()}:{um.group(2).strip()}"
                rows.append((
                    repo_name, commit_sha, rel, f"{ln}-{ln}",
                    ident, subsystem, driver_sym, match_type,
                ))
        else:
            # i2c_device_id, spi_device_id, platform_device_id, acpi_device_id, sdio_device_id
            seen_in_tbl: set[str] = set()
            for im in ID_ENTRY_RE.finditer(body):
                # Skip comments or empty sentinel braces
                raw_match = im.group(1) or im.group(2) or im.group(3)
                if not raw_match or raw_match in seen_in_tbl:
                    continue
                if raw_match.startswith("/*"):
                    continue
                seen_in_tbl.add(raw_match)
                ln = line_of(text, base_offset + im.start())
                rows.append((
                    repo_name, commit_sha, rel, f"{ln}-{ln}",
                    raw_match, subsystem, driver_sym, match_type,
                ))
            if not seen_in_tbl and tbl_end_line >= tbl_start_line:
                # Track table even if macro-generated entries couldn't be statically parsed
                pass

    return rows


def index_linux(root: Path, sync_meta: dict[str, Any]) -> tuple[list[tuple[Any, ...]], dict[str, Any], Counter[str]]:
    t0 = time.perf_counter()
    linux = root / "linux"
    sha = git_rev_parse(linux)
    rows: list[tuple[Any, ...]] = []
    files_scanned = 0
    stats: Counter[str] = Counter()

    # 1. DT binding YAMLs
    dt_dir = linux / "Documentation/devicetree/bindings"
    if dt_dir.is_dir():
        for p in sorted(dt_dir.rglob("*.yaml")):
            files_scanned += 1
            rel = p.relative_to(dt_dir).as_posix()
            subsys = rel.split("/", 1)[0] if "/" in rel else "root"
            rows.extend(parse_dt_yaml_file("torvalds/linux", sha, p, linux, subsys, "dt_binding_yaml", stats))

    # 2. Key phone driver subtrees
    kconfig_cache: dict[Path, dict[str, str]] = {}
    scanned_c_files = 0
    for sub in LINUX_SPARSE_DRIVER_SUBTREES:
        sdir = linux / sub
        if not sdir.is_dir():
            continue
        for p in sorted(sdir.rglob("*.c")):
            files_scanned += 1
            scanned_c_files += 1
            parent = p.parent
            if parent not in kconfig_cache:
                kconfig_cache[parent] = parse_makefile_kconfigs(parent)
            rows.extend(parse_c_match_tables("torvalds/linux", sha, p, linux, sub, kconfig_cache[parent]))

    dt = time.perf_counter() - t0
    stats["linux_scanned_c_files"] = scanned_c_files
    meta = {
        "repo": "torvalds/linux",
        "commit_sha": sha,
        "url": sync_meta.get("url", "https://github.com/torvalds/linux.git"),
        "files_scanned": files_scanned,
        "entries_indexed": len(rows),
        "index_seconds": round(dt, 4),
        "sync_seconds": sync_meta.get("total_sync_s"),
        "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
    }
    return rows, meta, stats


def index_libcamera(root: Path, sync_meta: dict[str, Any]) -> tuple[list[tuple[Any, ...]], dict[str, Any]]:
    t0 = time.perf_counter()
    lc = root / "libcamera"
    sha = git_rev_parse(lc)
    rows: list[tuple[Any, ...]] = []
    files_scanned = 0

    # 1. camera_sensor_properties.cpp
    csp = lc / "src/libcamera/sensor/camera_sensor_properties.cpp"
    if csp.is_file():
        files_scanned += 1
        text = csp.read_text(errors="replace")
        rel = csp.relative_to(lc).as_posix()
        # Narrow scan to inside sensorProps map initializer
        start_idx = text.find("sensorProps = {")
        end_idx = text.find("};\n\n\tconst auto it", start_idx) if start_idx != -1 else -1
        if start_idx != -1:
            region = text[start_idx : end_idx if end_idx != -1 else len(text)]
            for m in LIBCAMERA_SENSOR_RE.finditer(region):
                sensor_id = m.group(1)
                ln = line_of(text, start_idx + m.start())
                rows.append((
                    "libcamera", sha, rel, f"{ln}-{ln}",
                    sensor_id, "sensor", f"libcamera::{sensor_id}", "libcamera_sensor",
                ))

    # 2. src/ipa/ modules
    ipa_root = lc / "src/ipa"
    if ipa_root.is_dir():
        for entry in sorted(ipa_root.iterdir()):
            if not entry.is_dir():
                continue
            files_scanned += 1
            rows.append((
                "libcamera", sha, entry.relative_to(lc).as_posix(), "1-1",
                entry.name, "ipa", f"ipa::{entry.name}", "libcamera_ipa",
            ))
            # Also capture sensor tuning YAML files if present under data/
            for yml in sorted(entry.rglob("*.yaml")):
                files_scanned += 1
                stem = yml.stem
                if stem != "uncalibrated" and stem != "example":
                    rows.append((
                        "libcamera", sha, yml.relative_to(lc).as_posix(), "1-1",
                        stem, f"ipa/{entry.name}", f"ipa::{entry.name}", "libcamera_ipa_tuning",
                    ))

    # 3. src/libcamera/pipeline/ modules
    pipe_root = lc / "src/libcamera/pipeline"
    if pipe_root.is_dir():
        for entry in sorted(pipe_root.iterdir()):
            if not entry.is_dir():
                continue
            files_scanned += 1
            rows.append((
                "libcamera", sha, entry.relative_to(lc).as_posix(), "1-1",
                entry.name, "pipeline", f"pipeline::{entry.name}", "libcamera_pipeline",
            ))

    dt = time.perf_counter() - t0
    meta = {
        "repo": "libcamera",
        "commit_sha": sha,
        "url": sync_meta.get("url", "https://git.libcamera.org/libcamera/libcamera.git"),
        "files_scanned": files_scanned,
        "entries_indexed": len(rows),
        "index_seconds": round(dt, 4),
        "sync_seconds": sync_meta.get("total_sync_s"),
        "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
    }
    return rows, meta


def classify_whence_license(lic_text: str, spdx_ids: list[str]) -> str:
    low = lic_text.lower()
    spdx_low = " ".join(spdx_ids).lower()
    if not low and not spdx_low:
        return "unknown"
    if "no source visible" in low or "allegedly gpl" in low:
        return "open_source_no_source_visible"
    if "non-redistribut" in low or "not redistribut" in low or "no redistribution" in low:
        return "restricted_or_non_redistributable"
    if "redistribut" in low or "free software" in low or "gpl" in low or "bsd" in low or "mit" in low:
        return "redistributable"
    if any(tok in spdx_low for tok in ("gpl", "bsd", "mit", "apache", "licenseref-licence.")):
        return "redistributable"
    return "unknown"


def index_whence(root: Path, sync_meta: dict[str, Any]) -> tuple[list[tuple[Any, ...]], dict[str, Any], Counter[str]]:
    t0 = time.perf_counter()
    lf = root / "linux-firmware"
    whence_path = lf / "WHENCE"
    sha = git_rev_parse(lf)
    rows: list[tuple[Any, ...]] = []
    stats: Counter[str] = Counter()
    if not whence_path.is_file():
        return rows, {
            "repo": "linux-firmware",
            "commit_sha": sha,
            "url": sync_meta.get("url", ""),
            "files_scanned": 0,
            "entries_indexed": 0,
            "index_seconds": 0.0,
            "sync_seconds": sync_meta.get("total_sync_s"),
            "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
        }, stats

    lines = whence_path.read_text(errors="replace").splitlines()
    sep_re = re.compile(r"^-{10,}\s*$")

    # Split into line-numbered stanzas
    stanzas: list[tuple[int, int, list[str]]] = []
    start_ln = 1
    buf: list[str] = []
    for idx, line in enumerate(lines, 1):
        if sep_re.match(line):
            if buf:
                stanzas.append((start_ln, idx - 1, buf))
            buf = []
            start_ln = idx + 1
        else:
            buf.append(line)
    if buf:
        stanzas.append((start_ln, len(lines), buf))

    for s_ln, e_ln, blk in stanzas:
        drivers: list[str] = []
        fw_files: list[str] = []
        lic_lines: list[str] = []
        spdx_ids: list[str] = []
        in_lic = False

        for line in blk:
            m = WHENCE_FIELD_RE.match(line)
            if m:
                key, val = m.group(1), m.group(2).strip()
                in_lic = False
                if key == "Driver":
                    drivers.append(val)
                elif key in ("File", "RawFile"):
                    fw_files.append(val)
                elif key == "Link":
                    # e.g. "foo -> bar"
                    fw_files.append(val.split("->", 1)[0].strip())
                elif key in ("Licence", "License"):
                    if key == "Licence":
                        stats["whence_british_licence"] += 1
                    else:
                        stats["whence_us_license"] += 1
                    lic_lines.append(val)
                    in_lic = True
                elif key == "SPDX-License-Identifier":
                    spdx_ids.append(val)
                    stats["whence_spdx"] += 1
            elif in_lic and line.strip():
                # Continuation of multi-line Licence: paragraph
                lic_lines.append(line.strip())
            elif in_lic and not line.strip():
                in_lic = False

        if not drivers:
            continue
        if len(drivers) > 1:
            stats["whence_multi_driver_stanzas"] += 1
        if not fw_files:
            stats["whence_no_files_stanzas"] += 1

        driver_raw = drivers[0]
        if " - " in driver_raw:
            dname, ddesc = driver_raw.split(" - ", 1)
        else:
            dname, ddesc = driver_raw, None
            stats["whence_driver_no_hyphen"] += 1

        lic_summary = " ".join(lic_lines).strip()
        if len(lic_summary) > 400:
            lic_summary = lic_summary[:397] + "..."
        rclass = classify_whence_license(lic_summary, spdx_ids)
        stats[f"whence_class_{rclass}"] += 1

        # Deduplicate firmware files and SPDX IDs preserving order
        dedup_fw = list(dict.fromkeys(fw_files))
        dedup_spdx = list(dict.fromkeys(spdx_ids))
        rows.append((
            sha,
            dname.strip(),
            ddesc.strip() if ddesc else None,
            json.dumps(dedup_fw),
            len(dedup_fw),
            lic_summary or None,
            json.dumps(dedup_spdx),
            rclass,
            f"{s_ln}-{e_ln}",
        ))

    dt = time.perf_counter() - t0
    stats["whence_stanzas_total"] = len(stanzas)
    meta = {
        "repo": "linux-firmware",
        "commit_sha": sha,
        "url": sync_meta.get("url", "https://gitlab.com/kernel-firmware/linux-firmware.git"),
        "files_scanned": 1,
        "entries_indexed": len(rows),
        "index_seconds": round(dt, 4),
        "sync_seconds": sync_meta.get("total_sync_s"),
        "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
    }
    return rows, meta, stats


def index_uboot(root: Path, sync_meta: dict[str, Any]) -> tuple[list[tuple[Any, ...]], dict[str, Any], Counter[str]]:
    t0 = time.perf_counter()
    ub = root / "u-boot"
    stats: Counter[str] = Counter()
    if not ub.is_dir():
        return [], {"repo": "u-boot", "commit_sha": "absent", "url": "", "files_scanned": 0, "entries_indexed": 0, "index_seconds": 0.0, "sync_seconds": None, "checkout_bytes_du": None}, stats
    sha = git_rev_parse(ub)
    rows: list[tuple[Any, ...]] = []
    files_scanned = 0

    for sub in ("drivers/video", "drivers/power/pmic", "drivers/input"):
        sdir = ub / sub
        if not sdir.is_dir():
            continue
        kcfg_cache: dict[Path, dict[str, str]] = {}
        for p in sorted(sdir.rglob("*.c")):
            files_scanned += 1
            if p.parent not in kcfg_cache:
                kcfg_cache[p.parent] = parse_makefile_kconfigs(p.parent)
            rows.extend(parse_c_match_tables("u-boot", sha, p, ub, sub, kcfg_cache[p.parent], prefix="uboot_"))

    dt = time.perf_counter() - t0
    meta = {
        "repo": "u-boot",
        "commit_sha": sha,
        "url": sync_meta.get("url", "https://github.com/u-boot/u-boot.git"),
        "files_scanned": files_scanned,
        "entries_indexed": len(rows),
        "index_seconds": round(dt, 4),
        "sync_seconds": sync_meta.get("total_sync_s"),
        "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
    }
    return rows, meta, stats


def index_zephyr(root: Path, sync_meta: dict[str, Any]) -> tuple[list[tuple[Any, ...]], dict[str, Any], Counter[str]]:
    t0 = time.perf_counter()
    zp = root / "zephyr"
    stats: Counter[str] = Counter()
    if not zp.is_dir():
        return [], {"repo": "zephyr", "commit_sha": "absent", "url": "", "files_scanned": 0, "entries_indexed": 0, "index_seconds": 0.0, "sync_seconds": None, "checkout_bytes_du": None}, stats
    sha = git_rev_parse(zp)
    rows: list[tuple[Any, ...]] = []
    files_scanned = 0

    # 1. dts/bindings/**/*.yaml
    dt_dir = zp / "dts/bindings"
    if dt_dir.is_dir():
        for p in sorted(dt_dir.rglob("*.yaml")):
            files_scanned += 1
            rel = p.relative_to(dt_dir).as_posix()
            subsys = rel.split("/", 1)[0] if "/" in rel else "root"
            rows.extend(parse_dt_yaml_file("zephyr", sha, p, zp, subsys, "zephyr_dt_binding", stats))

    # 2. drivers/{sensor,display,input} DT_DRV_COMPAT
    for sub in ("drivers/sensor", "drivers/display", "drivers/input"):
        sdir = zp / sub
        if not sdir.is_dir():
            continue
        for p in sorted(sdir.rglob("*.c")):
            files_scanned += 1
            txt = p.read_text(errors="replace")
            if "DT_DRV_COMPAT" not in txt:
                continue
            rel = p.relative_to(zp).as_posix()
            for m in ZEPHYR_DRV_COMPAT_RE.finditer(txt):
                ln = line_of(txt, m.start())
                compat_underscore = m.group(1)
                # Normalize underscore to vendor,part form only as a hint? Keep exact DT_DRV_COMPAT
                rows.append((
                    "zephyr", sha, rel, f"{ln}-{ln}",
                    compat_underscore, sub, p.stem, "zephyr_dt_drv_compat",
                ))

    dt = time.perf_counter() - t0
    meta = {
        "repo": "zephyr",
        "commit_sha": sha,
        "url": sync_meta.get("url", "https://github.com/zephyrproject-rtos/zephyr.git"),
        "files_scanned": files_scanned,
        "entries_indexed": len(rows),
        "index_seconds": round(dt, 4),
        "sync_seconds": sync_meta.get("total_sync_s"),
        "checkout_bytes_du": sync_meta.get("disk_bytes_du"),
    }
    return rows, meta, stats


def build_sqlite(
    db_path: Path,
    driver_rows: list[tuple[Any, ...]],
    whence_rows: list[tuple[Any, ...]],
    metas: list[dict[str, Any]],
) -> float:
    t0 = time.perf_counter()
    if db_path.exists():
        db_path.unlink()
    for suf in ("-wal", "-shm"):
        p = Path(str(db_path) + suf)
        if p.exists():
            p.unlink()

    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA_SQL)
    con.executemany(
        """INSERT INTO driver_entries
           (repo, commit_sha, file_path, line_range, compatible_string, subsystem, driver_symbol, bus_or_match_type)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        driver_rows,
    )
    con.executemany(
        """INSERT INTO whence_firmware
           (commit_sha, driver_name, driver_desc, firmware_files, firmware_count, license_summary, spdx_ids, redistributable_class, line_range)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        whence_rows,
    )
    con.executemany(
        """INSERT INTO repo_meta
           (repo, commit_sha, url, files_scanned, entries_indexed, index_seconds, sync_seconds, checkout_bytes_du)
           VALUES (:repo, :commit_sha, :url, :files_scanned, :entries_indexed, :index_seconds, :sync_seconds, :checkout_bytes_du)""",
        metas,
    )
    con.execute("INSERT INTO driver_entries_fts(driver_entries_fts) VALUES('rebuild')")
    con.execute("INSERT INTO whence_fts(whence_fts) VALUES('rebuild')")
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("VACUUM")
    con.close()
    return round(time.perf_counter() - t0, 4)


def query_chip_fts(con: sqlite3.Connection, chip: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # Prefix/token match in FTS5; wrap safely in double quotes with * for suffix drift
    # e.g. "imx219"* catches imx219, sony,imx219; also run LIKE fallback if substring inside token
    q = f'"{chip}"*'
    d_rows = con.execute(
        """SELECT d.repo, d.commit_sha, d.file_path, d.line_range, d.compatible_string,
                  d.subsystem, d.driver_symbol, d.bus_or_match_type
           FROM driver_entries_fts f
           JOIN driver_entries d ON d.id = f.rowid
           WHERE driver_entries_fts MATCH ?
           LIMIT 50""",
        (q,),
    ).fetchall()
    w_rows = con.execute(
        """SELECT w.commit_sha, w.driver_name, w.driver_desc, w.firmware_count,
                  w.license_summary, w.spdx_ids, w.redistributable_class, w.line_range
           FROM whence_fts f
           JOIN whence_firmware w ON w.id = f.rowid
           WHERE whence_fts MATCH ?
           LIMIT 20""",
        (q,),
    ).fetchall()
    drivers = [
        {
            "repo": r[0], "commit_sha": r[1], "file_path": r[2], "line_range": r[3],
            "compatible_string": r[4], "subsystem": r[5], "driver_symbol": r[6],
            "bus_or_match_type": r[7],
        }
        for r in d_rows
    ]
    whence = [
        {
            "commit_sha": r[0], "driver_name": r[1], "driver_desc": r[2],
            "firmware_count": r[3], "license_summary": r[4],
            "spdx_ids": json.loads(r[5]), "redistributable_class": r[6],
            "line_range": r[7],
        }
        for r in w_rows
    ]
    return drivers, whence


def query_chip_like(con: sqlite3.Connection, chip: str) -> list[dict[str, Any]]:
    pat = f"%{chip}%"
    rows = con.execute(
        """SELECT repo, commit_sha, file_path, line_range, compatible_string,
                  subsystem, driver_symbol, bus_or_match_type
           FROM driver_entries
           WHERE compatible_string LIKE ? OR driver_symbol LIKE ? OR file_path LIKE ?
           LIMIT 50""",
        (pat, pat, pat),
    ).fetchall()
    return [
        {
            "repo": r[0], "commit_sha": r[1], "file_path": r[2], "line_range": r[3],
            "compatible_string": r[4], "subsystem": r[5], "driver_symbol": r[6],
            "bus_or_match_type": r[7],
        }
        for r in rows
    ]


def benchmark_lookups(db_path: Path, chips: list[str], runs: int = 50) -> dict[str, Any]:
    con = sqlite3.connect(db_path)
    # Warm-up
    for c in chips:
        query_chip_fts(con, c)

    fts_all: list[float] = []
    like_all: list[float] = []
    per_chip: dict[str, Any] = {}
    for c in chips:
        t_fts: list[float] = []
        t_like: list[float] = []
        d_hits: list[dict[str, Any]] = []
        w_hits: list[dict[str, Any]] = []
        like_hits: list[dict[str, Any]] = []
        for i in range(runs):
            t0 = time.perf_counter()
            d_hits, w_hits = query_chip_fts(con, c)
            t_fts.append((time.perf_counter() - t0) * 1000.0)
            t1 = time.perf_counter()
            like_hits = query_chip_like(con, c)
            t_like.append((time.perf_counter() - t1) * 1000.0)
        fts_all.extend(t_fts)
        like_all.extend(t_like)
        t_fts_s = sorted(t_fts)
        t_like_s = sorted(t_like)
        per_chip[c] = {
            "fts_hit_count": len(d_hits),
            "whence_hit_count": len(w_hits),
            "like_hit_count": len(like_hits),
            "fts_median_ms": round(statistics.median(t_fts_s), 3),
            "fts_p95_ms": round(t_fts_s[int(0.95 * (len(t_fts_s) - 1))], 3),
            "like_median_ms": round(statistics.median(t_like_s), 3),
            "like_p95_ms": round(t_like_s[int(0.95 * (len(t_like_s) - 1))], 3),
            "driver_hits": d_hits,
            "whence_hits": w_hits,
            "like_only_hits": [
                h for h in like_hits
                if (h["repo"], h["file_path"], h["line_range"], h["compatible_string"])
                not in {(x["repo"], x["file_path"], x["line_range"], x["compatible_string"]) for x in d_hits}
            ],
        }
    con.close()
    fts_all.sort()
    like_all.sort()
    return {
        "runs_per_chip": runs,
        "fts_overall_median_ms": round(statistics.median(fts_all), 3),
        "fts_overall_p95_ms": round(fts_all[int(0.95 * (len(fts_all) - 1))], 3),
        "fts_overall_max_ms": round(max(fts_all), 3),
        "like_overall_median_ms": round(statistics.median(like_all), 3),
        "like_overall_p95_ms": round(like_all[int(0.95 * (len(like_all) - 1))], 3),
        "like_overall_max_ms": round(max(like_all), 3),
        "per_chip": per_chip,
    }


def db_breakdown(db_path: Path) -> dict[str, Any]:
    con = sqlite3.connect(db_path)
    out: dict[str, Any] = {
        "sqlite_file_bytes": db_path.stat().st_size,
        "driver_entries_count": con.execute("SELECT COUNT(*) FROM driver_entries").fetchone()[0],
        "whence_firmware_count": con.execute("SELECT COUNT(*) FROM whence_firmware").fetchone()[0],
        "by_repo": dict(con.execute("SELECT repo, COUNT(*) FROM driver_entries GROUP BY repo ORDER BY repo").fetchall()),
        "by_match_type": dict(con.execute("SELECT bus_or_match_type, COUNT(*) FROM driver_entries GROUP BY bus_or_match_type ORDER BY COUNT(*) DESC").fetchall()),
    }
    try:
        tbl_bytes = dict(con.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY SUM(pgsize) DESC").fetchall())
        out["dbstat_bytes_by_object"] = tbl_bytes
    except sqlite3.OperationalError:
        out["dbstat_bytes_by_object"] = None
    con.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True, help="Root containing fetched repos (/tmp/epf-spike-s4)")
    ap.add_argument("--db", type=Path, required=True, help="Output SQLite DB path")
    ap.add_argument("--out", type=Path, required=True, help="Output golden JSON fixture path")
    ap.add_argument("--runs", type=int, default=50, help="Benchmark runs per chip")
    args = ap.parse_args()

    fetch_stats = json.loads((args.root / "fetch_stats.json").read_text()) if (args.root / "fetch_stats.json").is_file() else {}
    probe_stats = json.loads((args.root / "probe_stats.json").read_text()) if (args.root / "probe_stats.json").is_file() else {}

    t_total = time.perf_counter()
    all_rows: list[tuple[Any, ...]] = []
    metas: list[dict[str, Any]] = []

    l_rows, l_meta, l_stats = index_linux(args.root, fetch_stats.get("linux", {}))
    all_rows.extend(l_rows)
    metas.append(l_meta)

    lc_rows, lc_meta = index_libcamera(args.root, fetch_stats.get("libcamera", {}))
    all_rows.extend(lc_rows)
    metas.append(lc_meta)

    w_rows, w_meta, w_stats = index_whence(args.root, fetch_stats.get("linux-firmware", {}))
    metas.append(w_meta)

    ub_rows, ub_meta, _ = index_uboot(args.root, probe_stats.get("u-boot", {}))
    all_rows.extend(ub_rows)
    metas.append(ub_meta)

    zp_rows, zp_meta, zp_stats = index_zephyr(args.root, probe_stats.get("zephyr", {}))
    all_rows.extend(zp_rows)
    metas.append(zp_meta)

    db_build_s = build_sqlite(args.db, all_rows, w_rows, metas)
    total_compile_s = round(time.perf_counter() - t_total, 4)

    bd = db_breakdown(args.db)
    bench = benchmark_lookups(args.db, TEST_CHIPS, runs=args.runs)

    # Extrapolation to full Linux drivers/ + sound/
    linux_dir = args.root / "linux"
    full_drivers_c = git_c_file_count(linux_dir, "drivers") or DEFAULT_LINUX_FULL_COUNTS["drivers_c_files"]
    full_sound_c = git_c_file_count(linux_dir, "sound") or DEFAULT_LINUX_FULL_COUNTS["sound_c_files"]
    scanned_linux_c = l_stats["linux_scanned_c_files"]
    linux_c_rows = sum(1 for r in l_rows if r[7] != "dt_binding_yaml")
    linux_dt_rows = sum(1 for r in l_rows if r[7] == "dt_binding_yaml")
    total_rows = bd["driver_entries_count"]
    total_db_bytes = bd["sqlite_file_bytes"]
    bytes_per_row = total_db_bytes / max(total_rows + bd["whence_firmware_count"], 1)

    c_scale_factor = (full_drivers_c + full_sound_c) / max(scanned_linux_c, 1)
    extrap_linux_c_rows = int(round(linux_c_rows * c_scale_factor))
    extrap_extra_rows = extrap_linux_c_rows - linux_c_rows
    extrap_total_rows = total_rows + extrap_extra_rows
    extrap_sqlite_bytes = int(round(total_db_bytes + extrap_extra_rows * bytes_per_row))
    extrap_linux_scan_s = round(l_meta["index_seconds"] * (c_scale_factor * 0.85), 2)

    # Keep golden fixture compact (< 50 KB) by capping per-chip sample citations
    compact_chips: dict[str, Any] = {}
    for c in TEST_CHIPS:
        pc = bench["per_chip"][c]
        all_d = pc["driver_hits"] + pc["like_only_hits"]
        # Prioritize unique (repo, file_path, bus_or_match_type) citations
        picked: list[dict[str, Any]] = []
        seen_key: set[tuple[str, str, str]] = set()
        for h in all_d:
            key = (h["repo"], h["file_path"], h["bus_or_match_type"])
            if key not in seen_key:
                seen_key.add(key)
                picked.append({
                    "repo": h["repo"],
                    "commit_sha": h["commit_sha"][:12],
                    "file_path": h["file_path"],
                    "line_range": h["line_range"],
                    "compatible_string": h["compatible_string"],
                    "driver_symbol": h["driver_symbol"],
                    "bus_or_match_type": h["bus_or_match_type"],
                })
            if len(picked) >= 5:
                break
        compact_chips[c] = {
            "fts_hit_count": pc["fts_hit_count"],
            "like_hit_count": pc["like_hit_count"],
            "whence_hit_count": pc["whence_hit_count"],
            "fts_median_ms": pc["fts_median_ms"],
            "fts_p95_ms": pc["fts_p95_ms"],
            "like_median_ms": pc["like_median_ms"],
            "like_p95_ms": pc["like_p95_ms"],
            "sample_hits": picked,
            "whence_hits": [
                {
                    "driver_name": w["driver_name"],
                    "firmware_count": w["firmware_count"],
                    "spdx_ids": w["spdx_ids"],
                    "redistributable_class": w["redistributable_class"],
                    "line_range": w["line_range"],
                }
                for w in pc["whence_hits"][:3]
            ],
        }

    # Check Re-Plan Trigger #3
    sqlite_mb = total_db_bytes / (1024 * 1024)
    extrap_sqlite_mb = extrap_sqlite_bytes / (1024 * 1024)
    trigger_hit = (
        extrap_sqlite_mb > 250.0
        or bench["fts_overall_p95_ms"] > 100.0
    )

    summary = {
        "spike": "S4",
        "schema_version": "s4-openness-probe-v1",
        "repos": metas,
        "db_build_seconds": db_build_s,
        "total_compile_seconds": total_compile_s,
        "db_breakdown": bd,
        "parser_stats": {
            "linux": dict(l_stats),
            "whence": dict(w_stats),
            "zephyr": dict(zp_stats),
        },
        "extrapolation_full_linux": {
            "linux_dt_rows": linux_dt_rows,
            "linux_sparse_c_files_scanned": scanned_linux_c,
            "linux_sparse_c_rows": linux_c_rows,
            "linux_full_drivers_c_files": full_drivers_c,
            "linux_full_sound_c_files": full_sound_c,
            "c_scale_factor": round(c_scale_factor, 2),
            "bytes_per_row_avg": round(bytes_per_row, 1),
            "extrapolated_linux_c_rows": extrap_linux_c_rows,
            "extrapolated_total_driver_rows": extrap_total_rows,
            "extrapolated_sqlite_bytes": extrap_sqlite_bytes,
            "extrapolated_sqlite_mb": round(extrap_sqlite_mb, 2),
            "extrapolated_linux_index_s": extrap_linux_scan_s,
        },
        "latency_benchmark": {
            "runs_per_chip": bench["runs_per_chip"],
            "fts_overall_median_ms": bench["fts_overall_median_ms"],
            "fts_overall_p95_ms": bench["fts_overall_p95_ms"],
            "fts_overall_max_ms": bench["fts_overall_max_ms"],
            "like_overall_median_ms": bench["like_overall_median_ms"],
            "like_overall_p95_ms": bench["like_overall_p95_ms"],
            "like_overall_max_ms": round(bench["like_overall_max_ms"], 3),
        },
        "replan_trigger_3": {
            "measured_sqlite_mb": round(sqlite_mb, 2),
            "extrapolated_full_sqlite_mb": round(extrap_sqlite_mb, 2),
            "sqlite_target_mb": 50.0,
            "sqlite_trigger_mb": 250.0,
            "fts_p95_ms": bench["fts_overall_p95_ms"],
            "latency_target_ms": 20.0,
            "latency_trigger_ms": 100.0,
            "triggered": trigger_hit,
            "verdict": "NO_GO" if trigger_hit else "GO",
        },
        "test_chips": compact_chips,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, indent=2) + "\n")

    # Also write full detailed dump inside /tmp/epf-spike-s4/full_results.json for REPORT.md authoring
    full_out = args.root / "full_results.json"
    full_out.write_text(json.dumps({**summary, "full_per_chip": bench["per_chip"]}, indent=2) + "\n")

    print(f"DB: {args.db} ({sqlite_mb:.2f} MB)")
    print(f"Rows: driver_entries={bd['driver_entries_count']}, whence_firmware={bd['whence_firmware_count']}")
    print(f"By repo: {bd['by_repo']}")
    print(f"Compile time: {total_compile_s:.2f}s (SQLite build+FTS+VACUUM: {db_build_s:.2f}s)")
    print(f"Extrapolated full Linux drivers/+sound/: {extrap_sqlite_mb:.2f} MB ({extrap_total_rows} rows, scale={c_scale_factor:.2f}x)")
    print(f"FTS5 latency: median={bench['fts_overall_median_ms']:.3f} ms, p95={bench['fts_overall_p95_ms']:.3f} ms, max={bench['fts_overall_max_ms']:.3f} ms")
    print(f"LIKE latency: median={bench['like_overall_median_ms']:.3f} ms, p95={bench['like_overall_p95_ms']:.3f} ms, max={bench['like_overall_max_ms']:.3f} ms")
    print(f"Fixture: {args.out} ({args.out.stat().st_size} bytes)")
    print(f"Verdict: {summary['replan_trigger_3']['verdict']}")
    for c in TEST_CHIPS:
        pc = bench["per_chip"][c]
        print(f"  {c:10s}: fts={pc['fts_hit_count']:2d} like={pc['like_hit_count']:2d} whence={pc['whence_hit_count']:2d} fts_p95={pc['fts_p95_ms']:.3f}ms")


if __name__ == "__main__":
    main()
