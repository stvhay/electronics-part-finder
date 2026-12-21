"""Unit tests for Layer-D design collateral, ToS/NDA-safe spec packs, and CLI commands."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sqlite3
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
from epf.core.blobs import BlobError, BlobStore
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
    delete_collateral,
    get_collateral,
    list_collateral,
    load_unacknowledged_errata,
)
from epf.silicon_truth.curves import (
    CURVE_TYPE_DEFAULTS,
    BehavioralCurve,
    CurvePoint,
    CurveType,
    get_curve,
    upsert_curve,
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
    SpecPackError,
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
            "efficiency_vs_iout",
            "i_out_a",
            "A",
            "efficiency_pct",
            "pct",
            "{}",
            "[[0.1,85.0],[0.5,92.0]]",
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
            "--manufacturer",
            "STMicroelectronics",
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
    assert added["base_electrical_key"] == "stmicroelectronics:STM32U575RIT6"
    assert added["blob_sha256"] is not None

    res_list = runner.invoke(
        cli_app,
        [
            "collateral",
            "list",
            "STM32U575RIT6",
            "--manufacturer",
            "STMicroelectronics",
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


# =============================================================================
# Verify-M7c R1 Closure Tests: F1, F2, F3, F4, F5, F9
# =============================================================================


def _write_json_pack(
    path: Path,
    payload: dict[str, Any],
    *,
    extra_wrapper_fields: dict[str, Any] | None = None,
    counts: dict[str, int] | None = None,
) -> Path:
    payload_bytes = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    manifest: dict[str, Any] = {
        "schema_version": SPEC_PACK_SCHEMA_VERSION,
        "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
    }
    if counts is not None:
        manifest["counts"] = counts
    wrapper: dict[str, Any] = {"manifest": manifest, "payload": payload}
    if extra_wrapper_fields:
        wrapper.update(extra_wrapper_fields)
    path.write_bytes(orjson.dumps(wrapper, option=orjson.OPT_SORT_KEYS))
    return path


def _write_tar_pack(
    path: Path,
    payload: dict[str, Any],
    *,
    counts: dict[str, int] | None = None,
) -> Path:
    payload_bytes = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()
    manifest: dict[str, Any] = {
        "schema_version": SPEC_PACK_SCHEMA_VERSION,
        "files": {"pack.json": payload_sha},
        "payload_sha256": payload_sha,
    }
    if counts is not None:
        manifest["counts"] = counts
    manifest_bytes = orjson.dumps(manifest, option=orjson.OPT_SORT_KEYS)
    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for name, data in (("manifest.json", manifest_bytes), ("pack.json", payload_bytes)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    path.write_bytes(buf.getvalue())
    return path


@pytest.mark.parametrize("global_store_state", ["fresh", "existing"])
@pytest.mark.parametrize("via", ["api", "cli"])
def test_f1_project_only_blob_never_escapes_to_global(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    global_store_state: str,
    via: str,
) -> None:
    """F1: Project-only bytes cannot escape to global store via API or CLI; retries still fail."""
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    g_blobs_dir = epf_home / "blobs"
    p_blobs_dir = proj_root / ".epf" / "blobs"

    g_blobs = BlobStore(g_blobs_dir)
    p_blobs = BlobStore(p_blobs_dir)

    if global_store_state == "existing":
        g_blobs.put_bytes(b"PREEXISTING_PUBLIC_SEED")

    nda_bytes = b"TOP-SECRET-NDA-ERRATA-CONTENT-F1"
    nda_file = tmp_path / "nda_errata.pdf"
    nda_file.write_bytes(nda_bytes)
    nda_rec = p_blobs.put_bytes(nda_bytes)

    shared_bytes = b"SHARED_PUBLIC_DATASHEET_BYTES"
    shared_file = tmp_path / "shared_public.pdf"
    shared_file.write_bytes(shared_bytes)
    g_blobs.put_bytes(shared_bytes) if global_store_state == "existing" else None
    p_blobs.put_bytes(shared_bytes)

    new_pub_bytes = b"BRAND_NEW_PUBLIC_APPNOTE_BYTES"
    new_pub_file = tmp_path / "new_pub.pdf"
    new_pub_file.write_bytes(new_pub_bytes)

    gdb = _new_db(epf_home / "kb.sqlite")
    pdb = _new_db(proj_root / ".epf" / "local.sqlite")
    part = _make_part()
    gdb.upsert_part(part)
    pdb.register_blob(
        sha256=nda_rec.sha256,
        size_bytes=nda_rec.size_bytes,
        rel_path=nda_rec.rel_path,
        scope=Scope.PROJECT,
    )

    if via == "api":
        # 1. Project-only bytes must be rejected AND leave zero global artifacts; retry also fails.
        for attempt in range(2):
            with pytest.raises(ValueError, match="project-local NDA blob"):
                add_collateral(
                    gdb,
                    DesignCollateral(
                        collateral_id=f"col-nda-leak-{attempt}",
                        scope=Scope.GLOBAL,
                        base_electrical_key=part.base_electrical_key,
                        collateral_type=CollateralType.ERRATA,
                        title="Should never land",
                    ),
                    blob_path=nda_file,
                    blobs=g_blobs,
                    project_db=pdb,
                    project_blobs=p_blobs,
                    global_blobs=g_blobs if global_store_state == "existing" else None,
                )
            assert not g_blobs.exists(nda_rec.sha256)
            assert (
                gdb.connection.execute(
                    "SELECT COUNT(*) FROM blobs WHERE sha256 = ?", (nda_rec.sha256,)
                ).fetchone()[0]
                == 0
            )
            assert (
                gdb.connection.execute(
                    "SELECT COUNT(*) FROM design_collateral WHERE collateral_id = ?",
                    (f"col-nda-leak-{attempt}",),
                ).fetchone()[0]
                == 0
            )

        # 2. Embedded 64-hex project-only digest in text/metadata is also rejected before write.
        with pytest.raises(ValueError, match="project-local NDA blob"):
            add_collateral(
                gdb,
                DesignCollateral(
                    collateral_id="col-embed-leak",
                    scope=Scope.GLOBAL,
                    base_electrical_key=part.base_electrical_key,
                    collateral_type=CollateralType.ERRATA,
                    title="Embedded ref",
                    summary=f"See {nda_rec.sha256}",
                ),
                blob_path=new_pub_file,
                blobs=g_blobs,
                project_db=pdb,
                project_blobs=p_blobs,
                global_blobs=g_blobs if global_store_state == "existing" else None,
            )
        new_pub_sha = hashlib.sha256(new_pub_bytes).hexdigest()
        assert not g_blobs.exists(new_pub_sha)

        # 3. Shared-public bytes succeed when pre-existing in global store (and fail when fresh).
        if global_store_state == "existing":
            saved_shared = add_collateral(
                gdb,
                DesignCollateral(
                    collateral_id="col-shared-ok",
                    scope=Scope.GLOBAL,
                    base_electrical_key=part.base_electrical_key,
                    collateral_type=CollateralType.APP_NOTE,
                    title="Shared public note",
                ),
                blob_path=shared_file,
                blobs=g_blobs,
                project_db=pdb,
                project_blobs=p_blobs,
                global_blobs=g_blobs,
            )
            assert saved_shared.blob_sha256 == hashlib.sha256(shared_bytes).hexdigest()

        # 4. Brand new public bytes succeed cleanly.
        saved_new = add_collateral(
            gdb,
            DesignCollateral(
                collateral_id="col-new-pub-ok",
                scope=Scope.GLOBAL,
                base_electrical_key=part.base_electrical_key,
                collateral_type=CollateralType.APP_NOTE,
                title="New public note",
            ),
            blob_path=new_pub_file,
            blobs=g_blobs,
            project_db=pdb,
            project_blobs=p_blobs,
            global_blobs=g_blobs if global_store_state == "existing" else None,
        )
        assert saved_new.blob_sha256 == new_pub_sha
        assert g_blobs.exists(new_pub_sha)
    else:
        gdb.close()
        pdb.close()
        monkeypatch.setenv("EPF_HOME", str(epf_home))
        monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))
        cli_app = typer.Typer()
        register_collateral_commands(cli_app)
        runner = CliRunner()

        for _attempt in range(2):
            res = runner.invoke(
                cli_app,
                [
                    "collateral",
                    "add",
                    "STM32U575RIT6",
                    "--type",
                    "errata",
                    "--title",
                    "CLI NDA leak attempt",
                    "--file",
                    str(nda_file),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            )
            assert res.exit_code == int(ExitCode.USAGE_ERROR), res.stdout
            assert not g_blobs.exists(nda_rec.sha256)

        with Database(epf_home / "kb.sqlite", read_only=True) as check_db:
            assert (
                check_db.connection.execute(
                    "SELECT COUNT(*) FROM blobs WHERE sha256 = ?", (nda_rec.sha256,)
                ).fetchone()[0]
                == 0
            )
            assert (
                check_db.connection.execute("SELECT COUNT(*) FROM design_collateral").fetchone()[0]
                == 0
            )

        # Shared-public (if existing) and new-public succeed via CLI.
        if global_store_state == "existing":
            res_shared = runner.invoke(
                cli_app,
                [
                    "collateral",
                    "add",
                    "STM32U575RIT6",
                    "--type",
                    "app_note",
                    "--title",
                    "CLI shared public",
                    "--file",
                    str(shared_file),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            )
            assert res_shared.exit_code == 0, res_shared.stdout

        res_pub = runner.invoke(
            cli_app,
            [
                "collateral",
                "add",
                "STM32U575RIT6",
                "--type",
                "app_note",
                "--title",
                "CLI new public",
                "--file",
                str(new_pub_file),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        )
        assert res_pub.exit_code == 0, res_pub.stdout
        return

    gdb.close()
    pdb.close()


@pytest.mark.parametrize("fmt", ["json", "tar.gz"])
@pytest.mark.parametrize(
    ("provider", "fixture_name"),
    [
        ("arrow", "search_buck.json"),
        ("nexar", "multi_match_imu.json"),
        ("farnell", "search_mcu.json"),
    ],
)
def test_f2_spec_pack_rejects_embedded_distributor_payloads_and_tiers(
    tmp_path: Path,
    fmt: str,
    provider: str,
    fixture_name: str,
) -> None:
    """F2: Frozen portable schemas reject distributor payloads, tiers, and extra wrapper keys."""
    fixtures_dir = Path(__file__).resolve().parents[1] / "fixtures" / "sourcing"
    dist_payload = json.loads((fixtures_dir / provider / fixture_name).read_text(encoding="utf-8"))
    base_key = "stmicroelectronics:STM32U575RIT6"

    # 1. Export rejects distributor fixture embedded in PinMap/Collateral metadata.
    src_db = _new_db(tmp_path / "src_meta.sqlite")
    src_db.upsert_part(_make_part())
    pm_bad_meta = _make_pinmap(base_key).model_copy(update={"metadata": {"raw": dist_payload}})
    upsert_pinmap(src_db, pm_bad_meta)
    with pytest.raises(ToSViolationError):
        export_spec_pack(src_db, tmp_path / f"bad_meta.{fmt}", pack_format=fmt)
    src_db.close()

    # 2. Export rejects distributor_api on PinMap primary_source_tier and per-pin source_tier.
    for mode in ("primary", "per_pin"):
        tier_db = _new_db(tmp_path / f"src_tier_{mode}.sqlite")
        tier_db.upsert_part(_make_part())
        if mode == "primary":
            pm_dist = _make_pinmap(base_key).model_copy(
                update={"primary_source_tier": SourceTier.DISTRIBUTOR_API}
            )
        else:
            bad_pin = PinRecord(
                pin_number="1",
                pin_name="VBAT",
                direction=PinDirection.POWER_IN,
                power_domain="VDD_3V3",
                source_tier=SourceTier.DISTRIBUTOR_API,
            )
            pm_dist = _make_pinmap(base_key).model_copy(update={"pins": [bad_pin]})
        upsert_pinmap(tier_db, pm_dist)
        with pytest.raises(ToSViolationError, match="distributor_api"):
            export_spec_pack(tier_db, tmp_path / f"bad_tier_{mode}.{fmt}", pack_format=fmt)
        tier_db.close()

    # 3. Verify and import reject crafted valid-checksum packs with embedded fixtures & tiers.
    dst_db = _new_db(tmp_path / "dst.sqlite")
    writer = _write_json_pack if fmt == "json" else _write_tar_pack

    crafted_meta = writer(
        tmp_path / f"crafted_meta.{fmt}",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "design_collateral": [
                DesignCollateral(
                    collateral_id="col-bad-meta",
                    scope=Scope.GLOBAL,
                    base_electrical_key=base_key,
                    collateral_type=CollateralType.APP_NOTE,
                    title="Sneaky distributor dump",
                    metadata={"catalog_dump": dist_payload},
                ).model_dump(mode="json")
            ],
        },
    )
    with pytest.raises(ToSViolationError):
        verify_spec_pack(crafted_meta)
    with pytest.raises(ToSViolationError):
        import_spec_pack(crafted_meta, dst_db)

    crafted_pm_primary = writer(
        tmp_path / f"crafted_pm_primary.{fmt}",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "pinmaps": [
                _make_pinmap(base_key)
                .model_copy(update={"primary_source_tier": SourceTier.DISTRIBUTOR_API})
                .model_dump(mode="json")
            ],
        },
    )
    with pytest.raises(ToSViolationError, match="distributor_api"):
        verify_spec_pack(crafted_pm_primary)
    with pytest.raises(ToSViolationError, match="distributor_api"):
        import_spec_pack(crafted_pm_primary, dst_db)

    crafted_pm_pin = writer(
        tmp_path / f"crafted_pm_pin.{fmt}",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "pinmaps": [
                _make_pinmap(base_key)
                .model_copy(
                    update={
                        "pins": [
                            PinRecord(
                                pin_number="1",
                                pin_name="VBAT",
                                direction=PinDirection.POWER_IN,
                                source_tier=SourceTier.DISTRIBUTOR_API,
                            )
                        ]
                    }
                )
                .model_dump(mode="json")
            ],
        },
    )
    with pytest.raises(ToSViolationError, match="distributor_api"):
        verify_spec_pack(crafted_pm_pin)
    with pytest.raises(ToSViolationError, match="distributor_api"):
        import_spec_pack(crafted_pm_pin, dst_db)

    # 4. JSON wrapper rejects extra top-level 'offers' field even with valid recomputed checksum.
    if fmt == "json":
        extra_offers_pack = _write_json_pack(
            tmp_path / "extra_offers.json",
            {"schema_version": SPEC_PACK_SCHEMA_VERSION},
            extra_wrapper_fields={"offers": [dist_payload]},
        )
        with pytest.raises(ToSViolationError, match="offers"):
            verify_spec_pack(extra_offers_pack)
        with pytest.raises(ToSViolationError, match="offers"):
            import_spec_pack(extra_offers_pack, dst_db)

        extra_unknown_pack = _write_json_pack(
            tmp_path / "extra_unknown.json",
            {"schema_version": SPEC_PACK_SCHEMA_VERSION},
            extra_wrapper_fields={"unexpected_section": []},
        )
        with pytest.raises(PackIntegrityError, match="Unexpected top-level"):
            verify_spec_pack(extra_unknown_pack)

    # 5. Valid engineering control with allowlisted scalar metadata succeeds end-to-end.
    ctrl_db = _new_db(tmp_path / "ctrl.sqlite")
    ctrl_db.upsert_part(_make_part())
    upsert_pinmap(
        ctrl_db,
        _make_pinmap(base_key).model_copy(
            update={"metadata": {"parser": "pinmux-stm32-xml-v1", "verification_note": "Rev 3"}}
        ),
    )
    add_collateral(
        ctrl_db,
        DesignCollateral(
            collateral_id="col-ctrl-1",
            scope=Scope.GLOBAL,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            title="Valid erratum",
            metadata={"document_revision": "Rev4", "note": "Verified against PDF"},
        ),
    )
    ctrl_pack = tmp_path / f"ctrl.{fmt}"
    export_spec_pack(ctrl_db, ctrl_pack, pack_format=fmt)
    assert verify_spec_pack(ctrl_pack).ok is True
    imp = import_spec_pack(ctrl_pack, dst_db)
    assert imp.imported["pinmaps"] == 1
    assert imp.imported["design_collateral"] == 1

    ctrl_db.close()
    dst_db.close()


def test_f3_nda_ownership_preflight_cross_scope_collisions_and_get_collateral(
    tmp_path: Path,
) -> None:
    """F3: Enforce NDA ownership across filtered/unfiltered export, import collisions, and get."""
    gdb = _new_db(tmp_path / "g.sqlite")
    pdb = _new_db(tmp_path / "p.sqlite")
    g_blobs = BlobStore(tmp_path / "g_blobs")
    p_blobs = BlobStore(tmp_path / "p_blobs")

    pub_part = _make_part("STM32U575RIT6")
    nda_in_global = _make_part(
        "SECRET-GLOBAL-NDA",
        mfr_norm="acme",
        mfr_display="Acme",
        scope=Scope.GLOBAL,
        is_custom_nda=True,
    )
    gdb.upsert_part(pub_part)
    gdb.upsert_part(nda_in_global)
    gdb.insert_claim(_make_claim(pub_part.base_electrical_key, "idd_run_a", 0.01, "A"))
    gdb.insert_claim(_make_claim(nda_in_global.base_electrical_key, "vcore_v", 1.1, "V"))

    # Unfiltered export fails when global DB has an is_custom_nda=True part.
    with pytest.raises(NdaPackExportError):
        export_spec_pack(gdb, tmp_path / "unfiltered.json")

    # Filtered export targeting the NDA part also fails.
    with pytest.raises(NdaPackExportError):
        export_spec_pack(gdb, tmp_path / "filtered_nda.json", mpn_filters=["SECRET-GLOBAL-NDA"])

    # Filtered export targeting ONLY the unrelated public part succeeds.
    pub_pack = tmp_path / "filtered_pub.json"
    exp_pub = export_spec_pack(gdb, pub_pack, mpn_filters=["STM32U575RIT6"])
    assert exp_pub.counts["claims"] == 1

    # Project-only digest reference is blocked on both export and import.
    nda_blob = p_blobs.put_bytes(b"PROJECT_ONLY_BLOB_FOR_F3")
    export_clean_db = _new_db(tmp_path / "exp_clean.sqlite")
    export_clean_db.upsert_part(pub_part)
    add_collateral(
        export_clean_db,
        DesignCollateral(
            collateral_id="col-proj-digest-ref",
            scope=Scope.GLOBAL,
            base_electrical_key=pub_part.base_electrical_key,
            collateral_type=CollateralType.ERRATA,
            title="Cites project blob",
            blob_sha256=nda_blob.sha256,
        ),
    )
    with pytest.raises(NdaPackExportError, match="Project-local NDA blob digest"):
        export_spec_pack(
            export_clean_db,
            tmp_path / "bad_digest.json",
            project_db=pdb,
            project_blobs=p_blobs,
            global_blobs=g_blobs,
        )
    # Export without project_blobs succeeds, then import WITH project_blobs blocks it.
    digest_pack = tmp_path / "digest_pack.json"
    export_spec_pack(export_clean_db, digest_pack)
    dst_db = _new_db(tmp_path / "dst_f3.sqlite")
    with pytest.raises(NdaPackExportError, match="Project-local NDA blob digest"):
        import_spec_pack(
            digest_pack,
            dst_db,
            project_db=pdb,
            project_blobs=p_blobs,
            global_blobs=g_blobs,
        )

    # Cross-scope ID collision on design_collateral and behavioral_curves.
    dst_db.connection.execute(
        """
        INSERT INTO design_collateral (
            collateral_id, scope, base_electrical_key, package_code, collateral_type,
            doc_code, title, summary, severity, affected_pins_json,
            affected_revisions_json, source_url, blob_sha256, published_at,
            acknowledged_default, metadata_json, created_at, updated_at
        ) VALUES (?, 'project', ?, '', 'errata', 'NDA-1', 'Project row', NULL, 'warning',
                  '[]', '[]', NULL, NULL, NULL, 0, '{}',
                  '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00')
        """,
        ("col-collision-1", pub_part.base_electrical_key),
    )
    # Unscoped get_collateral MUST ignore the scope='project' row planted in nominal global DB!
    assert get_collateral(dst_db, "col-collision-1") is None
    assert list_collateral(dst_db, base_electrical_key=pub_part.base_electrical_key) == []

    # Direct add_collateral rejects overwriting scope='project' row to scope='global'.
    with pytest.raises(ValueError, match="Cross-scope collision"):
        add_collateral(
            dst_db,
            DesignCollateral(
                collateral_id="col-collision-1",
                scope=Scope.GLOBAL,
                base_electrical_key=pub_part.base_electrical_key,
                collateral_type=CollateralType.ERRATA,
                title="Attempt overwrite",
            ),
        )

    # Spec-pack import rejects cross-scope collateral_id collision (dry_run and real).
    col_pack = _write_json_pack(
        tmp_path / "col_collide.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "design_collateral": [
                DesignCollateral(
                    collateral_id="col-collision-1",
                    scope=Scope.GLOBAL,
                    base_electrical_key=pub_part.base_electrical_key,
                    collateral_type=CollateralType.ERRATA,
                    title="Attempt pack overwrite",
                ).model_dump(mode="json")
            ],
        },
    )
    for dry in (True, False):
        with pytest.raises(NdaPackExportError, match="Cross-scope collision"):
            import_spec_pack(col_pack, dst_db, dry_run=dry)
    assert (
        dst_db.connection.execute(
            "SELECT scope FROM design_collateral WHERE collateral_id = 'col-collision-1'"
        ).fetchone()["scope"]
        == "project"
    )

    # Spec-pack import rejects cross-scope behavioral_curves.curve_id collision.
    dst_db.connection.execute(
        """
        INSERT INTO behavioral_curves (
            curve_id, scope, base_electrical_key, package_code, curve_type,
            x_key, x_unit, y_key, y_unit, conditions_json, points_json,
            source_tier, source_vendor, source_blob_sha256, metadata_json,
            created_at, updated_at
        ) VALUES ('curve-collision-1', 'project', ?, '', 'efficiency_vs_iout',
                  'i_out_a', 'A', 'efficiency_pct', 'pct', '{}', '[[0.1,85.0],[0.5,92.0]]',
                  'datasheet_verified', 'Acme', NULL, '{}',
                  '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00')
        """,
        (pub_part.base_electrical_key,),
    )
    curve_pack = _write_json_pack(
        tmp_path / "curve_collide.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "behavioral_curves": [
                {
                    "curve_id": "curve-collision-1",
                    "scope": "global",
                    "base_electrical_key": pub_part.base_electrical_key,
                    "package_code": "",
                    "curve_type": "efficiency_vs_iout",
                    "x_key": "i_out_a",
                    "x_unit": "A",
                    "y_key": "efficiency_pct",
                    "y_unit": "pct",
                    "conditions_json": {},
                    "points_json": [[0.1, 85.0], [0.5, 92.0]],
                    "source_tier": "datasheet_verified",
                    "source_vendor": "Acme",
                    "source_blob_sha256": None,
                    "metadata_json": {},
                    "created_at": "2026-12-20T00:00:00+00:00",
                    "updated_at": "2026-12-20T00:00:00+00:00",
                }
            ],
        },
    )
    for dry in (True, False):
        with pytest.raises(NdaPackExportError, match="Cross-scope collision"):
            import_spec_pack(curve_pack, dst_db, dry_run=dry)
    assert (
        dst_db.connection.execute(
            "SELECT scope FROM behavioral_curves WHERE curve_id = 'curve-collision-1'"
        ).fetchone()["scope"]
        == "project"
    )

    gdb.close()
    pdb.close()
    export_clean_db.close()
    dst_db.close()


def test_f4_atomic_import_rollback_and_dry_run_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: Failed imports leave ZERO mutations across all KB tables and openness DB."""
    from epf.silicon_truth import spec_pack as sp_mod

    base_key = "stmicroelectronics:STM32U575RIT6"
    valid_claim = _make_claim(base_key, "idd_run_a", 0.012, "A").model_dump(mode="json")
    valid_pinmap = _make_pinmap(base_key).model_dump(mode="json")
    valid_col = DesignCollateral(
        collateral_id="col-atomic-1",
        scope=Scope.GLOBAL,
        base_electrical_key=base_key,
        collateral_type=CollateralType.ERRATA,
        title="Atomic erratum",
    ).model_dump(mode="json")
    valid_curve = {
        "curve_id": "curve-atomic-1",
        "scope": "global",
        "base_electrical_key": base_key,
        "package_code": "LQFP-64",
        "curve_type": "efficiency_vs_iout",
        "x_key": "i_out_a",
        "x_unit": "A",
        "y_key": "efficiency_pct",
        "y_unit": "pct",
        "conditions_json": {"vin_v": 3.3},
        "points_json": [[0.1, 85.0], [0.5, 92.0]],
        "source_tier": "datasheet_verified",
        "source_vendor": "STMicro",
        "source_blob_sha256": None,
        "metadata_json": {},
        "created_at": "2026-12-20T00:00:00+00:00",
        "updated_at": "2026-12-20T00:00:00+00:00",
    }
    valid_override = OpennessOverride(
        identifier="STM32U575RIT6",
        openness_class=OpennessClass.OPEN_NO_BLOB,
        evidence_url_or_ref="https://example.invalid/mainline",
    ).model_dump(mode="json")

    def _assert_all_empty(db: Database, open_path: Path) -> None:
        for tbl in (
            "spec_claims",
            "pinmaps",
            "pin_records",
            "power_sequencing",
            "design_collateral",
            "behavioral_curves",
        ):
            assert db.connection.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, tbl
        if open_path.exists():
            with OpennessStore(open_path, read_only=True) as ostore:
                assert ostore.list_overrides() == []

    # 1. Malformed last curve `behavioral_curves: [{}]` rejected by verify, dry_run, and import.
    bad_curve_pack = _write_json_pack(
        tmp_path / "bad_curve.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [valid_claim],
            "pinmaps": [valid_pinmap],
            "design_collateral": [valid_col],
            "behavioral_curves": [{}],
            "openness_overrides": [valid_override],
        },
    )
    dst1 = _new_db(tmp_path / "dst1.sqlite")
    open1 = tmp_path / "open1.sqlite"
    with pytest.raises(PackIntegrityError):
        verify_spec_pack(bad_curve_pack)
    for dry in (True, False):
        with pytest.raises(PackIntegrityError):
            import_spec_pack(bad_curve_pack, dst1, openness_db_path=open1, dry_run=dry)
    _assert_all_empty(dst1, open1)
    dst1.close()

    # 2. Malformed openness override rejected upfront with zero mutations.
    bad_ov_pack = _write_json_pack(
        tmp_path / "bad_ov.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [valid_claim],
            "pinmaps": [valid_pinmap],
            "design_collateral": [valid_col],
            "behavioral_curves": [valid_curve],
            "openness_overrides": [
                {
                    "identifier": "STM32U575RIT6",
                    "openness_class": "open_no_blob",
                    "evidence_url_or_ref": "https://example.invalid/mainline",
                    "commit_sha": "not-a-40-char-sha",
                }
            ],
        },
    )
    dst2 = _new_db(tmp_path / "dst2.sqlite")
    open2 = tmp_path / "open2.sqlite"
    with pytest.raises(PackIntegrityError):
        verify_spec_pack(bad_ov_pack)
    for dry in (True, False):
        with pytest.raises(PackIntegrityError):
            import_spec_pack(bad_ov_pack, dst2, openness_db_path=open2, dry_run=dry)
    _assert_all_empty(dst2, open2)
    dst2.close()

    # 3. Inject runtime failure at each write stage -> entire transaction rolls back cleanly.
    good_pack = _write_json_pack(
        tmp_path / "good_atomic.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [valid_claim],
            "pinmaps": [valid_pinmap],
            "design_collateral": [valid_col],
            "behavioral_curves": [valid_curve],
            "openness_overrides": [valid_override],
        },
    )
    for hook_name in (
        "_upsert_pinmap_in_conn",
        "_upsert_collateral_in_conn",
        "_upsert_curve_in_conn",
        "_put_override_in_conn",
    ):
        dst_stage = _new_db(tmp_path / f"dst_{hook_name}.sqlite")
        open_stage = tmp_path / f"open_{hook_name}.sqlite"

        def _boom(*_args: Any, _name: str = hook_name, **_kwargs: Any) -> None:
            raise RuntimeError(f"Injected failure in {_name}")

        with monkeypatch.context() as mp:
            mp.setattr(sp_mod, hook_name, _boom)
            with pytest.raises(RuntimeError, match="Injected failure"):
                import_spec_pack(good_pack, dst_stage, openness_db_path=open_stage, dry_run=False)
        _assert_all_empty(dst_stage, open_stage)
        dst_stage.close()


def test_f5_bounded_archive_decompression_and_metadata_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F5: Enforce file size, decompressed stream, member count, PAX/GNU, and truncation caps."""
    from epf.silicon_truth import spec_pack as sp_mod

    # 1. PAX metadata bomb rejected under reduced MAX_TAR_METADATA_BYTES.
    pax_tar = tmp_path / "pax_bomb.tar.gz"
    payload_bytes = orjson.dumps(
        {"schema_version": SPEC_PACK_SCHEMA_VERSION}, option=orjson.OPT_SORT_KEYS
    )
    manifest_bytes = orjson.dumps(
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "files": {"pack.json": hashlib.sha256(payload_bytes).hexdigest()},
        },
        option=orjson.OPT_SORT_KEYS,
    )
    with tarfile.open(pax_tar, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo(name="manifest.json")
        info.size = len(manifest_bytes)
        info.pax_headers = {"comment": "A" * 16384}
        tf.addfile(info, io.BytesIO(manifest_bytes))
        info2 = tarfile.TarInfo(name="pack.json")
        info2.size = len(payload_bytes)
        tf.addfile(info2, io.BytesIO(payload_bytes))

    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_TAR_METADATA_BYTES", 4096)
        with pytest.raises(PackIntegrityError):
            verify_spec_pack(pax_tar)

    # 2. GNU longname metadata bomb rejected.
    gnu_tar = tmp_path / "gnu_bomb.tar.gz"
    with tarfile.open(gnu_tar, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        info = tarfile.TarInfo(name="a" * 5000 + ".json")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"{}"))
    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_TAR_METADATA_BYTES", 4096)
        with pytest.raises(PackIntegrityError):
            verify_spec_pack(gnu_tar)

    # 3. Many headers (> MAX_TAR_MEMBERS) rejected.
    many_tar = tmp_path / "many.tar.gz"
    with tarfile.open(many_tar, "w:gz") as tf:
        for idx in range(5):
            info = tarfile.TarInfo(name="manifest.json" if idx == 0 else f"f{idx}.json")
            info.size = 2
            tf.addfile(info, io.BytesIO(b"{}"))
    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_TAR_MEMBERS", 3)
        with pytest.raises(PackIntegrityError):
            verify_spec_pack(many_tar)

    # 4. Aggregate expansion bomb (tiny compressed .tar.gz expanding past MAX_UNCOMPRESSED_BYTES).
    bomb_tar = tmp_path / "bomb.tar.gz"
    zero_payload = b" " * (256 * 1024)
    with tarfile.open(bomb_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="pack.json")
        info.size = len(zero_payload)
        tf.addfile(info, io.BytesIO(zero_payload))
    assert bomb_tar.stat().st_size < 4096  # Highly compressed
    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_UNCOMPRESSED_BYTES", 32 * 1024)
        mp.setattr(sp_mod, "MAX_MEMBER_BYTES", 32 * 1024)
        with pytest.raises(PackIntegrityError):
            verify_spec_pack(bomb_tar)

    # 5. Oversized JSON and oversized .tar.gz rejected before loading.
    valid_json = _write_json_pack(
        tmp_path / "oversized.json",
        {"schema_version": SPEC_PACK_SCHEMA_VERSION, "mpn_filter": ["A" * 2048]},
    )
    valid_tar = _write_tar_pack(
        tmp_path / "oversized.tar.gz",
        {"schema_version": SPEC_PACK_SCHEMA_VERSION, "mpn_filter": ["B" * 2048]},
    )
    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_PACK_FILE_BYTES", 128)
        with pytest.raises(PackIntegrityError, match="exceeds maximum allowed size"):
            verify_spec_pack(valid_json)
        with pytest.raises(PackIntegrityError, match="exceeds maximum allowed size"):
            verify_spec_pack(valid_tar)

    # 6. Truncated gzip stream rejected.
    trunc_tar = tmp_path / "truncated.tar.gz"
    raw_tar_bytes = valid_tar.read_bytes()
    trunc_tar.write_bytes(raw_tar_bytes[:-10])
    with pytest.raises(PackIntegrityError):
        verify_spec_pack(trunc_tar)

    # 7. Valid near-limit round-trip succeeds under tight caps.
    near_tar = _write_tar_pack(
        tmp_path / "near_limit.tar.gz",
        {"schema_version": SPEC_PACK_SCHEMA_VERSION, "mpn_filter": ["STM32U575RIT6"]},
    )
    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "MAX_PACK_FILE_BYTES", near_tar.stat().st_size + 64)
        mp.setattr(sp_mod, "MAX_UNCOMPRESSED_BYTES", 20 * 1024)
        mp.setattr(sp_mod, "MAX_MEMBER_BYTES", 4096)
        mp.setattr(sp_mod, "MAX_TAR_MEMBERS", 2)
        mp.setattr(sp_mod, "MAX_TAR_METADATA_BYTES", 4096)
        rep = verify_spec_pack(near_tar)
        assert rep.ok is True


def test_f9_unresolved_errata_identity_lifecycle_and_bom_strict_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9: Unresolved bare MPN rejected; pre-discovery canonical/manufacturer errata stay linked."""
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))

    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    # 1. Bare unresolved MPN is rejected with exit 2 + actionable hint, creating no DB.
    res_bare = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "STM32U575RIT6",
            "--type",
            "errata",
            "--severity",
            "critical",
            "--doc-code",
            "ES0514",
            "--title",
            "Critical boot hang",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_bare.exit_code == int(ExitCode.USAGE_ERROR), res_bare.stdout
    err_msg = orjson.loads(res_bare.stdout)["data"]["error"]
    assert "--manufacturer" in err_msg
    assert not (epf_home / "kb.sqlite").exists()

    # 2. Add erratum BEFORE part discovery with --manufacturer -> later insert canonical part.
    res_pre = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "STM32U575RIT6",
            "--manufacturer",
            "STMicroelectronics",
            "--type",
            "errata",
            "--severity",
            "critical",
            "--doc-code",
            "ES0514",
            "--title",
            "Critical boot hang",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_pre.exit_code == 0, res_pre.stdout
    assert (
        orjson.loads(res_pre.stdout)["data"]["base_electrical_key"]
        == "stmicroelectronics:STM32U575RIT6"
    )

    # Also add a packaging-variant erratum via canonical key BEFORE discovery (TI R vs T reel).
    res_pkg = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "TI:TPS62840YBGR",
            "--type",
            "errata",
            "--severity",
            "critical",
            "--doc-code",
            "TI-ERR-840",
            "--title",
            "Burst mode overshoot",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_pkg.exit_code == 0, res_pkg.stdout
    assert (
        orjson.loads(res_pkg.stdout)["data"]["base_electrical_key"]
        == "texas_instruments:TPS62840YBG"
    )

    # Later discover & insert canonical parts into DB (including T reel variant TPS62840YBGT).
    with Database(epf_home / "kb.sqlite") as gdb:
        gdb.migrate()
        gdb.upsert_part(_make_part("STM32U575RIT6"))
        gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPS62840YBGT",
                mpn_display="TPS62840YBGT",
                base_electrical_key="texas_instruments:TPS62840YBG",
                package_code="DSBGA-6",
                category="power_ics",
            )
        )

    # `collateral list` now finds BOTH via bare MPNs!
    res_list_stm = runner.invoke(
        cli_app,
        ["collateral", "list", "STM32U575RIT6", "--project-root", str(proj_root), "--json"],
    )
    assert res_list_stm.exit_code == 0
    assert orjson.loads(res_list_stm.stdout)["data"]["count"] == 1

    res_list_ti = runner.invoke(
        cli_app,
        ["collateral", "list", "TPS62840YBGT", "--project-root", str(proj_root), "--json"],
    )
    assert res_list_ti.exit_code == 0
    assert orjson.loads(res_list_ti.stdout)["data"]["count"] == 1

    # Strict `epf bom check --strict` exits 3 before ack and 0 after ack for both parts!
    bom_unacked = BomDocument(
        lines=[
            BomLine(refdes=["U1"], mpn="STM32U575RIT6"),
            BomLine(refdes=["U2"], mpn="TPS62840YBGT"),
        ]
    )
    bom_path = tmp_path / "f9_bom.yaml"
    save_bom_yaml(bom_unacked, bom_path)
    res_chk_fail = runner.invoke(
        root_app,
        ["bom", "check", "--strict", "--bom", str(bom_path), "--json"],
    )
    assert res_chk_fail.exit_code == int(ExitCode.GATE_FAIL), res_chk_fail.stdout
    chk_data = orjson.loads(res_chk_fail.stdout)["data"]
    assert chk_data["flag_counts"].get("ERRATA_UNACKNOWLEDGED") == 2

    bom_acked = BomDocument(
        lines=[
            BomLine(refdes=["U1"], mpn="STM32U575RIT6", acknowledged_errata=["ES0514"]),
            BomLine(refdes=["U2"], mpn="TPS62840YBGT", acknowledged_errata=["TI-ERR-840"]),
        ]
    )
    save_bom_yaml(bom_acked, bom_path)
    res_chk_ok = runner.invoke(
        root_app,
        ["bom", "check", "--strict", "--bom", str(bom_path), "--json"],
    )
    assert res_chk_ok.exit_code == int(ExitCode.OK), res_chk_ok.stdout

    # 3. Manufacturer collision (TI LM358 vs ST LM358): bare add/list rejected; qualified works.
    with Database(epf_home / "kb.sqlite") as gdb:
        gdb.upsert_part(_make_part("LM358", mfr_norm="texas_instruments", mfr_display="TI"))
        gdb.upsert_part(
            _make_part("LM358", mfr_norm="stmicroelectronics", mfr_display="STMicroelectronics")
        )

    res_ambig_add = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "LM358",
            "--type",
            "errata",
            "--title",
            "Ambiguous",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_ambig_add.exit_code == int(ExitCode.USAGE_ERROR)

    res_ambig_list = runner.invoke(
        cli_app,
        ["collateral", "list", "LM358", "--project-root", str(proj_root), "--json"],
    )
    assert res_ambig_list.exit_code == int(ExitCode.USAGE_ERROR)

    res_ti_add = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "LM358",
            "--manufacturer",
            "Texas Instruments",
            "--type",
            "errata",
            "--severity",
            "critical",
            "--doc-code",
            "TI-LM358-E1",
            "--title",
            "TI LM358 input clamp",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_ti_add.exit_code == 0, res_ti_add.stdout

    with Database(epf_home / "kb.sqlite", read_only=True) as ro_db:
        # ST LM358 line must NOT falsely trigger TI LM358 erratum.
        st_rep = audit_bom(
            BomDocument(lines=[BomLine(refdes=["U1"], mpn="LM358", manufacturer="ST")]),
            global_db=ro_db,
            strict=True,
        )
        assert not any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in st_rep.all_flags)
        assert st_rep.ok

        # TI LM358 line MUST trigger TI LM358 erratum.
        ti_rep = audit_bom(
            BomDocument(lines=[BomLine(refdes=["U1"], mpn="LM358", manufacturer="TI")]),
            global_db=ro_db,
            strict=True,
        )
        assert any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in ti_rep.all_flags)
        assert not ti_rep.ok


# =============================================================================
# Verify-M7c R2 Closure Tests: F2, F4, F9
# =============================================================================


@pytest.mark.parametrize("fmt", ["json", "tar.gz"])
@pytest.mark.parametrize(
    ("provider", "fixture_name"),
    [
        ("arrow", "search_buck.json"),
        ("nexar", "multi_match_imu.json"),
        ("farnell", "search_mcu.json"),
    ],
)
def test_f2_r2_ancillary_fields_and_containers_rejected_across_all_value_types(
    tmp_path: Path,
    fmt: str,
    provider: str,
    fixture_name: str,
) -> None:
    """F2 R2: Reject opaque payloads/non-strings in ancillary fields across all ValueTypes."""
    fixtures_dir = Path(__file__).resolve().parents[1] / "fixtures" / "sourcing"
    dist_payload = json.loads((fixtures_dir / provider / fixture_name).read_text(encoding="utf-8"))
    base_key = "stmicroelectronics:STM32U575RIT6"
    writer = _write_json_pack if fmt == "json" else _write_tar_pack

    def _claim_dict(vtype: ValueType, vjson: dict[str, Any], *, idx: int) -> dict[str, Any]:
        return SpecClaim(
            claim_id=f"cl-f2r2-{vtype.value}-{idx}",
            scope=Scope.GLOBAL,
            subject_key=base_key,
            package_code="LQFP-64",
            attr_key=f"attr_{vtype.value}_{idx}",
            value_type=vtype,
            value_json=vjson,
            source_tier=SourceTier.DATASHEET_VERIFIED,
            source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=5),
            extractor_id="test-extractor",
            verification_status=VerificationStatus.HUMAN_VERIFIED,
        ).model_dump(mode="json")

    base_value_jsons: dict[ValueType, tuple[dict[str, Any], tuple[str, ...]]] = {
        ValueType.SCALAR: ({"value": 3.3, "unit": "V"}, ("note",)),
        ValueType.RANGE: ({"min": 1.71, "max": 3.6, "unit": "V"}, ("note",)),
        ValueType.BOOL: ({"value": True}, ("note",)),
        ValueType.ENUM: ({"value": "LQFP-64"}, ("note",)),
        ValueType.LIST: ({"values": ["UART", "SPI"]}, ("note", "unit")),
        ValueType.CURVE: ({"points": [[0.1, 0.85], [0.5, 0.92]]}, ("note", "x_unit", "y_unit")),
        ValueType.TABLE: (
            {"headers": ["mode", "idd_ua"], "rows": [["run", 1200], ["stop", 2]]},
            ("note",),
        ),
    }

    dst_db = _new_db(tmp_path / "dst_f2r2.sqlite")
    case_idx = 0
    for vtype, (valid_base, ancillary_keys) in base_value_jsons.items():
        for anc_key in ancillary_keys:
            for bad_val in (dist_payload, [dist_payload]):
                case_idx += 1
                bad_vjson = {**valid_base, anc_key: bad_val}

                # 1. Export rejects it from DB.
                src_db = _new_db(tmp_path / f"src_{case_idx}.sqlite")
                src_db.upsert_part(_make_part())
                src_db.insert_claim(
                    SpecClaim(
                        claim_id=f"cl-exp-{case_idx}",
                        scope=Scope.GLOBAL,
                        subject_key=base_key,
                        package_code="LQFP-64",
                        attr_key=f"attr_{case_idx}",
                        value_type=vtype,
                        value_json=bad_vjson,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                        source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=5),
                        extractor_id="test-extractor",
                        verification_status=VerificationStatus.HUMAN_VERIFIED,
                    )
                )
                with pytest.raises(ToSViolationError):
                    export_spec_pack(src_db, tmp_path / f"exp_{case_idx}.{fmt}", pack_format=fmt)
                src_db.close()

                # 2. Verify and import reject crafted valid-checksum pack.
                crafted = writer(
                    tmp_path / f"crafted_{case_idx}.{fmt}",
                    {
                        "schema_version": SPEC_PACK_SCHEMA_VERSION,
                        "claims": [_claim_dict(vtype, bad_vjson, idx=case_idx)],
                    },
                )
                with pytest.raises(ToSViolationError):
                    verify_spec_pack(crafted)
                with pytest.raises(ToSViolationError):
                    import_spec_pack(crafted, dst_db)

            # Non-string scalar ancillary value rejected with PackIntegrityError.
            case_idx += 1
            non_str_vjson = {**valid_base, anc_key: 12345}
            crafted_non_str = writer(
                tmp_path / f"nonstr_{case_idx}.{fmt}",
                {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "claims": [_claim_dict(vtype, non_str_vjson, idx=case_idx)],
                },
            )
            with pytest.raises(PackIntegrityError):
                verify_spec_pack(crafted_non_str)
            with pytest.raises(PackIntegrityError):
                import_spec_pack(crafted_non_str, dst_db)

            # Private path in ancillary string rejected with NdaPackExportError.
            case_idx += 1
            priv_vjson = {**valid_base, anc_key: "/Users/alice/nda/datasheet.pdf"}
            crafted_priv = writer(
                tmp_path / f"priv_{case_idx}.{fmt}",
                {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "claims": [_claim_dict(vtype, priv_vjson, idx=case_idx)],
                },
            )
            with pytest.raises(NdaPackExportError):
                verify_spec_pack(crafted_priv)
            with pytest.raises(NdaPackExportError):
                import_spec_pack(crafted_priv, dst_db)

    # Also check crafted non-string/container 'unit' on SCALAR and RANGE.
    for vtype, bad_vjson in (
        (ValueType.SCALAR, {"value": 3.3, "unit": dist_payload}),
        (ValueType.RANGE, {"min": 1.8, "max": 3.6, "unit": dist_payload}),
        (ValueType.LIST, {"values": ["UART", dist_payload]}),
        (ValueType.TABLE, {"headers": ["k"], "rows": [[dist_payload]]}),
        (ValueType.TABLE, {"headers": ["k"], "rows": [{"k": dist_payload}]}),
        (ValueType.TABLE, {"headers": ["offers"], "rows": [{"offers": "cheap"}]}),
    ):
        case_idx += 1
        raw_claim = _claim_dict(ValueType.BOOL, {"value": True}, idx=case_idx)
        raw_claim["value_type"] = vtype.value
        raw_claim["value_json"] = bad_vjson
        crafted_bad = writer(
            tmp_path / f"struct_{case_idx}.{fmt}",
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "claims": [raw_claim],
            },
        )
        with pytest.raises((ToSViolationError, PackIntegrityError)):
            verify_spec_pack(crafted_bad)
        with pytest.raises((ToSViolationError, PackIntegrityError)):
            import_spec_pack(crafted_bad, dst_db)

    # Valid scalar annotations & flat engineering arrays/tables/curves succeed round-trip.
    valid_db = _new_db(tmp_path / "valid_f2r2.sqlite")
    valid_db.upsert_part(_make_part())
    valid_claims: list[tuple[ValueType, dict[str, Any]]] = [
        (ValueType.SCALAR, {"value": 3.3, "unit": "V", "note": "Nominal rail"}),
        (ValueType.RANGE, {"min": 1.71, "max": 3.6, "unit": "V", "note": "VDD range"}),
        (ValueType.BOOL, {"value": True, "note": "5V tolerant"}),
        (ValueType.ENUM, {"value": "LQFP-64", "note": "ECOPACK2"}),
        (ValueType.LIST, {"values": ["UART", "SPI", "I2C"], "unit": "bus", "note": "Peripherals"}),
        (
            ValueType.CURVE,
            {"points": [[0.1, 0.85], [0.5, 0.92]], "x_unit": "A", "y_unit": "1", "note": "25C"},
        ),
        (
            ValueType.TABLE,
            {
                "headers": ["mode", "idd_ua"],
                "rows": [["run", 1200], ["stop", 2]],
                "note": "Typical 3.3V",
            },
        ),
    ]
    for i, (vt, vj) in enumerate(valid_claims):
        valid_db.insert_claim(
            SpecClaim(
                claim_id=f"cl-valid-{i}",
                scope=Scope.GLOBAL,
                subject_key=base_key,
                package_code="LQFP-64",
                attr_key=f"valid_attr_{i}",
                value_type=vt,
                value_json=vj,
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256="b" * 64, page_num=10 + i),
                extractor_id="test-extractor",
                verification_status=VerificationStatus.HUMAN_VERIFIED,
            )
        )
    valid_pack = tmp_path / f"valid_all_types.{fmt}"
    exp = export_spec_pack(valid_db, valid_pack, pack_format=fmt)
    assert exp.counts["claims"] == len(valid_claims)
    assert verify_spec_pack(valid_pack).ok is True
    imp = import_spec_pack(valid_pack, dst_db)
    assert imp.imported["claims"] == len(valid_claims)

    valid_db.close()
    dst_db.close()


def test_f4_r2_rollback_preserves_concurrent_openness_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4 R2: Failed import rollback never unlinks an independently created OpennessStore DB."""
    from epf.silicon_truth import spec_pack as sp_mod

    base_key = "stmicroelectronics:STM32U575RIT6"
    pack_path = _write_json_pack(
        tmp_path / "concurrent_pack.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [_make_claim(base_key, "idd_run_a", 0.012, "A").model_dump(mode="json")],
            "pinmaps": [_make_pinmap(base_key).model_dump(mode="json")],
            "openness_overrides": [
                OpennessOverride(
                    identifier="STM32U575RIT6",
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    evidence_url_or_ref="https://example.invalid/imported",
                ).model_dump(mode="json")
            ],
        },
    )

    # Case 1: Separate writer creates & commits OpennessStore at KB BEGIN IMMEDIATE,
    # and a SQLite BEFORE INSERT trigger aborts the claim insert.
    dst_db = _new_db(tmp_path / "dst_concurrent_1.sqlite")
    openness_path = tmp_path / "concurrent_openness_1.sqlite"
    assert not openness_path.exists()

    dst_db.connection.execute(
        """
        CREATE TRIGGER abort_claim_insert
        BEFORE INSERT ON spec_claims
        BEGIN
            SELECT RAISE(ABORT, 'simulated claim insert failure');
        END
        """
    )

    writer_ran = False

    def _trace_cb(sql: str) -> None:
        nonlocal writer_ran
        if not writer_ran and sql.strip().upper() == "BEGIN IMMEDIATE":
            writer_ran = True
            with OpennessStore(openness_path) as other_writer:
                other_writer.put_override(
                    OpennessOverride(
                        identifier="CONCURRENT_WRITER_PART",
                        openness_class=OpennessClass.OPEN_NO_BLOB,
                        evidence_url_or_ref="https://example.invalid/concurrent-writer",
                    )
                )

    dst_db.connection.set_trace_callback(_trace_cb)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="simulated claim insert failure"):
            import_spec_pack(pack_path, dst_db, openness_db_path=openness_path, dry_run=False)
    finally:
        dst_db.connection.set_trace_callback(None)

    assert writer_ran is True
    assert dst_db.connection.execute("SELECT COUNT(*) FROM spec_claims").fetchone()[0] == 0
    assert dst_db.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0] == 0
    assert openness_path.exists()
    with OpennessStore(openness_path, read_only=True) as check_store:
        overrides = check_store.list_overrides()
        assert [ov.identifier for ov in overrides] == ["CONCURRENT_WRITER_PART"]
        assert check_store.get_override("CONCURRENT_WRITER_PART") is not None
        assert check_store.get_override("STM32U575RIT6") is None
    dst_db.close()

    # Case 2: Concurrent writer creates OpennessStore at BEGIN IMMEDIATE AND failure happens
    # after import opens OpennessStore and begins its own transaction.
    dst_db2 = _new_db(tmp_path / "dst_concurrent_2.sqlite")
    openness_path2 = tmp_path / "concurrent_openness_2.sqlite"
    assert not openness_path2.exists()
    writer_ran2 = False

    def _trace_cb2(sql: str) -> None:
        nonlocal writer_ran2
        if not writer_ran2 and sql.strip().upper() == "BEGIN IMMEDIATE":
            writer_ran2 = True
            with OpennessStore(openness_path2) as other_writer:
                other_writer.put_override(
                    OpennessOverride(
                        identifier="CONCURRENT_WRITER_PART_2",
                        openness_class=OpennessClass.OPEN_NO_BLOB,
                        evidence_url_or_ref="https://example.invalid/concurrent-writer-2",
                    )
                )

    def _boom_override(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("Injected override write failure")

    dst_db2.connection.set_trace_callback(_trace_cb2)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(sp_mod, "_put_override_in_conn", _boom_override)
            with pytest.raises(RuntimeError, match="Injected override write failure"):
                import_spec_pack(pack_path, dst_db2, openness_db_path=openness_path2, dry_run=False)
    finally:
        dst_db2.connection.set_trace_callback(None)

    assert writer_ran2 is True
    assert dst_db2.connection.execute("SELECT COUNT(*) FROM spec_claims").fetchone()[0] == 0
    assert dst_db2.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0] == 0
    assert openness_path2.exists()
    with OpennessStore(openness_path2, read_only=True) as check_store2:
        overrides2 = check_store2.list_overrides()
        assert [ov.identifier for ov in overrides2] == ["CONCURRENT_WRITER_PART_2"]
        assert check_store2.get_override("STM32U575RIT6") is None
    dst_db2.close()


def test_f9_r2_canonical_key_with_manufacturer_and_collateral_list_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9 R2: Normalize canonical keys even with manufacturer; reject unresolved list MPNs."""
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))

    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    # 1. `epf collateral list UNKNOWN999` rejects unresolved bare MPN with ExitCode.USAGE_ERROR (2).
    res_unknown_list = runner.invoke(
        cli_app,
        ["collateral", "list", "UNKNOWN999", "--project-root", str(proj_root), "--json"],
    )
    assert res_unknown_list.exit_code == int(ExitCode.USAGE_ERROR), res_unknown_list.stdout

    # Qualified canonical key or --manufacturer succeeds with count 0.
    res_qual_list = runner.invoke(
        cli_app,
        [
            "collateral",
            "list",
            "TI:UNKNOWN999",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_qual_list.exit_code == 0, res_qual_list.stdout
    assert orjson.loads(res_qual_list.stdout)["data"]["count"] == 0

    # 2. Record critical erratum pre-discovery via canonical key TI:TPS62840YBGR.
    res_add = runner.invoke(
        cli_app,
        [
            "collateral",
            "add",
            "TI:TPS62840YBGR",
            "--type",
            "errata",
            "--severity",
            "critical",
            "--doc-code",
            "TI-ERR-840",
            "--title",
            "Burst mode overshoot",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_add.exit_code == 0, res_add.stdout
    assert (
        orjson.loads(res_add.stdout)["data"]["base_electrical_key"]
        == "texas_instruments:TPS62840YBG"
    )

    # 3. Pre-discovery: BOM with canonical key AND redundant matching manufacturer catches erratum!
    with Database(epf_home / "kb.sqlite", read_only=True) as ro_db:
        for mpn_val, mfr_val in (
            ("TI:TPS62840YBGR", "TI"),
            ("TI:TPS62840YBGR", "Texas Instruments"),
            ("TI:TPS62840YBGT", "TI"),
            ("texas_instruments:TPS62840YBGR", "TI"),
        ):
            rep = audit_bom(
                BomDocument(lines=[BomLine(refdes=["U1"], mpn=mpn_val, manufacturer=mfr_val)]),
                global_db=ro_db,
                strict=True,
            )
            err_flags = [f for f in rep.all_flags if f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED]
            assert len(err_flags) == 1, (mpn_val, mfr_val)
            assert err_flags[0].details["doc_code"] == "TI-ERR-840"
            assert not rep.ok

            # Acknowledgement clears the erratum cleanly.
            rep_ack = audit_bom(
                BomDocument(
                    lines=[
                        BomLine(
                            refdes=["U1"],
                            mpn=mpn_val,
                            manufacturer=mfr_val,
                            acknowledged_errata=["TI-ERR-840"],
                        )
                    ]
                ),
                global_db=ro_db,
                strict=True,
            )
            assert not any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in rep_ack.all_flags)
            assert rep_ack.ok

        # Conflicting manufacturer, unknown prefix, and malformed keys raise ValueError.
        for bad_mpn, bad_mfr in (
            ("TI:TPS62840YBGR", "ST"),
            ("TI:TPS62840YBGR", "STMicroelectronics"),
            ("unknown:TPS62840YBGR", None),
            ("unknown:TPS62840YBGR", "TI"),
            (":TPS62840YBGR", "TI"),
            ("TI:", "TI"),
        ):
            with pytest.raises(ValueError):
                audit_bom(
                    BomDocument(lines=[BomLine(refdes=["U1"], mpn=bad_mpn, manufacturer=bad_mfr)]),
                    global_db=ro_db,
                    strict=True,
                )

    # 4. Post-discovery: insert TPS62840YBGR into DB; TI:TPS62840YBGR + manufacturer="TI" resolves
    #    the persisted part (including reel variant TPS62840YBGT) and enforces errata strictly.
    with Database(epf_home / "kb.sqlite") as rw_db:
        rw_db.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPS62840YBGR",
                mpn_display="TPS62840YBGR",
                base_electrical_key="texas_instruments:TPS62840YBG",
                package_code="DSBGA-6",
                category="power_ics",
            )
        )

    with Database(epf_home / "kb.sqlite", read_only=True) as ro_db:
        post_rep = audit_bom(
            BomDocument(lines=[BomLine(refdes=["U1"], mpn="TI:TPS62840YBGR", manufacturer="TI")]),
            global_db=ro_db,
            strict=True,
        )
        assert any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in post_rep.all_flags)
        assert not post_rep.ok

        post_reel_rep = audit_bom(
            BomDocument(lines=[BomLine(refdes=["U1"], mpn="TI:TPS62840YBGT", manufacturer="TI")]),
            global_db=ro_db,
            strict=True,
        )
        assert any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in post_reel_rep.all_flags)
        assert not post_reel_rep.ok

        post_ack = audit_bom(
            BomDocument(
                lines=[
                    BomLine(
                        refdes=["U1"],
                        mpn="TI:TPS62840YBGR",
                        manufacturer="TI",
                        acknowledged_errata=["TI-ERR-840"],
                    )
                ]
            ),
            global_db=ro_db,
            strict=True,
        )
        assert not any(f.code == RiskFlagCode.ERRATA_UNACKNOWLEDGED for f in post_ack.all_flags)
        assert post_ack.ok


# =============================================================================
# FU-024 Polish & Hardening Tests
# =============================================================================


def test_fu024_portable_behavioral_curve_canonical_axes_and_custom(tmp_path: Path) -> None:
    """FU-024: Built-in curves enforce CURVE_TYPE_DEFAULTS axes/units; custom stays flexible."""
    base_key = "stmicroelectronics:STM32U575RIT6"
    dst_db = _new_db(tmp_path / "dst_curves.sqlite")

    def _curve_payload(
        cid: str,
        curve_type: str,
        x_key: str,
        x_unit: str,
        y_key: str,
        y_unit: str,
        points: list[list[float]],
    ) -> dict[str, Any]:
        return {
            "curve_id": cid,
            "scope": "global",
            "base_electrical_key": base_key,
            "package_code": "LQFP-64",
            "curve_type": curve_type,
            "x_key": x_key,
            "x_unit": x_unit,
            "y_key": y_key,
            "y_unit": y_unit,
            "conditions_json": {},
            "points_json": points,
            "source_tier": "datasheet_verified",
            "source_vendor": "Vendor",
            "source_blob_sha256": None,
            "metadata_json": {},
            "created_at": "2026-12-20T00:00:00+00:00",
            "updated_at": "2026-12-20T00:00:00+00:00",
        }

    # 1. All 4 built-in curve types with canonical axes + 1 custom curve round-trip cleanly
    #    and hydrate via epf.silicon_truth.curves.get_curve().
    valid_curves: list[dict[str, Any]] = []
    for ct in (
        CurveType.DC_BIAS_CAP_VS_V,
        CurveType.INDUCTOR_L_VS_I,
        CurveType.EFFICIENCY_VS_IOUT,
        CurveType.PSRR_VS_FREQ,
    ):
        xk, xu, _xd, yk, yu, _yd, _mode = CURVE_TYPE_DEFAULTS[ct]
        valid_curves.append(
            _curve_payload(
                f"curve-{ct.value}", ct.value, xk, xu, yk, yu, [[1.0, 10.0], [10.0, 5.0]]
            )
        )
    valid_curves.append(
        _curve_payload(
            "curve-custom-1",
            "custom",
            "temp_c",
            "C",
            "gain_db",
            "dB",
            [[-40.0, 1.2], [85.0, 0.8]],
        )
    )
    ok_pack = _write_json_pack(
        tmp_path / "canonical_curves.json",
        {"schema_version": SPEC_PACK_SCHEMA_VERSION, "behavioral_curves": valid_curves},
    )
    assert verify_spec_pack(ok_pack).ok is True
    imp = import_spec_pack(ok_pack, dst_db)
    assert imp.imported["behavioral_curves"] == 5
    for curve_obj in valid_curves:
        hydrated = get_curve(dst_db, curve_obj["curve_id"])
        assert hydrated is not None
        assert hydrated.curve_type.value == curve_obj["curve_type"]
        assert len(hydrated.points) == 2

    # 2. Mismatched axis/unit on each built-in curve type fails with PackIntegrityError.
    bad_cases = [
        ("dc_bias_cap_vs_v", "voltage", "V", "capacitance_eff_f", "F", [[0.0, 1e-6], [5.0, 5e-7]]),
        ("dc_bias_cap_vs_v", "vdc_v", "mV", "capacitance_eff_f", "F", [[0.0, 1e-6], [5.0, 5e-7]]),
        ("inductor_l_vs_i", "i_dc_a", "A", "inductance_uh", "H", [[0.0, 1e-6], [2.0, 8e-7]]),
        ("efficiency_vs_iout", "i_out_a", "A", "efficiency_pct", "1", [[0.1, 0.85], [0.5, 0.92]]),
        ("psrr_vs_freq", "freq_hz", "kHz", "psrr_db", "dB", [[100.0, 60.0], [1000.0, 40.0]]),
        ("psrr_vs_freq", "freq_hz", "Hz", "psrr_db", "dB", [[0.0, 60.0], [1000.0, 40.0]]),
        ("unknown_curve_type", "x", "V", "y", "A", [[0.0, 1.0], [1.0, 2.0]]),
    ]
    for idx, (ct_str, xk, xu, yk, yu, pts) in enumerate(bad_cases):
        bad_pack = _write_json_pack(
            tmp_path / f"bad_curve_{idx}.json",
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "behavioral_curves": [_curve_payload(f"bad-{idx}", ct_str, xk, xu, yk, yu, pts)],
            },
        )
        with pytest.raises(PackIntegrityError):
            verify_spec_pack(bad_pack)
        with pytest.raises(PackIntegrityError):
            import_spec_pack(bad_pack, dst_db)

    dst_db.close()


def test_fu024_tar_payload_sha256_mismatch_and_non_ascii_checksums(tmp_path: Path) -> None:
    """FU-024: Tar payload_sha256 mismatch and non-ASCII checksums raise PackIntegrityError."""
    payload = {"schema_version": SPEC_PACK_SCHEMA_VERSION}
    payload_bytes = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    good_sha = hashlib.sha256(payload_bytes).hexdigest()

    # 1. Tar pack where files["pack.json"] is right, but manifest.payload_sha256 is wrong.
    bad_tar = tmp_path / "tar_payload_sha_mismatch.tar.gz"
    bad_manifest = orjson.dumps(
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "files": {"pack.json": good_sha},
            "payload_sha256": "0" * 64,
        },
        option=orjson.OPT_SORT_KEYS,
    )
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=bad_tar.open("wb"), mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for name, data in (("manifest.json", bad_manifest), ("pack.json", payload_bytes)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with pytest.raises(PackIntegrityError, match="payload_sha256"):
        verify_spec_pack(bad_tar)

    # 2. JSON pack where payload_sha256 matches, but manifest.files["pack.json"] mismatches.
    bad_json_files = tmp_path / "json_files_mismatch.json"
    bad_json_files.write_bytes(
        orjson.dumps(
            {
                "manifest": {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "payload_sha256": good_sha,
                    "files": {"pack.json": "f" * 64},
                },
                "payload": payload,
            }
        )
    )
    with pytest.raises(PackIntegrityError, match=r"pack\.json"):
        verify_spec_pack(bad_json_files)

    # 3. Non-ASCII checksums in JSON and tar.gz manifests raise PackIntegrityError cleanly.
    non_ascii_sha = "é" * 64
    bad_json_non_ascii = tmp_path / "non_ascii.json"
    bad_json_non_ascii.write_bytes(
        orjson.dumps(
            {
                "manifest": {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "payload_sha256": non_ascii_sha,
                },
                "payload": payload,
            }
        )
    )
    with pytest.raises(PackIntegrityError, match="non-ASCII"):
        verify_spec_pack(bad_json_non_ascii)

    bad_tar_non_ascii = tmp_path / "non_ascii.tar.gz"
    bad_tar_manifest = orjson.dumps(
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "files": {"pack.json": non_ascii_sha},
            "payload_sha256": good_sha,
        }
    )
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=bad_tar_non_ascii.open("wb"), mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for name, data in (("manifest.json", bad_tar_manifest), ("pack.json", payload_bytes)):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with pytest.raises(PackIntegrityError, match="non-ASCII"):
        verify_spec_pack(bad_tar_non_ascii)


def test_fu024_second_commit_openness_failure_contextual_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FU-024: Openness commit failure after KB commit emits clear contextual SpecPackError."""
    from epf.silicon_truth import spec_pack as sp_mod

    base_key = "stmicroelectronics:STM32U575RIT6"
    claim = _make_claim(base_key, "idd_run_a", 0.012, "A")
    pack_path = _write_json_pack(
        tmp_path / "two_db_pack.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [claim.model_dump(mode="json")],
            "openness_overrides": [
                OpennessOverride(
                    identifier="STM32U575RIT6",
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    evidence_url_or_ref="https://example.invalid/mainline",
                ).model_dump(mode="json")
            ],
        },
    )

    dst_db = _new_db(tmp_path / "dst_two_db.sqlite")
    openness_path = tmp_path / "openness_two_db.sqlite"

    class _FailingCommitConn:
        def __init__(self, real: sqlite3.Connection) -> None:
            self._real = real

        @property
        def in_transaction(self) -> bool:
            return self._real.in_transaction

        def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
            if sql.strip().upper() == "COMMIT":
                raise sqlite3.OperationalError("simulated disk full on openness commit")
            return self._real.execute(sql, params)

    class _FailingOpennessStore(OpennessStore):
        def __init__(self, path: Path | None = None, *, read_only: bool = False) -> None:
            super().__init__(path, read_only=read_only)
            self._real_conn = self._conn
            self._conn = _FailingCommitConn(self._real_conn)  # type: ignore[assignment]

        def close(self) -> None:
            self._conn = self._real_conn
            super().close()

    with monkeypatch.context() as mp:
        mp.setattr(sp_mod, "OpennessStore", _FailingOpennessStore)
        with pytest.raises(SpecPackError) as exc_info:
            import_spec_pack(pack_path, dst_db, openness_db_path=openness_path, dry_run=False)

    err_msg = str(exc_info.value)
    assert "knowledge base commit succeeded" in err_msg.lower()
    assert "openness database commit failed" in err_msg.lower()
    assert "idempotent" in err_msg.lower()
    # KB commit succeeded while openness override was rolled back.
    assert dst_db.get_claim(claim.claim_id) is not None
    with OpennessStore(openness_path, read_only=True) as ostore:
        assert ostore.get_override("STM32U575RIT6") is None

    # Idempotent retry completes openness import cleanly.
    retry = import_spec_pack(pack_path, dst_db, openness_db_path=openness_path, dry_run=False)
    assert retry.skipped["claims"] == 1
    assert retry.imported["openness_overrides"] == 1
    with OpennessStore(openness_path, read_only=True) as ostore:
        assert ostore.get_override("STM32U575RIT6") is not None

    dst_db.close()


def test_fu024_delete_collateral_strict_scope_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FU-024: delete_collateral and `epf collateral delete` enforce strict scope isolation."""
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    gdb = _new_db(epf_home / "kb.sqlite")
    pdb = _new_db(proj_root / ".epf" / "local.sqlite")
    base_key = "stmicroelectronics:STM32U575RIT6"

    add_collateral(
        gdb,
        DesignCollateral(
            collateral_id="col-del-global",
            scope=Scope.GLOBAL,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            title="Global erratum",
        ),
    )
    add_collateral(
        pdb,
        DesignCollateral(
            collateral_id="col-del-proj",
            scope=Scope.PROJECT,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            title="Project erratum",
        ),
    )
    # Plant a rogue scope='project' row inside global DB to verify strict SQL scope check.
    gdb.connection.execute(
        """
        INSERT INTO design_collateral (
            collateral_id, scope, base_electrical_key, package_code, collateral_type,
            doc_code, title, summary, severity, affected_pins_json,
            affected_revisions_json, source_url, blob_sha256, published_at,
            acknowledged_default, metadata_json, created_at, updated_at
        ) VALUES ('col-rogue-proj', 'project', ?, '', 'errata', NULL, 'Rogue', NULL, 'warning',
                  '[]', '[]', NULL, NULL, NULL, 0, '{}',
                  '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00')
        """,
        (base_key,),
    )

    # Global call CANNOT delete project rows (neither in pdb nor rogue row in gdb).
    assert delete_collateral(gdb, "col-del-proj", scope=Scope.GLOBAL, project_db=pdb) is False
    assert delete_collateral(gdb, "col-rogue-proj", scope=Scope.GLOBAL) is False
    assert delete_collateral(gdb, "col-rogue-proj") is False
    # Project call CANNOT delete global rows.
    assert delete_collateral(gdb, "col-del-global", scope=Scope.PROJECT, project_db=pdb) is False
    assert get_collateral(gdb, "col-del-global", scope=Scope.GLOBAL) is not None
    assert get_collateral(gdb, "col-del-proj", scope=Scope.PROJECT, project_db=pdb) is not None

    gdb.close()
    pdb.close()

    # CLI tests for `epf collateral delete`.
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))
    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    # Wrong scope fails with USAGE_ERROR and preserves the row.
    res_wrong = runner.invoke(
        cli_app,
        [
            "collateral",
            "delete",
            "col-del-proj",
            "--scope",
            "global",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_wrong.exit_code == int(ExitCode.USAGE_ERROR), res_wrong.stdout

    # Correct project scope deletes project row, leaves global row intact.
    res_del_proj = runner.invoke(
        cli_app,
        [
            "collateral",
            "delete",
            "col-del-proj",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_del_proj.exit_code == 0, res_del_proj.stdout
    assert orjson.loads(res_del_proj.stdout)["data"]["deleted"] is True

    # Correct global scope deletes global row; second delete returns USAGE_ERROR.
    res_del_glob = runner.invoke(
        cli_app,
        [
            "collateral",
            "delete",
            "col-del-global",
            "--scope",
            "global",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_del_glob.exit_code == 0, res_del_glob.stdout
    res_del_again = runner.invoke(
        cli_app,
        ["collateral", "delete", "col-del-global", "--scope", "global", "--json"],
    )
    assert res_del_again.exit_code == int(ExitCode.USAGE_ERROR)

    # Deleting against a non-existent EPF_HOME does NOT create kb.sqlite.
    fresh_home = tmp_path / "fresh_del_home"
    monkeypatch.setenv("EPF_HOME", str(fresh_home))
    res_missing = runner.invoke(cli_app, ["collateral", "delete", "nope", "--json"])
    assert res_missing.exit_code == int(ExitCode.USAGE_ERROR)
    assert not (fresh_home / "kb.sqlite").exists()


def test_fu024_pack_import_dry_run_no_empty_db_and_blob_error_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FU-024: `pack import --dry-run` creates no empty kb.sqlite; BlobError returns CLI JSON."""
    from epf.cli import collateral_cmd as cmd_mod

    base_key = "stmicroelectronics:STM32U575RIT6"
    pack_path = _write_json_pack(
        tmp_path / "dry_pack.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [_make_claim(base_key, "idd_run_a", 0.012, "A").model_dump(mode="json")],
            "design_collateral": [
                DesignCollateral(
                    collateral_id="col-dry-1",
                    scope=Scope.GLOBAL,
                    base_electrical_key=base_key,
                    collateral_type=CollateralType.ERRATA,
                    title="Dry run erratum",
                ).model_dump(mode="json")
            ],
        },
    )

    fresh_home = tmp_path / "never_created_home"
    proj_root = tmp_path / "dry_proj"
    monkeypatch.setenv("EPF_HOME", str(fresh_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))

    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    res_dry = runner.invoke(
        cli_app,
        [
            "pack",
            "import",
            str(pack_path),
            "--dry-run",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_dry.exit_code == 0, res_dry.stdout
    dry_payload = orjson.loads(res_dry.stdout)
    assert dry_payload["ok"] is True
    assert dry_payload["data"]["dry_run"] is True
    assert dry_payload["data"]["counts"]["claims"] == 1
    assert dry_payload["data"]["counts"]["design_collateral"] == 1
    assert dry_payload["warnings"] == []
    assert not (fresh_home / "kb.sqlite").exists()
    assert not fresh_home.exists()

    # Dry-run still enforces project NDA checks when project DB owns the target part.
    pdb = _new_db(proj_root / ".epf" / "local.sqlite")
    pdb.upsert_part(
        _make_part(
            "STM32U575RIT6",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
    )
    pdb.close()
    res_nda_dry = runner.invoke(
        cli_app,
        [
            "pack",
            "import",
            str(pack_path),
            "--dry-run",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert res_nda_dry.exit_code == int(ExitCode.GATE_FAIL), res_nda_dry.stdout
    assert not (fresh_home / "kb.sqlite").exists()

    # BlobError translates to clean JSON CLI envelopes (never raw tracebacks).
    def _raise_blob_error(*_args: Any, **_kwargs: Any) -> Any:
        raise BlobError("simulated corrupt blob digest")

    with monkeypatch.context() as mp:
        mp.setattr(cmd_mod, "verify_spec_pack", _raise_blob_error)
        res_ver_blob = runner.invoke(cli_app, ["pack", "verify", str(pack_path), "--json"])
        assert res_ver_blob.exit_code == int(ExitCode.GATE_FAIL)
        ver_env = orjson.loads(res_ver_blob.stdout)
        assert ver_env["ok"] is False
        assert "simulated corrupt blob digest" in ver_env["data"]["error"]

    with monkeypatch.context() as mp:
        mp.setattr(cmd_mod, "import_spec_pack", _raise_blob_error)
        res_imp_blob = runner.invoke(
            cli_app, ["pack", "import", str(pack_path), "--dry-run", "--json"]
        )
        assert res_imp_blob.exit_code == int(ExitCode.GATE_FAIL)
        imp_env = orjson.loads(res_imp_blob.stdout)
        assert imp_env["ok"] is False
        assert "simulated corrupt blob digest" in imp_env["data"]["error"]

    with monkeypatch.context() as mp:
        mp.setattr(cmd_mod, "get_collateral", _raise_blob_error)
        res_get_blob = runner.invoke(cli_app, ["collateral", "get", "any-id", "--json"])
        assert res_get_blob.exit_code == int(ExitCode.USAGE_ERROR)
        get_env = orjson.loads(res_get_blob.stdout)
        assert get_env["ok"] is False
        assert "simulated corrupt blob digest" in get_env["data"]["error"]


# =============================================================================
# Verify-BL-C R1 Closure Tests: P1-1 & P2
# =============================================================================


@pytest.mark.parametrize(
    "table_kind",
    ["spec_claims", "pinmaps", "design_collateral", "behavioral_curves"],
)
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("global_exists", [False, True])
def test_verify_blc_p1_1_project_overlay_id_collision_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    table_kind: str,
    dry_run: bool,
    global_exists: bool,
) -> None:
    """P1-1: Reject global pack import when any ID collides with a project-DB row (all 4 tables)."""
    base_key = "stmicroelectronics:STM32U575RIT6"
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    proj_db_path = proj_root / ".epf" / "local.sqlite"
    global_db_path = epf_home / "kb.sqlite"

    # Seed project DB with a project-scoped row for the target table.
    pdb = _new_db(proj_db_path)
    pack_payload: dict[str, Any] = {"schema_version": SPEC_PACK_SCHEMA_VERSION}

    if table_kind == "spec_claims":
        proj_claim = _make_claim(base_key, "idd_run_a", 0.015, "A", scope=Scope.PROJECT)
        proj_claim = proj_claim.model_copy(update={"claim_id": "cl-collide-p1"})
        pdb.insert_claim(proj_claim)
        glob_claim = _make_claim(base_key, "idd_run_a", 0.012, "A", scope=Scope.GLOBAL)
        glob_claim = glob_claim.model_copy(update={"claim_id": "cl-collide-p1"})
        pack_payload["claims"] = [glob_claim.model_dump(mode="json")]
    elif table_kind == "pinmaps":
        proj_pm = _make_pinmap(base_key, scope=Scope.PROJECT).model_copy(
            update={"pinmap_id": "pm-collide-p1"}
        )
        upsert_pinmap(pdb, proj_pm)
        glob_pm = _make_pinmap(base_key, scope=Scope.GLOBAL).model_copy(
            update={"pinmap_id": "pm-collide-p1"}
        )
        pack_payload["pinmaps"] = [glob_pm.model_dump(mode="json")]
    elif table_kind == "design_collateral":
        proj_col = DesignCollateral(
            collateral_id="col-collide-p1",
            scope=Scope.PROJECT,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            title="Project-only erratum",
        )
        add_collateral(pdb, proj_col)
        glob_col = DesignCollateral(
            collateral_id="col-collide-p1",
            scope=Scope.GLOBAL,
            base_electrical_key=base_key,
            collateral_type=CollateralType.ERRATA,
            title="Global erratum",
        )
        pack_payload["design_collateral"] = [glob_col.model_dump(mode="json")]
    elif table_kind == "behavioral_curves":
        xk, xu, _xd, yk, yu, _yd, _mode = CURVE_TYPE_DEFAULTS[CurveType.EFFICIENCY_VS_IOUT]
        proj_curve = BehavioralCurve(
            curve_id="curve-collide-p1",
            scope=Scope.PROJECT,
            base_electrical_key=base_key,
            package_code="LQFP-64",
            curve_type=CurveType.EFFICIENCY_VS_IOUT,
            x_key=xk,
            x_unit=xu,
            y_key=yk,
            y_unit=yu,
            points=[CurvePoint(x=0.1, y=85.0), CurvePoint(x=0.5, y=92.0)],
            source_tier=SourceTier.DATASHEET_VERIFIED,
        )
        upsert_curve(pdb, proj_curve)
        pack_payload["behavioral_curves"] = [
            {
                "curve_id": proj_curve.curve_id,
                "scope": "global",
                "base_electrical_key": base_key,
                "package_code": "LQFP-64",
                "curve_type": CurveType.EFFICIENCY_VS_IOUT.value,
                "x_key": xk,
                "x_unit": xu,
                "y_key": yk,
                "y_unit": yu,
                "conditions_json": {},
                "points_json": [[0.1, 85.0], [0.5, 92.0]],
                "source_tier": "datasheet_verified",
                "source_vendor": None,
                "source_blob_sha256": None,
                "metadata_json": {},
                "created_at": "2026-12-20T00:00:00+00:00",
                "updated_at": "2026-12-20T00:00:00+00:00",
            }
        ]
    pdb.close()

    pack_path = _write_json_pack(tmp_path / f"collide_{table_kind}.json", pack_payload)

    if global_exists:
        gdb_init = _new_db(global_db_path)
        gdb_init.close()

    # 1. Direct Python API check: import_spec_pack rejects collision with NdaPackExportError.
    with Database(proj_db_path, read_only=True) as pdb_ro:
        if dry_run and not global_exists:
            with pytest.raises(NdaPackExportError, match=table_kind):
                import_spec_pack(pack_path, None, dry_run=True, project_db=pdb_ro)
            assert not global_db_path.exists()
        elif dry_run:
            with (
                Database(global_db_path, read_only=True) as gdb_ro,
                pytest.raises(NdaPackExportError, match=table_kind),
            ):
                import_spec_pack(pack_path, gdb_ro, dry_run=True, project_db=pdb_ro)
        else:
            gdb_rw = _new_db(tmp_path / "direct_rw.sqlite")
            try:
                with pytest.raises(NdaPackExportError, match=table_kind):
                    import_spec_pack(pack_path, gdb_rw, dry_run=False, project_db=pdb_ro)
                assert (
                    gdb_rw.connection.execute(f"SELECT COUNT(*) FROM {table_kind}").fetchone()[0]
                    == 0
                )
            finally:
                gdb_rw.close()

    # 2. CLI check: `epf pack import [--dry-run] --project-root` rejects with ExitCode.GATE_FAIL
    #    and creates NO global DB on disk when dry_run=True & global DB was missing.
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_config.toml"))
    cli_app = typer.Typer()
    register_collateral_commands(cli_app)
    runner = CliRunner()

    args = ["pack", "import", str(pack_path), "--project-root", str(proj_root), "--json"]
    if dry_run:
        args.append("--dry-run")
    res = runner.invoke(cli_app, args)
    assert res.exit_code == int(ExitCode.GATE_FAIL), res.stdout
    env = orjson.loads(res.stdout)
    assert env["ok"] is False
    assert table_kind in env["data"]["error"]
    if dry_run and not global_exists:
        assert not global_db_path.exists()
        assert not epf_home.exists()


def test_verify_blc_p1_1_legitimate_global_reimport_preserved(tmp_path: Path) -> None:
    """P1-1 guardrail: Re-importing global IDs succeeds when project DB has no collision."""
    base_key = "stmicroelectronics:STM32U575RIT6"
    gdb = _new_db(tmp_path / "global.sqlite")
    pdb = _new_db(tmp_path / "project.sqlite")

    claim = _make_claim(base_key, "idd_run_a", 0.012, "A", scope=Scope.GLOBAL).model_copy(
        update={"claim_id": "cl-global-reimport"}
    )
    pm = _make_pinmap(base_key, scope=Scope.GLOBAL).model_copy(
        update={"pinmap_id": "pm-global-reimport"}
    )
    col = DesignCollateral(
        collateral_id="col-global-reimport",
        scope=Scope.GLOBAL,
        base_electrical_key=base_key,
        collateral_type=CollateralType.ERRATA,
        title="Global erratum",
    )
    pack_path = _write_json_pack(
        tmp_path / "reimport_ok.json",
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "claims": [claim.model_dump(mode="json")],
            "pinmaps": [pm.model_dump(mode="json")],
            "design_collateral": [col.model_dump(mode="json")],
        },
    )

    first = import_spec_pack(pack_path, gdb, dry_run=False, project_db=pdb)
    assert first.imported["claims"] == 1
    assert first.imported["pinmaps"] == 1
    assert first.imported["design_collateral"] == 1

    # Re-import of identical global IDs succeeds cleanly (idempotent).
    second_dry = import_spec_pack(pack_path, gdb, dry_run=True, project_db=pdb)
    assert second_dry.dry_run is True
    second_real = import_spec_pack(pack_path, gdb, dry_run=False, project_db=pdb)
    assert second_real.skipped["claims"] == 1
    assert second_real.imported["pinmaps"] == 1
    assert second_real.imported["design_collateral"] == 1

    gdb.close()
    pdb.close()


@pytest.mark.parametrize("ws_char", ["\u00a0", "\u2003"])
@pytest.mark.parametrize("position", ["leading", "trailing"])
def test_verify_blc_p2_unicode_whitespace_checksum_rejected(
    tmp_path: Path,
    ws_char: str,
    position: str,
) -> None:
    """P2: Unicode whitespace in manifest payload_sha256 or files['pack.json'] fails pre-strip."""
    payload = {"schema_version": SPEC_PACK_SCHEMA_VERSION}
    payload_bytes = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    good_sha = hashlib.sha256(payload_bytes).hexdigest()
    tainted_sha = f"{ws_char}{good_sha}" if position == "leading" else f"{good_sha}{ws_char}"

    # 1. JSON pack with Unicode whitespace in manifest.payload_sha256.
    bad_json_payload = tmp_path / "ws_payload.json"
    bad_json_payload.write_bytes(
        orjson.dumps(
            {
                "manifest": {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "payload_sha256": tainted_sha,
                },
                "payload": payload,
            }
        )
    )
    with pytest.raises(PackIntegrityError, match="non-ASCII"):
        verify_spec_pack(bad_json_payload)

    # 2. JSON pack with Unicode whitespace in manifest.files["pack.json"].
    bad_json_files = tmp_path / "ws_files.json"
    bad_json_files.write_bytes(
        orjson.dumps(
            {
                "manifest": {
                    "schema_version": SPEC_PACK_SCHEMA_VERSION,
                    "payload_sha256": good_sha,
                    "files": {"pack.json": tainted_sha},
                },
                "payload": payload,
            }
        )
    )
    with pytest.raises(PackIntegrityError, match="non-ASCII"):
        verify_spec_pack(bad_json_files)

    # 3. tar.gz pack with Unicode whitespace in manifest.files["pack.json"] and payload_sha256.
    for label, manifest_obj in (
        (
            "files",
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "files": {"pack.json": tainted_sha},
                "payload_sha256": good_sha,
            },
        ),
        (
            "payload_sha",
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "files": {"pack.json": good_sha},
                "payload_sha256": tainted_sha,
            },
        ),
    ):
        bad_tar = tmp_path / f"ws_{label}.tar.gz"
        manifest_bytes = orjson.dumps(manifest_obj)
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=bad_tar.open("wb"), mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tf,
        ):
            for name, data in (("manifest.json", manifest_bytes), ("pack.json", payload_bytes)):
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        with pytest.raises(PackIntegrityError, match="non-ASCII"):
            verify_spec_pack(bad_tar)
