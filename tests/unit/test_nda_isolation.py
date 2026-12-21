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
    utc_now,
)
from epf.silicon_truth.nda import (
    PromotePartResult,
    add_custom_part,
    load_merged_part,
    promote_part,
)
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
            assert repromoted.copied_blobs == []
            assert _count_rows(global_db, "behavioral_curves") == 1
            assert _count_rows(global_db, "simulation_models") == 1
        finally:
            proj_db.close()
    finally:
        global_db.close()


# ---------------------------------------------------------------------------
# Verify-BL-A R1 Closure Tests: P1-1 (NDA payload guards) & P1-2 (Atomicity)
# ---------------------------------------------------------------------------


def _all_blob_files(blobs: BlobStore) -> set[str]:
    if not blobs.root.exists():
        return set()
    return {p.name for p in blobs.root.rglob("*") if p.is_file()}


def _snapshot_global_counts(db: Database) -> dict[str, int]:
    return {
        table: _count_rows(db, table)
        for table in (
            "parts",
            "blobs",
            "datasheet_documents",
            "datasheet_pages",
            "datasheet_tables",
            "spec_claims",
            "behavioral_curves",
            "simulation_models",
        )
    }


@pytest.mark.parametrize(
    "leak_kind",
    [
        "curve_csv_private_path",
        "curve_metadata_nested_key_private_path",
        "curve_metadata_nested_val_private_path",
        "curve_conditions_nested_private_path",
        "curve_source_vendor_private_path",
        "curve_csv_unrelated_project_digest",
        "curve_metadata_unrelated_project_digest",
        "model_blob_private_path",
        "model_filename_private_path",
        "model_source_url_private_path",
        "model_conditions_nested_private_path",
        "model_metadata_nested_key_private_path",
        "model_blob_unrelated_project_digest",
        "model_metadata_unrelated_project_digest",
    ],
)
def test_p1_1_promote_part_blocks_nda_paths_and_unrelated_project_digests(
    tmp_path: Path,
    leak_kind: str,
) -> None:
    """P1-1: promote_part rejects private paths and unrelated project digests before any write."""
    import orjson

    from epf.silicon_truth.curves import (
        CurveType,
        SimulationModelType,
        import_curve_csv,
        link_simulation_model,
    )

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "target_nda.pdf")
    other_pdf = _make_nda_pdf(tmp_path / "other_nda.pdf")
    # Make other_pdf distinct bytes so its SHA-256 differs from target_nda.pdf
    other_pdf.write_bytes(other_pdf.read_bytes() + b"\n%other-nda-part\n")

    try:
        other = add_custom_part(
            project_root,
            manufacturer="OtherSecret",
            mpn="OTHER-NDA-999",
            datasheet_path=other_pdf,
            scope=Scope.PROJECT,
        )
        other_sha = other.part.primary_datasheet_sha256
        assert other_sha is not None

        target = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-LEAK-TEST",
            datasheet_path=nda_pdf,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            csv_body = "Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n"
            if leak_kind == "curve_csv_private_path":
                csv_body = "# Exported from /Users/alice/secret_nda/bench.csv\n" + csv_body
            elif leak_kind == "curve_csv_unrelated_project_digest":
                csv_body = f"# Derived from {other_sha}\n" + csv_body
            csv_path = tmp_path / "psrr.csv"
            csv_path.write_text(csv_body, encoding="utf-8")

            curve = import_curve_csv(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                csv_path,
                curve_type=CurveType.PSRR_VS_FREQ,
                package_code="QFN-24",
                source_vendor=(
                    "/Users/alice/secret_vendor"
                    if leak_kind == "curve_source_vendor_private_path"
                    else "acme"
                ),
                scope=Scope.PROJECT,
            )

            spice_body = ".SUBCKT ACME_LEAK 1 2\nR1 1 2 10\n.ENDS\n"
            if leak_kind == "model_blob_private_path":
                spice_body = "* Source: /Users/alice/nda_models/secret.lib\n" + spice_body
            elif leak_kind == "model_blob_unrelated_project_digest":
                spice_body = f"* See NDA doc {other_sha}\n" + spice_body
            spice_path = tmp_path / "acme_leak.lib"
            spice_path.write_text(spice_body, encoding="utf-8")

            model = link_simulation_model(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                SimulationModelType.SPICE,
                spice_path,
                package_code="QFN-24",
                source_url=(
                    "file:///Users/alice/nda/secret.lib"
                    if leak_kind == "model_source_url_private_path"
                    else "https://vendor.example/models/acme.lib"
                ),
                scope=Scope.PROJECT,
            )

            # Inject nested metadata/condition/filename leaks directly into project_db
            pconn = proj_db.connection
            if leak_kind == "curve_metadata_nested_key_private_path":
                pconn.execute(
                    "UPDATE behavioral_curves SET metadata_json = ? WHERE curve_id = ?",
                    (
                        orjson.dumps({"outer": {"/Users/alice/nda/key.csv": "ok"}}).decode(),
                        curve.curve_id,
                    ),
                )
            elif leak_kind == "curve_metadata_nested_val_private_path":
                pconn.execute(
                    "UPDATE behavioral_curves SET metadata_json = ? WHERE curve_id = ?",
                    (
                        orjson.dumps({"outer": {"note": "~/nda/private.csv"}}).decode(),
                        curve.curve_id,
                    ),
                )
            elif leak_kind == "curve_conditions_nested_private_path":
                pconn.execute(
                    "UPDATE behavioral_curves SET conditions_json = ? WHERE curve_id = ?",
                    (
                        orjson.dumps({"nested": {"bench": "../nda_bench/run1"}}).decode(),
                        curve.curve_id,
                    ),
                )
            elif leak_kind == "curve_metadata_unrelated_project_digest":
                pconn.execute(
                    "UPDATE behavioral_curves SET metadata_json = ? WHERE curve_id = ?",
                    (
                        orjson.dumps({"refs": [{"doc": other_sha}]}).decode(),
                        curve.curve_id,
                    ),
                )
            elif leak_kind == "model_filename_private_path":
                pconn.execute(
                    "UPDATE simulation_models SET filename = ? WHERE model_id = ?",
                    ("/Users/alice/nda/model.lib", model.model_id),
                )
            elif leak_kind == "model_conditions_nested_private_path":
                pconn.execute(
                    "UPDATE simulation_models SET conditions_json = ? WHERE model_id = ?",
                    (
                        orjson.dumps({"env": {"cfg": ".epf/secret.cfg"}}).decode(),
                        model.model_id,
                    ),
                )
            elif leak_kind == "model_metadata_nested_key_private_path":
                pconn.execute(
                    "UPDATE simulation_models SET metadata_json = ? WHERE model_id = ?",
                    (
                        orjson.dumps({"meta": {"/tmp/private_nda/path": 1}}).decode(),
                        model.model_id,
                    ),
                )
            elif leak_kind == "model_metadata_unrelated_project_digest":
                pconn.execute(
                    "UPDATE simulation_models SET metadata_json = ? WHERE model_id = ?",
                    (
                        orjson.dumps({"links": {other_sha: "sibling"}}).decode(),
                        model.model_id,
                    ),
                )
            pconn.commit()

            before_counts = _snapshot_global_counts(global_db)
            before_blobs = _all_blob_files(global_blobs)

            with pytest.raises(PermissionError):
                promote_part(
                    "ACME-LEAK-TEST",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=True,
                )

            # Zero writes to global DB or global blobs!
            assert _snapshot_global_counts(global_db) == before_counts
            assert _all_blob_files(global_blobs) == before_blobs
        finally:
            proj_db.close()
    finally:
        global_db.close()


def test_p1_1_promote_part_allows_self_linked_promoted_digest(tmp_path: Path) -> None:
    """P1-1: curves/models citing the promoted part's OWN linked digest succeed on promote."""
    from epf.silicon_truth.curves import (
        CurveType,
        SimulationModelType,
        import_curve_csv,
        link_simulation_model,
    )

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "self_nda.pdf")

    try:
        target = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-SELF-REF",
            datasheet_path=nda_pdf,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        own_sha = target.part.primary_datasheet_sha256
        assert own_sha is not None

        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            csv_path = tmp_path / "self_ref.csv"
            csv_path.write_text(
                f"# Datasheet {own_sha}\nFreq [Hz],PSRR [dB]\n100,80.0\n10000,60.0\n",
                encoding="utf-8",
            )
            import_curve_csv(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                csv_path,
                curve_type=CurveType.PSRR_VS_FREQ,
                package_code="QFN-24",
                source_vendor="acme",
                scope=Scope.PROJECT,
            )
            spice_path = tmp_path / "self_ref.lib"
            spice_path.write_text(
                f"* Matches datasheet {own_sha}\n.SUBCKT ACME_SELF 1 2\nR1 1 2 10\n.ENDS\n",
                encoding="utf-8",
            )
            link_simulation_model(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                SimulationModelType.SPICE,
                spice_path,
                package_code="QFN-24",
                metadata_json={"datasheet_sha": own_sha},
                scope=Scope.PROJECT,
            )

            res = promote_part(
                "ACME-SELF-REF",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert res.copied_curves == 1
            assert res.copied_models == 1
            assert own_sha in res.copied_blobs
        finally:
            proj_db.close()
    finally:
        global_db.close()


@pytest.mark.parametrize("prepopulated", [False, True])
@pytest.mark.parametrize(
    "probe",
    [
        "invalid_curve_row",
        "invalid_model_row",
        "missing_curve_blob",
        "corrupt_model_blob",
        "mid_tx_sqlite_failure",
    ],
)
def test_p1_2_promote_part_integrity_validation_and_full_atomicity(
    tmp_path: Path,
    prepopulated: bool,
    probe: str,
) -> None:
    """P1-2: all 5 failure probes leave global DB & global blobs completely unchanged."""
    import sqlite3

    from epf.core.blobs import BlobError
    from epf.silicon_truth.curves import (
        CurveError,
        CurveType,
        SimulationModelType,
        import_curve_csv,
        link_simulation_model,
    )

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "atomic_nda.pdf")

    csv_path = tmp_path / "atomic_psrr.csv"
    csv_path.write_text("Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n", encoding="utf-8")
    spice_path = tmp_path / "atomic_model.lib"
    spice_path.write_text(".SUBCKT ATOMIC_IC 1 2\nR1 1 2 10\n.ENDS\n", encoding="utf-8")

    shared_bytes = b"shared-existing-global-blob-payload"
    shared_sha: str | None = None

    try:
        if prepopulated:
            # Pre-populate global store with an existing part AND a shared blob that will
            # also be referenced by the promoted part's datasheet/model when applicable.
            global_db.upsert_part(
                CanonicalPart(
                    manufacturer_norm="existing_co",
                    manufacturer_display="Existing Co",
                    mpn_norm="EXIST-001",
                    mpn_display="EXIST-001",
                    base_electrical_key="existing_co:EXIST-001",
                    scope=Scope.GLOBAL,
                    is_custom_nda=False,
                )
            )
            # Pre-store the exact SPICE bytes in global_blobs when not testing corrupt_model_blob,
            # or a separate shared blob so preexisting_global_blobs preservation is always tested!
            pre_rec = global_blobs.put_bytes(shared_bytes)
            shared_sha = pre_rec.sha256
            global_db.register_blob(
                sha256=pre_rec.sha256,
                size_bytes=pre_rec.size_bytes,
                rel_path=pre_rec.rel_path,
                media_type="text/plain",
                scope=Scope.GLOBAL,
            )
            if probe == "mid_tx_sqlite_failure":
                # Also pre-store the CSV blob in global_blobs to verify rollback NEVER unlinks
                # preexisting shared blobs while unlinking newly written ones (PDF & SPICE)!
                csv_rec = global_blobs.put_bytes(csv_path.read_bytes())
                global_db.register_blob(
                    sha256=csv_rec.sha256,
                    size_bytes=csv_rec.size_bytes,
                    rel_path=csv_rec.rel_path,
                    media_type="text/csv",
                    scope=Scope.GLOBAL,
                )

        target = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-ATOMIC-1",
            datasheet_path=nda_pdf,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            curve = import_curve_csv(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                csv_path,
                curve_type=CurveType.PSRR_VS_FREQ,
                package_code="QFN-24",
                source_vendor="acme",
                scope=Scope.PROJECT,
            )
            model = link_simulation_model(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                SimulationModelType.SPICE,
                spice_path,
                package_code="QFN-24",
                scope=Scope.PROJECT,
            )
            assert curve.source_blob_sha256 is not None

            expected_exc: type[BaseException]
            if probe == "invalid_curve_row":
                proj_db.connection.execute(
                    "UPDATE behavioral_curves SET x_unit = 'kHz' WHERE curve_id = ?",
                    (curve.curve_id,),
                )
                proj_db.connection.commit()
                expected_exc = CurveError
            elif probe == "invalid_model_row":
                proj_db.connection.execute(
                    "UPDATE simulation_models SET blob_sha256 = 'not-a-sha' WHERE model_id = ?",
                    (model.model_id,),
                )
                proj_db.connection.commit()
                expected_exc = CurveError
            elif probe == "missing_curve_blob":
                proj_blobs.get_path(curve.source_blob_sha256).unlink()
                expected_exc = BlobError
            elif probe == "corrupt_model_blob":
                proj_blobs.get_path(model.blob_sha256).write_bytes(b"corrupted-spice-bytes")
                expected_exc = BlobError
            elif probe == "mid_tx_sqlite_failure":
                # Fail inside the SQLite transaction AFTER parts, blobs, docs, and curves
                # have already been inserted inside BEGIN IMMEDIATE!
                global_db.connection.execute(
                    """
                    CREATE TRIGGER fail_sim_model_insert
                    BEFORE INSERT ON simulation_models
                    BEGIN
                        SELECT RAISE(ABORT, 'injected mid-tx failure');
                    END;
                    """
                )
                expected_exc = sqlite3.IntegrityError
            else:
                raise AssertionError(f"Unknown probe {probe}")

            before_counts = _snapshot_global_counts(global_db)
            before_blobs = _all_blob_files(global_blobs)

            with pytest.raises(expected_exc):
                promote_part(
                    "ACME-ATOMIC-1",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=True,
                )

            assert _snapshot_global_counts(global_db) == before_counts
            assert _all_blob_files(global_blobs) == before_blobs
            assert global_db.find_part_by_mpn("acme_silicon", "ACME-ATOMIC-1") is None
            if shared_sha is not None:
                assert global_blobs.verify_blob(shared_sha) is True
            if prepopulated and probe == "mid_tx_sqlite_failure":
                assert global_blobs.verify_blob(curve.source_blob_sha256) is True
                assert not global_blobs.exists(model.blob_sha256)
                assert target.part.primary_datasheet_sha256 is not None
                assert not global_blobs.exists(target.part.primary_datasheet_sha256)
        finally:
            proj_db.close()
    finally:
        global_db.close()


def test_p1_2_promote_part_accepts_blob_already_verified_in_global_store(tmp_path: Path) -> None:
    """P1-2: if a referenced blob is absent from project_blobs but verified in global_blobs, OK."""
    from epf.silicon_truth.curves import CurveType, import_curve_csv

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "shared_ds.pdf")
    csv_path = tmp_path / "shared_psrr.csv"
    csv_path.write_text("Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n", encoding="utf-8")

    try:
        target = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-SHARED-BLOB",
            datasheet_path=nda_pdf,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            curve = import_curve_csv(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                csv_path,
                curve_type=CurveType.PSRR_VS_FREQ,
                package_code="QFN-24",
                source_vendor="acme",
                scope=Scope.PROJECT,
            )
            assert curve.source_blob_sha256 is not None
            # Move curve blob into global_blobs only (remove from project_blobs)
            global_blobs.put_bytes(proj_blobs.read_bytes(curve.source_blob_sha256))
            proj_blobs.get_path(curve.source_blob_sha256).unlink()

            res = promote_part(
                "ACME-SHARED-BLOB",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert res.copied_curves == 1
            assert curve.source_blob_sha256 not in res.copied_blobs
            assert target.part.primary_datasheet_sha256 in res.copied_blobs
            assert global_blobs.verify_blob(curve.source_blob_sha256) is True
        finally:
            proj_db.close()
    finally:
        global_db.close()


# ---------------------------------------------------------------------------
# Verify-BL-A R2 Closure Tests: P1-1 (blob_meta_map), P1-R2-1, P1-R2-2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sibling_provenance_kind", ["private_file_url", "unrelated_project_digest"]
)
def test_p1_1_r2_shared_blob_meta_map_provenance_blocks_promote(
    tmp_path: Path,
    sibling_provenance_kind: str,
) -> None:
    """P1-1 (R2): shared blob metadata inherited from a sibling project part blocks promotion."""
    from epf.silicon_truth.curves import SimulationModelType, link_simulation_model

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    pdf_a = _make_nda_pdf(tmp_path / "part_a.pdf")
    pdf_b = _make_nda_pdf(tmp_path / "part_b.pdf")
    pdf_b.write_bytes(pdf_b.read_bytes() + b"\n%part-b-distinct\n")
    pdf_other = _make_nda_pdf(tmp_path / "other_secret.pdf")
    pdf_other.write_bytes(pdf_other.read_bytes() + b"\n%other-secret-part\n")

    shared_spice = tmp_path / "shared_model.lib"
    shared_spice.write_text(".SUBCKT SHARED_MODEL 1 2\nR1 1 2 100\n.ENDS\n", encoding="utf-8")

    try:
        other = add_custom_part(
            project_root,
            manufacturer="SecretCo",
            mpn="SECRET-OTHER-1",
            datasheet_path=pdf_other,
            scope=Scope.PROJECT,
        )
        other_sha = other.part.primary_datasheet_sha256
        assert other_sha is not None

        part_1 = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-SIBLING-1",
            datasheet_path=pdf_a,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        part_2 = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-SIBLING-2",
            datasheet_path=pdf_b,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )

        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            # Part 1 links the SPICE bytes FIRST with tainted source_url -> stored on blobs table.
            tainted_url = (
                "file:///Users/alice/nda_vault/secret_sibling.lib"
                if sibling_provenance_kind == "private_file_url"
                else f"https://vendor.example/models/{other_sha}.lib"
            )
            link_simulation_model(
                proj_db,
                proj_blobs,
                part_1.part.base_electrical_key,
                SimulationModelType.SPICE,
                shared_spice,
                package_code="QFN-24",
                source_url=tainted_url,
                scope=Scope.PROJECT,
            )
            # Part 2 links the IDENTICAL SPICE bytes with a clean public HTTPS URL.
            link_simulation_model(
                proj_db,
                proj_blobs,
                part_2.part.base_electrical_key,
                SimulationModelType.SPICE,
                shared_spice,
                package_code="QFN-24",
                source_url="https://vendor.example/public/shared_model.lib",
                scope=Scope.PROJECT,
            )

            before_counts = _snapshot_global_counts(global_db)
            before_blobs = _all_blob_files(global_blobs)

            with pytest.raises(PermissionError):
                promote_part(
                    "ACME-SIBLING-2",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=True,
                )

            assert _snapshot_global_counts(global_db) == before_counts
            assert _all_blob_files(global_blobs) == before_blobs
            assert global_db.find_part_by_mpn("acme_silicon", "ACME-SIBLING-2") is None

            # Linked-digest exemption control: citing part_2's OWN datasheet digest succeeds.
            part_2_own_sha = part_2.part.primary_datasheet_sha256
            assert part_2_own_sha is not None
            proj_db.connection.execute(
                "UPDATE blobs SET source_url = ? WHERE sha256 = ?",
                (
                    f"https://vendor.example/models/{part_2_own_sha}.lib",
                    proj_blobs.put_bytes(shared_spice.read_bytes()).sha256,
                ),
            )
            proj_db.connection.commit()

            res = promote_part(
                "ACME-SIBLING-2",
                project_db=proj_db,
                project_blobs=proj_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            assert res.copied_models == 1
        finally:
            proj_db.close()
    finally:
        global_db.close()


@pytest.mark.parametrize(
    "interleaving",
    ["a_holds_lock_then_aborts_b_commits", "b_commits_after_a_preflight_then_a_aborts"],
)
def test_p1_r2_1_concurrent_promote_rollback_never_deletes_committed_shared_blob(
    tmp_path: Path,
    interleaving: str,
) -> None:
    """P1-R2-1: two-connection interleaved promotions preserve committed shared blobs."""
    import sqlite3
    import threading

    from epf.silicon_truth.curves import SimulationModelType, link_simulation_model

    global_db_path = tmp_path / "global" / "kb.sqlite"
    global_blobs_dir = tmp_path / "global" / "blobs"
    setup_db = Database(global_db_path)
    setup_db.migrate()
    # Inject abort trigger ONLY for part A's simulation_models insert.
    setup_db.connection.execute(
        """
        CREATE TRIGGER fail_only_race_part_a
        BEFORE INSERT ON simulation_models
        WHEN NEW.base_electrical_key = 'acme_silicon:ACME-RACE-A'
        BEGIN
            SELECT RAISE(ABORT, 'injected race abort for part A');
        END;
        """
    )
    setup_db.close()

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    pdf_a = _make_nda_pdf(tmp_path / "race_a.pdf")
    pdf_b = _make_nda_pdf(tmp_path / "race_b.pdf")
    pdf_b.write_bytes(pdf_b.read_bytes() + b"\n%race-b\n")
    shared_spice = tmp_path / "race_shared.lib"
    shared_spice.write_text(".SUBCKT RACE_SHARED 1 2\nR1 1 2 47\n.ENDS\n", encoding="utf-8")

    part_a = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-RACE-A",
        datasheet_path=pdf_a,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )
    part_b = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-RACE-B",
        datasheet_path=pdf_b,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )

    proj_db_path = resolve_project_db_path(project_root)
    proj_blobs_dir = resolve_project_blobs_dir(project_root)
    setup_proj_db = Database(proj_db_path)
    setup_proj_blobs = BlobStore(proj_blobs_dir)
    try:
        model_a = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_a.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        model_b = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_b.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        assert model_a.blob_sha256 == model_b.blob_sha256
        shared_model_sha = model_a.blob_sha256
    finally:
        setup_proj_db.close()

    a_ready_evt = threading.Event()
    b_proceed_evt = threading.Event()
    errors: dict[str, BaseException] = {}
    results: dict[str, PromotePartResult] = {}

    class _CoordinatedGlobalBlobs(BlobStore):
        def put_bytes(self, data: bytes) -> Any:
            rec = super().put_bytes(data)
            if (
                interleaving == "a_holds_lock_then_aborts_b_commits"
                and rec.sha256 == shared_model_sha
            ):
                # A is now INSIDE BEGIN IMMEDIATE and has written shared_model_sha.
                # Wake B so B tries to enter BEGIN IMMEDIATE while A holds the lock.
                a_ready_evt.set()
                b_proceed_evt.wait(timeout=5.0)
            return rec

    class _CoordinatedProjectBlobs(BlobStore):
        def read_bytes(self, sha256: str) -> bytes:
            data = super().read_bytes(sha256)
            if (
                interleaving == "b_commits_after_a_preflight_then_a_aborts"
                and sha256 == shared_model_sha
            ):
                # A is in Preflight 3 while global_blobs is still empty; let B commit first!
                a_ready_evt.set()
                b_proceed_evt.wait(timeout=5.0)
            return data

    def _run_a() -> None:
        gdb_a = Database(global_db_path)
        pdb_a = Database(proj_db_path)
        try:
            gblobs_a: BlobStore = (
                _CoordinatedGlobalBlobs(global_blobs_dir)
                if interleaving == "a_holds_lock_then_aborts_b_commits"
                else BlobStore(global_blobs_dir)
            )
            pblobs_a: BlobStore = (
                _CoordinatedProjectBlobs(proj_blobs_dir)
                if interleaving == "b_commits_after_a_preflight_then_a_aborts"
                else BlobStore(proj_blobs_dir)
            )
            promote_part(
                "ACME-RACE-A",
                project_db=pdb_a,
                project_blobs=pblobs_a,
                global_db=gdb_a,
                global_blobs=gblobs_a,
                confirm_public=True,
            )
        except BaseException as exc:
            errors["A"] = exc
        finally:
            a_ready_evt.set()
            pdb_a.close()
            gdb_a.close()

    def _run_b() -> None:
        assert a_ready_evt.wait(timeout=5.0)
        gdb_b = Database(global_db_path)
        pdb_b = Database(proj_db_path)
        try:
            if interleaving == "a_holds_lock_then_aborts_b_commits":
                # Release A shortly after B starts so B waits on BEGIN IMMEDIATE until A rolls back.
                timer = threading.Timer(0.05, b_proceed_evt.set)
                timer.start()
                try:
                    results["B"] = promote_part(
                        "ACME-RACE-B",
                        project_db=pdb_b,
                        project_blobs=BlobStore(proj_blobs_dir),
                        global_db=gdb_b,
                        global_blobs=BlobStore(global_blobs_dir),
                        confirm_public=True,
                    )
                finally:
                    timer.cancel()
                    b_proceed_evt.set()
            else:
                try:
                    results["B"] = promote_part(
                        "ACME-RACE-B",
                        project_db=pdb_b,
                        project_blobs=BlobStore(proj_blobs_dir),
                        global_db=gdb_b,
                        global_blobs=BlobStore(global_blobs_dir),
                        confirm_public=True,
                    )
                finally:
                    b_proceed_evt.set()
        except BaseException as exc:
            errors["B"] = exc
            b_proceed_evt.set()
        finally:
            pdb_b.close()
            gdb_b.close()

    t_a = threading.Thread(target=_run_a)
    t_b = threading.Thread(target=_run_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=15.0)
    t_b.join(timeout=15.0)
    assert not t_a.is_alive()
    assert not t_b.is_alive()

    assert isinstance(errors.get("A"), sqlite3.IntegrityError)
    assert "B" not in errors
    assert results["B"].copied_models == 1

    verify_db = Database(global_db_path)
    verify_blobs = BlobStore(global_blobs_dir)
    try:
        assert verify_db.find_part_by_mpn("acme_silicon", "ACME-RACE-A") is None
        assert verify_db.find_part_by_mpn("acme_silicon", "ACME-RACE-B") is not None
        row_b = verify_db.connection.execute(
            "SELECT blob_sha256 FROM simulation_models WHERE base_electrical_key = ?",
            ("acme_silicon:ACME-RACE-B",),
        ).fetchone()
        assert row_b is not None
        assert str(row_b["blob_sha256"]) == shared_model_sha
        assert verify_blobs.verify_blob(shared_model_sha) is True
        assert part_b.part.primary_datasheet_sha256 is not None
        assert verify_blobs.verify_blob(part_b.part.primary_datasheet_sha256) is True
        assert part_a.part.primary_datasheet_sha256 is not None
        assert not verify_blobs.exists(part_a.part.primary_datasheet_sha256)
    finally:
        verify_db.close()


def test_p1_r2_2_promote_part_preserves_caller_owned_transaction(tmp_path: Path) -> None:
    """P1-R2-2: promote_part refuses active caller transactions without rollback or blob writes."""
    import sqlite3

    from epf.silicon_truth.curves import SimulationModelType, link_simulation_model

    global_db = Database(tmp_path / "global" / "kb.sqlite")
    global_db.migrate()
    global_blobs = BlobStore(tmp_path / "global" / "blobs")

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "caller_tx.pdf")
    spice_path = tmp_path / "caller_tx.lib"
    spice_path.write_text(".SUBCKT CALLER_TX 1 2\nR1 1 2 10\n.ENDS\n", encoding="utf-8")

    try:
        target = add_custom_part(
            project_root,
            manufacturer="Acme Silicon",
            mpn="ACME-CALLER-TX",
            datasheet_path=nda_pdf,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        proj_db = Database(resolve_project_db_path(project_root))
        proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
        try:
            link_simulation_model(
                proj_db,
                proj_blobs,
                target.part.base_electrical_key,
                SimulationModelType.SPICE,
                spice_path,
                package_code="QFN-24",
                scope=Scope.PROJECT,
            )

            before_blobs = _all_blob_files(global_blobs)
            gconn = global_db.connection
            gconn.execute("BEGIN IMMEDIATE")
            now = utc_now().isoformat()
            gconn.execute(
                """
                INSERT INTO device_families (
                    family_id, manufacturer_norm, family_name, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                ("fam_caller_pending", "caller_co", "CallerPendingFamily", "{}", now),
            )
            assert gconn.in_transaction is True

            with pytest.raises(
                sqlite3.OperationalError,
                match="cannot start a transaction within a transaction",
            ):
                promote_part(
                    "ACME-CALLER-TX",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=global_db,
                    global_blobs=global_blobs,
                    confirm_public=True,
                )

            # Caller's tx MUST remain open with pending row intact, and 0 blobs written!
            assert gconn.in_transaction is True
            assert _all_blob_files(global_blobs) == before_blobs
            pending = gconn.execute(
                "SELECT family_name FROM device_families WHERE family_id = ?",
                ("fam_caller_pending",),
            ).fetchone()
            assert pending is not None
            assert str(pending["family_name"]) == "CallerPendingFamily"

            # Caller can commit normally and the promoted part was never written.
            gconn.execute("COMMIT")
            assert gconn.in_transaction is False
            committed = gconn.execute(
                "SELECT family_name FROM device_families WHERE family_id = ?",
                ("fam_caller_pending",),
            ).fetchone()
            assert committed is not None
            assert str(committed["family_name"]) == "CallerPendingFamily"
            assert global_db.find_part_by_mpn("acme_silicon", "ACME-CALLER-TX") is None
            assert _all_blob_files(global_blobs) == before_blobs
        finally:
            proj_db.close()
    finally:
        global_db.close()


# ---------------------------------------------------------------------------
# Verify-BL-A R3 Closure Tests: P1-1 (serialized NDA check) & P1-R2-1 (ROLLBACK)
# ---------------------------------------------------------------------------


class _HookedConnection:
    """Thin sqlite3.Connection proxy that invokes an optional hook before ``execute``."""

    def __init__(self, conn: Any, on_execute: Any) -> None:
        self._conn = conn
        self._on_execute = on_execute

    def execute(self, sql: str, parameters: Any = ()) -> Any:
        self._on_execute(self._conn, sql)
        if parameters == ():
            return self._conn.execute(sql)
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _HookedDatabase(Database):
    """Database subclass whose ``connection`` property wraps SQL execution."""

    def __init__(self, path: Path, on_execute: Any) -> None:
        super().__init__(path)
        self._proxy = _HookedConnection(super().connection, on_execute)

    @property
    def connection(self) -> Any:
        return self._proxy


@pytest.mark.parametrize("trigger_action", ["ABORT", "ROLLBACK"])
def test_p1_1_r3_concurrent_uncommitted_digest_rejected_under_write_lock(
    tmp_path: Path,
    trigger_action: str,
) -> None:
    """P1-1 (R3): B never treats A's uncommitted global blob as public under ABORT or ROLLBACK."""
    import sqlite3
    import threading

    from epf.silicon_truth.curves import SimulationModelType, link_simulation_model

    global_db_path = tmp_path / "global" / "kb.sqlite"
    global_blobs_dir = tmp_path / "global" / "blobs"
    setup_db = Database(global_db_path)
    setup_db.migrate()
    setup_db.connection.execute(
        f"""
        CREATE TRIGGER fail_p1_race_part_a
        BEFORE INSERT ON simulation_models
        WHEN NEW.base_electrical_key = 'acme_silicon:ACME-P1-RACE-A'
        BEGIN
            SELECT RAISE({trigger_action}, 'forced p1-1 concurrency failure');
        END;
        """
    )
    setup_db.close()

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    pdf_a = _make_nda_pdf(tmp_path / "p1_race_a.pdf")
    pdf_b = _make_nda_pdf(tmp_path / "p1_race_b.pdf")
    pdf_b.write_bytes(pdf_b.read_bytes() + b"\n%p1-race-b\n")
    shared_spice = tmp_path / "p1_race_shared.lib"
    shared_spice.write_text(".SUBCKT P1_RACE_SHARED 1 2\nR1 1 2 22\n.ENDS\n", encoding="utf-8")

    part_a = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-P1-RACE-A",
        datasheet_path=pdf_a,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )
    part_b = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-P1-RACE-B",
        datasheet_path=pdf_b,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )
    raw_sha_a = part_a.part.primary_datasheet_sha256
    assert raw_sha_a is not None
    sha_a: str = raw_sha_a

    proj_db_path = resolve_project_db_path(project_root)
    proj_blobs_dir = resolve_project_blobs_dir(project_root)
    setup_proj_db = Database(proj_db_path)
    setup_proj_blobs = BlobStore(proj_blobs_dir)
    try:
        # A registers the shared model FIRST with A's datasheet digest in source_url.
        model_a = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_a.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            source_url=f"https://vendor.example/models/{sha_a}.lib",
            scope=Scope.PROJECT,
        )
        # B links the identical bytes with a clean public HTTPS URL.
        model_b = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_b.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            source_url="https://vendor.example/public/shared.lib",
            scope=Scope.PROJECT,
        )
        assert model_a.blob_sha256 == model_b.blob_sha256
        shared_model_sha = model_a.blob_sha256
    finally:
        setup_proj_db.close()

    a_published_evt = threading.Event()
    b_saw_on_disk_evt = threading.Event()
    b_done_evt = threading.Event()
    b_saw_sha_a_on_disk = False
    errors: dict[str, BaseException] = {}

    class _CoordinatedGlobalBlobsA(BlobStore):
        def put_bytes(self, data: bytes) -> Any:
            rec = super().put_bytes(data)
            if rec.sha256 == sha_a:
                # A has written its datasheet blob to global_blobs under BEGIN IMMEDIATE.
                a_published_evt.set()
                b_saw_on_disk_evt.wait(timeout=5.0)
            return rec

    class _CoordinatedProjectBlobsB(BlobStore):
        def read_bytes(self, sha256: str) -> bytes:
            nonlocal b_saw_sha_a_on_disk
            data = super().read_bytes(sha256)
            if sha256 == shared_model_sha:
                # B runs Preflight 3 while A's uncommitted sha_a file is physically on disk.
                b_saw_sha_a_on_disk = BlobStore(global_blobs_dir).exists(sha_a)
                b_saw_on_disk_evt.set()
            return data

    begin_count_a = 0

    def _hook_a(_conn: Any, sql: str) -> None:
        nonlocal begin_count_a
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            begin_count_a += 1
            if trigger_action == "ROLLBACK" and begin_count_a == 2:
                # For RAISE(ROLLBACK), pause A right before Branch B cleanup BEGIN IMMEDIATE
                # so B acquires BEGIN IMMEDIATE while sha_a is STILL on disk (uncommitted)!
                b_done_evt.wait(timeout=5.0)

    def _run_a() -> None:
        gdb_a = _HookedDatabase(global_db_path, _hook_a)
        pdb_a = Database(proj_db_path)
        try:
            promote_part(
                "ACME-P1-RACE-A",
                project_db=pdb_a,
                project_blobs=BlobStore(proj_blobs_dir),
                global_db=gdb_a,
                global_blobs=_CoordinatedGlobalBlobsA(global_blobs_dir),
                confirm_public=True,
            )
        except BaseException as exc:
            errors["A"] = exc
        finally:
            a_published_evt.set()
            pdb_a.close()
            gdb_a.close()

    def _run_b() -> None:
        assert a_published_evt.wait(timeout=5.0)
        gdb_b = Database(global_db_path)
        pdb_b = Database(proj_db_path)
        try:
            promote_part(
                "ACME-P1-RACE-B",
                project_db=pdb_b,
                project_blobs=_CoordinatedProjectBlobsB(proj_blobs_dir),
                global_db=gdb_b,
                global_blobs=BlobStore(global_blobs_dir),
                confirm_public=True,
            )
        except BaseException as exc:
            errors["B"] = exc
        finally:
            b_saw_on_disk_evt.set()
            b_done_evt.set()
            pdb_b.close()
            gdb_b.close()

    t_a = threading.Thread(target=_run_a)
    t_b = threading.Thread(target=_run_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=15.0)
    t_b.join(timeout=15.0)
    assert not t_a.is_alive()
    assert not t_b.is_alive()

    assert b_saw_sha_a_on_disk is True
    assert isinstance(errors.get("A"), sqlite3.IntegrityError)
    assert isinstance(errors.get("B"), PermissionError)

    verify_db = Database(global_db_path)
    verify_blobs = BlobStore(global_blobs_dir)
    verify_proj_db = Database(proj_db_path)
    verify_proj_blobs = BlobStore(proj_blobs_dir)
    try:
        # ZERO committed global metadata and ZERO retained files from either failed promotion!
        assert all(count == 0 for count in _snapshot_global_counts(verify_db).values())
        assert _all_blob_files(verify_blobs) == set()

        # Uncommitted orphan file on disk (not in global_db.blobs) must STILL be rejected.
        verify_blobs.put_bytes(verify_proj_blobs.read_bytes(sha_a))
        assert verify_blobs.exists(sha_a) is True
        with pytest.raises(PermissionError):
            promote_part(
                "ACME-P1-RACE-B",
                project_db=verify_proj_db,
                project_blobs=verify_proj_blobs,
                global_db=verify_db,
                global_blobs=verify_blobs,
                confirm_public=True,
            )
        assert all(count == 0 for count in _snapshot_global_counts(verify_db).values())
        verify_blobs.get_path(sha_a).unlink()

        # Once sha_a IS genuinely committed in BOTH global_db.blobs AND global_blobs, B passes!
        verify_db.connection.execute("DROP TRIGGER fail_p1_race_part_a")
        res_a = promote_part(
            "ACME-P1-RACE-A",
            project_db=verify_proj_db,
            project_blobs=verify_proj_blobs,
            global_db=verify_db,
            global_blobs=verify_blobs,
            confirm_public=True,
        )
        assert res_a.copied_models == 1
        res_b = promote_part(
            "ACME-P1-RACE-B",
            project_db=verify_proj_db,
            project_blobs=verify_proj_blobs,
            global_db=verify_db,
            global_blobs=verify_blobs,
            confirm_public=True,
        )
        assert res_b.copied_models == 1
        assert verify_blobs.verify_blob(sha_a) is True
        assert verify_blobs.verify_blob(shared_model_sha) is True
    finally:
        verify_proj_db.close()
        verify_db.close()


def test_p1_1_r3_vanished_global_fallback_blob_rejected_inside_write_lock(
    tmp_path: Path,
) -> None:
    """P1-1 (R3): a global_blobs fallback blob that vanishes before BEGIN IMMEDIATE raises."""
    from epf.core.blobs import BlobError
    from epf.silicon_truth.curves import CurveType, import_curve_csv

    global_db_path = tmp_path / "global" / "kb.sqlite"
    global_blobs = BlobStore(tmp_path / "global" / "blobs")
    setup_db = Database(global_db_path)
    setup_db.migrate()
    setup_db.close()

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    nda_pdf = _make_nda_pdf(tmp_path / "vanish_ds.pdf")
    csv_path = tmp_path / "vanish_psrr.csv"
    csv_path.write_text("Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n", encoding="utf-8")

    target = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-VANISH-BLOB",
        datasheet_path=nda_pdf,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )
    proj_db = Database(resolve_project_db_path(project_root))
    proj_blobs = BlobStore(resolve_project_blobs_dir(project_root))
    try:
        curve = import_curve_csv(
            proj_db,
            proj_blobs,
            target.part.base_electrical_key,
            csv_path,
            curve_type=CurveType.PSRR_VS_FREQ,
            package_code="QFN-24",
            source_vendor="acme",
            scope=Scope.PROJECT,
        )
        assert curve.source_blob_sha256 is not None
        fallback_sha = curve.source_blob_sha256

        # Place blob ONLY in global_blobs so Preflight 3 uses the global fallback path.
        global_blobs.put_bytes(proj_blobs.read_bytes(fallback_sha))
        proj_blobs.get_path(fallback_sha).unlink()

        def _unlink_before_lock(_conn: Any, sql: str) -> None:
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                # Simulate an uncommitted concurrent writer rolling back and unlinking it.
                global_blobs.get_path(fallback_sha).unlink(missing_ok=True)

        hooked_db = _HookedDatabase(global_db_path, _unlink_before_lock)
        try:
            with pytest.raises(BlobError, match="missing from both project and global blob stores"):
                promote_part(
                    "ACME-VANISH-BLOB",
                    project_db=proj_db,
                    project_blobs=proj_blobs,
                    global_db=hooked_db,
                    global_blobs=global_blobs,
                    confirm_public=True,
                )
            assert all(count == 0 for count in _snapshot_global_counts(hooked_db).values())
            assert _all_blob_files(global_blobs) == set()
        finally:
            hooked_db.close()
    finally:
        proj_db.close()


@pytest.mark.parametrize(
    "cleanup_order",
    [
        "b_commits_before_a_cleanup",
        "a_cleanup_before_b_starts",
        "cleanup_lock_failure_preserves_files",
    ],
)
def test_p1_r2_1_r3_raise_rollback_cleanup_reacquires_lock_and_preserves_b(
    tmp_path: Path,
    cleanup_order: str,
) -> None:
    """P1-R2-1 (R3): RAISE(ROLLBACK) cleanup reacquires BEGIN IMMEDIATE and never unlinks B."""
    import sqlite3
    import threading

    from epf.silicon_truth.curves import SimulationModelType, link_simulation_model

    global_db_path = tmp_path / "global" / "kb.sqlite"
    global_blobs_dir = tmp_path / "global" / "blobs"
    setup_db = Database(global_db_path)
    setup_db.migrate()
    setup_db.connection.execute(
        """
        CREATE TRIGGER fail_rollback_race_part_a
        BEFORE INSERT ON simulation_models
        WHEN NEW.base_electrical_key = 'acme_silicon:ACME-RB-A'
        BEGIN
            SELECT RAISE(ROLLBACK, 'forced');
        END;
        """
    )
    setup_db.close()

    project_root = tmp_path / "hw_project"
    project_root.mkdir()
    pdf_a = _make_nda_pdf(tmp_path / "rb_a.pdf")
    pdf_b = _make_nda_pdf(tmp_path / "rb_b.pdf")
    pdf_b.write_bytes(pdf_b.read_bytes() + b"\n%rb-b\n")
    shared_spice = tmp_path / "rb_shared.lib"
    shared_spice.write_text(".SUBCKT RB_SHARED 1 2\nR1 1 2 33\n.ENDS\n", encoding="utf-8")

    part_a = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-RB-A",
        datasheet_path=pdf_a,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )
    part_b = add_custom_part(
        project_root,
        manufacturer="Acme Silicon",
        mpn="ACME-RB-B",
        datasheet_path=pdf_b,
        package_code="QFN-24",
        scope=Scope.PROJECT,
    )

    proj_db_path = resolve_project_db_path(project_root)
    proj_blobs_dir = resolve_project_blobs_dir(project_root)
    setup_proj_db = Database(proj_db_path)
    setup_proj_blobs = BlobStore(proj_blobs_dir)
    try:
        model_a = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_a.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        model_b = link_simulation_model(
            setup_proj_db,
            setup_proj_blobs,
            part_b.part.base_electrical_key,
            SimulationModelType.SPICE,
            shared_spice,
            package_code="QFN-24",
            scope=Scope.PROJECT,
        )
        assert model_a.blob_sha256 == model_b.blob_sha256
        shared_model_sha = model_a.blob_sha256
    finally:
        setup_proj_db.close()

    a_hit_rollback_evt = threading.Event()
    b_committed_evt = threading.Event()
    a_done_evt = threading.Event()
    b_holds_lock_evt = threading.Event()
    errors: dict[str, BaseException] = {}
    results: dict[str, PromotePartResult] = {}

    begin_count_a = 0

    def _hook_a(raw_conn: Any, sql: str) -> None:
        nonlocal begin_count_a
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            begin_count_a += 1
            if begin_count_a == 2:
                # A just rolled back via RAISE(ROLLBACK) and is about to run Branch B cleanup.
                if cleanup_order == "b_commits_before_a_cleanup":
                    a_hit_rollback_evt.set()
                    b_committed_evt.wait(timeout=5.0)
                elif cleanup_order == "cleanup_lock_failure_preserves_files":
                    a_hit_rollback_evt.set()
                    b_holds_lock_evt.wait(timeout=5.0)
                    # Force immediate SQLITE_BUSY on cleanup BEGIN IMMEDIATE while B holds lock.
                    raw_conn.execute("PRAGMA busy_timeout = 0;")

    def _hook_b(_raw_conn: Any, sql: str) -> None:
        if (
            cleanup_order == "cleanup_lock_failure_preserves_files"
            and sql.strip().upper() == "COMMIT"
        ):
            # B holds BEGIN IMMEDIATE write lock right before COMMIT; let A's cleanup fail lock.
            b_holds_lock_evt.set()
            a_done_evt.wait(timeout=5.0)

    def _run_a() -> None:
        gdb_a = _HookedDatabase(global_db_path, _hook_a)
        pdb_a = Database(proj_db_path)
        try:
            promote_part(
                "ACME-RB-A",
                project_db=pdb_a,
                project_blobs=BlobStore(proj_blobs_dir),
                global_db=gdb_a,
                global_blobs=BlobStore(global_blobs_dir),
                confirm_public=True,
            )
        except BaseException as exc:
            errors["A"] = exc
        finally:
            a_hit_rollback_evt.set()
            a_done_evt.set()
            pdb_a.close()
            gdb_a.close()

    def _run_b() -> None:
        if cleanup_order == "a_cleanup_before_b_starts":
            assert a_done_evt.wait(timeout=5.0)
        else:
            assert a_hit_rollback_evt.wait(timeout=5.0)
        gdb_b = _HookedDatabase(global_db_path, _hook_b)
        pdb_b = Database(proj_db_path)
        try:
            results["B"] = promote_part(
                "ACME-RB-B",
                project_db=pdb_b,
                project_blobs=BlobStore(proj_blobs_dir),
                global_db=gdb_b,
                global_blobs=BlobStore(global_blobs_dir),
                confirm_public=True,
            )
        except BaseException as exc:
            errors["B"] = exc
        finally:
            b_holds_lock_evt.set()
            b_committed_evt.set()
            pdb_b.close()
            gdb_b.close()

    t_a = threading.Thread(target=_run_a)
    t_b = threading.Thread(target=_run_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=15.0)
    t_b.join(timeout=15.0)
    assert not t_a.is_alive()
    assert not t_b.is_alive()

    assert isinstance(errors.get("A"), sqlite3.IntegrityError)
    assert "B" not in errors
    assert results["B"].copied_models == 1

    verify_db = Database(global_db_path)
    verify_blobs = BlobStore(global_blobs_dir)
    try:
        assert verify_db.find_part_by_mpn("acme_silicon", "ACME-RB-A") is None
        assert verify_db.find_part_by_mpn("acme_silicon", "ACME-RB-B") is not None
        row_b = verify_db.connection.execute(
            "SELECT blob_sha256 FROM simulation_models WHERE base_electrical_key = ?",
            ("acme_silicon:ACME-RB-B",),
        ).fetchone()
        assert row_b is not None
        assert str(row_b["blob_sha256"]) == shared_model_sha
        assert verify_blobs.verify_blob(shared_model_sha) is True
        assert part_b.part.primary_datasheet_sha256 is not None
        assert verify_blobs.verify_blob(part_b.part.primary_datasheet_sha256) is True
        assert part_a.part.primary_datasheet_sha256 is not None
        if cleanup_order == "cleanup_lock_failure_preserves_files":
            # Cleanup could not acquire BEGIN IMMEDIATE -> preserved files safely instead of racing.
            assert verify_blobs.exists(part_a.part.primary_datasheet_sha256) is True
        else:
            assert not verify_blobs.exists(part_a.part.primary_datasheet_sha256)
    finally:
        verify_db.close()
