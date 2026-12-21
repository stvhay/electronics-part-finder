"""Integration tests for M6 CLI-vs-MCP parity (all 14 tools), budgets & NDA isolation."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import orjson
import pymupdf
import pytest
from typer.testing import CliRunner

from epf.bom.models import (
    BomDocument,
    BomLine,
    ConstraintsDocument,
    LineConstraintRule,
    save_bom_yaml,
    save_constraints_yaml,
)
from epf.cli.main import app as epf_app
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PriceBreak,
    QuotaEntry,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.mcp.budget import DEFAULT_MAX_PAYLOAD_BYTES, FORBIDDEN_RAW_KEYS
from epf.mcp.handlers import (
    handle_bom_evaluate,
    handle_datasheet_locate,
    handle_datasheet_slice,
    handle_openness_check,
    handle_part_alternates,
    handle_part_get,
    handle_parts_compare,
    handle_parts_search,
    handle_pinmap_get,
    handle_pinmap_put,
    handle_spec_conflicts,
    handle_spec_put,
    handle_symbol_verify,
    handle_system_status,
)
from epf.openness.models import OpennessOverride
from epf.openness.store import OpennessStore
from epf.silicon_truth.nda import add_custom_part
from epf.silicon_truth.pdf_indexer import index_datasheet
from epf.silicon_truth.pinmap_models import (
    OpenSymbolV1,
    PinDirection,
    PinMap,
    PinRecord,
    SymbolPin,
)
from epf.silicon_truth.pinmap_store import upsert_pinmap
from epf.sourcing.jlcpcb import JlcpcbCatalogSyncer
from epf.sourcing.quota import RateLimitBudgeter, next_utc_midnight

FIXED_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
runner = CliRunner()


def _strip_timing(env: dict[str, Any]) -> dict[str, Any]:
    out = {
        "ok": env["ok"],
        "data": env["data"],
        "warnings": env["warnings"],
        "meta": {k: v for k, v in env["meta"].items() if k != "timing_ms"},
    }
    return out


def _make_pdf_bytes(text: str) -> bytes:
    doc: Any = pymupdf.open()  # type: ignore[no-untyped-call]
    page = doc.new_page()
    page.insert_text((72, 72), text)
    pdf_bytes: bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _seed_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = tmp_path / "epf_home"
    cfg_path = tmp_path / "cfg" / "config.toml"
    proj_root = tmp_path / "proj"
    proj_root.mkdir(parents=True)
    cfg_path.parent.mkdir(parents=True)
    home.mkdir(parents=True)

    # Configure a secret command hook that leaves a marker file if ever invoked.
    marker_file = tmp_path / "secret_hook_called.txt"
    cfg_path.write_text(
        f'epf_home = "{home}"\n'
        f"[secrets.digikey_client_id]\n"
        f"command = \"sh -c 'echo hit >> {marker_file}; echo SYNTH_ID'\"\n"
        f"[secrets.digikey_client_secret]\n"
        f"command = \"sh -c 'echo hit >> {marker_file}; echo SYNTH_SECRET'\"\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_SECRET", raising=False)
    monkeypatch.chdir(proj_root)

    # 1. Global KB + Blobs + PDF + PinMap + Spec conflict + Quota
    global_db_path = home / "kb.sqlite"
    global_blobs = BlobStore(home / "blobs")
    pdf_bytes = _make_pdf_bytes(
        "Electrical Characteristics Table\n"
        "RDS(on) = 18 mohm at VGS = 1.8 V\n"
        "Drain-Source Voltage VDS max = 20 V\n"
        "Pin 1 VDDIO 1.8V supply Pin 2 GND ground\n"
    )
    doc_sha = global_blobs.put_bytes(pdf_bytes).sha256

    with Database(global_db_path) as gdb:
        gdb.migrate()
        index_datasheet(gdb, global_blobs, doc_sha, scope=Scope.GLOBAL)

        mos_a = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="infineon",
                manufacturer_display="Infineon",
                mpn_norm="BSS138W",
                mpn_display="BSS138W",
                base_electrical_key="infineon:BSS138W",
                category="mosfet_n_ch",
                package_code="SOT-323",
                lifecycle_status=LifecycleStatus.ACTIVE,
                openness_class_summary=OpennessClass.OPEN_NO_BLOB,
                primary_datasheet_sha256=doc_sha,
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="DK-BSS138W",
                part_id=mos_a.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=5000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.12"))],
                fetched_at=FIXED_NOW,
            )
        )
        gdb.insert_claim(
            SpecClaim(
                subject_key=mos_a.base_electrical_key,
                package_code="SOT-323",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.018, "unit": "ohm"},
                conditions_json={"vgs_v": 1.8},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256=doc_sha, page_num=1),
                verbatim_quote="RDS(on) = 18 mohm at VGS = 1.8 V",
                extractor_id="seed",
            )
        )
        # Conflicted distributor claim on rds_on_ohm
        gdb.insert_claim(
            SpecClaim(
                subject_key=mos_a.base_electrical_key,
                package_code="SOT-323",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.045, "unit": "ohm"},
                conditions_json={"vgs_v": 1.8},
                source_tier=SourceTier.DISTRIBUTOR_API,
                source_ref=SourceRef(provider="digikey"),
                extractor_id="digikey-v4",
            )
        )

        mos_b = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="infineon",
                manufacturer_display="Infineon",
                mpn_norm="BSS138ALT",
                mpn_display="BSS138ALT",
                base_electrical_key="infineon:BSS138ALT",
                category="mosfet_n_ch",
                package_code="SOT-323",
                lifecycle_status=LifecycleStatus.ACTIVE,
                openness_class_summary=OpennessClass.OPEN_NO_BLOB,
            )
        )
        gdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="DK-BSS138ALT",
                part_id=mos_b.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=3000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.15"))],
                fetched_at=FIXED_NOW,
            )
        )
        gdb.insert_claim(
            SpecClaim(
                subject_key=mos_b.base_electrical_key,
                package_code="SOT-323",
                attr_key="rds_on_ohm",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.020, "unit": "ohm"},
                conditions_json={"vgs_v": 1.8},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256=doc_sha, page_num=1),
                verbatim_quote="RDS(on) = 18 mohm at VGS = 1.8 V",
                extractor_id="seed",
            )
        )

        # PinMap for BGA-MINI
        soc = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="nxp",
                manufacturer_display="NXP",
                mpn_norm="SOC-MINI",
                mpn_display="SOC-MINI",
                base_electrical_key="nxp:SOC-MINI",
                category="soc",
                package_code="QFN-4",
                lifecycle_status=LifecycleStatus.ACTIVE,
            )
        )
        pinmap = PinMap(
            scope=Scope.GLOBAL,
            base_electrical_key=soc.base_electrical_key,
            package_code="QFN-4",
            pin_count=2,
            primary_source_tier=SourceTier.DATASHEET_VERIFIED,
            pins=[
                PinRecord(
                    pin_number="1",
                    pin_name="VDDIO",
                    direction=PinDirection.POWER_IN,
                    power_domain="VDDIO_1V8",
                    source_tier=SourceTier.DATASHEET_VERIFIED,
                    source_doc_sha256=doc_sha,
                    pdf_page=1,
                ),
                PinRecord(
                    pin_number="2",
                    pin_name="GND",
                    direction=PinDirection.POWER_IN,
                    power_domain="GND",
                    source_tier=SourceTier.DATASHEET_VERIFIED,
                    source_doc_sha256=doc_sha,
                    pdf_page=1,
                ),
            ],
        )
        upsert_pinmap(gdb, pinmap)

        # Seed quota status row
        RateLimitBudgeter(gdb).set_quota(
            "digikey",
            QuotaEntry(
                remaining_day=800,
                limit_day=1000,
                reset_at=next_utc_midnight(FIXED_NOW),
            ),
        )

    # 2. Offline JLCPCB catalog
    upstream_jlc = tmp_path / "upstream_jlc.sqlite3"
    conn = sqlite3.connect(str(upstream_jlc))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta (key, value) VALUES ('format', 'source-db-v2')")
    conn.execute(
        """
        CREATE TABLE components (
            lcsc INTEGER PRIMARY KEY, mfr TEXT, package TEXT, stock INTEGER,
            price TEXT, attributes TEXT, category TEXT, subcategory TEXT,
            manufacturer TEXT, library_type TEXT, basic INTEGER, preferred INTEGER,
            description TEXT, datasheet TEXT, attrition TEXT, last_update INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO components VALUES (
            15525, 'RC0402FR-0710KL', '0402', 500000,
            '1-99:0.0021,100-:0.0015', '{"Resistance":"10kΩ"}',
            'Resistors', 'Chip Resistor', 'YAGEO', 'base', 1, 0,
            '10kΩ 0402', '', '{"minPurchaseNum":10,"leastNumber":10}', ?
        )
        """,
        (int(FIXED_NOW.timestamp()),),
    )
    conn.commit()
    conn.close()
    cat_path = home / "catalogs" / "jlcpcb.sqlite"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    JlcpcbCatalogSyncer(catalog_path=cat_path).sync_catalog(source_file=upstream_jlc, now=FIXED_NOW)

    # 3. Openness DB
    op_path = home / "openness" / "upstream.sqlite"
    with OpennessStore(op_path) as ostore:
        ostore.put_override(
            OpennessOverride(
                identifier="imx219",
                openness_class=OpennessClass.OPEN_NO_BLOB,
                evidence_url_or_ref="https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git",
                note="Verified mainline V4L2 driver in Linux.",
            )
        )

    # 4. Confidential project-local NDA part
    nda_pdf = _make_pdf_bytes("CONFIDENTIAL NDA MODEM SPECIFICATION\nVbat max = 4.5 V\n")
    nda_pdf_path = tmp_path / "nda_modem.pdf"
    nda_pdf_path.write_bytes(nda_pdf)
    proj_db_path = proj_root / ".epf" / "local.sqlite"
    add_custom_part(
        proj_root,
        manufacturer="QualcommNDA",
        mpn="NDA-MODEM-9000",
        datasheet_path=nda_pdf_path,
        scope=Scope.PROJECT,
        category="cellular_modem",
        package_code="LGA-40",
    )

    # 5. BOM + Constraints + Symbol JSON
    bom_path = proj_root / "bom.yaml"
    constraints_path = proj_root / "constraints.yaml"
    bom_doc = BomDocument(
        project_name="parity-phone",
        lines=[
            BomLine(refdes=["Q1"], mpn="BSS138W", manufacturer="Infineon", package_code="SOT-323"),
            BomLine(
                refdes=["R1"], mpn="RC0402FR-0710KL", manufacturer="YAGEO", package_code="0402"
            ),
        ],
    )
    constraints_doc = ConstraintsDocument(
        rules=[
            LineConstraintRule(
                refdes=["Q1"],
                where=["rds_on_ohm@vgs=1.8 <= 0.025"],
                min_trust=SourceTier.DATASHEET_VERIFIED,
            )
        ],
    )
    save_bom_yaml(bom_doc, bom_path)
    save_constraints_yaml(constraints_doc, constraints_path)

    sym = OpenSymbolV1(
        mpn="SOC-MINI",
        package="QFN-4",
        pins=[
            SymbolPin(pin_number="1", name="VDDIO", direction=PinDirection.POWER_IN),
            SymbolPin(pin_number="2", name="GND", direction=PinDirection.POWER_IN),
        ],
    )
    sym_path = proj_root / "soc_mini.epf.symbol.json"
    sym_path.write_text(json.dumps(sym.model_dump(mode="json")), encoding="utf-8")

    return {
        "home": home,
        "global_db_path": global_db_path,
        "proj_root": proj_root,
        "proj_db_path": proj_db_path,
        "doc_sha": doc_sha,
        "bom_path": bom_path,
        "constraints_path": constraints_path,
        "sym_path": sym_path,
        "sym_data": sym.model_dump(mode="json"),
        "marker_file": marker_file,
    }


def _assert_no_raw_or_base64(payload: dict[str, Any]) -> None:
    encoded = orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    assert len(encoded) <= DEFAULT_MAX_PAYLOAD_BYTES
    text = encoded.decode("utf-8")
    for key in FORBIDDEN_RAW_KEYS:
        assert f'"{key}"' not in text
    assert "data:image/" not in text


def test_all_14_tools_cli_parity_and_no_secret_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    marker_file: Path = ctx["marker_file"]

    # 1. parts_search (source=auto satisfied locally -> 0 secret hook calls)
    cli_search = orjson.loads(
        runner.invoke(epf_app, ["search", "BSS138W", "--source", "auto", "--json"]).output
    )
    mcp_search = handle_parts_search(query="BSS138W", source="auto", default_project_root=proj_root)
    assert _strip_timing(mcp_search) == _strip_timing(cli_search)
    assert not marker_file.exists()
    _assert_no_raw_or_base64(mcp_search)

    # 2. part_get
    cli_get = orjson.loads(
        runner.invoke(epf_app, ["part", "get", "BSS138W", "--source", "auto", "--json"]).output
    )
    mcp_get = handle_part_get(mpn="BSS138W", source="auto", default_project_root=proj_root)
    assert _strip_timing(mcp_get) == _strip_timing(cli_get)
    _assert_no_raw_or_base64(mcp_get)

    # 3. parts_compare
    cli_cmp = orjson.loads(
        runner.invoke(
            epf_app, ["part", "compare", "BSS138W", "BSS138ALT", "--source", "local", "--json"]
        ).output
    )
    mcp_cmp = handle_parts_compare(
        mpns=["BSS138W", "BSS138ALT"], source="local", default_project_root=proj_root
    )
    assert _strip_timing(mcp_cmp) == _strip_timing(cli_cmp)
    _assert_no_raw_or_base64(mcp_cmp)

    # 4. part_alternates
    cli_alt = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "part",
                "alternates",
                "BSS138W",
                "--bom",
                str(ctx["bom_path"]),
                "--bom-line",
                "Q1",
                "--constraints",
                str(ctx["constraints_path"]),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_alt = handle_part_alternates(
        mpn="BSS138W",
        bom_path=str(ctx["bom_path"]),
        bom_line="Q1",
        constraints_path=str(ctx["constraints_path"]),
        default_project_root=proj_root,
    )
    assert _strip_timing(mcp_alt) == _strip_timing(cli_alt)
    _assert_no_raw_or_base64(mcp_alt)

    # 5. datasheet_locate (default read-only, zero network)
    cli_loc = orjson.loads(
        runner.invoke(
            epf_app,
            ["datasheet", "locate", "BSS138W", "RDS", "--project-root", str(proj_root), "--json"],
        ).output
    )
    mcp_loc = handle_datasheet_locate(target="BSS138W", query="RDS", default_project_root=proj_root)
    assert _strip_timing(mcp_loc) == _strip_timing(cli_loc)
    _assert_no_raw_or_base64(mcp_loc)

    # 6. datasheet_slice (max 10 pages + PNG path, never base64)
    cli_slice = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "datasheet",
                "slice",
                "BSS138W",
                "--pages",
                "1",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_slice = handle_datasheet_slice(target="BSS138W", pages="1", default_project_root=proj_root)
    assert _strip_timing(mcp_slice) == _strip_timing(cli_slice)
    _assert_no_raw_or_base64(mcp_slice)
    bad_slice = handle_datasheet_slice(
        target="BSS138W", pages="1-12", default_project_root=proj_root
    )
    assert bad_slice["ok"] is False

    # 7. spec_put (fabricated quote rejected; disallowed tier rejected; valid quote succeeds)
    bad_tier = handle_spec_put(
        target="BSS138W",
        claims=[
            {
                "attr_key": "vds_max_v",
                "value_type": "scalar",
                "value_json": {"value": 20.0, "unit": "V"},
                "source_tier": "manufacturer_structured",
                "extractor_id": "mcp-test",
            }
        ],
        default_project_root=proj_root,
    )
    assert bad_tier["ok"] is False
    bad_quote = handle_spec_put(
        target="BSS138W",
        claims=[
            {
                "attr_key": "vds_max_v",
                "value_type": "scalar",
                "value_json": {"value": 20.0, "unit": "V"},
                "source_tier": "datasheet_verified",
                "source_ref": {"source_doc_sha256": ctx["doc_sha"], "page_num": 1},
                "verbatim_quote": "COMPLETELY FABRICATED QUOTE 999 V",
                "extractor_id": "mcp-test",
            }
        ],
        require_verified=True,
        default_project_root=proj_root,
    )
    assert bad_quote["ok"] is False

    ok_put = handle_spec_put(
        target="BSS138W",
        claims=[
            {
                "attr_key": "vds_max_v",
                "value_type": "scalar",
                "value_json": {"value": 20.0, "unit": "V"},
                "source_tier": "datasheet_verified",
                "source_ref": {"source_doc_sha256": ctx["doc_sha"], "page_num": 1},
                "verbatim_quote": "Drain-Source Voltage VDS max = 20 V",
                "extractor_id": "mcp-test",
            }
        ],
        require_verified=True,
        default_project_root=proj_root,
    )
    assert ok_put["ok"] is True
    assert len(ok_put["data"]["items"]) == 1
    assert ok_put["data"]["items"][0]["promoted_to_verified"] is True
    _assert_no_raw_or_base64(ok_put)

    # 8. spec_conflicts
    cli_conf = orjson.loads(
        runner.invoke(
            epf_app, ["spec", "conflicts", "BSS138W", "--project-root", str(proj_root), "--json"]
        ).output
    )
    mcp_conf = handle_spec_conflicts(target="BSS138W", default_project_root=proj_root)
    assert _strip_timing(mcp_conf) == _strip_timing(cli_conf)
    assert mcp_conf["data"]["conflict_count"] == 1
    _assert_no_raw_or_base64(mcp_conf)

    # 9. pinmap_get
    cli_pm = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "get",
                "SOC-MINI",
                "--package",
                "QFN-4",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_pm = handle_pinmap_get(mpn="SOC-MINI", package="QFN-4", default_project_root=proj_root)
    assert _strip_timing(mcp_pm) == _strip_timing(cli_pm)
    _assert_no_raw_or_base64(mcp_pm)

    # 10. pinmap_put (quote verification + caller trust ceiling)
    mcp_pm_put = handle_pinmap_put(
        mpn="SOC-MINI",
        package="QFN-4",
        scope="global",
        pinmap={
            "pin_count": 2,
            "primary_source_tier": "manufacturer_structured",
            "pins": [
                {
                    "pin_number": "1",
                    "pin_name": "VDDIO",
                    "direction": "power_in",
                    "source_tier": "manufacturer_structured",
                    "source_doc_sha256": ctx["doc_sha"],
                    "pdf_page": 1,
                    "verbatim_quote": "Pin 1 VDDIO 1.8V supply",
                },
                {
                    "pin_number": "2",
                    "pin_name": "GND",
                    "direction": "power_in",
                    "source_tier": "datasheet_verified",
                    "source_doc_sha256": ctx["doc_sha"],
                    "pdf_page": 1,
                    "verbatim_quote": "Pin 2 GND ground",
                },
            ],
        },
        default_project_root=proj_root,
    )
    assert mcp_pm_put["ok"] is True
    # Caller cannot elevate trust above datasheet_verified!
    assert mcp_pm_put["data"]["pinmap"]["primary_source_tier"] == "datasheet_verified"
    _assert_no_raw_or_base64(mcp_pm_put)

    # 11. symbol_verify (file path parity + inline symbol_data parity + reject both/neither)
    cli_sym = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "verify-symbol",
                "SOC-MINI",
                "--package",
                "QFN-4",
                "--symbol",
                str(ctx["sym_path"]),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_sym_file = handle_symbol_verify(
        mpn="SOC-MINI",
        package="QFN-4",
        symbol_path=str(ctx["sym_path"]),
        default_project_root=proj_root,
    )
    mcp_sym_inline = handle_symbol_verify(
        mpn="SOC-MINI",
        package="QFN-4",
        symbol_data=ctx["sym_data"],
        default_project_root=proj_root,
    )
    assert _strip_timing(mcp_sym_file) == _strip_timing(cli_sym)
    assert mcp_sym_inline["ok"] is True
    assert mcp_sym_inline["data"]["error_count"] == 0
    assert handle_symbol_verify(mpn="SOC-MINI", package="QFN-4")["ok"] is False
    assert (
        handle_symbol_verify(
            mpn="SOC-MINI",
            package="QFN-4",
            symbol_path=str(ctx["sym_path"]),
            symbol_data=ctx["sym_data"],
        )["ok"]
        is False
    )
    _assert_no_raw_or_base64(mcp_sym_file)

    # 12. openness_check
    cli_open = orjson.loads(
        runner.invoke(
            epf_app,
            ["openness", "check", "imx219", "--policy", "open-phone-strict", "--json"],
        ).output
    )
    mcp_open = handle_openness_check(identifiers=["imx219"], policy="open-phone-strict")
    assert _strip_timing(mcp_open) == _strip_timing(cli_open)
    _assert_no_raw_or_base64(mcp_open)

    # 13. bom_evaluate (pricing + audit parity with epf bom price + epf bom risk)
    cli_price = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "bom",
                "price",
                "--bom",
                str(ctx["bom_path"]),
                "--qty",
                "5,100",
                "--pcba",
                "jlcpcb",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    cli_risk = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "bom",
                "risk",
                "--bom",
                str(ctx["bom_path"]),
                "--constraints",
                str(ctx["constraints_path"]),
                "--qty",
                "5,100",
                "--pcba",
                "jlcpcb",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_bom = handle_bom_evaluate(
        bom_path=str(ctx["bom_path"]),
        constraints_path=str(ctx["constraints_path"]),
        build_quantities=[5, 100],
        pcba_profile="jlcpcb",
        default_project_root=proj_root,
    )
    mcp_pricing = {k: v for k, v in mcp_bom["data"]["pricing"].items() if k != "evaluated_at"}
    cli_pricing = {k: v for k, v in cli_price["data"].items() if k != "evaluated_at"}
    mcp_audit = {k: v for k, v in mcp_bom["data"]["audit"].items() if k != "evaluated_at"}
    cli_audit = {k: v for k, v in cli_risk["data"].items() if k != "evaluated_at"}
    assert mcp_pricing == cli_pricing
    assert mcp_audit == cli_audit
    assert mcp_bom["ok"] == cli_risk["ok"]
    _assert_no_raw_or_base64(mcp_bom)

    # 14. system_status (parity with doctor + quota + catalog + openness; zero secret hooks)
    cli_doc = orjson.loads(runner.invoke(epf_app, ["config", "doctor", "--json"]).output)
    cli_quota = orjson.loads(runner.invoke(epf_app, ["config", "quota", "--json"]).output)
    cli_cat = orjson.loads(runner.invoke(epf_app, ["catalog", "status", "--json"]).output)
    cli_op_st = orjson.loads(runner.invoke(epf_app, ["openness", "status", "--json"]).output)
    mcp_status = handle_system_status(default_project_root=proj_root)
    assert mcp_status["ok"] is True
    assert mcp_status["data"]["doctor"] == cli_doc["data"]
    assert mcp_status["data"]["quota"] == cli_quota["data"]
    assert mcp_status["data"]["catalog"] == cli_cat["data"]
    assert mcp_status["data"]["openness"] == cli_op_st["data"]
    assert not marker_file.exists()
    _assert_no_raw_or_base64(mcp_status)

    # NDA Isolation check: project-only NDA modem never leaked into global KB.
    with Database(ctx["global_db_path"], read_only=True) as gdb_check:
        row = gdb_check.connection.execute(
            "SELECT 1 FROM parts WHERE mpn_norm = 'NDA-MODEM-9000'"
        ).fetchone()
        assert row is None


def test_readonly_tools_create_no_files_or_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_home = tmp_path / "empty_home"
    empty_proj = tmp_path / "empty_proj"
    empty_proj.mkdir()
    monkeypatch.setenv("EPF_HOME", str(empty_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "missing_config.toml"))
    monkeypatch.chdir(empty_proj)

    handle_system_status(default_project_root=empty_proj)
    handle_openness_check(identifiers=["imx219"])
    handle_spec_conflicts(default_project_root=empty_proj)
    handle_pinmap_get(mpn="NONE", package="QFN-4", default_project_root=empty_proj)
    handle_part_alternates(mpn="NONE", default_project_root=empty_proj)
    handle_symbol_verify(
        mpn="NONE",
        package="QFN-4",
        symbol_data={
            "mpn": "NONE",
            "package": "QFN-4",
            "pins": [],
        },
        default_project_root=empty_proj,
    )
    bom_path = empty_proj / "bom.yaml"
    save_bom_yaml(
        BomDocument(project_name="empty", lines=[BomLine(refdes=["R1"], mpn="X")]), bom_path
    )
    handle_bom_evaluate(bom_path=str(bom_path), default_project_root=empty_proj)

    assert not (empty_home / "kb.sqlite").exists()
    assert not (empty_home / "kb.sqlite-wal").exists()
    assert not (empty_home / "kb.sqlite-shm").exists()
    assert not (empty_proj / ".epf" / "local.sqlite").exists()
    assert not (empty_proj / ".epf" / "local.sqlite-wal").exists()
    assert not (empty_proj / ".epf" / "local.sqlite-shm").exists()


def test_payload_budget_on_400_pin_bga_and_50_part_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "big_home"
    proj = tmp_path / "big_proj"
    proj.mkdir()
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.chdir(proj)

    with Database(home / "kb.sqlite") as gdb:
        gdb.migrate()
        for i in range(50):
            part = gdb.upsert_part(
                CanonicalPart(
                    manufacturer_norm="acme",
                    manufacturer_display="Acme Semiconductor",
                    mpn_norm=f"ACME-PART-{i:03d}",
                    mpn_display=f"ACME-PART-{i:03d}",
                    base_electrical_key=f"acme:ACME-PART-{i:03d}",
                    category="ic",
                    package_code="BGA-400",
                    description="Long description " * 20,
                )
            )
            gdb.upsert_offer(
                DistributorOffer(
                    provider="digikey",
                    distributor_sku=f"DK-ACME-{i:03d}",
                    part_id=part.part_id,
                    packaging_type=PackagingType.TR,
                    stock_qty=1000 + i,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal("2.50"))],
                )
            )
        pins = [
            PinRecord(
                pin_number=f"A{idx + 1}",
                pin_name=f"IO_{idx:03d}",
                direction=PinDirection.BIDIR,
                power_domain="VDDIO_1V8",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                errata_notes=["Detailed pin electrical note " * 4],
            )
            for idx in range(400)
        ]
        upsert_pinmap(
            gdb,
            PinMap(
                scope=Scope.GLOBAL,
                base_electrical_key="acme:ACME-PART-000",
                package_code="BGA-400",
                pin_count=400,
                primary_source_tier=SourceTier.DATASHEET_VERIFIED,
                pins=pins,
            ),
        )

    search_env = handle_parts_search(
        query="ACME", limit=50, source="local", default_project_root=proj
    )
    assert search_env["ok"] is True
    _assert_no_raw_or_base64(search_env)

    pinmap_env = handle_pinmap_get(
        mpn="ACME-PART-000",
        package="BGA-400",
        pin_limit=400,
        default_project_root=proj,
    )
    assert pinmap_env["ok"] is True
    _assert_no_raw_or_base64(pinmap_env)
    assert pinmap_env["data"].get("truncated") is True
    assert any(w.startswith("PAYLOAD_TRUNCATED:") for w in pinmap_env["warnings"])
