"""Deterministic Silicon Openness & Driver-Availability Gate evaluation (M4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from epf.core.models import CanonicalPart, ConstraintVerdict, OpennessClass
from epf.openness.models import (
    SOC_FAMILY_ALIASES,
    BusOrMatchType,
    OpennessCheckResult,
    OpennessPolicy,
    OpennessRiskFlag,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    expand_soc_aliases,
    get_policy,
)
from epf.openness.store import OpennessStore, resolve_openness_db_path

_CAMERA_CATEGORY_TOKENS = ("camera", "image_sensor", "cmos_sensor", "v4l2", "mipi_csi")
_DISPLAY_CATEGORY_TOKENS = ("display", "panel", "oled", "amoled", "lcd")

_CAMERA_DESC_RE = re.compile(
    r"\b(?:cameras?|image[\s_-]+sensors?|cmos|mipi[\s_-]+csi(?:[-_]?\d)?|v4l2)\b",
    re.IGNORECASE,
)
_DISPLAY_DESC_RE = re.compile(
    r"\b(?:oled|amoled|lcd|displays?|panels?|mipi[\s_-]+dsi(?:[-_]?\d)?)\b",
    re.IGNORECASE,
)
_VERSION_SEGMENT_RE = re.compile(r"^(?:hw|rev)\d+(?:\.\d+)?$", re.IGNORECASE)

_IDENT_TOKEN_RE = re.compile(r"[a-z0-9]+")

_DT_TO_WHENCE_VENDOR_PREFIXES: dict[str, frozenset[str]] = {
    "qcom": frozenset({"qcom", "qualcomm", "qca", "ath10k", "ath11k", "ath12k"}),
    "qualcomm": frozenset({"qcom", "qualcomm", "qca", "ath10k", "ath11k", "ath12k"}),
    "fsl": frozenset({"fsl", "imx", "nxp", "freescale"}),
    "nxp": frozenset({"fsl", "imx", "nxp", "freescale"}),
    "brcm": frozenset({"brcm", "broadcom", "raspberrypi"}),
    "broadcom": frozenset({"brcm", "broadcom", "raspberrypi"}),
    "raspberrypi": frozenset({"brcm", "broadcom", "raspberrypi"}),
    "rockchip": frozenset({"rockchip"}),
    "ti": frozenset({"ti", "ti-connectivity"}),
    "mediatek": frozenset({"mediatek"}),
    "intel": frozenset({"intel", "i915", "iwlwifi"}),
    "amd": frozenset({"amd", "amdgpu"}),
    "nvidia": frozenset({"nvidia"}),
    "sony": frozenset({"sony"}),
}


def _compatible_whence_vendors(dt_vendor: str) -> frozenset[str]:
    v = dt_vendor.strip().lower()
    return _DT_TO_WHENCE_VENDOR_PREFIXES.get(v, frozenset({v})) | {v}


_GENERIC_NON_PART_TOKENS: frozenset[str] = frozenset(
    {
        "driver",
        "drivers",
        "panel",
        "panels",
        "display",
        "displays",
        "camera",
        "cameras",
        "sensor",
        "sensors",
        "wifi",
        "wlan",
        "bt",
        "bluetooth",
        "pmu",
        "pmic",
        "codec",
        "audio",
        "touch",
        "touchscreen",
        "soc",
        "chip",
        "board",
        "idp",
        "qrd",
        "evk",
        "evm",
        "dk",
        "dt",
        "i2c",
        "spi",
        "usb",
        "pci",
        "pcie",
        "drm",
        "v4l2",
        "mipi",
        "dsi",
        "csi",
        "gpio",
        "clk",
        "clock",
        "regulator",
        "power",
        "supply",
        "common",
        "core",
        "base",
        "generic",
        "simple",
        "of",
        "match",
        "ids",
        "dev",
        "device",
        "module",
        "firmware",
        "bin",
        "mbn",
        "fw",
        "hw",
        "rev",
        "data",
        "media",
        "net",
        "wireless",
        "gpu",
        "arm",
        "arm64",
        "x86",
        "src",
        "include",
        "linux",
        "zephyr",
        "coreboot",
        "uboot",
        "libcamera",
        "documentation",
        "devicetree",
        "bindings",
    }
)


def _dedup_flags(flags: list[OpennessRiskFlag]) -> list[OpennessRiskFlag]:
    return list(dict.fromkeys(flags))


def _ident_tokens(text: str) -> list[str]:
    return _IDENT_TOKEN_RE.findall(text.lower())


def _has_non_generic_tokens(tokens: Sequence[str]) -> bool:
    return any(tok not in _GENERIC_NON_PART_TOKENS for tok in tokens)


def _split_compatible(entry: UpstreamDriverEntry) -> tuple[str, str]:
    compat = entry.compatible_string.strip().lower()
    if "," in compat:
        vendor_part, model_part = compat.split(",", 1)
        return vendor_part.strip(), model_part.strip()
    if entry.bus_or_match_type == BusOrMatchType.ZEPHYR_DRV_COMPAT and "_" in compat:
        vendor_part, model_part = compat.split("_", 1)
        return vendor_part.strip(), model_part.strip()
    return "", compat


def _matches_driver_identity(ident: str, entry: UpstreamDriverEntry) -> bool:
    """Return True only when ``entry`` genuinely identifies the queried part/compatible."""
    q = ident.strip().lower()
    q_tokens = _ident_tokens(q)
    if not q_tokens or not _has_non_generic_tokens(q_tokens):
        return False

    compat = entry.compatible_string.strip().lower()
    vendor_part, model_part = _split_compatible(entry)
    model_tokens = set(_ident_tokens(model_part))
    vendor_tokens = set(_ident_tokens(vendor_part))
    non_generic_model = model_tokens - _GENERIC_NON_PART_TOKENS

    if "," in q:
        q_vendor, q_model = (part.strip() for part in q.split(",", 1))
        if not q_vendor or not q_model:
            return False
        q_model_tokens = _ident_tokens(q_model)
        if not q_model_tokens or not _has_non_generic_tokens(q_model_tokens):
            return False
        if compat == q:
            return True
        q_model_set = set(q_model_tokens)
        model_matches = q_model == model_part or (
            q_model_set <= model_tokens and bool(q_model_set & non_generic_model)
        )
        if entry.repo == UpstreamRepoName.LIBCAMERA and model_matches:
            return True
        return q_vendor == vendor_part and model_matches

    q_token_set = set(q_tokens)
    if q == model_part:
        return True
    if q_token_set <= model_tokens and bool(q_token_set & non_generic_model):
        return True

    if len(q_tokens) >= 2:
        all_compat_tokens = vendor_tokens | model_tokens
        if q_token_set <= all_compat_tokens and bool(q_token_set & non_generic_model):
            return True

    if entry.driver_symbol:
        sym = entry.driver_symbol.strip().lower()
        if q == sym:
            return True
        if entry.bus_or_match_type == BusOrMatchType.COREBOOT_DRIVER:
            sym_tokens = set(_ident_tokens(sym))
            non_generic_sym = sym_tokens - _GENERIC_NON_PART_TOKENS
            if q_token_set <= sym_tokens and bool(q_token_set & non_generic_sym):
                return True

    return False


def _is_curated_soc_candidate(ident: str) -> bool:
    q = ident.strip().lower()
    if not q:
        return False
    model = q.split(",", 1)[1].strip() if "," in q else q
    return model in SOC_FAMILY_ALIASES


def _matches_soc_alias_driver_identity(ident: str, entry: UpstreamDriverEntry) -> bool:
    """Require exact whole-SoC model match (and vendor match when qualified)."""
    q = ident.strip().lower()
    if not q:
        return False
    vendor_part, model_part = _split_compatible(entry)
    if "," in q:
        cand_vendor, cand_model = (part.strip() for part in q.split(",", 1))
        if not cand_vendor or not cand_model:
            return False
        return vendor_part == cand_vendor and model_part == cand_model
    return model_part == q


def _effective_file_soc_scopes(entry: WhenceEntry) -> tuple[dict[str, list[str]], set[str]]:
    """Return per-file SoC scopes (using stored map or path-derived fallback) and assigned set."""
    eff: dict[str, list[str]] = {}
    assigned: set[str] = set()
    if entry.file_soc_scopes:
        for fw_path in entry.firmware_files:
            scopes = list(entry.file_soc_scopes.get(fw_path, []))
            eff[fw_path] = scopes
            assigned.update(s.strip().strip("/").lower() for s in scopes if s.strip())
    else:
        for fw_path in entry.firmware_files:
            norm = fw_path.strip().lstrip("./").lower()
            parts = [p for p in norm.split("/") if p]
            inferred = [f"{parts[0]}/{parts[1]}"] if len(parts) >= 3 else []
            eff[fw_path] = inferred
            assigned.update(inferred)
    return eff, assigned


def _match_whence_for_identifier(ident: str, entry: WhenceEntry) -> WhenceEntry | None:
    """Match a WHENCE stanza per-file and return a narrowed ``WhenceEntry`` (or ``None``)."""
    q = ident.strip().lower()
    q_tokens = _ident_tokens(q)
    if not q_tokens or not _has_non_generic_tokens(q_tokens):
        return None

    q_vendor: str | None = None
    if "," in q:
        raw_vendor, q_model = (part.strip() for part in q.split(",", 1))
        if not raw_vendor or not q_model:
            return None
        q_vendor = raw_vendor
        match_q = q_model
        match_tokens = _ident_tokens(q_model)
        if not match_tokens or not _has_non_generic_tokens(match_tokens):
            return None
    else:
        match_q = q
        match_tokens = q_tokens

    allowed_vendors = _compatible_whence_vendors(q_vendor) if q_vendor is not None else None
    match_token_set = set(match_tokens)
    drv_low = entry.driver_name.strip().lower()
    if q == drv_low:
        return entry

    def _scope_matches(scope: str) -> bool:
        scope_norm = scope.strip().strip("/").lower()
        if "/" not in scope_norm:
            return False
        scope_vendor, chip_part = scope_norm.split("/", 1)
        if not scope_vendor or not chip_part:
            return False
        if allowed_vendors is not None and scope_vendor not in allowed_vendors:
            return False
        chip_tokens = set(_ident_tokens(chip_part))
        non_generic_chip = chip_tokens - _GENERIC_NON_PART_TOKENS
        if match_q == chip_part or (
            match_token_set <= chip_tokens and bool(match_token_set & non_generic_chip)
        ):
            return True
        if len(match_tokens) >= 2:
            scope_tokens = set(_ident_tokens(scope_norm))
            if match_token_set <= scope_tokens and bool(match_token_set & non_generic_chip):
                return True
        return False

    def _file_matches(fw_path: str, file_scopes: Sequence[str]) -> bool:
        if any(_scope_matches(sc) for sc in file_scopes):
            return True
        norm_path = fw_path.strip().lstrip("./").lower()
        parts = [p for p in norm_path.split("/") if p]
        if len(parts) < 2:
            return False
        path_vendor = parts[0]
        if allowed_vendors is not None and path_vendor not in allowed_vendors:
            return False
        path_tokens = set(_ident_tokens(norm_path))
        for sc in file_scopes:
            sc_norm = sc.strip().strip("/").lower()
            sc_vendor = sc_norm.split("/", 1)[0] if "/" in sc_norm else ""
            if allowed_vendors is None or sc_vendor in allowed_vendors:
                path_tokens.update(_ident_tokens(sc_norm))
        for seg in parts[1:]:
            if _VERSION_SEGMENT_RE.match(seg):
                continue
            stem = Path(seg).stem if "." in seg else seg
            for candidate in (seg, stem):
                cand_tokens = set(_ident_tokens(candidate))
                non_generic_cand = cand_tokens - _GENERIC_NON_PART_TOKENS
                if match_q == candidate or (
                    match_token_set <= cand_tokens and bool(match_token_set & non_generic_cand)
                ):
                    return True
                if (
                    len(match_tokens) >= 2
                    and match_token_set <= path_tokens
                    and bool(match_token_set & non_generic_cand)
                ):
                    return True
        return False

    eff_file_scopes, _assigned_scopes = _effective_file_soc_scopes(entry)
    matched_files = [
        fw_path
        for fw_path in entry.firmware_files
        if _file_matches(fw_path, eff_file_scopes.get(fw_path, ()))
    ]

    if matched_files:
        narrowed_scopes = list(
            dict.fromkeys(sc for fw in matched_files for sc in eff_file_scopes.get(fw, ()))
        )
        narrowed_file_map = {
            fw: list(eff_file_scopes[fw]) for fw in matched_files if eff_file_scopes.get(fw)
        }
        return entry.model_copy(
            update={
                "firmware_files": matched_files,
                "soc_scopes": narrowed_scopes,
                "file_soc_scopes": narrowed_file_map,
            }
        )

    return None


def _matches_whence_identity(ident: str, entry: WhenceEntry) -> bool:
    """Return True only when a WHENCE stanza matches the queried driver or chip scope/path."""
    return _match_whence_for_identifier(ident, entry) is not None


def _resolve_media_role(
    category: str | None,
    *,
    description: str | None = None,
    driver_hits: Sequence[UpstreamDriverEntry] = (),
) -> Literal["camera", "display"] | None:
    """Resolve whether a part plays a camera or display role for media policy checks."""
    cat_low = category.strip().lower() if category else ""
    cat_cam = bool(cat_low) and any(tok in cat_low for tok in _CAMERA_CATEGORY_TOKENS)
    cat_disp = bool(cat_low) and any(tok in cat_low for tok in _DISPLAY_CATEGORY_TOKENS)

    if cat_cam and not cat_disp:
        return "camera"
    if cat_disp and not cat_cam:
        return "display"

    # Use description fallback only when category is missing or composite/ambiguous,
    # so non-media parts (e.g. PMIC/USB mentioning "display"/"camera") never get misclassified.
    if (not cat_low or (cat_cam and cat_disp)) and description:
        desc_cam = bool(_CAMERA_DESC_RE.search(description))
        desc_disp = bool(_DISPLAY_DESC_RE.search(description))
        if desc_cam and not desc_disp:
            return "camera"
        if desc_disp and not desc_cam:
            return "display"

    has_cam_hit = any(
        h.bus_or_match_type
        in (
            BusOrMatchType.V4L2_SENSOR,
            BusOrMatchType.LIBCAMERA_SENSOR,
            BusOrMatchType.LIBCAMERA_IPA,
        )
        or "media/i2c" in h.file_path
        for h in driver_hits
    )
    has_disp_hit = any(
        h.bus_or_match_type == BusOrMatchType.DRM_PANEL or "drm/panel" in h.file_path
        for h in driver_hits
    )
    if has_cam_hit and not has_disp_hit:
        return "camera"
    if has_disp_hit and not has_cam_hit:
        return "display"
    return None


def _lookup_drivers_single(
    store: OpennessStore,
    identifier: str,
    *,
    strict_soc_identity: bool = False,
) -> list[UpstreamDriverEntry]:
    if not _has_non_generic_tokens(_ident_tokens(identifier)):
        return []
    hits = store.search_drivers(identifier)
    if "," in identifier:
        suffix = identifier.split(",", 1)[1].strip()
        if suffix and _has_non_generic_tokens(_ident_tokens(suffix)):
            seen = {(h.repo, h.file_path, h.line_start, h.compatible_string) for h in hits}
            for lc_hit in store.search_drivers(suffix, repo=UpstreamRepoName.LIBCAMERA):
                key = (lc_hit.repo, lc_hit.file_path, lc_hit.line_start, lc_hit.compatible_string)
                if key not in seen:
                    hits.append(lc_hit)
                    seen.add(key)
    predicate = (
        _matches_soc_alias_driver_identity if strict_soc_identity else _matches_driver_identity
    )
    return [h for h in hits if predicate(identifier, h)]


def _lookup_drivers(store: OpennessStore, identifier: str) -> list[UpstreamDriverEntry]:
    candidates = expand_soc_aliases(identifier)
    if not candidates:
        return []
    merged: list[UpstreamDriverEntry] = []
    seen: set[tuple[UpstreamRepoName, str, int, str]] = set()
    for idx, cand in enumerate(candidates):
        strict_soc = idx > 0 or _is_curated_soc_candidate(cand)
        for hit in _lookup_drivers_single(store, cand, strict_soc_identity=strict_soc):
            key = (hit.repo, hit.file_path, hit.line_start, hit.compatible_string)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
    return merged


def _merge_whence_entries(base: WhenceEntry, addition: WhenceEntry) -> WhenceEntry:
    merged_files = list(dict.fromkeys([*base.firmware_files, *addition.firmware_files]))
    merged_scopes = list(dict.fromkeys([*base.soc_scopes, *addition.soc_scopes]))
    merged_file_map: dict[str, list[str]] = {
        fw: list(scopes) for fw, scopes in base.file_soc_scopes.items()
    }
    for fw, scopes in addition.file_soc_scopes.items():
        merged_file_map[fw] = list(dict.fromkeys([*merged_file_map.get(fw, []), *scopes]))
    return base.model_copy(
        update={
            "firmware_files": merged_files,
            "soc_scopes": merged_scopes,
            "file_soc_scopes": merged_file_map,
        }
    )


def _lookup_whence(store: OpennessStore, identifier: str) -> list[WhenceEntry]:
    candidates = expand_soc_aliases(identifier)
    if not candidates:
        return []
    by_stanza: dict[tuple[str, str, int, int], WhenceEntry] = {}
    order: list[tuple[str, str, int, int]] = []
    for cand in candidates:
        if not _has_non_generic_tokens(_ident_tokens(cand)):
            continue
        raw_hits = store.search_whence(cand)
        if "," in cand:
            suffix = cand.split(",", 1)[1].strip()
            if suffix and _has_non_generic_tokens(_ident_tokens(suffix)):
                seen_raw = {
                    (r.driver_name, r.commit_sha, r.line_start, r.line_end) for r in raw_hits
                }
                for extra in store.search_whence(suffix):
                    rkey = (extra.driver_name, extra.commit_sha, extra.line_start, extra.line_end)
                    if rkey not in seen_raw:
                        raw_hits.append(extra)
                        seen_raw.add(rkey)
        for raw in raw_hits:
            matched = _match_whence_for_identifier(cand, raw)
            if matched is None:
                continue
            key = (raw.driver_name, raw.commit_sha, raw.line_start, raw.line_end)
            if key not in by_stanza:
                by_stanza[key] = matched
                order.append(key)
            else:
                by_stanza[key] = _merge_whence_entries(by_stanza[key], matched)
    return [by_stanza[k] for k in order]


def _classify_from_hits(
    driver_hits: list[UpstreamDriverEntry],
    whence_hits: list[WhenceEntry],
) -> tuple[OpennessClass, list[str]]:
    warnings: list[str] = []
    if not driver_hits and not whence_hits:
        return OpennessClass.UNKNOWN, warnings

    if whence_hits:
        no_src_hits = [w for w in whence_hits if w.no_source_visible]
        vendor_blob_hits = [
            w
            for w in whence_hits
            if w.redistributable_class == WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB
        ]
        redist_hits = [
            w
            for w in whence_hits
            if w.redistributable_class
            == WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
        ]
        if vendor_blob_hits:
            warnings.append("Firmware stanza marks blob as non-redistributable/vendor-restricted.")
            return OpennessClass.OPEN_DRIVER_VENDOR_BLOB, warnings
        if no_src_hits and not redist_hits:
            warnings.append(
                "Firmware stanza states 'no source visible'; treating as restricted vendor blob."
            )
            return OpennessClass.OPEN_DRIVER_VENDOR_BLOB, warnings
        if redist_hits:
            if no_src_hits:
                warnings.append("One or more matching WHENCE stanzas state 'no source visible'.")
            return OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB, warnings
        return OpennessClass.UNKNOWN, warnings

    return OpennessClass.OPEN_NO_BLOB, warnings


def _evaluate_override(
    identifier: str,
    policy_obj: OpennessPolicy,
    store: OpennessStore,
) -> OpennessCheckResult | None:
    override = store.get_override(identifier)
    if override is None:
        return None

    driver_hits = _lookup_drivers(store, identifier)
    whence_hits = _lookup_whence(store, identifier)
    oclass = override.openness_class
    risk_flags: list[OpennessRiskFlag] = []
    warnings: list[str] = []

    if oclass == OpennessClass.NDA_LOCKED:
        risk_flags.append(OpennessRiskFlag.NDA_LOCKED_SILICON)
        verdict = ConstraintVerdict.FAIL
    elif oclass in (OpennessClass.OUT_OF_TREE_VENDOR_SDK, OpennessClass.UNOBTAINABLE):
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        verdict = ConstraintVerdict.FAIL
    elif oclass == OpennessClass.UNKNOWN:
        risk_flags.append(OpennessRiskFlag.UNKNOWN_OPENNESS)
        verdict = ConstraintVerdict.UNKNOWN_OPENNESS
    elif oclass in policy_obj.allowed_classes:
        verdict = ConstraintVerdict.PASS
        if oclass in policy_obj.warn_classes:
            warnings.append(
                f"Openness class '{oclass.value}' allowed with warning under "
                f"policy '{policy_obj.name}'."
            )
    else:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(
            f"Openness class '{oclass.value}' is disallowed by policy '{policy_obj.name}'."
        )

    return OpennessCheckResult(
        identifier=identifier,
        verdict=verdict,
        openness_class=oclass,
        policy=policy_obj.name,
        risk_flags=_dedup_flags(risk_flags),
        warnings=warnings,
        driver_hits=driver_hits,
        whence_hits=whence_hits,
        override_used=override,
    )


def check_openness(
    identifier: str,
    *,
    store: OpennessStore,
    category: str | None = None,
    description: str | None = None,
    policy: str | OpennessPolicy = "open-phone-strict",
) -> OpennessCheckResult:
    """Evaluate silicon openness deterministically against overrides and local FTS5 indexes."""
    ident = identifier.strip()
    policy_obj = get_policy(policy)

    override_result = _evaluate_override(ident, policy_obj, store)
    if override_result is not None:
        return override_result

    driver_hits = _lookup_drivers(store, ident)
    whence_hits = _lookup_whence(store, ident)

    if not driver_hits and not whence_hits:
        return OpennessCheckResult(
            identifier=ident,
            verdict=ConstraintVerdict.UNKNOWN_OPENNESS,
            openness_class=OpennessClass.UNKNOWN,
            policy=policy_obj.name,
            risk_flags=[OpennessRiskFlag.UNKNOWN_OPENNESS],
            warnings=[],
            driver_hits=[],
            whence_hits=[],
            override_used=None,
        )

    oclass, warnings = _classify_from_hits(driver_hits, whence_hits)
    has_linux = any(h.repo == UpstreamRepoName.LINUX for h in driver_hits)
    has_zephyr = any(h.repo == UpstreamRepoName.ZEPHYR for h in driver_hits)
    has_libcamera = any(h.repo == UpstreamRepoName.LIBCAMERA for h in driver_hits)
    has_drm = any(
        h.repo == UpstreamRepoName.LINUX
        and (h.bus_or_match_type == BusOrMatchType.DRM_PANEL or "drm/panel" in h.file_path)
        for h in driver_hits
    )
    media_role = _resolve_media_role(category, description=description, driver_hits=driver_hits)

    risk_flags: list[OpennessRiskFlag] = []
    if policy_obj.require_mainline_linux and not has_linux:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(f"Policy '{policy_obj.name}' requires a mainline Linux driver match.")
    elif policy_obj.require_zephyr and not has_zephyr:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(f"Policy '{policy_obj.name}' requires a Zephyr driver or DT binding match.")
    elif policy_obj.require_camera_libcamera and media_role == "camera" and not has_libcamera:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        role_label = category or media_role
        warnings.append(
            f"Policy '{policy_obj.name}' requires libcamera support for camera category "
            f"'{role_label}'."
        )
    elif policy_obj.require_display_drm and media_role == "display" and not has_drm:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        role_label = category or media_role
        warnings.append(
            f"Policy '{policy_obj.name}' requires a mainline DRM panel driver for display "
            f"category '{role_label}'."
        )
    elif oclass == OpennessClass.UNKNOWN:
        verdict = ConstraintVerdict.UNKNOWN_OPENNESS
        risk_flags.append(OpennessRiskFlag.UNKNOWN_OPENNESS)
    elif oclass not in policy_obj.allowed_classes:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(
            f"Openness class '{oclass.value}' is disallowed by policy '{policy_obj.name}'."
        )
    else:
        verdict = ConstraintVerdict.PASS
        if oclass in policy_obj.warn_classes:
            warnings.append(
                f"Openness class '{oclass.value}' allowed with warning under "
                f"policy '{policy_obj.name}'."
            )

    return OpennessCheckResult(
        identifier=ident,
        verdict=verdict,
        openness_class=oclass,
        policy=policy_obj.name,
        risk_flags=_dedup_flags(risk_flags),
        warnings=warnings,
        driver_hits=driver_hits,
        whence_hits=whence_hits,
        override_used=None,
    )


def evaluate_for_search(
    identifier: str,
    category: str | None = None,
    policy: str = "open-phone-strict",
    *,
    description: str | None = None,
    store: OpennessStore | None = None,
    db_path: Path | None = None,
) -> tuple[str, list[str]]:
    """Evaluate openness by identifier and category; prefer ``evaluate_part_openness`` for M1."""
    policy_obj = get_policy(policy)
    if store is not None:
        result = check_openness(
            identifier,
            store=store,
            category=category,
            description=description,
            policy=policy_obj,
        )
        return result.verdict.value, [flag.value for flag in result.risk_flags]

    target_db = db_path if db_path is not None else resolve_openness_db_path()
    if not target_db.is_file():
        return ConstraintVerdict.UNKNOWN_OPENNESS.value, [OpennessRiskFlag.UNKNOWN_OPENNESS.value]

    with OpennessStore(target_db, read_only=True) as local_store:
        result = check_openness(
            identifier,
            store=local_store,
            category=category,
            description=description,
            policy=policy_obj,
        )
        return result.verdict.value, [flag.value for flag in result.risk_flags]


def evaluate_part_openness(
    part: CanonicalPart,
    policy: str = "open-phone-strict",
    *,
    store: OpennessStore | None = None,
    db_path: Path | None = None,
) -> tuple[str, list[str]]:
    """Evaluate openness for a ``CanonicalPart`` using M1's verdict/risk-flag tuple shape."""
    policy_obj = get_policy(policy)

    def _eval_with(active_store: OpennessStore) -> tuple[str, list[str]]:
        primary = part.mpn_norm.strip()
        result = check_openness(
            primary,
            store=active_store,
            category=part.category,
            description=part.description,
            policy=policy_obj,
        )
        if result.verdict == ConstraintVerdict.UNKNOWN_OPENNESS:
            fallback = part.mpn_display.strip()
            if fallback and fallback.lower() != primary.lower():
                result = check_openness(
                    fallback,
                    store=active_store,
                    category=part.category,
                    description=part.description,
                    policy=policy_obj,
                )
        return result.verdict.value, [flag.value for flag in result.risk_flags]

    if store is not None:
        return _eval_with(store)

    target_db = db_path if db_path is not None else resolve_openness_db_path()
    if not target_db.is_file():
        return ConstraintVerdict.UNKNOWN_OPENNESS.value, [OpennessRiskFlag.UNKNOWN_OPENNESS.value]

    with OpennessStore(target_db, read_only=True) as local_store:
        return _eval_with(local_store)
