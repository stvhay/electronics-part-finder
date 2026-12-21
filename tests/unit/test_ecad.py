"""Unit tests for M3 ECAD readiness: .kicad_mod parsing, STEP/EasyEDA, parity gate, CLI, NDA."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import orjson
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.ecad_cmd import register_ecad_commands
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import CanonicalPart, ExitCode, Scope, SourceTier
from epf.silicon_truth.ecad import (
    EcadError,
    EcadFindingCode,
    EcadRef,
    MountType,
    check_ecad_readiness,
    ecad_gate_passed,
    get_ecad_ref,
    link_ecad,
    list_ecad_refs,
    parse_kicad_lib_arg,
    parse_kicad_mod_file,
    parse_kicad_mod_text,
    scan_kicad_library_dirs,
    summarize_ecad_readiness,
    upsert_ecad_ref,
    validate_easyeda_id,
    validate_step_bytes,
    validate_step_file,
)
from epf.silicon_truth.nda import add_custom_part
from epf.silicon_truth.pinmap_models import PinDirection, PinMap, PinRecord
from epf.silicon_truth.pinmap_store import upsert_pinmap

VALID_STEP_CONTENT = (
    "ISO-10303-21;\n"
    "HEADER;\n"
    "FILE_DESCRIPTION(('EPF test model'),'2;1');\n"
    "FILE_NAME('qfn24.step','2026-01-01T00:00:00',('epf'),('epf'),'','','');\n"
    "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\n"
    "ENDSEC;\n"
    "DATA;\n"
    "ENDSEC;\n"
    "END-ISO-10303-21;\n"
)


def _build_qfn_mod(
    *,
    name: str = "QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm",
    perimeter_pins: int = 24,
    include_ep: bool = True,
    ep_name: str = "25",
    include_mech_holes: bool = True,
    model_ref: str | None = (
        "${KICAD8_3DMODEL_DIR}/Package_DFN_QFN.3dshapes/QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm.wrl"
    ),
) -> str:
    """Generate a realistic KiCad .kicad_mod QFN footprint with 0.5 mm pitch."""
    per_side = perimeter_pins // 4
    lines = [
        f'(footprint "{name}"',
        "  (version 20240108)",
        '  (generator "pcbnew")',
        '  (layer "F.Cu")',
        "  (attr smd)",
    ]
    pin_idx = 1
    offset_start = -((per_side - 1) * 0.5) / 2.0
    # Left side (top to bottom)
    for i in range(per_side):
        y = offset_start + i * 0.5
        lines.append(
            f'  (pad "{pin_idx}" smd roundrect (at -1.95 {y:.3f}) '
            f'(size 0.8 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
        pin_idx += 1
    # Bottom side (left to right)
    for i in range(per_side):
        x = offset_start + i * 0.5
        lines.append(
            f'  (pad "{pin_idx}" smd roundrect (at {x:.3f} 1.95) '
            f'(size 0.28 0.8) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
        pin_idx += 1
    # Right side (bottom to top)
    for i in range(per_side):
        y = -offset_start - i * 0.5
        lines.append(
            f'  (pad "{pin_idx}" smd roundrect (at 1.95 {y:.3f}) '
            f'(size 0.8 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
        pin_idx += 1
    # Top side (right to left)
    for i in range(per_side):
        x = -offset_start - i * 0.5
        lines.append(
            f'  (pad "{pin_idx}" smd roundrect (at {x:.3f} -1.95) '
            f'(size 0.28 0.8) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
        pin_idx += 1

    if include_ep:
        lines.append(
            f'  (pad "{ep_name}" smd rect (at 0 0) '
            f'(size 2.6 2.6) (layers "F.Cu" "F.Paste" "F.Mask"))'
        )
    if include_mech_holes:
        lines.append(
            '  (pad "" np_thru_hole circle (at -2.4 0) (size 0.65 0.65) '
            '(drill 0.65) (layers "*.Cu" "*.Mask"))'
        )
        lines.append(
            '  (pad "" np_thru_hole circle (at 2.4 0) (size 0.65 0.65) '
            '(drill 0.65) (layers "*.Cu" "*.Mask"))'
        )
    if model_ref is not None:
        lines.append(f'  (model "{model_ref}"')
        lines.append("    (offset (xyz 0 0 0))")
        lines.append("    (scale (xyz 1 1 1))")
        lines.append("    (rotate (xyz 0 0 0))")
        lines.append("  )")
    lines.append(")")
    return "\n".join(lines) + "\n"


def _build_kicad_sym(
    *,
    symbol_name: str = "DEMO_IC",
    pin_count: int = 24,
    footprint_prop: str | None = None,
    extra_symbols: list[tuple[str, int]] | None = None,
) -> str:
    """Generate a valid KiCad .kicad_sym library with the requested pin count."""

    def _sym_block(name: str, count: int, fp: str | None) -> list[str]:
        block = [
            f'  (symbol "{name}"',
            '    (property "Reference" "U" (at 0 0 0))',
            f'    (property "Value" "{name}" (at 0 -2.54 0))',
        ]
        if fp is not None:
            block.append(f'    (property "Footprint" "{fp}" (at 0 -5.08 0))')
        block.append(f'    (symbol "{name}_1_1"')
        for i in range(1, count + 1):
            y = -(i - 1) * 2.54
            block.append(
                f"      (pin bidirectional line (at -10.16 {y:.2f} 0) (length 2.54) "
                f'(name "P{i}") (number "{i}"))'
            )
        block.append("    )")
        block.append("  )")
        return block

    lines = ["(kicad_symbol_lib (version 20231120) (generator kicad_symbol_editor)"]
    lines.extend(_sym_block(symbol_name, pin_count, footprint_prop))
    for extra_name, extra_count in extra_symbols or []:
        lines.extend(_sym_block(extra_name, extra_count, None))
    lines.append(")")
    return "\n".join(lines) + "\n"


def _make_pinmap(
    *,
    key: str = "texas_instruments:DEMO24",
    pkg: str = "QFN-24",
    pin_count: int = 24,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    return PinMap(
        scope=scope,
        base_electrical_key=key,
        package_code=pkg,
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        pins=[
            PinRecord(
                pin_number=str(i),
                pin_name=f"P{i}",
                direction=PinDirection.BIDIR,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            )
            for i in range(1, pin_count + 1)
        ],
    )


def _make_cli_app() -> typer.Typer:
    app = typer.Typer()
    register_ecad_commands(app)
    return app


# ---------------------------------------------------------------------------
# 1. KiCad .kicad_mod parsing tests
# ---------------------------------------------------------------------------


def test_parse_kicad_mod_qfn_exposed_pad_pitch_and_model(tmp_path: Path) -> None:
    mod_text = _build_qfn_mod(
        name="QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm",
        perimeter_pins=24,
        include_ep=True,
        ep_name="25",
        include_mech_holes=True,
    )
    mod_file = tmp_path / "Package_DFN_QFN.pretty" / "QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm.kicad_mod"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text(mod_text, encoding="utf-8")

    fp = parse_kicad_mod_file(mod_file)
    assert fp.name == "QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm"
    assert fp.pad_count == 25
    assert len(fp.unique_pad_numbers) == 25
    assert "25" in fp.unique_pad_numbers
    assert fp.total_pad_count == 27
    assert fp.mechanical_pad_count == 2
    assert fp.mount_type == MountType.SMD
    assert fp.has_exposed_pad is True
    assert fp.pitch_m == pytest.approx(0.0005, rel=1e-9)
    assert fp.model_refs == [
        "${KICAD8_3DMODEL_DIR}/Package_DFN_QFN.3dshapes/QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm.wrl"
    ]


def test_parse_kicad_mod_tht_dip_and_mixed_footprints() -> None:
    dip_mod = """
    (footprint "DIP-8_W7.62mm"
      (layer "F.Cu")
      (pad "1" thru_hole rect (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "2" thru_hole oval (at 0 2.54) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "3" thru_hole oval (at 0 5.08) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "4" thru_hole oval (at 0 7.62) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "5" thru_hole oval (at 7.62 7.62) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "6" thru_hole oval (at 7.62 5.08) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "7" thru_hole oval (at 7.62 2.54) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
      (pad "8" thru_hole oval (at 7.62 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask"))
    )
    """
    dip = parse_kicad_mod_text(dip_mod)
    assert dip.name == "DIP-8_W7.62mm"
    assert dip.pad_count == 8
    assert dip.mount_type == MountType.THT
    assert dip.has_exposed_pad is False
    assert dip.pitch_m == pytest.approx(0.00254, rel=1e-9)
    assert dip.model_refs == []

    mixed_mod = """
    (module "USB_C_Receptacle"
      (pad "A1" smd roundrect (at -1.5 0) (size 0.3 1.0))
      (pad "A2" smd roundrect (at -1.0 0) (size 0.3 1.0))
      (pad "S1" thru_hole oval (at -4.3 1.2) (size 1.2 1.8) (drill 0.7))
      (pad "S2" thru_hole oval (at 4.3 1.2) (size 1.2 1.8) (drill 0.7))
      (pad "" np_thru_hole circle (at -2.9 2.0) (size 0.65 0.65) (drill 0.65))
      (pad "EP" smd rect (at 0 0.5) (size 1.0 1.0))
    )
    """
    mixed = parse_kicad_mod_text(mixed_mod)
    assert mixed.name == "USB_C_Receptacle"
    assert mixed.pad_count == 5
    assert mixed.total_pad_count == 6
    assert mixed.mechanical_pad_count == 1
    assert mixed.mount_type == MountType.MIXED
    assert mixed.has_exposed_pad is True
    assert mixed.pitch_m == pytest.approx(0.0005, rel=1e-9)


def test_parse_kicad_mod_qfn_thermal_vias_and_heatsink_property() -> None:
    base_mod = _build_qfn_mod(
        name="QFN-24-1EP_4x4mm_P0.5mm_ThermalVias",
        perimeter_pins=24,
        include_ep=True,
        ep_name="25",
        include_mech_holes=False,
    )
    # Inject 4 thru_hole thermal vias sharing EP pad number "25".
    vias = (
        '  (pad "25" thru_hole circle (at -0.6 -0.6) (size 0.5 0.5) (drill 0.3))\n'
        '  (pad "25" thru_hole circle (at 0.6 -0.6) (size 0.5 0.5) (drill 0.3))\n'
        '  (pad "25" thru_hole circle (at -0.6 0.6) (size 0.5 0.5) (drill 0.3))\n'
        '  (pad "25" thru_hole circle (at 0.6 0.6) (size 0.5 0.5) (drill 0.3))\n'
    )
    with_vias = base_mod[:-2] + vias + ")\n"
    fp = parse_kicad_mod_text(with_vias)
    assert fp.pad_count == 25
    assert fp.total_pad_count == 29
    assert fp.has_exposed_pad is True
    assert fp.mount_type == MountType.SMD
    assert fp.pitch_m == pytest.approx(0.0005, rel=1e-9)

    heatsink_mod = """
    (footprint "Custom_Heatsink"
      (pad "1" smd rect (at -1 0) (size 0.5 0.5))
      (pad "2" smd rect (at 1 0) (size 0.5 0.5))
      (pad "3" smd rect (at 0 0) (size 0.5 0.5) (property pad_prop_heatsink))
    )
    """
    hs = parse_kicad_mod_text(heatsink_mod)
    assert hs.has_exposed_pad is True
    assert hs.pad_count == 3


def test_parse_kicad_mod_rejects_malformed() -> None:
    with pytest.raises(EcadError, match="Missing top-level"):
        parse_kicad_mod_text("(kicad_symbol_lib (version 20231120))")
    with pytest.raises(EcadError, match=r"Invalid KiCad \.kicad_mod"):
        parse_kicad_mod_text("(footprint unclosed")


# ---------------------------------------------------------------------------
# 2. Offline KiCad library directory scan
# ---------------------------------------------------------------------------


def test_scan_kicad_library_dirs_offline(tmp_path: Path) -> None:
    sym_dir = tmp_path / "symbols"
    sym_dir.mkdir()
    (sym_dir / "Regulator_Switching.kicad_sym").write_text(
        _build_kicad_sym(
            symbol_name="TPS62840",
            pin_count=8,
            extra_symbols=[("TPS62842", 8)],
        ),
        encoding="utf-8",
    )
    # Malformed .kicad_sym is skipped gracefully without crashing scan.
    (sym_dir / "Broken.kicad_sym").write_text("(not_closed", encoding="utf-8")

    fp_dir = tmp_path / "footprints" / "Package_DFN_QFN.pretty"
    fp_dir.mkdir(parents=True)
    (fp_dir / "QFN-24-1EP_4x4mm_P0.5mm.kicad_mod").write_text(_build_qfn_mod(), encoding="utf-8")
    (fp_dir / "DFN-8_2x2mm_P0.5mm.kicad_mod").write_text(
        _build_qfn_mod(name="DFN-8_2x2mm_P0.5mm", perimeter_pins=8, include_ep=False),
        encoding="utf-8",
    )

    missing_dir = tmp_path / "does-not-exist"
    full_scan = scan_kicad_library_dirs([sym_dir, tmp_path / "footprints", missing_dir])
    assert len(full_scan.scanned_dirs) == 2
    assert [m.ref for m in full_scan.symbols] == [
        "Regulator_Switching:TPS62840",
        "Regulator_Switching:TPS62842",
    ]
    assert [m.ref for m in full_scan.footprints] == [
        "Package_DFN_QFN:DFN-8_2x2mm_P0.5mm",
        "Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm",
    ]

    filtered = scan_kicad_library_dirs(
        [tmp_path],
        symbol_query="tps62840",
        footprint_query="qfn-24",
    )
    assert [m.ref for m in filtered.symbols] == ["Regulator_Switching:TPS62840"]
    assert [m.ref for m in filtered.footprints] == ["Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm"]


# ---------------------------------------------------------------------------
# 3. EasyEDA ID, STEP validation, --kicad-lib parsing, BlobStore dedup
# ---------------------------------------------------------------------------


def test_easyeda_and_step_validation_and_kicad_lib_arg(tmp_path: Path) -> None:
    assert validate_easyeda_id("c123456") == "C123456"
    assert validate_easyeda_id("  C9  ") == "C9"
    for bad_id in ("", "123456", "C", "C12A3", "LCSC12345", "C-123"):
        with pytest.raises(EcadError):
            validate_easyeda_id(bad_id)

    # Valid STEP (normal and with UTF-8 BOM + leading whitespace)
    validate_step_bytes(VALID_STEP_CONTENT.encode("utf-8"))
    validate_step_bytes(b"\xef\xbb\xbf  \n\t" + VALID_STEP_CONTENT.encode("utf-8"))

    # Invalid STEP
    for bad_payload in (b"", b"   \n", b"NOT-A-STEP-FILE", b"\x89PNG\r\n\x1a\n"):
        with pytest.raises(EcadError):
            validate_step_bytes(bad_payload)

    bad_file = tmp_path / "bad.step"
    bad_file.write_bytes(b"hello world")
    with pytest.raises(EcadError):
        validate_step_file(bad_file)
    with pytest.raises(EcadError):
        validate_step_file(tmp_path / "missing.step")

    # --kicad-lib parsing modes
    sym_file = tmp_path / "Regulator.kicad_sym"
    sym_file.write_text(_build_kicad_sym(symbol_name="TPS62840", pin_count=8), encoding="utf-8")

    assert parse_kicad_lib_arg("Regulator_Switching:TPS62840") == (
        "Regulator_Switching:TPS62840",
        None,
        "TPS62840",
    )
    assert parse_kicad_lib_arg(f"{sym_file}:TPS62840") == (
        "Regulator:TPS62840",
        sym_file,
        "TPS62840",
    )
    assert parse_kicad_lib_arg(str(sym_file)) == (None, sym_file, None)


def test_step_blob_dedup_and_overlay_crud(tmp_path: Path) -> None:
    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_db = Database(tmp_path / "proj" / ".epf" / "local.sqlite")
    project_db.migrate()

    step_file = tmp_path / "part.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    try:
        res1 = link_ecad(
            "demo:PART1",
            package_code="QFN-24",
            step_path=step_file,
            easyeda_id="c10001",
            global_db=global_db,
            global_blobs=global_blobs,
        )
        assert res1.step_blob_sha256 is not None
        assert res1.step_blob_existed is False
        assert global_blobs.verify_blob(res1.step_blob_sha256) is True

        # Second link with identical STEP content deduplicates in BlobStore.
        res2 = link_ecad(
            "demo:PART2",
            package_code="QFN-24",
            step_path=step_file,
            global_db=global_db,
            global_blobs=global_blobs,
        )
        assert res2.step_blob_sha256 == res1.step_blob_sha256
        assert res2.step_blob_existed is True

        # Project DB overlays global DB transparently without mutating global DB.
        proj_ref = upsert_ecad_ref(
            project_db,
            EcadRef(
                scope=Scope.PROJECT,
                base_electrical_key="demo:PART1",
                package_code="QFN-24",
                easyeda_id="C99999",
            ),
        )
        resolved = get_ecad_ref(global_db, "demo:PART1", "QFN-24", project_db=project_db)
        assert resolved is not None
        assert resolved.ecad_ref_id == proj_ref.ecad_ref_id
        assert resolved.easyeda_id == "C99999"

        # Global DB remains untouched.
        global_only = get_ecad_ref(global_db, "demo:PART1", "QFN-24", scope=Scope.GLOBAL)
        assert global_only is not None
        assert global_only.easyeda_id == "C10001"

        listed = list_ecad_refs(global_db, project_db=project_db)
        by_key = {r.base_electrical_key: r for r in listed}
        assert by_key["demo:PART1"].scope == Scope.PROJECT
        assert by_key["demo:PART2"].scope == Scope.GLOBAL
    finally:
        global_db.close()
        project_db.close()


# ---------------------------------------------------------------------------
# 4. Readiness gate: exact parity, EP +1 tolerance, mismatch, missing/strict
# ---------------------------------------------------------------------------


def test_readiness_exact_parity_ep_tolerance_mismatch_and_missing(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    key = "texas_instruments:DEMO24"
    part = CanonicalPart(
        manufacturer_norm="texas_instruments",
        manufacturer_display="Texas Instruments",
        mpn_norm="DEMO24",
        mpn_display="DEMO24",
        base_electrical_key=key,
        package_code="QFN-24",
    )
    db.upsert_part(part)
    upsert_pinmap(db, _make_pinmap(key=key, pkg="QFN-24", pin_count=24))

    sym_24 = tmp_path / "demo24.kicad_sym"
    sym_24.write_text(_build_kicad_sym(symbol_name="DEMO24", pin_count=24), encoding="utf-8")
    sym_20 = tmp_path / "demo20.kicad_sym"
    sym_20.write_text(_build_kicad_sym(symbol_name="DEMO24", pin_count=20), encoding="utf-8")

    mod_24 = tmp_path / "QFN-24.kicad_mod"
    mod_24.write_text(
        _build_qfn_mod(name="QFN-24_4x4mm_P0.5mm", perimeter_pins=24, include_ep=False),
        encoding="utf-8",
    )
    mod_24_ep = tmp_path / "QFN-24-1EP.kicad_mod"
    mod_24_ep.write_text(
        _build_qfn_mod(name="QFN-24-1EP_4x4mm_P0.5mm", perimeter_pins=24, include_ep=True),
        encoding="utf-8",
    )
    mod_28 = tmp_path / "QFN-28.kicad_mod"
    mod_28.write_text(
        _build_qfn_mod(name="QFN-28_5x5mm_P0.5mm", perimeter_pins=28, include_ep=False),
        encoding="utf-8",
    )
    step_file = tmp_path / "demo24.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    try:
        # Case A: Missing STEP only -> warning normally, fails under --strict.
        link_partial = link_ecad(
            "DEMO24",
            symbol_path=sym_24,
            footprint=mod_24,
            global_db=db,
            global_blobs=blobs,
        )
        assert link_partial.updated_parts_count == 1
        assert link_partial.readiness.ready is False
        assert link_partial.readiness.summary == "missing:step"
        assert any(f.code == EcadFindingCode.MISSING_ECAD for f in link_partial.readiness.findings)
        assert ecad_gate_passed(link_partial.readiness, strict=False) is True
        assert ecad_gate_passed(link_partial.readiness, strict=True) is False
        refreshed_part = db.get_part(part.part_id)
        assert refreshed_part is not None
        assert refreshed_part.ecad_readiness_summary == "missing:step"

        # Case B: Add STEP -> exact parity PASS (24 pins == 24 pads == 24 PinMap pins).
        link_full = link_ecad(
            "DEMO24",
            step_path=step_file,
            easyeda_id="C54321",
            global_db=db,
            global_blobs=blobs,
        )
        rep_ok = check_ecad_readiness("DEMO24", global_db=db)
        assert rep_ok.ready is True
        assert rep_ok.has_symbol is True
        assert rep_ok.has_footprint is True
        assert rep_ok.has_step is True
        assert rep_ok.has_easyeda is True
        assert rep_ok.pinmap_pin_count == 24
        assert rep_ok.symbol_pin_count == 24
        assert rep_ok.footprint_pad_count == 24
        assert rep_ok.summary == "ready"
        assert rep_ok.findings == []
        assert ecad_gate_passed(rep_ok, strict=True) is True
        assert summarize_ecad_readiness(rep_ok) == "ready"
        assert link_full.ecad_ref.easyeda_id == "C54321"

        # Case C: Single EP pad tolerance (24 PinMap/symbol pins + 25 pads w/ EP) -> PASS + warn.
        link_ecad(
            "DEMO24",
            footprint=mod_24_ep,
            global_db=db,
            global_blobs=blobs,
        )
        rep_ep = check_ecad_readiness("DEMO24", global_db=db)
        assert rep_ep.ready is True
        assert rep_ep.footprint_pad_count == 25
        assert any(f.code == EcadFindingCode.EXPOSED_PAD_TOLERANCE for f in rep_ep.findings)
        assert not any(f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH for f in rep_ep.findings)
        assert len(rep_ep.warnings) == 1
        assert ecad_gate_passed(rep_ep, strict=False) is True
        assert ecad_gate_passed(rep_ep, strict=True) is True

        # Case D: Pin count mismatch on symbol (20 vs 24) -> SYMBOL_PIN_MISMATCH error.
        link_ecad(
            "DEMO24",
            symbol_path=sym_20,
            footprint=mod_24,
            global_db=db,
            global_blobs=blobs,
        )
        rep_sym_err = check_ecad_readiness("DEMO24", global_db=db)
        assert rep_sym_err.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH and f.severity == "error"
            for f in rep_sym_err.findings
        )
        assert rep_sym_err.summary.startswith("mismatch:symbol_pin_count")
        assert ecad_gate_passed(rep_sym_err, strict=False) is False

        # Case E: Footprint pad count mismatch (28 vs 24) -> SYMBOL_PIN_MISMATCH error.
        link_ecad(
            "DEMO24",
            symbol_path=sym_24,
            footprint=mod_28,
            global_db=db,
            global_blobs=blobs,
        )
        rep_fp_err = check_ecad_readiness("DEMO24", global_db=db)
        assert rep_fp_err.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH and f.severity == "error"
            for f in rep_fp_err.findings
        )
        assert "footprint_pad_count" in rep_fp_err.summary
        assert ecad_gate_passed(rep_fp_err, strict=False) is False
        # Case F: +1 pad count WITHOUT exposed pad MUST fail with SYMBOL_PIN_MISMATCH.
        upsert_ecad_ref(
            db,
            EcadRef(
                scope=Scope.GLOBAL,
                base_electrical_key=key,
                package_code="QFN-24",
                kicad_symbol_ref="Lib:DEMO24",
                kicad_footprint_ref="Lib:QFN-25",
                kicad_pin_count=24,
                kicad_pad_count=25,
                has_exposed_pad=False,
                step_blob_sha256=link_full.step_blob_sha256,
            ),
        )
        rep_no_ep_err = check_ecad_readiness("DEMO24", global_db=db)
        assert rep_no_ep_err.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH and f.severity == "error"
            for f in rep_no_ep_err.findings
        )
        assert ecad_gate_passed(rep_no_ep_err, strict=False) is False

        # Case G: Symbol-vs-footprint mismatch even when no PinMap exists.
        upsert_ecad_ref(
            db,
            EcadRef(
                scope=Scope.GLOBAL,
                base_electrical_key="demo:NOPINMAP",
                package_code="SOIC-8",
                kicad_symbol_ref="Lib:U8",
                kicad_footprint_ref="Lib:SOIC-16",
                kicad_pin_count=8,
                kicad_pad_count=16,
                has_exposed_pad=False,
                step_blob_sha256=link_full.step_blob_sha256,
            ),
        )
        rep_no_pm = check_ecad_readiness("demo:NOPINMAP", package_code="SOIC-8", global_db=db)
        assert rep_no_pm.ready is False
        assert rep_no_pm.pinmap_pin_count is None
        assert rep_no_pm.summary == "mismatch:symbol_footprint_count"
        assert ecad_gate_passed(rep_no_pm, strict=False) is False
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. CLI tests: strictly read-only check, exit codes, and .epf/ NDA isolation
# ---------------------------------------------------------------------------


def test_cli_ecad_check_strictly_read_only_when_missing_and_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf-home-does-not-exist"
    project_root = tmp_path / "clean-project"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))

    runner = CliRunner()
    app = _make_cli_app()

    # Normal check on missing DBs -> exit 0, ready=False, MISSING_ECAD warnings, ZERO files created.
    res = runner.invoke(
        app,
        ["ecad", "check", "NONEXISTENT_PART", "--project-root", str(project_root), "--json"],
    )
    assert res.exit_code == int(ExitCode.OK)
    payload = orjson.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["ready"] is False
    assert payload["data"]["summary"] == "missing:symbol,footprint,step"
    assert not epf_home.exists()
    assert not (project_root / ".epf").exists()

    # --strict on missing DBs -> exit 3 (ExitCode.GATE_FAIL), still ZERO files created.
    res_strict = runner.invoke(
        app,
        [
            "ecad",
            "check",
            "NONEXISTENT_PART",
            "--strict",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert res_strict.exit_code == int(ExitCode.GATE_FAIL)
    payload_strict = orjson.loads(res_strict.stdout)
    assert payload_strict["ok"] is False
    assert any(f["code"] == "MISSING_ECAD" for f in payload_strict["data"]["findings"])
    assert not epf_home.exists()
    assert not (project_root / ".epf").exists()

    # Existing kb.sqlite in DELETE journal mode must not be mutated (no WAL switch or writes).
    epf_home.mkdir()
    kb_path = epf_home / "kb.sqlite"
    with Database(kb_path) as db:
        db.migrate()
    raw_conn = sqlite3.connect(str(kb_path))
    raw_conn.execute("PRAGMA journal_mode = DELETE;")
    raw_conn.commit()
    raw_conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{kb_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    before_bytes = kb_path.read_bytes()

    res_ro = runner.invoke(
        app,
        ["ecad", "check", "NONEXISTENT_PART", "--project-root", str(project_root), "--json"],
    )
    assert res_ro.exit_code == int(ExitCode.OK)
    assert kb_path.read_bytes() == before_bytes
    assert not Path(f"{kb_path}-wal").exists()
    assert not Path(f"{kb_path}-shm").exists()

    verify_conn = sqlite3.connect(str(kb_path))
    mode = verify_conn.execute("PRAGMA journal_mode;").fetchone()[0]
    verify_conn.close()
    assert str(mode).lower() == "delete"


def test_cli_ecad_link_and_check_mismatch_exit_3_and_invalid_inputs_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf-home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))

    runner = CliRunner()
    app = _make_cli_app()

    # Invalid inputs reject with ExitCode.USAGE_ERROR (2) without creating epf_home!
    bad_easyeda = runner.invoke(app, ["ecad", "link", "PART1", "--easyeda", "BAD123", "--json"])
    assert bad_easyeda.exit_code == int(ExitCode.USAGE_ERROR)
    assert not epf_home.exists()

    bad_step_file = tmp_path / "not_a_step.step"
    bad_step_file.write_bytes(b"garbage bytes")
    bad_step = runner.invoke(app, ["ecad", "link", "PART1", "--step", str(bad_step_file), "--json"])
    assert bad_step.exit_code == int(ExitCode.USAGE_ERROR)
    assert not epf_home.exists()

    bad_scope = runner.invoke(
        app, ["ecad", "link", "PART1", "--easyeda", "C123", "--scope", "invalid", "--json"]
    )
    assert bad_scope.exit_code == int(ExitCode.USAGE_ERROR)
    assert not epf_home.exists()

    # Populate PinMap (24 pins) and link a mismatched 16-pin symbol via --kicad-lib path:Symbol.
    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        upsert_pinmap(db, _make_pinmap(key="acme:IC24", pkg="QFN-24", pin_count=24))

    sym_file = tmp_path / "Acme.kicad_sym"
    sym_file.write_text(_build_kicad_sym(symbol_name="IC24", pin_count=16), encoding="utf-8")
    mod_file = tmp_path / "QFN-24.kicad_mod"
    mod_file.write_text(
        _build_qfn_mod(name="QFN-24", perimeter_pins=24, include_ep=False), encoding="utf-8"
    )
    step_file = tmp_path / "ic24.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    link_res = runner.invoke(
        app,
        [
            "ecad",
            "link",
            "acme:IC24",
            "--package",
            "QFN-24",
            "--kicad-lib",
            f"{sym_file}:IC24",
            "--footprint",
            str(mod_file),
            "--step",
            str(step_file),
            "--easyeda",
            "c777888",
            "--json",
        ],
    )
    assert link_res.exit_code == int(ExitCode.OK)
    link_payload = orjson.loads(link_res.stdout)
    assert link_payload["ok"] is True
    assert link_payload["data"]["ecad_ref"]["kicad_symbol_ref"] == "Acme:IC24"
    assert link_payload["data"]["ecad_ref"]["kicad_pin_count"] == 16
    assert link_payload["data"]["ecad_ref"]["kicad_pad_count"] == 24
    assert link_payload["data"]["ecad_ref"]["easyeda_id"] == "C777888"

    check_res = runner.invoke(app, ["ecad", "check", "acme:IC24", "--package", "QFN-24", "--json"])
    assert check_res.exit_code == int(ExitCode.GATE_FAIL)
    check_payload = orjson.loads(check_res.stdout)
    assert check_payload["ok"] is False
    assert check_payload["data"]["ready"] is False
    assert any(f["code"] == "SYMBOL_PIN_MISMATCH" for f in check_payload["data"]["findings"])


def test_cli_ecad_nda_project_isolation_never_touches_epf_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "untouched-epf-home"
    project_root = tmp_path / "nda-project"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))

    # Add project-scoped NDA part (writes ONLY to <project>/.epf/).
    custom = add_custom_part(
        project_root,
        manufacturer="SecretSilicon",
        mpn="SS9000-NDA",
        package_code="QFN-24",
    )
    assert not epf_home.exists()

    # Add matching project-scoped PinMap (24 pins) to project DB.
    project_db_path = project_root / ".epf" / "local.sqlite"
    with Database(project_db_path) as pdb:
        pdb.migrate()
        upsert_pinmap(
            pdb,
            _make_pinmap(
                key=custom.part.base_electrical_key,
                pkg="QFN-24",
                pin_count=24,
                scope=Scope.PROJECT,
            ),
        )

    sym_file = tmp_path / "secret.kicad_sym"
    sym_file.write_text(_build_kicad_sym(symbol_name="SS9000", pin_count=24), encoding="utf-8")
    mod_file = tmp_path / "QFN-24-1EP.kicad_mod"
    mod_file.write_text(
        _build_qfn_mod(name="QFN-24-1EP", perimeter_pins=24, include_ep=True),
        encoding="utf-8",
    )
    step_file = tmp_path / "ss9000.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    runner = CliRunner()
    app = _make_cli_app()

    # 1. Explicit --scope global for an NDA/project part MUST be refused without touching epf_home.
    refuse_res = runner.invoke(
        app,
        [
            "ecad",
            "link",
            "SS9000-NDA",
            "--step",
            str(step_file),
            "--scope",
            "global",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert refuse_res.exit_code == int(ExitCode.USAGE_ERROR)
    assert not epf_home.exists()

    # 2. Omitting --scope defaults to Scope.PROJECT for parts in .epf/local.sqlite.
    link_res = runner.invoke(
        app,
        [
            "ecad",
            "link",
            "SS9000-NDA",
            "--symbol",
            str(sym_file),
            "--footprint",
            str(mod_file),
            "--step",
            str(step_file),
            "--easyeda",
            "C900001",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert link_res.exit_code == int(ExitCode.OK), link_res.stdout
    link_payload = orjson.loads(link_res.stdout)
    assert link_payload["ok"] is True
    assert link_payload["data"]["ecad_ref"]["scope"] == "project"
    step_sha = link_payload["data"]["step_blob_sha256"]
    assert step_sha is not None

    # Strictly isolated to <project>/.epf/: epf_home still does NOT exist!
    assert not epf_home.exists()
    proj_blobs = BlobStore(project_root / ".epf" / "blobs")
    assert proj_blobs.verify_blob(step_sha) is True

    with Database(project_db_path, read_only=True) as pdb:
        part_after = pdb.get_part(custom.part.part_id)
        assert part_after is not None
        assert part_after.ecad_readiness_summary == "ready"
        blob_row = pdb.connection.execute(
            "SELECT scope, media_type FROM blobs WHERE sha256 = ?",
            (step_sha,),
        ).fetchone()
        assert blob_row is not None
        assert blob_row["scope"] == "project"
        assert blob_row["media_type"] == "model/step"

    # 3. `epf ecad check` reads project overlay cleanly with --strict -> PASS (EP +1 warning OK).
    check_res = runner.invoke(
        app,
        [
            "ecad",
            "check",
            "SS9000-NDA",
            "--strict",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert check_res.exit_code == int(ExitCode.OK), check_res.stdout
    check_payload = orjson.loads(check_res.stdout)
    assert check_payload["ok"] is True
    assert check_payload["data"]["ready"] is True
    assert check_payload["data"]["scope"] == "project"
    assert any(f["code"] == "EXPOSED_PAD_TOLERANCE" for f in check_payload["data"]["findings"])
    # 4. Table output renders cleanly without raising.
    table_res = runner.invoke(
        app,
        [
            "ecad",
            "check",
            "SS9000-NDA",
            "--project-root",
            str(project_root),
            "--format",
            "table",
        ],
    )
    assert table_res.exit_code == int(ExitCode.OK)
    assert "epf ecad check" in table_res.stdout
    assert not epf_home.exists()
    assert os.listdir(project_root / ".epf")


# ---------------------------------------------------------------------------
# 6. FU-016 tests: symbol-vs-PinMap EP +1 tolerance & multi-symbol selection
# ---------------------------------------------------------------------------


def test_fu016_symbol_vs_pinmap_exposed_pad_tolerance(tmp_path: Path) -> None:
    """FU-016: +1 EP tolerance applies to symbol-vs-PinMap when has_exposed_pad is True."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    key = "texas_instruments:QFN24EP"
    upsert_pinmap(db, _make_pinmap(key=key, pkg="QFN-24", pin_count=24))

    sym_25 = tmp_path / "qfn24_ep_sym.kicad_sym"
    sym_25.write_text(_build_kicad_sym(symbol_name="QFN24EP", pin_count=25), encoding="utf-8")
    sym_26 = tmp_path / "qfn24_26pin.kicad_sym"
    sym_26.write_text(_build_kicad_sym(symbol_name="QFN24EP", pin_count=26), encoding="utf-8")
    mod_24_ep = tmp_path / "QFN-24-1EP.kicad_mod"
    mod_24_ep.write_text(
        _build_qfn_mod(name="QFN-24-1EP_4x4mm_P0.5mm", perimeter_pins=24, include_ep=True),
        encoding="utf-8",
    )
    step_file = tmp_path / "qfn24.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    try:
        # 1. 25-pin symbol (incl. EP) + 25-pad footprint (has_exposed_pad=True) vs 24-pin PinMap
        #    -> EXPOSED_PAD_TOLERANCE warning, NO SYMBOL_PIN_MISMATCH error, ready=True!
        res_ok = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_25,
            footprint=mod_24_ep,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        rep = res_ok.readiness
        assert rep.ready is True
        assert ecad_gate_passed(rep, strict=True) is True
        assert not any(f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH for f in rep.findings)
        assert any(
            f.code == EcadFindingCode.EXPOSED_PAD_TOLERANCE
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in rep.findings
        )

        # 2. 25-pin symbol vs 24-pin PinMap WITHOUT exposed pad -> SYMBOL_PIN_MISMATCH error!
        upsert_ecad_ref(
            db,
            EcadRef(
                scope=Scope.GLOBAL,
                base_electrical_key=key,
                package_code="QFN-24",
                kicad_symbol_ref="Lib:QFN24EP",
                kicad_footprint_ref="Lib:QFN25",
                kicad_pin_count=25,
                kicad_pad_count=25,
                has_exposed_pad=False,
                step_blob_sha256=res_ok.step_blob_sha256,
            ),
        )
        rep_no_ep = check_ecad_readiness(key, package_code="QFN-24", global_db=db)
        assert rep_no_ep.ready is False
        assert ecad_gate_passed(rep_no_ep, strict=False) is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in rep_no_ep.findings
        )

        # 3. 26-pin symbol vs 24-pin PinMap EVEN WITH exposed pad -> SYMBOL_PIN_MISMATCH error!
        res_26 = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_26,
            footprint=mod_24_ep,
            global_db=db,
            global_blobs=blobs,
        )
        assert res_26.readiness.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in res_26.readiness.findings
        )
    finally:
        db.close()


def test_fu016_multi_symbol_kicad_lib_matches_unique_or_errors_with_available_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FU-016: multi-symbol --kicad-lib without :SymbolName matches MPN uniquely or errors."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    multi_sym = tmp_path / "Regulators.kicad_sym"
    multi_sym.write_text(
        _build_kicad_sym(
            symbol_name="TPS62840",
            pin_count=8,
            extra_symbols=[("TPS62842", 10), ("TPS62843", 12)],
        ),
        encoding="utf-8",
    )

    try:
        # 1. Target MPN uniquely matches second symbol (TPS62842 -> 10 pins, NOT symbol 0!)
        res_match = link_ecad(
            "texas_instruments:TPS62842",
            package_code="WLCSP-10",
            kicad_lib=str(multi_sym),
            global_db=db,
            global_blobs=blobs,
        )
        assert res_match.ecad_ref.kicad_symbol_ref == "Regulators:TPS62842"
        assert res_match.ecad_ref.kicad_pin_count == 10

        # 2. Target MPN not matching any symbol -> EcadError listing all available symbol names
        with pytest.raises(EcadError) as exc_info:
            link_ecad(
                "texas_instruments:UNKNOWN_PART",
                package_code="QFN-16",
                kicad_lib=str(multi_sym),
                global_db=db,
                global_blobs=blobs,
            )
        err_msg = str(exc_info.value)
        assert "TPS62840" in err_msg
        assert "TPS62842" in err_msg
        assert "TPS62843" in err_msg
        assert get_ecad_ref(db, "texas_instruments:UNKNOWN_PART", "QFN-16") is None

        # 3. Explicit :SymbolName still selects any requested symbol cleanly
        res_explicit = link_ecad(
            "texas_instruments:UNKNOWN_PART",
            package_code="QFN-12",
            kicad_lib=f"{multi_sym}:TPS62843",
            global_db=db,
            global_blobs=blobs,
        )
        assert res_explicit.ecad_ref.kicad_symbol_ref == "Regulators:TPS62843"
        assert res_explicit.ecad_ref.kicad_pin_count == 12
    finally:
        db.close()

    # 4. CLI `epf ecad link --kicad-lib path/to/multi.kicad_sym` returns USAGE_ERROR (2) on no match
    epf_home = tmp_path / "cli-epf-home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))
    runner = CliRunner()
    app = _make_cli_app()
    cli_err = runner.invoke(
        app,
        ["ecad", "link", "UNMATCHED_MPN", "--kicad-lib", str(multi_sym), "--json"],
    )
    assert cli_err.exit_code == int(ExitCode.USAGE_ERROR)
    payload = orjson.loads(cli_err.stdout)
    assert payload["ok"] is False
    assert "TPS62840" in payload["data"]["error"]
    assert "TPS62842" in payload["data"]["error"]
    assert not epf_home.exists()


# ---------------------------------------------------------------------------
# 7. Verify-BL-A R1 Closure Tests: P1-4 (EP eligibility) & P1-6 (Multi-symbol)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ep_pin_number", "ep_pin_name"),
    [
        ("EP", "GND"),
        ("25", "EP"),
        ("25", "THERMAL_PAD"),
        ("25", "GND_EP"),
        ("25", "DAP"),
        ("25", "TAB"),
        ("0", "GND"),
    ],
)
def test_p1_4_exposed_pad_already_in_pinmap_rejects_plus_one_tolerance_and_fails_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ep_pin_number: str,
    ep_pin_name: str,
) -> None:
    """P1-4: when PinMap already includes an EP pin, +1 mismatch emits SYMBOL_PIN_MISMATCH."""
    from epf.bom.audit import audit_bom
    from epf.bom.models import BomDocument, BomLine, RiskFlagCode, RiskSeverity

    epf_home = tmp_path / "epf_home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))

    db_path = epf_home / "kb.sqlite"
    blobs = BlobStore(epf_home / "blobs")
    key = "texas_instruments:QFN24_EP_IN_PM"

    # PinMap has 25 pins: 1..24 + explicit EP pin (either named or numeric)
    pins = [
        PinRecord(
            pin_number=str(i),
            pin_name=f"P{i}",
            direction=PinDirection.BIDIR,
            source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        )
        for i in range(1, 25)
    ]
    pins.append(
        PinRecord(
            pin_number=ep_pin_number,
            pin_name=ep_pin_name,
            direction=PinDirection.POWER_IN,
            source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        )
    )
    pm_with_ep = PinMap(
        scope=Scope.GLOBAL,
        base_electrical_key=key,
        package_code="QFN-24",
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        pins=pins,
    )

    sym_26 = tmp_path / "sym26.kicad_sym"
    sym_26.write_text(
        _build_kicad_sym(symbol_name="QFN24_EP_IN_PM", pin_count=26), encoding="utf-8"
    )
    mod_25_ep = tmp_path / "QFN-24-1EP.kicad_mod"
    mod_25_ep.write_text(
        _build_qfn_mod(name="QFN-24-1EP_4x4mm", perimeter_pins=24, include_ep=True, ep_name="25"),
        encoding="utf-8",
    )
    step_file = tmp_path / "qfn24.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    with Database(db_path) as db:
        db.migrate()
        upsert_pinmap(db, pm_with_ep)
        res = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_26,
            footprint=mod_25_ep,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        rep = res.readiness
        assert rep.ready is False
        assert ecad_gate_passed(rep, strict=False) is False
        assert ecad_gate_passed(rep, strict=True) is False
        assert not any(f.code == EcadFindingCode.EXPOSED_PAD_TOLERANCE for f in rep.findings)
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.severity == "error"
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in rep.findings
        )

        # Also test footprint_vs_pinmap: 26-pad footprint with EP vs 25-pin PinMap (already has EP)
        upsert_ecad_ref(
            db,
            EcadRef(
                scope=Scope.GLOBAL,
                base_electrical_key=key,
                package_code="QFN-24",
                kicad_symbol_ref="Lib:QFN24_EP_IN_PM",
                kicad_footprint_ref="Lib:QFN25_1EP",
                kicad_pin_count=25,
                kicad_pad_count=26,
                has_exposed_pad=True,
                step_blob_sha256=res.step_blob_sha256,
            ),
        )
        rep_fp = check_ecad_readiness(key, package_code="QFN-24", global_db=db)
        assert rep_fp.ready is False
        assert ecad_gate_passed(rep_fp, strict=True) is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.severity == "error"
            and f.details.get("check") == "footprint_vs_pinmap"
            for f in rep_fp.findings
        )

        # Restore symbol_vs_pinmap mismatch and verify BOM audit emits ERROR severity
        upsert_ecad_ref(
            db,
            res.ecad_ref,
        )
        bom = BomDocument(
            project_name="ep-check",
            lines=[
                BomLine(
                    refdes=["U1"],
                    manufacturer="Texas Instruments",
                    mpn="QFN24_EP_IN_PM",
                    package_code="QFN-24",
                    qty_per_board=1,
                )
            ],
        )
        audit = audit_bom(bom, global_db=db)
        sym_flags = [f for f in audit.all_flags if f.code == RiskFlagCode.SYMBOL_PIN_MISMATCH]
        assert sym_flags
        assert all(f.severity == RiskSeverity.ERROR for f in sym_flags)

    # CLI `epf ecad check --strict` exits 3 (GATE_FAIL)
    runner = CliRunner()
    app = _make_cli_app()
    chk = runner.invoke(
        app,
        ["ecad", "check", key, "--package", "QFN-24", "--strict", "--json"],
    )
    assert chk.exit_code == int(ExitCode.GATE_FAIL), chk.stdout
    chk_payload = orjson.loads(chk.stdout)
    assert chk_payload["ok"] is False
    assert any(f["code"] == "SYMBOL_PIN_MISMATCH" for f in chk_payload["data"]["findings"])


def test_p1_4_pin_set_consistency_rejects_disjoint_extra_signal_pin(tmp_path: Path) -> None:
    """P1-4: local symbol/footprint pin-number set checks reject non-EP/disjoint +1 deltas."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")
    key = "texas_instruments:QFN24_SET"

    upsert_pinmap(db, _make_pinmap(key=key, pkg="QFN-24", pin_count=24))
    mod_24_ep = tmp_path / "QFN-24-1EP.kicad_mod"
    mod_24_ep.write_text(
        _build_qfn_mod(name="QFN-24-1EP", perimeter_pins=24, include_ep=True, ep_name="25"),
        encoding="utf-8",
    )
    step_file = tmp_path / "qfn24.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    # Symbol has 25 pins: 1..23, 25, 26 (MISSING pin 24!) -> pinmap_nums - symbol_nums non-empty!
    bad_sym_lines = [
        "(kicad_symbol_lib (version 20231120)",
        '  (symbol "QFN24_SET"',
        '    (property "Value" "QFN24_SET" (at 0 0 0))',
        '    (symbol "QFN24_SET_1_1"',
    ]
    for pnum in [*range(1, 24), 25, 26]:
        bad_sym_lines.append(
            f"      (pin bidirectional line (at 0 0 0) (length 2.54) "
            f'(name "P{pnum}") (number "{pnum}"))'
        )
    bad_sym_lines.extend(["    )", "  )", ")"])
    bad_sym = tmp_path / "bad_set.kicad_sym"
    bad_sym.write_text("\n".join(bad_sym_lines) + "\n", encoding="utf-8")

    # Symbol has 25 pins: 1..24 + pin 26 ("CLK", NOT footprint EP pad 25 and NOT EP-named!)
    wrong_extra_lines = [
        "(kicad_symbol_lib (version 20231120)",
        '  (symbol "QFN24_SET"',
        '    (property "Value" "QFN24_SET" (at 0 0 0))',
        '    (symbol "QFN24_SET_1_1"',
    ]
    for pnum in range(1, 25):
        wrong_extra_lines.append(
            f"      (pin bidirectional line (at 0 0 0) (length 2.54) "
            f'(name "P{pnum}") (number "{pnum}"))'
        )
    wrong_extra_lines.append(
        '      (pin input line (at 0 0 0) (length 2.54) (name "CLK") (number "26"))'
    )
    wrong_extra_lines.extend(["    )", "  )", ")"])
    wrong_extra_sym = tmp_path / "wrong_extra.kicad_sym"
    wrong_extra_sym.write_text("\n".join(wrong_extra_lines) + "\n", encoding="utf-8")

    try:
        r_disjoint = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=bad_sym,
            footprint=mod_24_ep,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        assert r_disjoint.readiness.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in r_disjoint.readiness.findings
        )

        r_wrong_extra = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=wrong_extra_sym,
            footprint=mod_24_ep,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        assert r_wrong_extra.readiness.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in r_wrong_extra.readiness.findings
        )

        # -1 delta (23-pin symbol vs 24-pin PinMap) with EP still fails cleanly
        sym_23 = tmp_path / "sym23.kicad_sym"
        sym_23.write_text(_build_kicad_sym(symbol_name="QFN24_SET", pin_count=23), encoding="utf-8")
        r_minus1 = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_23,
            footprint=mod_24_ep,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        assert r_minus1.readiness.ready is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in r_minus1.readiness.findings
        )
    finally:
        db.close()


@pytest.mark.parametrize(
    "broken_competitor_kind",
    [
        "malformed_epf_pin_metadata",
        "unsupported_pin_type",
        "missing_extends_parent",
    ],
)
def test_p1_6_multi_symbol_does_not_drop_broken_competing_candidates(
    tmp_path: Path,
    broken_competitor_kind: str,
) -> None:
    """P1-6: single-pass property matching retains broken competitors and raises ambiguity."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    if broken_competitor_kind == "malformed_epf_pin_metadata":
        competitor = """
  (symbol "ALT_VARIANT"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "TPS62840" (at 0 0 0))
    (property "epf_pin_metadata" "{not valid json" (at 0 0 0))
    (symbol "ALT_VARIANT_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )"""
    elif broken_competitor_kind == "unsupported_pin_type":
        competitor = """
  (symbol "ALT_VARIANT"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "TPS62840" (at 0 0 0))
    (symbol "ALT_VARIANT_1_1"
      (pin bogus_elec_type line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )"""
    else:
        competitor = """
  (symbol "ALT_VARIANT"
    (extends "MISSING_BASE_SYMBOL")
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "TPS62840" (at 0 0 0))
  )"""

    sym_text = f"""(kicad_symbol_lib (version 20231120)
  (symbol "GOOD_VARIANT"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "TPS62840" (at 0 0 0))
    (symbol "GOOD_VARIANT_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "2"))
    )
  )
{competitor}
)
"""
    sym_file = tmp_path / f"multi_{broken_competitor_kind}.kicad_sym"
    sym_file.write_text(sym_text, encoding="utf-8")

    try:
        with pytest.raises(EcadError, match="Ambiguous") as exc_info:
            link_ecad(
                "texas_instruments:TPS62840",
                package_code="WLCSP-6",
                kicad_lib=str(sym_file),
                global_db=db,
                global_blobs=blobs,
            )
        msg = str(exc_info.value)
        assert "GOOD_VARIANT" in msg
        assert "ALT_VARIANT" in msg
        assert get_ecad_ref(db, "texas_instruments:TPS62840", "WLCSP-6") is None
    finally:
        db.close()


def test_p1_6_multi_symbol_unique_value_match_and_selected_parse_failure(tmp_path: Path) -> None:
    """P1-6: unique Value/inherited match works, and broken selected symbol fails cleanly."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    # Unique Value match even when MPN property differs and sibling has broken metadata
    sym_val_match = tmp_path / "value_match.kicad_sym"
    sym_val_match.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "BASE_REG"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "BASE-MPN" (at 0 0 0))
    (property "Value" "BASE-REG" (at 0 0 0))
    (symbol "BASE_REG_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "VIN") (number "1"))
      (pin output line (at 0 0 0) (length 2.54) (name "VOUT") (number "2"))
    )
  )
  (symbol "VARIANT_A"
    (extends "BASE_REG")
    (property "Value" "TARGET-VALUE-99" (at 0 0 0))
  )
  (symbol "BROKEN_OTHER"
    (property "Value" "UNRELATED" (at 0 0 0))
    (property "epf_pin_metadata" "{broken json" (at 0 0 0))
  )
)
""",
        encoding="utf-8",
    )

    # Selected symbol itself has malformed metadata -> MUST still fail with EcadError & 0 writes!
    sym_selected_broken = tmp_path / "selected_broken.kicad_sym"
    sym_selected_broken.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "OTHER_OK"
    (property "Value" "OTHER-PART" (at 0 0 0))
    (symbol "OTHER_OK_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )
  (symbol "TARGET_BROKEN"
    (property "Value" "BROKEN-SELECTED-1" (at 0 0 0))
    (property "epf_pin_metadata" "{broken json" (at 0 0 0))
    (symbol "TARGET_BROKEN_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )
)
""",
        encoding="utf-8",
    )

    try:
        res_ok = link_ecad(
            "acme:TARGET-VALUE-99",
            package_code="SOT23-2",
            kicad_lib=str(sym_val_match),
            global_db=db,
            global_blobs=blobs,
        )
        assert res_ok.ecad_ref.kicad_symbol_ref == "value_match:VARIANT_A"
        assert res_ok.ecad_ref.kicad_pin_count == 2

        with pytest.raises(EcadError, match="Failed to parse KiCad symbol"):
            link_ecad(
                "acme:BROKEN-SELECTED-1",
                package_code="SOT23-2",
                kicad_lib=str(sym_selected_broken),
                global_db=db,
                global_blobs=blobs,
            )
        assert get_ecad_ref(db, "acme:BROKEN-SELECTED-1", "SOT23-2") is None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 8. Verify-BL-A R2 Closure Tests: P1-4 (contradictory EP) & P1-6 (MPN/Value union)
# ---------------------------------------------------------------------------


def test_p1_4_r2_contradictory_numeric_ep_rejected_across_readiness_cli_and_bom_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4 (R2): symbol EP pin 26 vs footprint heatsink pad 25 fails readiness, CLI, and BOM."""
    from epf.bom.audit import audit_bom
    from epf.bom.models import BomDocument, BomLine, RiskFlagCode, RiskSeverity

    epf_home = tmp_path / "epf_home_r2"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no-config.toml"))

    db_path = epf_home / "kb.sqlite"
    blobs = BlobStore(epf_home / "blobs")
    key = "texas_instruments:QFN24_EP_CONTRA"

    def _build_sym_with_ep(sym_name: str, ep_num: str, ep_name: str = "EP") -> str:
        lines = [
            "(kicad_symbol_lib (version 20231120)",
            f'  (symbol "{sym_name}"',
            f'    (property "Value" "{sym_name}" (at 0 0 0))',
            f'    (symbol "{sym_name}_1_1"',
        ]
        for pnum in range(1, 25):
            lines.append(
                f"      (pin bidirectional line (at 0 0 0) (length 2.54) "
                f'(name "P{pnum}") (number "{pnum}"))'
            )
        lines.append(
            f"      (pin power_in line (at 0 0 0) (length 2.54) "
            f'(name "{ep_name}") (number "{ep_num}"))'
        )
        lines.extend(["    )", "  )", ")"])
        return "\n".join(lines) + "\n"

    sym_ep26 = tmp_path / "sym_ep26.kicad_sym"
    sym_ep26.write_text(_build_sym_with_ep("QFN24_EP_CONTRA", "26", "EP"), encoding="utf-8")
    sym_ep25 = tmp_path / "sym_ep25.kicad_sym"
    sym_ep25.write_text(_build_sym_with_ep("QFN24_EP_CONTRA", "25", "EP"), encoding="utf-8")
    sym_ep_named = tmp_path / "sym_ep_named.kicad_sym"
    sym_ep_named.write_text(_build_sym_with_ep("QFN24_EP_CONTRA", "EP", "GND"), encoding="utf-8")

    mod_ep25 = tmp_path / "QFN-24-1EP_25.kicad_mod"
    mod_ep25.write_text(
        _build_qfn_mod(name="QFN-24-1EP_4x4mm", perimeter_pins=24, include_ep=True, ep_name="25"),
        encoding="utf-8",
    )
    step_file = tmp_path / "qfn24_r2.step"
    step_file.write_text(VALID_STEP_CONTENT, encoding="utf-8")

    with Database(db_path) as db:
        db.migrate()
        upsert_pinmap(db, _make_pinmap(key=key, pkg="QFN-24", pin_count=24))

        # 1. Contradictory explicit numeric EP: Symbol 26 (EP) vs Footprint 25 (heatsink)
        res_contra = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_ep26,
            footprint=mod_ep25,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        rep = res_contra.readiness
        assert rep.ready is False
        assert ecad_gate_passed(rep, strict=False) is False
        assert ecad_gate_passed(rep, strict=True) is False
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.severity == "error"
            and f.details.get("check") == "symbol_vs_pinmap"
            for f in rep.findings
        )
        assert any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            and f.severity == "error"
            and f.details.get("check") == "symbol_vs_footprint"
            for f in rep.findings
        )

        # BOM audit emits SYMBOL_PIN_MISMATCH with ERROR severity
        bom = BomDocument(
            project_name="ep-contra-check",
            lines=[
                BomLine(
                    refdes=["U1"],
                    manufacturer="Texas Instruments",
                    mpn="QFN24_EP_CONTRA",
                    package_code="QFN-24",
                    qty_per_board=1,
                )
            ],
        )
        audit = audit_bom(bom, global_db=db)
        sym_flags = [f for f in audit.all_flags if f.code == RiskFlagCode.SYMBOL_PIN_MISMATCH]
        assert sym_flags
        assert all(f.severity == RiskSeverity.ERROR for f in sym_flags)

    # CLI `epf ecad check --strict` exits 3 (GATE_FAIL)
    runner = CliRunner()
    app = _make_cli_app()
    chk_fail = runner.invoke(
        app,
        ["ecad", "check", key, "--package", "QFN-24", "--strict", "--json"],
    )
    assert chk_fail.exit_code == int(ExitCode.GATE_FAIL), chk_fail.stdout
    fail_payload = orjson.loads(chk_fail.stdout)
    assert fail_payload["ok"] is False
    assert any(f["code"] == "SYMBOL_PIN_MISMATCH" for f in fail_payload["data"]["findings"])

    # 2. Matching numeric EP control: Symbol 25 (EP) vs Footprint 25 (heatsink) -> ready / exit 0
    with Database(db_path) as db:
        res_match = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_ep25,
            footprint=mod_ep25,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        assert res_match.readiness.ready is True
        assert ecad_gate_passed(res_match.readiness, strict=True) is True
        assert not any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH for f in res_match.readiness.findings
        )
        assert any(
            f.code == EcadFindingCode.EXPOSED_PAD_TOLERANCE for f in res_match.readiness.findings
        )

    chk_ok_num = runner.invoke(
        app,
        ["ecad", "check", key, "--package", "QFN-24", "--strict", "--json"],
    )
    assert chk_ok_num.exit_code == int(ExitCode.OK), chk_ok_num.stdout

    # 3. Non-numeric symbolic EP control: Symbol EP (GND) vs Footprint 25 -> ready / exit 0
    with Database(db_path) as db:
        res_sym_ep = link_ecad(
            key,
            package_code="QFN-24",
            symbol_path=sym_ep_named,
            footprint=mod_ep25,
            step_path=step_file,
            global_db=db,
            global_blobs=blobs,
        )
        assert res_sym_ep.readiness.ready is True
        assert ecad_gate_passed(res_sym_ep.readiness, strict=True) is True
        assert not any(
            f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH for f in res_sym_ep.readiness.findings
        )

    chk_ok_sym = runner.invoke(
        app,
        ["ecad", "check", key, "--package", "QFN-24", "--strict", "--json"],
    )
    assert chk_ok_sym.exit_code == int(ExitCode.OK), chk_ok_sym.stdout


@pytest.mark.parametrize(
    "broken_competitor_kind",
    [
        "malformed_epf_pin_metadata",
        "unsupported_pin_type",
        "missing_extends_parent",
    ],
)
def test_p1_6_r2_mpn_and_value_union_rejects_competing_value_match(
    tmp_path: Path,
    broken_competitor_kind: str,
) -> None:
    """P1-6 (R2): Red(Value=ABC987) + Green(MPN=ALT123, Value=ABC987) is ambiguous."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    if broken_competitor_kind == "malformed_epf_pin_metadata":
        green_block = """
  (symbol "Green"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "ALT123" (at 0 0 0))
    (property "Value" "ABC987" (at 0 0 0))
    (property "epf_pin_metadata" "{not valid json" (at 0 0 0))
    (symbol "Green_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )"""
    elif broken_competitor_kind == "unsupported_pin_type":
        green_block = """
  (symbol "Green"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "ALT123" (at 0 0 0))
    (property "Value" "ABC987" (at 0 0 0))
    (symbol "Green_1_1"
      (pin bogus_elec_type line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
    )
  )"""
    else:
        green_block = """
  (symbol "Green"
    (extends "MISSING_BASE_SYMBOL")
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "ALT123" (at 0 0 0))
    (property "Value" "ABC987" (at 0 0 0))
  )"""

    sym_file = tmp_path / f"abc987_{broken_competitor_kind}.kicad_sym"
    sym_file.write_text(
        f"""(kicad_symbol_lib (version 20231120)
  (symbol "Red"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "ABC987" (at 0 0 0))
    (symbol "Red_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "2"))
    )
  )
{green_block}
)
""",
        encoding="utf-8",
    )

    try:
        with pytest.raises(EcadError, match="Ambiguous") as exc_info:
            link_ecad(
                "acme:ABC987",
                package_code="SOT23-2",
                kicad_lib=str(sym_file),
                global_db=db,
                global_blobs=blobs,
            )
        msg = str(exc_info.value)
        assert "Red" in msg
        assert "Green" in msg
        assert get_ecad_ref(db, "acme:ABC987", "SOT23-2") is None

        # Explicit :SymbolName control succeeds cleanly
        res_explicit = link_ecad(
            "acme:ABC987",
            package_code="SOT23-2",
            kicad_lib=f"{sym_file}:Red",
            global_db=db,
            global_blobs=blobs,
        )
        assert res_explicit.ecad_ref.kicad_symbol_ref == f"{sym_file.stem}:Red"
        assert res_explicit.ecad_ref.kicad_pin_count == 2
    finally:
        db.close()


def test_p1_6_r2_unique_mpn_and_unique_value_controls_pass(tmp_path: Path) -> None:
    """P1-6 (R2): unique MPN match and unique Value match both resolve deterministically."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    sym_file = tmp_path / "unique_props.kicad_sym"
    sym_file.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "Red"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "ONLY-MPN-1" (at 0 0 0))
    (property "Value" "GENERIC_REG" (at 0 0 0))
    (symbol "Red_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "2"))
    )
  )
  (symbol "Green"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "ALT123" (at 0 0 0))
    (property "Value" "ONLY-VAL-2" (at 0 0 0))
    (symbol "Green_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "2"))
      (pin power_in line (at 0 0 0) (length 2.54) (name "GND") (number "3"))
    )
  )
)
""",
        encoding="utf-8",
    )

    try:
        res_mpn = link_ecad(
            "acme:ONLY-MPN-1",
            package_code="SOT23-2",
            kicad_lib=str(sym_file),
            global_db=db,
            global_blobs=blobs,
        )
        assert res_mpn.ecad_ref.kicad_symbol_ref == "unique_props:Red"
        assert res_mpn.ecad_ref.kicad_pin_count == 2

        res_val = link_ecad(
            "acme:ONLY-VAL-2",
            package_code="SOT23-3",
            kicad_lib=str(sym_file),
            global_db=db,
            global_blobs=blobs,
        )
        assert res_val.ecad_ref.kicad_symbol_ref == "unique_props:Green"
        assert res_val.ecad_ref.kicad_pin_count == 3
    finally:
        db.close()
