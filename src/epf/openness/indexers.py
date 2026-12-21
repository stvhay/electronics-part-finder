"""Offline-testable upstream repo indexers and shallow/sparse git sync helpers (M4)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from epf.openness.models import (
    BusOrMatchType,
    SyncMetadata,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    validate_commit_sha40,
)
from epf.openness.store import OpennessStore

_YAML_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

DEFAULT_UPSTREAM_URLS: dict[UpstreamRepoName, str] = {
    UpstreamRepoName.LINUX: "https://github.com/torvalds/linux.git",
    UpstreamRepoName.LIBCAMERA: "https://git.libcamera.org/libcamera/libcamera.git",
    UpstreamRepoName.LINUX_FIRMWARE: "https://gitlab.com/kernel-firmware/linux-firmware.git",
    UpstreamRepoName.U_BOOT: "https://github.com/u-boot/u-boot.git",
    UpstreamRepoName.ZEPHYR: "https://github.com/zephyrproject-rtos/zephyr.git",
    UpstreamRepoName.COREBOOT: "https://github.com/coreboot/coreboot.git",
}

# Expanded phone-relevant default Linux sparse subtrees per Spike S4 (FU-006).
LINUX_DEFAULT_SPARSE_SUBTREES: tuple[str, ...] = (
    "Documentation/devicetree/bindings",
    "drivers/media/i2c",
    "drivers/gpu/drm/panel",
    "drivers/gpu/drm/msm",
    "drivers/mfd",
    "drivers/regulator",
    "drivers/input/touchscreen",
    "drivers/net/wireless",
    "drivers/power/supply",
    "drivers/soc/qcom",
    "drivers/clk",
    "drivers/pinctrl",
    "drivers/bluetooth",
    "drivers/usb/typec",
    "sound/soc/codecs",
)

LIBCAMERA_DEFAULT_SPARSE_SUBTREES: tuple[str, ...] = (
    "src/libcamera/sensor",
    "src/libcamera/pipeline",
    "src/ipa",
)

UBOOT_DEFAULT_SPARSE_SUBTREES: tuple[str, ...] = (
    "doc/device-tree-bindings",
    "drivers",
)

ZEPHYR_DEFAULT_SPARSE_SUBTREES: tuple[str, ...] = (
    "dts/bindings",
    "drivers",
)

COREBOOT_DEFAULT_SPARSE_SUBTREES: tuple[str, ...] = (
    "src/drivers",
    "src/soc",
)

_MATCH_TABLE_HEADER_RE = re.compile(
    r"\bstruct\s+"
    r"(of_device_id|i2c_device_id|spi_device_id|platform_device_id|"
    r"pci_device_id|usb_device_id|acpi_device_id|udevice_id)"
    r"\s+(\w+)\s*\[\s*\]\s*=",
    re.MULTILINE,
)
_OF_COMPAT_ENTRY_RE = re.compile(r'\.compatible\s*=\s*"([^"]+)"')
_ID_ENTRY_RE = re.compile(
    r'(?:\{\s*\.name\s*=\s*"([^"]+)"|\{\s*\.id\s*=\s*"([^"]+)"|\{\s*"([^"]+)"\s*[,}])'
)
_PCI_VENDOR_DEV_RE = re.compile(
    r"PCI_(?:DEVICE|VDEVICE|DEVICE_SUB|DEVICE_CLASS)\s*\(\s*([^,)]+)\s*,\s*([^,)]+)"
)
_USB_DEVICE_RE = re.compile(
    r"USB_(?:DEVICE|DEVICE_VER|DEVICE_AND_INTERFACE_INFO|DEVICE_INTERFACE_CLASS)"
    r"\s*\(\s*([^,)]+)\s*,\s*([^,)]+)"
)
_MAKEFILE_OBJ_RE = re.compile(r"obj-\$\((CONFIG_[A-Za-z0-9_]+)\)\s*\+=\s*(.+)")
_MAKEFILE_COMPOSITE_RE = re.compile(r"^([A-Za-z0-9_.-]+)-(?:objs|y)\s*[:+]=\s*(.+)", re.MULTILINE)
_LIBCAMERA_SENSOR_RE = re.compile(r'^\s*\{\s*"([a-zA-Z0-9_.-]+)"\s*,\s*\{', re.MULTILINE)
_ZEPHYR_DRV_COMPAT_RE = re.compile(r"^\s*#define\s+DT_DRV_COMPAT\s+([a-zA-Z0-9_]+)", re.MULTILINE)
_YAML_COMPAT_FALLBACK_RE = re.compile(
    r"""(?:const|enum):\s*["']?([a-z0-9][a-z0-9,._+-]+)["']?|-\s*["']?([a-z0-9]+,[a-z0-9._+-]+)["']?"""
)
_COMPAT_KEY_LINE_RE = re.compile(r"^\s*compatible:\s*")
_SIMPLE_COMPAT_TOKEN_RE = re.compile(r"^[a-z][a-z0-9._+-]+$")
_IGNORED_YAML_TOKENS = frozenset(
    {
        "string",
        "array",
        "object",
        "boolean",
        "integer",
        "number",
        "true",
        "false",
        "null",
        "deprecated",
    }
)

# Coreboot patterns (FU-008)
_COREBOOT_DEV_OPS_RE = re.compile(
    r"\bstruct\s+(?:device_operations|chip_operations)\s+(\w+)\s*=",
    re.MULTILINE,
)
_COREBOOT_NAME_RE = re.compile(r'\.name\s*=\s*"([^"]+)"')
_COREBOOT_KCONFIG_RE = re.compile(r"^\s*config\s+([A-Z0-9_]+)\b", re.MULTILINE)
_COREBOOT_CHIP_STRUCT_RE = re.compile(r"\bstruct\s+([A-Za-z0-9_]+_config)\s*\{", re.MULTILINE)

# WHENCE patterns (FU-006)
_WHENCE_SEP_RE = re.compile(r"^-{10,}\s*$")
_WHENCE_FIELD_RE = re.compile(r"^([A-Z][A-Za-z-]+):\s*(.*)$")
_WHENCE_COMMENT_SOC_RE = re.compile(
    r"^#\s*(?:[A-Za-z][A-Za-z0-9 _.-]*:\s*)?([a-z][a-z0-9_-]*/[a-z0-9][a-z0-9._-]*)\b"
)
_WHENCE_PATH_SOC_RE = re.compile(r"^([a-z][a-z0-9_-]*/[a-z0-9][a-z0-9._-]*)/")


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _find_table_end(text: str, open_brace: int) -> int:
    """Find matching closing brace of a C initializer, ignoring strings and comments."""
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
        elif ch == "/" and nxt == "/":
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
    """Map C file stem -> ``CONFIG_*`` symbol from sibling Makefile (handles ``*-objs``/``*-y``)."""
    makefile = directory / "Makefile"
    if not makefile.is_file():
        return {}
    text = re.sub(r"\\\n\s*", " ", makefile.read_text(errors="replace"))

    mapping: dict[str, str] = {}
    for match in _MAKEFILE_OBJ_RE.finditer(text):
        cfg = match.group(1)
        for tok in match.group(2).split():
            if tok.endswith(".o"):
                mapping.setdefault(tok[:-2], cfg)

    composites: dict[str, list[str]] = {}
    for match in _MAKEFILE_COMPOSITE_RE.finditer(text):
        parent = match.group(1)
        members = [tok[:-2] for tok in match.group(2).split() if tok.endswith(".o")]
        if members:
            composites.setdefault(parent, []).extend(members)

    # Propagate CONFIG_* from composite module names down to their constituent .o stems.
    queue = list(composites)
    visited_edges: set[tuple[str, str]] = set()
    while queue:
        parent = queue.pop(0)
        cfg = mapping.get(parent)
        if cfg is None:
            continue
        for child in composites.get(parent, []):
            edge = (parent, child)
            if edge in visited_edges:
                continue
            visited_edges.add(edge)
            if child not in mapping:
                mapping[child] = cfg
                if child in composites:
                    queue.append(child)
    return mapping


def _extract_yaml_compatibles(node: Any, out: set[str]) -> None:
    if isinstance(node, str):
        if (
            ("," in node or _SIMPLE_COMPAT_TOKEN_RE.match(node))
            and len(node) <= 100
            and " " not in node
            and "/" not in node
        ):
            out.add(node)
    elif isinstance(node, dict):
        for key, val in node.items():
            if key in ("const", "enum", "items", "contains", "oneOf", "anyOf", "allOf"):
                _extract_yaml_compatibles(val, out)
    elif isinstance(node, list):
        for item in node:
            _extract_yaml_compatibles(item, out)


def _find_compatible_nodes(obj: Any, found: list[Any]) -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key == "compatible":
                if isinstance(val, (dict, str, list)):
                    found.append(val)
            else:
                _find_compatible_nodes(val, found)
    elif isinstance(obj, list):
        for item in obj:
            _find_compatible_nodes(item, found)


def _parse_dt_yaml_file(
    repo: UpstreamRepoName,
    commit_sha: str,
    file_path: Path,
    repo_root: Path,
    subsystem: str,
    match_type: BusOrMatchType,
) -> list[UpstreamDriverEntry]:
    text = file_path.read_text(errors="replace")
    if "compatible:" not in text:
        return []

    lines = text.splitlines()
    compat_set: set[str] = set()
    try:
        doc = yaml.load(text, Loader=_YAML_LOADER)
        nodes: list[Any] = []
        _find_compatible_nodes(doc, nodes)
        for node in nodes:
            _extract_yaml_compatibles(node, compat_set)
        compat_set -= _IGNORED_YAML_TOKENS
        compat_set = {c for c in compat_set if "," in c or match_type == BusOrMatchType.ZEPHYR_DT}
    except yaml.YAMLError:
        in_compat = False
        compat_indent = 0
        for line in lines:
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if stripped.startswith("compatible:"):
                in_compat = True
                compat_indent = indent
                inline_val = stripped.split(":", 1)[1].strip().strip("\"'")
                if inline_val and ("," in inline_val or match_type == BusOrMatchType.ZEPHYR_DT):
                    compat_set.add(inline_val)
                continue
            if in_compat:
                if stripped and not stripped.startswith("#") and indent <= compat_indent:
                    in_compat = False
                    continue
                for match in _YAML_COMPAT_FALLBACK_RE.finditer(stripped):
                    val = match.group(1) or match.group(2)
                    if val and ("," in val or match_type == BusOrMatchType.ZEPHYR_DT):
                        compat_set.add(val)

    if not compat_set:
        return []

    # Cite line numbers after `compatible:` so `$id:` URLs and header comments are skipped.
    compat_start_line = 1
    for idx, line in enumerate(lines, 1):
        if _COMPAT_KEY_LINE_RE.match(line):
            compat_start_line = idx
            break

    line_index: dict[str, int] = {}
    for idx in range(compat_start_line, len(lines) + 1):
        line = lines[idx - 1]
        for compat in compat_set:
            if compat not in line_index and compat in line:
                line_index[compat] = idx
    if len(line_index) < len(compat_set):
        for idx, line in enumerate(lines, 1):
            for compat in compat_set:
                if compat not in line_index and compat in line:
                    line_index[compat] = idx

    rel = file_path.relative_to(repo_root).as_posix()
    return [
        UpstreamDriverEntry(
            repo=repo,
            commit_sha=commit_sha,
            file_path=rel,
            line_start=line_index.get(compat, compat_start_line),
            line_end=line_index.get(compat, compat_start_line),
            compatible_string=compat,
            subsystem=subsystem,
            driver_symbol=None,
            bus_or_match_type=match_type,
            kconfig_symbol=None,
        )
        for compat in sorted(compat_set)
    ]


def _resolve_match_type(
    struct_type: str,
    rel_path: str,
    text: str,
    *,
    is_uboot: bool,
) -> BusOrMatchType | None:
    if struct_type == "udevice_id":
        return BusOrMatchType.UBOOT_UDEVICE_ID
    if struct_type == "of_device_id":
        if is_uboot:
            return BusOrMatchType.UBOOT_UDEVICE_ID
        if rel_path.startswith("drivers/gpu/drm/panel/") or "drm_panel_init" in text:
            return BusOrMatchType.DRM_PANEL
        if rel_path.startswith("drivers/media/i2c/") and (
            "v4l2_subdev" in text or "v4l2_async" in text or "v4l2_i2c_subdev" in text
        ):
            return BusOrMatchType.V4L2_SENSOR
        return BusOrMatchType.OF_DEVICE_ID
    mapping: dict[str, BusOrMatchType] = {
        "i2c_device_id": BusOrMatchType.I2C_DEVICE_ID,
        "spi_device_id": BusOrMatchType.SPI_DEVICE_ID,
        "pci_device_id": BusOrMatchType.PCI_DEVICE_ID,
        "usb_device_id": BusOrMatchType.USB_DEVICE_ID,
        "acpi_device_id": BusOrMatchType.ACPI_ID,
    }
    return mapping.get(struct_type)


def _parse_c_match_tables(
    repo: UpstreamRepoName,
    commit_sha: str,
    file_path: Path,
    repo_root: Path,
    subsystem: str,
    kconfig_map: Mapping[str, str],
    *,
    is_uboot: bool = False,
) -> list[UpstreamDriverEntry]:
    text = file_path.read_text(errors="replace")
    if "device_id" not in text and "udevice_id" not in text:
        return []

    rel = file_path.relative_to(repo_root).as_posix()
    kcfg = kconfig_map.get(file_path.stem)
    entries: list[UpstreamDriverEntry] = []

    for match in _MATCH_TABLE_HEADER_RE.finditer(text):
        struct_type = match.group(1)
        table_sym = match.group(2)
        match_type = _resolve_match_type(struct_type, rel, text, is_uboot=is_uboot)
        if match_type is None:
            continue

        brace_pos = text.find("{", match.end())
        if brace_pos == -1 or brace_pos - match.end() > 80:
            continue
        end_pos = _find_table_end(text, brace_pos)
        body = text[brace_pos : end_pos + 1]

        if struct_type in ("of_device_id", "udevice_id"):
            for cm in _OF_COMPAT_ENTRY_RE.finditer(body):
                ln = _line_of(text, brace_pos + cm.start())
                entries.append(
                    UpstreamDriverEntry(
                        repo=repo,
                        commit_sha=commit_sha,
                        file_path=rel,
                        line_start=ln,
                        line_end=ln,
                        compatible_string=cm.group(1),
                        subsystem=subsystem,
                        driver_symbol=table_sym,
                        bus_or_match_type=match_type,
                        kconfig_symbol=kcfg,
                    )
                )
        elif struct_type == "pci_device_id":
            for pm in _PCI_VENDOR_DEV_RE.finditer(body):
                ln = _line_of(text, brace_pos + pm.start())
                ident = f"pci:{pm.group(1).strip()}:{pm.group(2).strip()}"
                entries.append(
                    UpstreamDriverEntry(
                        repo=repo,
                        commit_sha=commit_sha,
                        file_path=rel,
                        line_start=ln,
                        line_end=ln,
                        compatible_string=ident,
                        subsystem=subsystem,
                        driver_symbol=table_sym,
                        bus_or_match_type=match_type,
                        kconfig_symbol=kcfg,
                    )
                )
        elif struct_type == "usb_device_id":
            for um in _USB_DEVICE_RE.finditer(body):
                ln = _line_of(text, brace_pos + um.start())
                ident = f"usb:{um.group(1).strip()}:{um.group(2).strip()}"
                entries.append(
                    UpstreamDriverEntry(
                        repo=repo,
                        commit_sha=commit_sha,
                        file_path=rel,
                        line_start=ln,
                        line_end=ln,
                        compatible_string=ident,
                        subsystem=subsystem,
                        driver_symbol=table_sym,
                        bus_or_match_type=match_type,
                        kconfig_symbol=kcfg,
                    )
                )
        else:
            seen_in_tbl: set[str] = set()
            for im in _ID_ENTRY_RE.finditer(body):
                raw = im.group(1) or im.group(2) or im.group(3)
                if not raw or raw in seen_in_tbl or raw.startswith("/*"):
                    continue
                seen_in_tbl.add(raw)
                ln = _line_of(text, brace_pos + im.start())
                entries.append(
                    UpstreamDriverEntry(
                        repo=repo,
                        commit_sha=commit_sha,
                        file_path=rel,
                        line_start=ln,
                        line_end=ln,
                        compatible_string=raw,
                        subsystem=subsystem,
                        driver_symbol=table_sym,
                        bus_or_match_type=match_type,
                        kconfig_symbol=kcfg,
                    )
                )
    return entries


def index_linux_tree(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[UpstreamDriverEntry]:
    """Index mainline Linux DT binding YAMLs and C driver match tables offline."""
    sha = validate_commit_sha40(commit_sha)
    entries: list[UpstreamDriverEntry] = []

    dt_dir = repo_dir / "Documentation" / "devicetree" / "bindings"
    if dt_dir.is_dir():
        for path in sorted(dt_dir.rglob("*.yaml")):
            rel = path.relative_to(dt_dir).as_posix()
            subsys = rel.split("/", 1)[0] if "/" in rel else "root"
            entries.extend(
                _parse_dt_yaml_file(
                    UpstreamRepoName.LINUX, sha, path, repo_dir, subsys, BusOrMatchType.DT_BINDING
                )
            )

    kconfig_cache: dict[Path, dict[str, str]] = {}
    for top in ("drivers", "sound"):
        top_dir = repo_dir / top
        if not top_dir.is_dir():
            continue
        for path in sorted(top_dir.rglob("*.c")):
            parent = path.parent
            if parent not in kconfig_cache:
                kconfig_cache[parent] = parse_makefile_kconfigs(parent)
            subsys = parent.relative_to(repo_dir).as_posix()
            entries.extend(
                _parse_c_match_tables(
                    UpstreamRepoName.LINUX, sha, path, repo_dir, subsys, kconfig_cache[parent]
                )
            )

    if store is not None:
        store.replace_repo_drivers(UpstreamRepoName.LINUX, sha, entries)
    return entries


def index_libcamera_tree(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[UpstreamDriverEntry]:
    """Index ``libcamera`` sensor properties, IPA modules/tuning files, and pipelines offline."""
    sha = validate_commit_sha40(commit_sha)
    entries: list[UpstreamDriverEntry] = []

    csp = repo_dir / "src" / "libcamera" / "sensor" / "camera_sensor_properties.cpp"
    if csp.is_file():
        text = csp.read_text(errors="replace")
        rel = csp.relative_to(repo_dir).as_posix()
        start_idx = text.find("sensorProps")
        if start_idx != -1:
            brace_idx = text.find("{", start_idx)
            if brace_idx != -1:
                end_idx = _find_table_end(text, brace_idx)
                region = text[brace_idx : end_idx + 1]
                for match in _LIBCAMERA_SENSOR_RE.finditer(region):
                    sensor_id = match.group(1)
                    ln = _line_of(text, brace_idx + match.start())
                    entries.append(
                        UpstreamDriverEntry(
                            repo=UpstreamRepoName.LIBCAMERA,
                            commit_sha=sha,
                            file_path=rel,
                            line_start=ln,
                            line_end=ln,
                            compatible_string=sensor_id,
                            subsystem="sensor",
                            driver_symbol=f"libcamera::{sensor_id}",
                            bus_or_match_type=BusOrMatchType.LIBCAMERA_SENSOR,
                        )
                    )

    ipa_root = repo_dir / "src" / "ipa"
    if ipa_root.is_dir():
        for entry in sorted(ipa_root.iterdir()):
            if not entry.is_dir():
                continue
            entries.append(
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LIBCAMERA,
                    commit_sha=sha,
                    file_path=entry.relative_to(repo_dir).as_posix(),
                    line_start=1,
                    line_end=1,
                    compatible_string=entry.name,
                    subsystem="ipa",
                    driver_symbol=f"ipa::{entry.name}",
                    bus_or_match_type=BusOrMatchType.LIBCAMERA_IPA,
                )
            )
            for yml in sorted(entry.rglob("*.yaml")):
                stem = yml.stem
                if stem in ("uncalibrated", "example"):
                    continue
                entries.append(
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.LIBCAMERA,
                        commit_sha=sha,
                        file_path=yml.relative_to(repo_dir).as_posix(),
                        line_start=1,
                        line_end=1,
                        compatible_string=stem,
                        subsystem=f"ipa/{entry.name}",
                        driver_symbol=f"ipa::{entry.name}",
                        bus_or_match_type=BusOrMatchType.LIBCAMERA_IPA,
                    )
                )

    pipe_root = repo_dir / "src" / "libcamera" / "pipeline"
    if pipe_root.is_dir():
        for entry in sorted(pipe_root.iterdir()):
            if not entry.is_dir():
                continue
            entries.append(
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LIBCAMERA,
                    commit_sha=sha,
                    file_path=entry.relative_to(repo_dir).as_posix(),
                    line_start=1,
                    line_end=1,
                    compatible_string=entry.name,
                    subsystem="pipeline",
                    driver_symbol=f"pipeline::{entry.name}",
                    bus_or_match_type=BusOrMatchType.LIBCAMERA_IPA,
                )
            )

    if store is not None:
        store.replace_repo_drivers(UpstreamRepoName.LIBCAMERA, sha, entries)
    return entries


def index_uboot_tree(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[UpstreamDriverEntry]:
    """Index U-Boot ``doc/device-tree-bindings/`` and ``drivers/``, skipping Linux mirrors."""
    sha = validate_commit_sha40(commit_sha)
    entries: list[UpstreamDriverEntry] = []

    dt_dir = repo_dir / "doc" / "device-tree-bindings"
    if dt_dir.is_dir():
        for path in sorted(dt_dir.rglob("*.yaml")):
            rel_full = path.relative_to(repo_dir).as_posix()
            # Explicitly skip/deduplicate Linux upstream binding mirrors (FU-006).
            if rel_full.startswith("dts/upstream/Bindings/"):
                continue
            rel = path.relative_to(dt_dir).as_posix()
            subsys = rel.split("/", 1)[0] if "/" in rel else "root"
            entries.extend(
                _parse_dt_yaml_file(
                    UpstreamRepoName.U_BOOT, sha, path, repo_dir, subsys, BusOrMatchType.DT_BINDING
                )
            )

    drivers_dir = repo_dir / "drivers"
    if drivers_dir.is_dir():
        kconfig_cache: dict[Path, dict[str, str]] = {}
        for path in sorted(drivers_dir.rglob("*.c")):
            parent = path.parent
            if parent not in kconfig_cache:
                kconfig_cache[parent] = parse_makefile_kconfigs(parent)
            subsys = parent.relative_to(repo_dir).as_posix()
            entries.extend(
                _parse_c_match_tables(
                    UpstreamRepoName.U_BOOT,
                    sha,
                    path,
                    repo_dir,
                    subsys,
                    kconfig_cache[parent],
                    is_uboot=True,
                )
            )

    if store is not None:
        store.replace_repo_drivers(UpstreamRepoName.U_BOOT, sha, entries)
    return entries


def index_zephyr_tree(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[UpstreamDriverEntry]:
    """Index Zephyr flat-string DT binding YAMLs and ``DT_DRV_COMPAT`` C macros offline."""
    sha = validate_commit_sha40(commit_sha)
    entries: list[UpstreamDriverEntry] = []

    dt_dir = repo_dir / "dts" / "bindings"
    if dt_dir.is_dir():
        for path in sorted(dt_dir.rglob("*.yaml")):
            rel = path.relative_to(dt_dir).as_posix()
            subsys = rel.split("/", 1)[0] if "/" in rel else "root"
            entries.extend(
                _parse_dt_yaml_file(
                    UpstreamRepoName.ZEPHYR, sha, path, repo_dir, subsys, BusOrMatchType.ZEPHYR_DT
                )
            )

    drivers_dir = repo_dir / "drivers"
    if drivers_dir.is_dir():
        for path in sorted(drivers_dir.rglob("*.c")):
            text = path.read_text(errors="replace")
            if "DT_DRV_COMPAT" not in text:
                continue
            rel = path.relative_to(repo_dir).as_posix()
            subsys = path.parent.relative_to(repo_dir).as_posix()
            for match in _ZEPHYR_DRV_COMPAT_RE.finditer(text):
                ln = _line_of(text, match.start())
                entries.append(
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.ZEPHYR,
                        commit_sha=sha,
                        file_path=rel,
                        line_start=ln,
                        line_end=ln,
                        compatible_string=match.group(1),
                        subsystem=subsys,
                        driver_symbol=path.stem,
                        bus_or_match_type=BusOrMatchType.ZEPHYR_DRV_COMPAT,
                    )
                )

    if store is not None:
        store.replace_repo_drivers(UpstreamRepoName.ZEPHYR, sha, entries)
    return entries


def index_coreboot_tree(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[UpstreamDriverEntry]:
    """Index Coreboot ``src/drivers/`` and ``src/soc/`` entries (FU-008)."""
    sha = validate_commit_sha40(commit_sha)
    entries: list[UpstreamDriverEntry] = []

    for root_name in ("drivers", "soc"):
        base = repo_dir / "src" / root_name
        if not base.is_dir():
            continue

        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_dir).as_posix()
            subsys = path.parent.relative_to(repo_dir).as_posix()

            if path.suffix == ".c":
                text = path.read_text(errors="replace")
                for match in _COREBOOT_DEV_OPS_RE.finditer(text):
                    sym = match.group(1)
                    brace_pos = text.find("{", match.end())
                    end_pos = (
                        _find_table_end(text, brace_pos)
                        if brace_pos != -1 and brace_pos - match.end() <= 80
                        else match.end()
                    )
                    body = text[brace_pos : end_pos + 1] if brace_pos != -1 else ""
                    name_match = _COREBOOT_NAME_RE.search(body)
                    compat = name_match.group(1) if name_match else path.parent.name
                    start_ln = _line_of(text, match.start())
                    end_ln = _line_of(text, end_pos)
                    entries.append(
                        UpstreamDriverEntry(
                            repo=UpstreamRepoName.COREBOOT,
                            commit_sha=sha,
                            file_path=rel,
                            line_start=start_ln,
                            line_end=max(start_ln, end_ln),
                            compatible_string=compat,
                            subsystem=subsys,
                            driver_symbol=sym,
                            bus_or_match_type=BusOrMatchType.COREBOOT_DRIVER,
                        )
                    )
            elif path.name == "Kconfig":
                text = path.read_text(errors="replace")
                for match in _COREBOOT_KCONFIG_RE.finditer(text):
                    kcfg = match.group(1)
                    ln = _line_of(text, match.start())
                    entries.append(
                        UpstreamDriverEntry(
                            repo=UpstreamRepoName.COREBOOT,
                            commit_sha=sha,
                            file_path=rel,
                            line_start=ln,
                            line_end=ln,
                            compatible_string=kcfg.lower(),
                            subsystem=subsys,
                            driver_symbol=kcfg,
                            bus_or_match_type=BusOrMatchType.COREBOOT_DRIVER,
                            kconfig_symbol=f"CONFIG_{kcfg}",
                        )
                    )
            elif path.name == "chip.h":
                text = path.read_text(errors="replace")
                for match in _COREBOOT_CHIP_STRUCT_RE.finditer(text):
                    sym = match.group(1)
                    ln = _line_of(text, match.start())
                    entries.append(
                        UpstreamDriverEntry(
                            repo=UpstreamRepoName.COREBOOT,
                            commit_sha=sha,
                            file_path=rel,
                            line_start=ln,
                            line_end=ln,
                            compatible_string=path.parent.name,
                            subsystem=subsys,
                            driver_symbol=sym,
                            bus_or_match_type=BusOrMatchType.COREBOOT_DRIVER,
                        )
                    )

    if store is not None:
        store.replace_repo_drivers(UpstreamRepoName.COREBOOT, sha, entries)
    return entries


_WHENCE_RESTRICTED_RE = re.compile(
    r"(?:"
    r"\bnon-redistribut\w*"
    r"|\bnot\s+redistribut\w*"
    r"|\bno\s+redistribution\b"
    r"|\bnot\s+permitted\b"
    r"|\bmay\s+not\s+be\s+redistributed\b"
    r"|\bprohibited\b"
    r"|\bdistribution\s+limited\b"
    r"|\brestricted\b"
    r")",
    re.IGNORECASE,
)

_WHENCE_REDIST_RE = re.compile(
    r"(?:\bmit\b|\bbsd\b|\bgpl(?:v\d+)?\b|\bapache\b|\bredistribut\w*\b|\bfree\s+software\b)",
    re.IGNORECASE,
)

_WHENCE_SPDX_REDIST_RE = re.compile(
    r"(?:\bmit\b|\bbsd\b|\bgpl(?:v\d+)?\b|\bapache\b|licenseref-license\.)",
    re.IGNORECASE,
)


def _classify_whence_license(
    lic_text: str,
    spdx_ids: Sequence[str],
) -> tuple[WhenceRedistributableClass, bool]:
    low = lic_text.lower()
    spdx_low = " ".join(spdx_ids).lower()
    no_source_visible = "no source visible" in low or "allegedly gpl" in low
    if not low and not spdx_low:
        return WhenceRedistributableClass.UNKNOWN, False
    if _WHENCE_RESTRICTED_RE.search(low):
        return WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB, no_source_visible
    if no_source_visible:
        return WhenceRedistributableClass.UNKNOWN, True
    if _WHENCE_REDIST_RE.search(low):
        return WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB, False
    if _WHENCE_SPDX_REDIST_RE.search(spdx_low):
        return WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB, False
    return WhenceRedistributableClass.UNKNOWN, False


def _extract_soc_scope_from_comment(line: str) -> str | None:
    stripped = line.strip()
    if not stripped.startswith("#") or "://" in stripped:
        return None
    if stripped.lower().startswith("# spdx-"):
        return None
    match = _WHENCE_COMMENT_SOC_RE.match(stripped)
    if not match:
        return None
    candidate = match.group(1).lower()
    # Ignore obvious generic comment fractions/prose.
    if candidate.startswith(("http/", "https/")):
        return None
    return candidate


def _extract_soc_scope_from_path(fw_path: str) -> str | None:
    norm = fw_path.strip().lstrip("./").lower()
    match = _WHENCE_PATH_SOC_RE.match(norm)
    if not match:
        return None
    return match.group(1)


def _record_whence_file(
    fw_path: str,
    fw_files: list[str],
    soc_scopes: list[str],
    file_soc_scopes: dict[str, list[str]],
    active_comment_scope: str | None,
) -> str | None:
    """Record a WHENCE firmware file and update per-file SoC scope mapping."""
    fw_files.append(fw_path)
    pscope = _extract_soc_scope_from_path(fw_path)
    if pscope is not None:
        soc_scopes.append(pscope)
        scopes_for_file = file_soc_scopes.setdefault(fw_path, [])
        if pscope not in scopes_for_file:
            scopes_for_file.append(pscope)
        # Explicit chip directory on this file supersedes any unrelated earlier comment.
        if active_comment_scope is not None and active_comment_scope != pscope:
            return None
        return active_comment_scope
    if active_comment_scope is not None:
        soc_scopes.append(active_comment_scope)
        scopes_for_file = file_soc_scopes.setdefault(fw_path, [])
        if active_comment_scope not in scopes_for_file:
            scopes_for_file.append(active_comment_scope)
    return active_comment_scope


def parse_whence_text(text: str, commit_sha: str) -> list[WhenceEntry]:
    """Parse ``linux-firmware/WHENCE`` text handling Spike S4 quirks and SoC scopes (FU-006)."""
    sha = validate_commit_sha40(commit_sha)
    lines = text.splitlines()

    stanzas: list[tuple[int, int, list[str]]] = []
    start_ln = 1
    buf: list[str] = []
    for idx, line in enumerate(lines, 1):
        if _WHENCE_SEP_RE.match(line):
            if buf:
                stanzas.append((start_ln, idx - 1, buf))
            buf = []
            start_ln = idx + 1
        else:
            buf.append(line)
    if buf:
        stanzas.append((start_ln, len(lines), buf))

    entries: list[WhenceEntry] = []
    for s_ln, e_ln, block in stanzas:
        drivers: list[str] = []
        fw_files: list[str] = []
        lic_lines: list[str] = []
        spdx_ids: list[str] = []
        soc_scopes: list[str] = []
        file_soc_scopes: dict[str, list[str]] = {}
        active_comment_scope: str | None = None
        in_lic = False

        for line in block:
            stripped = line.strip()
            if not stripped:
                in_lic = False
                active_comment_scope = None
                continue
            if stripped.startswith("#"):
                in_lic = False
                scope = _extract_soc_scope_from_comment(stripped)
                if scope is not None:
                    active_comment_scope = scope
                continue

            match = _WHENCE_FIELD_RE.match(line)
            if match:
                key, val = match.group(1), match.group(2).strip()
                in_lic = False
                if key == "Driver":
                    active_comment_scope = None
                    if val:
                        drivers.append(val)
                elif key in ("File", "RawFile"):
                    if val:
                        active_comment_scope = _record_whence_file(
                            val, fw_files, soc_scopes, file_soc_scopes, active_comment_scope
                        )
                elif key == "Link":
                    link_target = val.split("->", 1)[0].strip()
                    if link_target:
                        active_comment_scope = _record_whence_file(
                            link_target,
                            fw_files,
                            soc_scopes,
                            file_soc_scopes,
                            active_comment_scope,
                        )
                elif key in ("Licence", "License"):
                    active_comment_scope = None
                    if val:
                        lic_lines.append(val)
                    in_lic = True
                elif key == "SPDX-License-Identifier":
                    active_comment_scope = None
                    if val:
                        spdx_ids.append(val)
            elif in_lic and stripped:
                lic_lines.append(stripped)

        if not drivers:
            continue

        dedup_fw = list(dict.fromkeys(fw_files))
        dedup_spdx = list(dict.fromkeys(spdx_ids))
        dedup_scopes = list(dict.fromkeys(soc_scopes))
        dedup_file_scopes = {
            fw: list(dict.fromkeys(scopes)) for fw, scopes in file_soc_scopes.items() if scopes
        }
        lic_summary = " ".join(lic_lines).strip()
        if len(lic_summary) > 400:
            lic_summary = lic_summary[:397] + "..."
        rclass, no_source_visible = _classify_whence_license(lic_summary, dedup_spdx)

        # Emit one entry per Driver: line in multi-driver stanzas so every driver matches.
        for driver_raw in list(dict.fromkeys(drivers)):
            driver_name = driver_raw.split(" - ", 1)[0].strip()
            entries.append(
                WhenceEntry(
                    driver_name=driver_name,
                    firmware_files=dedup_fw,
                    license_summary=lic_summary or None,
                    redistributable_class=rclass,
                    soc_scopes=dedup_scopes,
                    file_soc_scopes=dict(dedup_file_scopes),
                    no_source_visible=no_source_visible,
                    commit_sha=sha,
                    line_start=s_ln,
                    line_end=max(s_ln, e_ln),
                    spdx_ids=dedup_spdx,
                )
            )
    return entries


def index_whence_file(
    repo_dir: Path,
    commit_sha: str,
    store: OpennessStore | None = None,
) -> list[WhenceEntry]:
    """Read ``WHENCE`` from a local ``linux-firmware`` checkout and optionally store it."""
    whence_path = repo_dir / "WHENCE"
    if not whence_path.is_file():
        entries: list[WhenceEntry] = []
    else:
        entries = parse_whence_text(whence_path.read_text(errors="replace"), commit_sha)
    if store is not None:
        store.replace_whence_entries(commit_sha, entries)
    return entries


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _sparse_args_for_repo(repo: UpstreamRepoName) -> list[str]:
    if repo == UpstreamRepoName.LINUX:
        return ["sparse-checkout", "set", *LINUX_DEFAULT_SPARSE_SUBTREES]
    if repo == UpstreamRepoName.LIBCAMERA:
        return ["sparse-checkout", "set", *LIBCAMERA_DEFAULT_SPARSE_SUBTREES]
    if repo == UpstreamRepoName.LINUX_FIRMWARE:
        return ["sparse-checkout", "set", "--no-cone", "/WHENCE"]
    if repo == UpstreamRepoName.U_BOOT:
        return ["sparse-checkout", "set", *UBOOT_DEFAULT_SPARSE_SUBTREES]
    if repo == UpstreamRepoName.ZEPHYR:
        return ["sparse-checkout", "set", *ZEPHYR_DEFAULT_SPARSE_SUBTREES]
    if repo == UpstreamRepoName.COREBOOT:
        return ["sparse-checkout", "set", *COREBOOT_DEFAULT_SPARSE_SUBTREES]
    raise ValueError(f"Unsupported upstream repo: {repo!r}")


def sync_upstream_repos(
    repos: Sequence[UpstreamRepoName | str],
    cache_dir: Path,
    store: OpennessStore,
    *,
    urls: Mapping[UpstreamRepoName, str] | None = None,
) -> dict[str, SyncMetadata]:
    """Perform shallow/sparse git clone-or-update and compile selected repos into ``store``."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    url_map = dict(DEFAULT_UPSTREAM_URLS)
    if urls:
        url_map.update(urls)

    results: dict[str, SyncMetadata] = {}
    for raw_repo in repos:
        repo = raw_repo if isinstance(raw_repo, UpstreamRepoName) else UpstreamRepoName(raw_repo)
        repo_dir = cache_dir / repo.value
        if not (repo_dir / ".git").is_dir():
            _run_git(
                [
                    "clone",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--sparse",
                    "--no-checkout",
                    url_map[repo],
                    str(repo_dir),
                ]
            )
            _run_git(_sparse_args_for_repo(repo), cwd=repo_dir)
            _run_git(["checkout"], cwd=repo_dir)
        else:
            _run_git(_sparse_args_for_repo(repo), cwd=repo_dir)
            _run_git(["fetch", "--depth", "1", "origin"], cwd=repo_dir)
            _run_git(["checkout", "-f", "FETCH_HEAD"], cwd=repo_dir)

        commit_sha = validate_commit_sha40(_run_git(["rev-parse", "HEAD"], cwd=repo_dir))
        if repo == UpstreamRepoName.LINUX:
            index_linux_tree(repo_dir, commit_sha, store)
        elif repo == UpstreamRepoName.LIBCAMERA:
            index_libcamera_tree(repo_dir, commit_sha, store)
        elif repo == UpstreamRepoName.LINUX_FIRMWARE:
            index_whence_file(repo_dir, commit_sha, store)
        elif repo == UpstreamRepoName.U_BOOT:
            index_uboot_tree(repo_dir, commit_sha, store)
        elif repo == UpstreamRepoName.ZEPHYR:
            index_zephyr_tree(repo_dir, commit_sha, store)
        elif repo == UpstreamRepoName.COREBOOT:
            index_coreboot_tree(repo_dir, commit_sha, store)

    for meta in store.get_sync_metadata():
        results[meta.repo.value] = meta
    return results
