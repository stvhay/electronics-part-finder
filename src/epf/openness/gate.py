"""Deterministic Silicon Openness & Driver-Availability Gate evaluation (M4)."""

from __future__ import annotations

from epf.core.models import ConstraintVerdict, OpennessClass
from epf.openness.models import (
    BusOrMatchType,
    OpennessCheckResult,
    OpennessPolicy,
    OpennessRiskFlag,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    get_policy,
)
from epf.openness.store import OpennessStore, resolve_openness_db_path

_CAMERA_CATEGORY_TOKENS = ("camera", "image_sensor", "cmos_sensor", "v4l2", "mipi_csi")
_DISPLAY_CATEGORY_TOKENS = ("display", "panel", "oled", "amoled", "lcd")


def _dedup_flags(flags: list[OpennessRiskFlag]) -> list[OpennessRiskFlag]:
    return list(dict.fromkeys(flags))


def _is_camera_category(category: str | None) -> bool:
    if not category:
        return False
    low = category.strip().lower()
    return any(tok in low for tok in _CAMERA_CATEGORY_TOKENS)


def _is_display_category(category: str | None) -> bool:
    if not category:
        return False
    low = category.strip().lower()
    return any(tok in low for tok in _DISPLAY_CATEGORY_TOKENS)


def _lookup_drivers(store: OpennessStore, identifier: str) -> list[UpstreamDriverEntry]:
    hits = store.search_drivers(identifier)
    if "," in identifier:
        suffix = identifier.split(",", 1)[1].strip()
        if suffix:
            seen = {(h.repo, h.file_path, h.line_start, h.compatible_string) for h in hits}
            for lc_hit in store.search_drivers(suffix, repo=UpstreamRepoName.LIBCAMERA):
                key = (lc_hit.repo, lc_hit.file_path, lc_hit.line_start, lc_hit.compatible_string)
                if key not in seen:
                    hits.append(lc_hit)
                    seen.add(key)
    return hits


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
    whence_hits = store.search_whence(identifier)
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
    policy: str | OpennessPolicy = "open-phone-strict",
) -> OpennessCheckResult:
    """Evaluate silicon openness deterministically against overrides and local FTS5 indexes."""
    ident = identifier.strip()
    policy_obj = get_policy(policy)

    override_result = _evaluate_override(ident, policy_obj, store)
    if override_result is not None:
        return override_result

    driver_hits = _lookup_drivers(store, ident)
    whence_hits = store.search_whence(ident)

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

    risk_flags: list[OpennessRiskFlag] = []
    if policy_obj.require_mainline_linux and not has_linux:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(f"Policy '{policy_obj.name}' requires a mainline Linux driver match.")
    elif policy_obj.require_zephyr and not has_zephyr:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(f"Policy '{policy_obj.name}' requires a Zephyr driver or DT binding match.")
    elif (
        policy_obj.require_camera_libcamera and _is_camera_category(category) and not has_libcamera
    ):
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(
            f"Policy '{policy_obj.name}' requires libcamera support for camera category "
            f"'{category}'."
        )
    elif policy_obj.require_display_drm and _is_display_category(category) and not has_drm:
        verdict = ConstraintVerdict.FAIL
        risk_flags.append(OpennessRiskFlag.NO_MAINLINE_DRIVER)
        warnings.append(
            f"Policy '{policy_obj.name}' requires a mainline DRM panel driver for display "
            f"category '{category}'."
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
    store: OpennessStore | None = None,
) -> tuple[str, list[str]]:
    """Callback matching M1's ``openness_checker`` signature: ``(verdict_str, risk_flags)``."""
    if store is not None:
        result = check_openness(identifier, store=store, category=category, policy=policy)
        return result.verdict.value, [flag.value for flag in result.risk_flags]

    db_path = resolve_openness_db_path()
    if not db_path.is_file():
        return ConstraintVerdict.UNKNOWN_OPENNESS.value, [OpennessRiskFlag.UNKNOWN_OPENNESS.value]

    with OpennessStore(db_path, read_only=True) as local_store:
        result = check_openness(identifier, store=local_store, category=category, policy=policy)
        return result.verdict.value, [flag.value for flag in result.risk_flags]
