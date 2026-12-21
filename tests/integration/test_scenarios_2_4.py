"""Integration tests for Stress-Test Scenarios 2 & 4 (docs/SPEC.md §14).

- Scenario 2: 1.8 V logic-level MOSFET enrichment loop (UNKNOWN_SPEC -> locate -> slice ->
  quote-verified spec put -> PASS <= 0.025 ohm; high-RDS(on) candidate -> FAIL).
- Scenario 4: USB-C ESD conflict detection (Cj <= 0.5 pF; disagreeing distributor_api 0.3 pF
  vs. datasheet_verified 0.65 pF both persist, has_conflict=True surfaces in list_conflicts
  & spec get, and spec verify resolves cleanly while preserving audit history).
"""

from __future__ import annotations

import json
from pathlib import Path

import pymupdf
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.datasheet_cmd import register_datasheet_commands
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    LifecycleStatus,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.silicon_truth.pdf_indexer import (
    fetch_datasheet,
    index_datasheet,
    locate_in_datasheet,
    slice_datasheet,
)
from epf.silicon_truth.specs import SpecService


def _evaluate_max_scalar_constraint(
    *,
    db: Database,
    subject_key: str,
    attr_key: str,
    conditions_json: dict[str, float],
    max_allowed: float,
    min_trust: SourceTier = SourceTier.DATASHEET_VERIFIED,
) -> tuple[ConstraintVerdict, list[str]]:
    """Three-valued constraint evaluator mirroring docs/SPEC.md §5.5."""
    group = db.get_claim_group(
        subject_key,
        attr_key,
        scope=Scope.GLOBAL,
        conditions_json=conditions_json,
    )
    if group.has_conflict:
        return (
            ConstraintVerdict.UNKNOWN_SPEC,
            [f"Unresolved SPEC_CONFLICT on {subject_key} {attr_key}; run `epf spec verify`."],
        )
    claim = group.effective_at_min_trust(min_trust)
    if claim is None:
        return (
            ConstraintVerdict.UNKNOWN_SPEC,
            [
                f"Missing {attr_key}@{conditions_json} at trust >= {min_trust.value}; "
                f"run `epf datasheet locate {subject_key} 'RDS(on)'`."
            ],
        )
    val = float(claim.value_json["value"])
    return (ConstraintVerdict.PASS if val <= max_allowed else ConstraintVerdict.FAIL, [])


def _build_mosfet_datasheet(path: Path, *, mpn: str, rds_1v8_mohm: int) -> Path:
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (50, 72),
        f"{mpn} — 20 V N-Channel Logic-Level MOSFET\n1 Features\n1.8 V gate-drive rated",
        fontsize=12,
    )

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((50, 60), "2 Electrical Characteristics (TJ = 25 degC)", fontsize=14)
    col_xs = [50, 150, 330, 420, 500, 560]
    row_ys = [95, 125, 155, 185]
    rows = [
        ["Parameter", "Test Conditions", "Min", "Typ", "Max"],
        ["VGS(th)", "VDS = VGS, ID = 250 uA", "0.45 V", "0.7 V", "0.95 V"],
        [
            "RDS(on)",
            "VGS = 1.8 V, ID = 1.0 A",
            "-",
            f"{rds_1v8_mohm - 4} mohm",
            f"{rds_1v8_mohm} mohm",
        ],
    ]
    for y in row_ys:
        p2.draw_line((col_xs[0], y), (col_xs[-1], y), width=0.8)
    for x in col_xs:
        p2.draw_line((x, row_ys[0]), (x, row_ys[-1]), width=0.8)
    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            p2.insert_text((col_xs[c_idx] + 5, row_ys[r_idx] + 18), cell, fontsize=9)

    doc.set_toc(
        [
            [1, "1 Features", 1],
            [1, "2 Electrical Characteristics", 2],
        ]
    )
    doc.save(str(path))
    doc.close()
    return path


def _build_esd_datasheet(path: Path) -> Path:
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (50, 72),
        "TPD4E05U06-ESD High-Speed USB-C ESD Protection Diode\n"
        "IEC 61000-4-2 Contact +-15 kV, Air +-15 kV",
        fontsize=12,
    )
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text(
        (50, 72),
        "6.5 Electrical Characteristics\n"
        "Line capacitance VIO = 0 V; f = 1 MHz, I/O to GND: 0.65 pF typical\n"
        "Reverse standoff voltage VRWM: 5.5 V max\n"
        "Breakdown voltage VBR: 6.8 V min\n"
        "Clamping voltage VCLAMP at IPP = 1 A: 11.5 V typ",
        fontsize=11,
    )
    doc.set_toc([[1, "6.5 Electrical Characteristics", 2]])
    doc.save(str(path))
    doc.close()
    return path


def test_scenario_2_1v8_mosfet_enrichment_loop(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """Scenario 2: UNKNOWN_SPEC -> locate -> slice -> quote-verified spec put -> PASS <= 0.025 Ω."""
    good_pdf = _build_mosfet_datasheet(
        tmp_path / "good_mosfet.pdf", mpn="DMG2302UK-1V8", rds_1v8_mohm=18
    )
    high_rds_pdf = _build_mosfet_datasheet(
        tmp_path / "high_rds_mosfet.pdf", mpn="BSS138-1V8", rds_1v8_mohm=85
    )

    sha_good, _, _ = fetch_datasheet(good_pdf, tmp_blobs, db=tmp_db)
    sha_high, _, _ = fetch_datasheet(high_rds_pdf, tmp_blobs, db=tmp_db)

    good_part = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="diodes_inc",
            manufacturer_display="Diodes Incorporated",
            mpn_norm="DMG2302UK-1V8",
            mpn_display="DMG2302UK-1V8",
            base_electrical_key="diodes_inc:DMG2302UK-1V8",
            category="mosfets_bjts",
            lifecycle_status=LifecycleStatus.ACTIVE,
            package_code="SOT-23-3",
            primary_datasheet_sha256=sha_good,
        )
    )
    high_part = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="onsemi",
            manufacturer_display="onsemi",
            mpn_norm="BSS138-1V8",
            mpn_display="BSS138-1V8",
            base_electrical_key="onsemi:BSS138-1V8",
            category="mosfets_bjts",
            lifecycle_status=LifecycleStatus.ACTIVE,
            package_code="SOT-23-3",
            primary_datasheet_sha256=sha_high,
        )
    )

    # Distributor only reports RDS(on) at 4.5 V; 1.8 V spec is initially UNKNOWN_SPEC!
    SpecService.put_specs(
        [
            SpecClaim(
                subject_key=good_part.base_electrical_key,
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.012, "unit": "ohm"},
                conditions_json={"vgs_v": 4.5},
                source_tier=SourceTier.DISTRIBUTOR_API,
                source_ref=SourceRef(provider="digikey"),
                extractor_id="digikey-v4",
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        category_id="mosfets_bjts",
    )

    verdict_before, hints_before = _evaluate_max_scalar_constraint(
        db=tmp_db,
        subject_key=good_part.base_electrical_key,
        attr_key="rds_on_ohm",
        conditions_json={"vgs_v": 1.8},
        max_allowed=0.025,
    )
    assert verdict_before == ConstraintVerdict.UNKNOWN_SPEC
    assert any("datasheet locate" in h for h in hints_before)

    # Enrichment loop: index -> locate -> slice -> quote-verified spec put.
    index_datasheet(
        tmp_db,
        tmp_blobs,
        sha_good,
        part_id=good_part.part_id,
        subject_key=good_part.base_electrical_key,
    )
    loc = locate_in_datasheet(tmp_db, sha_good, "RDS(on) 1.8 V")
    assert loc.hits
    target_page = loc.hits[0].page_num
    assert target_page == 2
    assert loc.hits[0].section_hint == "2 Electrical Characteristics"

    sliced = slice_datasheet(tmp_db, tmp_blobs, sha_good, [target_page], dpi=200)
    assert len(sliced.pages) == 1
    assert sliced.pages[0].png_sha256 is not None
    assert tmp_blobs.exists(sliced.pages[0].png_sha256)
    assert len(sliced.pages[0].tables) >= 1

    put_good = SpecService.put_specs(
        [
            SpecClaim(
                subject_key=good_part.base_electrical_key,
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 18, "unit": "mohm"},
                conditions_json={"vgs_v": "1.8 V"},
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                source_ref=SourceRef(source_doc_sha256=sha_good, page_num=target_page),
                verbatim_quote="RDS(on) VGS = 1.8 V, ID = 1.0 A - 14 mΩ 18 mΩ",
                extractor_id="agent-tier2",
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        require_verified=True,
        category_id="mosfets_bjts",
    )
    assert put_good.items[0].promoted_to_verified is True
    assert put_good.items[0].claim.source_tier == SourceTier.DATASHEET_VERIFIED
    assert put_good.items[0].claim.verification_status == VerificationStatus.CROSS_CHECKED

    # Re-evaluate constraint: DMG2302UK-1V8 is now PASS (0.018 <= 0.025 ohm).
    verdict_after, _ = _evaluate_max_scalar_constraint(
        db=tmp_db,
        subject_key=good_part.base_electrical_key,
        attr_key="rds_on_ohm",
        conditions_json={"vgs_v": 1.8},
        max_allowed=0.025,
    )
    assert verdict_after == ConstraintVerdict.PASS

    # High-RDS(on) candidate (85 mohm) enriches cleanly and evaluates to FAIL.
    index_datasheet(
        tmp_db,
        tmp_blobs,
        sha_high,
        part_id=high_part.part_id,
        subject_key=high_part.base_electrical_key,
    )
    put_high = SpecService.put_specs(
        [
            SpecClaim(
                subject_key=high_part.base_electrical_key,
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.085, "unit": "ohm"},
                conditions_json={"vgs_v": 1.8},
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                source_ref=SourceRef(source_doc_sha256=sha_high, page_num=2),
                verbatim_quote="RDS(on) VGS = 1.8 V, ID = 1.0 A - 81 mohm 85 mohm",
                extractor_id="agent-tier2",
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        require_verified=True,
        category_id="mosfets_bjts",
    )
    assert put_high.items[0].claim.source_tier == SourceTier.DATASHEET_VERIFIED
    verdict_high, _ = _evaluate_max_scalar_constraint(
        db=tmp_db,
        subject_key=high_part.base_electrical_key,
        attr_key="rds_on_ohm",
        conditions_json={"vgs_v": 1.8},
        max_allowed=0.025,
    )
    assert verdict_high == ConstraintVerdict.FAIL


def test_scenario_4_usbc_esd_conflict_detection_and_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 4: USB-C ESD distributor (0.3 pF) vs datasheet (0.65 pF) conflict & resolution."""
    epf_home = tmp_path / "epf_home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))

    esd_pdf = _build_esd_datasheet(tmp_path / "tpd4e05u06.pdf")
    db = Database(epf_home / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(epf_home / "blobs")

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    try:
        sha_esd, _, _ = fetch_datasheet(esd_pdf, blobs, db=db)
        esd_part = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPD4E05U06DQAR",
                mpn_display="TPD4E05U06DQAR",
                base_electrical_key="texas_instruments:TPD4E05U06",
                category="diodes_tvs",
                lifecycle_status=LifecycleStatus.ACTIVE,
                primary_datasheet_sha256=sha_esd,
            )
        )
        index_datasheet(
            db,
            blobs,
            sha_esd,
            part_id=esd_part.part_id,
            subject_key=esd_part.base_electrical_key,
        )

        # 1. Distributor API reports optimistic Cj = 0.3 pF (would falsely pass <= 0.5 pF).
        dist_res = SpecService.put_specs(
            [
                SpecClaim(
                    subject_key=esd_part.base_electrical_key,
                    attr_key="capacitance_j_f",
                    value_type=ValueType.SCALAR,
                    value_json={"value": 0.3e-12, "unit": "F"},
                    conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=SourceRef(provider="digikey"),
                    extractor_id="digikey-v4",
                )
            ],
            db=db,
            blobs=blobs,
            category_id="diodes_tvs",
        )
        dist_claim_id = dist_res.items[0].claim.claim_id

        # 2. Quote-verified datasheet claim reports Cj = 0.65 pF.
        ds_res = SpecService.put_specs(
            [
                SpecClaim(
                    subject_key=esd_part.base_electrical_key,
                    attr_key="capacitance_j_f",
                    value_type=ValueType.SCALAR,
                    value_json={"value": 0.65, "unit": "pF"},
                    conditions_json={"vdc_v": 0.0, "freq_hz": "1 MHz"},
                    source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                    source_ref=SourceRef(source_doc_sha256=sha_esd, page_num=2),
                    verbatim_quote=(
                        "Line capacitance VIO = 0 V; f = 1 MHz, I/O to GND: 0.65 pF typical"
                    ),
                    extractor_id="agent-tier2",
                )
            ],
            db=db,
            blobs=blobs,
            require_verified=True,
            category_id="diodes_tvs",
        )
        ds_claim_id = ds_res.items[0].claim.claim_id
        assert ds_res.items[0].claim.source_tier == SourceTier.DATASHEET_VERIFIED
        assert ds_res.has_conflicts is True

        # 3. Both claims persist active and conflict surfaces in list_conflicts, spec get, & CLI.
        conflicts = SpecService.list_conflicts(db, subject_key=esd_part.base_electrical_key)
        assert len(conflicts) == 1
        assert conflicts[0].has_conflict is True
        assert {c.claim_id for c in conflicts[0].active_claims} == {dist_claim_id, ds_claim_id}

        groups = SpecService.get_specs(esd_part.base_electrical_key, global_db=db)
        assert len(groups) == 1
        assert groups[0].has_conflict is True
        assert len(groups[0].active_claims) == 2

        # Under unresolved conflict, 3-valued gate refuses silent pass (UNKNOWN_SPEC).
        verdict_conflict, _ = _evaluate_max_scalar_constraint(
            db=db,
            subject_key=esd_part.base_electrical_key,
            attr_key="capacitance_j_f",
            conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
            max_allowed=0.5e-12,
        )
        assert verdict_conflict == ConstraintVerdict.UNKNOWN_SPEC

        r_conf_cli = runner.invoke(
            test_app, ["spec", "conflicts", "TPD4E05U06DQAR", "--strict", "--json"]
        )
        assert r_conf_cli.exit_code == 3
        assert json.loads(r_conf_cli.stdout)["data"]["conflict_count"] == 1

        r_get_strict = runner.invoke(
            test_app, ["spec", "get", "TPD4E05U06DQAR", "--strict", "--json"]
        )
        assert r_get_strict.exit_code == 3

        # 4. Resolve via CLI `spec verify` accepting datasheet_verified claim, preserving history.
        r_verify = runner.invoke(
            test_app,
            [
                "spec",
                "verify",
                ds_claim_id,
                "--accept",
                "--note",
                "Confirmed 0.65 pF on datasheet p2; rejects distributor 0.3 pF typo.",
                "--json",
            ],
        )
        assert r_verify.exit_code == 0, r_verify.stdout
        verified_group = json.loads(r_verify.stdout)["data"]
        assert verified_group["has_conflict"] is False
        assert len(verified_group["active_claims"]) == 1
        assert verified_group["active_claims"][0]["claim_id"] == ds_claim_id
        assert verified_group["active_claims"][0]["verification_status"] == "human_verified"
        assert len(verified_group["claims"]) == 2

        # Rejected distributor claim is preserved in audit history with superseded_by link.
        superseded = db.get_claim(dist_claim_id)
        assert superseded is not None
        assert superseded.superseded_by == ds_claim_id
        assert superseded.is_active is False

        # Conflicts cleared; --strict now exits 0; constraint now deterministically FAILS <= 0.5 pF.
        assert SpecService.list_conflicts(db, subject_key=esd_part.base_electrical_key) == []
        r_clean = runner.invoke(
            test_app, ["spec", "conflicts", "TPD4E05U06DQAR", "--strict", "--json"]
        )
        assert r_clean.exit_code == 0

        verdict_resolved, _ = _evaluate_max_scalar_constraint(
            db=db,
            subject_key=esd_part.base_electrical_key,
            attr_key="capacitance_j_f",
            conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
            max_allowed=0.5e-12,
        )
        assert verdict_resolved == ConstraintVerdict.FAIL
    finally:
        db.close()
