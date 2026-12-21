"""Unit tests for SpecService 3-part anti-hallucination guard, conflicts, and CLI wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pymupdf
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.datasheet_cmd import register_datasheet_commands
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.silicon_truth.pdf_indexer import fetch_datasheet, index_datasheet
from epf.silicon_truth.pdf_normalize import CORRUPTED_PDF_CMAP_FLAG
from epf.silicon_truth.specs import (
    SpecService,
    SpecVerificationError,
    _infer_db_scope,
    infer_db_scope,
)


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _create_spec_pdf(path: Path, pages: list[str]) -> Path:
    doc = _new_pdf()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 72), text, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def _make_datasheet_claim(
    *,
    subject_key: str,
    attr_key: str,
    value_json: dict[str, Any],
    doc_sha256: str,
    page_num: int,
    verbatim_quote: str,
    conditions_json: dict[str, Any] | None = None,
    source_tier: SourceTier = SourceTier.DATASHEET_LLM_UNVERIFIED,
    scope: Scope = Scope.GLOBAL,
) -> SpecClaim:
    return SpecClaim(
        scope=scope,
        subject_key=subject_key,
        attr_key=attr_key,
        value_type=ValueType.SCALAR,
        value_json=value_json,
        conditions_json=conditions_json or {},
        source_tier=source_tier,
        source_ref=SourceRef(source_doc_sha256=doc_sha256, page_num=page_num),
        verbatim_quote=verbatim_quote,
        extractor_id="agent-tier2",
    )


def test_put_specs_promotes_verified_quote_and_auto_indexes(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _create_spec_pdf(
        tmp_path / "mosfet.pdf",
        [
            "Page 1 overview",
            "Electrical Characteristics\nRDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
        ],
    )
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    # Intentionally do NOT call index_datasheet yet; put_specs should auto-index from blobs.

    claim = _make_datasheet_claim(
        subject_key="vishay:SI2302",
        attr_key="rds_on_ohm",
        value_json={"value": 18, "unit": "mohm"},  # non-canonical unit normalized to SI ohm
        conditions_json={"vgs_v": "1800 mV", "id_a": "1 A"},
        doc_sha256=sha,
        page_num=2,
        verbatim_quote="RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mΩ max",
    )
    result = SpecService.put_specs([claim], db=tmp_db, blobs=tmp_blobs, require_verified=True)

    assert len(result.items) == 1
    item = result.items[0]
    assert item.promoted_to_verified is True
    assert item.downgraded is False
    assert item.claim.source_tier == SourceTier.DATASHEET_VERIFIED
    assert item.claim.verification_status == VerificationStatus.CROSS_CHECKED
    assert item.claim.value_json == {"value": pytest.approx(0.018), "unit": "ohm"}
    assert item.claim.conditions_json == {"id_a": 1.0, "vgs_v": 1.8}


def test_put_specs_downgrades_or_rejects_bad_quote(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _create_spec_pdf(
        tmp_path / "mosfet.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 4.5 V: 45 mohm max"],
    )
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    bad_claim = _make_datasheet_claim(
        subject_key="vishay:SI2302",
        attr_key="rds_on_ohm",
        value_json={"value": 0.012, "unit": "ohm"},
        conditions_json={"vgs_v": 1.8},
        doc_sha256=sha,
        page_num=1,
        verbatim_quote="RDS(on) VGS = 1.8 V: 12 mohm max",
        source_tier=SourceTier.DATASHEET_VERIFIED,  # Attempted premature verification
    )

    # require_verified=True rejects cleanly without writing to DB.
    with pytest.raises(SpecVerificationError) as exc_info:
        SpecService.put_specs([bad_claim], db=tmp_db, blobs=tmp_blobs, require_verified=True)
    assert exc_info.value.code == "QUOTE_NOT_FOUND"
    assert SpecService.get_specs("vishay:SI2302", global_db=tmp_db) == []

    # require_verified=False downgrades to DATASHEET_LLM_UNVERIFIED with warning & hint.
    res = SpecService.put_specs([bad_claim], db=tmp_db, blobs=tmp_blobs, require_verified=False)
    assert res.items[0].downgraded is True
    assert res.items[0].claim.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert res.items[0].claim.verification_status == VerificationStatus.UNVERIFIED
    assert res.warnings
    assert res.enrich_hints


def test_put_specs_corrupted_cmap_downgrades_with_png_slice_hint(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _create_spec_pdf(
        tmp_path / "corrupt.pdf",
        ["Electrical Table\nRDS(on) VGS = 4.5 V 65 m(cid:2) max"],
    )
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    claim = _make_datasheet_claim(
        subject_key="onsemi:NTD18N06L",
        attr_key="rds_on_ohm",
        value_json={"value": 0.065, "unit": "ohm"},
        conditions_json={"vgs_v": 4.5},
        doc_sha256=sha,
        page_num=1,
        verbatim_quote="RDS(on) VGS = 4.5 V 65 mΩ max",
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )

    with pytest.raises(SpecVerificationError) as exc_info:
        SpecService.put_specs([claim], db=tmp_db, blobs=tmp_blobs, require_verified=True)
    assert exc_info.value.code == CORRUPTED_PDF_CMAP_FLAG

    res = SpecService.put_specs([claim], db=tmp_db, blobs=tmp_blobs, require_verified=False)
    assert res.items[0].downgraded is True
    assert res.items[0].claim.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert any(CORRUPTED_PDF_CMAP_FLAG in w for w in res.warnings)
    assert any("--dpi 200" in h for h in res.enrich_hints)


def test_put_specs_rejects_physics_invariant_violations_and_invalid_units(
    tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    # 1. Invalid unit rejected.
    bad_unit = SpecClaim(
        subject_key="ti:TPS62840",
        attr_key="max_height_m",
        value_type=ValueType.SCALAR,
        value_json={"value": 1.0, "unit": "furlongs"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        extractor_id="test",
    )
    with pytest.raises(SpecVerificationError) as exc_u:
        SpecService.put_specs([bad_unit], db=tmp_db, blobs=tmp_blobs)
    assert exc_u.value.code == "INVALID_UNIT"

    # 2. Physics violation: temp_min_c >= temp_max_c submitted in same batch.
    t_min = SpecClaim(
        subject_key="ti:TPS62840",
        attr_key="temp_min_c",
        value_type=ValueType.SCALAR,
        value_json={"value": 125.0, "unit": "C"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        extractor_id="test",
    )
    t_max = SpecClaim(
        subject_key="ti:TPS62840",
        attr_key="temp_max_c",
        value_type=ValueType.SCALAR,
        value_json={"value": -40.0, "unit": "C"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        extractor_id="test",
    )
    with pytest.raises(SpecVerificationError) as exc_p:
        SpecService.put_specs([t_min, t_max], db=tmp_db, blobs=tmp_blobs)
    assert exc_p.value.code == "PHYSICS_INVARIANT_VIOLATION"
    assert SpecService.get_specs("ti:TPS62840", global_db=tmp_db) == []

    # 3. Physics violation: TVS vrwm_v >= vbr_v and inductor i_sat_a <= 0.
    bad_isat = SpecClaim(
        subject_key="wurth:IND1",
        attr_key="i_sat_a",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.0, "unit": "A"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        extractor_id="test",
    )
    with pytest.raises(SpecVerificationError) as exc_i:
        SpecService.put_specs([bad_isat], db=tmp_db, blobs=tmp_blobs)
    assert exc_i.value.code == "PHYSICS_INVARIANT_VIOLATION"


def test_conflict_retention_overlay_and_resolution(tmp_path: Path, tmp_blobs: BlobStore) -> None:
    global_db = Database(tmp_path / "global.sqlite")
    global_db.migrate()
    project_db = Database(tmp_path / "project.sqlite")
    project_db.migrate()
    try:
        # Baseline distributor & structured claims are seeded via db.insert_claim (not spec put).
        c_dist = SpecClaim(
            subject_key="ti:TPD4E05U06",
            attr_key="capacitance_j_f",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.3e-12, "unit": "F"},
            conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
            source_tier=SourceTier.DISTRIBUTOR_API,
            source_ref=SourceRef(provider="digikey"),
            extractor_id="digikey-v4",
        )
        global_db.insert_claim(c_dist)

        pdf_path = _create_spec_pdf(
            tmp_path / "esd.pdf",
            ["Line capacitance VIO = 2.5 V; f = 1 MHz 0.65 pF"],
        )
        sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=global_db)
        c_ds = _make_datasheet_claim(
            subject_key="ti:TPD4E05U06",
            attr_key="capacitance_j_f",
            value_json={"value": 0.65e-12, "unit": "F"},
            conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
            doc_sha256=sha,
            page_num=1,
            verbatim_quote="Line capacitance VIO = 2.5 V; f = 1 MHz 0.65 pF",
        )
        put_res = SpecService.put_specs(
            [c_ds], db=global_db, blobs=tmp_blobs, category_id="diodes_tvs"
        )
        assert put_res.has_conflicts is True

        conflicts = SpecService.list_conflicts(global_db, subject_key="ti:TPD4E05U06")
        assert len(conflicts) == 1
        assert len(conflicts[0].active_claims) == 2

        # Project overlay overrides global KB cleanly.
        c_proj = SpecClaim(
            scope=Scope.PROJECT,
            subject_key="ti:TPD4E05U06",
            attr_key="capacitance_j_f",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.55e-12, "unit": "F"},
            conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
            source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            source_ref=SourceRef(provider="vendor_nda_char"),
            extractor_id="vendor-lab",
        )
        project_db.insert_claim(c_proj)
        merged = SpecService.get_specs("ti:TPD4E05U06", global_db=global_db, project_db=project_db)
        assert len(merged) == 1
        assert merged[0].scope == Scope.PROJECT
        assert merged[0].effective_claim is not None
        assert merged[0].effective_claim.value_json["value"] == pytest.approx(0.55e-12)

        # Resolve global conflict keeping full audit history.
        resolved = SpecService.verify_spec(
            global_db,
            put_res.items[0].claim.claim_id,
            note="Datasheet table supersedes distributor listing.",
        )
        assert resolved.has_conflict is False
        assert len(resolved.active_claims) == 1
        assert len(resolved.claims) == 2
        assert SpecService.list_conflicts(global_db, subject_key="ti:TPD4E05U06") == []
    finally:
        global_db.close()
        project_db.close()


def test_cli_datasheet_and_spec_commands_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf_home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)

    pdf_path = _create_spec_pdf(
        tmp_path / "cli_ds.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 1.8 V 18 mohm max"],
    )

    # Seed a part in global DB.
    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="vishay",
                manufacturer_display="Vishay",
                mpn_norm="SI2302CLI",
                mpn_display="SI2302CLI",
                base_electrical_key="vishay:SI2302CLI",
                category="mosfets_bjts",
            )
        )

    runner = CliRunner()

    r_fetch = runner.invoke(
        test_app,
        ["datasheet", "fetch", str(pdf_path), "--mpn", "SI2302CLI", "--json"],
    )
    assert r_fetch.exit_code == 0, r_fetch.stdout
    sha = json.loads(r_fetch.stdout)["data"]["sha256"]

    r_idx = runner.invoke(test_app, ["datasheet", "index", "SI2302CLI", "--json"])
    assert r_idx.exit_code == 0, r_idx.stdout

    r_loc = runner.invoke(test_app, ["datasheet", "locate", "SI2302CLI", "RDS(on)", "--json"])
    assert r_loc.exit_code == 0, r_loc.stdout
    assert json.loads(r_loc.stdout)["data"]["hits"][0]["page_num"] == 1

    r_slice = runner.invoke(
        test_app, ["datasheet", "slice", "SI2302CLI", "--pages", "1", "--dpi", "150", "--json"]
    )
    assert r_slice.exit_code == 0, r_slice.stdout
    assert json.loads(r_slice.stdout)["data"]["pages"][0]["png_sha256"] is not None

    # Bad quote under --require-verified returns exit code 2.
    bad_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.010, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": sha, "page_num": 1},
            "verbatim_quote": "hallucinated quote 10 mohm",
            "extractor_id": "cli-test",
        }
    )
    r_bad = runner.invoke(
        test_app,
        ["spec", "put", "SI2302CLI", "--claims", bad_payload, "--require-verified", "--json"],
    )
    assert r_bad.exit_code == 2

    # Valid quote succeeds and promotes to datasheet_verified.
    good_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.018, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8},
            "source_tier": "datasheet_llm_unverified",
            "source_ref": {"source_doc_sha256": sha, "page_num": 1},
            "verbatim_quote": "RDS(on) VGS = 1.8 V 18 mohm max",
            "extractor_id": "cli-test",
        }
    )
    r_good = runner.invoke(
        test_app,
        ["spec", "put", "SI2302CLI", "--claims", good_payload, "--require-verified", "--json"],
    )
    assert r_good.exit_code == 0, r_good.stdout
    assert json.loads(r_good.stdout)["data"]["items"][0]["promoted_to_verified"] is True

    # Conflicting analytical claim -> put --strict and conflicts --strict exit 3.
    est_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.050, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8},
            "source_tier": "analytical_estimate",
            "source_ref": {"provider": "estimate"},
            "extractor_id": "est-v1",
        }
    )
    r_est = runner.invoke(
        test_app, ["spec", "put", "SI2302CLI", "--claims", est_payload, "--strict", "--json"]
    )
    assert r_est.exit_code == 3

    r_conf = runner.invoke(test_app, ["spec", "conflicts", "SI2302CLI", "--strict", "--json"])
    assert r_conf.exit_code == 3


def test_put_specs_enforces_tier_trust_and_strips_human_verified(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-A2: Reject disallowed source tiers, strip human_verified, enforce require_verified."""
    pdf_path = _create_spec_pdf(
        tmp_path / "trust.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 1.8 V 18 mohm max"],
    )
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    # 1. Disallowed tiers rejected at service layer.
    for bad_tier in (
        SourceTier.MANUFACTURER_STRUCTURED,
        SourceTier.UPSTREAM_REPO_VERIFIED,
        SourceTier.DISTRIBUTOR_API,
    ):
        claim = SpecClaim(
            subject_key="vishay:SI2302",
            attr_key="rds_on_ohm",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.018, "unit": "ohm"},
            source_tier=bad_tier,
            source_ref=SourceRef(provider="spoofed"),
            verification_status=VerificationStatus.HUMAN_VERIFIED,
            extractor_id="spoof",
        )
        with pytest.raises(SpecVerificationError) as exc_info:
            SpecService.put_specs([claim], db=tmp_db, blobs=tmp_blobs)
        assert exc_info.value.code == "DISALLOWED_SOURCE_TIER"

    # 2. Caller HUMAN_VERIFIED is ALWAYS stripped (both analytical and verified datasheet claims).
    est_claim = SpecClaim(
        subject_key="vishay:SI2302",
        attr_key="rds_on_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.020, "unit": "ohm"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        extractor_id="spoof",
    )
    # Analytical estimate cannot satisfy require_verified=True.
    with pytest.raises(SpecVerificationError) as exc_req:
        SpecService.put_specs([est_claim], db=tmp_db, blobs=tmp_blobs, require_verified=True)
    assert exc_req.value.code == "UNVERIFIED_SOURCE_TIER"

    est_res = SpecService.put_specs([est_claim], db=tmp_db, blobs=tmp_blobs)
    assert est_res.items[0].claim.verification_status == VerificationStatus.UNVERIFIED

    ds_claim = _make_datasheet_claim(
        subject_key="vishay:SI2302",
        attr_key="rds_on_ohm",
        value_json={"value": 0.018, "unit": "ohm"},
        doc_sha256=sha,
        page_num=1,
        verbatim_quote="RDS(on) VGS = 1.8 V 18 mohm max",
        source_tier=SourceTier.DATASHEET_VERIFIED,
    ).model_copy(update={"verification_status": VerificationStatus.HUMAN_VERIFIED})
    ds_res = SpecService.put_specs([ds_claim], db=tmp_db, blobs=tmp_blobs, require_verified=True)
    assert ds_res.items[0].claim.source_tier == SourceTier.DATASHEET_VERIFIED
    assert ds_res.items[0].claim.verification_status == VerificationStatus.CROSS_CHECKED

    # 3. CLI also rejects manufacturer_structured + human_verified with exit code 2.
    epf_home = tmp_path / "epf_home_trust"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    spoof_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.001, "unit": "ohm"},
            "source_tier": "manufacturer_structured",
            "source_ref": {"provider": "spoof"},
            "verification_status": "human_verified",
            "extractor_id": "attacker",
        }
    )
    r_spoof = runner.invoke(
        test_app, ["spec", "put", "vishay:SI2302", "--claims", spoof_payload, "--json"]
    )
    assert r_spoof.exit_code == 2
    assert json.loads(r_spoof.stdout)["data"]["code"] == "DISALLOWED_SOURCE_TIER"


def test_put_specs_rejects_short_and_value_mismatched_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-A3: 'V' quote and mismatched-value quote are rejected even with --require-verified."""
    epf_home = tmp_path / "epf_home_val"
    monkeypatch.setenv("EPF_HOME", str(epf_home))

    pdf_path = _create_spec_pdf(
        tmp_path / "val.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 1.8 V 18 mohm max"],
    )
    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    r_fetch = runner.invoke(test_app, ["datasheet", "fetch", str(pdf_path), "--json"])
    assert r_fetch.exit_code == 0, r_fetch.stdout
    sha = json.loads(r_fetch.stdout)["data"]["sha256"]

    # 1-char quote "V" appears on page, but MUST be rejected with exit code 2.
    short_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.0005, "unit": "ohm"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": sha, "page_num": 1},
            "verbatim_quote": "V",
            "extractor_id": "attacker",
        }
    )
    r_short = runner.invoke(
        test_app,
        ["spec", "put", "vishay:SI2302", "--claims", short_payload, "--require-verified", "--json"],
    )
    assert r_short.exit_code == 2
    assert json.loads(r_short.stdout)["data"]["code"] == "QUOTE_VALUE_MISMATCH"

    # Substantive quote from page with 18 mohm MUST reject fabricated 0.0005 ohm claim.
    mismatch_payload = json.dumps(
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.0005, "unit": "ohm"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": sha, "page_num": 1},
            "verbatim_quote": "RDS(on) VGS = 1.8 V 18 mohm max",
            "extractor_id": "attacker",
        }
    )
    r_mismatch = runner.invoke(
        test_app,
        [
            "spec",
            "put",
            "vishay:SI2302",
            "--claims",
            mismatch_payload,
            "--require-verified",
            "--json",
        ],
    )
    assert r_mismatch.exit_code == 2
    assert json.loads(r_mismatch.stdout)["data"]["code"] == "QUOTE_VALUE_MISMATCH"

    # Without --require-verified, mismatched claim downgrades to datasheet_llm_unverified.
    r_down = runner.invoke(
        test_app,
        ["spec", "put", "vishay:SI2302", "--claims", mismatch_payload, "--json"],
    )
    assert r_down.exit_code == 0, r_down.stdout
    down_data = json.loads(r_down.stdout)["data"]
    assert down_data["items"][0]["promoted_to_verified"] is False
    assert down_data["items"][0]["downgraded"] is True
    assert down_data["items"][0]["claim"]["source_tier"] == "datasheet_llm_unverified"
    assert down_data["items"][0]["claim"]["verification_status"] == "unverified"
    assert any("QUOTE_VALUE_MISMATCH" in w for w in down_data["warnings"])

    # P2-A4 CLI regression: huge range and >20 pages rejected with exit code 2.
    r_huge = runner.invoke(
        test_app, ["datasheet", "slice", sha, "--pages", "1-2000000000", "--json"]
    )
    assert r_huge.exit_code == 2
    r_cap = runner.invoke(test_app, ["datasheet", "slice", sha, "--pages", "1-25", "--json"])
    assert r_cap.exit_code == 2


def test_scope_mismatch_and_no_global_kb_creation_on_readonly_or_project_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3-A6 & P3-A7: No global kb.sqlite on read-only/project ops; reject scope mismatch."""
    epf_home = tmp_path / "epf_home_clean"
    project_root = tmp_path / "proj_clean"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    global_kb = epf_home / "kb.sqlite"
    assert not global_kb.exists()

    # Read-only commands must NOT create $EPF_HOME/kb.sqlite.
    r_get = runner.invoke(
        test_app, ["spec", "get", "vishay:SI2302", "--project-root", str(project_root), "--json"]
    )
    assert r_get.exit_code == 0, r_get.stdout
    assert not global_kb.exists()

    r_conf = runner.invoke(
        test_app, ["spec", "conflicts", "--project-root", str(project_root), "--json"]
    )
    assert r_conf.exit_code == 0, r_conf.stdout
    assert not global_kb.exists()

    r_loc_missing = runner.invoke(
        test_app,
        [
            "datasheet",
            "locate",
            "MISSING_MPN",
            "RDS(on)",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_loc_missing.exit_code == 2
    assert not global_kb.exists()

    # Project-scoped fetch/index/locate/slice/put must NOT create $EPF_HOME/kb.sqlite.
    pdf_path = _create_spec_pdf(
        tmp_path / "proj_only.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 1.8 V 18 mohm max"],
    )
    r_fetch = runner.invoke(
        test_app,
        [
            "datasheet",
            "fetch",
            str(pdf_path),
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_fetch.exit_code == 0, r_fetch.stdout
    sha = json.loads(r_fetch.stdout)["data"]["sha256"]
    assert not global_kb.exists()

    r_idx = runner.invoke(
        test_app,
        [
            "datasheet",
            "index",
            sha,
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_idx.exit_code == 0, r_idx.stdout
    assert not global_kb.exists()

    r_loc = runner.invoke(
        test_app,
        ["datasheet", "locate", sha, "RDS(on)", "--project-root", str(project_root), "--json"],
    )
    assert r_loc.exit_code == 0, r_loc.stdout
    assert not global_kb.exists()

    r_slice = runner.invoke(
        test_app,
        [
            "datasheet",
            "slice",
            sha,
            "--pages",
            "1",
            "--no-png",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_slice.exit_code == 0, r_slice.stdout
    assert not global_kb.exists()

    # P3-A7: Claim scope mismatch rejected with SCOPE_MISMATCH (exit code 2), no global KB created.
    wrong_scope_payload = json.dumps(
        {
            "scope": "global",
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.018, "unit": "ohm"},
            "source_tier": "datasheet_llm_unverified",
            "source_ref": {"source_doc_sha256": sha, "page_num": 1},
            "verbatim_quote": "RDS(on) VGS = 1.8 V 18 mohm max",
            "extractor_id": "agent-tier2",
        }
    )
    r_mismatch = runner.invoke(
        test_app,
        [
            "spec",
            "put",
            "nda:PART1",
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--claims",
            wrong_scope_payload,
            "--json",
        ],
    )
    assert r_mismatch.exit_code == 2
    assert json.loads(r_mismatch.stdout)["data"]["code"] == "SCOPE_MISMATCH"
    assert not global_kb.exists()

    # Service-layer SCOPE_MISMATCH check (project claim targeting global DB).
    g_db = Database(tmp_path / "svc_global" / "kb.sqlite")
    g_db.migrate()
    g_blobs = BlobStore(tmp_path / "svc_global" / "blobs")
    try:
        proj_claim = SpecClaim(
            scope=Scope.PROJECT,
            subject_key="nda:PART1",
            attr_key="rds_on_ohm",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.018, "unit": "ohm"},
            source_tier=SourceTier.ANALYTICAL_ESTIMATE,
            source_ref=SourceRef(provider="estimate"),
            extractor_id="agent-tier2",
        )
        with pytest.raises(SpecVerificationError) as exc_scope:
            SpecService.put_specs([proj_claim], db=g_db, blobs=g_blobs)
        assert exc_scope.value.code == "SCOPE_MISMATCH"
    finally:
        g_db.close()


def test_analytical_estimate_quote_citation_promotion_contract(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """FU-010: analytical_estimate promotes iff cited datasheet quote verifies cleanly."""
    pdf_path = _create_spec_pdf(
        tmp_path / "fu010.pdf",
        ["Electrical Characteristics\nRDS(on) VGS = 1.8 V 18 mohm max"],
    )
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    # 1. Without source_doc_sha256: stays analytical_estimate / unverified.
    plain_est = SpecClaim(
        subject_key="vishay:FU010A",
        attr_key="rds_on_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.020, "unit": "ohm"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="estimate"),
        extractor_id="fu010-test",
    )
    res_plain = SpecService.put_specs([plain_est], db=tmp_db, blobs=tmp_blobs)
    assert res_plain.items[0].promoted_to_verified is False
    assert res_plain.items[0].downgraded is False
    assert res_plain.items[0].claim.source_tier == SourceTier.ANALYTICAL_ESTIMATE
    assert res_plain.items[0].claim.verification_status == VerificationStatus.UNVERIFIED

    # 2. With valid source_doc_sha256 + matching verbatim quote: promotes to datasheet_verified.
    cited_ok = _make_datasheet_claim(
        subject_key="vishay:FU010B",
        attr_key="rds_on_ohm",
        value_json={"value": 0.018, "unit": "ohm"},
        doc_sha256=sha,
        page_num=1,
        verbatim_quote="RDS(on) VGS = 1.8 V 18 mohm max",
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
    )
    res_ok = SpecService.put_specs([cited_ok], db=tmp_db, blobs=tmp_blobs, require_verified=True)
    assert res_ok.items[0].promoted_to_verified is True
    assert res_ok.items[0].claim.source_tier == SourceTier.DATASHEET_VERIFIED
    assert res_ok.items[0].claim.verification_status == VerificationStatus.CROSS_CHECKED

    # 3. With source_doc_sha256 + non-matching quote: downgrades to datasheet_llm_unverified.
    cited_bad = _make_datasheet_claim(
        subject_key="vishay:FU010C",
        attr_key="rds_on_ohm",
        value_json={"value": 0.018, "unit": "ohm"},
        doc_sha256=sha,
        page_num=1,
        verbatim_quote="Nonexistent fabricated quote 18 mohm",
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
    )
    res_bad = SpecService.put_specs([cited_bad], db=tmp_db, blobs=tmp_blobs, require_verified=False)
    assert res_bad.items[0].promoted_to_verified is False
    assert res_bad.items[0].downgraded is True
    assert res_bad.items[0].claim.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert res_bad.items[0].claim.verification_status == VerificationStatus.UNVERIFIED


def test_fu022_infer_db_scope_public_and_prevalidate_claim_parity(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """FU-022: Public infer_db_scope + alias, and SpecService.prevalidate_claim parity."""
    assert _infer_db_scope is infer_db_scope

    proj_dir = tmp_path / "proj" / ".epf"
    proj_dir.mkdir(parents=True)
    with (
        Database(proj_dir / "local.sqlite") as proj_db,
        Database(tmp_path / "global_dir" / "kb.sqlite") as glob_db,
        Database(tmp_path / "custom.sqlite") as custom_db,
    ):
        assert infer_db_scope(proj_db) == Scope.PROJECT
        assert infer_db_scope(glob_db) == Scope.GLOBAL
        assert infer_db_scope(custom_db) is None

    # Valid claim normalizes SI unit, conditions, lowercase attr_key, and strips HUMAN_VERIFIED
    # without touching any database.
    valid = SpecClaim(
        scope=Scope.GLOBAL,
        subject_key="vishay:SI2302",
        attr_key="  RDS_ON_OHM  ",
        value_type=ValueType.SCALAR,
        value_json={"value": 18, "unit": "mohm"},
        conditions_json={"vgs_v": "1800 mV"},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=SourceRef(provider="test"),
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        extractor_id="test",
    )
    prevalidated = SpecService.prevalidate_claim(valid, expected_scope=Scope.GLOBAL)
    assert prevalidated.attr_key == "rds_on_ohm"
    assert prevalidated.value_json == {"value": pytest.approx(0.018), "unit": "ohm"}
    assert prevalidated.conditions_json == {"vgs_v": 1.8}
    assert prevalidated.verification_status == VerificationStatus.UNVERIFIED

    # Parity cases: every pre-physics SpecVerificationError code raised by put_specs
    # must be caught with the exact same code by SpecService.prevalidate_claim.
    invalid_cases: list[tuple[str, SpecClaim, Scope | None]] = [
        (
            "DISALLOWED_SOURCE_TIER",
            SpecClaim(
                subject_key="vishay:P1",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.02, "unit": "ohm"},
                source_tier=SourceTier.DISTRIBUTOR_API,
                source_ref=SourceRef(provider="digikey"),
                extractor_id="test",
            ),
            Scope.GLOBAL,
        ),
        (
            "SCOPE_MISMATCH",
            SpecClaim(
                scope=Scope.PROJECT,
                subject_key="nda:P2",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.02, "unit": "ohm"},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
            ),
            Scope.GLOBAL,
        ),
        (
            "INVALID_ATTR_KEY",
            SpecClaim.model_construct(
                scope=Scope.GLOBAL,
                subject_key="vishay:P3",
                attr_key="   ",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.02, "unit": "ohm"},
                conditions_json={},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
                verification_status=VerificationStatus.UNVERIFIED,
                confidence=0.5,
            ),
            Scope.GLOBAL,
        ),
        (
            "INVALID_PAYLOAD",
            SpecClaim.model_construct(
                scope=Scope.GLOBAL,
                subject_key="vishay:P4",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"unit": "ohm"},
                conditions_json={},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
                verification_status=VerificationStatus.UNVERIFIED,
                confidence=0.5,
            ),
            Scope.GLOBAL,
        ),
        (
            "INVALID_CONDITION",
            SpecClaim(
                subject_key="vishay:P5",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.02, "unit": "ohm"},
                conditions_json={"vgs_v": "10 MHz"},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
            ),
            Scope.GLOBAL,
        ),
        (
            "INVALID_UNIT",
            SpecClaim(
                subject_key="vishay:P6",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 10.0, "unit": "furlongs"},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
            ),
            Scope.GLOBAL,
        ),
        (
            "INVALID_UNIT",
            SpecClaim(
                subject_key="vishay:P7",
                attr_key="vgs_th_v",
                value_type=ValueType.RANGE,
                value_json={"min": 0.5, "max": 1.2, "unit": "cubits"},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="test",
            ),
            Scope.GLOBAL,
        ),
    ]

    for expected_code, bad_claim, expected_scope in invalid_cases:
        with pytest.raises(SpecVerificationError) as put_exc:
            SpecService.put_specs(
                [bad_claim],
                db=tmp_db,
                blobs=tmp_blobs,
                target_scope=expected_scope,
            )
        with pytest.raises(SpecVerificationError) as pre_exc:
            SpecService.prevalidate_claim(bad_claim, expected_scope=expected_scope)
        assert put_exc.value.code == expected_code
        assert pre_exc.value.code == put_exc.value.code
