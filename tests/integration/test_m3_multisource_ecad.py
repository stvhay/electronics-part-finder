"""End-to-end integration tests for M3: JLCPCB, Mouser, Dedup, Funnel, FU-005/FU-009 & ECAD."""

from __future__ import annotations

import json
import socket
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import orjson
import pytest
from typer.testing import CliRunner

from epf.cli.main import app
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    ExitCode,
    LifecycleStatus,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.silicon_truth import (
    EcadError,
    PinMap,
    PinRecord,
    fetch_datasheet,
    upsert_pinmap,
    validate_easyeda_id,
)
from epf.silicon_truth.pinmap_models import PinDirection
from epf.sourcing import (
    DIGIKEY_PROVIDER,
    JLCPCB_DATASHEET_HEADERS,
    CatalogSyncError,
    DigiKeyAdapter,
    JlcpcbCatalog,
    JlcpcbCatalogSyncer,
    MouserAdapter,
    PartCandidate,
    RateLimitBudgeter,
    SearchRequest,
    deduplicate_candidates,
    get_part_with_fallback,
    infer_mouser_category,
    lookup_mpn_aliases,
    normalize_mouser_lifecycle,
    parse_constraint,
    parse_mouser_price,
    requires_jlcpcb_datasheet_headers,
    search_parts,
)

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


def _write_cdfer_db(path: Path, rows: list[dict[str, Any]]) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(_CDFER_DDL)
    conn.execute("INSERT INTO meta VALUES ('format', 'source-db-v2')")
    for r in rows:
        base: dict[str, Any] = {
            "lcsc": 100001,
            "fetched_at": int(datetime(2026, 12, 1, tzinfo=UTC).timestamp()),
            "present": 1,
            "sync_seen": 1,
            "category": "Capacitors",
            "subcategory": "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            "mfr": "CL05A106MQ5NUNC",
            "package": "0402",
            "joints": 2,
            "manufacturer": "Samsung Electro-Mechanics",
            "library_type": "base",
            "preferred": 0,
            "last_on_stock": int(datetime(2026, 12, 1, tzinfo=UTC).timestamp()),
            "description": "10uF 6.3V X5R 0402 MLCC",
            "datasheet": "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/42",
            "stock": 50000,
            "price": "1-99:0.0041,100-:0.0032",
            "attributes": json.dumps({"Capacitance": "10uF", "Voltage Rated": "6.3V"}),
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


def test_offline_jlcpcb_search_pcba_basic_and_auto_zero_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    epf_home = _setup_env(monkeypatch, tmp_path)
    src = _write_cdfer_db(
        tmp_path / "cdfer.sqlite",
        [
            {
                "lcsc": 1525,
                "mfr": "CL05B104KO5NNNC",
                "description": "100nF 16V X7R 0402 MLCC",
                "library_type": "base",
                "basic": 1,
                "attributes": {"Capacitance": "100nF", "Voltage Rated": "16V"},
            },
            {
                "lcsc": 99001,
                "mfr": "CL05B104KO5EXT",
                "description": "100nF 16V X7R 0402 MLCC extended",
                "library_type": "expand",
                "basic": 0,
                "preferred": 0,
                "attributes": {"Capacitance": "100nF", "Voltage Rated": "16V"},
            },
            {
                "lcsc": 55002,
                "category": "Capacitors",
                "subcategory": "Aluminum Electrolytic Capacitors - SMD",
                "mfr": "EEE1CA100SR",
                "package": "SMD-D4xL5.4mm",
                "manufacturer": "Panasonic",
                "library_type": "expand",
                "basic": 0,
                "description": "10uF 16V Aluminum Electrolytic Capacitor",
                "attributes": {"Capacitance": "10uF", "Voltage Rated": "16V"},
            },
            {
                "lcsc": 55003,
                "category": "Transistors",
                "subcategory": "Bipolar Transistors - BJT",
                "mfr": "MMBT3904",
                "package": "SOT-23",
                "manufacturer": "Changjiang",
                "library_type": "base",
                "basic": 1,
                "description": "40V 200mA NPN BJT transistor",
                "attributes": {},
            },
            {
                "lcsc": 55004,
                "category": "Diodes",
                "subcategory": "TVS Diodes / ESD Suppressors",
                "mfr": "PESD5V0U1BA",
                "package": "SOD-323",
                "manufacturer": "Nexperia",
                "library_type": "expand",
                "basic": 0,
                "description": "ESD protection diode 5V bidirectional",
                "attributes": {"Reverse Stand-Off Voltage (Vrwm)": "5V"},
            },
        ],
    )

    # Sync via wired CLI `epf catalog sync`.
    sync_res = runner.invoke(app, ["catalog", "sync", "--source-file", str(src), "--json"])
    assert sync_res.exit_code == int(ExitCode.OK), sync_res.output
    assert orjson.loads(sync_res.output)["data"]["total_rows"] == 5

    # Block all outbound sockets during offline searches.
    def _deny_net(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Outbound network call attempted during offline JLCPCB search")

    monkeypatch.setattr(socket.socket, "connect", _deny_net)
    monkeypatch.setattr(socket, "getaddrinfo", _deny_net)

    t0 = time.perf_counter()
    res = runner.invoke(
        app,
        [
            "search",
            "--category",
            "capacitors",
            "--where",
            "capacitance_f >= 100nF",
            "--source",
            "jlcpcb",
            "--pcba-basic",
            "--json",
        ],
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res.exit_code == int(ExitCode.OK), res.output
    payload = orjson.loads(res.output)
    mpns = [r["mpn"] for r in payload["data"]["results"]]
    assert mpns == ["CL05B104KO5NNNC"]
    assert payload["meta"]["cache_hit"] is True
    assert elapsed_ms < 500.0

    # Direct <50 ms query check + P2 category recall (electrolytic + BJT) + P3 fixes.
    catalog_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    cat = JlcpcbCatalog(catalog_path)
    tq = time.perf_counter()
    cap_all = cat.search("", category="capacitors", limit=20)
    assert (time.perf_counter() - tq) * 1000.0 < 50.0
    assert {c.part.mpn_norm for c in cap_all} == {
        "CL05B104KO5NNNC",
        "CL05B104KO5EXT",
        "EEE1CA100SR",
    }
    bjt_hits = cat.search("", category="transistors", limit=20)
    assert {c.part.mpn_norm for c in bjt_hits} == {"MMBT3904"}
    assert cat.search("\x00", limit=5) == []

    # P3: "ESD protection diode 5V" must NOT invent esd_kv = 0.005!
    esd = cat.get_by_lcsc("C55004")
    assert esd is not None
    assert all(c.attr_key not in ("esd_kv", "esd_air_kv") for c in esd.claims)

    # P3: HTTP 304 with no existing catalog raises CatalogSyncError cleanly.
    def _handler_304(req: httpx.Request) -> httpx.Response:
        return httpx.Response(304)

    with pytest.raises(CatalogSyncError, match="304"):
        JlcpcbCatalogSyncer(transport=httpx.MockTransport(_handler_304)).sync_catalog(
            catalog_path=tmp_path / "empty_dir" / "jlcpcb.sqlite",
            source_url="https://example.invalid/jlcpcb.sqlite3",
        )


def test_cross_provider_dedup_and_unknown_mfr_safety(tmp_path: Path) -> None:
    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        p_dk = CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="texas_instruments:TPS62840YBG",
            category="power_ics",
            lifecycle_status=LifecycleStatus.ACTIVE,
        )
        db.upsert_part(p_dk)
        p_ms = CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="TI",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="texas_instruments:TPS62840YBG",
            description="750mA 60nA buck regulator",
        )
        p_jlc = CanonicalPart(
            manufacturer_norm="unknown",
            manufacturer_display="",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="unknown:TPS62840YBGR",
        )

        # Short MPN (<6 chars) must NOT merge unknown into known vendor.
        p_short_known = CanonicalPart(
            manufacturer_norm="yageo",
            manufacturer_display="Yageo",
            mpn_norm="R10K",
            mpn_display="R10K",
            base_electrical_key="yageo:R10K",
        )
        p_short_unk = CanonicalPart(
            manufacturer_norm="unknown",
            manufacturer_display="",
            mpn_norm="R10K",
            mpn_display="R10K",
            base_electrical_key="unknown:R10K",
        )

        # Ambiguous multi-vendor long MPN must NOT merge unknown into either vendor.
        p_amb_a = CanonicalPart(
            manufacturer_norm="analog_devices",
            manufacturer_display="ADI",
            mpn_norm="AMB123456",
            mpn_display="AMB123456",
            base_electrical_key="analog_devices:AMB123456",
        )
        p_amb_b = CanonicalPart(
            manufacturer_norm="maxim",
            manufacturer_display="Maxim",
            mpn_norm="AMB123456",
            mpn_display="AMB123456",
            base_electrical_key="maxim:AMB123456",
        )
        p_amb_unk = CanonicalPart(
            manufacturer_norm="unknown",
            manufacturer_display="",
            mpn_norm="AMB123456",
            mpn_display="AMB123456",
            base_electrical_key="unknown:AMB123456",
        )

        now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        c_dk = PartCandidate(
            part=p_dk,
            offers=[
                DistributorOffer(
                    provider="digikey",
                    distributor_sku="296-TPS62840YBGRCT-ND",
                    part_id=p_dk.part_id,
                    packaging_type=PackagingType.CT,
                    stock_qty=5000,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("2.15"))],
                    fetched_at=now,
                )
            ],
            claims=[
                SpecClaim(
                    subject_key=p_dk.base_electrical_key,
                    attr_key="i_out_max_a",
                    value_type=ValueType.SCALAR,
                    value_json={"value": 0.75, "unit": "A"},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=SourceRef(provider="digikey", fetched_at=now),
                    extractor_id="digikey-v4",
                )
            ],
        )
        c_ms = PartCandidate(
            part=p_ms,
            offers=[
                DistributorOffer(
                    provider="mouser",
                    distributor_sku="595-TPS62840YBGR",
                    part_id=p_ms.part_id,
                    packaging_type=PackagingType.TR,
                    stock_qty=3000,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("2.10"))],
                    fetched_at=now,
                )
            ],
            # Disagreeing claim must be preserved!
            claims=[
                SpecClaim(
                    subject_key=p_ms.base_electrical_key,
                    attr_key="i_out_max_a",
                    value_type=ValueType.SCALAR,
                    value_json={"value": 0.80, "unit": "A"},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=SourceRef(provider="mouser", fetched_at=now),
                    extractor_id="mouser-v1",
                )
            ],
        )
        c_jlc = PartCandidate(
            part=p_jlc,
            offers=[
                DistributorOffer(
                    provider="lcsc",
                    distributor_sku="C2099999",
                    part_id=p_jlc.part_id,
                    pcba_tier=PcbaTier.EXTENDED,
                    stock_qty=1200,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("1.95"))],
                    fetched_at=now - timedelta(days=2),
                )
            ],
        )

        merged = deduplicate_candidates(
            [
                c_dk,
                c_ms,
                c_jlc,
                PartCandidate(part=p_short_known),
                PartCandidate(part=p_short_unk),
                PartCandidate(part=p_amb_a),
                PartCandidate(part=p_amb_b),
                PartCandidate(part=p_amb_unk),
            ],
            db=db,
            record_aliases=True,
        )
        assert len(merged) == 6  # 1 TPS + 2 short + 3 ambiguous

        tps = merged[0]
        assert {o.provider for o in tps.offers} == {"digikey", "mouser", "lcsc"}
        assert tps.part.description == "750mA 60nA buck regulator"
        assert len(tps.claims) == 2  # conflicting claims retained

        aliases = lookup_mpn_aliases(db, "unknown", "TPS62840YBGR")
        assert len(aliases) == 1
        assert aliases[0].canonical_base_electrical_key == "texas_instruments:TPS62840YBG"
        assert aliases[0].reason == "unknown_manufacturer_exact_mpn"

        # verify-m3-glue P3-1: auto-recorded alias must NOT bypass multi-vendor guard
        # once a second known manufacturer appears for the same MPN.
        p_second_vendor = CanonicalPart(
            manufacturer_norm="analog_devices",
            manufacturer_display="Analog Devices",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="analog_devices:TPS62840YBGR",
        )
        rechecked = deduplicate_candidates(
            [c_dk, PartCandidate(part=p_second_vendor), c_jlc],
            db=db,
        )
        assert len(rechecked) == 3
        assert {c.part.manufacturer_norm for c in rechecked} == {
            "texas_instruments",
            "analog_devices",
            "unknown",
        }

        # verify-m3-glue P3-2: read-only pre-Migration-v3 DB without mpn_aliases must not raise.
        legacy_db_path = tmp_path / "legacy_pre_v3.sqlite"
        legacy_conn = sqlite3.connect(str(legacy_db_path))
        legacy_conn.execute("CREATE TABLE parts (part_id TEXT PRIMARY KEY)")
        legacy_conn.commit()
        legacy_conn.close()
        with Database(legacy_db_path, read_only=True) as legacy_db:
            assert lookup_mpn_aliases(legacy_db, "unknown", "TPS62840YBGR") == []
            legacy_merged = deduplicate_candidates([c_dk, c_jlc], db=legacy_db, record_aliases=True)
            assert len(legacy_merged) == 1


def test_429_degrades_from_digikey_to_mouser_and_jlcpcb(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    src = _write_cdfer_db(
        tmp_path / "cdfer.sqlite",
        [
            {
                "lcsc": 30001,
                "mfr": "TPS62840YBGR",
                "manufacturer": "Texas Instruments",
                "category": "Power Management (PMIC)",
                "subcategory": "DC-DC Converters",
                "package": "DSBGA-6",
                "library_type": "base",
                "basic": 1,
                "description": "60nA Buck Regulator 750mA",
                "attributes": {"Output Current": "750mA"},
            }
        ],
    )
    jlc_db = tmp_path / "catalogs" / "jlcpcb.sqlite"
    JlcpcbCatalogSyncer().sync_catalog(catalog_path=jlc_db, source_file=src, now=now)
    jlc_cat = JlcpcbCatalog(jlc_db)

    def _dk_429(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 600})
        return httpx.Response(
            429,
            json={"detail": "quota"},
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "0"},
        )

    def _mouser_ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Errors": [],
                "SearchResults": {
                    "NumberOfResult": 1,
                    "Parts": [
                        {
                            "MouserPartNumber": "595-TPS62840YBGR",
                            "ManufacturerPartNumber": "TPS62840YBGR",
                            "Manufacturer": "Texas Instruments",
                            "Category": "Switching Voltage Regulators",
                            "Description": "60nA Buck with integrated MOSFETs",
                            "Availability": "2,500 In Stock",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$2.05", "Currency": "USD"}],
                        }
                    ],
                },
            },
        )

    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        budgeter = RateLimitBudgeter(db, clock=lambda: now)
        with (
            DigiKeyAdapter(
                db,
                budgeter=budgeter,
                client_id="id",
                client_secret="sec",
                transport=httpx.MockTransport(_dk_429),
                clock=lambda: now,
            ) as dk,
            MouserAdapter(
                db,
                budgeter=budgeter,
                api_key="SYNTHETIC_KEY_M3",
                transport=httpx.MockTransport(_mouser_ok),
                clock=lambda: now,
            ) as mouser,
        ):
            res = search_parts(
                db,
                providers=[dk, mouser],
                jlcpcb_catalog=jlc_cat,
                query="TPS62840",
                source="digikey",
                clock=lambda: now,
            )
            assert res.degraded is True
            assert "RATE_LIMIT_EXHAUSTED" in res.warnings
            assert len(res.candidates) == 1
            assert {o.provider for o in res.candidates[0].offers} == {"mouser", "lcsc"}

            # Lookup fallback via get_part_with_fallback
            lu = get_part_with_fallback(
                db,
                "TPS62840YBGR",
                providers=[dk, mouser],
                jlcpcb_catalog=jlc_cat,
                source="digikey",
                clock=lambda: now,
            )
            assert lu.degraded is True
            assert {o.provider for o in lu.offers} == {"mouser", "lcsc"}


def test_fu009_digikey_where_pushdown_preserves_unicode_mu(tmp_path: Path) -> None:
    captured_bodies: list[dict[str, Any]] = []

    def _dk_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 600})
        body = orjson.loads(req.content)
        captured_bodies.append(body)
        kw = str(body.get("Keywords") or "")
        # Unfiltered category query returns the full vocabulary; narrowed keyword returns subset.
        values = (
            [{"ValueId": "10µF", "ValueName": "10 µF", "ProductCount": 5}]
            if kw == "GRM188"
            else [
                {"ValueId": "10µF", "ValueName": "10 µF", "ProductCount": 120},
                {"ValueId": "22µF", "ValueName": "22 µF", "ProductCount": 80},
                {"ValueId": "1µF", "ValueName": "1 µF", "ProductCount": 200},
            ]
        )
        return httpx.Response(
            200,
            json={
                "ProductsCount": 0,
                "Products": [],
                "FilterOptions": {
                    "ParametricFilters": [
                        {
                            "ParameterId": 2049,
                            "ParameterName": "Capacitance",
                            "FilterValues": values,
                        }
                    ]
                },
            },
        )

    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        with DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(_dk_handler),
        ) as dk:
            # Unfiltered category search populates cached filter_options:60.
            dk.search(SearchRequest(query="", category="capacitors", limit=5))
            # Narrowed keyword search must NOT overwrite cached filter_options:60.
            dk.search(SearchRequest(query="GRM188", category="capacitors", limit=5))

            filters = dk.build_parameter_filters(
                "capacitors",
                [parse_constraint("capacitance_f >= 10uF")],
            )
            assert len(filters) == 1
            assert filters[0].parameter_id == 2049
            assert filters[0].filter_values == ["10µF", "22µF"]

            search_parts(
                db,
                provider=dk,
                query="X5R",
                category="capacitors",
                where=["capacitance_f >= 10uF"],
                source="digikey",
            )
            pf_req = captured_bodies[-1]["FilterOptionsRequest"]["ParameterFilterRequest"]
            assert pf_req["ParameterFilters"][0]["FilterValues"] == [
                {"Id": "10µF"},
                {"Id": "22µF"},
            ]
            assert pf_req["CategoryFilter"]["Id"] == "60"
            assert DIGIKEY_PROVIDER == "digikey"


def test_fu005_fetch_datasheet_jlcpcb_headers_and_lookalike_guard(tmp_path: Path) -> None:
    seen_headers: dict[str, dict[str, str]] = {}

    def _pdf_handler(req: httpx.Request) -> httpx.Response:
        seen_headers[str(req.url)] = {k.lower(): v for k, v in req.headers.items()}
        return httpx.Response(200, content=b"%PDF-1.4\n%test\n%%EOF\n")

    jlc_url = "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/999"
    evil_url = "https://notjlcpcb.com/api/file/downloadByFileSystemAccessId/999"
    assert requires_jlcpcb_datasheet_headers(jlc_url) is True
    assert requires_jlcpcb_datasheet_headers(evil_url) is False

    blobs = BlobStore(tmp_path / "blobs")
    with httpx.Client(transport=httpx.MockTransport(_pdf_handler)) as client:
        fetch_datasheet(jlc_url, blobs, client=client)
        fetch_datasheet(evil_url, blobs, client=client)

    assert seen_headers[jlc_url]["referer"] == JLCPCB_DATASHEET_HEADERS["Referer"]
    assert "referer" not in seen_headers[evil_url]


def test_wired_ecad_cli_parity_mismatch_nda_and_ascii_easyeda(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    epf_home = _setup_env(monkeypatch, tmp_path)
    proj = tmp_path / "hw_repo"
    proj.mkdir()

    # ASCII-only EasyEDA check (verify-m3-ecad P3-1).
    assert validate_easyeda_id("c123456") == "C123456"
    with pytest.raises(EcadError):
        validate_easyeda_id("C\u0661\u0662\u0663")

    # Seed PinMap with 2 pins in project overlay NDA DB.
    with Database(proj / ".epf" / "local.sqlite") as pdb:
        pdb.migrate()
        pdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="NDA9000",
                mpn_display="NDA9000",
                base_electrical_key="acme:NDA9000",
                scope=Scope.PROJECT,
                is_custom_nda=True,
            )
        )
        upsert_pinmap(
            pdb,
            PinMap(
                scope=Scope.PROJECT,
                base_electrical_key="acme:NDA9000",
                package_code="SOT-23-2",
                pins=[
                    PinRecord(pin_number="1", pin_name="VDD", direction=PinDirection.POWER_IN),
                    PinRecord(pin_number="2", pin_name="GND", direction=PinDirection.PASSIVE),
                ],
            ),
        )

    sym_bad = tmp_path / "bad.kicad_sym"
    sym_bad.write_text(
        '(kicad_symbol_lib (version 20231120)\n'
        '  (symbol "NDA9000"\n'
        '    (property "Reference" "U")\n'
        '    (symbol "NDA9000_1_1"\n'
        '      (pin power_in line (at 0 0 0) (length 2.54) (name "VDD") (number "1"))\n'
        '      (pin passive line (at 0 -2.54 0) (length 2.54) (name "GND") (number "2"))\n'
        '      (pin output line (at 0 -5.08 0) (length 2.54) (name "EXTRA") (number "3"))\n'
        '    )\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    step_file = tmp_path / "part.step"
    step_file.write_bytes(b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")

    # Link without --scope defaults to project, leaving global EPF_HOME absent!
    link_res = runner.invoke(
        app,
        [
            "ecad",
            "link",
            "NDA9000",
            "--package",
            "SOT-23-2",
            "--symbol",
            str(sym_bad),
            "--step",
            str(step_file),
            "--easyeda",
            "C12345",
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert link_res.exit_code == int(ExitCode.OK), link_res.output
    assert not epf_home.exists()

    # Check detects SYMBOL_PIN_MISMATCH -> exit 3.
    chk_res = runner.invoke(
        app,
        [
            "ecad",
            "check",
            "NDA9000",
            "--package",
            "SOT-23-2",
            "--project-root",
            str(proj),
            "--json",
        ],
    )
    assert chk_res.exit_code == int(ExitCode.GATE_FAIL), chk_res.output
    chk_payload = orjson.loads(chk_res.output)
    assert any(f["code"] == "SYMBOL_PIN_MISMATCH" for f in chk_payload["data"]["findings"])

    # Missing ECAD exits 3 under --strict.
    miss_res = runner.invoke(
        app,
        ["ecad", "check", "NO_SUCH_PART", "--strict", "--project-root", str(proj), "--json"],
    )
    assert miss_res.exit_code == int(ExitCode.GATE_FAIL), miss_res.output
    assert not epf_home.exists()


def test_mouser_verifier_p2_p3_regressions(tmp_path: Path) -> None:
    # P3: price, lifecycle, and category inference.
    assert parse_mouser_price("-$1.00")[0] is None
    assert parse_mouser_price("1e5")[0] is None
    assert normalize_mouser_lifecycle("Inactive") == LifecycleStatus.UNKNOWN
    assert (
        infer_mouser_category("Switching Voltage Regulators", "Buck with integrated MOSFETs")
        == "power_ics"
    )
    assert infer_mouser_category("Safety fuse", "Thermal cutoff") is None

    # P2: exactly 30 calls allowed in the minute after rollover (not 31!).
    current = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)

    def _ok(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Errors": [], "SearchResults": {"Parts": []}})

    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        budgeter = RateLimitBudgeter(db, clock=lambda: current)
        with MouserAdapter(
            db,
            budgeter=budgeter,
            api_key="SYNTHETIC_KEY_ROLL",
            transport=httpx.MockTransport(_ok),
            clock=lambda: current,
        ) as mouser:
            # Minute 1: 30 calls succeed, 31st blocked.
            for i in range(30):
                current = datetime(2026, 12, 20, 12, 0, i, tzinfo=UTC)
                mouser.search(SearchRequest(query=f"q{i}", limit=1))
            assert mouser.rate_limit_status().remaining_minute == 0

            # Minute 2 (after 61s rollover): MUST allow exactly 30 calls, NOT 31!
            successes = 0
            for i in range(35):
                current = datetime(2026, 12, 20, 12, 1, 1, tzinfo=UTC) + timedelta(
                    milliseconds=i * 200
                )
                try:
                    mouser.search(SearchRequest(query=f"r{i}", limit=1))
                    successes += 1
                except Exception:
                    break
            assert successes == 30
            assert mouser.rate_limit_status().remaining_day == 940
