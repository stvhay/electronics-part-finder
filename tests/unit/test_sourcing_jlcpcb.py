"""Unit tests for offline JLCPCB/LCSC SQLite mirror sync, FU-005 hardening, and CLI."""

from __future__ import annotations

import json
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.catalog_cmd import register_catalog_commands
from epf.core.models import ExitCode, PcbaTier, PriceBreak, SourceTier
from epf.sourcing.base import ParameterFilter, PartNotFoundError, ProviderAdapter, SearchRequest
from epf.sourcing.jlcpcb import (
    CDFER_DEFAULT_URL,
    CDFER_EXPECTED_FORMAT,
    JLCPCB_DATASHEET_HEADERS,
    JLCPCB_PROVIDER,
    STALE_CATALOG_DAYS,
    WARN_STALE_CATALOG_MIRROR,
    CatalogSyncError,
    JlcpcbCatalog,
    JlcpcbCatalogSyncer,
    JlcpcbProviderAdapter,
    _parse_rdson,
    clean_jlcpcb_manufacturer,
    normalize_jlcpcb_category,
    parse_attrition_json,
    parse_price_csv,
    requires_jlcpcb_datasheet_headers,
)

FIXTURE_SAMPLE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "spikes" / "jlcpcb" / "sample_10_rows.json"
)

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
-- Intentionally mirror upstream CDFER bug: empty external-content FTS5 never rebuilt.
CREATE VIRTUAL TABLE jlc_components_fts USING fts5(
    lcsc, mfr, package, description, datasheet, content='jlc_components'
);
"""


def _make_row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "lcsc": 100001,
        "fetched_at": 1792051407,
        "present": 1,
        "sync_seen": 1,
        "category": "Capacitors",
        "subcategory": "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
        "mfr": "TEST-PART-1",
        "package": "0402",
        "joints": 2,
        "manufacturer": "Samsung Electro Mechanics",
        "library_type": "expand",
        "preferred": 0,
        "last_on_stock": 1792051407,
        "description": "100nF 16V X7R ±10% 0402 MLCC",
        "datasheet": "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/12345",
        "stock": 500,
        "price": "1-99:0.0100,100-999:0.0080,1000-:0.0050",
        "attributes": {},
        "rohs": 1,
        "eccn": "EAR99",
        "assembly": 0,
        "assembly_process": "SMT",
        "assembly_mode": "smtWeld",
        "website_component_id": "1",
        "attrition": {
            "minPurchaseNum": 1,
            "leastNumber": 10,
            "leastPatchNumber": 10,
            "lossNumber": 5,
        },
        "basic": 0,
    }
    base.update(overrides)
    return base


def _build_cdfer_db(
    dest: Path,
    rows: list[dict[str, Any]],
    *,
    meta_format: str = CDFER_EXPECTED_FORMAT,
) -> Path:
    if dest.exists():
        dest.unlink()
    conn = sqlite3.connect(str(dest))
    conn.executescript(_CDFER_UPSTREAM_DDL)
    conn.execute("INSERT INTO meta(key, value) VALUES ('format', ?)", (meta_format,))
    for row in rows:
        attrs = row.get("attributes", {})
        attrs_s = attrs if isinstance(attrs, str) else json.dumps(attrs)
        att = row.get("attrition", {})
        att_s = att if isinstance(att, str) else json.dumps(att)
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
                row["lcsc"],
                row["fetched_at"],
                row.get("present", 1),
                row.get("sync_seen", 1),
                row.get("category", ""),
                row.get("subcategory", ""),
                row["mfr"],
                row.get("package", ""),
                row.get("joints", 2),
                row.get("manufacturer", ""),
                row.get("library_type", "expand"),
                row.get("preferred", 0),
                row.get("last_on_stock", row["fetched_at"]),
                row.get("description", ""),
                row.get("datasheet", ""),
                row["stock"],
                row.get("price", ""),
                attrs_s,
                row.get("rohs", 1),
                row.get("eccn", ""),
                row.get("assembly", 0),
                row.get("assembly_process", "SMT"),
                row.get("assembly_mode", "smtWeld"),
                row.get("website_component_id", "1"),
                att_s,
                row.get("basic", 0),
            ),
        )
    conn.commit()
    conn.close()
    return dest


def _load_fixture_rows() -> list[dict[str, Any]]:
    payload = json.loads(FIXTURE_SAMPLE_PATH.read_text(encoding="utf-8"))
    return [entry["row"] for entry in payload["rows"]]


def _make_cli_app() -> typer.Typer:
    app = typer.Typer(name="epf")
    register_catalog_commands(app)
    return app


def test_helper_parsers_price_attrition_vendor_category() -> None:
    # Price CSV exact Decimal precision & sorting
    breaks = parse_price_csv("1000-4999:0.0032,1-999:0.0041,50200-:0.0017")
    assert breaks == [
        PriceBreak(qty=1, unit_price=Decimal("0.0041"), currency="USD"),
        PriceBreak(qty=1000, unit_price=Decimal("0.0032"), currency="USD"),
        PriceBreak(qty=50200, unit_price=Decimal("0.0017"), currency="USD"),
    ]
    assert parse_price_csv("") == []
    assert parse_price_csv("[]") == []

    # Attrition JSON valid + malformed/null handling
    att = parse_attrition_json(
        '{"minPurchaseNum": 5, "leastNumber": 20, "leastPatchNumber": 20, "lossNumber": 10}'
    )
    assert att == {
        "minPurchaseNum": 5,
        "leastNumber": 20,
        "leastPatchNumber": 20,
        "lossNumber": 10,
    }
    assert parse_attrition_json(None) == {}
    assert parse_attrition_json("{not-json") == {}

    # FU-005 manufacturer cleanup
    assert clean_jlcpcb_manufacturer("") == ("unknown", "")
    assert clean_jlcpcb_manufacturer("   ") == ("unknown", "")
    assert clean_jlcpcb_manufacturer("UNI-ROYAL(Uniroyal Elec)") == (
        "uniroyal",
        "UNI-ROYAL(Uniroyal Elec)",
    )
    assert clean_jlcpcb_manufacturer("FH(Guangdong Fenghua Advanced Tech)")[0] == "fenghua"
    assert clean_jlcpcb_manufacturer("Texas Instruments(TI)")[0] == "texas_instruments"
    assert clean_jlcpcb_manufacturer("ROHM Semicon")[0] == "rohm"

    # FU-005 duplicate punctuation & alias categories
    assert normalize_jlcpcb_category("", "") == (None, None)
    assert normalize_jlcpcb_category("Triode/MOS Tube/Transistor", "MOSFETs") == (
        "mosfets_bjts",
        "si_mosfets",
    )
    assert normalize_jlcpcb_category(
        "Silicon Carbide (SiC) Devices",
        "Silicon Carbide Field Effect Transistor (MOSFET)",
    ) == ("mosfets_bjts", "si_mosfets")
    assert normalize_jlcpcb_category("Resistors", "Current Sense Resistors / Shunt Resistors") == (
        "resistors",
        "si_resistors",
    )
    assert normalize_jlcpcb_category("Resistors", "Current Sense Resistors, Shunt & Arrays") == (
        "resistors",
        "si_resistors",
    )

    # Datasheet header detection
    assert requires_jlcpcb_datasheet_headers(
        "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/8579707190011494400"
    )
    assert not requires_jlcpcb_datasheet_headers(
        "https://www.nxp.com/docs/en/data-sheet/TJA1050.pdf"
    )
    assert "Referer" in JLCPCB_DATASHEET_HEADERS
    assert "User-Agent" in JLCPCB_DATASHEET_HEADERS


def test_sync_fixture_and_all_six_si_families_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Block all outbound network sockets to guarantee zero live calls.
    def _deny_net(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Outbound network call attempted during offline sync/query!")

    monkeypatch.setattr(socket.socket, "connect", _deny_net)
    monkeypatch.setattr(socket, "getaddrinfo", _deny_net)

    fixture_rows = _load_fixture_rows()

    # Add synthetic rows covering all 6 SI families + FU-005 edge cases + stock < 5 filter.
    ts_old = int(datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC).timestamp())
    ts_new = int(datetime(2026, 12, 19, 18, 30, 0, tzinfo=UTC).timestamp())

    extra_rows = [
        # Stock < 5 must be filtered out
        _make_row(lcsc=999001, mfr="LOW-STOCK-PART", stock=4),
        # Uncategorized + missing manufacturer row -> MUST still be indexed in jlc_parts + FTS5!
        _make_row(
            lcsc=999002,
            mfr="MYSTERY-SENSOR-42",
            manufacturer="",
            category="",
            subcategory="",
            package="QFN-16",
            description="Proprietary telemetry module uncategorized",
            datasheet="https://vendor.example.com/mystery.pdf",
            stock=250,
            fetched_at=ts_old,
            attrition="{malformed-json",
        ),
        # Capacitor with dimensions & max_height_m
        _make_row(
            lcsc=999003,
            mfr="GRM155R61A106ME44D",
            manufacturer="Murata Electronics",
            category="Capacitors",
            subcategory="Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            package="0402",
            stock=50000,
            fetched_at=ts_new,
            attributes={
                "Capacitance": "10uF",
                "Voltage Rating": "10V",
                "Temperature Coefficient": "X5R",
                "Tolerance": "±20%",
                "Height - Seated (Max)": "0.55mm",
                "Size / Dimension": "1.00mm x 0.50mm",
            },
        ),
        # Resistor with fractional power rating and parenthetical vendor
        _make_row(
            lcsc=999004,
            mfr="RC0402FR-0710KL",
            manufacturer="UNI-ROYAL(Uniroyal Elec)",
            category="Resistors",
            subcategory="Chip Resistor - Surface Mount",
            package="0402",
            library_type="base",
            basic=1,
            stock=120000,
            attributes={
                "Resistance": "10kΩ",
                "Power(Watts)": "1/16W",
                "Tolerance": "±1%",
                "Temperature Coefficient": "±100ppm/℃",
                "Voltage-Supply(Max)": "50V",
            },
        ),
        # SiC MOSFET under duplicate/alternate category spelling
        _make_row(
            lcsc=999005,
            mfr="SCT3080ALGC11",
            manufacturer="ROHM Semicon",
            category="Silicon Carbide (SiC) Devices",
            subcategory="Silicon Carbide Field Effect Transistor (MOSFET)",
            package="TO-247-3",
            stock=300,
            attributes={
                "Type": "N-Channel",
                "Drain to Source Voltage": "650V",
                "Current - Continuous Drain(Id)": "30A",
                "RDS(on)": "80mΩ@18V",
                "Gate Threshold Voltage (Vgs(th))": "2.7V~5.6V",
                "Gate Charge(Qg)": "60nC",
            },
        ),
        # Triode/MOS Tube/Transistor duplicate category spelling
        _make_row(
            lcsc=999006,
            mfr="AO3400A",
            manufacturer="Alpha & Omega Semicon",
            category="Triode/MOS Tube/Transistor",
            subcategory="MOSFETs",
            package="SOT-23",
            library_type="expand",
            preferred=1,
            stock=85000,
            attributes={
                "Type": "N-Channel",
                "Drain to Source Voltage": "30V",
                "Current - Continuous Drain(Id)": "5.7A",
                "RDS(on)": "26.5mΩ@10V",
                "Gate Threshold Voltage (Vgs(th))": "1.45V",
                "Gate Charge(Qg)": "6nC",
            },
        ),
        # Inductor
        _make_row(
            lcsc=999007,
            mfr="SWPA4018S4R7MT",
            manufacturer="Sunlord",
            category="Inductors / Coils / Transformers",
            subcategory="Power Inductors",
            package="SMD,4x4mm",
            library_type="base",
            basic=1,
            stock=45000,
            description="4.7uH 2A 45mΩ Shielded Power Inductor",
            attributes={
                "Inductance": "4.7uH",
                "Current Rating": "2A",
                "DC Resistance (DCR)": "45mΩ",
                "Current - Saturation": "2.4A",
                "Shielding": "Shielded",
            },
        ),
        # Diode / TVS
        _make_row(
            lcsc=999008,
            mfr="USBLC6-2SC6",
            manufacturer="STMicroelectronics",
            category="Diodes",
            subcategory="ESD and Surge Protection (TVS/ESD)",
            package="SOT-23-6",
            library_type="expand",
            preferred=1,
            stock=65000,
            description="5.25V 0.5pF ±15kV ESD Protection TVS",
            attributes={
                "Reverse Standoff Voltage (Vrwm)": "5.25V",
                "Breakdown Voltage (Vbr)": "6V",
                "Reverse Voltage (Vr)": "5.5V",
                "Forward Voltage (Vf@If)": "1.2V@10mA",
                "Average Rectified Current (Io)": "1A",
                "Junction Capacitance": "0.5pF",
                "ESD Protection": "±15kV",
            },
        ),
        # Power IC (Buck converter)
        _make_row(
            lcsc=999009,
            mfr="TPS62840YBGR",
            manufacturer="Texas Instruments(TI)",
            category="Power Management (PMIC)",
            subcategory="DC-DC Converters",
            package="DSBGA-6",
            stock=12000,
            description="1.8V~6.5V Input 750mA Ultra-Low Iq 60nA Buck Converter",
            attributes={
                "Topology": "Buck",
                "Input Voltage": "1.8V~6.5V",
                "Output Voltage": "0.8V~3.6V",
                "Current - Output": "750mA",
                "Current - Quiescent (Iq)": "60nA",
                "Frequency - Switching": "1.8MHz",
            },
        ),
    ]

    src_db = _build_cdfer_db(tmp_path / "cdfer.sqlite3", fixture_rows + extra_rows)
    out_catalog = tmp_path / "catalogs" / "jlcpcb.sqlite"
    sync_now = datetime(2026, 12, 20, 22, 0, 0, tzinfo=UTC)

    syncer = JlcpcbCatalogSyncer(catalog_path=out_catalog)
    result = syncer.sync_catalog(source_file=src_db, now=sync_now)

    assert result.provider == JLCPCB_PROVIDER
    assert result.not_modified is False
    assert result.skipped_low_stock == 1
    assert result.total_rows == len(fixture_rows) + len(extra_rows) - 1
    assert result.family_counts["si_capacitors"] == 5
    assert result.family_counts["si_resistors"] == 3
    assert result.family_counts["si_mosfets"] == 4
    assert result.family_counts["si_inductors"] == 1
    assert result.family_counts["si_diodes_tvs"] == 1
    assert result.family_counts["si_power_ics"] == 1

    with JlcpcbCatalog(out_catalog) as cat:
        # Stock < 5 was filtered out
        assert cat.get_by_lcsc("C999001") is None

        # Missing manufacturer + missing category row still indexed & FTS5-searchable!
        mystery = cat.get_by_lcsc("C999002")
        assert mystery is not None
        assert mystery.part.manufacturer_norm == "unknown"
        assert mystery.part.manufacturer_display == ""
        assert mystery.part.category is None
        assert mystery.raw_payload is not None
        assert mystery.raw_payload["attrition"] == {}
        assert mystery.raw_payload["datasheet_needs_jlc_headers"] is False
        # Per-row fetched_at preserved (NOT sync_now!)
        assert mystery.offers[0].fetched_at == datetime.fromtimestamp(ts_old, tz=UTC)
        assert mystery.offers[0].fetched_at != sync_now
        fts_hits = cat.search("telemetry uncategorized")
        assert any(c.offers[0].distributor_sku == "C999002" for c in fts_hits)

        # Fixture row C6952 (TJA1050T/CM,118): blank manufacturer, Preferred, direct NXP datasheet
        tja = cat.get_by_lcsc("6952")
        assert tja is not None
        assert tja.part.manufacturer_norm == "unknown"
        assert tja.part.manufacturer_display == ""
        assert tja.offers[0].pcba_tier == PcbaTier.PREFERRED
        assert tja.raw_payload is not None
        assert tja.raw_payload["datasheet_needs_jlc_headers"] is False

        # Fixture row C15525 (CL05A106MQ5NUNC): Basic MLCC, JLCPCB API datasheet flagged
        mlcc_basic = cat.get_by_lcsc("C15525")
        assert mlcc_basic is not None
        assert mlcc_basic.offers[0].pcba_tier == PcbaTier.BASIC
        assert mlcc_basic.offers[0].price_breaks[0] == PriceBreak(
            qty=1, unit_price=Decimal("0.0258"), currency="USD"
        )
        assert mlcc_basic.raw_payload is not None
        assert mlcc_basic.raw_payload["datasheet_needs_jlc_headers"] is True
        assert mlcc_basic.raw_payload["attrition"]["lossNumber"] == 10

        # Capacitor parametric search + dimensions
        caps_10v = cat.search(
            category="capacitors",
            constraints=["capacitance_f == 10uF", "voltage_rating_v >= 10V", "dielectric == X5R"],
            package_code="0402",
        )
        cap_skus = {c.offers[0].distributor_sku for c in caps_10v}
        assert "C7472949" in cap_skus
        assert "C999003" in cap_skus
        assert "C15525" not in cap_skus  # 6.3V only
        murata_cap = next(c for c in caps_10v if c.offers[0].distributor_sku == "C999003")
        assert murata_cap.part.max_height_m == pytest.approx(0.00055)
        assert murata_cap.part.length_m == pytest.approx(0.001)
        assert murata_cap.part.width_m == pytest.approx(0.0005)
        assert murata_cap.part.base_electrical_key == "murata:GRM155R61A106ME44"

        # Resistor search + fractional 1/16W + parenthetical vendor canonicalization
        res_basic = cat.search(
            category="resistors",
            constraints=["resistance_ohm == 10kOhm", "tolerance_pct <= 1%"],
            pcba_tier=PcbaTier.BASIC,
        )
        assert len(res_basic) == 2
        assert all(c.part.manufacturer_norm == "uniroyal" for c in res_basic)
        assert all(c.offers[0].pcba_tier == PcbaTier.BASIC for c in res_basic)

        # MOSFET rds_on_ohm ALWAYS tagged with vgs_v condition; 1.8V query must NOT false-match!
        irlml = cat.get_by_lcsc("C2588")
        assert irlml is not None
        rds_claims = [cl for cl in irlml.claims if cl.attr_key == "rds_on_ohm"]
        assert len(rds_claims) == 1
        assert rds_claims[0].source_tier == SourceTier.DISTRIBUTOR_API
        assert rds_claims[0].conditions_json == {"vgs_v": 4.5}
        assert rds_claims[0].value_json["value"] == pytest.approx(0.25)

        mos_4v5 = cat.search(
            category="mosfets",
            constraints=["channel_type == N", "rds_on_ohm@vgs=4.5V <= 300mOhm"],
        )
        assert [c.offers[0].distributor_sku for c in mos_4v5] == ["C2588"]

        mos_1v8 = cat.search(
            category="mosfets",
            constraints=["channel_type == N", "rds_on_ohm@vgs=1.8V <= 300mOhm"],
        )
        assert mos_1v8 == []  # No 1.8V rated RDS(on) in catalog -> never false match 4.5V/10V!

        # SiC MOSFET & Triode/MOS Tube/Transistor normalized into si_mosfets
        sic_hits = cat.search(category="mosfets", constraints=["vds_max_v >= 600V"])
        assert [c.offers[0].distributor_sku for c in sic_hits] == ["C999005"]
        assert sic_hits[0].part.manufacturer_norm == "rohm"
        ao3400 = cat.lookup_by_mpn("AO3400A")
        assert len(ao3400) == 1
        assert ao3400[0].offers[0].pcba_tier == PcbaTier.PREFERRED

        # Inductor search
        ind_hits = cat.search(
            category="inductors",
            constraints=["inductance_h == 4.7uH", "saturation_current_a >= 2A", "shielded == true"],
            basic_or_preferred_only=True,
        )
        assert [c.offers[0].distributor_sku for c in ind_hits] == ["C999007"]

        # Diode / TVS search
        tvs_hits = cat.search(
            category="diodes_tvs",
            constraints=["vrwm_v >= 5V", "cj_f <= 1pF", "esd_kv >= 15"],
        )
        assert [c.offers[0].distributor_sku for c in tvs_hits] == ["C999008"]

        # Power IC search + TI reel suffix key
        pwr_hits = cat.search(
            category="power_ics",
            constraints=["topology == buck", "iout_max_a >= 500mA", "iq_a <= 1uA"],
        )
        assert [c.offers[0].distributor_sku for c in pwr_hits] == ["C999009"]
        assert pwr_hits[0].part.base_electrical_key == "texas_instruments:TPS62840YBG"

        # ProviderAdapter thin wrapper checks (zero API calls)
        adapter = JlcpcbProviderAdapter(cat)
        assert isinstance(adapter, ProviderAdapter)
        assert adapter.provider_name == JLCPCB_PROVIDER
        sr = adapter.search(SearchRequest(query="CL05A106MQ5NUNC", limit=5))
        assert sr.total_count == 1
        pd = adapter.get_part("C15525", raw=True)
        assert pd.part.mpn_norm == "CL05A106MQ5NUNC"
        assert pd.raw_payload is not None
        ps = adapter.get_pricing_stock(["C15525", "C999999999"])
        assert len(ps.offers) == 1
        assert ps.missing_skus == ["C999999999"]
        assert adapter.rate_limit_status().remaining_day is None
        with pytest.raises(PartNotFoundError):
            adapter.get_part("DOES-NOT-EXIST-MPN")


def test_http_etag_304_not_modified_skips_rebuild(tmp_path: Path) -> None:
    src_db = _build_cdfer_db(tmp_path / "upstream.sqlite3", _load_fixture_rows())
    payload_bytes = src_db.read_bytes()
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"cdfer-v2-etag-1"':
            return httpx.Response(304, headers={"ETag": '"cdfer-v2-etag-1"'})
        return httpx.Response(
            200,
            content=payload_bytes,
            headers={
                "ETag": '"cdfer-v2-etag-1"',
                "Last-Modified": "Sun, 20 Dec 2026 05:55:53 GMT",
            },
        )

    transport = httpx.MockTransport(handler)
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    syncer = JlcpcbCatalogSyncer(
        catalog_path=catalog_path,
        source_url=CDFER_DEFAULT_URL,
        transport=transport,
    )

    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    first = syncer.sync_catalog(now=t0)
    assert first.not_modified is False
    assert first.etag == '"cdfer-v2-etag-1"'
    assert first.total_rows == 10
    inode_before = catalog_path.stat().st_ino
    mtime_before = catalog_path.stat().st_mtime_ns

    second = syncer.sync_catalog(now=t0 + timedelta(hours=2))
    assert second.not_modified is True
    assert second.etag == '"cdfer-v2-etag-1"'
    assert second.total_rows == 10
    assert seen_headers[1].get("if-none-match") == '"cdfer-v2-etag-1"'
    assert catalog_path.stat().st_ino == inode_before
    assert catalog_path.stat().st_mtime_ns == mtime_before


def test_schema_drift_and_corrupt_download_preserve_last_good_db(tmp_path: Path) -> None:
    good_src = _build_cdfer_db(tmp_path / "good.sqlite3", _load_fixture_rows())
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    syncer = JlcpcbCatalogSyncer(catalog_path=catalog_path)
    syncer.sync_catalog(source_file=good_src)

    bytes_before = catalog_path.read_bytes()
    inode_before = catalog_path.stat().st_ino

    # 1. Schema version drift (source-db-v3)
    drift_src = _build_cdfer_db(
        tmp_path / "drift.sqlite3",
        _load_fixture_rows(),
        meta_format="source-db-v3",
    )
    with pytest.raises(CatalogSyncError, match="schema drift"):
        syncer.sync_catalog(source_file=drift_src)

    # 2. Corrupt non-SQLite payload over HTTP
    corrupt_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=b"<html>not a sqlite file</html>")
    )
    with pytest.raises(CatalogSyncError):
        syncer.sync_catalog(transport=corrupt_transport)

    # 3. Missing required columns in upstream table
    bad_cols_db = tmp_path / "bad_cols.sqlite3"
    conn = sqlite3.connect(str(bad_cols_db))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('format', 'source-db-v2')")
    conn.execute("CREATE TABLE jlc_components (lcsc INTEGER PRIMARY KEY, mfr TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(CatalogSyncError, match="missing columns"):
        syncer.sync_catalog(source_file=bad_cols_db)

    # Last-good DB is byte-for-byte & inode-identical, and no temp files linger.
    assert catalog_path.stat().st_ino == inode_before
    assert catalog_path.read_bytes() == bytes_before
    leftover_tmps = list(catalog_path.parent.glob("*.tmp"))
    assert leftover_tmps == []


def test_stale_mirror_warning_after_seven_days(tmp_path: Path) -> None:
    src_db = _build_cdfer_db(tmp_path / "cdfer.sqlite3", _load_fixture_rows())
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    synced_at = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    JlcpcbCatalogSyncer(catalog_path=catalog_path).sync_catalog(
        source_file=src_db,
        now=synced_at,
    )

    with JlcpcbCatalog(catalog_path) as cat:
        fresh = cat.status(now=synced_at + timedelta(days=STALE_CATALOG_DAYS - 1))
        assert fresh.exists is True
        assert fresh.is_stale is False
        assert WARN_STALE_CATALOG_MIRROR not in fresh.warnings

        stale = cat.status(now=synced_at + timedelta(days=STALE_CATALOG_DAYS, seconds=60))
        assert stale.exists is True
        assert stale.is_stale is True
        assert stale.age_days is not None and stale.age_days > STALE_CATALOG_DAYS
        assert WARN_STALE_CATALOG_MIRROR in stale.warnings


def test_cli_catalog_status_readonly_and_sync_envelopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf-home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    runner = CliRunner()
    cli_app = _make_cli_app()

    # Read-only status MUST NOT create epf_home, catalogs/, or jlcpcb.sqlite!
    res_missing = runner.invoke(cli_app, ["catalog", "status", "--json"])
    assert res_missing.exit_code == int(ExitCode.OK)
    env_missing = json.loads(res_missing.stdout)
    assert env_missing["ok"] is True
    assert env_missing["data"]["exists"] is False
    assert not epf_home.exists()

    # Unsupported provider -> exit code 2
    res_bad_prov = runner.invoke(cli_app, ["catalog", "sync", "--provider", "bogus", "--json"])
    assert res_bad_prov.exit_code == int(ExitCode.USAGE_ERROR)
    assert json.loads(res_bad_prov.stdout)["ok"] is False

    # Valid offline sync via --source-file
    src_db = _build_cdfer_db(tmp_path / "cdfer.sqlite3", _load_fixture_rows())
    res_sync = runner.invoke(
        cli_app,
        ["catalog", "sync", "--provider", "jlcpcb", "--source-file", str(src_db), "--json"],
    )
    assert res_sync.exit_code == int(ExitCode.OK)
    env_sync = json.loads(res_sync.stdout)
    assert env_sync["ok"] is True
    assert env_sync["data"]["total_rows"] == 10
    catalog_file = epf_home / "catalogs" / "jlcpcb.sqlite"
    assert catalog_file.is_file()
    good_bytes = catalog_file.read_bytes()

    # Schema drift sync -> exit code 5 and last-good DB preserved
    drift_db = _build_cdfer_db(
        tmp_path / "drift.sqlite3",
        _load_fixture_rows(),
        meta_format="source-db-v99",
    )
    res_drift = runner.invoke(
        cli_app,
        ["catalog", "sync", "--provider", "jlcpcb", "--source-file", str(drift_db), "--json"],
    )
    assert res_drift.exit_code == int(ExitCode.UPSTREAM_ERROR)
    env_drift = json.loads(res_drift.stdout)
    assert env_drift["ok"] is False
    assert "schema drift" in env_drift["data"]["error"]
    assert catalog_file.read_bytes() == good_bytes

    # Status after sync reports exists=true and row counts
    res_status = runner.invoke(cli_app, ["catalog", "status", "--json"])
    assert res_status.exit_code == int(ExitCode.OK)
    env_status = json.loads(res_status.stdout)
    assert env_status["ok"] is True
    assert env_status["data"]["exists"] is True
    assert env_status["data"]["total_rows"] == 10


def test_fu015_parse_rdson_two_clause_conditions() -> None:
    rds, vgs = _parse_rdson("25mΩ @ 6A, 4.5V")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    rds, vgs = _parse_rdson("25mΩ @ 4.5V, 6A")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    rds, vgs = _parse_rdson("25mΩ @ 4.5V")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    rds, vgs = _parse_rdson("25mΩ")
    assert rds == pytest.approx(0.025)
    assert vgs is None

    # Never misparse current as voltage
    rds, vgs = _parse_rdson("25mΩ @ 6A")
    assert rds == pytest.approx(0.025)
    assert vgs is None

    # Explicit key labels: skip Vds=, capture Vgs=
    rds, vgs = _parse_rdson("25mΩ @ Id=6A, Vgs=4.5V")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    rds, vgs = _parse_rdson("25mΩ @ Vds=20V, Vgs=4.5V")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    # mV condition scaling
    rds, vgs = _parse_rdson("25mΩ @ 600mA, 4500mV")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)

    # Space-separated two-clause condition
    rds, vgs = _parse_rdson("25mΩ @ 6A 4.5V")
    assert rds == pytest.approx(0.025)
    assert vgs == pytest.approx(4.5)


def test_fu015_jlcpcb_adapter_search_offset_category_id_and_param_filters(
    tmp_path: Path,
) -> None:
    rows = [
        _make_row(
            lcsc=200001,
            mfr="MOS-A",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=5000,
            attributes={"Type": "N-Channel", "RDS(on)": "25mΩ @ 6A, 4.5V"},
        ),
        _make_row(
            lcsc=200002,
            mfr="MOS-B",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=4000,
            attributes={"Type": "N-Channel", "RDS(on)": "30mΩ @ 4.5V, 5A"},
        ),
        _make_row(
            lcsc=200003,
            mfr="MOS-C",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=3000,
            attributes={"Type": "N-Channel", "RDS(on)": "40mΩ @ 6A"},
        ),
    ]
    src_db = _build_cdfer_db(tmp_path / "cdfer.sqlite3", rows)
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    JlcpcbCatalogSyncer(catalog_path=catalog_path).sync_catalog(source_file=src_db)

    with JlcpcbCatalog(catalog_path) as cat:
        # Verify two-clause Rds(on) Vgs values survived sync into si_mosfets
        m_a = cat.search(category="mosfets_bjts", constraints=["rds_on_ohm@vgs=4.5 <= 0.026"])
        assert [c.part.mpn_norm for c in m_a] == ["MOS-A"]
        m_b = cat.search(category="mosfets_bjts", constraints=["rds_on_ohm@vgs=4.5 <= 0.035"])
        assert [c.part.mpn_norm for c in m_b] == ["MOS-A", "MOS-B"]
        # SI family pagination via offset
        m_b_p2 = cat.search(
            category="mosfets_bjts",
            constraints=["rds_on_ohm@vgs=4.5 <= 0.035"],
            limit=1,
            offset=1,
        )
        assert [c.part.mpn_norm for c in m_b_p2] == ["MOS-B"]

        adapter = JlcpcbProviderAdapter(cat)
        # Base search pagination via offset (no query)
        page1 = adapter.search(SearchRequest(category="mosfets_bjts", limit=1, offset=0))
        page2 = adapter.search(SearchRequest(category="mosfets_bjts", limit=1, offset=1))
        page3 = adapter.search(SearchRequest(category="mosfets_bjts", limit=1, offset=2))
        assert [c.part.mpn_norm for c in page1.candidates] == ["MOS-A"]
        assert [c.part.mpn_norm for c in page2.candidates] == ["MOS-B"]
        assert [c.part.mpn_norm for c in page3.candidates] == ["MOS-C"]

        # Query (prefix + FTS) pagination via offset
        q_p1 = adapter.search(SearchRequest(query="MOS", limit=1, offset=0))
        q_p2 = adapter.search(SearchRequest(query="MOS", limit=1, offset=1))
        assert len(q_p1.candidates) == 1
        assert len(q_p2.candidates) == 1
        assert q_p1.candidates[0].part.mpn_norm != q_p2.candidates[0].part.mpn_norm

        # Cursor fallback works as offset when numeric
        q_cur = adapter.search(SearchRequest(category="mosfets_bjts", limit=1, cursor="2"))
        assert [c.part.mpn_norm for c in q_cur.candidates] == ["MOS-C"]

        # Unsupported numeric category_id (without string category) fails closed with warning
        bad_cat = adapter.search(SearchRequest(category_id=278))
        assert bad_cat.candidates == []
        assert bad_cat.total_count == 0
        assert any("UNSUPPORTED_CATEGORY_ID" in w for w in bad_cat.warnings)

        # String category alongside category_id still honors string category
        both_cat = adapter.search(SearchRequest(category="mosfets_bjts", category_id=278, limit=5))
        assert len(both_cat.candidates) == 3

        # Unsupported opaque parameter_filters fails closed with warning (never drops filter)
        bad_pf = adapter.search(
            SearchRequest(
                category="mosfets_bjts",
                parameter_filters=[ParameterFilter(parameter_id=2087, filter_values=["25mOhm"])],
            )
        )
        assert bad_pf.candidates == []
        assert bad_pf.total_count == 0
        assert bad_pf.applied_filters == []
        assert any("UNSUPPORTED_PARAMETER_FILTERS" in w for w in bad_pf.warnings)


def test_fu028_rdson_variants_tiebreak_cursor_and_overflow_guards(tmp_path: Path) -> None:
    # 1. mOHMS, V_GS, and P-channel magnitude convention
    rds1, vgs1 = _parse_rdson("25mOHMS@10V")
    assert rds1 == pytest.approx(0.025)
    assert vgs1 == pytest.approx(10.0)
    rds2, vgs2 = _parse_rdson("25mΩ @ V_GS=10V")
    assert rds2 == pytest.approx(0.025)
    assert vgs2 == pytest.approx(10.0)
    rds3, vgs3 = _parse_rdson("4.5mΩ@-10V")
    assert rds3 == pytest.approx(0.0045)
    assert vgs3 == pytest.approx(10.0)

    # 2. P-channel negative Vgs window, deterministic lcsc_code tie-breaker,
    #    strict ASCII isdecimal() cursor validation, and int64 overflow clamping
    rows = [
        _make_row(
            lcsc=300003,
            mfr="TIE-C",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=1000,
            price="1-10:0.10",
            attributes={"Type": "P-Channel", "RDS(on)": "20mOHMS @ V_GS=-10V"},
        ),
        _make_row(
            lcsc=300001,
            mfr="TIE-A",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=1000,
            price="1-10:0.10",
            attributes={"Type": "P-Channel", "RDS(on)": "20mOHMS @ -10V"},
        ),
        _make_row(
            lcsc=300002,
            mfr="TIE-B",
            category="MOSFETs",
            subcategory="MOSFETs",
            package="SOT-23",
            stock=1000,
            price="1-10:0.10",
            attributes={"Type": "P-Channel", "RDS(on)": "20mOhm @ V_GS=10V"},
        ),
    ]
    src_db = _build_cdfer_db(tmp_path / "cdfer.sqlite3", rows)
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    JlcpcbCatalogSyncer(catalog_path=catalog_path).sync_catalog(source_file=src_db)

    with JlcpcbCatalog(catalog_path) as cat:
        neg_hits = cat.search(
            category="mosfets_bjts",
            constraints=["rds_on_ohm@vgs=-10 <= 0.025"],
            limit=10,
        )
        assert [c.offers[0].distributor_sku for c in neg_hits] == ["C300001", "C300002", "C300003"]

        # Tied pagination across limit=1 yields deterministic lcsc_code ASC order
        paged = [
            cat.search(category="mosfets_bjts", limit=1, offset=i)[0].offers[0].distributor_sku
            for i in range(3)
        ]
        assert paged == ["C300001", "C300002", "C300003"]

        # Huge offset returns [] cleanly without SQLite OverflowError
        assert cat.search(category="mosfets_bjts", limit=5, offset=10**20) == []
        assert cat.search(query="TIE", limit=5, offset=10**20) == []

        adapter = JlcpcbProviderAdapter(cat)
        for bad_cursor in ("²", "abc", "-1"):
            res = adapter.search(
                SearchRequest(category="mosfets_bjts", limit=1, offset=1, cursor=bad_cursor)
            )
            assert [c.offers[0].distributor_sku for c in res.candidates] == ["C300002"]
            assert any("INVALID_CURSOR" in w for w in res.warnings)

        huge = adapter.search(SearchRequest(category="mosfets_bjts", limit=5, cursor=str(10**20)))
        assert huge.candidates == []
