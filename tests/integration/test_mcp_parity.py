"""Integration tests for M6 CLI-vs-MCP parity (all 14 tools), budgets & NDA isolation."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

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


def _seed_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pdf_bytes_override: bytes | None = None,
) -> dict[str, Any]:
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
    pdf_bytes = (
        pdf_bytes_override
        if pdf_bytes_override is not None
        else _make_pdf_bytes(
            "Electrical Characteristics Table\n"
            "RDS(on) = 18 mohm at VGS = 1.8 V\n"
            "Drain-Source Voltage VDS max = 20 V\n"
            "Pin 1 VDDIO 1.8V supply Pin 2 GND ground\n"
        )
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
    assert pinmap_env["data"]["pin_total"] == 400
    assert pinmap_env["data"]["pin_returned"] == len(pinmap_env["data"]["pins"])
    assert pinmap_env["data"]["pins_truncated"] is True
    assert pinmap_env["data"]["next_pin_offset"] == len(pinmap_env["data"]["pins"])
    assert any(w.startswith("PAYLOAD_TRUNCATED:") for w in pinmap_env["warnings"])

    # Walk all 400 pins using next_pin_offset with zero gaps or duplicates.
    collected_pin_nums: list[str] = []
    offset = 0
    for _ in range(20):
        page = handle_pinmap_get(
            mpn="ACME-PART-000",
            package="BGA-400",
            pin_offset=offset,
            pin_limit=200,
            default_project_root=proj,
        )
        assert page["ok"] is True
        _assert_no_raw_or_base64(page)
        pins_page = page["data"]["pins"]
        assert page["data"]["pin_returned"] == len(pins_page)
        collected_pin_nums.extend(p["pin_number"] for p in pins_page)
        if not page["data"]["pins_truncated"]:
            assert page["data"]["next_pin_offset"] is None
            break
        nxt = page["data"]["next_pin_offset"]
        assert isinstance(nxt, int) and nxt > offset
        offset = nxt
    assert len(collected_pin_nums) == 400
    assert len(set(collected_pin_nums)) == 400


def test_finding1_filtered_auto_search_suppresses_nda_outbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.sourcing.query import (
        WARN_NDA_OUTBOUND_SUPPRESSED,
        get_part_with_fallback,
        search_parts,
    )

    ctx = _seed_workspace(tmp_path, monkeypatch)
    factory_calls: list[str] = []
    search_calls: list[str] = []

    class _Recorder:
        provider_name = "digikey"

        def search(self, req: Any) -> Any:
            search_calls.append(req.query)
            raise AssertionError("Live provider must not be called for NDA query")

        def get_part(self, mpn: str, **_: Any) -> Any:
            search_calls.append(mpn)
            raise AssertionError("Live provider must not be called for NDA MPN")

        def get_substitutions(self, mpn: str) -> Any:
            search_calls.append(mpn)
            raise AssertionError("Live provider must not be called for NDA substitutions")

        def close(self) -> None:
            pass

    def _factory() -> list[_Recorder]:
        factory_calls.append("called")
        return [_Recorder()]

    with (
        Database(ctx["global_db_path"]) as gdb,
        Database(ctx["proj_db_path"], read_only=True) as pdb,
    ):
        r_basic = search_parts(
            gdb,
            project_db=pdb,
            query="NDA-MODEM-9000",
            pcba_basic=True,
            source="auto",
            provider_factory=cast(Any, _factory),
        )
        r_cat = search_parts(
            gdb,
            project_db=pdb,
            query="NDA-MODEM-9000",
            category="capacitors",
            source="auto",
            provider_factory=cast(Any, _factory),
        )
        r_explicit = search_parts(
            gdb,
            project_db=pdb,
            query="NDA-MODEM-9000",
            source="digikey",
            provider_factory=cast(Any, _factory),
        )
        r_get = get_part_with_fallback(
            gdb,
            "NDA-MODEM-9000",
            project_db=pdb,
            source="digikey",
            provider_factory=cast(Any, _factory),
        )

    assert factory_calls == []
    assert search_calls == []
    assert WARN_NDA_OUTBOUND_SUPPRESSED in r_basic.warnings
    assert WARN_NDA_OUTBOUND_SUPPRESSED in r_cat.warnings
    assert WARN_NDA_OUTBOUND_SUPPRESSED in r_explicit.warnings
    assert WARN_NDA_OUTBOUND_SUPPRESSED in r_get.warnings

    # Explicit source="digikey" via MCP handlers must also defer build_live_providers
    # and never invoke credential/secret hooks for NDA project-owned MPNs.
    mcp_explicit_search = handle_parts_search(
        query="NDA-MODEM-9000",
        source="digikey",
        default_project_root=ctx["proj_root"],
    )
    mcp_explicit_get = handle_part_get(
        mpn="NDA-MODEM-9000",
        source="digikey",
        default_project_root=ctx["proj_root"],
    )
    assert mcp_explicit_search["ok"] is True
    assert WARN_NDA_OUTBOUND_SUPPRESSED in mcp_explicit_search["warnings"]
    assert mcp_explicit_get["ok"] is True
    assert WARN_NDA_OUTBOUND_SUPPRESSED in mcp_explicit_get["warnings"]
    assert not ctx["marker_file"].exists()


def test_findings_2_3_4_nda_write_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    global_db_path: Path = ctx["global_db_path"]

    # Retrieve confidential PDF sha256 inside project DB.
    with Database(ctx["proj_db_path"], read_only=True) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None
        nda_key = nda_part.base_electrical_key
    nda_blob_path = BlobStore(proj_root / ".epf" / "blobs").get_path(nda_sha)
    assert nda_blob_path.is_file()

    # Finding #2: pinmap_put for project-only target with omitted scope routes to project DB;
    # conflicting scope or explicit global scope is rejected.
    pm_payload = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "scope": "project",
        "pins": [
            {
                "pin_number": "1",
                "pin_name": "NDA_RF",
                "direction": "bidir",
                "source_tier": "datasheet_llm_unverified",
            }
        ],
    }
    pm_ok = handle_pinmap_put(
        mpn="NDA-MODEM-9000",
        package="LGA-40",
        pinmap=pm_payload,
        default_project_root=proj_root,
    )
    assert pm_ok["ok"] is True
    assert pm_ok["data"]["pinmap"]["scope"] == "project"

    pm_conflict = handle_pinmap_put(
        mpn="NDA-MODEM-9000",
        package="LGA-40",
        scope="global",
        pinmap=pm_payload,
        default_project_root=proj_root,
    )
    assert pm_conflict["ok"] is False

    pm_forced_global = handle_pinmap_put(
        mpn="NDA-MODEM-9000",
        package="LGA-40",
        scope="global",
        pinmap={**pm_payload, "scope": "global"},
        default_project_root=proj_root,
    )
    assert pm_forced_global["ok"] is False
    global_pm_check = handle_pinmap_get(
        mpn="NDA-MODEM-9000",
        package="LGA-40",
        scope="global",
        default_project_root=proj_root,
    )
    assert global_pm_check["ok"] is False

    # Finding #3: datasheet_locate blocks copying a PDF from .epf/blobs/ into global storage.
    loc_leak = handle_datasheet_locate(
        target="BSS138W",
        query="CONFIDENTIAL",
        url=str(nda_blob_path),
        scope="global",
        default_project_root=proj_root,
    )
    assert loc_leak["ok"] is False
    assert not BlobStore(ctx["home"] / "blobs").exists(nda_sha)

    # Finding #4: spec_put rejects mismatched subject_key or project-only source_doc_sha256.
    spec_mismatch = handle_spec_put(
        target="BSS138W",
        scope="global",
        claims=[
            {
                "subject_key": nda_key,
                "attr_key": "vbat_max_v",
                "value_type": "scalar",
                "value_json": {"value": 4.5, "unit": "V"},
                "source_tier": "datasheet_verified",
                "source_ref": {"source_doc_sha256": nda_sha, "page_num": 1},
                "verbatim_quote": "Vbat max = 4.5 V",
                "extractor_id": "test",
            }
        ],
        default_project_root=proj_root,
    )
    assert spec_mismatch["ok"] is False

    spec_nda_blob = handle_spec_put(
        target="BSS138W",
        scope="global",
        claims=[
            {
                "attr_key": "vbat_max_v",
                "value_type": "scalar",
                "value_json": {"value": 4.5, "unit": "V"},
                "source_tier": "datasheet_verified",
                "source_ref": {"source_doc_sha256": nda_sha, "page_num": 1},
                "verbatim_quote": "Vbat max = 4.5 V",
                "extractor_id": "test",
            }
        ],
        default_project_root=proj_root,
    )
    assert spec_nda_blob["ok"] is False

    with Database(global_db_path, read_only=True) as gdb_check:
        leaked = gdb_check.connection.execute(
            "SELECT 1 FROM spec_claims WHERE subject_key = ? OR attr_key = 'vbat_max_v'",
            (nda_key,),
        ).fetchone()
        assert leaked is None


def test_finding6_toml_only_epf_home_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_home = tmp_path / "toml_home"
    empty_xdg = tmp_path / "empty_xdg"
    empty_xdg.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'epf_home = "{toml_home}"\n', encoding="utf-8")

    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(empty_xdg))
    monkeypatch.chdir(tmp_path)

    # Seed catalog and openness DB exclusively under toml_home.
    upstream_jlc = tmp_path / "upstream_toml.sqlite3"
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
            '1-99:0.0021', '{}', 'Resistors', 'Chip Resistor',
            'YAGEO', 'base', 1, 0, '10k 0402', '', '{}', ?
        )
        """,
        (int(FIXED_NOW.timestamp()),),
    )
    conn.commit()
    conn.close()
    cat_path = toml_home / "catalogs" / "jlcpcb.sqlite"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    JlcpcbCatalogSyncer(catalog_path=cat_path).sync_catalog(source_file=upstream_jlc, now=FIXED_NOW)
    with OpennessStore(toml_home / "openness" / "upstream.sqlite") as ostore:
        ostore.put_override(
            OpennessOverride(
                identifier="imx219",
                openness_class=OpennessClass.OPEN_NO_BLOB,
                evidence_url_or_ref="https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git",
                note="Mainline V4L2.",
            )
        )

    cli_cat = orjson.loads(runner.invoke(epf_app, ["catalog", "status", "--json"]).output)
    cli_op_st = orjson.loads(runner.invoke(epf_app, ["openness", "status", "--json"]).output)
    cli_op_chk = orjson.loads(
        runner.invoke(epf_app, ["openness", "check", "imx219", "--strict", "--json"]).output
    )
    mcp_st = handle_system_status(default_project_root=tmp_path)
    mcp_op_chk = handle_openness_check(
        identifiers=["imx219"], policy="open-phone-strict", strict=True
    )

    assert cli_cat["data"]["exists"] is True
    assert cli_op_st["data"]["db_exists"] is True
    assert cli_op_chk["ok"] is True
    assert mcp_st["data"]["catalog"] == cli_cat["data"]
    assert mcp_st["data"]["openness"] == cli_op_st["data"]
    assert _strip_timing(mcp_op_chk) == _strip_timing(cli_op_chk)

    # EPF_HOME env override wins over TOML epf_home for both CLI and MCP.
    env_home = tmp_path / "env_home"
    monkeypatch.setenv("EPF_HOME", str(env_home))
    cli_cat_env = orjson.loads(runner.invoke(epf_app, ["catalog", "status", "--json"]).output)
    mcp_st_env = handle_system_status(default_project_root=tmp_path)
    assert cli_cat_env["data"]["exists"] is False
    assert mcp_st_env["data"]["catalog"]["exists"] is False


def test_findings_8_9_10_11_13_slice_paths_wal_corrupt_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]

    # Finding #8: 11-page PDF rejects 1-11 and accepts 1-10.
    doc: Any = pymupdf.open()  # type: ignore[no-untyped-call]
    for i in range(1, 12):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {i} electrical spec table")
    pdf11_bytes: bytes = doc.tobytes()
    doc.close()
    sha11 = BlobStore(ctx["home"] / "blobs").put_bytes(pdf11_bytes).sha256
    with Database(ctx["global_db_path"]) as gdb:
        index_datasheet(gdb, BlobStore(ctx["home"] / "blobs"), sha11, scope=Scope.GLOBAL)
    assert (
        handle_datasheet_slice(
            target=sha11, pages="1-11", render_png=False, default_project_root=proj_root
        )["ok"]
        is False
    )
    ok10 = handle_datasheet_slice(
        target=sha11, pages="1-10", render_png=False, default_project_root=proj_root
    )
    assert ok10["ok"] is True
    assert len(ok10["data"]["pages"]) == 10
    _assert_no_raw_or_base64(ok10)

    # Finding #13: unindexed project-only PDF sliced gets scope='project' inside local.sqlite.
    unidx_bytes = _make_pdf_bytes("UNINDEXED PROJECT NDA SPEC PAGE 1\n")
    proj_blobs = BlobStore(proj_root / ".epf" / "blobs")
    unidx_sha = proj_blobs.put_bytes(unidx_bytes).sha256
    proj_slice = handle_datasheet_slice(
        target=unidx_sha, pages="1", render_png=False, default_project_root=proj_root
    )
    assert proj_slice["ok"] is True
    with Database(ctx["proj_db_path"], read_only=True) as pdb_check:
        row = pdb_check.connection.execute(
            "SELECT scope FROM datasheet_documents WHERE sha256 = ?", (unidx_sha,)
        ).fetchone()
        assert row is not None and str(row["scope"]) == "project"

    # Finding #9: server cwd outside project_root with malformed cwd/constraints.yaml.
    outside_dir = tmp_path / "outside_cwd"
    outside_dir.mkdir()
    (outside_dir / "constraints.yaml").write_text("broken: [1, 2", encoding="utf-8")
    monkeypatch.chdir(outside_dir)
    sym_rel = handle_symbol_verify(
        mpn="SOC-MINI",
        package="QFN-4",
        symbol_path=ctx["sym_path"].name,
        default_project_root=proj_root,
    )
    assert sym_rel["ok"] is True
    alt_iso = handle_part_alternates(
        mpn="BSS138W",
        bom_path="bom.yaml",
        bom_line="Q1",
        default_project_root=proj_root,
    )
    assert alt_iso["ok"] is True

    # Finding #10: lone -wal file without -shm does not create -shm and sees pending WAL rows.
    wal_dir = tmp_path / "wal_test"
    wal_dir.mkdir()
    wal_db = wal_dir / "kb.sqlite"
    writer = sqlite3.connect(str(wal_db), isolation_level=None)
    writer.execute("PRAGMA journal_mode = WAL;")
    writer.execute("PRAGMA wal_autocheckpoint = 0;")
    writer.execute("CREATE TABLE t (v TEXT);")
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    writer.execute("INSERT INTO t (v) VALUES ('pending_wal_value');")
    # Capture main DB and uncheckpointed -wal sidecar before writer.close() checkpoints it.
    wal_sidecar = Path(f"{wal_db}-wal")
    shm_sidecar = Path(f"{wal_db}-shm")
    saved_db = wal_db.read_bytes()
    saved_wal = wal_sidecar.read_bytes() if wal_sidecar.exists() else b""
    assert len(saved_wal) > 0
    writer.close()
    wal_db.write_bytes(saved_db)
    wal_sidecar.write_bytes(saved_wal)
    shm_sidecar.unlink(missing_ok=True)
    # Confirm the pending row lives exclusively in -wal (not checkpointed into main DB).
    imm_conn = sqlite3.connect(f"file:{wal_db}?immutable=1", uri=True)
    try:
        assert imm_conn.execute("SELECT v FROM t").fetchall() == []
    finally:
        imm_conn.close()
    with Database(wal_db, read_only=True) as ro_db:
        vals = [r["v"] for r in ro_db.connection.execute("SELECT v FROM t").fetchall()]
    assert vals == ["pending_wal_value"]
    assert not shm_sidecar.exists()

    # Finding #11: corrupt catalog & openness DBs make system_status return ok=False.
    (ctx["home"] / "catalogs" / "jlcpcb.sqlite").write_bytes(b"not a sqlite database")
    (ctx["home"] / "openness" / "upstream.sqlite").write_bytes(b"also corrupt")
    bad_status = handle_system_status(default_project_root=proj_root)
    assert bad_status["ok"] is False
    assert "error" in bad_status["data"]["catalog"]
    assert "error" in bad_status["data"]["openness"]


def test_finding14_write_cli_mcp_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared_pdf_bytes = _make_pdf_bytes(
        "Electrical Characteristics Table\n"
        "RDS(on) = 18 mohm at VGS = 1.8 V\n"
        "Drain-Source Voltage VDS max = 20 V\n"
        "Pin 1 VDDIO 1.8V supply Pin 2 GND ground\n"
    )

    def _run_side(name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        sub = tmp_path / name
        sub.mkdir()
        ctx = _seed_workspace(sub, monkeypatch, pdf_bytes_override=shared_pdf_bytes)
        proj_root: Path = ctx["proj_root"]
        claim_obj = {
            "attr_key": "vds_max_v",
            "value_type": "scalar",
            "value_json": {"value": 20.0, "unit": "V"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": ctx["doc_sha"], "page_num": 1},
            "verbatim_quote": "Drain-Source Voltage VDS max = 20 V",
            "extractor_id": "parity-test",
        }
        pm_obj = {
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
        }
        if name == "cli":
            spec_res = orjson.loads(
                runner.invoke(
                    epf_app,
                    [
                        "spec",
                        "put",
                        "BSS138W",
                        "--claims",
                        json.dumps([claim_obj]),
                        "--require-verified",
                        "--project-root",
                        str(proj_root),
                        "--json",
                    ],
                ).output
            )
            pm_file = sub / "pm.json"
            pm_file.write_text(json.dumps(pm_obj), encoding="utf-8")
            pm_res = orjson.loads(
                runner.invoke(
                    epf_app,
                    [
                        "pinmap",
                        "put",
                        "SOC-MINI",
                        "--package",
                        "QFN-4",
                        "--file",
                        str(pm_file),
                        "--project-root",
                        str(proj_root),
                        "--json",
                    ],
                ).output
            )
            return spec_res, pm_res
        spec_res = handle_spec_put(
            target="BSS138W",
            claims=[claim_obj],
            require_verified=True,
            default_project_root=proj_root,
        )
        pm_res = handle_pinmap_put(
            mpn="SOC-MINI",
            package="QFN-4",
            pinmap=pm_obj,
            default_project_root=proj_root,
        )
        return spec_res, pm_res

    cli_spec, cli_pm = _run_side("cli")
    mcp_spec, mcp_pm = _run_side("mcp")
    assert cli_spec["ok"] == mcp_spec["ok"] is True
    assert (
        cli_spec["data"]["items"][0]["promoted_to_verified"]
        == mcp_spec["data"]["items"][0]["promoted_to_verified"]
        is True
    )
    assert (
        cli_spec["data"]["items"][0]["claim"]["attr_key"]
        == mcp_spec["data"]["items"][0]["claim"]["attr_key"]
    )
    assert cli_pm["ok"] == mcp_pm["ok"] is True
    assert (
        cli_pm["data"]["pinmap"]["primary_source_tier"]
        == mcp_pm["data"]["pinmap"]["primary_source_tier"]
        == "datasheet_verified"
    )
    assert cli_pm["data"]["pinmap"]["content_hash"] == mcp_pm["data"]["pinmap"]["content_hash"]
    assert cli_pm["warnings"] == mcp_pm["warnings"]


def test_r2_findings_1_2_nda_queries_and_explicit_alternates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.sourcing.query import WARN_NDA_OUTBOUND_SUPPRESSED, search_parts

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    marker_file: Path = ctx["marker_file"]

    # Append a Mouser secret hook to verify both DigiKey and Mouser stay untouched.
    cfg_path = tmp_path / "cfg" / "config.toml"
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(
        cfg_text
        + "[secrets.mouser_api_key]\n"
        + f"command = \"sh -c 'echo hit >> {marker_file}; echo SYNTH'\"\n",
        encoding="utf-8",
    )

    # Seed a project-local SKU on the NDA part.
    with Database(ctx["proj_db_path"]) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_key = nda_part.base_electrical_key
        pdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="PRIVATE-4711",
                part_id=nda_part.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=10,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("99.00"))],
                fetched_at=FIXED_NOW,
            )
        )

    factory_calls: list[str] = []
    search_calls: list[str] = []

    class _Recorder:
        provider_name = "digikey"

        def search(self, req: Any) -> Any:
            search_calls.append(req.query)
            raise AssertionError("Must not call live search for project identifier")

        def close(self) -> None:
            pass

    def _factory() -> list[_Recorder]:
        factory_calls.append("hit")
        return [_Recorder()]

    # Finding #1: quoted MPN, contextual key, and contextual SKU in filtered auto search.
    with (
        Database(ctx["global_db_path"]) as gdb,
        Database(ctx["proj_db_path"], read_only=True) as pdb,
    ):
        for q in (
            '"NDA-MODEM-9000"',
            f"{nda_key} modem",
            "PRIVATE-4711 modem",
        ):
            res = search_parts(
                gdb,
                project_db=pdb,
                query=q,
                category="capacitors",
                source="auto",
                provider_factory=cast(Any, _factory),
            )
            assert WARN_NDA_OUTBOUND_SUPPRESSED in res.warnings

    assert factory_calls == []
    assert search_calls == []

    # Finding #2: explicit alternates for project MPN/key/SKU never invoke credential resolvers.
    for src in ("digikey", "mouser"):
        for ident in ("NDA-MODEM-9000", nda_key, "PRIVATE-4711"):
            alt = handle_part_alternates(
                mpn=ident,
                source=src,
                default_project_root=proj_root,
            )
            assert alt["ok"] is True
            assert any("NDA_ISOLATION" in w for w in alt["warnings"])
    assert not marker_file.exists()


def test_r2_findings_3_4_5_pinmap_datasheet_and_spec_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    with Database(ctx["proj_db_path"], read_only=True) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None
    nda_blob_path = BlobStore(proj_root / ".epf" / "blobs").get_path(nda_sha)
    nda_pdf_bytes = nda_blob_path.read_bytes()

    # Finding #3: root-level and power_sequencing[] project-only citations rejected globally.
    base_pin = [
        {
            "pin_number": "1",
            "pin_name": "VDD",
            "direction": "power_in",
            "source_tier": "datasheet_llm_unverified",
        }
    ]
    pm_root_cite = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "source_doc_sha256": nda_sha,
        "pins": base_pin,
    }
    pm_seq_cite = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "pins": base_pin,
        "power_sequencing": [
            {
                "rail_name": "VDD_NDA",
                "order_index": 0,
                "source_doc_sha256": nda_sha,
                "verbatim_quote": "CONFIDENTIAL SEQ",
            }
        ],
    }
    for idx, payload in enumerate((pm_root_cite, pm_seq_cite)):
        mcp_res = handle_pinmap_put(
            mpn="BSS138W",
            package="SOT-323",
            scope="global",
            pinmap=payload,
            default_project_root=proj_root,
        )
        assert mcp_res["ok"] is False
        pm_file = tmp_path / f"pm_leak_{idx}.json"
        pm_file.write_text(json.dumps(payload), encoding="utf-8")
        cli_res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "put",
                    "BSS138W",
                    "--package",
                    "SOT-323",
                    "--scope",
                    "global",
                    "--file",
                    str(pm_file),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert cli_res["ok"] is False
    assert (
        handle_pinmap_get(
            mpn="BSS138W",
            package="SOT-323",
            scope="global",
            default_project_root=proj_root,
        )["ok"]
        is False
    )

    # Finding #4a: global part whose primary_datasheet_url points to a project blob path.
    with Database(ctx["global_db_path"]) as gdb:
        pub = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="ti",
                manufacturer_display="TI",
                mpn_norm="PUB-FALLBACK-1",
                mpn_display="PUB-FALLBACK-1",
                base_electrical_key="ti:PUB-FALLBACK-1",
                category="ic",
                package_code="SOIC-8",
                primary_datasheet_url=str(nda_blob_path),
            )
        )
        assert pub.part_id
    loc_fb = handle_datasheet_locate(
        target="PUB-FALLBACK-1",
        query="CONFIDENTIAL",
        fetch_if_missing=True,
        scope="global",
        default_project_root=proj_root,
    )
    assert loc_fb["ok"] is False
    assert not BlobStore(ctx["home"] / "blobs").exists(nda_sha)

    # Finding #4b: mocked HTTP response returning confidential project-only PDF bytes.
    class _FakeResponse:
        content = nda_pdf_bytes

        def raise_for_status(self) -> None:
            return None

    class _FakeHttpClient:
        def __init__(self, **_: Any) -> None:
            pass

        def get(self, url: str, headers: Any = None) -> _FakeResponse:
            _ = (url, headers)
            return _FakeResponse()

        def close(self) -> None:
            pass

    monkeypatch.setattr("epf.silicon_truth.pdf_indexer.httpx.Client", _FakeHttpClient)
    loc_http = handle_datasheet_locate(
        target="PUB-FALLBACK-1",
        query="CONFIDENTIAL",
        url="https://example.invalid/mirror.pdf",
        fetch_if_missing=True,
        scope="global",
        default_project_root=proj_root,
    )
    assert loc_http["ok"] is False
    assert not BlobStore(ctx["home"] / "blobs").exists(nda_sha)

    # Finding #5: .epf/blobs/ contains private PDF WITHOUT .epf/local.sqlite.
    blobs_only_proj = tmp_path / "blobs_only_proj"
    blobs_only_proj.mkdir()
    BlobStore(blobs_only_proj / ".epf" / "blobs").put_bytes(nda_pdf_bytes)
    assert not (blobs_only_proj / ".epf" / "local.sqlite").exists()

    claim_payload = [
        {
            "attr_key": "vbat_max_v",
            "value_type": "scalar",
            "value_json": {"value": 4.5, "unit": "V"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": nda_sha, "page_num": 1},
            "verbatim_quote": "Vbat max = 4.5 V",
            "extractor_id": "r2-test",
        }
    ]
    mcp_spec = handle_spec_put(
        target="BSS138W",
        scope="global",
        claims=claim_payload,
        default_project_root=blobs_only_proj,
    )
    cli_spec = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "spec",
                "put",
                "BSS138W",
                "--scope",
                "global",
                "--claims",
                json.dumps(claim_payload),
                "--project-root",
                str(blobs_only_proj),
                "--json",
            ],
        ).output
    )
    assert mcp_spec["ok"] is False
    assert cli_spec["ok"] is False
    with Database(ctx["global_db_path"], read_only=True) as gdb_check:
        row = gdb_check.connection.execute(
            "SELECT 1 FROM spec_claims WHERE attr_key = 'vbat_max_v'"
        ).fetchone()
        assert row is None


def test_r2_findings_7_8_9_10_pin_identity_data_uri_cli_defaults_and_openness_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]

    # Findings #7 & #8: oversized errata preserves pin_number/pin_name; data:image URI scrubbed.
    with Database(ctx["global_db_path"]) as gdb:
        gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm="HUGE-ERRATA-1",
                mpn_display="HUGE-ERRATA-1",
                base_electrical_key="acme:HUGE-ERRATA-1",
                category="ic",
                package_code="QFN-1",
            )
        )
        upsert_pinmap(
            gdb,
            PinMap(
                scope=Scope.GLOBAL,
                base_electrical_key="acme:HUGE-ERRATA-1",
                package_code="QFN-1",
                pin_count=1,
                primary_source_tier=SourceTier.DATASHEET_VERIFIED,
                metadata={"preview": "data:image/png;base64,AA=="},
                pins=[
                    PinRecord(
                        pin_number="A1",
                        pin_name="SENS_OUT",
                        direction=PinDirection.OUT,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                        errata_notes=["E" * 90_000],
                    )
                ],
            ),
        )
    pm_env = handle_pinmap_get(
        mpn="HUGE-ERRATA-1",
        package="QFN-1",
        default_project_root=proj_root,
    )
    assert pm_env["ok"] is True
    assert pm_env["data"]["pin_returned"] == 1
    assert pm_env["data"]["next_pin_offset"] is None
    assert pm_env["data"]["pins"][0]["pin_number"] == "A1"
    assert pm_env["data"]["pins"][0]["pin_name"] == "SENS_OUT"
    assert "data:image/" not in orjson.dumps(pm_env).decode("utf-8").lower()

    # Finding #9: omitted scope on project-owned target succeeds for both CLI and MCP.
    pm_proj_payload = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "pins": [
            {
                "pin_number": "1",
                "pin_name": "NDA_IO",
                "direction": "bidir",
                "source_tier": "datasheet_llm_unverified",
            }
        ],
    }
    pm_proj_file = tmp_path / "pm_proj_omit_scope.json"
    pm_proj_file.write_text(json.dumps(pm_proj_payload), encoding="utf-8")
    cli_pm_omit = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "put",
                "NDA-MODEM-9000",
                "--package",
                "LGA-40",
                "--file",
                str(pm_proj_file),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    mcp_pm_omit = handle_pinmap_put(
        mpn="NDA-MODEM-9000",
        package="LGA-40",
        pinmap=pm_proj_payload,
        default_project_root=proj_root,
    )
    assert cli_pm_omit["ok"] is True
    assert mcp_pm_omit["ok"] is True
    assert cli_pm_omit["data"]["pinmap"]["scope"] == "project"
    assert mcp_pm_omit["data"]["pinmap"]["scope"] == "project"
    assert (
        cli_pm_omit["data"]["pinmap"]["content_hash"]
        == mcp_pm_omit["data"]["pinmap"]["content_hash"]
    )

    # Finding #10: openness sync cache_dir honors TOML epf_home over distinct XDG_DATA_HOME.
    toml_home = tmp_path / "toml_sync_home"
    xdg_home = tmp_path / "xdg_sync_home"
    xdg_home.mkdir()
    sync_cfg = tmp_path / "sync_config.toml"
    sync_cfg.write_text(f'epf_home = "{toml_home}"\n', encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(sync_cfg))
    monkeypatch.delenv("EPF_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_home))

    captured: dict[str, Path] = {}

    def _fake_sync(selected: Any, cache_dir: Path, store: Any) -> dict[str, Any]:
        _ = (selected, store)
        captured["cache_dir"] = cache_dir
        return {}

    monkeypatch.setattr("epf.cli.openness_cmd.sync_upstream_repos", _fake_sync)
    sync_res = orjson.loads(runner.invoke(epf_app, ["openness", "sync", "--json"]).output)
    assert sync_res["ok"] is True
    assert Path(sync_res["data"]["db_path"]) == toml_home / "openness" / "upstream.sqlite"
    assert Path(sync_res["data"]["cache_dir"]) == toml_home / "openness" / "repos"
    assert captured["cache_dir"] == toml_home / "openness" / "repos"


def test_r3_findings_1_to_5_short_ids_part_id_embedded_digests_sku_ownership_and_uri_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.sourcing.query import WARN_NDA_OUTBOUND_SUPPRESSED, search_parts

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    marker_file: Path = ctx["marker_file"]

    cfg_path = tmp_path / "cfg" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + "[secrets.mouser_api_key]\n"
        + f"command = \"sh -c 'echo hit >> {marker_file}; echo SYNTH'\"\n",
        encoding="utf-8",
    )

    with Database(ctx["proj_db_path"]) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None
        nda_key = nda_part.base_electrical_key
        nda_id = nda_part.part_id
        pdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="PRIVATE-4711",
                part_id=nda_id,
                packaging_type=PackagingType.CT,
                stock_qty=5,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("42.00"))],
                fetched_at=FIXED_NOW,
            )
        )
        short_part = pdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="nda_co",
                manufacturer_display="NDA Co",
                mpn_norm="Q7X",
                mpn_display="Q7X",
                base_electrical_key="nda_co:Q7X",
                scope=Scope.PROJECT,
                is_custom_nda=True,
                category="ic",
            )
        )
        pdb.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="ZQ3",
                part_id=short_part.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=1,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("9.00"))],
                fetched_at=FIXED_NOW,
            )
        )
    nda_pdf_bytes = BlobStore(proj_root / ".epf" / "blobs").get_path(nda_sha).read_bytes()

    # Round 3 P0: short MPN/SKU and exact part_id suppressed; public control not suppressed.
    factory_hits: list[str] = []
    search_hits: list[str] = []

    class _Recorder:
        provider_name = "digikey"

        def search(self, req: Any) -> Any:
            search_hits.append(req.query)
            from epf.sourcing.base import SearchResult

            return SearchResult(provider="digikey", candidates=[])

        def close(self) -> None:
            pass

    def _factory() -> list[_Recorder]:
        factory_hits.append("hit")
        return [_Recorder()]

    with (
        Database(ctx["global_db_path"]) as gdb,
        Database(ctx["proj_db_path"], read_only=True) as pdb,
    ):
        for src in ("auto", "digikey"):
            for q in ("mpn=Q7X modem", "sku=ZQ3 modem", nda_id):
                res = search_parts(
                    gdb,
                    project_db=pdb,
                    query=q,
                    category="capacitors",
                    source=src,
                    provider_factory=cast(Any, _factory),
                )
                assert WARN_NDA_OUTBOUND_SUPPRESSED in res.warnings
        assert factory_hits == []
        assert search_hits == []

        ctrl = search_parts(
            gdb,
            project_db=pdb,
            query="GRM155R60J106ME44",
            category="capacitors",
            source="auto",
            provider_factory=cast(Any, _factory),
        )
        assert WARN_NDA_OUTBOUND_SUPPRESSED not in ctrl.warnings
        assert factory_hits == ["hit"]
        assert search_hits == ["GRM155R60J106ME44"]

    for src in ("digikey", "mouser"):
        alt = handle_part_alternates(mpn=nda_id, source=src, default_project_root=proj_root)
        assert alt["ok"] is True
        assert any("NDA_ISOLATION" in w for w in alt["warnings"])
    assert not marker_file.exists()

    # Round 3 P1a: embedded digests, metadata keys, and relative .epf/ paths blocked globally.
    base_pin = [
        {
            "pin_number": "1",
            "pin_name": "VDD",
            "direction": "power_in",
            "source_tier": "datasheet_llm_unverified",
        }
    ]
    bad_pinmaps = [
        {
            "pin_count": 1,
            "primary_source_tier": "datasheet_llm_unverified",
            "source_doc_sha256": f"sha256:{nda_sha}",
            "pins": base_pin,
        },
        {
            "pin_count": 1,
            "primary_source_tier": "datasheet_llm_unverified",
            "metadata": {"note": f"Source {nda_sha} page 1"},
            "pins": base_pin,
        },
        {
            "pin_count": 1,
            "primary_source_tier": "datasheet_llm_unverified",
            "metadata": {nda_sha: "x"},
            "pins": base_pin,
        },
        {
            "pin_count": 1,
            "primary_source_tier": "datasheet_llm_unverified",
            "metadata": {".epf/blobs/secret.pdf": "x"},
            "pins": base_pin,
        },
        {
            "pin_count": 1,
            "primary_source_tier": "datasheet_llm_unverified",
            "metadata": {"ref": ".epf/nda/private.pdf"},
            "pins": base_pin,
        },
    ]
    for idx, pm_bad in enumerate(bad_pinmaps):
        assert (
            handle_pinmap_put(
                mpn="BSS138W",
                package="SOT-323",
                scope="global",
                pinmap=pm_bad,
                default_project_root=proj_root,
            )["ok"]
            is False
        )
        pm_file = tmp_path / f"r3_pm_bad_{idx}.json"
        pm_file.write_text(json.dumps(pm_bad), encoding="utf-8")
        cli_pm_bad = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "put",
                    "BSS138W",
                    "--package",
                    "SOT-323",
                    "--scope",
                    "global",
                    "--file",
                    str(pm_file),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert cli_pm_bad["ok"] is False

    blobs_only_proj = tmp_path / "r3_blobs_only"
    blobs_only_proj.mkdir()
    BlobStore(blobs_only_proj / ".epf" / "blobs").put_bytes(nda_pdf_bytes)
    bad_claims = [
        {
            "attr_key": "vbat_max_v",
            "value_type": "scalar",
            "value_json": {"value": 4.5, "unit": "V"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": f"sha256:{nda_sha}", "page_num": 1},
            "verbatim_quote": "Vbat max = 4.5 V",
            "extractor_id": "r3",
        },
        {
            "attr_key": "vbat_max_v",
            "value_type": "scalar",
            "value_json": {"value": 4.5, "unit": "V"},
            "source_tier": "datasheet_verified",
            "source_ref": {"source_doc_sha256": f"{nda_sha}#page=2", "page_num": 1},
            "verbatim_quote": "Vbat max = 4.5 V",
            "extractor_id": "r3",
        },
        {
            "attr_key": "vbat_max_v",
            "value_type": "scalar",
            "value_json": {"value": 4.5, "unit": "V"},
            "source_tier": "datasheet_verified",
            "source_ref": {"file_path": ".epf/nda/private.pdf"},
            "verbatim_quote": "Vbat max = 4.5 V",
            "extractor_id": "r3",
        },
    ]
    for claim in bad_claims:
        assert (
            handle_spec_put(
                target="BSS138W",
                scope="global",
                claims=[claim],
                default_project_root=blobs_only_proj,
            )["ok"]
            is False
        )
        cli_sp_bad = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "spec",
                    "put",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--claims",
                    json.dumps([claim]),
                    "--project-root",
                    str(blobs_only_proj),
                    "--json",
                ],
            ).output
        )
        assert cli_sp_bad["ok"] is False

    # Round 3 P1b: project-only SKU routes omitted writes to project and blocks global writes.
    sku_pm = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "pins": base_pin,
    }
    sku_pm_file = tmp_path / "r3_sku_pm.json"
    sku_pm_file.write_text(json.dumps(sku_pm), encoding="utf-8")
    assert (
        handle_pinmap_put(
            mpn="PRIVATE-4711",
            package="LGA-40",
            scope="global",
            pinmap=sku_pm,
            default_project_root=proj_root,
        )["ok"]
        is False
    )
    cli_sku_pm_glob = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "put",
                "PRIVATE-4711",
                "--package",
                "LGA-40",
                "--scope",
                "global",
                "--file",
                str(sku_pm_file),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert cli_sku_pm_glob["ok"] is False

    mcp_sku_pm = handle_pinmap_put(
        mpn="PRIVATE-4711",
        package="LGA-40",
        pinmap=sku_pm,
        default_project_root=proj_root,
    )
    cli_sku_pm = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "put",
                "PRIVATE-4711",
                "--package",
                "LGA-40",
                "--file",
                str(sku_pm_file),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert mcp_sku_pm["ok"] is True
    assert cli_sku_pm["ok"] is True
    assert mcp_sku_pm["data"]["pinmap"]["scope"] == "project"
    assert cli_sku_pm["data"]["pinmap"]["scope"] == "project"
    assert mcp_sku_pm["data"]["pinmap"]["base_electrical_key"] == nda_key

    sku_claim = [
        {
            "attr_key": "vbat_sku_v",
            "value_type": "scalar",
            "value_json": {"value": 3.8, "unit": "V"},
            "source_tier": "datasheet_llm_unverified",
            "source_ref": {"source_doc_sha256": nda_sha, "page_num": 1},
            "verbatim_quote": "SKU quote",
            "extractor_id": "r3",
        }
    ]
    assert (
        handle_spec_put(
            target="PRIVATE-4711",
            scope="global",
            claims=sku_claim,
            default_project_root=proj_root,
        )["ok"]
        is False
    )
    cli_sku_sp_glob = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "spec",
                "put",
                "PRIVATE-4711",
                "--scope",
                "global",
                "--claims",
                json.dumps(sku_claim),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert cli_sku_sp_glob["ok"] is False

    mcp_sku_sp = handle_spec_put(
        target="PRIVATE-4711",
        claims=sku_claim,
        default_project_root=proj_root,
    )
    cli_sku_sp = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "spec",
                "put",
                "PRIVATE-4711",
                "--claims",
                json.dumps(sku_claim),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert mcp_sku_sp["ok"] is True
    assert cli_sku_sp["ok"] is True
    assert mcp_sku_sp["data"]["items"][0]["claim"]["scope"] == "project"
    assert cli_sku_sp["data"]["items"][0]["claim"]["subject_key"] == nda_key

    with Database(ctx["global_db_path"], read_only=True) as gdb_check:
        assert (
            gdb_check.connection.execute(
                "SELECT 1 FROM spec_claims WHERE attr_key IN ('vbat_max_v', 'vbat_sku_v')"
            ).fetchone()
            is None
        )
        assert (
            gdb_check.connection.execute(
                "SELECT 1 FROM pinmaps WHERE base_electrical_key = ?", (nda_key,)
            ).fetchone()
            is None
        )

    # Round 3 P2b: mixed-case data:image URI dictionary key scrubbed on pinmap put/get.
    uri_key_pm = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "metadata": {"DaTa:iMaGe/png;base64,AA==": "preview"},
        "pins": base_pin,
    }
    put_uri = handle_pinmap_put(
        mpn="BSS138W",
        package="SOT-323",
        scope="global",
        pinmap=uri_key_pm,
        default_project_root=proj_root,
    )
    assert put_uri["ok"] is True
    assert "data:image/" not in orjson.dumps(put_uri).decode("utf-8").lower()
    get_uri = handle_pinmap_get(
        mpn="BSS138W",
        package="SOT-323",
        scope="global",
        default_project_root=proj_root,
    )
    assert get_uri["ok"] is True
    assert "data:image/" not in orjson.dumps(get_uri).decode("utf-8").lower()


def test_r4_findings_1_to_4_punctuated_short_ids_backtick_paths_pinmap_target_and_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.sourcing.base import SearchResult
    from epf.sourcing.query import WARN_NDA_OUTBOUND_SUPPRESSED, search_parts

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    marker_file: Path = ctx["marker_file"]

    cfg_path = tmp_path / "cfg" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + "[secrets.mouser_api_key]\n"
        + f"command = \"sh -c 'echo hit >> {marker_file}; echo SYNTH'\"\n",
        encoding="utf-8",
    )

    with Database(ctx["proj_db_path"]) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None
        for mpn in ("X-7", "A+1"):
            pdb.upsert_part(
                CanonicalPart(
                    manufacturer_norm="nda_co",
                    manufacturer_display="NDA Co",
                    mpn_norm=mpn,
                    mpn_display=mpn,
                    base_electrical_key=f"nda_co:{mpn}",
                    scope=Scope.PROJECT,
                    is_custom_nda=True,
                    category="ic",
                )
            )
    nda_pdf_bytes = BlobStore(proj_root / ".epf" / "blobs").get_path(nda_sha).read_bytes()

    # R4 P0: short punctuated MPNs X-7 / A+1 suppressed; MAX-700 control NOT suppressed.
    factory_hits: list[str] = []
    search_hits: list[str] = []

    class _Recorder:
        provider_name = "digikey"

        def search(self, req: Any) -> Any:
            search_hits.append(req.query)
            return SearchResult(provider="digikey", candidates=[])

        def close(self) -> None:
            pass

    def _factory() -> list[_Recorder]:
        factory_hits.append("hit")
        return [_Recorder()]

    with (
        Database(ctx["global_db_path"]) as gdb,
        Database(ctx["proj_db_path"], read_only=True) as pdb,
    ):
        for src in ("auto", "digikey"):
            for q in ("modem X-7.", "mpn=A+1 modem"):
                res = search_parts(
                    gdb,
                    project_db=pdb,
                    query=q,
                    category="capacitors",
                    source=src,
                    provider_factory=cast(Any, _factory),
                )
                assert WARN_NDA_OUTBOUND_SUPPRESSED in res.warnings
        assert factory_hits == []
        assert search_hits == []

        ctrl = search_parts(
            gdb,
            project_db=pdb,
            query="MAX-700",
            category="capacitors",
            source="auto",
            provider_factory=cast(Any, _factory),
        )
        assert WARN_NDA_OUTBOUND_SUPPRESSED not in ctrl.warnings
        assert factory_hits == ["hit"]

    for src in ("digikey", "mouser"):
        for mpn in ("X-7", "A+1"):
            alt = handle_part_alternates(mpn=mpn, source=src, default_project_root=proj_root)
            assert alt["ok"] is True
            assert any("NDA_ISOLATION" in w for w in alt["warnings"])
    assert not marker_file.exists()

    # R4 P1a: markdown backtick-delimited .epf/ paths rejected globally (including blobs-only).
    base_pin = [
        {
            "pin_number": "1",
            "pin_name": "VDD",
            "direction": "power_in",
            "source_tier": "datasheet_llm_unverified",
        }
    ]
    md_pm = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "metadata": {"note": "See `.epf/nda/private.pdf`"},
        "pins": base_pin,
    }
    md_pm_file = tmp_path / "r4_md_pm.json"
    md_pm_file.write_text(json.dumps(md_pm), encoding="utf-8")
    assert (
        handle_pinmap_put(
            mpn="BSS138W",
            package="SOT-323",
            scope="global",
            pinmap=md_pm,
            default_project_root=proj_root,
        )["ok"]
        is False
    )
    assert (
        orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "put",
                    "BSS138W",
                    "--package",
                    "SOT-323",
                    "--scope",
                    "global",
                    "--file",
                    str(md_pm_file),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )["ok"]
        is False
    )

    blobs_only = tmp_path / "r4_blobs_only"
    blobs_only.mkdir()
    BlobStore(blobs_only / ".epf" / "blobs").put_bytes(nda_pdf_bytes)
    md_claim = [
        {
            "attr_key": "r4_md_v",
            "value_type": "scalar",
            "value_json": {"value": 1.8, "unit": "V"},
            "conditions_json": {"source": "See `.epf/nda/private.pdf`"},
            "source_tier": "datasheet_llm_unverified",
            "source_ref": {"page_num": 1},
            "verbatim_quote": "Nominal 1.8V",
            "extractor_id": "r4",
        }
    ]
    assert (
        handle_spec_put(
            target="BSS138W",
            scope="global",
            claims=md_claim,
            default_project_root=blobs_only,
        )["ok"]
        is False
    )
    assert (
        orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "spec",
                    "put",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--claims",
                    json.dumps(md_claim),
                    "--project-root",
                    str(blobs_only),
                    "--json",
                ],
            ).output
        )["ok"]
        is False
    )

    # R4 P1b: private path or project-only digest supplied via mpn or package blocked globally.
    clean_pm = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "pins": base_pin,
    }
    clean_pm_file = tmp_path / "r4_clean_pm.json"
    clean_pm_file.write_text(json.dumps(clean_pm), encoding="utf-8")
    for bad_mpn, bad_pkg in (
        (".epf/nda/private.pdf", "SOT-323"),
        ("BSS138W", ".epf/nda/private.pdf"),
        (f"sha256:{nda_sha}", "SOT-323"),
        ("BSS138W", f"sha256:{nda_sha}"),
    ):
        assert (
            handle_pinmap_put(
                mpn=bad_mpn,
                package=bad_pkg,
                scope="global",
                pinmap=clean_pm,
                default_project_root=proj_root,
            )["ok"]
            is False
        )
        assert (
            orjson.loads(
                runner.invoke(
                    epf_app,
                    [
                        "pinmap",
                        "put",
                        bad_mpn,
                        "--package",
                        bad_pkg,
                        "--scope",
                        "global",
                        "--file",
                        str(clean_pm_file),
                        "--project-root",
                        str(proj_root),
                        "--json",
                    ],
                ).output
            )["ok"]
            is False
        )

    # R4 P2: literal placeholder collision preserves both entries through MCP put/get.
    collide_pm = {
        "pin_count": 1,
        "primary_source_tier": "datasheet_llm_unverified",
        "metadata": {
            "DaTa:iMaGe/png;base64,AA==": "preview",
            "[omitted: inline image data URI]": "literal",
        },
        "pins": base_pin,
    }
    put_col = handle_pinmap_put(
        mpn="BSS138W",
        package="SOT-323",
        scope="global",
        pinmap=collide_pm,
        default_project_root=proj_root,
    )
    assert put_col["ok"] is True
    assert set(put_col["data"]["pinmap"]["metadata"].values()) == {"literal", "preview"}
    assert "data:image/" not in orjson.dumps(put_col).decode("utf-8").lower()
    get_col = handle_pinmap_get(
        mpn="BSS138W",
        package="SOT-323",
        scope="global",
        default_project_root=proj_root,
    )
    assert get_col["ok"] is True
    assert set(get_col["data"]["metadata"].values()) == {"literal", "preview"}
    assert "data:image/" not in orjson.dumps(get_col).decode("utf-8").lower()


def test_r5_pinmap_import_nda_and_pre_persistence_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    global_blobs = BlobStore(ctx["home"] / "blobs")

    with Database(ctx["proj_db_path"], read_only=True) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None
        nda_key = nda_part.base_electrical_key
    nda_pdf_path = BlobStore(proj_root / ".epf" / "blobs").get_path(nda_sha)

    valid_csv_text = (
        "pin_number,pin_name,direction,power_domain\n1,VDD,power_in,VDD_1V8\n2,GND,power_in,GND\n"
    )
    valid_csv = tmp_path / "valid_pinmux.csv"
    valid_csv.write_text(valid_csv_text, encoding="utf-8")
    csv_sha = hashlib.sha256(valid_csv.read_bytes()).hexdigest()

    # Copy valid CSV as a separate project-only blob (outside global storage).
    proj_csv_bytes = (valid_csv_text + "3,IO0,bidir,VDD_1V8\n").encode("utf-8")
    proj_csv_rec = BlobStore(proj_root / ".epf" / "blobs").put_bytes(proj_csv_bytes)
    proj_csv_copy = tmp_path / "proj_only_copy.csv"
    proj_csv_copy.write_bytes(proj_csv_bytes)

    bad_csv = tmp_path / "bad_pinmux.csv"
    bad_csv.write_text("not,a,valid,pinmux\n", encoding="utf-8")
    bad_csv_sha = hashlib.sha256(bad_csv.read_bytes()).hexdigest()

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        before_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        before_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])

    # 1. Valid CSV with private path or unrelated project-only digest as mpn or package.
    for bad_mpn, bad_pkg in (
        (".epf/nda/private.pdf", "QFN"),
        ("BSS138W", ".epf/nda/private.pdf"),
        (f"sha256:{nda_sha}", "QFN"),
        ("BSS138W", f"sha256:{nda_sha}"),
    ):
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    bad_mpn,
                    "--package",
                    bad_pkg,
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(valid_csv),
                    "--scope",
                    "global",
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False

    # 2. Project-only CSV (both via .epf/blobs path and external copy matching project digest).
    for src_path, pkg in (
        (BlobStore(proj_root / ".epf" / "blobs").get_path(proj_csv_rec.sha256), "QFN"),
        (proj_csv_copy, f"sha256:{proj_csv_rec.sha256}"),
        (proj_csv_copy, "QFN"),
    ):
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--package",
                    pkg,
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(src_path),
                    "--scope",
                    "global",
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False

    # 3. Project-only PDF and invalid CSV fail BEFORE persisting any global blob.
    for bad_file in (nda_pdf_path, bad_csv):
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--package",
                    "QFN",
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(bad_file),
                    "--scope",
                    "global",
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False

    # 4. Project-owned target NDA-MODEM-9000 rejects --scope global.
    res_nda_glob = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "NDA-MODEM-9000",
                "--package",
                "QFN",
                "--format",
                "pinmux_csv",
                "--file",
                str(valid_csv),
                "--scope",
                "global",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert res_nda_glob["ok"] is False

    # Assert zero global blob files or DB rows were created by any rejected import.
    assert not global_blobs.exists(nda_sha)
    assert not global_blobs.exists(proj_csv_rec.sha256)
    assert not global_blobs.exists(csv_sha)
    assert not global_blobs.exists(bad_csv_sha)
    with Database(ctx["global_db_path"], read_only=True) as gdb:
        after_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        after_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])
    assert after_blobs == before_blobs
    assert after_pinmaps == before_pinmaps

    # Omitted --scope on project-owned target routes strictly to project scope.
    res_nda_auto = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "NDA-MODEM-9000",
                "--package",
                "QFN",
                "--format",
                "pinmux_csv",
                "--file",
                str(valid_csv),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert res_nda_auto["ok"] is True
    assert res_nda_auto["data"]["pinmap"]["scope"] == "project"
    assert res_nda_auto["data"]["pinmap"]["base_electrical_key"] == nda_key
    assert not global_blobs.exists(csv_sha)


def test_r6_pinmap_import_missing_blob_file_unrecognized_columns_and_single_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    global_blobs = BlobStore(ctx["home"] / "blobs")
    proj_blobs = BlobStore(proj_root / ".epf" / "blobs")

    with Database(ctx["proj_db_path"], read_only=True) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        before_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        before_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])

    # 1. DB-backed project ownership persists even if physical project blob file is missing.
    proj_csv_bytes = (
        b"pin_number,pin_name,direction,power_domain\n"
        b"1,VDD_PRIV,power_in,VDD_1V8\n"
        b"2,GND,power_in,GND\n"
    )
    proj_csv_sha = hashlib.sha256(proj_csv_bytes).hexdigest()
    proj_csv_path = tmp_path / "proj_only_missing_backing.csv"
    proj_csv_path.write_bytes(proj_csv_bytes)
    imp_proj = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "NDA-MODEM-9000",
                "--package",
                "QFN",
                "--format",
                "pinmux_csv",
                "--file",
                str(proj_csv_path),
                "--scope",
                "project",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert imp_proj["ok"] is True
    # Move physical backing file aside while retaining project DB blobs/pinmaps rows.
    backing_path = proj_blobs.get_path(proj_csv_sha)
    moved_path = tmp_path / "moved_aside.bin"
    backing_path.rename(moved_path)
    assert not proj_blobs.exists(proj_csv_sha)

    imp_glob_missing_backing = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "BSS138W",
                "--package",
                "QFN",
                "--format",
                "pinmux_csv",
                "--file",
                str(proj_csv_path),
                "--scope",
                "global",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert imp_glob_missing_backing["ok"] is False
    assert not global_blobs.exists(proj_csv_sha)

    # 2. Unrecognized CSV columns carrying private paths or project-only digests are rejected.
    unrec_path_csv = tmp_path / "unrec_path.csv"
    unrec_path_csv.write_text(
        "pin_number,pin_name,vendor_link\n1,VDD,.epf/nda/private.pdf\n",
        encoding="utf-8",
    )
    unrec_sha_csv = tmp_path / "unrec_sha.csv"
    unrec_sha_csv.write_text(
        f"pin_number,pin_name,vendor_link\n1,VDD,sha256:{nda_sha}\n",
        encoding="utf-8",
    )
    for bad_csv in (unrec_path_csv, unrec_sha_csv):
        bad_sha = hashlib.sha256(bad_csv.read_bytes()).hexdigest()
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--package",
                    "QFN",
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(bad_csv),
                    "--scope",
                    "global",
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False
        assert not global_blobs.exists(bad_sha)

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == (
            before_blobs
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0]) == (
            before_pinmaps
        )

    # 3. Single immutable snapshot: concurrent file overwrite after validation cannot leak
    # private bytes or break blob_sha256 == pinmap.source_doc_sha256 provenance.
    pub_csv_bytes = (
        b"pin_number,pin_name,direction,power_domain\n1,GATE,in,VDD_3V3\n2,SOURCE,power_in,GND\n"
    )
    pub_csv_sha = hashlib.sha256(pub_csv_bytes).hexdigest()
    toctou_csv = tmp_path / "toctou_public.csv"
    toctou_csv.write_bytes(pub_csv_bytes)

    from epf.silicon_truth.service import assert_global_pinmap_non_nda

    real_assert = assert_global_pinmap_non_nda

    def _swap_after_validate(*args: Any, **kwargs: Any) -> None:
        real_assert(*args, **kwargs)
        toctou_csv.write_bytes(proj_csv_bytes)

    monkeypatch.setattr("epf.cli.pinmap_cmd.assert_global_pinmap_non_nda", _swap_after_validate)
    toctou_res = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "BSS138W",
                "--package",
                "SOT-323",
                "--format",
                "pinmux_csv",
                "--file",
                str(toctou_csv),
                "--scope",
                "global",
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert toctou_res["ok"] is True
    assert toctou_res["data"]["blob_sha256"] == pub_csv_sha
    assert toctou_res["data"]["pinmap"]["source_doc_sha256"] == pub_csv_sha
    assert global_blobs.exists(pub_csv_sha)
    assert global_blobs.get_path(pub_csv_sha).read_bytes() == pub_csv_bytes
    assert not global_blobs.exists(proj_csv_sha)


def test_r7_pinmap_import_adjacent_url_csv_cell_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    global_blobs = BlobStore(ctx["home"] / "blobs")

    with Database(ctx["proj_db_path"], read_only=True) as pdb:
        nda_part = pdb.find_part_by_mpn("qualcommnda", "NDA-MODEM-9000")
        assert nda_part is not None
        nda_sha = nda_part.primary_datasheet_sha256
        assert nda_sha is not None

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        before_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        before_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])

    for idx, bad_csv_text in enumerate(
        (
            "pin_number,pin_name,url,vendor_link\n"
            "1,VDD,https://example.org/pinout.pdf,./.epf/nda/private.pdf\n",
            "pin_number,pin_name,url,vendor_link\n"
            "1,VDD,https://example.org/pinout.pdf,subdir/.epf/nda/private.pdf\n",
            f"pin_number,pin_name,url,vendor_link\n"
            f"1,VDD,https://example.org/pinout.pdf,sha256:{nda_sha}\n",
        )
    ):
        bad_path = tmp_path / f"r7_adj_{idx}.csv"
        bad_path.write_text(bad_csv_text, encoding="utf-8")
        bad_sha = hashlib.sha256(bad_path.read_bytes()).hexdigest()
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--package",
                    "QFN",
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(bad_path),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False
        assert not global_blobs.exists(bad_sha)

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == (
            before_blobs
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0]) == (
            before_pinmaps
        )

    # Public URL CSV control imports cleanly.
    ok_csv = tmp_path / "r7_public_url.csv"
    ok_csv.write_text(
        "pin_number,pin_name,url,vendor_link\n"
        "1,VDD,https://example.org/pinout.pdf,https://example.org/vendor\n",
        encoding="utf-8",
    )
    ok_sha = hashlib.sha256(ok_csv.read_bytes()).hexdigest()
    ok_res = orjson.loads(
        runner.invoke(
            epf_app,
            [
                "pinmap",
                "import",
                "BSS138W",
                "--scope",
                "global",
                "--package",
                "QFN",
                "--format",
                "pinmux_csv",
                "--file",
                str(ok_csv),
                "--project-root",
                str(proj_root),
                "--json",
            ],
        ).output
    )
    assert ok_res["ok"] is True
    assert ok_res["data"]["blob_sha256"] == ok_sha
    assert global_blobs.exists(ok_sha)

    # Round 8: semicolon, tab, and comma delimiters all reject adjacent /NDA Files/private.pdf
    # (including leading space) while clean public semicolon/tab CSVs import cleanly.
    with Database(ctx["global_db_path"], read_only=True) as gdb:
        mid_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        mid_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])
        mid_pins = int(gdb.connection.execute("SELECT COUNT(*) FROM pin_records").fetchone()[0])

    for delim, tag in ((",", "comma"), (";", "semi"), ("\t", "tab")):
        for cell_val, vtag in (
            ("/NDA Files/private.pdf", "plain"),
            (" /NDA Files/private.pdf", "leadspace"),
        ):
            bad_delim_csv = tmp_path / f"r8_bad_{tag}_{vtag}.csv"
            bad_delim_csv.write_text(
                f"pin_number{delim}pin_name{delim}url{delim}vendor_link\n"
                f"1{delim}VDD{delim}https://example.org/pinout.pdf{delim}{cell_val}\n",
                encoding="utf-8",
            )
            bad_sha = hashlib.sha256(bad_delim_csv.read_bytes()).hexdigest()
            res = orjson.loads(
                runner.invoke(
                    epf_app,
                    [
                        "pinmap",
                        "import",
                        "BSS138W",
                        "--scope",
                        "global",
                        "--package",
                        f"QFN-{tag}",
                        "--format",
                        "pinmux_csv",
                        "--file",
                        str(bad_delim_csv),
                        "--project-root",
                        str(proj_root),
                        "--json",
                    ],
                ).output
            )
            assert res["ok"] is False, (tag, vtag)
            assert not global_blobs.exists(bad_sha), (tag, vtag)

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == (
            mid_blobs
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0]) == (
            mid_pinmaps
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pin_records").fetchone()[0]) == (
            mid_pins
        )

    for delim, tag in ((";", "semi"), ("\t", "tab")):
        good_delim_csv = tmp_path / f"r8_good_{tag}.csv"
        good_delim_csv.write_text(
            f"pin_number{delim}pin_name{delim}url{delim}vendor_link\n"
            f"1{delim}VDD{delim}https://example.org/pinout.pdf{delim}https://example.org/vendor\n",
            encoding="utf-8",
        )
        good_sha = hashlib.sha256(good_delim_csv.read_bytes()).hexdigest()
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--package",
                    f"QFN-OK-{tag}",
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(good_delim_csv),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is True, tag
        assert res["data"]["blob_sha256"] == good_sha
        assert global_blobs.exists(good_sha)


def test_r9_embedded_space_absolute_paths_rejected_globally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    ctx = _seed_workspace(tmp_path, monkeypatch)
    proj_root: Path = ctx["proj_root"]
    global_blobs = BlobStore(ctx["home"] / "blobs")

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        before_blobs = int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
        before_pinmaps = int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0])
        before_pins = int(gdb.connection.execute("SELECT COUNT(*) FROM pin_records").fetchone()[0])

    cases = [
        (
            "pinmux_csv",
            "r9_notes.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r9_comment.csv",
            "# Source: /NDA Files/private.pdf\npin_number,pin_name\n1,VDD\n",
        ),
        (
            "pinmux_csv",
            "r9_quoted.csv",
            'pin_number,pin_name,notes\n1,VDD, "/NDA Files/private.pdf"\n',
        ),
        (
            "pinmux_xml",
            "r9_xml_comment.xml",
            '<!-- Source: /NDA Files/private.pdf -->\n<Mcu Package="QFN">'
            '<Pin Name="PA0" Position="1" Type="I/O"/></Mcu>\n',
        ),
        (
            "pinmux_xml",
            "r9_xml_attr.xml",
            '<Mcu Package="QFN"><Pin Name="PA0" Position="1" Type="I/O" '
            'vendor_link="Source: /NDA Files/private.pdf"/></Mcu>\n',
        ),
        (
            "pinmux_csv",
            "r10_colon.csv",
            "pin_number,pin_name,notes\n1,VDD,Source:/Users/Alice Smith/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r10_noext.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files/noext\n",
        ),
        (
            "pinmux_csv",
            "r10_parens.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files (Rev A)/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r10_long.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files/private pin map revision A.pdf\n",
        ),
        (
            "pinmux_csv",
            "r10_unicode.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files/設計.pdf\n",
        ),
        (
            "pinmux_csv",
            "r10_nested.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files/private/secret\n",
        ),
        (
            "pinmux_csv",
            "r11_comma.csv",
            'pin_number,pin_name,notes\n1,VDD,"Source: /NDA, Inc/private.pdf"\n',
        ),
        (
            "pinmux_csv",
            "r11_apostrophe.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /O'Brien/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r11_nested_parens.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files (Rev A (draft))/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r12_clients_apos.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /Clients' Files/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r12_quoted_apos.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: '/O'Brien/private.pdf'\n",
        ),
        (
            "pinmux_csv",
            "r12_mid_double_slash.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /Users//alice/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r12_lead_double_slash.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: //Users/alice/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r12_semicolon_dir.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA; Inc/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r13_proj_a_b.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /Project A/B-private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r13_quoted_possessive.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: '/Clients' Files/private.pdf'\n",
        ),
        (
            "pinmux_csv",
            "r13_paren_slash.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /NDA Files (Rev A/B)/private.pdf\n",
        ),
        (
            "pinmux_xml",
            "r13_xml_pi.xml",
            '<?xml-stylesheet type="text/xsl" href="file:///Users/alice/private.xsl"?>\n'
            '<Mcu Package="QFN"><Pin Name="PA0" Position="1" Type="I/O"/></Mcu>\n',
        ),
        (
            "pinmux_xml",
            "r13_xml_doctype.xml",
            '<!DOCTYPE Mcu SYSTEM "file:///Users/alice/private.dtd">\n'
            '<Mcu Package="QFN"><Pin Name="PA0" Position="1" Type="I/O"/></Mcu>\n',
        ),
        (
            "pinmux_csv",
            "r14_paren_abs.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS (/Users/alice/private.pdf)\n",
        ),
        (
            "pinmux_xml",
            "r14_xml_paren_abs.xml",
            "<!-- Active low /CS (/Users/alice/private.pdf) -->\n"
            '<Mcu Package="QFN"><Pin Name="PA0" Position="1" Type="I/O"/></Mcu>\n',
        ),
        (
            "pinmux_csv",
            "r14_mid_abbrev.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: /Project I/O Files/private.pdf\n",
        ),
        (
            "pinmux_csv",
            "r14_quoted_possessive_trailing.csv",
            "pin_number,pin_name,notes\n1,VDD,Source: '/Clients' Files/private.pdf' (Bob's copy)\n",
        ),
    ]
    for fmt, fname, content in cases:
        fpath = tmp_path / fname
        fpath.write_text(content, encoding="utf-8")
        fsha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--package",
                    "QFN",
                    "--format",
                    fmt,
                    "--file",
                    str(fpath),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert res["ok"] is False, fname
        assert not global_blobs.exists(fsha), fname

    with Database(ctx["global_db_path"], read_only=True) as gdb:
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == (
            before_blobs
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pinmaps").fetchone()[0]) == (
            before_pinmaps
        )
        assert int(gdb.connection.execute("SELECT COUNT(*) FROM pin_records").fetchone()[0]) == (
            before_pins
        )

    # Benign long token after single slash and benign active-low/IO notations succeed cleanly.
    import time

    for pkg, fname, content in (
        (
            "QFN-LONG",
            "r11_benign_long.csv",
            f"pin_number,pin_name,notes\n1,VDD,Active low /{'A' * 64}\n",
        ),
        (
            "QFN-CS-COL",
            "r12_cs_io_col.csv",
            "pin_number,pin_name,notes,direction\n1,VDD,Active low /CS,I/O\n",
        ),
        (
            "QFN-CS-TXT",
            "r12_cs_io_txt.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS and I/O\n",
        ),
        (
            "QFN-CS-DOT",
            "r13_cs_io_dot.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS and I/O.\n",
        ),
        (
            "QFN-CS-RW",
            "r13_cs_rw_dot.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS and R/W.\n",
        ),
        (
            "QFN-CS-IO-HYPHEN",
            "r14_cs_io_enabled.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS and I/O-enabled\n",
        ),
        (
            "QFN-CS-SCL-SDA",
            "r14_cs_scl_sda.csv",
            "pin_number,pin_name,notes\n1,VDD,Active low /CS and SCL/SDA\n",
        ),
    ):
        fpath = tmp_path / fname
        fpath.write_text(content, encoding="utf-8")
        t0 = time.monotonic()
        ok_res = orjson.loads(
            runner.invoke(
                epf_app,
                [
                    "pinmap",
                    "import",
                    "BSS138W",
                    "--scope",
                    "global",
                    "--package",
                    pkg,
                    "--format",
                    "pinmux_csv",
                    "--file",
                    str(fpath),
                    "--project-root",
                    str(proj_root),
                    "--json",
                ],
            ).output
        )
        assert time.monotonic() - t0 < 2.0
        assert ok_res["ok"] is True, fname
