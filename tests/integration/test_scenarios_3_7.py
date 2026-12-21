"""Integration tests for Stress-Test Scenarios 3 & 7 plus M5 verifier P1/P2/P3 regressions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import orjson
import pytest
from typer.testing import CliRunner

from epf.bom import (
    BomAlternateRef,
    BomDocument,
    BomLine,
    BusConstraint,
    ConstraintsDocument,
    PcbaProfile,
    RiskFlagCode,
    check_bus_consistency,
    export_bom_csv,
    export_bom_digikey_csv,
    find_alternates,
    price_bom_ladder,
    save_bom_yaml,
    save_constraints_yaml,
)
from epf.bom.io import _csv_safe
from epf.cli.main import app
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    ExitCode,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.openness.store import OpennessStore
from epf.silicon_truth.pinmap_models import PinCompatibilityClass, PinDirection, PinMap, PinRecord
from epf.silicon_truth.pinmap_store import upsert_pinmap
from epf.sourcing.base import MissingCredentialsError
from epf.sourcing.jlcpcb import JlcpcbCatalog, JlcpcbCatalogSyncer

runner = CliRunner()

_CDFER_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
CREATE TABLE jlc_components (
    lcsc INTEGER PRIMARY KEY NOT NULL,
    fetched_at INTEGER NOT NULL,
    present INTEGER NOT NULL,
    sync_seen INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    mfr TEXT NOT NULL,
    package TEXT NOT NULL,
    joints INTEGER NOT NULL,
    manufacturer TEXT NOT NULL,
    library_type TEXT NOT NULL,
    preferred INTEGER NOT NULL,
    last_on_stock INTEGER NOT NULL,
    description TEXT NOT NULL,
    datasheet TEXT NOT NULL,
    stock INTEGER NOT NULL,
    price TEXT NOT NULL,
    attributes TEXT NOT NULL,
    rohs INTEGER,
    eccn TEXT NOT NULL,
    assembly INTEGER,
    assembly_process TEXT,
    assembly_mode TEXT,
    website_component_id TEXT,
    attrition TEXT NOT NULL,
    basic INTEGER DEFAULT 0
);
CREATE VIRTUAL TABLE jlc_components_fts USING fts5(
    lcsc, mfr, package, description, datasheet, content='jlc_components'
);
"""


def _setup_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("EPF_MOUSER_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    return epf_home


def _write_cdfer_db(path: Path, rows: list[dict[str, Any]]) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(_CDFER_DDL)
    conn.execute("INSERT INTO meta VALUES ('format', 'source-db-v2')")
    ts = int(datetime(2026, 12, 15, tzinfo=UTC).timestamp())
    for r in rows:
        base: dict[str, Any] = {
            "lcsc": 1525,
            "fetched_at": ts,
            "present": 1,
            "sync_seen": 1,
            "category": "Capacitors",
            "subcategory": "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            "mfr": "CL05B104KO5NNNC",
            "package": "0402",
            "joints": 2,
            "manufacturer": "Samsung Electro-Mechanics",
            "library_type": "base",
            "preferred": 0,
            "last_on_stock": ts,
            "description": "100nF 16V X7R 0402 MLCC",
            "datasheet": "",
            "stock": 50000,
            "price": "1-99:0.0050,100-:0.0030",
            "attributes": json.dumps({"Capacitance": "100nF", "Voltage Rated": "16V"}),
            "rohs": 1,
            "eccn": "EAR99",
            "assembly": 0,
            "assembly_process": "SMT",
            "assembly_mode": "smtWeld",
            "website_component_id": "1",
            "attrition": json.dumps({"minPurchaseNum": 10, "leastNumber": 10}),
            "basic": 1,
        }
        base.update(r)
        if isinstance(base["attributes"], dict):
            base["attributes"] = json.dumps(base["attributes"])
        if isinstance(base["attrition"], dict):
            base["attrition"] = json.dumps(base["attrition"])
        cols = list(base.keys())
        conn.execute(
            f"INSERT INTO jlc_components ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [base[c] for c in cols],
        )
    conn.commit()
    conn.close()
    return path


def test_scenario3_i2c_bus_collisions_domain_mismatch_and_regressions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scenario 3: 1.8 V I2C sensor bus audit + verifier P1 #1, P2 #2, P2 #4, P3 #5."""
    epf_home = _setup_env(monkeypatch, tmp_path)
    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        # Strap-selectable temp sensor (claim lists 0x48..0x4B)
        tmp_part = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TMP102AIDRLR",
                mpn_display="TMP102AIDRLR",
                base_electrical_key="texas_instruments:TMP102",
                category="sensors_cameras_displays",
            )
        )
        db.insert_claim(
            SpecClaim(
                subject_key=tmp_part.base_electrical_key,
                attr_key="i2c_addresses",
                value_type=ValueType.LIST,
                value_json={"values": ["0x48", "0x49", "0x4a", "0x4b"]},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(provider="ti"),
                extractor_id="test",
            )
        )
        # Float scalar I2C claim (68.0 == 0x44) — verifier P3 #5
        float_part = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="bosch_sensortec",
                manufacturer_display="Bosch",
                mpn_norm="FLT_SENSOR",
                mpn_display="FLT_SENSOR",
                base_electrical_key="bosch_sensortec:FLT_SENSOR",
            )
        )
        db.insert_claim(
            SpecClaim(
                subject_key=float_part.base_electrical_key,
                attr_key="i2c_address",
                value_type=ValueType.SCALAR,
                value_json={"value": 68.0, "unit": ""},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(provider="bosch"),
                extractor_id="test",
            )
        )
        # Dual-supply PinMap with VDD_3V3 core & unlabeled VDDIO on SDA/SCL — verifier P2 #4
        dual_part = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="DUAL_SUP_SENS",
                mpn_display="DUAL_SUP_SENS",
                base_electrical_key="acme:DUAL_SUP_SENS",
                package_code="QFN-4",
            )
        )
        upsert_pinmap(
            db,
            PinMap(
                scope=Scope.GLOBAL,
                base_electrical_key=dual_part.base_electrical_key,
                package_code="QFN-4",
                pins=[
                    PinRecord(
                        pin_number="1",
                        pin_name="VDD",
                        direction=PinDirection.POWER_IN,
                        power_domain="VDD_3V3",
                    ),
                    PinRecord(
                        pin_number="2",
                        pin_name="VDDIO",
                        direction=PinDirection.POWER_IN,
                        power_domain="VDDIO",
                    ),
                    PinRecord(
                        pin_number="3",
                        pin_name="SDA",
                        direction=PinDirection.BIDIR,
                        power_domain="VDDIO",
                    ),
                    PinRecord(
                        pin_number="4",
                        pin_name="SCL",
                        direction=PinDirection.IN,
                        power_domain="VDDIO",
                    ),
                ],
            ),
        )

    bom = BomDocument(
        project_name="phone-i2c-audit",
        lines=[
            # Real cross-line collision at 0x68 + 3.3 V sensor on 1.8 V bus
            BomLine(
                refdes=["U1"],
                mpn="BMI270",
                bus_segment="I2C1_1V8",
                i2c_address="0x68",
                io_voltage_v=1.8,
            ),
            BomLine(
                refdes=["U2"],
                mpn="LEGACY_BARO_3V3",
                bus_segment="I2C1_1V8",
                i2c_address="0x68",
                io_voltage_v=3.3,
            ),
            # P1 #1: Strapped TMP102 pair (0x48 and 0x49) must NOT falsely collide!
            BomLine(
                refdes=["U3"],
                mpn="TMP102AIDRLR",
                bus_segment="I2C1_1V8",
                i2c_address="0x48",
                io_voltage_v=1.8,
            ),
            BomLine(
                refdes=["U4"],
                mpn="TMP102AIDRLR",
                bus_segment="I2C1_1V8",
                i2c_address="0x49",
                io_voltage_v=1.8,
            ),
            # P2 #2: Same-line qty=2 fixed address collision at 0x40
            BomLine(
                refdes=["U20", "U21"],
                mpn="FIXED_ALS",
                bus_segment="I2C2_1V8",
                i2c_address="0x40",
                io_voltage_v=1.8,
            ),
            # P3 #5: Float claim (68.0 == 0x44) collides with U31 at 0x44
            BomLine(
                refdes=["U30"],
                mpn="FLT_SENSOR",
                bus_segment="I2C3_1V8",
                io_voltage_v=1.8,
            ),
            BomLine(
                refdes=["U31"],
                mpn="OTHER_0X44",
                bus_segment="I2C3_1V8",
                i2c_address="0x44",
                io_voltage_v=1.8,
            ),
            # P2 #4: Dual-supply PinMap with unlabeled VDDIO must NOT falsely mismatch 1.8 V bus
            BomLine(
                refdes=["U40"],
                mpn="DUAL_SUP_SENS",
                package_code="QFN-4",
                bus_segment="I2C1_1V8",
            ),
        ],
    )
    constraints = ConstraintsDocument(
        buses=[
            BusConstraint(bus_segment="I2C1_1V8", nominal_voltage_v=1.8),
            BusConstraint(bus_segment="I2C2_1V8", nominal_voltage_v=1.8),
            BusConstraint(bus_segment="I2C3_1V8", nominal_voltage_v=1.8),
        ]
    )
    bom_path = tmp_path / "bom.yaml"
    c_path = tmp_path / "constraints.yaml"
    save_bom_yaml(bom, bom_path)
    save_constraints_yaml(constraints, c_path)

    res = runner.invoke(
        app,
        ["bom", "check", "--bom", str(bom_path), "--constraints", str(c_path), "--json"],
    )
    assert res.exit_code == int(ExitCode.GATE_FAIL), res.output
    payload = orjson.loads(res.output)
    assert payload["ok"] is False

    bus_flags = payload["data"]["bus_findings"]
    i2c_addrs = [f["details"]["address"] for f in bus_flags if f["code"] == "I2C_ADDRESS_COLLISION"]
    assert "0x68" in i2c_addrs  # U1 vs U2
    assert "0x40" in i2c_addrs  # same-line U20/U21 (P2 #2)
    assert "0x44" in i2c_addrs  # float claim 68.0 (P3 #5)
    assert "0x48" not in i2c_addrs  # P1 #1 no false strap collision
    assert "0x49" not in i2c_addrs
    assert "0x4a" not in i2c_addrs
    assert "0x4b" not in i2c_addrs

    mismatches = [f["line_id"] for f in bus_flags if f["code"] == "IO_VOLTAGE_DOMAIN_MISMATCH"]
    assert mismatches == ["U2"]  # U40 dual-supply VDDIO NOT falsely flagged (P2 #4)

    # Also test direct check_bus_consistency contract
    with Database(epf_home / "kb.sqlite", read_only=True) as ro_db:
        direct = check_bus_consistency(bom, constraints=constraints, global_db=ro_db)
        assert any(f.code == RiskFlagCode.I2C_ADDRESS_COLLISION for f in direct)


def test_scenario7_mixed_source_ladder_lock_diff_alternates_and_nda_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scenario 7: 5/100/1000/10000 phone BOM ladder, NDA isolation, lock/diff & verifier fixes."""
    epf_home = _setup_env(monkeypatch, tmp_path)
    proj = tmp_path / "hw_phone"
    proj.mkdir()

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    src_jlc = _write_cdfer_db(
        tmp_path / "cdfer.sqlite",
        [
            {
                "lcsc": 1525,
                "mfr": "CL05B104KO5NNNC",
                "package": "0402",
                "library_type": "base",
                "basic": 1,
                "stock": 500000,
                "price": "1-999:0.0050,1000-:0.0020",
            },
            {
                "lcsc": 888001,
                "mfr": "EXT_REG_5V",
                "manufacturer": "Acme",
                "category": "Power Management (PMIC)",
                "subcategory": "DC-DC Converters",
                "package": "SOT-23-5",
                "library_type": "expand",
                "basic": 0,
                "preferred": 0,
                "stock": 20000,
                "price": "1-99:0.2500,100-:0.1500",
                "description": "5V Buck Regulator",
                "attributes": {},
            },
        ],
    )
    jlc_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    JlcpcbCatalogSyncer().sync_catalog(catalog_path=jlc_path, source_file=src_jlc, now=now)

    # Seed global KB with DigiKey/Mouser parts + PinMaps for alternate ranking + EUR-only part
    with Database(epf_home / "kb.sqlite") as gdb:
        gdb.migrate()
        p_dk = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPS62840YBGR",
                mpn_display="TPS62840YBGR",
                base_electrical_key="texas_instruments:TPS62840YBG",
                category="power_ics",
                package_code="DSBGA-6",
                lifecycle_status=LifecycleStatus.ACTIVE,
                openness_class_summary=OpennessClass.OPEN_NO_BLOB,
            )
        )
        # Stock cliff: 500 pcs available -> works at qty=5 & 100, cliff at qty=1000 & 10000!
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="296-TPS62840YBGRDKR-ND",
                part_id=p_dk.part_id,
                packaging_type=PackagingType.DKR,
                moq=1,
                order_multiple=1,
                stock_qty=500,
                reel_fee=Decimal("7.00"),
                price_breaks=[
                    PriceBreak(qty=1, unit_price=Decimal("2.00")),
                    PriceBreak(qty=100, unit_price=Decimal("1.50")),
                ],
                fetched_at=now,
            )
        )
        # Alternate A: drop-in pin-compatible PASS
        p_alt_drop = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPS62841YBGR",
                mpn_display="TPS62841YBGR",
                base_electrical_key="texas_instruments:TPS62841YBG",
                category="power_ics",
                package_code="DSBGA-6",
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="mouser",
                distributor_sku="595-TPS62841YBGR",
                part_id=p_alt_drop.part_id,
                stock_qty=50000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("1.90"))],
                fetched_at=now,
            )
        )
        pins_6 = [
            PinRecord(pin_number=str(i), pin_name=f"P{i}", direction=PinDirection.BIDIR)
            for i in range(1, 7)
        ]
        for key in (p_dk.base_electrical_key, p_alt_drop.base_electrical_key):
            upsert_pinmap(
                gdb,
                PinMap(
                    scope=Scope.GLOBAL,
                    base_electrical_key=key,
                    package_code="DSBGA-6",
                    pins=pins_6,
                ),
            )
        # Explicit-manufacturer lookup guard (verify-m5-io P3-5): Bosch BMI270 only
        p_bosch = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="bosch_sensortec",
                manufacturer_display="Bosch Sensortec",
                mpn_norm="BMI270",
                mpn_display="BMI270",
                base_electrical_key="bosch_sensortec:BMI270",
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="828-BMI270-CT-ND",
                part_id=p_bosch.part_id,
                stock_qty=1000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("3.00"))],
                fetched_at=now,
            )
        )
        # EUR-only part to verify pricing P2-1 exclusion from USD totals
        p_eur = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="EUR_ONLY_IC",
                mpn_display="EUR_ONLY_IC",
                base_electrical_key="acme:EUR_ONLY_IC",
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="farnell",
                distributor_sku="FN-EUR-1",
                part_id=p_eur.part_id,
                stock_qty=1000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("5.00"), currency="EUR")],
                fetched_at=now,
            )
        )

    # Seed project-scoped NDA cellular modem in .epf/local.sqlite + .epf/blobs/
    nda_secret_marker = "CONFIDENTIAL_MODEM_NDA_MARKER_999"
    nda_blobs = BlobStore(proj / ".epf" / "blobs")
    nda_blob = nda_blobs.put_bytes(b"%PDF-1.4\n%NDA\n%%EOF\n")
    with Database(proj / ".epf" / "local.sqlite") as pdb:
        pdb.migrate()
        p_nda = pdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="vendor_x",
                manufacturer_display="VendorX",
                mpn_norm="MODEM_NDA_1",
                mpn_display="MODEM_NDA_1",
                base_electrical_key="vendor_x:MODEM_NDA_1",
                scope=Scope.PROJECT,
                is_custom_nda=True,
                primary_datasheet_sha256=nda_blob.sha256,
                ecad_readiness_summary=f"~/private/{nda_secret_marker}.pdf",
            )
        )
        pdb.upsert_offer(
            DistributorOffer(
                provider="direct_nda",
                distributor_sku=f"/Users/secret/{nda_secret_marker}",
                part_id=p_nda.part_id,
                stock_qty=20000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("12.00"))],
                fetched_at=now,
            )
        )

    bom = BomDocument(
        project_name="open-phone-m5",
        lines=[
            BomLine(refdes=["C1", "C2"], mpn="CL05B104KO5NNNC", package_code="0402"),
            BomLine(refdes=["U1"], mpn="EXT_REG_5V", manufacturer="Acme", package_code="SOT-23-5"),
            BomLine(
                refdes=["U2"],
                mpn="TPS62840YBGR",
                manufacturer="Texas Instruments",
                package_code="DSBGA-6",
                approved_alternates=[BomAlternateRef(mpn="TPS62841YBGR")],
            ),
            BomLine(
                refdes=["U3"],
                mpn="MODEM_NDA_1",
                manufacturer="VendorX",
                scope=Scope.PROJECT,
                description=nda_secret_marker,
                notes=nda_secret_marker,
            ),
        ],
    )
    bom_path = proj / "bom.yaml"
    c_path = proj / "constraints.yaml"
    lock_v1 = proj / "bom.lock.json"
    lock_v2 = proj / "bom.lock.v2.json"
    save_bom_yaml(bom, bom_path)
    save_constraints_yaml(ConstraintsDocument(), c_path)

    # 1. Wired `epf bom price --pcba jlcpcb` (5/100/1000/10000 ladder)
    price_res = runner.invoke(
        app,
        [
            "bom",
            "price",
            "--bom",
            str(bom_path),
            "--pcba",
            "jlcpcb",
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert price_res.exit_code == int(ExitCode.OK), price_res.output
    p_data = orjson.loads(price_res.output)["data"]
    tier_5, tier_100, tier_1000, _tier_10000 = p_data["tiers"]
    # Extended JLCPCB feeder fee ($3.00) applied for EXT_REG_5V; C1/C2 basic ($0)
    assert Decimal(tier_5["total_pcba_feeder_fees"]) == Decimal("3.00")
    assert Decimal(tier_5["total_reel_fees"]) == Decimal("7.00")
    # U2 uses primary at qty=5/100, falls back to approved alt (stock cliff!) at qty=1000
    assert "U2" not in tier_5["stock_cliff_lines"]
    assert "U2" in tier_1000["stock_cliff_lines"]
    assert Decimal(tier_100["total_cash_outlay"]) > Decimal("0")

    # 2. Wired `epf bom lock` & zero NDA leakage in lockfile or global KB
    lock_res = runner.invoke(
        app,
        [
            "bom",
            "lock",
            "--bom",
            str(bom_path),
            "--constraints",
            str(c_path),
            "--pcba",
            "jlcpcb",
            "--out",
            str(lock_v1),
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert lock_res.exit_code == int(ExitCode.OK), lock_res.output
    lock_text = lock_v1.read_text(encoding="utf-8")
    assert nda_secret_marker not in lock_text
    assert ".epf/blobs" not in lock_text
    assert "~/private/" not in lock_text
    assert not (epf_home / "blobs").exists()

    # 3. Wired `epf bom diff --fail-on-breaking` (change U2 MPN -> breaking exit 3)
    bom_v2 = bom.model_copy(
        update={
            "lines": [
                ln.model_copy(update={"mpn": "TPS62841YBGR"}) if ln.mpn == "TPS62840YBGR" else ln
                for ln in bom.lines
            ]
        }
    )
    save_bom_yaml(bom_v2, proj / "bom.v2.yaml")
    lock_res2 = runner.invoke(
        app,
        [
            "bom",
            "lock",
            "--bom",
            str(proj / "bom.v2.yaml"),
            "--out",
            str(lock_v2),
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert lock_res2.exit_code == int(ExitCode.OK), lock_res2.output
    diff_res = runner.invoke(
        app,
        ["bom", "diff", str(lock_v1), str(lock_v2), "--fail-on-breaking", "--json"],
    )
    assert diff_res.exit_code == int(ExitCode.GATE_FAIL), diff_res.output
    diff_data = orjson.loads(diff_res.output)["data"]
    assert diff_data["has_breaking_changes"] is True
    assert any(e["kind"] == "mpn_changed" for e in diff_data["entries"])

    # 4. Wired `epf bom export --format jlcpcb` & zero NDA leakage
    exp_path = proj / "jlc.csv"
    exp_res = runner.invoke(
        app,
        [
            "bom",
            "export",
            "--bom",
            str(bom_path),
            "--format",
            "jlcpcb",
            "--qty",
            "10",
            "--out",
            str(exp_path),
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert exp_res.exit_code == int(ExitCode.OK), exp_res.output
    exp_text = exp_path.read_text(encoding="utf-8")
    assert "C1525" in exp_text
    assert "C888001" in exp_text
    assert nda_secret_marker not in exp_text

    # 5. Wired `epf part alternates` ranks drop-in TPS62841YBGR #1 with 0 secret hooks
    alt_res = runner.invoke(
        app,
        ["part", "alternates", "TPS62840YBGR", "--project-root", str(proj), "--json"],
    )
    assert alt_res.exit_code == int(ExitCode.OK), alt_res.output
    alt_cands = orjson.loads(alt_res.output)["data"]["candidates"]
    assert alt_cands[0]["mpn"] == "TPS62841YBGR"
    assert alt_cands[0]["pin_compatibility"] == PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE.value

    # 6. Verify remaining P2/P3 fixes directly:
    # pricing P2-1: EUR-only line excluded from USD totals
    eur_bom = BomDocument(
        project_name="eur-check",
        lines=[BomLine(refdes=["U9"], mpn="EUR_ONLY_IC")],
    )
    with Database(epf_home / "kb.sqlite", read_only=True) as gdb_ro:
        eur_report = price_bom_ladder(
            eur_bom, build_quantities=[10], global_db=gdb_ro, pcba_profile=PcbaProfile.NONE
        )
        assert eur_report.tiers[0].total_cash_outlay == Decimal("0")
        assert eur_report.tiers[0].unpriced_lines == ["U9"]
        assert any("currency mismatch" in w for w in eur_report.warnings)

        # io P3-5: explicit wrong manufacturer does NOT return Bosch BMI270 SKU
        wrong_mfr_bom = BomDocument(
            project_name="mfr-guard",
            lines=[BomLine(refdes=["U1"], mpn="BMI270", manufacturer="Texas Instruments")],
        )
        dk_csv = export_bom_digikey_csv(wrong_mfr_bom, global_db=gdb_ro)
        assert "828-BMI270-CT-ND" not in dk_csv.content

        # io P3-1: _csv_safe handles leading spaces, full-width equals, and \Z
        assert _csv_safe(" =1+1").startswith("'")
        assert _csv_safe("\uff1d1+1").startswith("'")
        assert _csv_safe("-1\n").startswith("'")

        # alternates P2 #3: MissingCredentialsError degrades gracefully without crashing
        class _NoCredProvider:
            @property
            def provider_name(self) -> str:
                return "digikey"

            def get_substitutions(self, mpn_or_sku: str) -> Any:
                raise MissingCredentialsError("digikey", "missing creds")

            def search(self, request: Any) -> Any:
                raise NotImplementedError

            def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> Any:
                raise NotImplementedError

            def get_pricing_stock(self, skus: Any) -> Any:
                raise NotImplementedError

            def rate_limit_status(self) -> Any:
                raise NotImplementedError

        jlc_ro = JlcpcbCatalog(jlc_path)
        alt_deg = find_alternates(
            "TPS62840YBGR",
            global_db=gdb_ro,
            jlcpcb_catalog=jlc_ro,
            providers=[_NoCredProvider()],
        )
        assert alt_deg.degraded is True
        assert any("MISSING_CREDENTIALS" in w for w in alt_deg.warnings)
        assert any(c.mpn == "TPS62841YBGR" for c in alt_deg.candidates)

        # Ensure generic CSV export keeps NDA lines redacted
        with Database(proj / ".epf" / "local.sqlite", read_only=True) as pdb_ro:
            gen_csv = export_bom_csv(bom, global_db=gdb_ro, project_db=pdb_ro)
        assert nda_secret_marker not in gen_csv.content


def test_m5_glue_r2_cli_and_ro_zero_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf_home"
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.chdir(proj)

    # 1. bom init rejects identical --bom and --constraints destination
    same_path = proj / "same.yaml"
    r_same = runner.invoke(
        app,
        [
            "bom",
            "init",
            "--bom",
            str(same_path),
            "--constraints",
            str(same_path),
            "--json",
        ],
    )
    assert r_same.exit_code == int(ExitCode.USAGE_ERROR), r_same.output
    assert not same_path.exists()

    # 2. bom add rejects duplicate refdes across lines (including cross-scope)
    r_add1 = runner.invoke(app, ["bom", "add", "U1", "AA101", "--json"])
    assert r_add1.exit_code == int(ExitCode.OK), r_add1.output
    r_add2 = runner.invoke(app, ["bom", "add", "U1", "MODEM1", "--scope", "project", "--json"])
    assert r_add2.exit_code == int(ExitCode.USAGE_ERROR), r_add2.output

    # 3. Seed idle WAL-mode global, project, and openness DBs (closed -> zero sidecars)
    kb_path = epf_home / "kb.sqlite"
    proj_db_path = proj / ".epf" / "local.sqlite"
    open_path = epf_home / "openness" / "upstream.sqlite"
    with Database(kb_path) as gdb:
        gdb.migrate()
        p_main = CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn_norm="REG500",
            mpn_display="REG500",
            base_electrical_key="ti:REG500",
            category="power_ics",
        )
        p_weak = CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn_norm="REG100",
            mpn_display="REG100",
            base_electrical_key="ti:REG100",
            category="power_ics",
        )
        for part, i_out in ((p_main, 0.5), (p_weak, 0.1)):
            gdb.upsert_part(part)
            gdb.upsert_offer(
                DistributorOffer(
                    part_id=part.part_id,
                    provider="digikey",
                    distributor_sku=f"DK-{part.mpn_norm}",
                    packaging_type=PackagingType.CT,
                    moq=1,
                    order_multiple=1,
                    stock_qty=100,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.50"))],
                )
            )
            gdb.insert_claim(
                SpecClaim(
                    subject_key=part.base_electrical_key,
                    attr_key="i_out_max_a",
                    value_type=ValueType.SCALAR,
                    value_json={"value": i_out, "unit": "A"},
                    source_tier=SourceTier.DATASHEET_VERIFIED,
                    source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=1),
                    verbatim_quote=f"Iout max {i_out} A",
                    extractor_id="test",
                )
            )
        p_pm_main = PinMap(
            base_electrical_key="ti:REG500",
            package_code="SOT23-5",
            pin_count=2,
            primary_source_tier=SourceTier.DATASHEET_VERIFIED,
            pins=[
                PinRecord(
                    pin_number="1",
                    pin_name="VIN",
                    direction=PinDirection.POWER_IN,
                    source_tier=SourceTier.DATASHEET_VERIFIED,
                ),
                PinRecord(
                    pin_number="2",
                    pin_name="GND",
                    direction=PinDirection.POWER_IN,
                    source_tier=SourceTier.DATASHEET_VERIFIED,
                ),
            ],
        )
        upsert_pinmap(gdb, p_pm_main)
        upsert_pinmap(
            gdb,
            p_pm_main.model_copy(
                update={"pinmap_id": "pm-reg100", "base_electrical_key": "ti:REG100"}
            ),
        )

    with Database(proj_db_path) as pdb:
        pdb.migrate()
        pdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="MODEM1",
                mpn_display="MODEM1",
                base_electrical_key="acme:MODEM1",
                scope=Scope.PROJECT,
                is_custom_nda=True,
            )
        )
    with OpennessStore(open_path):
        pass

    src_jlc = _write_cdfer_db(
        tmp_path / "src_jlc_wal.sqlite",
        [
            {
                "lcsc": 888001,
                "mfr": "REG500",
                "manufacturer": "Texas Instruments",
                "category": "Power Management (PMIC)",
                "subcategory": "DC-DC Converters",
                "package": "SOT23-5",
                "library_type": "base",
                "basic": 1,
                "stock": 5000,
                "price": "1-99:0.4500",
            }
        ],
    )
    jlc_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    JlcpcbCatalogSyncer().sync_catalog(
        catalog_path=jlc_path,
        source_file=src_jlc,
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    # Convert offline catalog to WAL mode and close cleanly (0 sidecars on disk).
    jlc_conn = sqlite3.connect(str(jlc_path), isolation_level=None)
    jlc_conn.execute("PRAGMA journal_mode = WAL;")
    jlc_conn.close()

    # Selector-free rule & combined-selector rule agreement between bom check and part alternates
    bom_doc = BomDocument(
        project_name="glue-r2",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="REG500",
                manufacturer="Texas Instruments",
                package_code="SOT23-5",
                group="power",
            ),
            BomLine(
                refdes=["U2"],
                mpn="REG100",
                manufacturer="Texas Instruments",
                package_code="SOT23-5",
                group="power",
            ),
        ],
    )
    bom_yaml = proj / "bom.yaml"
    save_bom_yaml(bom_doc, bom_yaml)

    c_sel_free = proj / "c_free.yaml"
    c_sel_free.write_text(
        "schema_version: epf.constraints.v1\nrules:\n  - where:\n      - 'i_out_max_a >= 0.5A'\n",
        encoding="utf-8",
    )
    c_combined = proj / "c_comb.yaml"
    c_combined.write_text(
        "schema_version: epf.constraints.v1\n"
        "rules:\n"
        "  - refdes: [U1]\n"
        "    group: other\n"
        "    where:\n"
        "      - 'i_out_max_a >= 0.5A'\n",
        encoding="utf-8",
    )

    def _snapshot(paths: list[Path]) -> dict[Path, tuple[str, int]]:
        return {
            p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in paths
        }

    db_paths = [kb_path, proj_db_path, open_path, jlc_path]
    for dbp in db_paths:
        assert not Path(f"{dbp}-wal").exists()
        assert not Path(f"{dbp}-shm").exists()
    before = _snapshot(db_paths)

    r_free = runner.invoke(
        app,
        [
            "part",
            "alternates",
            "REG500",
            "--bom",
            str(bom_yaml),
            "--bom-line",
            "U1",
            "--constraints",
            str(c_sel_free),
            "--source",
            "local",
            "--json",
        ],
    )
    assert r_free.exit_code == int(ExitCode.OK), r_free.output
    free_cands = {c["mpn"]: c["verdict"] for c in orjson.loads(r_free.output)["data"]["candidates"]}
    assert free_cands["REG100"] == "FAIL"

    r_chk_free = runner.invoke(
        app,
        [
            "bom",
            "check",
            "--bom",
            str(bom_yaml),
            "--constraints",
            str(c_sel_free),
            "--json",
        ],
    )
    assert r_chk_free.exit_code == int(ExitCode.GATE_FAIL), r_chk_free.output
    chk_lines = {
        ln["line_id"]: ln["verdict"] for ln in orjson.loads(r_chk_free.output)["data"]["lines"]
    }
    assert chk_lines["U2"] == "FAIL"

    # Combined selector (refdes=[U1], group=other) must NOT match U1 (group=power)
    r_comb = runner.invoke(
        app,
        [
            "part",
            "alternates",
            "REG500",
            "--bom",
            str(bom_yaml),
            "--bom-line",
            "U1",
            "--constraints",
            str(c_combined),
            "--source",
            "local",
            "--json",
        ],
    )
    assert r_comb.exit_code == int(ExitCode.OK), r_comb.output
    comb_cands = {c["mpn"]: c["verdict"] for c in orjson.loads(r_comb.output)["data"]["candidates"]}
    assert comb_cands["REG100"] == "PASS"

    # Run remaining offline read-only commands and verify zero sidecars + unchanged hash/mtime
    for args in (
        ["bom", "export", "--format", "json", "--bom", str(bom_yaml), "--json"],
        ["bom", "export", "--format", "csv", "--bom", str(bom_yaml), "--json"],
        ["bom", "export", "--format", "jlcpcb", "--bom", str(bom_yaml), "--json"],
        ["bom", "price", "--qty", "5", "--bom", str(bom_yaml), "--json"],
        [
            "bom",
            "risk",
            "--bom",
            str(bom_yaml),
            "--constraints",
            str(c_combined),
            "--json",
        ],
        [
            "bom",
            "lock",
            "--bom",
            str(bom_yaml),
            "--constraints",
            str(c_combined),
            "--out",
            str(proj / "bom.lock.json"),
            "--json",
        ],
        [
            "part",
            "alternates",
            "REG500",
            "--bom",
            str(bom_yaml),
            "--bom-line",
            "U1",
            "--constraints",
            str(c_combined),
            "--source",
            "auto",
            "--json",
        ],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == int(ExitCode.OK), f"{args}: {res.output}"

    after = _snapshot(db_paths)
    assert after == before
    for dbp in db_paths:
        assert not Path(f"{dbp}-wal").exists()
        assert not Path(f"{dbp}-shm").exists()
