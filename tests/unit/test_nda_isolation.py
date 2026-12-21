"""Unit tests for strict NDA / project-local isolation and explicit public promotion."""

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
from epf.core.db import Database, resolve_project_blobs_dir, resolve_project_db_path
from epf.core.models import (
    CanonicalPart,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.silicon_truth.nda import add_custom_part, load_merged_part, promote_part
from epf.silicon_truth.pdf_indexer import extract_page_tables, locate_in_datasheet
from epf.silicon_truth.specs import SpecService


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _make_nda_pdf(path: Path) -> Path:
    doc = _new_pdf()
    page = doc.new_page(width=595, height=842)
    page.insert_text(
        (50, 72),
        "CONFIDENTIAL NDA CELLULAR MODEM MODEM-X99\n"
        "RF TX Peak Current: 1.8 A at VBAT = 3.8 V\n"
        "Package: LGA-144",
        fontsize=11,
    )
    # Draw a simple 2-row ruled table so datasheet_tables copy is exercised on promote.
    col_xs = [50, 220, 380]
    row_ys = [150, 180, 210]
    for y in row_ys:
        page.draw_line((col_xs[0], y), (col_xs[-1], y), width=0.8)
    for x in col_xs:
        page.draw_line((x, row_ys[0]), (x, row_ys[-1]), width=0.8)
    page.insert_text((55, 170), "Rail", fontsize=9)
    page.insert_text((225, 170), "Voltage", fontsize=9)
    page.insert_text((55, 200), "VBAT_RF", fontsize=9)
    page.insert_text((225, 200), "3.8 V", fontsize=9)
    doc.save(str(path))
    doc.close()
    return path


def _count_rows(db: Database, table: str) -> int:
    row = db.connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    assert row is not None
    return int(row["n"])


def test_add_custom_part_project_scope_zero_global_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_home = tmp_path / "global_epf"
    project_root = tmp_path / "open_phone_hw"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(global_home))

    global_db = Database(global_home / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(global_home / "blobs")

    nda_pdf = _make_nda_pdf(tmp_path / "nda_modem.pdf")

    try:
        res = add_custom_part(
            project_root,
            manufacturer="Confidential RF Corp",
            mpn="MODEM-X99-NDA",
            datasheet_path=nda_pdf,
            category="rf_frontend",
            package_code="LGA-144",
            description="Confidential 5G modem under NDA",
            scope=Scope.PROJECT,
            global_db=global_db,
            global_blobs=global_blobs,
        )

        assert res.part.scope == Scope.PROJECT
        assert res.part.is_custom_nda is True
        assert res.part.primary_datasheet_sha256 is not None
        assert res.indexed_datasheet is not None
        assert res.indexed_datasheet.page_count == 1

        # Verify ZERO rows and ZERO blobs leaked into global KB / global blobs!
        for table in (
            "parts",
            "blobs",
            "datasheet_documents",
            "datasheet_pages",
            "datasheet_tables",
            "spec_claims",
        ):
            assert _count_rows(global_db, table) == 0, f"Leaked row into global.{table}"
        global_blobs_path = global_home / "blobs"
        assert not global_blobs_path.exists() or list(global_blobs_path.rglob("*")) == []

        # Verify artifacts exist strictly inside <project_root>/.epf/.
        proj_db_path = resolve_project_db_path(project_root)
        proj_blobs_dir = resolve_project_blobs_dir(project_root)
        assert proj_db_path.is_file()
        proj_blobs = BlobStore(proj_blobs_dir)
        assert proj_blobs.exists(res.part.primary_datasheet_sha256)

        # Merged read returns project-local part transparently over global KB.
        with Database(proj_db_path) as project_db:
            merged = load_merged_part("MODEM-X99-NDA", global_db=global_db, project_db=project_db)
            assert merged is not None
            assert merged.is_custom_nda is True
            assert merged.scope == Scope.PROJECT

            # Global-only read does NOT see project part.
            assert load_merged_part("MODEM-X99-NDA", global_db=global_db) is None

            # Even if global KB has a part with the same MPN, project_local takes precedence.
            global_db.upsert_part(
                CanonicalPart(
                    manufacturer_norm=res.part.manufacturer_norm,
                    manufacturer_display=res.part.manufacturer_display,
                    mpn_norm=res.part.mpn_norm,
                    mpn_display=res.part.mpn_display,
                    base_electrical_key=res.part.base_electrical_key,
                    description="Public placeholder",
                    scope=Scope.GLOBAL,
                    is_custom_nda=False,
                )
            )
            overlaid = load_merged_part("MODEM-X99-NDA", global_db=global_db, project_db=project_db)
            assert overlaid is not None
            assert overlaid.scope == Scope.PROJECT
            assert overlaid.description == "Confidential 5G modem under NDA"
    finally:
        global_db.close()


def test_promote_part_requires_confirm_public_and_copies_all_artifacts(tmp_path: Path) -> None:
    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "nda_modem.pdf")

    try:
        added = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-MODEM-5G",
            datasheet_path=nda_pdf,
            category="rf_frontend",
            package_code="LGA-144",
            scope=Scope.PROJECT,
        )
        doc_sha = added.part.primary_datasheet_sha256
        assert doc_sha is not None

        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            # Extract a table and insert two claims (one resolved over the other) in project DB.
            tables = extract_page_tables(proj_blobs, proj_db, doc_sha, [1])
            assert len(tables) >= 1

            c1 = SpecClaim(
                scope=Scope.PROJECT,
                subject_key=added.part.base_electrical_key,
                attr_key="tx_peak_current_a",
                value_type=ValueType.SCALAR,
                value_json={"value": 1.8, "unit": "A"},
                conditions_json={"vbat_v": 3.8},
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                source_ref=SourceRef(source_doc_sha256=doc_sha, page_num=1),
                verbatim_quote="RF TX Peak Current: 1.8 A at VBAT = 3.8 V",
                extractor_id="agent-tier2",
            )
            c2 = SpecClaim(
                scope=Scope.PROJECT,
                subject_key=added.part.base_electrical_key,
                attr_key="tx_peak_current_a",
                value_type=ValueType.SCALAR,
                value_json={"value": 2.2, "unit": "A"},
                conditions_json={"vbat_v": 3.8},
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                source_ref=SourceRef(provider="estimate"),
                extractor_id="est-v1",
            )
            r1 = SpecService.put_specs([c1], db=proj_db, blobs=proj_blobs, require_verified=True)
            SpecService.put_specs([c2], db=proj_db, blobs=proj_blobs)
            SpecService.verify_spec(
                proj_db, r1.items[0].claim.claim_id, note="Verified against NDA datasheet."
            )

            # 1. Refuses without confirm_public=True and leaves global KB completely untouched.
            with pytest.raises(PermissionError, match="confirm_public"):
                promote_part(
                    "ACME-MODEM-5G",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=False,
                )
            assert _count_rows(global_db, "parts") == 0
            assert not global_blobs.exists(doc_sha)

            # 2. Succeeds with confirm_public=True and copies part/blob/doc/pages/tables/claims.
            promoted = promote_part(
                "ACME-MODEM-5G",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert promoted.part.scope == Scope.GLOBAL
            assert promoted.part.is_custom_nda is False
            assert doc_sha in promoted.copied_blobs
            assert doc_sha in promoted.copied_docs
            assert promoted.copied_tables >= 1
            assert promoted.copied_claims == 2

            assert global_blobs.exists(doc_sha)
            assert global_blobs.verify_blob(doc_sha) is True

            # FTS5 index in global DB is immediately searchable.
            loc = locate_in_datasheet(global_db, doc_sha, "Peak Current")
            assert loc.hits and loc.hits[0].page_num == 1

            # Claims in global DB retain scope=GLOBAL and supersession audit history.
            global_groups = SpecService.get_specs(
                added.part.base_electrical_key, global_db=global_db
            )
            assert len(global_groups) == 1
            assert global_groups[0].scope == Scope.GLOBAL
            assert global_groups[0].has_conflict is False
            assert len(global_groups[0].active_claims) == 1
            assert len(global_groups[0].claims) == 2
        finally:
            proj_db.close()
    finally:
        global_db.close()


def test_cli_part_add_custom_and_promote_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "global_home"
    project_root = tmp_path / "proj"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)

    nda_pdf = _make_nda_pdf(tmp_path / "cli_nda.pdf")
    runner = CliRunner()

    r_add = runner.invoke(
        test_app,
        [
            "part",
            "add-custom",
            "--manufacturer",
            "Secret Semi",
            "--mpn",
            "SEC-9000",
            "--datasheet",
            str(nda_pdf),
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_add.exit_code == 0, r_add.stdout
    add_data = json.loads(r_add.stdout)["data"]
    assert add_data["part"]["scope"] == "project"
    assert add_data["part"]["is_custom_nda"] is True
    assert not (epf_home / "kb.sqlite").exists()

    # Promote without --confirm-public fails with exit code 3 (GATE_FAIL).
    r_deny = runner.invoke(
        test_app,
        ["part", "promote", "SEC-9000", "--project-root", str(project_root), "--json"],
    )
    assert r_deny.exit_code == 3
    assert not (epf_home / "kb.sqlite").exists()

    # Promote with --confirm-public succeeds (exit code 0).
    r_ok = runner.invoke(
        test_app,
        [
            "part",
            "promote",
            "SEC-9000",
            "--confirm-public",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_ok.exit_code == 0, r_ok.stdout
    ok_data = json.loads(r_ok.stdout)["data"]
    assert ok_data["part"]["scope"] == "global"
    assert ok_data["part"]["is_custom_nda"] is False
    assert (epf_home / "kb.sqlite").is_file()


def test_promote_part_copies_curves_sim_models_and_blobs(tmp_path: Path) -> None:
    """FU-021: promote_part copies behavioral_curves, simulation_models, and linked blobs."""
    from epf.silicon_truth.curves import (
        CurveType,
        SimulationModelType,
        evaluate_curve,
        import_curve_csv,
        link_simulation_model,
        list_curves,
        list_simulation_models,
    )

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "nda_pmic.pdf")

    curve_csv = tmp_path / "nda_psrr.csv"
    curve_csv.write_text("Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n", encoding="utf-8")
    spice_file = tmp_path / "nda_pmic.lib"
    spice_file.write_text(".SUBCKT ACME_PMIC 1 2\nR1 1 2 10\n.ENDS\n", encoding="utf-8")

    try:
        added = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-PMIC-42",
            datasheet_path=nda_pdf,
            category="power_ics",
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            p_curve = import_curve_csv(
                proj_db,
                proj_blobs,
                added.part.base_electrical_key,
                curve_csv,
                curve_type=CurveType.PSRR_VS_FREQ,
                package_code="QFN-24",
                source_vendor="acme",
                scope=Scope.PROJECT,
            )
            p_model = link_simulation_model(
                proj_db,
                proj_blobs,
                added.part.base_electrical_key,
                SimulationModelType.SPICE,
                spice_file,
                package_code="QFN-24",
                scope=Scope.PROJECT,
            )
            assert p_curve.source_blob_sha256 is not None

            # Refused without confirm_public=True -> zero leakage to global KB/blobs
            with pytest.raises(PermissionError, match="confirm_public"):
                promote_part(
                    "ACME-PMIC-42",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=False,
                )
            assert _count_rows(global_db, "behavioral_curves") == 0
            assert _count_rows(global_db, "simulation_models") == 0
            assert not global_blobs.exists(p_curve.source_blob_sha256)
            assert not global_blobs.exists(p_model.blob_sha256)

            # Promoted with confirm_public=True -> copies curves, models, and all blobs
            promoted = promote_part(
                "ACME-PMIC-42",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert promoted.copied_curves == 1
            assert promoted.copied_models == 1
            assert p_curve.source_blob_sha256 in promoted.copied_blobs
            assert p_model.blob_sha256 in promoted.copied_blobs
            assert global_blobs.verify_blob(p_curve.source_blob_sha256) is True
            assert global_blobs.verify_blob(p_model.blob_sha256) is True

            g_curves = list_curves(global_db, added.part.base_electrical_key, scope=Scope.GLOBAL)
            assert len(g_curves) == 1
            assert g_curves[0].curve_id == p_curve.curve_id
            assert g_curves[0].scope == Scope.GLOBAL
            assert evaluate_curve(g_curves[0], 1000.0).value == pytest.approx(72.0)

            g_models = list_simulation_models(
                global_db, added.part.base_electrical_key, scope=Scope.GLOBAL
            )
            assert len(g_models) == 1
            assert g_models[0].model_id == p_model.model_id
            assert g_models[0].scope == Scope.GLOBAL
            assert g_models[0].blob_sha256 == p_model.blob_sha256

            # Re-promoting is idempotent
            repromoted = promote_part(
                "ACME-PMIC-42",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert repromoted.copied_curves == 0
            assert repromoted.copied_models == 0
            assert _count_rows(global_db, "behavioral_curves") == 1
            assert _count_rows(global_db, "simulation_models") == 1
        finally:
            proj_db.close()
    finally:
        global_db.close()
