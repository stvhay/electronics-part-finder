"""Unit tests for Layer-D design collateral, ToS/NDA-safe spec packs, and CLI commands."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import orjson
import pytest
import typer
from typer.testing import CliRunner

from epf.bom.audit import audit_bom
from epf.bom.models import BomDocument, BomLine, RiskFlagCode, save_bom_yaml
from epf.cli.collateral_cmd import register_collateral_commands
from epf.cli.main import app as root_app
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ExitCode,
    OpennessClass,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.openness.models import OpennessOverride
from epf.openness.store import OpennessStore
from epf.silicon_truth.collateral import (
    CollateralSeverity,
    CollateralType,
    DesignCollateral,
    add_collateral,
    get_collateral,
    list_collateral,
    load_unacknowledged_errata,
)
from epf.silicon_truth.pinmap_models import (
    PinDirection,
    PinMap,
    PinRecord,
    PowerPhase,
    PowerSequenceRule,
)
from epf.silicon_truth.pinmap_store import upsert_pinmap
from epf.silicon_truth.spec_pack import (
    FORBIDDEN_COMMERCIAL_KEYS,
    SPEC_PACK_SCHEMA_VERSION,
    NdaPackExportError,
    PackIntegrityError,
    ToSViolationError,
    assert_pack_tos_and_nda_safe,
    export_spec_pack,
    import_spec_pack,
    verify_spec_pack,
)


def _new_db(path: Path) -> Database:
    db = Database(path)
    db.migrate()
    return db


def _make_part(
    mpn: str = "STM32U575RIT6",
    mfr_norm: str = "stmicroelectronics",
    mfr_display: str = "STMicroelectronics",
    *,
    scope: Scope = Scope.GLOBAL,
    is_custom_nda: bool = False,
) -> CanonicalPart:
    mpn_norm = mpn.upper()
    return CanonicalPart(
        manufacturer_norm=mfr_norm,
        manufacturer_display=mfr_display,
        mpn_norm=mpn_norm,
        mpn_display=mpn,
        base_electrical_key=f"{mfr_norm}:{mpn_norm}",
        package_code="LQFP-64",
        category="mcus_socs_memory",
        scope=scope,
        is_custom_nda=is_custom_nda,
    )


def _make_claim(
    subject_key: str,
    attr_key: str,
    value: float,
    unit: str,
    *,
    source_tier: SourceTier = SourceTier.DATASHEET_VERIFIED,
    scope: Scope = Scope.GLOBAL,
) -> SpecClaim:
    return SpecClaim(
        scope=scope,
        subject_key=subject_key,
        package_code="LQFP-64",
        attr_key=attr_key,
        value_type=ValueType.SCALAR,
        value_json={"value": value, "unit": unit},
        source_tier=source_tier,
        source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=12)
        if source_tier != SourceTier.DISTRIBUTOR_API
        else SourceRef(provider="mouser"),
        extractor_id="test-extractor",
        verification_status=VerificationStatus.HUMAN_VERIFIED
        if source_tier == SourceTier.DATASHEET_VERIFIED
        else VerificationStatus.UNVERIFIED,
    )


def _make_pinmap(base_key: str, *, scope: Scope = Scope.GLOBAL) -> PinMap:
    return PinMap(
        scope=scope,
        base_electrical_key=base_key,
        package_code="LQFP-64",
        pin_count=1,
        primary_source_tier=SourceTier.DATASHEET_VERIFIED,
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        pins=[
            PinRecord(
                pin_number="1",
                pin_name="VBAT",
                direction=PinDirection.POWER_IN,
                power_domain="VDD_3V3",
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        ],
        power_sequencing=[
            PowerSequenceRule(
                rail_name="VDD_3V3",
                nominal_v=3.3,
                direction_phase=PowerPhase.POWER_UP,
                order_index=1,
            )
        ],
    )


def test_collateral_crud_blob_and_nda_isolation(tmp_path: Path) -> None:
    gdb = _new_db(tmp_path / "global.sqlite")
    pdb = _new_db(tmp_path / "project.sqlite")
    g_blobs = BlobStore(tmp_path / "g_blobs")
    p_blobs = BlobStore(tmp_path / "p_blobs")

    base_key = "stmicroelectronics:STM32U575RIT6"
    gdb.upsert_part(_make_part())

    # Attach a global blob.
    errata_pdf = tmp_path / "es0514.pdf"
    errata_pdf.write_bytes(b"%PDF-1.4 fake errata content")

    global_err = add_collateral(
        gdb,
        DesignCollateral(
            collateral_id="col-global-1",
            scope=Scope.GLOBAL,
            base_electrical_key=base_key,
            package_code="LQFP-64",
            collateral_type=CollateralType.ERRATA,
            doc_code="ES0514",
            title="I2C clock stretch anomaly",
            summary="Workaround in section 2.1.4",
            severity=CollateralSeverity.WARNING,
            affected_pins=["PB8", "PB9"],
            affected_revisions=["RevA"],
            source_url="https://example.invalid/es0514.pdf",
        ),
        blob_path=errata_pdf,
        blobs=g_blobs,
        project_db=pdb,
        project_blobs=p_blobs,
        global_blobs=g_blobs,
    )
    assert global_err.blob_sha256 is not None
    assert g_blobs.exists(global_err.blob_sha256)

    # Add a project-only blob and project collateral.
    nda_file = tmp_path / "nda_errata.txt"
    nda_file.write_bytes(b"CONFIDENTIAL NDA ERRATA DETAILS")
    proj_err = add_collateral(
        pdb,
        DesignCollateral(
            collateral_id="col-proj-1",
            scope=Scope.PROJECT,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            doc_code="NDA-ERR-01",
            title="Customer silicon boot glitch",
            severity=CollateralSeverity.CRITICAL,
            affected_pins=["PA0"],
        ),
        blob_path=nda_file,
        blobs=p_blobs,
    )
    assert proj_err.blob_sha256 is not None
    assert p_blobs.exists(proj_err.blob_sha256)

    # Global guard rejects attaching project-only blob digest.
    with pytest.raises(ValueError, match="project-local NDA blob"):
        add_collateral(
            gdb,
            DesignCollateral(
                scope=Scope.GLOBAL,
                base_electrical_key=base_key,
                collateral_type=CollateralType.ERRATA,
                title="Leaky ref",
                blob_sha256=proj_err.blob_sha256,
            ),
            project_db=pdb,
            project_blobs=p_blobs,
            global_blobs=g_blobs,
        )

    # Global guard rejects private paths in summary or metadata.
    with pytest.raises(ValueError, match="private/NDA path"):
        add_collateral(
            gdb,
            DesignCollateral(
                scope=Scope.GLOBAL,
                base_electrical_key=base_key,
                collateral_type=CollateralType.APP_NOTE,
                title="Bad summary",
                summary="See /Users/alice/secret/notes.pdf",
            ),
        )
    with pytest.raises(ValueError, match="private/NDA path"):
        add_collateral(
            gdb,
            DesignCollateral(
                scope=Scope.GLOBAL,
                base_electrical_key=base_key,
                collateral_type=CollateralType.PCN,
                title="Bad meta",
                metadata={"local_copy": "~/nda/pcn.pdf"},
            ),
        )

    # Global guard rejects project-owned NDA part targets.
    pdb.upsert_part(
        _make_part(
            "CUSTOM-NDA-1",
            mfr_norm="acme",
            mfr_display="Acme",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
    )
    with pytest.raises(ValueError, match="project-scoped/NDA target"):
        add_collateral(
            gdb,
            DesignCollateral(
                scope=Scope.GLOBAL,
                base_electrical_key="acme:CUSTOM-NDA-1",
                collateral_type=CollateralType.ERRATA,
                title="Should fail",
            ),
            project_db=pdb,
        )

    # Read-back & overlay checks.
    assert get_collateral(gdb, "col-global-1") is not None
    assert get_collateral(gdb, "col-proj-1", scope=Scope.GLOBAL, project_db=pdb) is None
    assert get_collateral(gdb, "col-proj-1", scope=Scope.PROJECT, project_db=pdb) is not None

    glob_only = list_collateral(
        gdb, base_electrical_key=base_key, scope=Scope.GLOBAL, project_db=pdb
    )
    assert [c.collateral_id for c in glob_only] == ["col-global-1"]

    overlaid = list_collateral(gdb, base_electrical_key=base_key, project_db=pdb)
    assert {c.collateral_id for c in overlaid} == {"col-global-1", "col-proj-1"}

    # Global DB never contains project row.
    assert get_collateral(gdb, "col-proj-1", project_db=None) is None

    # Acknowledgment matching checks: doc_code, collateral_id, title, <pin>:<doc_code>.
    assert len(load_unacknowledged_errata(base_key, global_db=gdb, scope=Scope.GLOBAL)) == 1
    assert load_unacknowledged_errata(base_key, acknowledged=["es0514"], global_db=gdb) == []
    assert load_unacknowledged_errata(base_key, acknowledged=["col-global-1"], global_db=gdb) == []
    assert (
        load_unacknowledged_errata(
            base_key, acknowledged=["i2c clock stretch anomaly"], global_db=gdb
        )
        == []
    )
    assert load_unacknowledged_errata(base_key, acknowledged=["pb8:es0514"], global_db=gdb) == []
    assert (
        len(load_unacknowledged_errata(base_key, acknowledged=["pa0:es0514"], global_db=gdb)) == 1
    )

    gdb.close()
    pdb.close()


def test_audit_bom_integrates_collateral_errata_and_v3_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf_home"
    gdb = _new_db(epf_home / "kb.sqlite")
    part = _make_part()
    gdb.upsert_part(part)
    err = add_collateral(
        gdb,
        DesignCollateral(
            collateral_id="col-err-42",
            scope=Scope.GLOBAL,
            base_electrical_key=part.base_electrical_key,
            package_code="LQFP-64",
            collateral_type=CollateralType.ERRATA,
            doc_code="ES0514",
            title="DMA burst corruption",
            severity=CollateralSeverity.WARNING,
            affected_pins=["PB8"],
        ),
    )
    gdb.close()

    # Project DB has its own NDA erratum; must NOT leak into global-scope BOM line.
    proj_root = tmp_path / "hw_proj"
    pdb = _new_db(proj_root / ".epf" / "local.sqlite")
    add_collateral(
        pdb,
        DesignCollateral(
            collateral_id="col-nda-99",
            scope=Scope.PROJECT,
            base_electrical_key=part.base_electrical_key,
            collateral_type=CollateralType.ERRATA,
            doc_code="NDA-99",
            title="NDA only erratum",
            severity=CollateralSeverity.WARNING,
        ),
    )
    pdb.close()

    gdb_ro = Database(epf_home / "kb.sqlite", read_only=True)
    pdb_ro = Database(proj_root / ".epf" / "local.sqlite", read_only=True)

    # Unacknowledged global line triggers ERRATA_UNACKNOWLEDGED from design_collateral only.
    bom = BomDocument(
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="STM32U575RIT6",
                manufacturer="STMicroelectronics",
                package_code="LQFP-64",
                scope=Scope.GLOBAL,
            )
        ]
    )
    report = audit_bom(bom, global_db=gdb_ro, project_db=pdb_ro, strict=True)
    err_flags = [f for f in report.all_flags if f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED]
    assert len(err_flags) == 1
    assert err_flags[0].details["source"] == "design_collateral"
    assert err_flags[0].details["collateral_id"] == err.collateral_id
    assert err_flags[0].details["doc_code"] == "ES0514"
    assert err_flags[0].details["affected_pins"] == ["PB8"]
    assert not report.ok

    # Acknowledging by pin:doc_code clears it.
    bom_acked = BomDocument(
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="STM32U575RIT6",
                manufacturer="STMicroelectronics",
                package_code="LQFP-64",
                scope=Scope.GLOBAL,
                acknowledged_errata=["PB8:ES0514"],
            )
        ]
    )
    report_acked = audit_bom(bom_acked, global_db=gdb_ro, project_db=pdb_ro, strict=True)
    assert not any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in report_acked.all_flags)
    assert report_acked.ok

    # Verify older v3 DB (no design_collateral table) does not crash audit_bom.
    v3_db = _new_db(tmp_path / "v3.sqlite")
    v3_db.connection.execute("DROP TABLE design_collateral")
    v3_report = audit_bom(bom, global_db=v3_db, strict=False)
    assert not any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in v3_report.all_flags)
    v3_db.close()

    gdb_ro.close()
    pdb_ro.close()

    # CLI end-to-end: `epf bom check --strict` exits 3 unacked -> 0 acked.
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))
    bom_path = tmp_path / "bom.yaml"
    save_bom_yaml(bom, bom_path)
    runner = CliRunner()
    res_fail = runner.invoke(
        root_app,
        ["bom", "check", "--strict", "--bom", str(bom_path), "--json"],
    )
    assert res_fail.exit_code == int(ExitCode.GATE_FAIL)
    payload_fail = orjson.loads(res_fail.stdout)
    assert payload_fail["ok"] is False
    assert payload_fail["data"]["flag_counts"].get("ERRATA_UNACKNOWLEDGED") == 1

    save_bom_yaml(bom_acked, bom_path)
    res_ok = runner.invoke(
        root_app,
        ["bom", "check", "--strict", "--bom", str(bom_path), "--json"],
    )
    assert res_ok.exit_code == int(ExitCode.OK)
    payload_ok = orjson.loads(res_ok.stdout)
    assert payload_ok["ok"] is True


@pytest.mark.parametrize("fmt", ["json", "tar.gz"])
def test_spec_pack_round_trip_and_skips_distributor_api(tmp_path: Path, fmt: str) -> None:
    src_db = _new_db(tmp_path / "src.sqlite")
    openness_src = tmp_path / "src_openness.sqlite"
    base_key = "stmicroelectronics:STM32U575RIT6"
    src_db.upsert_part(_make_part())

    durable_claim = src_db.insert_claim(
        _make_claim(base_key, "idd_run_a", 0.012, "A", source_tier=SourceTier.DATASHEET_VERIFIED)
    )
    src_db.insert_claim(
        _make_claim(
            base_key, "package_height_m", 0.0016, "m", source_tier=SourceTier.DISTRIBUTOR_API
        )
    )
    upsert_pinmap(src_db, _make_pinmap(base_key))
    add_collateral(
        src_db,
        DesignCollateral(
            collateral_id="col-pack-1",
            scope=Scope.GLOBAL,
            base_electrical_key=base_key,
            package_code="LQFP-64",
            collateral_type=CollateralType.ERRATA,
            doc_code="ES0514",
            title="Test erratum",
            affected_pins=["1"],
        ),
    )
    src_db.connection.execute(
        """
        INSERT INTO behavioral_curves (
            curve_id, scope, base_electrical_key, package_code, curve_type,
            x_key, x_unit, y_key, y_unit, conditions_json, points_json,
            source_tier, source_vendor, source_blob_sha256, metadata_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "curve-1",
            "global",
            base_key,
            "LQFP-64",
            "efficiency_vs_load",
            "iout_a",
            "A",
            "efficiency",
            "1",
            "{}",
            "[[0.1,0.85],[0.5,0.92]]",
            "datasheet_verified",
            "STMicro",
            None,
            "{}",
            "2026-12-20T00:00:00+00:00",
            "2026-12-20T00:00:00+00:00",
        ),
    )
    with OpennessStore(openness_src) as ostore:
        ostore.put_override(
            OpennessOverride(
                identifier="STM32U575RIT6",
                openness_class=OpennessClass.OPEN_NO_BLOB,
                evidence_url_or_ref="https://example.invalid/mainline",
                file_path="drivers/clk/clk-stm32.c",
            )
        )

    out_path = tmp_path / f"pack.{fmt}"
    exp = export_spec_pack(
        src_db,
        out_path,
        pack_format=fmt,
        openness_db_path=openness_src,
    )
    assert exp.schema_version == SPEC_PACK_SCHEMA_VERSION
    assert exp.counts["claims"] == 1
    assert exp.skipped_distributor_claims == 1
    assert exp.counts["pinmaps"] == 1
    assert exp.counts["design_collateral"] == 1
    assert exp.counts["behavioral_curves"] == 1
    assert exp.counts["openness_overrides"] == 1

    ver = verify_spec_pack(out_path)
    assert ver.ok
    assert ver.format == fmt
    assert ver.counts == exp.counts

    # Import into fresh DB (dry-run first, then real import).
    dst_db = _new_db(tmp_path / "dst.sqlite")
    openness_dst = tmp_path / "dst_openness.sqlite"
    dry = import_spec_pack(out_path, dst_db, openness_db_path=openness_dst, dry_run=True)
    assert dry.dry_run
    assert dst_db.get_claim(durable_claim.claim_id) is None

    imp = import_spec_pack(out_path, dst_db, openness_db_path=openness_dst, dry_run=False)
    assert imp.imported["claims"] == 1
    assert imp.imported["pinmaps"] == 1
    assert imp.imported["design_collateral"] == 1
    assert imp.imported["behavioral_curves"] == 1
    assert imp.imported["openness_overrides"] == 1
    assert dst_db.get_claim(durable_claim.claim_id) is not None
    assert get_collateral(dst_db, "col-pack-1") is not None
    with OpennessStore(openness_dst, read_only=True) as ostore_dst:
        assert ostore_dst.get_override("STM32U575RIT6") is not None

    # Idempotent re-import skips existing claim_id.
    imp2 = import_spec_pack(out_path, dst_db, openness_db_path=openness_dst, dry_run=False)
    assert imp2.skipped["claims"] == 1

    src_db.close()
    dst_db.close()


def test_spec_pack_tamper_and_tar_traversal_guards(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "db.sqlite")
    db.upsert_part(_make_part())
    json_pack = tmp_path / "pack.json"
    tar_pack = tmp_path / "pack.tar.gz"
    export_spec_pack(db, json_pack, pack_format="json")
    export_spec_pack(db, tar_pack, pack_format="tar.gz")
    db.close()

    # Tamper JSON payload checksum.
    raw = json.loads(json_pack.read_text(encoding="utf-8"))
    raw["payload"]["mpn_filter"] = ["TAMPERED"]
    tampered_json = tmp_path / "tampered.json"
    tampered_json.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(PackIntegrityError, match="Checksum mismatch"):
        verify_spec_pack(tampered_json)

    # Tamper tar.gz pack.json content.
    tampered_tar = tmp_path / "tampered.tar.gz"
    with tarfile.open(tar_pack, "r:gz") as src_tf:
        manifest_bytes = src_tf.extractfile("manifest.json").read()  # type: ignore[union-attr]
        pack_bytes = src_tf.extractfile("pack.json").read()  # type: ignore[union-attr]
    bad_pack_bytes = pack_bytes.replace(b"[]", b'["TAMPERED"]', 1)
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=tampered_tar.open("wb"), mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as dst_tf,
    ):
        for name, data in (("manifest.json", manifest_bytes), ("pack.json", bad_pack_bytes)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            dst_tf.addfile(info, io.BytesIO(data))
    with pytest.raises(PackIntegrityError, match="Checksum mismatch"):
        verify_spec_pack(tampered_tar)

    # Path traversal archive (../escape.json).
    traversal_tar = tmp_path / "traversal.tar.gz"
    with tarfile.open(traversal_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="../escape.json")
        payload = b"{}"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    with pytest.raises(PackIntegrityError, match="path traversal"):
        verify_spec_pack(traversal_tar)

    # Symlink archive member.
    symlink_tar = tmp_path / "symlink.tar.gz"
    with tarfile.open(symlink_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="manifest.json")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(PackIntegrityError, match="forbidden link"):
        verify_spec_pack(symlink_tar)

    # Unexpected filename.
    extra_tar = tmp_path / "extra.tar.gz"
    with tarfile.open(extra_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="evil.sh")
        data = b"echo pwn"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(PackIntegrityError, match="unexpected member"):
        verify_spec_pack(extra_tar)


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_COMMERCIAL_KEYS))
def test_spec_pack_rejects_all_forbidden_commercial_keys(forbidden_key: str) -> None:
    payload: dict[str, Any] = {"claims": [{"metadata": {forbidden_key: "secret"}}]}
    with pytest.raises(ToSViolationError, match="Forbidden commercial ToS key"):
        assert_pack_tos_and_nda_safe(payload)


def test_spec_pack_rejects_distributor_api_and_nda_content(tmp_path: Path) -> None:
    with pytest.raises(ToSViolationError, match="distributor_api"):
        assert_pack_tos_and_nda_safe({"claims": [{"source_tier": "distributor_api"}]})

    with pytest.raises(NdaPackExportError, match="Project/NDA-scoped"):
        assert_pack_tos_and_nda_safe({"pinmaps": [{"scope": "project"}]})

    with pytest.raises(NdaPackExportError, match="is_custom_nda"):
        assert_pack_tos_and_nda_safe({"part": {"is_custom_nda": True}})

    with pytest.raises(NdaPackExportError, match="Private/local filesystem path"):
        assert_pack_tos_and_nda_safe({"claims": [{"note": "/Users/bob/secret/ds.pdf"}]})

    # Exporting a project-scoped part or claim fails with NdaPackExportError.
    gdb = _new_db(tmp_path / "g.sqlite")
    pdb = _new_db(tmp_path / "p.sqlite")
    pdb.upsert_part(
        _make_part(
            "NDA-PART-9",
            mfr_norm="acme",
            mfr_display="Acme",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
    )
    with pytest.raises(NdaPackExportError, match="project/NDA-scoped part"):
        export_spec_pack(gdb, tmp_path / "out.json", mpn_filters=["NDA-PART-9"], project_db=pdb)

    gdb.insert_claim(_make_claim("acme:BAD", "vcc_v", 3.3, "V", scope=Scope.PROJECT))
    with pytest.raises(NdaPackExportError, match="project/NDA-scoped SpecClaim"):
        export_spec_pack(gdb, tmp_path / "out2.json")

    # Crafted valid-checksum JSON with distributor_api is still rejected by verify_spec_pack.
    bad_payload = {
        "schema_version": SPEC_PACK_SCHEMA_VERSION,
        "claims": [{"source_tier": "distributor_api"}],
    }
    bad_bytes = orjson.dumps(bad_payload, option=orjson.OPT_SORT_KEYS)
    crafted = tmp_path / "crafted_tos.json"
    crafted.write_bytes(
        orjson.dumps(
            {
                "manifest": {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "payload_sha256": hashlib.sha256(bad_bytes).hexdigest(),
                },
                "payload": bad_payload,
            }
        )
    )
    with pytest.raises(ToSViolationError, match="distributor_api"):
        verify_spec_pack(crafted)

    gdb.close()
    pdb.close()


def test_collateral_and_pack_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))

    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    blob_file = tmp_path / "note.txt"
    blob_file.write_text("Application note body", encoding="utf-8")

    res_add = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "STM32U575RIT6",
            "--type",
            "errata",
            "--title",
            "Clock skew on wake",
            "--doc-code",
            "ES0514",
            "--pin",
            "PB8",
            "--pin",
            "PB9",
            "--package",
            "LQFP-64",
            "--file",
            str(blob_file),
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_add.exit_code == 0, res_add.stdout
    added = orjson.loads(res_add.stdout)["data"]
    cid = added["collateral_id"]
    assert added["blob_sha256"] is not None

    res_list = runner.invoke(
        cli_app,
        [
            "collateral",
            "list",
            "STM32U575RIT6",
            "--type",
            "errata",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_list.exit_code == 0
    assert orjson.loads(res_list.stdout)["data"]["count"] == 1

    res_get = runner.invoke(
        cli_app,
        ["collateral", "get", cid, "--project-root", str(proj_root), "--json"],
    )
    assert res_get.exit_code == 0
    assert orjson.loads(res_get.stdout)["data"]["doc_code"] == "ES0514"

    pack_path = tmp_path / "cli_pack.tar.gz"
    res_exp = runner.invoke(
        cli_app,
        ["pack", "export", "--out", str(pack_path), "--pack-format", "tar.gz", "--json"],
    )
    assert res_exp.exit_code == 0, res_exp.stdout
    assert pack_path.is_file()

    res_ver = runner.invoke(cli_app, ["pack", "verify", str(pack_path), "--json"])
    assert res_ver.exit_code == 0
    assert orjson.loads(res_ver.stdout)["data"]["ok"] is True

    res_imp = runner.invoke(cli_app, ["pack", "import", str(pack_path), "--dry-run", "--json"])
    assert res_imp.exit_code == 0
    assert orjson.loads(res_imp.stdout)["data"]["dry_run"] is True
