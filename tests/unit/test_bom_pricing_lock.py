"""Unit tests for M5 packaging-aware BOM pricing solver, build ladders & deterministic lockfiles."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import orjson
import pymupdf
import pytest

from epf.bom.lockfile import (
    build_bom_lockfile,
    compute_active_claims_sha256,
    compute_file_sha256,
    diff_bom_lockfiles,
    load_bom_lockfile,
    write_bom_lockfile,
)
from epf.bom.models import (
    BomAlternateRef,
    BomAuditReport,
    BomDocument,
    BomLine,
    BomLineAudit,
    BomSchemaError,
    ConstraintsDocument,
    OfferAllocation,
    PcbaFeeSchedule,
    PcbaProfile,
    RiskDomain,
    RiskFlag,
    RiskFlagCode,
    RiskSeverity,
    save_bom_yaml,
    save_constraints_yaml,
)
from epf.bom.pricing import (
    price_bom_ladder,
    price_bom_line,
    solve_offer_allocation,
)
from epf.core.db import Database, resolve_project_db_path
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.silicon_truth.nda import add_custom_part
from epf.silicon_truth.pinmap_models import PinDirection, PinMap, PinRecord
from epf.silicon_truth.pinmap_store import upsert_pinmap
from epf.sourcing.jlcpcb import JlcpcbCatalog, JlcpcbCatalogSyncer

FIXED_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def _make_part(
    db: Database,
    *,
    manufacturer_norm: str,
    manufacturer_display: str,
    mpn: str,
    base_key: str | None = None,
    package_code: str | None = None,
    category: str | None = None,
    scope: Scope = Scope.GLOBAL,
    is_custom_nda: bool = False,
    lifecycle_status: LifecycleStatus = LifecycleStatus.ACTIVE,
    openness_class: OpennessClass = OpennessClass.OPEN_NO_BLOB,
    ecad_readiness_summary: str | None = None,
) -> CanonicalPart:
    mpn_norm = mpn.strip().upper()
    part = CanonicalPart(
        manufacturer_norm=manufacturer_norm,
        manufacturer_display=manufacturer_display,
        mpn_norm=mpn_norm,
        mpn_display=mpn,
        base_electrical_key=base_key or f"{manufacturer_norm}:{mpn_norm}",
        package_code=package_code,
        category=category,
        scope=scope,
        is_custom_nda=is_custom_nda,
        lifecycle_status=lifecycle_status,
        openness_class_summary=openness_class,
        ecad_readiness_summary=ecad_readiness_summary,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    return db.upsert_part(part)


def _make_offer(
    part_id: str,
    *,
    provider: str = "digikey",
    sku: str = "DK-1",
    packaging: PackagingType = PackagingType.CT,
    moq: int = 1,
    order_multiple: int = 1,
    stock_qty: int = 10000,
    breaks: list[tuple[int, str]] | None = None,
    currency: str = "USD",
    reel_fee: str | None = None,
    pcba_tier: PcbaTier = PcbaTier.NONE,
    fetched_at: datetime = FIXED_NOW,
    ttl_seconds: int = 3600,
) -> DistributorOffer:
    raw_breaks = breaks if breaks is not None else [(1, "0.10")]
    return DistributorOffer(
        provider=provider,
        distributor_sku=sku,
        part_id=part_id,
        packaging_type=packaging,
        moq=moq,
        order_multiple=order_multiple,
        stock_qty=stock_qty,
        price_breaks=[
            PriceBreak(qty=q, unit_price=Decimal(p), currency=currency) for q, p in raw_breaks
        ],
        reel_fee=Decimal(reel_fee) if reel_fee is not None else None,
        pcba_tier=pcba_tier,
        fetched_at=fetched_at,
        ttl_seconds=ttl_seconds,
    )


def _create_mini_jlcpcb_catalog(tmp_path: Path) -> JlcpcbCatalog:
    """Create a tiny offline JLCPCB SQLite mirror via JlcpcbCatalogSyncer (zero network)."""
    import sqlite3

    upstream = tmp_path / "upstream_jlc.sqlite3"
    conn = sqlite3.connect(str(upstream))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta (key, value) VALUES ('format', 'source-db-v2')")
    conn.execute(
        """
        CREATE TABLE components (
            lcsc INTEGER PRIMARY KEY,
            mfr TEXT,
            package TEXT,
            stock INTEGER,
            price TEXT,
            attributes TEXT,
            category TEXT,
            subcategory TEXT,
            manufacturer TEXT,
            library_type TEXT,
            basic INTEGER,
            preferred INTEGER,
            description TEXT,
            datasheet TEXT,
            attrition TEXT,
            last_update INTEGER
        )
        """
    )
    rows = [
        (
            15525,
            "RC0402FR-0710KL",
            "0402",
            500000,
            "1-99:0.0021,100-999:0.0017,1000-:0.0011",
            '{"Resistance":"10kΩ","Tolerance":"±1%"}',
            "Resistors",
            "Chip Resistor - Surface Mount",
            "YAGEO",
            "base",
            1,
            0,
            "10kΩ ±1% 62.5mW 0402",
            "",
            '{"minPurchaseNum":10,"leastNumber":10}',
            int(FIXED_NOW.timestamp()),
        ),
        (
            20001,
            "CL05A106MQ5NUNC",
            "0402",
            200000,
            "1-99:0.0120,100-999:0.0085,1000-:0.0060",
            '{"Capacitance":"10uF","Voltage Rated":"6.3V"}',
            "Capacitors",
            "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            "Samsung Electro-Mechanics",
            "expand",
            0,
            1,
            "10uF 6.3V X5R 0402",
            "",
            '{"minPurchaseNum":5,"leastNumber":5}',
            int(FIXED_NOW.timestamp()),
        ),
        (
            30002,
            "TPS62840YBGR",
            "DSBGA-6",
            50000,
            "1-9:1.8500,10-99:1.5000,100-:1.1200",
            "{}",
            "Power Management (PMIC)",
            "DC-DC Converters",
            "Texas Instruments",
            "expand",
            0,
            0,
            "60nA Iq Buck Converter",
            "",
            '{"minPurchaseNum":1,"leastNumber":1}',
            int(FIXED_NOW.timestamp()),
        ),
    ]
    conn.executemany(
        "INSERT INTO components VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()

    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"
    syncer = JlcpcbCatalogSyncer(catalog_path=catalog_path)
    syncer.sync_catalog(source_file=upstream, now=FIXED_NOW)
    return JlcpcbCatalog(catalog_path=catalog_path)


def test_solve_offer_allocation_all_packaging_types_exact_decimal() -> None:
    # 1. Cut Tape (CT) with sub-cent passive precision ($0.0017 -> no float drift!)
    ct_offer = _make_offer(
        "p1",
        sku="DK-CT",
        packaging=PackagingType.CT,
        moq=1,
        order_multiple=1,
        stock_qty=5000,
        breaks=[(1, "0.0025"), (100, "0.0017"), (1000, "0.0013")],
    )
    ct_alloc = solve_offer_allocation(
        ct_offer,
        mpn="RC0402FR-0710KL",
        manufacturer_norm="yageo",
        required_qty=123,
        now=FIXED_NOW,
    )
    assert ct_alloc is not None
    assert ct_alloc.order_qty == 123
    assert ct_alloc.excess_qty == 0
    assert ct_alloc.unit_price == Decimal("0.0017")
    assert ct_alloc.parts_cost == Decimal("0.2091")  # exact: 123 * 0.0017
    assert ct_alloc.reel_fee == Decimal("0")
    assert ct_alloc.total_outlay == Decimal("0.2091")
    assert ct_alloc.is_stale is False

    # 2. Digi-Reel (DKR) adds exact reel_fee
    dkr_offer = _make_offer(
        "p1",
        sku="DK-DKR",
        packaging=PackagingType.DKR,
        moq=1,
        order_multiple=1,
        stock_qty=5000,
        breaks=[(1, "0.0025"), (100, "0.0017")],
        reel_fee="7.00",
    )
    dkr_alloc = solve_offer_allocation(
        dkr_offer,
        mpn="RC0402FR-0710KL",
        manufacturer_norm="yageo",
        required_qty=123,
        now=FIXED_NOW,
    )
    assert dkr_alloc is not None
    assert dkr_alloc.parts_cost == Decimal("0.2091")
    assert dkr_alloc.reel_fee == Decimal("7.00")
    assert dkr_alloc.total_outlay == Decimal("7.2091")

    # 3. Tape & Reel (TR): rounds up to moq and order_multiple
    tr_offer = _make_offer(
        "p1",
        sku="DK-TR",
        packaging=PackagingType.TR,
        moq=3000,
        order_multiple=3000,
        stock_qty=9000,
        breaks=[(3000, "0.0011"), (6000, "0.0009")],
    )
    tr_alloc_small = solve_offer_allocation(
        tr_offer,
        mpn="RC0402FR-0710KL",
        manufacturer_norm="yageo",
        required_qty=15,
        now=FIXED_NOW,
    )
    assert tr_alloc_small is not None
    assert tr_alloc_small.order_qty == 3000
    assert tr_alloc_small.excess_qty == 2985
    assert tr_alloc_small.unit_price == Decimal("0.0011")
    assert tr_alloc_small.parts_cost == Decimal("3.3000")
    assert tr_alloc_small.total_outlay == Decimal("3.3000")

    tr_alloc_two_reels = solve_offer_allocation(
        tr_offer,
        mpn="RC0402FR-0710KL",
        manufacturer_norm="yageo",
        required_qty=3001,
        now=FIXED_NOW,
    )
    assert tr_alloc_two_reels is not None
    assert tr_alloc_two_reels.order_qty == 6000
    assert tr_alloc_two_reels.excess_qty == 2999
    assert tr_alloc_two_reels.unit_price == Decimal("0.0009")
    assert tr_alloc_two_reels.parts_cost == Decimal("5.4000")

    # Insufficient stock for rounded-up order_qty returns None by default
    assert (
        solve_offer_allocation(
            tr_offer,
            mpn="RC0402FR-0710KL",
            manufacturer_norm="yageo",
            required_qty=6001,  # rounds to 9000 -> ok
            now=FIXED_NOW,
        )
        is not None
    )
    assert (
        solve_offer_allocation(
            tr_offer,
            mpn="RC0402FR-0710KL",
            manufacturer_norm="yageo",
            required_qty=9001,  # rounds to 12000 > stock 9000 -> None
            now=FIXED_NOW,
        )
        is None
    )

    # 4. TUBE, TRAY, BULK with non-1 order multiples & staleness detection
    tube_offer = _make_offer(
        "p2",
        sku="MS-TUBE",
        provider="mouser",
        packaging=PackagingType.TUBE,
        moq=25,
        order_multiple=25,
        stock_qty=500,
        breaks=[(25, "0.42"), (100, "0.35")],
        fetched_at=FIXED_NOW - timedelta(hours=2),
        ttl_seconds=3600,
    )
    tube_alloc = solve_offer_allocation(
        tube_offer,
        mpn="LM358DR",
        manufacturer_norm="texas_instruments",
        required_qty=30,
        now=FIXED_NOW,
    )
    assert tube_alloc is not None
    assert tube_alloc.order_qty == 50
    assert tube_alloc.excess_qty == 20
    assert tube_alloc.parts_cost == Decimal("21.00")
    assert tube_alloc.is_stale is True

    tray_offer = _make_offer(
        "p3",
        sku="DK-TRAY",
        packaging=PackagingType.TRAY,
        moq=90,
        order_multiple=90,
        stock_qty=900,
        breaks=[(90, "4.15"), (270, "3.80")],
    )
    tray_alloc = solve_offer_allocation(
        tray_offer, mpn="SOC-BGA", manufacturer_norm="rockchip", required_qty=100, now=FIXED_NOW
    )
    assert tray_alloc is not None
    assert tray_alloc.order_qty == 180
    assert tray_alloc.parts_cost == Decimal("747.00")

    bulk_offer = _make_offer(
        "p4",
        sku="DK-BULK",
        packaging=PackagingType.BULK,
        moq=10,
        order_multiple=5,
        stock_qty=100,
        breaks=[(10, "0.1234")],
    )
    bulk_alloc = solve_offer_allocation(
        bulk_offer, mpn="HDR-2X5", manufacturer_norm="molex", required_qty=11, now=FIXED_NOW
    )
    assert bulk_alloc is not None
    assert bulk_alloc.order_qty == 15
    assert bulk_alloc.parts_cost == Decimal("1.8510")

    # All price breaks > order_qty returns None
    high_break_offer = _make_offer(
        "p5", sku="DK-BAD", moq=1, order_multiple=1, stock_qty=100, breaks=[(50, "0.10")]
    )
    assert (
        solve_offer_allocation(
            high_break_offer, mpn="X", manufacturer_norm="y", required_qty=5, now=FIXED_NOW
        )
        is None
    )


def test_attrition_applied_before_moq_rounding_for_0402_0805_and_bga(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        p0402 = _make_part(
            db,
            manufacturer_norm="yageo",
            manufacturer_display="YAGEO",
            mpn="R0402-10K",
            package_code="0402",
        )
        # MOQ=25, multiple=25:
        # build_qty=5, qty_per_board=4 -> base=20; 0402 attrition=max(ceil(1),10)=10 -> required=30
        # Rounded to multiple 25 -> order_qty = 50 (NOT 25, proving attrition runs before MOQ!).
        db.upsert_offer(
            _make_offer(
                p0402.part_id,
                sku="DK-0402",
                packaging=PackagingType.CT,
                moq=25,
                order_multiple=25,
                stock_qty=10000,
                breaks=[(1, "0.0020"), (50, "0.0017")],
            )
        )

        p0805 = _make_part(
            db,
            manufacturer_norm="yageo",
            manufacturer_display="YAGEO",
            mpn="R0805-1K",
            package_code="0805",
        )
        # build_qty=5, qty_per_board=2 -> base=10; 0805 attrition=+2% min 2 -> 2 -> required=12
        # multiple=10 -> order_qty=20
        db.upsert_offer(
            _make_offer(
                p0805.part_id,
                sku="DK-0805",
                packaging=PackagingType.CT,
                moq=10,
                order_multiple=10,
                stock_qty=10000,
                breaks=[(10, "0.0050")],
            )
        )

        pbga = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn="IC-BGA144",
            package_code="UFBGA-144",
        )
        # build_qty=5, qty_per_board=1 -> base=5; BGA attrition=0 -> required=5 -> order_qty=5
        db.upsert_offer(
            _make_offer(
                pbga.part_id,
                sku="DK-BGA",
                packaging=PackagingType.TRAY,
                moq=1,
                order_multiple=1,
                stock_qty=1000,
                breaks=[(1, "5.25")],
            )
        )

        r0402_tier = price_bom_line(
            BomLine(refdes=["R1", "R2", "R3", "R4"], mpn="R0402-10K", package_code="0402"),
            5,
            global_db=db,
            now=FIXED_NOW,
        )
        assert r0402_tier.base_qty == 20
        assert r0402_tier.attrition_qty == 10
        assert r0402_tier.required_qty == 30
        assert r0402_tier.allocation is not None
        assert r0402_tier.allocation.order_qty == 50
        assert r0402_tier.allocation.unit_price == Decimal("0.0017")
        assert r0402_tier.amortized_per_board == Decimal("0.0068")  # 4 * 0.0017
        assert r0402_tier.total_outlay == Decimal("0.0850")  # 50 * 0.0017

        r0805_tier = price_bom_line(
            BomLine(refdes=["R5", "R6"], mpn="R0805-1K", package_code="0805"),
            5,
            global_db=db,
            now=FIXED_NOW,
        )
        assert r0805_tier.base_qty == 10
        assert r0805_tier.attrition_qty == 2
        assert r0805_tier.required_qty == 12
        assert r0805_tier.allocation is not None
        assert r0805_tier.allocation.order_qty == 20

        bga_tier = price_bom_line(
            BomLine(refdes=["U1"], mpn="IC-BGA144", package_code="UFBGA-144"),
            5,
            global_db=db,
            now=FIXED_NOW,
        )
        assert bga_tier.base_qty == 5
        assert bga_tier.attrition_qty == 0
        assert bga_tier.required_qty == 5
        assert bga_tier.allocation is not None
        assert bga_tier.allocation.order_qty == 5
    finally:
        db.close()


def test_jlcpcb_pcba_feeder_fees_basic_preferred_extended(tmp_path: Path) -> None:
    catalog = _create_mini_jlcpcb_catalog(tmp_path)
    bom = BomDocument(
        project_name="pcba-fee-test",
        lines=[
            BomLine(refdes=["R1"], mpn="RC0402FR-0710KL", package_code="0402"),  # basic ($0)
            BomLine(refdes=["C1"], mpn="CL05A106MQ5NUNC", package_code="0402"),  # preferred ($0)
            BomLine(refdes=["U1"], mpn="TPS62840YBGR", package_code="DSBGA-6"),  # extended ($3)
            BomLine(refdes=["TP1"], mpn="DNP-PART", dnp=True),  # DNP ($0)
        ],
    )

    report_jlc = price_bom_ladder(
        bom,
        build_quantities=[5],
        jlcpcb_catalog=catalog,
        pcba_profile=PcbaProfile.JLCPCB,
        fee_schedule=PcbaFeeSchedule(),
        now=FIXED_NOW,
    )
    tier_jlc = report_jlc.tiers[0]
    by_id = {lt.line_id: lt for lt in tier_jlc.lines}

    assert by_id["R1"].allocation is not None
    assert by_id["R1"].allocation.pcba_tier == PcbaTier.BASIC
    assert by_id["R1"].allocation.pcba_feeder_fee == Decimal("0")

    assert by_id["C1"].allocation is not None
    assert by_id["C1"].allocation.pcba_tier == PcbaTier.PREFERRED
    assert by_id["C1"].allocation.pcba_feeder_fee == Decimal("0")

    assert by_id["U1"].allocation is not None
    assert by_id["U1"].allocation.pcba_tier == PcbaTier.EXTENDED
    assert by_id["U1"].allocation.pcba_feeder_fee == Decimal("3.00")

    assert by_id["TP1"].dnp is True
    assert by_id["TP1"].total_outlay == Decimal("0")
    assert by_id["TP1"].unpriced is False

    assert tier_jlc.total_pcba_feeder_fees == Decimal("3.00")
    assert tier_jlc.total_cash_outlay == (
        tier_jlc.total_parts_cost + tier_jlc.total_reel_fees + Decimal("3.00")
    )

    # With PcbaProfile.NONE, feeder fee is $0 even for extended JLCPCB parts.
    report_none = price_bom_ladder(
        bom,
        build_quantities=[5],
        jlcpcb_catalog=catalog,
        pcba_profile=PcbaProfile.NONE,
        now=FIXED_NOW,
    )
    assert report_none.tiers[0].total_pcba_feeder_fees == Decimal("0")
    assert report_jlc.tiers[0].total_cash_outlay - report_none.tiers[
        0
    ].total_cash_outlay == Decimal("3.00")


def test_build_ladder_stock_cliff_moq_penalty_alternate_fallback_and_amortized_vs_outlay(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        # Line 1 (C1,C2): TR-only passive with MOQ=3000 -> severe MOQ_PENALTY at qty=5,
        # dramatically exposing amortized_per_board vs actual cash outlay!
        p_tr = _make_part(
            db,
            manufacturer_norm="murata",
            manufacturer_display="Murata",
            mpn="GRM155R60J106ME15D",
            package_code="0402",
        )
        db.upsert_offer(
            _make_offer(
                p_tr.part_id,
                sku="DK-MLCC-TR",
                packaging=PackagingType.TR,
                moq=3000,
                order_multiple=3000,
                stock_qty=50000,
                breaks=[(3000, "0.0120"), (9000, "0.0095"), (21000, "0.0070")],
            )
        )

        # Line 2 (U1): Stock cliff at 1,000 (only 500 in stock, no alternate).
        p_cliff = _make_part(
            db,
            manufacturer_norm="bosch_sensortec",
            manufacturer_display="Bosch",
            mpn="BMI270",
            package_code="LGA-14",
        )
        db.upsert_offer(
            _make_offer(
                p_cliff.part_id,
                sku="DK-BMI270",
                packaging=PackagingType.CT,
                moq=1,
                order_multiple=1,
                stock_qty=500,
                breaks=[(1, "2.50"), (100, "2.10")],
            )
        )

        # Line 3 (U2): Primary runs out at 1,000 (stock=200), approved alternate covers 10,000+!
        p_prim = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="TI",
            mpn="TPS62840-PRIM",
            package_code="DSBGA-6",
        )
        db.upsert_offer(
            _make_offer(
                p_prim.part_id,
                sku="DK-PRIM",
                packaging=PackagingType.CT,
                moq=1,
                order_multiple=1,
                stock_qty=200,
                breaks=[(1, "1.20"), (100, "1.00")],
            )
        )
        p_alt = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="TI",
            mpn="TPS62840-ALT",
            package_code="DSBGA-6",
        )
        db.upsert_offer(
            _make_offer(
                p_alt.part_id,
                sku="MS-ALT",
                provider="mouser",
                packaging=PackagingType.TR,
                moq=100,
                order_multiple=100,
                stock_qty=25000,
                breaks=[(100, "1.05"), (1000, "0.85"), (10000, "0.65")],
            )
        )

        bom = BomDocument(
            project_name="open-phone-ladder",
            default_build_quantities=[5, 100, 1000, 10000],
            lines=[
                BomLine(refdes=["C1", "C2"], mpn="GRM155R60J106ME15D", package_code="0402"),
                BomLine(refdes=["U1"], mpn="BMI270", package_code="LGA-14"),
                BomLine(
                    refdes=["U2"],
                    mpn="TPS62840-PRIM",
                    package_code="DSBGA-6",
                    approved_alternates=[BomAlternateRef(mpn="TPS62840-ALT", manufacturer="TI")],
                ),
            ],
        )

        report = price_bom_ladder(bom, global_db=db, now=FIXED_NOW)
        tiers = {t.build_qty: t for t in report.tiers}
        assert list(tiers.keys()) == [5, 100, 1000, 10000]

        # At qty=5: C1,C2 triggers MOQ_PENALTY; amortized per-board ($0.024) << cash outlay ($36.00)
        t5 = tiers[5]
        t5_lines = {lt.line_id: lt for lt in t5.lines}
        assert "C1,C2" in t5.moq_penalty_lines
        assert t5_lines["C1,C2"].has_moq_penalty is True
        assert t5_lines["C1,C2"].amortized_per_board == Decimal("0.0240")
        assert t5_lines["C1,C2"].total_outlay == Decimal("36.0000")
        assert t5.outlay_per_board > t5.amortized_per_board
        assert t5.stock_cliff_lines == []
        assert t5_lines["U2"].selected_mpn == "TPS62840-PRIM"
        assert t5_lines["U2"].allocation is not None
        assert t5_lines["U2"].allocation.used_alternate is False

        # At qty=100: all primary parts still in stock
        t100 = tiers[100]
        assert t100.stock_cliff_lines == []
        assert t100.unpriced_lines == []

        # At qty=1,000: U1 hits STOCK_CLIFF (unpriced), U2 falls back to TPS62840-ALT + STOCK_CLIFF
        t1000 = tiers[1000]
        t1000_lines = {lt.line_id: lt for lt in t1000.lines}
        assert "U1" in t1000.stock_cliff_lines
        assert "U1" in t1000.unpriced_lines
        assert t1000_lines["U1"].has_stock_cliff is True
        assert t1000_lines["U1"].in_stock is False

        assert "U2" in t1000.stock_cliff_lines
        assert "U2" not in t1000.unpriced_lines
        assert t1000_lines["U2"].in_stock is True
        assert t1000_lines["U2"].selected_mpn == "TPS62840-ALT"
        assert t1000_lines["U2"].allocation is not None
        assert t1000_lines["U2"].allocation.used_alternate is True
        assert t1000_lines["U2"].allocation.unit_price == Decimal("0.85")

        # At qty=10,000: U1 still cliff/unpriced, U2 still uses alternate at 10k break ($0.65)
        t10000 = tiers[10000]
        t10000_lines = {lt.line_id: lt for lt in t10000.lines}
        assert "U1" in t10000.stock_cliff_lines
        assert t10000_lines["U2"].allocation is not None
        assert t10000_lines["U2"].allocation.unit_price == Decimal("0.65")
        assert t10000_lines["U2"].allocation.used_alternate is True
    finally:
        db.close()


def test_readonly_project_overlay_zero_global_writes_and_zero_nda_path_leakage(
    tmp_path: Path,
) -> None:
    global_db_path = tmp_path / "global" / "kb.sqlite"
    global_db = Database(global_db_path)
    global_db.migrate()

    # Seed one normal public part in global DB.
    pub_part = _make_part(
        global_db,
        manufacturer_norm="yageo",
        manufacturer_display="YAGEO",
        mpn="RC0402-10K",
        package_code="0402",
        ecad_readiness_summary="ready",
    )
    global_db.upsert_offer(
        _make_offer(
            pub_part.part_id,
            sku="DK-10K",
            stock_qty=50000,
            breaks=[(1, "0.0020"), (100, "0.0015")],
        )
    )
    global_db.close()

    # Create a confidential project-scoped NDA part using add_custom_part (writes ONLY to .epf/).
    project_root = tmp_path / "secret_phone_project"
    project_root.mkdir()
    nda_pdf = tmp_path / "private_vendor_docs" / "secret_modem_x99_nda.pdf"
    nda_pdf.parent.mkdir(parents=True)
    opener: Any = pymupdf.open
    doc = opener()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 72), "MODEM-X99 CONFIDENTIAL\nSupply Voltage: 3.8 V\n", fontsize=11)
    doc.save(str(nda_pdf))
    doc.close()

    added = add_custom_part(
        project_root,
        manufacturer="Secret RF Corp",
        mpn="MODEM-X99",
        datasheet_path=nda_pdf,
        category="rf_frontend",
        package_code="LGA-144",
        scope=Scope.PROJECT,
    )
    proj_db_path = resolve_project_db_path(project_root)

    # Add a confidential quote, spec claim (with a private local file_path!), and pinmap to .epf/.
    with Database(proj_db_path) as proj_db_rw:
        proj_db_rw.upsert_offer(
            _make_offer(
                added.part.part_id,
                provider="direct_vendor",
                sku="NDA-QUOTE-01",
                packaging=PackagingType.TRAY,
                moq=10,
                order_multiple=10,
                stock_qty=500,
                breaks=[(10, "18.50"), (100, "14.25")],
            )
        )
        proj_db_rw.insert_claim(
            SpecClaim(
                scope=Scope.PROJECT,
                subject_key=added.part.base_electrical_key,
                package_code="LGA-144",
                attr_key="v_dd_nominal_v",
                value_type=ValueType.SCALAR,
                value_json={"value": 3.8, "unit": "V"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(
                    source_doc_sha256=added.part.primary_datasheet_sha256,
                    page_num=1,
                    file_path=str(nda_pdf),  # Private path that MUST NOT leak to bom.lock.json!
                ),
                verbatim_quote="Supply Voltage: 3.8 V",
                extractor_id="agent-tier2",
                verification_status=VerificationStatus.CROSS_CHECKED,
            )
        )
        upsert_pinmap(
            proj_db_rw,
            PinMap(
                scope=Scope.PROJECT,
                base_electrical_key=added.part.base_electrical_key,
                package_code="LGA-144",
                pin_count=2,
                primary_source_tier=SourceTier.DATASHEET_VERIFIED,
                source_doc_sha256=added.part.primary_datasheet_sha256,
                verification_status=VerificationStatus.CROSS_CHECKED,
                pins=[
                    PinRecord(
                        pin_number="1",
                        ball_coord="A1",
                        pin_name="VBAT_RF",
                        direction=PinDirection.POWER_IN,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                    PinRecord(
                        pin_number="2",
                        ball_coord="A2",
                        pin_name="GND",
                        direction=PinDirection.POWER_IN,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                ],
            ),
        )

    bom = BomDocument(
        project_name="open-phone-nda",
        lines=[
            BomLine(refdes=["R1"], mpn="RC0402-10K", package_code="0402"),
            BomLine(
                refdes=["U99"],
                mpn="MODEM-X99",
                manufacturer="Secret RF Corp",
                package_code="LGA-144",
                scope=Scope.PROJECT,
            ),
        ],
    )
    bom_path = project_root / "bom.yaml"
    save_bom_yaml(bom, bom_path)

    # Open global_db in strict SQLite READ-ONLY mode! Any write attempt would immediately raise!
    with (
        Database(global_db_path, read_only=True) as ro_global_db,
        Database(proj_db_path, read_only=True) as ro_project_db,
    ):
        pricing = price_bom_ladder(
            bom,
            build_quantities=[5, 100],
            global_db=ro_global_db,
            project_db=ro_project_db,
            now=FIXED_NOW,
        )
        t5_lines = {lt.line_id: lt for lt in pricing.tiers[0].lines}
        assert t5_lines["U99"].in_stock is True
        assert t5_lines["U99"].allocation is not None
        assert t5_lines["U99"].allocation.order_qty == 10
        assert t5_lines["U99"].total_outlay == Decimal("185.00")

        lockfile = build_bom_lockfile(
            bom,
            pricing=pricing,
            bom_path=bom_path,
            global_db=ro_global_db,
            project_db=ro_project_db,
            locked_at=FIXED_NOW,
        )

    # Verify global DB still has zero NDA rows.
    with Database(global_db_path, read_only=True) as check_global:
        row = check_global.connection.execute(
            "SELECT COUNT(*) AS n FROM parts WHERE mpn_norm = 'MODEM-X99'"
        ).fetchone()
        assert row is not None and int(row["n"]) == 0

    lock_path = project_root / "bom.lock.json"
    write_bom_lockfile(lockfile, lock_path)
    raw_json = lock_path.read_text(encoding="utf-8")

    # Zero private local paths anywhere in bom.lock.json!
    assert str(tmp_path) not in raw_json
    assert str(nda_pdf) not in raw_json
    assert ".epf/blobs" not in raw_json
    assert ".epf/local.sqlite" not in raw_json
    assert "private_vendor_docs" not in raw_json
    assert "secret_modem_x99_nda.pdf" not in raw_json

    nda_line = next(ln for ln in lockfile.lines if ln.line_id == "U99")
    assert nda_line.scope == Scope.PROJECT
    assert nda_line.is_custom_nda is True
    assert nda_line.active_claims_sha256 is not None
    assert nda_line.pinmap_content_hash is not None


def test_lockfile_deterministic_bytes_roundtrip_and_errors(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        p1 = _make_part(
            db,
            manufacturer_norm="yageo",
            manufacturer_display="YAGEO",
            mpn="RC0402-10K",
            package_code="0402",
        )
        db.upsert_offer(
            _make_offer(p1.part_id, sku="DK-1", breaks=[(1, "0.0020"), (100, "0.0017")])
        )
        p2 = _make_part(
            db,
            manufacturer_norm="bosch_sensortec",
            manufacturer_display="Bosch",
            mpn="BMI270",
            package_code="LGA-14",
        )
        db.upsert_offer(_make_offer(p2.part_id, sku="DK-2", breaks=[(1, "2.50"), (100, "2.10")]))

        # Two BOMs with reversed line order must emit byte-for-byte identical lockfiles!
        bom_a = BomDocument(
            project_name="det-test",
            lines=[
                BomLine(refdes=["U1"], mpn="BMI270", package_code="LGA-14"),
                BomLine(refdes=["R1"], mpn="RC0402-10K", package_code="0402"),
            ],
        )
        bom_b = BomDocument(
            project_name="det-test",
            lines=[
                BomLine(refdes=["R1"], mpn="RC0402-10K", package_code="0402"),
                BomLine(refdes=["U1"], mpn="BMI270", package_code="LGA-14"),
            ],
        )
        constraints = ConstraintsDocument(openness_policy="open-phone-strict")
        bom_path = tmp_path / "bom.yaml"
        c_path = tmp_path / "constraints.yaml"
        save_bom_yaml(bom_a, bom_path)
        save_constraints_yaml(constraints, c_path)

        pricing_a = price_bom_ladder(bom_a, build_quantities=[5, 100], global_db=db, now=FIXED_NOW)
        pricing_b = price_bom_ladder(bom_b, build_quantities=[5, 100], global_db=db, now=FIXED_NOW)

        lock_a = build_bom_lockfile(
            bom_a,
            pricing=pricing_a,
            bom_path=bom_path,
            constraints_path=c_path,
            global_db=db,
            locked_at=FIXED_NOW,
        )
        lock_b = build_bom_lockfile(
            bom_b,
            pricing=pricing_b,
            bom_path=bom_path,
            constraints_path=c_path,
            global_db=db,
            locked_at=FIXED_NOW,
        )

        path_a = tmp_path / "a.lock.json"
        path_b = tmp_path / "b.lock.json"
        write_bom_lockfile(lock_a, path_a)
        write_bom_lockfile(lock_b, path_b)

        bytes_a = path_a.read_bytes()
        bytes_b = path_b.read_bytes()
        assert bytes_a == bytes_b
        assert lock_a.bom_sha256 == compute_file_sha256(bom_path)
        assert lock_a.constraints_sha256 == compute_file_sha256(c_path)
        assert [ln.line_id for ln in lock_a.lines] == ["R1", "U1"]

        # Exact roundtrip via load_bom_lockfile
        reloaded = load_bom_lockfile(path_a)
        assert reloaded == lock_a
        assert reloaded.tier_totals_amortized["5"] == lock_a.tier_totals_amortized["5"]

        # Error cases raise BomSchemaError
        with pytest.raises(BomSchemaError):
            load_bom_lockfile(tmp_path / "missing.lock.json")

        corrupt = tmp_path / "corrupt.lock.json"
        corrupt.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(BomSchemaError):
            load_bom_lockfile(corrupt)

        bad_schema = tmp_path / "bad_schema.lock.json"
        bad_schema.write_bytes(orjson.dumps({"schema_version": "wrong.v99"}))
        with pytest.raises(BomSchemaError):
            load_bom_lockfile(bad_schema)
    finally:
        db.close()


def test_compute_active_claims_sha256_excludes_volatile_fields_and_order() -> None:
    c1 = SpecClaim(
        claim_id="id-aaa",
        subject_key="yageo:RC0402",
        attr_key="resistance_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 10000.0, "unit": "ohm"},
        conditions_json={"temp_c": "25 C"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        source_ref=SourceRef(file_path="/private/path/a.pdf", page_num=1),
        extractor_id="ext-1",
        verification_status=VerificationStatus.CROSS_CHECKED,
        created_at=FIXED_NOW,
    )
    c2 = SpecClaim(
        claim_id="id-bbb",
        subject_key="yageo:RC0402",
        attr_key="power_w",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.0625, "unit": "W"},
        conditions_json={},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="digikey"),
        extractor_id="ext-2",
        verification_status=VerificationStatus.UNVERIFIED,
        created_at=FIXED_NOW,
    )
    superseded = SpecClaim(
        claim_id="id-old",
        subject_key="yageo:RC0402",
        attr_key="power_w",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.1, "unit": "W"},
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        source_ref=SourceRef(provider="est"),
        extractor_id="est",
        superseded_by="id-bbb",
    )

    c1_reordered = c1.model_copy(
        update={
            "claim_id": "id-zzz",
            "created_at": FIXED_NOW + timedelta(days=3),
            "source_ref": SourceRef(file_path="/other/secret/b.pdf", page_num=9),
        }
    )

    h1 = compute_active_claims_sha256([c1, c2, superseded])
    h2 = compute_active_claims_sha256([c2, c1_reordered])
    assert h1 is not None
    assert h1 == h2

    # Changing verification_status or value changes hash
    c1_changed = c1.model_copy(update={"verification_status": VerificationStatus.HUMAN_VERIFIED})
    assert compute_active_claims_sha256([c1_changed, c2]) != h1
    assert compute_active_claims_sha256([superseded]) is None


def test_diff_bom_lockfiles_detects_all_changes_and_breaking_rules(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        p_r = _make_part(
            db,
            manufacturer_norm="yageo",
            manufacturer_display="YAGEO",
            mpn="R10K",
            package_code="0402",
        )
        db.upsert_offer(
            _make_offer(p_r.part_id, sku="DK-R", breaks=[(1, "0.0020"), (100, "0.0017")])
        )
        p_u = _make_part(
            db,
            manufacturer_norm="bosch",
            manufacturer_display="Bosch",
            mpn="BMI270",
            package_code="LGA-14",
        )
        db.upsert_offer(_make_offer(p_u.part_id, sku="DK-U", breaks=[(1, "2.50"), (100, "2.10")]))

        bom_old = BomDocument(
            project_name="diff-test",
            lines=[
                BomLine(refdes=["R1"], mpn="R10K", package_code="0402"),
                BomLine(refdes=["U1"], mpn="BMI270", package_code="LGA-14"),
                BomLine(refdes=["U2"], mpn="LEGACY-IC", package_code="SOIC-8"),
            ],
        )
        pricing_old = price_bom_ladder(
            bom_old, build_quantities=[5, 100], global_db=db, now=FIXED_NOW
        )
        audit_old = BomAuditReport(
            project_name="diff-test",
            lines=[
                BomLineAudit(
                    line_id="R1",
                    refdes=["R1"],
                    mpn="R10K",
                    verdict=ConstraintVerdict.PASS,
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    lifecycle_status=LifecycleStatus.ACTIVE,
                ),
                BomLineAudit(
                    line_id="U1",
                    refdes=["U1"],
                    mpn="BMI270",
                    verdict=ConstraintVerdict.PASS,
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    lifecycle_status=LifecycleStatus.ACTIVE,
                ),
                BomLineAudit(
                    line_id="U2",
                    refdes=["U2"],
                    mpn="LEGACY-IC",
                    verdict=ConstraintVerdict.PASS,
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    lifecycle_status=LifecycleStatus.ACTIVE,
                ),
            ],
        )
        old_lock = build_bom_lockfile(
            bom_old, pricing=pricing_old, audit=audit_old, global_db=db, locked_at=FIXED_NOW
        )

        # Identical lockfiles -> zero changes
        same_diff = diff_bom_lockfiles(old_lock, old_lock)
        assert same_diff.has_changes is False
        assert same_diff.has_breaking_changes is False
        assert same_diff.entries == []
        assert same_diff.total_deltas_amortized == {"5": Decimal("0"), "100": Decimal("0")}

        # Non-breaking price + claim hash update -> has_changes=True, has_breaking_changes=False
        r1_old = next(ln for ln in old_lock.lines if ln.line_id == "R1")
        r1_pricier = r1_old.model_copy(
            update={
                "active_claims_sha256": "a" * 64,
                "tier_amortized_per_board": {"5": Decimal("0.0025"), "100": Decimal("0.0019")},
                "tier_cash_outlay": {"5": Decimal("0.0375"), "100": Decimal("0.2090")},
            }
        )
        non_breaking_lock = old_lock.model_copy(
            update={
                "locked_at": FIXED_NOW + timedelta(hours=1),
                "tier_totals_amortized": {
                    "5": old_lock.tier_totals_amortized["5"] + Decimal("0.0005"),
                    "100": old_lock.tier_totals_amortized["100"] + Decimal("0.0002"),
                },
                "tier_totals_outlay": {
                    "5": old_lock.tier_totals_outlay["5"] + Decimal("0.0075"),
                    "100": old_lock.tier_totals_outlay["100"] + Decimal("0.0220"),
                },
                "lines": [r1_pricier if ln.line_id == "R1" else ln for ln in old_lock.lines],
            }
        )
        nb_diff = diff_bom_lockfiles(old_lock, non_breaking_lock)
        assert nb_diff.has_changes is True
        assert nb_diff.has_breaking_changes is False
        assert {e.kind for e in nb_diff.entries} == {"price_changed", "claim_hash_changed"}
        assert nb_diff.total_deltas_amortized["5"] == Decimal("0.0005")
        assert nb_diff.total_deltas_outlay["5"] == Decimal("0.0075")

        # Breaking changes: removed U2, MPN/verdict/pinmap/openness/lifecycle/error-flag on U1,
        # plus added C1 (non-breaking).
        u1_old = next(ln for ln in old_lock.lines if ln.line_id == "U1")
        u1_broken = u1_old.model_copy(
            update={
                "mpn": "BMI270-REV2",
                "verdict": ConstraintVerdict.FAIL,
                "pinmap_content_hash": "b" * 64,
                "openness_class": OpennessClass.NDA_LOCKED,
                "lifecycle_status": LifecycleStatus.NRND,
                "risk_flags": [RiskFlagCode.CONSTRAINT_FAIL.value],
            }
        )
        c1_added = r1_old.model_copy(
            update={"line_id": "C1", "refdes": ["C1"], "mpn": "CL05A106MQ5NUNC"}
        )
        broken_lock = old_lock.model_copy(
            update={
                "locked_at": FIXED_NOW + timedelta(hours=2),
                "lines": [c1_added, r1_old, u1_broken],  # U2 removed
            }
        )

        # Also verify audit risk flags flow into build_bom_lockfile cleanly
        audit_with_flag = BomAuditReport(
            project_name="diff-test",
            lines=[
                BomLineAudit(
                    line_id="U1",
                    refdes=["U1"],
                    mpn="BMI270",
                    verdict=ConstraintVerdict.FAIL,
                    openness_class=OpennessClass.OPEN_NO_BLOB,
                    lifecycle_status=LifecycleStatus.ACTIVE,
                    risk_flags=[
                        RiskFlag(
                            code=RiskFlagCode.CONSTRAINT_FAIL,
                            domain=RiskDomain.ELECTRICAL,
                            severity=RiskSeverity.ERROR,
                            message="Height exceeded",
                            line_id="U1",
                            refdes=["U1"],
                            mpn="BMI270",
                        )
                    ],
                )
            ],
        )
        flagged_lock = build_bom_lockfile(
            bom_old, pricing=pricing_old, audit=audit_with_flag, global_db=db, locked_at=FIXED_NOW
        )
        assert RiskFlagCode.CONSTRAINT_FAIL.value in next(
            ln.risk_flags for ln in flagged_lock.lines if ln.line_id == "U1"
        )

        b_diff = diff_bom_lockfiles(old_lock, broken_lock)
        assert b_diff.has_changes is True
        assert b_diff.has_breaking_changes is True
        by_kind = {(e.line_id, e.kind): e for e in b_diff.entries}
        assert by_kind[("C1", "added")].breaking is False
        assert by_kind[("U2", "removed")].breaking is True
        assert by_kind[("U1", "mpn_changed")].breaking is True
        assert by_kind[("U1", "verdict_changed")].breaking is True
        assert by_kind[("U1", "pinmap_hash_changed")].breaking is True
        assert by_kind[("U1", "openness_changed")].breaking is True
        assert by_kind[("U1", "lifecycle_changed")].breaking is True
        assert by_kind[("U1", "risk_flags_changed")].breaking is True

        # Upgrades (FAIL -> PASS, NDA_LOCKED -> OPEN_NO_BLOB, removing error flag, adding warning)
        # must be non-breaking!
        u1_upgraded = u1_broken.model_copy(
            update={
                "verdict": ConstraintVerdict.PASS,
                "openness_class": OpennessClass.OPEN_NO_BLOB,
                "lifecycle_status": LifecycleStatus.ACTIVE,
                "risk_flags": [RiskFlagCode.STOCK_CLIFF.value],
            }
        )
        upgraded_lock = broken_lock.model_copy(update={"lines": [c1_added, r1_old, u1_upgraded]})
        up_diff = diff_bom_lockfiles(broken_lock, upgraded_lock)
        assert up_diff.has_changes is True
        assert up_diff.has_breaking_changes is False
        assert all(not e.breaking for e in up_diff.entries)
    finally:
        db.close()


def test_preferred_skus_mixed_currency_and_in_memory_lockfile_hashing(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        part = _make_part(
            db,
            manufacturer_norm="yageo",
            manufacturer_display="YAGEO",
            mpn="RC0402-4K7",
            package_code="0402",
        )
        # Preferred SKU has low stock (50), higher price ($0.010); secondary has deep stock ($0.005)
        db.upsert_offer(
            _make_offer(
                part.part_id,
                provider="digikey",
                sku="DK-PREF",
                stock_qty=50,
                breaks=[(1, "0.0100")],
            )
        )
        db.upsert_offer(
            _make_offer(
                part.part_id,
                provider="mouser",
                sku="MS-CHEAP",
                stock_qty=10000,
                breaks=[(1, "0.0050")],
            )
        )
        # Mixed EUR offer (cheaper numerically, should be skipped when USD available + warn)
        db.upsert_offer(
            _make_offer(
                part.part_id,
                provider="farnell",
                sku="FN-EUR",
                stock_qty=10000,
                breaks=[(1, "0.0010")],
                currency="EUR",
            )
        )

        line = BomLine(
            refdes=["R10"],
            mpn="RC0402-4K7",
            package_code="0402",
            preferred_skus={"digikey": "DK-PREF"},
        )

        # At qty=5 (required=15 <= 50), preferred SKU DK-PREF wins!
        t5 = price_bom_line(line, 5, global_db=db, now=FIXED_NOW)
        assert t5.allocation is not None
        assert t5.allocation.distributor_sku == "DK-PREF"
        assert t5.allocation.unit_price == Decimal("0.0100")

        # At qty=100 (required=110 > 50), DK-PREF cannot fulfill -> falls back to MS-CHEAP (USD),
        # ignores EUR offer and emits mixed-currency warning!
        t100 = price_bom_line(line, 100, global_db=db, now=FIXED_NOW)
        assert t100.allocation is not None
        assert t100.allocation.distributor_sku == "MS-CHEAP"
        assert t100.allocation.currency == "USD"
        assert any("Mixed offer currencies" in w for w in t100.warnings)

        # In-memory lockfile hashing (bom_path=None, constraints=ConstraintsDocument(...))
        bom = BomDocument(project_name="in-mem-hash", lines=[line])
        pricing = price_bom_ladder(bom, build_quantities=[3], global_db=db, now=FIXED_NOW)
        # Non-terminating divisor (3) cleanly quantizes outlay_per_board to 6 decimals
        assert pricing.tiers[0].outlay_per_board == Decimal("0.043333")
        lock = build_bom_lockfile(
            bom,
            pricing=pricing,
            constraints=ConstraintsDocument(openness_policy="open-phone-pragmatic"),
            global_db=db,
            locked_at=FIXED_NOW,
        )
        assert len(lock.bom_sha256) == 64
        assert lock.constraints_sha256 is not None and len(lock.constraints_sha256) == 64
    finally:
        db.close()


def test_pricing_lock_glue_r2_isolation_paths_mfr_catalog_and_eur(tmp_path: Path) -> None:
    global_db_path = tmp_path / "kb.sqlite"
    proj_db_path = tmp_path / "local.sqlite"
    with Database(global_db_path) as gdb, Database(proj_db_path) as pdb:
        gdb.migrate()
        pdb.migrate()
        # Global part owned by Acme (never matched when BOM asks for Texas Instruments)
        acme_part = _make_part(
            gdb,
            manufacturer_norm="acme",
            manufacturer_display="Acme",
            mpn="AA101",
            package_code="QFN-8",
        )
        gdb.upsert_offer(
            _make_offer(
                acme_part.part_id,
                provider="digikey",
                sku="DK-ACME",
                stock_qty=100,
                breaks=[(1, "1.00")],
            )
        )
        # EUR-only part for lockfile unpriced_tiers check
        eur_part = _make_part(
            gdb,
            manufacturer_norm="nxp",
            manufacturer_display="NXP",
            mpn="EURONLY1",
            package_code="QFN-8",
        )
        gdb.upsert_offer(
            _make_offer(
                eur_part.part_id,
                provider="farnell",
                sku="FN-EUR-1",
                stock_qty=100,
                breaks=[(1, "0.50")],
                currency="EUR",
            )
        )
        # Project-only confidential part referenced as approved alternate on a GLOBAL line
        nda_part = _make_part(
            pdb,
            manufacturer_norm="secret",
            manufacturer_display="Secret Corp",
            mpn="MODEM1",
            package_code="LGA-64",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        pdb.upsert_offer(
            _make_offer(
                nda_part.part_id,
                provider="direct",
                sku="~/secret/PRIVATESKU",
                stock_qty=50,
                breaks=[(1, "9.00")],
            )
        )

    # Corrupt JLCPCB catalog missing jlc_parts table
    corrupt_jlc_path = tmp_path / "corrupt_jlc.sqlite"
    conn = sqlite3.connect(str(corrupt_jlc_path))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    corrupt_jlc = JlcpcbCatalog(corrupt_jlc_path)

    # 1. All 5 private-path forms redacted by solve_offer_allocation (used by bom price & lock)
    private_forms = [
        "~/secret/foo",
        "../nda/bar",
        r"\\server\share\x",
        "file:///Users/alice/x",
        "C:/proj/x",
    ]
    for pform in private_forms:
        fake_offer = _make_offer(
            "part-x",
            provider="digikey",
            sku=pform,
            stock_qty=10,
            breaks=[(1, "1.00")],
        )
        alloc = solve_offer_allocation(
            fake_offer,
            mpn="PUB1",
            manufacturer_norm="ti",
            required_qty=1,
            now=FIXED_NOW,
        )
        assert alloc is not None
        assert alloc.distributor_sku == "redacted", pform

    try:
        with (
            Database(global_db_path, read_only=True) as gdb_ro,
            Database(proj_db_path, read_only=True) as pdb_ro,
        ):
            # 2. Global NOSUPPLY line with project-only MODEM1 alternate MUST stay unpriced
            # 3. Explicit TI manufacturer MUST NOT match Acme AA101
            # 4. Corrupt JLCPCB catalog emits visible warning
            # 5. EUR-only line under USD BOM records unpriced_tiers=['10'] and 0 outlay
            bom = BomDocument(
                project_name="glue-r2",
                lines=[
                    BomLine(
                        refdes=["U1"],
                        mpn="NOSUPPLY",
                        scope=Scope.GLOBAL,
                        approved_alternates=[BomAlternateRef(mpn="MODEM1")],
                    ),
                    BomLine(
                        refdes=["U2"],
                        mpn="AA101",
                        manufacturer="Texas Instruments",
                        scope=Scope.GLOBAL,
                    ),
                    BomLine(
                        refdes=["U3"],
                        mpn="EURONLY1",
                        manufacturer="NXP",
                        scope=Scope.GLOBAL,
                    ),
                ],
            )
            pricing = price_bom_ladder(
                bom,
                build_quantities=[10],
                global_db=gdb_ro,
                project_db=pdb_ro,
                jlcpcb_catalog=corrupt_jlc,
                now=FIXED_NOW,
            )
            by_line = {lt.line_id: lt for lt in pricing.tiers[0].lines}
            assert by_line["U1"].unpriced is True
            assert by_line["U1"].allocation is None
            assert by_line["U2"].unpriced is True
            assert by_line["U2"].allocation is None
            assert by_line["U3"].unpriced is True
            assert any("Offline JLCPCB catalog error" in w for w in pricing.warnings)

            lock = build_bom_lockfile(
                bom,
                pricing=pricing,
                global_db=gdb_ro,
                project_db=pdb_ro,
                locked_at=FIXED_NOW,
            )
            lock_by_id = {ln.line_id: ln for ln in lock.lines}
            assert "PRIVATESKU" not in orjson.dumps(lock.model_dump(mode="json")).decode()
            assert lock_by_id["U2"].manufacturer_norm == "texas_instruments"
            assert lock_by_id["U3"].unpriced_tiers == ["10"]
            assert lock_by_id["U3"].tier_cash_outlay["10"] == Decimal("0")
            assert lock_by_id["U3"].tier_amortized_per_board["10"] == Decimal("0")
            assert lock_by_id["U3"].tier_allocations["10"] is not None
            assert lock_by_id["U3"].tier_allocations["10"].currency == "EUR"

            # 6. Pre-built OfferAllocation with source_scope=PROJECT promotes lock line to NDA
            #    and redacts private SKU even when primary BomLine has scope=GLOBAL
            injected_alloc = OfferAllocation(
                provider="direct",
                distributor_sku="~/secret/PRIVATESKU",
                mpn="MODEM1",
                manufacturer_norm="secret",
                required_qty=10,
                order_qty=10,
                unit_price=Decimal("2.00"),
                parts_cost=Decimal("20.00"),
                total_outlay=Decimal("20.00"),
                stock_qty=50,
                source_scope=Scope.PROJECT,
            )
            patched_u1 = by_line["U1"].model_copy(
                update={"allocation": injected_alloc, "unpriced": False, "in_stock": True}
            )
            patched_tier = pricing.tiers[0].model_copy(
                update={"lines": [patched_u1, by_line["U2"], by_line["U3"]]}
            )
            patched_pricing = pricing.model_copy(update={"tiers": [patched_tier]})
            lock_promoted = build_bom_lockfile(
                bom,
                pricing=patched_pricing,
                global_db=gdb_ro,
                project_db=pdb_ro,
                locked_at=FIXED_NOW,
            )
            u1_lock = next(ln for ln in lock_promoted.lines if ln.line_id == "U1")
            assert u1_lock.is_custom_nda is True
            assert u1_lock.scope == Scope.PROJECT
            assert u1_lock.tier_allocations["10"] is not None
            assert u1_lock.tier_allocations["10"].distributor_sku == "redacted"
    finally:
        corrupt_jlc.close()


def test_pricing_lock_r2_preferred_sku_mfr_guard_and_fx_lock_diff(tmp_path: Path) -> None:
    global_db_path = tmp_path / "kb.sqlite"
    with Database(global_db_path) as gdb:
        gdb.migrate()
        acme = _make_part(
            gdb,
            manufacturer_norm="acme",
            manufacturer_display="Acme",
            mpn="CC106",
            package_code="QFN-8",
        )
        gdb.upsert_offer(
            _make_offer(
                acme.part_id,
                provider="digikey",
                sku="DK-CC106",
                stock_qty=100,
                breaks=[(1, "1.00")],
            )
        )
        gdb.upsert_offer(
            _make_offer(
                acme.part_id,
                provider="lcsc",
                sku="C9101",
                stock_qty=100,
                pcba_tier=PcbaTier.BASIC,
                breaks=[(1, "0.40")],
            )
        )
        eur_part = _make_part(
            gdb,
            manufacturer_norm="nxp",
            manufacturer_display="NXP",
            mpn="EURONLY2",
            package_code="QFN-8",
        )
        gdb.upsert_offer(
            _make_offer(
                eur_part.part_id,
                provider="farnell",
                sku="FN-EUR-2",
                stock_qty=100,
                breaks=[(1, "100.00")],
                currency="EUR",
            )
        )

    bom_pref = BomDocument(
        project_name="r2-pref",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="CC106",
                manufacturer="Texas Instruments",
                preferred_skus={"digikey": "DK-CC106", "lcsc": "C9101"},
            )
        ],
    )
    bom_eur = BomDocument(
        project_name="r2-fx-diff",
        lines=[BomLine(refdes=["U1"], mpn="EURONLY2", manufacturer="NXP")],
    )

    with Database(global_db_path, read_only=True) as gdb_ro:
        # Preferred SKUs belonging to Acme MUST NOT satisfy Texas Instruments line
        pref_pricing = price_bom_ladder(bom_pref, build_quantities=[5], global_db=gdb_ro)
        u1_pref = pref_pricing.tiers[0].lines[0]
        assert u1_pref.unpriced is True
        assert u1_pref.allocation is None

        # Foreign-currency unit price change (EUR 100.00 -> 0.42) under USD lock MUST appear in diff
        p_old = price_bom_ladder(bom_eur, build_quantities=[5], global_db=gdb_ro, now=FIXED_NOW)
        lock_old = build_bom_lockfile(bom_eur, pricing=p_old, global_db=gdb_ro, locked_at=FIXED_NOW)

    with Database(global_db_path) as gdb_rw:
        eur_part_rw = gdb_rw.find_part_by_mpn("nxp", "EURONLY2")
        assert eur_part_rw is not None
        gdb_rw.upsert_offer(
            _make_offer(
                eur_part_rw.part_id,
                provider="farnell",
                sku="FN-EUR-2",
                stock_qty=100,
                breaks=[(1, "0.42")],
                currency="EUR",
            )
        )

    with Database(global_db_path, read_only=True) as gdb_ro2:
        p_new = price_bom_ladder(bom_eur, build_quantities=[5], global_db=gdb_ro2, now=FIXED_NOW)
        lock_new = build_bom_lockfile(
            bom_eur, pricing=p_new, global_db=gdb_ro2, locked_at=FIXED_NOW
        )

    diff = diff_bom_lockfiles(lock_old, lock_new)
    assert diff.has_changes is True
    assert any(e.kind == "price_changed" and e.field == "tier:5" for e in diff.entries)


def test_lockfile_r3_global_hashes_ignore_project_db_same_key(tmp_path: Path) -> None:
    global_db_path = tmp_path / "kb.sqlite"
    proj_db_path = tmp_path / "local.sqlite"
    with Database(global_db_path) as gdb, Database(proj_db_path) as pdb:
        gdb.migrate()
        pdb.migrate()
        pub = _make_part(
            gdb,
            manufacturer_norm="acme",
            manufacturer_display="Acme",
            mpn="AA101",
            base_key="acme:AA101",
            package_code="QFN-4",
        )
        gdb.insert_claim(
            SpecClaim(
                subject_key=pub.base_electrical_key,
                package_code="QFN-4",
                attr_key="v_in_max_v",
                value_type=ValueType.SCALAR,
                value_json={"value": 5.5, "unit": "V"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=1),
                verbatim_quote="Vin max 5.5 V",
                extractor_id="test",
            )
        )
        upsert_pinmap(
            gdb,
            PinMap(
                base_electrical_key=pub.base_electrical_key,
                package_code="QFN-4",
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
            ),
        )

    bom = BomDocument(
        project_name="r3-lock-iso",
        lines=[
            BomLine(
                refdes=["U1"],
                mpn="AA101",
                manufacturer="Acme",
                package_code="QFN-4",
                scope=Scope.GLOBAL,
            )
        ],
    )
    with (
        Database(global_db_path, read_only=True) as gdb_ro,
        Database(proj_db_path, read_only=True) as pdb_ro,
    ):
        pricing = price_bom_ladder(bom, build_quantities=[5], global_db=gdb_ro, now=FIXED_NOW)
        lock_before = build_bom_lockfile(
            bom,
            pricing=pricing,
            global_db=gdb_ro,
            project_db=pdb_ro,
            locked_at=FIXED_NOW,
        )

    # Insert project-local claim & pinmap sharing the exact same base_electrical_key.
    with Database(proj_db_path) as pdb_rw:
        pdb_rw.insert_claim(
            SpecClaim(
                scope=Scope.PROJECT,
                subject_key="acme:AA101",
                package_code="QFN-4",
                attr_key="v_in_max_v",
                value_type=ValueType.SCALAR,
                value_json={"value": 12.0, "unit": "V"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256="b" * 64, page_num=1),
                verbatim_quote="Private Vin max 12.0 V",
                extractor_id="test",
            )
        )
        upsert_pinmap(
            pdb_rw,
            PinMap(
                scope=Scope.PROJECT,
                base_electrical_key="acme:AA101",
                package_code="QFN-4",
                pin_count=2,
                primary_source_tier=SourceTier.DATASHEET_VERIFIED,
                pins=[
                    PinRecord(
                        pin_number="1",
                        pin_name="PRIV_VIN",
                        direction=PinDirection.POWER_IN,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                    PinRecord(
                        pin_number="2",
                        pin_name="PRIV_GND",
                        direction=PinDirection.POWER_IN,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                ],
            ),
        )

    with (
        Database(global_db_path, read_only=True) as gdb_ro,
        Database(proj_db_path, read_only=True) as pdb_ro,
    ):
        lock_after = build_bom_lockfile(
            bom,
            pricing=pricing,
            global_db=gdb_ro,
            project_db=pdb_ro,
            locked_at=FIXED_NOW,
        )

    assert lock_after.lines[0].active_claims_sha256 == lock_before.lines[0].active_claims_sha256
    assert lock_after.lines[0].pinmap_content_hash == lock_before.lines[0].pinmap_content_hash


def test_fu017_reel_fee_dkr_only_and_feeder_fee_jlcpcb_only() -> None:
    ct_offer = _make_offer(
        "p1",
        provider="digikey",
        sku="DK-CT-1",
        packaging=PackagingType.CT,
        breaks=[(1, "1.00")],
        stock_qty=50,
        reel_fee="7.00",
        pcba_tier=PcbaTier.EXTENDED,
    )
    ct_alloc = solve_offer_allocation(
        ct_offer,
        mpn="PART-1",
        manufacturer_norm="ti",
        required_qty=5,
        pcba_profile=PcbaProfile.JLCPCB,
        fee_schedule=PcbaFeeSchedule(),
        now=FIXED_NOW,
    )
    assert ct_alloc is not None
    assert ct_alloc.reel_fee == Decimal("0")
    assert ct_alloc.pcba_feeder_fee == Decimal("0")

    dkr_offer = _make_offer(
        "p1",
        provider="digikey",
        sku="DK-DKR-1",
        packaging=PackagingType.DKR,
        breaks=[(1, "1.00")],
        stock_qty=50,
        reel_fee="7.00",
        pcba_tier=PcbaTier.EXTENDED,
    )
    dkr_alloc = solve_offer_allocation(
        dkr_offer,
        mpn="PART-1",
        manufacturer_norm="ti",
        required_qty=5,
        pcba_profile=PcbaProfile.JLCPCB,
        fee_schedule=PcbaFeeSchedule(),
        now=FIXED_NOW,
    )
    assert dkr_alloc is not None
    assert dkr_alloc.reel_fee == Decimal("7.00")
    assert dkr_alloc.pcba_feeder_fee == Decimal("0")


def test_fu017_stock_cliff_requires_partial_primary_stock(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        zero_prim = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn="ZERO-PRIM",
            package_code="SOIC-8",
        )
        db.upsert_offer(
            _make_offer(
                zero_prim.part_id,
                provider="digikey",
                sku="DK-ZERO",
                breaks=[(1, "1.00")],
                stock_qty=0,
            )
        )
        partial_prim = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn="PARTIAL-PRIM",
            package_code="SOIC-8",
        )
        db.upsert_offer(
            _make_offer(
                partial_prim.part_id,
                provider="digikey",
                sku="DK-PARTIAL",
                breaks=[(1, "1.00")],
                stock_qty=3,
            )
        )
        alt = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn="GOOD-ALT",
            package_code="SOIC-8",
        )
        db.upsert_offer(
            _make_offer(
                alt.part_id,
                provider="digikey",
                sku="DK-ALT",
                breaks=[(1, "1.20")],
                stock_qty=100,
            )
        )

        zero_line = BomLine(
            refdes=["U1"],
            mpn="ZERO-PRIM",
            manufacturer="TI",
            package_code="SOIC-8",
            approved_alternates=[BomAlternateRef(mpn="GOOD-ALT", manufacturer="TI")],
        )
        partial_line = BomLine(
            refdes=["U2"],
            mpn="PARTIAL-PRIM",
            manufacturer="TI",
            package_code="SOIC-8",
            approved_alternates=[BomAlternateRef(mpn="GOOD-ALT", manufacturer="TI")],
        )

        zero_tier = price_bom_line(zero_line, 10, global_db=db, now=FIXED_NOW)
        partial_tier = price_bom_line(partial_line, 10, global_db=db, now=FIXED_NOW)

        assert zero_tier.selected_mpn == "GOOD-ALT"
        assert zero_tier.has_stock_cliff is False
        assert partial_tier.selected_mpn == "GOOD-ALT"
        assert partial_tier.has_stock_cliff is True
    finally:
        db.close()


def test_fu017_lockfile_diff_detects_same_price_swap_and_metadata_changes(tmp_path: Path) -> None:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    try:
        p = _make_part(
            db,
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn="SAME-PRICE",
            package_code="SOIC-8",
        )
        db.upsert_offer(
            _make_offer(
                p.part_id,
                provider="digikey",
                sku="DK-1",
                breaks=[(1, "1.00")],
                stock_qty=50,
            )
        )
        bom = BomDocument(
            project_name="diff-meta",
            lines=[BomLine(refdes=["U1"], mpn="SAME-PRICE", manufacturer="TI")],
        )
        pricing = price_bom_ladder(bom, build_quantities=[5], global_db=db, now=FIXED_NOW)
        old_lock = build_bom_lockfile(bom, pricing=pricing, global_db=db, locked_at=FIXED_NOW)

        new_data = old_lock.model_dump(mode="python")
        new_data["constraints_sha256"] = "c" * 64
        new_data["currency"] = "EUR"
        new_data["pcba_profile"] = PcbaProfile.JLCPCB
        alloc = new_data["lines"][0]["tier_allocations"]["5"]
        alloc["provider"] = "mouser"
        alloc["distributor_sku"] = "MOU-1"
        new_lock = type(old_lock).model_validate(new_data)

        diff = diff_bom_lockfiles(old_lock, new_lock)
        assert diff.has_changes is True
        assert diff.has_breaking_changes is True
        by_kind_field = {(e.kind, e.field): e for e in diff.entries}
        assert ("metadata_changed", "constraints_sha256") in by_kind_field
        assert by_kind_field[("metadata_changed", "constraints_sha256")].breaking is False
        assert ("metadata_changed", "currency") in by_kind_field
        assert by_kind_field[("metadata_changed", "currency")].breaking is True
        assert ("metadata_changed", "pcba_profile") in by_kind_field
        assert ("allocation_changed", "tier:5") in by_kind_field
        assert by_kind_field[("allocation_changed", "tier:5")].breaking is False
    finally:
        db.close()
