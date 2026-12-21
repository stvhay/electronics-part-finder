"""Unit tests for M5 open BOM import/export adapters (KiCad, DigiKey, JLCPCB, CSV, JSON)."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import orjson
import pytest

from epf.bom.io import (
    BomExportResult,
    _csv_safe,
    export_bom,
    export_bom_csv,
    export_bom_digikey_csv,
    export_bom_jlcpcb_csv,
    export_bom_json,
    export_bom_kicad_csv,
    import_bom,
    import_bom_csv,
    import_bom_json,
    import_bom_kicad_csv,
    import_bom_kicad_xml,
)
from epf.bom.models import (
    BomDocument,
    BomExportFormat,
    BomImportFormat,
    BomLine,
    BomSchemaError,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
)
from epf.sourcing.jlcpcb import (
    CDFER_EXPECTED_FORMAT,
    JlcpcbCatalog,
    JlcpcbCatalogSyncer,
)

# ---------------------------------------------------------------------------
# Offline JLCPCB Catalog Test Fixture Helper
# ---------------------------------------------------------------------------

_CDFER_UPSTREAM_DDL = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);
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


def _build_offline_jlcpcb_catalog(tmp_path: Path) -> JlcpcbCatalog:
    upstream_path = tmp_path / "cdfer_upstream.sqlite3"
    catalog_path = tmp_path / "jlcpcb.sqlite"

    rows: list[dict[str, Any]] = [
        {
            "lcsc": 1525,
            "mfr": "CL05A106MQ5NUNC",
            "package": "0402",
            "manufacturer": "Samsung Electro-Mechanics",
            "category": "Capacitors",
            "subcategory": "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            "library_type": "base",
            "basic": 1,
            "preferred": 0,
            "stock": 250000,
            "description": "10uF 6.3V X5R 0402 MLCC",
            "price": "1-99:0.0080,100-999:0.0050",
        },
        {
            "lcsc": 25744,
            "mfr": "RC0402FR-0710KL",
            "package": "0402",
            "manufacturer": "YAGEO",
            "category": "Resistors",
            "subcategory": "Chip Resistor - Surface Mount",
            "library_type": "expand",
            "basic": 0,
            "preferred": 1,
            "stock": 500000,
            "description": "10k 1% 0402 Resistor",
            "price": "1-99:0.0020,100-999:0.0010",
        },
        {
            "lcsc": 999888,
            "mfr": "BMI270",
            "package": "LGA-14",
            "manufacturer": "Bosch Sensortec",
            "category": "Sensors",
            "subcategory": "IMU",
            "library_type": "expand",
            "basic": 0,
            "preferred": 0,
            "stock": 4200,
            "description": "6-axis IMU LGA-14",
            "price": "1-9:1.9500,10-99:1.6500",
        },
    ]

    conn = sqlite3.connect(str(upstream_path))
    conn.executescript(_CDFER_UPSTREAM_DDL)
    conn.execute("INSERT INTO meta(key, value) VALUES ('format', ?)", (CDFER_EXPECTED_FORMAT,))
    for r in rows:
        conn.execute(
            """
            INSERT INTO jlc_components (
                lcsc, fetched_at, present, sync_seen, category, subcategory,
                mfr, package, joints, manufacturer, library_type, preferred,
                last_on_stock, description, datasheet, stock, price, attributes,
                rohs, eccn, assembly, assembly_process, assembly_mode,
                website_component_id, attrition, basic
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                r["lcsc"],
                1792051407,
                1,
                1,
                r["category"],
                r["subcategory"],
                r["mfr"],
                r["package"],
                2,
                r["manufacturer"],
                r["library_type"],
                r["preferred"],
                1792051407,
                r["description"],
                "https://example.com/ds.pdf",
                r["stock"],
                r["price"],
                json.dumps({}),
                1,
                "EAR99",
                0,
                "SMT",
                "smtWeld",
                "1",
                json.dumps({"minPurchaseNum": 1, "leastNumber": 10}),
                r["basic"],
            ),
        )
    conn.commit()
    conn.close()

    syncer = JlcpcbCatalogSyncer(catalog_path=catalog_path)
    syncer.sync_catalog(source_file=upstream_path)
    return JlcpcbCatalog(catalog_path=catalog_path)


def _seed_global_and_project_dbs(
    tmp_path: Path,
) -> tuple[Path, Path]:
    global_path = tmp_path / "global_kb.sqlite"
    project_path = tmp_path / "project_local.sqlite"

    with Database(global_path) as gdb:
        gdb.migrate()
        cap = CanonicalPart(
            part_id="part-cap-10u",
            manufacturer_norm="samsung",
            manufacturer_display="Samsung Electro-Mechanics",
            mpn_norm="CL05A106MQ5NUNC",
            mpn_display="CL05A106MQ5NUNC",
            base_electrical_key="samsung:CL05A106MQ5NUNC",
            category="capacitors",
            package_code="0402",
            description="10uF 6.3V X5R 0402 MLCC",
        )
        gdb.upsert_part(cap)
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="1276-6524-1-ND",
                part_id=cap.part_id,
                packaging_type=PackagingType.CT,
                moq=1,
                stock_qty=50000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.015"))],
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="1276-6524-2-ND",
                part_id=cap.part_id,
                packaging_type=PackagingType.TR,
                moq=10000,
                stock_qty=200000,
                price_breaks=[PriceBreak(qty=10000, unit_price=Decimal("0.004"))],
            )
        )

        imu = CanonicalPart(
            part_id="part-imu-bmi270",
            manufacturer_norm="bosch",
            manufacturer_display="Bosch Sensortec",
            mpn_norm="BMI270",
            mpn_display="BMI270",
            base_electrical_key="bosch:BMI270",
            category="sensors_cameras_displays",
            package_code="LGA-14",
            description="6-Axis Smart IMU",
        )
        gdb.upsert_part(imu)
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="828-BMI270-CT-ND",
                part_id=imu.part_id,
                packaging_type=PackagingType.CT,
                moq=1,
                stock_qty=1200,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("2.10"))],
            )
        )

    with Database(project_path) as pdb:
        pdb.migrate()
        nda_modem = CanonicalPart(
            part_id="part-nda-modem",
            manufacturer_norm="confidential_rf",
            manufacturer_display="Confidential RF Corp",
            mpn_norm="MODEM-X99-NDA",
            mpn_display="MODEM-X99-NDA",
            base_electrical_key="confidential_rf:MODEM-X99-NDA",
            category="rf_frontend",
            is_custom_nda=True,
            scope=Scope.PROJECT,
            package_code="LGA-144",
            primary_datasheet_sha256="deadbeef0123456789abcdef0123456789abcdef",
            primary_datasheet_url="file:///Users/secret/project/.epf/blobs/de/deadbeef.pdf",
            description="TOP SECRET 5G MODEM under NDA (/Users/secret/project/.epf/local.sqlite)",
        )
        pdb.upsert_part(nda_modem)
        pdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="NDA-DIRECT-99",
                part_id=nda_modem.part_id,
                packaging_type=PackagingType.TRAY,
                moq=10,
                stock_qty=50,
                price_breaks=[PriceBreak(qty=10, unit_price=Decimal("28.50"))],
            )
        )

    return (global_path, project_path)


def _parse_csv(content: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content)))


# ---------------------------------------------------------------------------
# 1. KiCad CSV Import Tests
# ---------------------------------------------------------------------------


def test_import_kicad_csv_comma_merging_dnp_and_value_fallback(tmp_path: Path) -> None:
    csv_path = tmp_path / "open_phone_kicad.csv"
    # UTF-8-SIG BOM prefix, alias headers, duplicate MPN rows, blank MPN fallback, DNP variants.
    csv_text = (
        "\ufeff"
        "Designator,Manufacturer Part Number,Mfr,Package,Value,Qty,Description,Exclude from BOM\n"
        '"C2, C1",CL05A106MQ5NUNC,Samsung,0402,10uF,2,Decoupling Cap,\n'
        "C3,CL05A106MQ5NUNC,Samsung,0402,10uF,1,Decoupling Cap,0\n"
        "C9,CL05A106MQ5NUNC,Samsung,0402,10uF,1,Optional Cap,DNP\n"
        "R1,,Yageo,0402,10k 1%,1,Pullup resistor,false\n"
        "R2,,Yageo,0402,10k 1%,1,Pullup resistor,\n"
    )
    csv_path.write_text(csv_text, encoding="utf-8")

    doc = import_bom_kicad_csv(csv_path, project_name="phone-rev1")
    assert doc.project_name == "phone-rev1"
    assert len(doc.lines) == 3

    by_id = {line.line_id: line for line in doc.lines}
    assert set(by_id.keys()) == {"C1,C2,C3", "C9", "R1,R2"}

    cap_pop = by_id["C1,C2,C3"]
    assert cap_pop.refdes == ["C1", "C2", "C3"]
    assert cap_pop.qty_per_board == 3
    assert cap_pop.mpn == "CL05A106MQ5NUNC"
    assert cap_pop.manufacturer == "Samsung"
    assert cap_pop.package_code == "0402"
    assert cap_pop.dnp is False

    cap_dnp = by_id["C9"]
    assert cap_dnp.dnp is True
    assert cap_dnp.qty_per_board == 1

    res = by_id["R1,R2"]
    assert res.mpn == "10k 1%"
    assert res.value == "10k 1%"
    assert res.qty_per_board == 2


def test_import_kicad_csv_semicolon_delimited(tmp_path: Path) -> None:
    csv_path = tmp_path / "kicad_semi.csv"
    csv_text = (
        "Reference;Value;Footprint;MPN;Manufacturer;Do Not Populate\n"
        '"C1, C2";100nF;Capacitor_SMD:C_0402_1005Metric;GCM155R71C104KA55D;Murata;\n'
        "C3;100nF;Capacitor_SMD:C_0402_1005Metric;GCM155R71C104KA55D;Murata;no\n"
        "R99;0R;Resistor_SMD:R_0402_1005Metric;RC0402JR-070RL;Yageo;Yes\n"
    )
    csv_path.write_text(csv_text, encoding="utf-8")

    doc = import_bom_kicad_csv(csv_path)
    assert doc.project_name == "kicad_semi"
    by_id = {line.line_id: line for line in doc.lines}
    assert by_id["C1,C2,C3"].qty_per_board == 3
    assert by_id["C1,C2,C3"].package_code == "Capacitor_SMD:C_0402_1005Metric"
    assert by_id["R99"].dnp is True


def test_import_kicad_csv_errors(tmp_path: Path) -> None:
    with pytest.raises(BomSchemaError, match="not found"):
        import_bom_kicad_csv(tmp_path / "missing.csv")

    bad_utf8 = tmp_path / "bad_utf8.csv"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00")
    with pytest.raises(BomSchemaError, match="UTF-8"):
        import_bom_kicad_csv(bad_utf8)

    empty = tmp_path / "empty.csv"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(BomSchemaError, match="Empty"):
        import_bom_kicad_csv(empty)

    no_ref = tmp_path / "no_ref.csv"
    no_ref.write_text("MPN,Value\nBMI270,IMU\n", encoding="utf-8")
    with pytest.raises(BomSchemaError, match="reference designator"):
        import_bom_kicad_csv(no_ref)

    blank_mpn_val = tmp_path / "blank_mpn_val.csv"
    blank_mpn_val.write_text("Reference,MPN,Value\nU1,,\n", encoding="utf-8")
    with pytest.raises(BomSchemaError, match="Both MPN and Value are empty"):
        import_bom_kicad_csv(blank_mpn_val)

    bad_qty = tmp_path / "bad_qty.csv"
    bad_qty.write_text("Reference,MPN,Qty\nU1,BMI270,0\n", encoding="utf-8")
    with pytest.raises(BomSchemaError, match="Quantity"):
        import_bom_kicad_csv(bad_qty)


# ---------------------------------------------------------------------------
# 2. KiCad XML Import & XXE Rejection Tests
# ---------------------------------------------------------------------------


def test_import_kicad_xml_grouping_dnp_and_libsource(tmp_path: Path) -> None:
    xml_path = tmp_path / "schematic.xml"
    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<export version="E">
  <components>
    <comp ref="C2">
      <value>10uF</value>
      <footprint>Capacitor_SMD:C_0402_1005Metric</footprint>
      <libsource lib="Device" part="C" description="Unpolarized capacitor"/>
      <fields>
        <field name="MPN">CL05A106MQ5NUNC</field>
        <field name="Manufacturer">Samsung</field>
      </fields>
    </comp>
    <comp ref="C1">
      <value>10uF</value>
      <footprint>Capacitor_SMD:C_0402_1005Metric</footprint>
      <property name="MPN" value="CL05A106MQ5NUNC"/>
      <property name="Manufacturer" value="Samsung"/>
      <property name="dnp" value="false"/>
    </comp>
    <comp ref="R10">
      <value>0R</value>
      <footprint>Resistor_SMD:R_0402_1005Metric</footprint>
      <property name="dnp"/>
    </comp>
    <comp ref="R11">
      <value>4.7k</value>
      <footprint>Resistor_SMD:R_0402_1005Metric</footprint>
      <fields>
        <field name="DNP">DNP</field>
      </fields>
    </comp>
    <comp ref="U1">
      <value>BMI270</value>
      <footprint>Package_LGA:LGA-14</footprint>
      <fields>
        <field name="MPN">BMI270</field>
        <field name="Manufacturer">Bosch Sensortec</field>
        <field name="DNP"></field>
      </fields>
    </comp>
  </components>
</export>
"""
    xml_path.write_text(xml_text, encoding="utf-8")

    doc = import_bom_kicad_xml(xml_path, project_name="sensor-board")
    assert doc.project_name == "sensor-board"
    by_id = {line.line_id: line for line in doc.lines}
    assert set(by_id.keys()) == {"C1,C2", "R10", "R11", "U1"}

    assert by_id["C1,C2"].qty_per_board == 2
    assert by_id["C1,C2"].description == "Unpolarized capacitor"
    assert by_id["C1,C2"].dnp is False

    assert by_id["R10"].dnp is True
    assert by_id["R10"].mpn == "0R"

    assert by_id["R11"].dnp is True
    assert by_id["R11"].mpn == "4.7k"

    assert by_id["U1"].dnp is False
    assert by_id["U1"].manufacturer == "Bosch Sensortec"


@pytest.mark.parametrize(
    ("name", "payload", "match"),
    [
        (
            "xxe_doctype.xml",
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
            "<export><components><comp ref='U1'><value>&xxe;</value></comp></components></export>",
            "DTD/ENTITY",
        ),
        (
            "billion_laughs.xml",
            '<?xml version="1.0"?><!ENTITY lol "lol"><export><components/></export>',
            "DTD/ENTITY",
        ),
        (
            "malformed.xml",
            "<export><components><comp ref='U1'></export>",
            "Malformed KiCad XML",
        ),
        (
            "missing_components.xml",
            "<export><design/></export>",
            "Missing <components>",
        ),
        (
            "missing_ref.xml",
            "<export><components><comp><value>10k</value></comp></components></export>",
            "Missing required ref",
        ),
        (
            "blank_mpn_val.xml",
            "<export><components><comp ref='U1'><value>  </value></comp></components></export>",
            "Both MPN and Value are empty",
        ),
    ],
)
def test_import_kicad_xml_security_and_validation_errors(
    tmp_path: Path,
    name: str,
    payload: str,
    match: str,
) -> None:
    p = tmp_path / name
    p.write_text(payload, encoding="utf-8")
    with pytest.raises(BomSchemaError, match=match):
        import_bom_kicad_xml(p)


# ---------------------------------------------------------------------------
# 3. Generic CSV & JSON Importers + Roundtrip + Dispatcher Tests
# ---------------------------------------------------------------------------


def test_generic_csv_import_and_roundtrip(tmp_path: Path) -> None:
    bom = BomDocument(
        project_name="bus-check-rev2",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="BMI270",
                manufacturer="Bosch Sensortec",
                package_code="LGA-14",
                category="sensors_cameras_displays",
                bus_segment="I2C1_1V8",
                i2c_address="0x68",
                io_voltage_v=1.8,
                preferred_skus={"digikey": "828-BMI270-CT-ND", "lcsc": "C999888"},
            ),
            BomLine(
                refdes=["U2"],
                mpn="BMI270",
                manufacturer="Bosch Sensortec",
                package_code="LGA-14",
                category="sensors_cameras_displays",
                bus_segment="I2C1_1V8",
                i2c_address="0x69",
                io_voltage_v=1.8,
            ),
            BomLine(
                refdes=["C1", "C2"],
                mpn="CL05A106MQ5NUNC",
                manufacturer="Samsung",
                package_code="0402",
                category="capacitors",
                dnp=False,
            ),
            BomLine(
                refdes=["U99"],
                mpn="MODEM-X99-NDA",
                package_code="LGA-144",
                scope=Scope.PROJECT,
                dnp=True,
            ),
        ],
    )

    csv_out = tmp_path / "canonical.csv"
    res = export_bom_csv(bom, build_qty=100, output_path=csv_out)
    assert res.output_path == str(csv_out)
    assert res.row_count == 4

    reimported = import_bom_csv(csv_out, project_name="bus-check-rev2")
    by_id = {line.line_id: line for line in reimported.lines}
    assert set(by_id.keys()) == {"C1,C2", "U1", "U2", "U99"}
    # Distinct I2C addresses must NOT be collapsed on roundtrip!
    assert by_id["U1"].i2c_address == "0x68"
    assert by_id["U2"].i2c_address == "0x69"
    assert by_id["U1"].bus_segment == "I2C1_1V8"
    assert by_id["U1"].io_voltage_v == pytest.approx(1.8)
    assert by_id["U1"].preferred_skus == {"digikey": "828-BMI270-CT-ND", "lcsc": "C999888"}
    # QtyPerBoard must survive build_qty=100 export!
    assert by_id["C1,C2"].qty_per_board == 2
    assert by_id["U99"].scope == Scope.PROJECT
    assert by_id["U99"].dnp is True


def test_import_bom_json_canonical_simplified_array_and_export_roundtrip(tmp_path: Path) -> None:
    original = BomDocument(
        project_name="json-roundtrip",
        revision="rev-b",
        lines=[
            BomLine(
                refdes=["C1", "C2"],
                mpn="CL05A106MQ5NUNC",
                package_code="0402",
                value="10uF",
            ),
            BomLine(
                refdes=["U1"],
                mpn="BMI270",
                bus_segment="I2C1_1V8",
                i2c_address="0x68",
                io_voltage_v=1.8,
            ),
        ],
    )

    # 1) Full BomDocument epf.bom.v1 JSON roundtrip
    full_path = tmp_path / "full.json"
    full_path.write_bytes(orjson.dumps(original.model_dump(mode="json")))
    loaded_full = import_bom_json(full_path)
    assert loaded_full == original

    # 2) Simplified {"lines": [...]} object
    simp_obj_path = tmp_path / "simplified_obj.json"
    simp_obj_path.write_text(
        json.dumps(
            {
                "project_name": "mini",
                "lines": [
                    {
                        "reference": "R1, R2",
                        "mpn": "RC0402FR-0710KL",
                        "footprint": "0402",
                        "io_voltage": "1.8V",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded_obj = import_bom_json(simp_obj_path)
    assert loaded_obj.project_name == "mini"
    assert loaded_obj.lines[0].refdes == ["R1", "R2"]
    assert loaded_obj.lines[0].qty_per_board == 2
    assert loaded_obj.lines[0].io_voltage_v == pytest.approx(1.8)

    # 3) Simplified [...] array
    arr_path = tmp_path / "array.json"
    arr_path.write_text(
        json.dumps([{"ref": "C5", "value": "100nF", "package": "0402"}]),
        encoding="utf-8",
    )
    loaded_arr = import_bom_json(arr_path)
    assert loaded_arr.project_name == "array"
    assert loaded_arr.lines[0].mpn == "100nF"

    # 4) Exported JSON roundtrip via import_bom_json
    exported_path = tmp_path / "exported.json"
    export_bom_json(original, build_qty=50, output_path=exported_path)
    loaded_exported = import_bom_json(exported_path)
    assert loaded_exported.project_name == "json-roundtrip"
    assert loaded_exported.revision == "rev-b"
    assert [line.line_id for line in loaded_exported.lines] == ["C1,C2", "U1"]

    # 5) Invalid JSON cases
    bad_ver = tmp_path / "bad_ver.json"
    bad_ver.write_text(json.dumps({"schema_version": "epf.bom.v99", "lines": []}), encoding="utf-8")
    with pytest.raises(BomSchemaError, match="schema_version"):
        import_bom_json(bad_ver)

    no_lines = tmp_path / "no_lines.json"
    no_lines.write_text(json.dumps({"project_name": "empty"}), encoding="utf-8")
    with pytest.raises(BomSchemaError, match="lines"):
        import_bom_json(no_lines)


def test_import_bom_dispatcher_and_invalid_format(tmp_path: Path) -> None:
    # Extensionless XML & CSV sniffing under BomImportFormat.KICAD
    xml_no_ext = tmp_path / "kicad_bom_xml"
    xml_no_ext.write_text(
        "<export><components><comp ref='U1'><value>BMI270</value></comp></components></export>",
        encoding="utf-8",
    )
    assert import_bom(xml_no_ext, BomImportFormat.KICAD).lines[0].mpn == "BMI270"

    csv_no_ext = tmp_path / "kicad_bom_csv"
    csv_no_ext.write_text("Reference,MPN\nC1,CL05A106MQ5NUNC\n", encoding="utf-8")
    assert import_bom(csv_no_ext, "kicad").lines[0].mpn == "CL05A106MQ5NUNC"

    with pytest.raises(BomSchemaError, match="Unsupported BOM import format"):
        import_bom(csv_no_ext, "xlsx")


# ---------------------------------------------------------------------------
# 4. CSV Formula-Injection Guard Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("10", "10"),
        ("0.1234", "0.1234"),
        ("-5", "-5"),
        ("-3.3", "-3.3"),
        ("1.5e-6", "1.5e-6"),
        ("100nF X7R", "100nF X7R"),
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("=cmd|' /C calc'!A0", "'=cmd|' /C calc'!A0"),
        ("+1+1", "'+1+1"),
        ("+3.3", "'+3.3"),
        ("-1+1", "'-1+1"),
        ("-@SUM(1,1)", "'-@SUM(1,1)"),
        ("@SUM(A1:A5)", "'@SUM(A1:A5)"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
    ],
)
def test_csv_safe_neutralizes_formulas_and_preserves_numbers(raw: str, expected: str) -> None:
    assert _csv_safe(raw) == expected


# ---------------------------------------------------------------------------
# 5. DigiKey CSV Export Tests
# ---------------------------------------------------------------------------


def test_export_digikey_csv_sku_attrition_dnp_and_formula_guard(tmp_path: Path) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    bom = BomDocument(
        project_name="open-phone",
        lines=[
            BomLine(
                refdes=["C1", "C2"],
                mpn="CL05A106MQ5NUNC",
                package_code="0402",
                notes='=HYPERLINK("http://evil.example","click")',
            ),
            BomLine(
                refdes=["U1"],
                mpn="BMI270",
                package_code="LGA-14",
                notes="+cmd|'/C calc'!A0",
            ),
            BomLine(
                refdes=["R99"],
                mpn="RC0402FR-0710KL",
                package_code="0402",
                dnp=True,
            ),
        ],
    )

    out_path = tmp_path / "out" / "digikey.csv"
    with (
        Database(global_path, read_only=True) as gdb,
        Database(project_path, read_only=True) as pdb,
    ):
        res = export_bom_digikey_csv(
            bom,
            build_qty=5,
            include_attrition=True,
            global_db=gdb,
            project_db=pdb,
            output_path=out_path,
        )

    assert isinstance(res, BomExportResult)
    assert res.format == BomExportFormat.DIGIKEY
    assert res.row_count == 2
    assert res.skipped_dnp_count == 1
    assert res.output_path == str(out_path)
    assert out_path.read_text(encoding="utf-8") == res.content
    # Ensure atomic write left no temporary sibling files.
    assert list(out_path.parent.iterdir()) == [out_path]

    rows = _parse_csv(res.content)
    assert rows[0] == [
        "DigiKey Part Number",
        "Manufacturer Part Number",
        "Manufacturer",
        "Quantity",
        "Customer Reference",
        "Description",
        "Notes",
    ]
    # C1,C2: base=10, 0402 attrition=max(ceil(0.5), 10)=10 -> 20
    assert rows[1][0] == "1276-6524-1-ND"
    assert rows[1][1] == "CL05A106MQ5NUNC"
    assert rows[1][3] == "20"
    assert rows[1][4] == "C1,C2"
    assert rows[1][6].startswith("'=")

    # U1: base=5, LGA-14 attrition=0 -> 5
    assert rows[2][0] == "828-BMI270-CT-ND"
    assert rows[2][3] == "5"
    assert rows[2][6].startswith("'+")


# ---------------------------------------------------------------------------
# 6. JLCPCB CSV Export Tests (Offline JlcpcbCatalog)
# ---------------------------------------------------------------------------


def test_export_jlcpcb_csv_catalog_resolution_tiers_and_missing_warning(tmp_path: Path) -> None:
    catalog = _build_offline_jlcpcb_catalog(tmp_path)
    bom = BomDocument(
        project_name="pcba-run",
        lines=[
            BomLine(refdes=["C1", "C2"], mpn="CL05A106MQ5NUNC", value="10uF", package_code="0402"),
            BomLine(refdes=["R1"], mpn="RC0402FR-0710KL", value="10k", package_code="0402"),
            BomLine(refdes=["U1"], mpn="BMI270", value="BMI270", package_code="LGA-14"),
            BomLine(refdes=["U2"], mpn="UNKNOWN-PART-999", value="CUSTOM", package_code="QFN-16"),
            BomLine(refdes=["R9"], mpn="RC0402FR-0710KL", package_code="0402", dnp=True),
        ],
    )

    try:
        res = export_bom_jlcpcb_csv(
            bom,
            build_qty=10,
            include_attrition=True,
            jlcpcb_catalog=catalog,
        )
    finally:
        catalog.close()

    assert res.format == BomExportFormat.JLCPCB
    assert res.row_count == 4
    assert res.skipped_dnp_count == 1
    assert res.pcba_tier_summary == {
        "basic": 1,
        "preferred": 1,
        "extended": 1,
        "missing": 1,
    }
    assert any("UNKNOWN-PART-999" in w and "missing LCSC" in w for w in res.warnings)

    rows = _parse_csv(res.content)
    assert rows[0] == [
        "Comment",
        "Designator",
        "Footprint",
        "LCSC Part #",
        "PCBA Tier",
        "Quantity",
        "Manufacturer Part Number",
    ]
    by_des = {r[1]: r for r in rows[1:]}
    assert by_des["C1,C2"][3:6] == ["C1525", "basic", "30"]  # 20 + 10 attrition
    assert by_des["R1"][3:6] == ["C25744", "preferred", "20"]  # 10 + 10 attrition
    assert by_des["U1"][3:6] == ["C999888", "extended", "10"]  # 10 + 0 attrition
    assert by_des["U2"][3:6] == ["", "missing", "10"]


# ---------------------------------------------------------------------------
# 7. KiCad CSV, Generic CSV, JSON, Determinism, NDA Isolation & Zero DB Writes
# ---------------------------------------------------------------------------


def _table_row_counts(db: Database) -> dict[str, int]:
    tables = (
        "parts",
        "distributor_offers",
        "spec_claims",
        "blobs",
        "device_families",
    )
    out: dict[str, int] = {}
    for tbl in tables:
        row = db.connection.execute(f"SELECT COUNT(*) AS n FROM {tbl}").fetchone()
        assert row is not None
        out[tbl] = int(row["n"])
    return out


def test_all_exporters_determinism_nda_isolation_and_zero_global_writes(tmp_path: Path) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    catalog = _build_offline_jlcpcb_catalog(tmp_path)

    line_cap = BomLine(
        refdes=["C2", "C1"],
        mpn="CL05A106MQ5NUNC",
        value="10uF",
        package_code="0402",
        symbol_path="/Users/local/kicad/Device.kicad_sym",
    )
    line_imu = BomLine(
        refdes=["U1"],
        mpn="BMI270",
        value="BMI270",
        package_code="LGA-14",
        bus_segment="I2C1_1V8",
        i2c_address="0x68",
        io_voltage_v=1.8,
    )
    line_dnp = BomLine(
        refdes=["R9"],
        mpn="RC0402FR-0710KL",
        value="10k",
        package_code="0402",
        dnp=True,
    )
    line_nda = BomLine(
        refdes=["U50"],
        mpn="MODEM-X99-NDA",
        value="MODEM-X99-NDA",
        package_code="LGA-144",
        scope=Scope.PROJECT,
        description="Private line description referencing /Users/secret/project/.epf/blobs/abc",
        notes="NDA secret note with /Users/secret/project/.epf/local.sqlite",
        symbol_path="/Users/secret/project/.epf/symbols/modem.kicad_sym",
    )

    bom_a = BomDocument(project_name="open-phone", lines=[line_nda, line_dnp, line_imu, line_cap])
    bom_b = BomDocument(project_name="open-phone", lines=[line_cap, line_imu, line_dnp, line_nda])

    forbidden_substrings = (
        "/Users/secret",
        "/Users/local",
        ".epf/",
        "deadbeef0123456789",
        "TOP SECRET",
        "Private line description",
        "NDA secret note",
        "modem.kicad_sym",
        "Device.kicad_sym",
    )

    try:
        # Open global_db RW first to prove ZERO writes even when writable, then also verify RO!
        with Database(global_path) as gdb_rw, Database(project_path, read_only=True) as pdb_ro:
            before_counts = _table_row_counts(gdb_rw)
            before_ver_row = gdb_rw.connection.execute("PRAGMA data_version").fetchone()
            assert before_ver_row is not None
            before_ver = int(before_ver_row[0])

            for fmt in BomExportFormat:
                res_a = export_bom(
                    bom_a,
                    fmt,
                    build_qty=5,
                    global_db=gdb_rw,
                    project_db=pdb_ro,
                    jlcpcb_catalog=catalog,
                )
                res_b = export_bom(
                    bom_b,
                    fmt,
                    build_qty=5,
                    global_db=gdb_rw,
                    project_db=pdb_ro,
                    jlcpcb_catalog=catalog,
                )
                # Byte-for-byte deterministic regardless of input line ordering
                assert res_a.content == res_b.content
                assert res_a.nda_redacted_count == 1

                # Zero NDA path or private blob leakage across every export format
                for secret in forbidden_substrings:
                    assert secret not in res_a.content, f"Leaked {secret!r} in {fmt.value}"

            after_counts = _table_row_counts(gdb_rw)
            after_ver_row = gdb_rw.connection.execute("PRAGMA data_version").fetchone()
            assert after_ver_row is not None
            assert after_counts == before_counts
            assert int(after_ver_row[0]) == before_ver

        # Verify strictly read-only Database connection succeeds for all exporters
        with (
            Database(global_path, read_only=True) as gdb_ro,
            Database(project_path, read_only=True) as pdb_ro,
        ):
            kicad_res = export_bom_kicad_csv(bom_a, global_db=gdb_ro, project_db=pdb_ro)
            kicad_rows = _parse_csv(kicad_res.content)
            assert kicad_rows[0] == [
                "Reference",
                "Value",
                "Footprint",
                "Quantity",
                "Manufacturer",
                "MPN",
                "DNP",
                "Description",
            ]
            by_ref = {r[0]: r for r in kicad_rows[1:]}
            assert by_ref["R9"][6] == "DNP"
            assert by_ref["U50"][7] == "[NDA REDACTED]"
            assert kicad_res.skipped_dnp_count == 0

            json_res = export_bom_json(
                bom_a,
                build_qty=5,
                global_db=gdb_ro,
                project_db=pdb_ro,
                jlcpcb_catalog=catalog,
            )
            parsed = orjson.loads(json_res.content)
            assert parsed["schema_version"] == "epf.bom.v1"
            assert parsed["project_name"] == "open-phone"
            assert parsed["build_qty"] == 5
            assert parsed["pcba_tier_summary"] == {
                "basic": 1,
                "preferred": 0,
                "extended": 1,
                "missing": 1,
            }
            lines_by_id = {entry["line_id"]: entry for entry in parsed["lines"]}
            assert lines_by_id["U50"]["nda_redacted"] is True
            assert lines_by_id["U50"]["description"] == "[NDA REDACTED]"
            assert lines_by_id["U50"]["notes"] is None
            assert lines_by_id["U50"]["digikey_sku"] == "NDA-DIRECT-99"
            assert "symbol_path" not in lines_by_id["C1,C2"]
            assert "primary_datasheet_sha256" not in lines_by_id["U50"]
    finally:
        catalog.close()


def test_export_bom_validation_errors() -> None:
    bom = BomDocument(project_name="test", lines=[BomLine(refdes=["R1"], mpn="RC0402FR-0710KL")])

    with pytest.raises(BomSchemaError, match="Unsupported BOM export format"):
        export_bom(bom, "xlsx")

    with pytest.raises(BomSchemaError, match="build_qty"):
        export_bom_digikey_csv(bom, build_qty=0)

    with pytest.raises(BomSchemaError, match="build_qty"):
        export_bom_json(bom, build_qty=True)


def test_global_scope_line_never_reads_project_db(tmp_path: Path) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    bom = BomDocument(
        project_name="isolation-check",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="MODEM-X99-NDA",
                scope=Scope.GLOBAL,
            )
        ],
    )
    with (
        Database(global_path, read_only=True) as gdb,
        Database(project_path, read_only=True) as pdb,
    ):
        res = export_bom_digikey_csv(bom, global_db=gdb, project_db=pdb)
    rows = _parse_csv(res.content)
    # Must NOT pull NDA-DIRECT-99 or NDA metadata from project_db onto a Scope.GLOBAL line!
    assert rows[1][0] == ""
    assert "TOP SECRET" not in res.content
    assert "NDA-DIRECT-99" not in res.content


def test_jlcpcb_preferred_sku_resolves_tier_from_catalog(tmp_path: Path) -> None:
    catalog = _build_offline_jlcpcb_catalog(tmp_path)
    bom = BomDocument(
        project_name="pref-sku",
        lines=[
            BomLine(
                refdes=["C1"],
                mpn="ALT-ALIAS-MPN",
                package_code="0402",
                preferred_skus={"lcsc": "1525"},
            )
        ],
    )
    try:
        res = export_bom_jlcpcb_csv(
            bom,
            build_qty=1,
            include_attrition=False,
            jlcpcb_catalog=catalog,
        )
    finally:
        catalog.close()
    assert res.pcba_tier_summary == {"basic": 1, "preferred": 0, "extended": 0, "missing": 0}
    rows = _parse_csv(res.content)
    assert rows[1][3] == "C1525"
    assert rows[1][4] == "basic"


def test_nda_private_path_sku_redacted_across_all_exports(tmp_path: Path) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    # Seed a private-path SKU into project_db on the existing NDA part.
    with Database(project_path) as pdb_rw:
        part = pdb_rw.find_part_by_mpn("confidential_rf", "MODEM-X99-NDA")
        assert part is not None
        pdb_rw.connection.execute(
            "DELETE FROM distributor_offers WHERE part_id = ?",
            (part.part_id,),
        )
        pdb_rw.upsert_offer(
            DistributorOffer(
                part_id=part.part_id,
                provider="digikey",
                distributor_sku="~/secret/PRIVATESKU",
                moq=1,
                order_multiple=1,
                stock_qty=10,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("5.00"))],
                fetched_at=datetime.now(UTC),
            )
        )
        pdb_rw.upsert_offer(
            DistributorOffer(
                part_id=part.part_id,
                provider="lcsc",
                distributor_sku="../nda/C999999",
                moq=1,
                order_multiple=1,
                stock_qty=10,
                pcba_tier=PcbaTier.EXTENDED,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("4.50"))],
                fetched_at=datetime.now(UTC),
            )
        )

    bom = BomDocument(
        project_name="nda-path-sku",
        lines=[
            BomLine(
                refdes=["U2"],
                mpn="MODEM-X99-NDA",
                manufacturer="Confidential RF Corp",
                scope=Scope.PROJECT,
            )
        ],
    )
    with (
        Database(global_path, read_only=True) as gdb_ro,
        Database(project_path, read_only=True) as pdb_ro,
    ):
        for fmt in (
            BomExportFormat.DIGIKEY,
            BomExportFormat.JLCPCB,
            BomExportFormat.CSV,
            BomExportFormat.JSON,
        ):
            res = export_bom(bom, fmt, build_qty=1, global_db=gdb_ro, project_db=pdb_ro)
            assert "~/secret/PRIVATESKU" not in res.content, fmt.value
            assert "../nda/C999999" not in res.content, fmt.value
            assert res.nda_redacted_count == 1
        parsed = orjson.loads(export_bom_json(bom, global_db=gdb_ro, project_db=pdb_ro).content)
        assert parsed["lines"][0]["digikey_sku"] is None
        assert parsed["lines"][0]["lcsc_code"] is None
        assert parsed["lines"][0]["pcba_tier"] == "missing"


def test_importers_reject_duplicate_refdes(tmp_path: Path) -> None:
    same_bucket = tmp_path / "dup_same.csv"
    same_bucket.write_text(
        "RefDes,MPN,Value,Footprint\nU1,AA101,AA101,QFN\nU1,AA101,AA101,QFN\n",
        encoding="utf-8",
    )
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_csv(same_bucket)

    cross_bucket = tmp_path / "dup_cross.csv"
    cross_bucket.write_text(
        "RefDes,MPN,Value,Footprint\nU1,AA101,AA101,QFN\nU1,BB202,BB202,QFN\n",
        encoding="utf-8",
    )
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_csv(cross_bucket)

    dup_xml = tmp_path / "dup.xml"
    dup_xml.write_text(
        "<export><components>"
        "<comp ref='U1'><value>AA101</value></comp>"
        "<comp ref='U1'><value>BB202</value></comp>"
        "</components></export>",
        encoding="utf-8",
    )
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_kicad_xml(dup_xml)

    dup_json = tmp_path / "dup.json"
    dup_json.write_text(
        '[{"refdes": ["U1"], "mpn": "AA101"}, {"refdes": ["u1"], "mpn": "BB202"}]',
        encoding="utf-8",
    )
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_json(dup_json)

    intraline_csv = tmp_path / "dup_intra.csv"
    intraline_csv.write_text('RefDes,MPN,Qty\n"U1,U1",AA101,2\n', encoding="utf-8")
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_csv(intraline_csv)


def test_io_r2_lcsc_case_insensitive_paths_metadata_and_project_isolation(
    tmp_path: Path,
) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    catalog = _build_offline_jlcpcb_catalog(tmp_path)
    try:
        with Database(global_path) as gdb_rw, Database(project_path) as pdb_rw:
            # Global placeholder with same MPN as a project part that has NO offers.
            pub_same = CanonicalPart(
                part_id="part-pub-iso",
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="ISO-NDA-1",
                mpn_display="ISO-NDA-1",
                base_electrical_key="acme:ISO-NDA-1",
                scope=Scope.GLOBAL,
            )
            gdb_rw.upsert_part(pub_same)
            gdb_rw.upsert_offer(
                DistributorOffer(
                    part_id=pub_same.part_id,
                    provider="digikey",
                    distributor_sku="DK-PUBLIC-LEAK",
                    moq=1,
                    order_multiple=1,
                    stock_qty=50,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("1.00"))],
                    fetched_at=datetime.now(UTC),
                )
            )
            gdb_rw.upsert_offer(
                DistributorOffer(
                    part_id=pub_same.part_id,
                    provider="lcsc",
                    distributor_sku="C9100",
                    moq=1,
                    order_multiple=1,
                    stock_qty=50,
                    pcba_tier=PcbaTier.BASIC,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.50"))],
                    fetched_at=datetime.now(UTC),
                )
            )

            # Empty project-only part (no offers!) + LCSC file-URI offer on MODEM-X99-NDA
            priv_empty = CanonicalPart(
                part_id="part-priv-iso",
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="ISO-NDA-1",
                mpn_display="ISO-NDA-1",
                base_electrical_key="acme:ISO-NDA-1",
                scope=Scope.PROJECT,
                is_custom_nda=True,
            )
            pdb_rw.upsert_part(priv_empty)
            modem = pdb_rw.find_part_by_mpn("confidential_rf", "MODEM-X99-NDA")
            assert modem is not None
            pdb_rw.connection.execute(
                "DELETE FROM distributor_offers WHERE part_id = ?",
                (modem.part_id,),
            )
            pdb_rw.upsert_offer(
                DistributorOffer(
                    part_id=modem.part_id,
                    provider="lcsc",
                    distributor_sku="file:///Users/alice/x",
                    moq=1,
                    order_multiple=1,
                    stock_qty=10,
                    pcba_tier=PcbaTier.EXTENDED,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("3.00"))],
                    fetched_at=datetime.now(UTC),
                )
            )

        bom = BomDocument(
            project_name="r2-io",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="MODEM-X99-NDA",
                    manufacturer="Confidential RF Corp",
                    scope=Scope.PROJECT,
                    value="~/secret/val",
                    group="../nda/group",
                    bus_segment="C:/proj/bus",
                ),
                BomLine(
                    refdes=["U2"],
                    mpn="MODEM-X99-NDA",
                    manufacturer="Confidential RF Corp",
                    scope=Scope.PROJECT,
                    preferred_skus={"lcsc": ".epf/blobs/private"},
                ),
                BomLine(
                    refdes=["U3"],
                    mpn="ISO-NDA-1",
                    manufacturer="Acme",
                    scope=Scope.PROJECT,
                ),
            ],
        )

        with (
            Database(global_path, read_only=True) as gdb_ro,
            Database(project_path, read_only=True) as pdb_ro,
        ):
            for fmt in (
                BomExportFormat.JSON,
                BomExportFormat.CSV,
                BomExportFormat.JLCPCB,
                BomExportFormat.KICAD,
                BomExportFormat.DIGIKEY,
            ):
                res = export_bom(
                    bom,
                    fmt,
                    build_qty=1,
                    global_db=gdb_ro,
                    project_db=pdb_ro,
                    jlcpcb_catalog=catalog,
                )
                upper = res.content.upper()
                assert "FILE:///" not in upper, fmt.value
                assert ".EPF/BLOBS" not in upper, fmt.value
                assert "~/SECRET/VAL" not in upper, fmt.value
                assert "../NDA/GROUP" not in upper, fmt.value
                assert "C:/PROJ/BUS" not in upper, fmt.value
                assert "DK-PUBLIC-LEAK" not in upper, fmt.value
                assert "C9100" not in upper, fmt.value
    finally:
        catalog.close()


def test_io_r3_warning_redaction_mfr_pref_sku_tier_summary_and_list_refdes(
    tmp_path: Path,
) -> None:
    global_path, project_path = _seed_global_and_project_dbs(tmp_path)
    catalog = _build_offline_jlcpcb_catalog(tmp_path)
    try:
        with Database(global_path) as gdb_rw:
            acme = CanonicalPart(
                part_id="part-acme-cc106",
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="CC106",
                mpn_display="CC106",
                base_electrical_key="acme:CC106",
                package_code="QFN-4",
            )
            gdb_rw.upsert_part(acme)
            gdb_rw.upsert_offer(
                DistributorOffer(
                    part_id=acme.part_id,
                    provider="digikey",
                    distributor_sku="DK-CC106",
                    moq=1,
                    order_multiple=1,
                    stock_qty=100,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("1.00"))],
                    fetched_at=datetime.now(UTC),
                )
            )
            gdb_rw.upsert_offer(
                DistributorOffer(
                    part_id=acme.part_id,
                    provider="lcsc",
                    distributor_sku="C9101",
                    moq=1,
                    order_multiple=1,
                    stock_qty=100,
                    pcba_tier=PcbaTier.BASIC,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.40"))],
                    fetched_at=datetime.now(UTC),
                )
            )

        # 1. Export warnings must never disclose private MPN paths across all 5 formats.
        bom_priv = BomDocument(
            project_name="r3-warn",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="/Users/alice/nda/mpn",
                    scope=Scope.PROJECT,
                )
            ],
        )
        # 2. Incompatible preferred SKUs for TI CC106 must be omitted (not extended).
        bom_mfr = BomDocument(
            project_name="r3-mfr",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="CC106",
                    manufacturer="Texas Instruments",
                    package_code="QFN-4",
                    preferred_skus={"digikey": "DK-CC106", "lcsc": "C9101"},
                )
            ],
        )
        # 3. Unresolved preferred LCSC (PcbaTier.NONE) increments missing, not extended.
        bom_unres = BomDocument(
            project_name="r3-unres",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="UNRESOLVED1",
                    preferred_skus={"lcsc": "C7777777"},
                )
            ],
        )

        with (
            Database(global_path, read_only=True) as gdb_ro,
            Database(project_path, read_only=True) as pdb_ro,
        ):
            for fmt in BomExportFormat:
                res_priv = export_bom(
                    bom_priv,
                    fmt,
                    build_qty=1,
                    global_db=gdb_ro,
                    project_db=pdb_ro,
                    jlcpcb_catalog=catalog,
                )
                assert "/Users/alice/nda/mpn" not in res_priv.content, fmt.value
                assert all("/Users/alice/nda/mpn" not in w for w in res_priv.warnings), fmt.value

            for fmt in (
                BomExportFormat.DIGIKEY,
                BomExportFormat.JLCPCB,
                BomExportFormat.CSV,
                BomExportFormat.JSON,
            ):
                res_mfr = export_bom(
                    bom_mfr,
                    fmt,
                    build_qty=1,
                    global_db=gdb_ro,
                    project_db=pdb_ro,
                    jlcpcb_catalog=catalog,
                )
                assert "DK-CC106" not in res_mfr.content, fmt.value
                assert "C9101" not in res_mfr.content, fmt.value
                if fmt in (BomExportFormat.JLCPCB, BomExportFormat.CSV, BomExportFormat.JSON):
                    assert res_mfr.pcba_tier_summary["extended"] == 0, fmt.value
                    assert res_mfr.pcba_tier_summary["missing"] == 1, fmt.value

            res_unres = export_bom_jlcpcb_csv(
                bom_unres,
                build_qty=1,
                global_db=gdb_ro,
                project_db=pdb_ro,
                jlcpcb_catalog=catalog,
            )
            assert res_unres.pcba_tier_summary["extended"] == 0
            assert res_unres.pcba_tier_summary["missing"] == 1
    finally:
        catalog.close()

    # 4. List element containing separator duplicate raises BomSchemaError.
    dup_list_json = tmp_path / "dup_list.json"
    dup_list_json.write_text('[{"refdes": ["U1,U1"], "mpn": "DUPE"}]', encoding="utf-8")
    with pytest.raises(BomSchemaError, match="Duplicate reference designator"):
        import_bom_json(dup_list_json)


def test_io_r4_delimited_file_uri_mpn_redacted_everywhere() -> None:
    bom = BomDocument(
        project_name="r4-uri",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="<file:///Users/alice/nda/drawing.pdf>",
                scope=Scope.PROJECT,
            )
        ],
    )
    for fmt in BomExportFormat:
        res = export_bom(bom, fmt, build_qty=1)
        assert "drawing.pdf" not in res.content, fmt.value
        assert all("drawing.pdf" not in w for w in res.warnings), fmt.value


def test_io_fu018_legitimate_http_urls_with_commas_and_ipv6_preserved() -> None:
    url_comma = "https://docs.example.com/spec?ids=1,2&next=/catalog/item"
    url_ipv6 = "https://[2001:db8::1]/.EPF/BLOBS/item"
    bom = BomDocument(
        project_name="fu018-urls",
        lines=[
            BomLine(refdes=["U1"], mpn="PUB1", notes=url_comma),
            BomLine(refdes=["U2"], mpn="PUB2", notes=url_ipv6),
        ],
    )
    json_payload = orjson.loads(export_bom_json(bom, build_qty=1).content)
    by_id = {entry["line_id"]: entry for entry in json_payload["lines"]}
    assert by_id["U1"]["notes"] == url_comma
    assert by_id["U2"]["notes"] == url_ipv6

    dk_rows = _parse_csv(export_bom_digikey_csv(bom, build_qty=1).content)
    dk_by_ref = {r[4]: r[6] for r in dk_rows[1:]}
    assert dk_by_ref["U1"] == url_comma
    assert dk_by_ref["U2"] == url_ipv6


def test_io_fu017_kicad_merge_preserves_distinct_manufacturers_and_export_mode(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "kicad_mfr.csv"
    csv_path.write_text(
        "Reference,MPN,Manufacturer,Footprint,Value,Qty\n"
        "C1,CL05A106MQ5NUNC,Samsung,0402,10uF,1\n"
        "C2,CL05A106MQ5NUNC,Murata,0402,10uF,1\n",
        encoding="utf-8",
    )
    csv_doc = import_bom_kicad_csv(csv_path)
    assert len(csv_doc.lines) == 2
    assert {line.manufacturer for line in csv_doc.lines} == {"Samsung", "Murata"}

    xml_path = tmp_path / "kicad_mfr.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<export version="E">
  <components>
    <comp ref="C1">
      <value>10uF</value>
      <footprint>0402</footprint>
      <fields>
        <field name="MPN">CL05A106MQ5NUNC</field>
        <field name="Manufacturer">Samsung</field>
      </fields>
    </comp>
    <comp ref="C2">
      <value>10uF</value>
      <footprint>0402</footprint>
      <fields>
        <field name="MPN">CL05A106MQ5NUNC</field>
        <field name="Manufacturer">Murata</field>
      </fields>
    </comp>
  </components>
</export>
""",
        encoding="utf-8",
    )
    xml_doc = import_bom_kicad_xml(xml_path)
    assert len(xml_doc.lines) == 2
    assert {line.manufacturer for line in xml_doc.lines} == {"Samsung", "Murata"}

    out_csv = tmp_path / "out.csv"
    out_json = tmp_path / "out.json"
    export_bom_csv(csv_doc, build_qty=1, output_path=out_csv)
    export_bom_json(csv_doc, build_qty=1, output_path=out_json)
    assert (out_csv.stat().st_mode & 0o777) == 0o644
    assert (out_json.stat().st_mode & 0o777) == 0o644
