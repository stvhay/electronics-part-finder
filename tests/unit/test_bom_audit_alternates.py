"""Unit tests for M5 BOM risk auditor, Scenario-3 bus checks, and PinMap alternate ranker."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from epf.bom.alternates import find_alternates
from epf.bom.audit import audit_bom, check_bus_consistency
from epf.bom.models import (
    BomAlternateRef,
    BomDocument,
    BomLine,
    BomPricingReport,
    BuildLadderTier,
    BusConstraint,
    ConstraintsDocument,
    LineConstraintRule,
    LinePriceTier,
    RiskDomain,
    RiskFlagCode,
    RiskSeverity,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PcbaTier,
    PriceBreak,
    QuotaEntry,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.core.units import normalize_mpn
from epf.openness.models import (
    BusOrMatchType,
    OpennessOverride,
    UpstreamDriverEntry,
    UpstreamRepoName,
)
from epf.openness.store import OpennessStore
from epf.silicon_truth.ecad import EcadRef, upsert_ecad_ref
from epf.silicon_truth.pinmap_models import (
    PinCompatibilityClass,
    PinDirection,
    PinMap,
    PinRecord,
)
from epf.silicon_truth.pinmap_store import upsert_pinmap
from epf.sourcing.base import (
    PartDetailsResult,
    PartNotFoundError,
    PricingStockResult,
    QuotaExhaustedError,
    SearchRequest,
    SearchResult,
    SubstituteCandidate,
    SubstitutionResult,
    UpstreamError,
)
from epf.sourcing.jlcpcb import JlcpcbCatalog, sync_jlcpcb_catalog

_SHA40 = "a" * 40
_DOC_SHA = "b" * 64
_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def _new_db(path: Path) -> Database:
    db = Database(path)
    db.migrate()
    return db


def _make_part(
    *,
    mfr_norm: str = "bosch",
    mfr_display: str = "Bosch",
    mpn: str = "BMI270",
    base_key: str | None = None,
    category: str | None = "sensors_cameras_displays",
    package_code: str | None = "LGA-14",
    lifecycle: LifecycleStatus = LifecycleStatus.ACTIVE,
    openness: OpennessClass = OpennessClass.UNKNOWN,
    scope: Scope = Scope.GLOBAL,
    is_custom_nda: bool = False,
) -> CanonicalPart:
    mpn_norm = normalize_mpn(mpn)
    return CanonicalPart(
        manufacturer_norm=mfr_norm,
        manufacturer_display=mfr_display,
        mpn_norm=mpn_norm,
        mpn_display=mpn,
        base_electrical_key=base_key or f"{mfr_norm}:{mpn_norm}",
        category=category,
        package_code=package_code,
        lifecycle_status=lifecycle,
        openness_class_summary=openness,
        scope=scope,
        is_custom_nda=is_custom_nda,
    )


def _make_offer(
    part_id: str,
    *,
    provider: str = "digikey",
    sku: str = "DK-1",
    stock_qty: int = 500,
    unit_price: str = "1.25",
    lead_time_weeks: float | None = 4.0,
    pcba_tier: PcbaTier = PcbaTier.NONE,
    fetched_at: datetime = _NOW,
    ttl_seconds: int = 3600,
) -> DistributorOffer:
    return DistributorOffer(
        provider=provider,
        distributor_sku=sku,
        part_id=part_id,
        packaging_type=PackagingType.CT,
        stock_qty=stock_qty,
        lead_time_weeks=lead_time_weeks,
        price_breaks=[PriceBreak(qty=1, unit_price=Decimal(unit_price), currency="USD")],
        pcba_tier=pcba_tier,
        fetched_at=fetched_at,
        ttl_seconds=ttl_seconds,
    )


def _make_claim(
    subject_key: str,
    attr_key: str,
    value_json: dict[str, object],
    *,
    value_type: ValueType = ValueType.SCALAR,
    source_tier: SourceTier = SourceTier.DATASHEET_VERIFIED,
    verification_status: VerificationStatus = VerificationStatus.CROSS_CHECKED,
    conditions_json: dict[str, object] | None = None,
    package_code: str | None = None,
    scope: Scope = Scope.GLOBAL,
    has_conflict: bool = False,
) -> SpecClaim:
    return SpecClaim(
        scope=scope,
        subject_key=subject_key,
        package_code=package_code,
        attr_key=attr_key,
        value_type=value_type,
        value_json=value_json,
        conditions_json=conditions_json or {},
        source_tier=source_tier,
        source_ref=SourceRef(source_doc_sha256=_DOC_SHA, page_num=1),
        extractor_id="test-v1",
        verification_status=verification_status,
        has_conflict=has_conflict,
    )


def _make_pinmap(
    base_key: str,
    *,
    package_code: str = "QFN-4",
    pin_specs: Sequence[tuple[str, str, PinDirection, str | None, list[str]]] = (),
    source_tier: SourceTier = SourceTier.DATASHEET_VERIFIED,
    verification_status: VerificationStatus = VerificationStatus.HUMAN_VERIFIED,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    specs = pin_specs or [
        ("1", "VDD", PinDirection.POWER_IN, "VDDIO_1V8", []),
        ("2", "GND", PinDirection.POWER_IN, "GND", []),
        ("3", "SDA", PinDirection.BIDIR, "VDDIO_1V8", []),
        ("4", "SCL", PinDirection.IN, "VDDIO_1V8", []),
    ]
    pins = [
        PinRecord(
            pin_number=num,
            pin_name=name,
            direction=direction,
            power_domain=domain,
            errata_notes=list(errata),
            source_tier=source_tier,
        )
        for num, name, direction, domain, errata in specs
    ]
    return PinMap(
        scope=scope,
        base_electrical_key=base_key,
        package_code=package_code,
        pin_count=len(pins),
        primary_source_tier=source_tier,
        verification_status=verification_status,
        pins=pins,
    )


def _build_jlcpcb_catalog(tmp_path: Path, rows: list[tuple[object, ...]]) -> JlcpcbCatalog:
    """Create a tiny upstream source-db-v2 SQLite file and sync it via sync_jlcpcb_catalog."""
    src_db = tmp_path / "upstream_jlc.sqlite3"
    conn = sqlite3.connect(str(src_db))
    conn.execute(
        """
        CREATE TABLE components (
            lcsc INTEGER PRIMARY KEY,
            category TEXT,
            subcategory TEXT,
            mfr TEXT,
            package TEXT,
            joints INTEGER,
            manufacturer TEXT,
            basic INTEGER,
            preferred INTEGER,
            description TEXT,
            datasheet TEXT,
            stock INTEGER,
            price TEXT,
            last_update INTEGER,
            extra TEXT,
            library_type TEXT,
            attributes TEXT,
            attrition TEXT
        )
        """
    )
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta(key, value) VALUES ('format', 'source-db-v2')")
    conn.executemany(
        """
        INSERT INTO components (
            lcsc, category, subcategory, mfr, package, joints, manufacturer,
            basic, preferred, description, datasheet, stock, price, last_update,
            extra, library_type, attributes, attrition
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()

    cat_path = tmp_path / "jlcpcb.sqlite"
    sync_jlcpcb_catalog(source_file=src_db, catalog_path=cat_path, now=_NOW)
    return JlcpcbCatalog(cat_path)


class _StubProvider:
    def __init__(
        self,
        name: str,
        *,
        substitutes: list[SubstituteCandidate] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._name = name
        self._substitutes = substitutes or []
        self._error = error
        self.calls: list[str] = []

    @property
    def provider_name(self) -> str:
        return self._name

    def search(self, request: SearchRequest) -> SearchResult:
        return SearchResult(provider=self._name)

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        raise PartNotFoundError(self._name, mpn_or_sku)

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        return PricingStockResult(provider=self._name)

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        self.calls.append(mpn_or_sku)
        if self._error is not None:
            raise self._error
        return SubstitutionResult(
            provider=self._name,
            queried_identifier=mpn_or_sku,
            substitutes=list(self._substitutes),
            total_raw_count=len(self._substitutes),
        )

    def rate_limit_status(self) -> QuotaEntry:
        return QuotaEntry()


# =============================================================================
# 1. Scenario 3: Bus Consistency (I2C Collisions & I/O Voltage-Domain Checks)
# =============================================================================


def test_bus_i2c_collision_and_allow_shared_exemption(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        # Sensor U2 provides its 0x68 address via an active SpecClaim (plus a malformed string
        # that must be skipped cleanly without raising).
        p_u2 = _make_part(mfr_norm="stmicro", mfr_display="ST", mpn="LSM6DSO")
        db.upsert_part(p_u2)
        db.insert_claim(
            _make_claim(
                p_u2.base_electrical_key,
                "i2c_addresses",
                {"values": ["0x68", "not-a-valid-addr", "0x70"]},
                value_type=ValueType.LIST,
            )
        )

        bom = BomDocument(
            project_name="open-phone",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="BMI270",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x68",
                    i2c_addresses=["0x70"],
                    io_voltage_v=1.8,
                ),
                BomLine(
                    refdes=["U2"],
                    mpn="LSM6DSO",
                    bus_segment="I2C1_1V8",
                    io_voltage_v=1.8,
                ),
                BomLine(
                    refdes=["U3"],
                    mpn="DNP-SENSOR",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x68",
                    dnp=True,
                ),
            ],
        )

        # Without allow_shared_addresses: both 0x68 and 0x70 collide.
        findings_all = check_bus_consistency(bom, global_db=db)
        collisions_all = [f for f in findings_all if f.code == RiskFlagCode.I2C_ADDRESS_COLLISION]
        assert {f.details["address"] for f in collisions_all} == {"0x68", "0x70"}
        assert all(f.domain == RiskDomain.ELECTRICAL for f in collisions_all)
        assert all(f.severity == RiskSeverity.ERROR for f in collisions_all)
        # DNP line U3 must not be included in collision refdes.
        for f in collisions_all:
            assert "U3" not in f.refdes
            assert f.refdes == ["U1", "U2"]

        # With allow_shared_addresses=["0x70"]: only 0x68 collides.
        constraints = ConstraintsDocument(
            buses=[
                BusConstraint(
                    bus_segment="I2C1_1V8",
                    nominal_voltage_v=1.8,
                    allow_shared_addresses=["0x70"],
                )
            ]
        )
        findings_exempt = check_bus_consistency(bom, constraints=constraints, global_db=db)
        collisions_exempt = [
            f for f in findings_exempt if f.code == RiskFlagCode.I2C_ADDRESS_COLLISION
        ]
        assert len(collisions_exempt) == 1
        assert collisions_exempt[0].details["address"] == "0x68"
        assert collisions_exempt[0].bus_segment == "I2C1_1V8"
    finally:
        db.close()


def test_bus_io_voltage_domain_mismatch_across_all_three_sources(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        # Source 2a: SpecClaim v_io_min_v / v_io_max_v (3.0..3.6V on 1.8V bus)
        p_claim_range = _make_part(mpn="SENS-3V3-RANGE")
        db.upsert_part(p_claim_range)
        db.insert_claim(
            _make_claim(
                p_claim_range.base_electrical_key,
                "v_io_min_v",
                {"value": 3.0, "unit": "V"},
            )
        )
        db.insert_claim(
            _make_claim(
                p_claim_range.base_electrical_key,
                "v_io_max_v",
                {"value": 3.6, "unit": "V"},
            )
        )

        # Source 2b: SpecClaim logic_high_min_v (2.31V > 1.98V bus max)
        p_claim_vih = _make_part(mpn="SENS-VIH-HIGH")
        db.upsert_part(p_claim_vih)
        db.insert_claim(
            _make_claim(
                p_claim_vih.base_electrical_key,
                "logic_high_min_v",
                {"value": 2.31, "unit": "V"},
            )
        )

        # Source 2c: Compatible wide-voltage sensor (1.71..3.6V -> OK on 1.8V bus)
        p_wide_ok = _make_part(mpn="SENS-WIDE-OK")
        db.upsert_part(p_wide_ok)
        db.insert_claim(
            _make_claim(
                p_wide_ok.base_electrical_key,
                "v_io_min_v",
                {"value": 1.71, "unit": "V"},
            )
        )
        db.insert_claim(
            _make_claim(
                p_wide_ok.base_electrical_key,
                "v_io_max_v",
                {"value": 3.6, "unit": "V"},
            )
        )

        # Source 3: PinRecord.power_domain = "VDDIO_3V3" on SDA/SCL pins
        p_pinmap_3v3 = _make_part(mpn="SENS-PINMAP-3V3", package_code="QFN-4")
        db.upsert_part(p_pinmap_3v3)
        upsert_pinmap(
            db,
            _make_pinmap(
                p_pinmap_3v3.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "VDD_CORE", PinDirection.POWER_IN, "1.8V", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "SDA", PinDirection.BIDIR, "VDDIO_3V3", []),
                    ("4", "SCL", PinDirection.IN, "3.3V", []),
                ],
            ),
        )

        bom = BomDocument(
            project_name="open-phone",
            lines=[
                # Source 1: BomLine.io_voltage_v = 3.3 on inferred 1.8V bus I2C1_1V8
                BomLine(
                    refdes=["U1"],
                    mpn="SENS-LINE-3V3",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x11",
                    io_voltage_v=3.3,
                ),
                # Source 2a: SpecClaim range
                BomLine(
                    refdes=["U2"],
                    mpn="SENS-3V3-RANGE",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x12",
                ),
                # Source 2b: SpecClaim logic_high_min_v
                BomLine(
                    refdes=["U3"],
                    mpn="SENS-VIH-HIGH",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x13",
                ),
                # Source 3: PinMap power_domain
                BomLine(
                    refdes=["U4"],
                    mpn="SENS-PINMAP-3V3",
                    package_code="QFN-4",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x14",
                ),
                # Compatible wide-range sensor
                BomLine(
                    refdes=["U5"],
                    mpn="SENS-WIDE-OK",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x15",
                ),
                # Compatible 1.8V sensor
                BomLine(
                    refdes=["U6"],
                    mpn="SENS-1V8-OK",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x16",
                    io_voltage_v=1.8,
                ),
            ],
        )

        # No explicit BusConstraint -> infers 1.8V ± 10% from bus_segment "I2C1_1V8".
        findings = check_bus_consistency(bom, global_db=db)
        mismatches = [f for f in findings if f.code == RiskFlagCode.IO_VOLTAGE_DOMAIN_MISMATCH]
        assert {f.line_id for f in mismatches} == {"U1", "U2", "U3", "U4"}
        assert all(f.severity == RiskSeverity.ERROR for f in mismatches)
        assert all(f.domain == RiskDomain.ELECTRICAL for f in mismatches)
    finally:
        db.close()


# =============================================================================
# 2. Comprehensive Coverage of All 19 RiskFlagCode Values & strict/non-strict
# =============================================================================


def test_audit_bom_covers_all_19_risk_flags_and_strict_gates(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    openness_path = tmp_path / "upstream.sqlite"
    seen_codes: set[RiskFlagCode] = set()

    try:
        # Prepare openness store with mainline driver + NDA_LOCKED override + out-of-tree override.
        with OpennessStore(openness_path) as ostore:
            ostore.replace_repo_drivers(
                UpstreamRepoName.LINUX,
                _SHA40,
                [
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.LINUX,
                        commit_sha=_SHA40,
                        file_path="drivers/iio/imu/bmi270/bmi270_i2c.c",
                        line_start=10,
                        line_end=25,
                        compatible_string="bosch,bmi270",
                        subsystem="iio",
                        driver_symbol="bmi270_i2c_driver",
                        bus_or_match_type=BusOrMatchType.I2C_DEVICE_ID,
                    )
                ],
            )
            ostore.put_override(
                OpennessOverride(
                    identifier="NDA-MODEM-1",
                    openness_class=OpennessClass.NDA_LOCKED,
                    evidence_url_or_ref="https://example.invalid/nda",
                )
            )
            ostore.put_override(
                OpennessOverride(
                    identifier="CLOSED-CAM-1",
                    openness_class=OpennessClass.OUT_OF_TREE_VENDOR_SDK,
                    evidence_url_or_ref="https://example.invalid/bsp",
                )
            )

        # U1: Healthy baseline + SUPPLY flags (NRND, SINGLE_SOURCE, STOCK_CLIFF, MOQ_PENALTY,
        #     LONG_LEAD_TIME, STALE_COMMERCIAL_DATA) + bus collision & voltage mismatch.
        p1 = _make_part(
            mfr_norm="bosch",
            mpn="BMI270",
            package_code="QFN-4",
            lifecycle=LifecycleStatus.NRND,
        )
        db.upsert_part(p1)
        db.upsert_offer(
            _make_offer(
                p1.part_id,
                provider="digikey",
                sku="DK-BMI270",
                stock_qty=50,
                lead_time_weeks=24.0,
                fetched_at=_NOW - timedelta(hours=3),
                ttl_seconds=3600,
            )
        )
        # Active claims: one LLM-unverified (UNVERIFIED_SPEC) + two disagreeing (SPEC_CONFLICT)
        # + one failing constraint (CONSTRAINT_FAIL)
        db.insert_claim(
            _make_claim(
                p1.base_electrical_key,
                "max_height_m",
                {"value": 0.0012, "unit": "m"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        )
        db.insert_claim(
            _make_claim(
                p1.base_electrical_key,
                "i_active_a",
                {"value": 0.0005, "unit": "A"},
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                verification_status=VerificationStatus.UNVERIFIED,
            )
        )
        db.insert_claim(
            _make_claim(
                p1.base_electrical_key,
                "v_dd_max_v",
                {"value": 3.6, "unit": "V"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        )
        db.insert_claim(
            _make_claim(
                p1.base_electrical_key,
                "v_dd_max_v",
                {"value": 1.95, "unit": "V"},
                source_tier=SourceTier.DISTRIBUTOR_API,
            )
        )
        # PinMap for U1: unverified tier + active errata + mismatched symbol JSON
        upsert_pinmap(
            db,
            _make_pinmap(
                p1.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "VDD", PinDirection.POWER_IN, "VDDIO_1V8", ["ERRATA-42: ramp < 1ms"]),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "SDA", PinDirection.BIDIR, "VDDIO_1V8", []),
                    ("4", "SCL", PinDirection.IN, "VDDIO_1V8", []),
                ],
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                verification_status=VerificationStatus.UNVERIFIED,
            ),
        )
        bad_sym = tmp_path / "bmi270_bad.json"
        bad_sym.write_text(
            json.dumps(
                {
                    "schema": "epf.symbol.v1",
                    "mpn": "BMI270",
                    "package": "QFN-4",
                    "pins": [
                        {"pin_number": "1", "name": "VDD", "direction": "power_in"},
                        {"pin_number": "2", "name": "GND", "direction": "power_in"},
                        {"pin_number": "3", "name": "WRONG_NAME", "direction": "bidir"},
                        {"pin_number": "4", "name": "SCL", "direction": "in"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        # U2: NDA_LOCKED_SILICON + I2C collision with U1 + IO voltage mismatch + CONSTRAINT_UNKNOWN
        p2 = _make_part(mfr_norm="qualcomm", mpn="NDA-MODEM-1", package_code="BGA-16")
        db.upsert_part(p2)

        # U3: NO_MAINLINE_DRIVER + ECAD pin-count mismatch (without symbol_path)
        p3 = _make_part(mfr_norm="vendor", mpn="CLOSED-CAM-1", package_code="CSP-4")
        db.upsert_part(p3)
        upsert_pinmap(
            db,
            _make_pinmap(p3.base_electrical_key, package_code="CSP-4"),
        )
        upsert_ecad_ref(
            db,
            EcadRef(
                base_electrical_key=p3.base_electrical_key,
                package_code="CSP-4",
                kicad_symbol_ref="Lib:CLOSED-CAM-1",
                kicad_pin_count=6,  # mismatches 4-pin PinMap
                kicad_footprint_ref="Pkg:CSP-4",
                kicad_pad_count=4,
            ),
        )

        # U4: UNKNOWN_OPENNESS + MISSING_ECAD
        p4 = _make_part(mfr_norm="mystery", mpn="UNLISTED-IC-99", package_code="QFN-8")
        db.upsert_part(p4)

        bom = BomDocument(
            project_name="open-phone-full-audit",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="BMI270",
                    package_code="QFN-4",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x68",
                    io_voltage_v=1.8,
                    symbol_path=str(bad_sym),
                ),
                BomLine(
                    refdes=["U2"],
                    mpn="NDA-MODEM-1",
                    package_code="BGA-16",
                    bus_segment="I2C1_1V8",
                    i2c_address="0x68",
                    io_voltage_v=3.3,
                ),
                BomLine(
                    refdes=["U3"],
                    mpn="CLOSED-CAM-1",
                    package_code="CSP-4",
                ),
                BomLine(
                    refdes=["U4"],
                    mpn="UNLISTED-IC-99",
                    package_code="QFN-8",
                ),
            ],
        )

        constraints = ConstraintsDocument(
            openness_policy="open-phone-strict",
            max_lead_time_weeks=12.0,
            buses=[BusConstraint(bus_segment="I2C1_1V8", nominal_voltage_v=1.8)],
            rules=[
                LineConstraintRule(
                    refdes=["U1"],
                    where=["max_height_m <= 0.8mm"],
                ),
                LineConstraintRule(
                    refdes=["U2"],
                    where=["i_q_a <= 50uA"],
                ),
            ],
        )

        pricing = BomPricingReport(
            project_name="open-phone-full-audit",
            tiers=[
                BuildLadderTier(
                    build_qty=1000,
                    lines=[
                        LinePriceTier(
                            line_id="U1",
                            refdes=["U1"],
                            primary_mpn="BMI270",
                            qty_per_board=1,
                            base_qty=1000,
                            required_qty=1000,
                            has_stock_cliff=True,
                            has_moq_penalty=True,
                        )
                    ],
                )
            ],
        )

        report = audit_bom(
            bom,
            constraints=constraints,
            global_db=db,
            pricing=pricing,
            openness_db_path=openness_path,
            strict=False,
            now=_NOW,
        )

        seen_codes.update(f.code for f in report.all_flags)
        assert seen_codes == set(RiskFlagCode)
        assert len(seen_codes) == 19
        assert report.ok is False
        assert report.line_count == 4
        assert report.failed_count >= 3
        assert report.flag_counts["I2C_ADDRESS_COLLISION"] == 1
        assert report.flag_counts["IO_VOLTAGE_DOMAIN_MISMATCH"] == 1
        assert report.flag_counts["NDA_LOCKED_SILICON"] == 1
        assert report.flag_counts["NO_MAINLINE_DRIVER"] == 1
        assert report.flag_counts["UNKNOWN_OPENNESS"] == 1
        assert report.flag_counts["ERRATA_UNACKNOWLEDGED"] == 1
        assert report.flag_counts["SYMBOL_PIN_MISMATCH"] >= 2
    finally:
        db.close()


def test_audit_bom_errata_ack_lifecycle_severity_second_source_and_strict(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    proj_db = _new_db(tmp_path / "proj.sqlite")
    try:
        # Part A: Dual-sourced (2 in-stock providers), verified PinMap, acknowledged errata,
        #         full ECAD, passing constraint -> passes both strict=False and strict=True!
        pa = _make_part(
            mfr_norm="bosch",
            mpn="BMI270",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(pa)
        db.upsert_offer(_make_offer(pa.part_id, provider="digikey", sku="DK-A", stock_qty=200))
        db.upsert_offer(_make_offer(pa.part_id, provider="mouser", sku="MS-A", stock_qty=300))
        db.insert_claim(
            _make_claim(
                pa.base_electrical_key,
                "max_height_m",
                {"value": 0.0008, "unit": "m"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        )
        upsert_pinmap(
            db,
            _make_pinmap(
                pa.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "VDD", PinDirection.POWER_IN, "VDDIO_1V8", ["ERRATA-7"]),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "SDA", PinDirection.BIDIR, "VDDIO_1V8", []),
                    ("4", "SCL", PinDirection.IN, "VDDIO_1V8", []),
                ],
                source_tier=SourceTier.DATASHEET_VERIFIED,
                verification_status=VerificationStatus.HUMAN_VERIFIED,
            ),
        )
        upsert_ecad_ref(
            db,
            EcadRef(
                base_electrical_key=pa.base_electrical_key,
                package_code="QFN-4",
                kicad_symbol_ref="Sensor:BMI270",
                kicad_pin_count=4,
                kicad_footprint_ref="Package:QFN-4",
                kicad_pad_count=4,
                step_source_url="https://example.invalid/bmi270.step",
            ),
        )

        # Part B: Project-local custom NDA datasheet (is_custom_nda=True, scope=PROJECT),
        #         but openness_class_summary=OPEN_NO_BLOB -> must NOT emit NDA_LOCKED_SILICON!
        pb = _make_part(
            mfr_norm="acme",
            mpn="CUSTOM-PMIC-1",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        proj_db.upsert_part(pb)
        proj_db.upsert_offer(_make_offer(pb.part_id, provider="digikey", sku="DK-B", stock_qty=100))
        # Approved alternate provides stocked second source for Part B (project-scoped).
        pb_alt = _make_part(
            mfr_norm="acme",
            mpn="CUSTOM-PMIC-ALT",
            package_code="QFN-4",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        proj_db.upsert_part(pb_alt)
        proj_db.upsert_offer(
            _make_offer(pb_alt.part_id, provider="mouser", sku="MS-ALT", stock_qty=100)
        )
        upsert_pinmap(
            proj_db,
            _make_pinmap(
                pb.base_electrical_key,
                package_code="QFN-4",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                verification_status=VerificationStatus.HUMAN_VERIFIED,
                scope=Scope.PROJECT,
            ),
        )
        upsert_ecad_ref(
            proj_db,
            EcadRef(
                scope=Scope.PROJECT,
                base_electrical_key=pb.base_electrical_key,
                package_code="QFN-4",
                kicad_symbol_ref="Proj:CUSTOM-PMIC-1",
                kicad_pin_count=4,
                kicad_footprint_ref="Proj:QFN-4",
                kicad_pad_count=4,
                step_source_url="https://example.invalid/pmic.step",
            ),
        )

        bom = BomDocument(
            project_name="clean-bom",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="BMI270",
                    package_code="QFN-4",
                    acknowledged_errata=["errata-7"],  # case-insensitive match
                ),
                BomLine(
                    refdes=["U2"],
                    mpn="CUSTOM-PMIC-1",
                    package_code="QFN-4",
                    scope=Scope.PROJECT,
                    approved_alternates=[BomAlternateRef(mpn="CUSTOM-PMIC-ALT")],
                ),
            ],
        )
        constraints = ConstraintsDocument(
            openness_policy="open-phone-strict",
            require_ecad=True,
            rules=[LineConstraintRule(refdes=["U1"], where=["max_height_m <= 1mm"])],
        )

        # Open global_db strictly read-only to guarantee zero writes!
        ro_global = Database(tmp_path / "kb.sqlite", read_only=True)
        missing_openness = tmp_path / "does_not_exist.sqlite"
        try:
            res_strict = audit_bom(
                bom,
                constraints=constraints,
                global_db=ro_global,
                project_db=proj_db,
                openness_db_path=missing_openness,
                strict=True,
                now=_NOW,
            )
            assert res_strict.ok is True
            assert res_strict.all_flags == []
            assert res_strict.passed_count == 2
            assert not missing_openness.exists()

            # Remove errata acknowledgement -> strict=False stays ok=True, strict=True fails!
            bom_unack = bom.model_copy(
                update={
                    "lines": [
                        bom.lines[0].model_copy(update={"acknowledged_errata": []}),
                        bom.lines[1],
                    ]
                }
            )
            res_non_strict = audit_bom(
                bom_unack,
                constraints=constraints,
                global_db=ro_global,
                project_db=proj_db,
                strict=False,
                now=_NOW,
            )
            assert res_non_strict.ok is True
            assert res_non_strict.flag_counts == {"ERRATA_UNACKNOWLEDGED": 1}

            res_strict_fail = audit_bom(
                bom_unack,
                constraints=constraints,
                global_db=ro_global,
                project_db=proj_db,
                strict=True,
                now=_NOW,
            )
            assert res_strict_fail.ok is False

            # Test OBSOLETE lifecycle -> ERROR even under strict=False!
            p_eol = _make_part(
                mfr_norm="oldco",
                mpn="EOL-CHIP-1",
                lifecycle=LifecycleStatus.OBSOLETE,
                openness=OpennessClass.OPEN_NO_BLOB,
            )
            db.upsert_part(p_eol)
            bom_eol = BomDocument(
                project_name="eol-check",
                lines=[BomLine(refdes=["U9"], mpn="EOL-CHIP-1")],
            )
            res_eol = audit_bom(bom_eol, global_db=ro_global, strict=False, now=_NOW)
            assert res_eol.ok is False
            lc_flags = [f for f in res_eol.all_flags if f.code == RiskFlagCode.LIFECYCLE_NRND_EOL]
            assert len(lc_flags) == 1
            assert lc_flags[0].severity == RiskSeverity.ERROR
        finally:
            ro_global.close()
    finally:
        db.close()
        proj_db.close()


# =============================================================================
# 3. Alternate Ranker (PinMap Diffing, Constraints, Openness, Degradation, NDA)
# =============================================================================


def test_find_alternates_ranking_order_and_four_source_merge(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        # Primary part: 4-pin QFN-4 LDO with verified PinMap.
        primary = _make_part(
            mfr_norm="texas_instruments",
            mfr_display="Texas Instruments",
            mpn="TPS7A0218",
            category="power_ics",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(primary)
        upsert_pinmap(
            db,
            _make_pinmap(
                primary.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "IN", PinDirection.POWER_IN, "VIN", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "EN", PinDirection.IN, "VIN", []),
                    ("4", "OUT", PinDirection.POWER_OUT, "VOUT_1V8", []),
                ],
            ),
        )

        # Candidate 1: DROP_IN_PIN_COMPATIBLE + PASS
        c_dropin = _make_part(
            mfr_norm="texas_instruments",
            mfr_display="Texas Instruments",
            mpn="TPS7A0518",
            category="power_ics",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(c_dropin)
        db.upsert_offer(
            _make_offer(
                c_dropin.part_id,
                provider="digikey",
                sku="DK-DROPIN",
                stock_qty=1000,
                unit_price="0.45",
            )
        )
        db.insert_claim(
            _make_claim(c_dropin.base_electrical_key, "i_out_max_a", {"value": 0.2, "unit": "A"})
        )
        upsert_pinmap(
            db,
            _make_pinmap(
                c_dropin.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "IN", PinDirection.POWER_IN, "VIN", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "EN", PinDirection.IN, "VIN", []),
                    ("4", "OUT", PinDirection.POWER_OUT, "VOUT_1V8", []),
                ],
            ),
        )

        # Candidate 2: FOOTPRINT_COMPATIBLE_REPIN + PASS (same QFN-4, swapped pin 3/4 names)
        c_repin = _make_part(
            mfr_norm="richtek",
            mfr_display="Richtek",
            mpn="RT9080-18",
            category="power_ics",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(c_repin)
        db.upsert_offer(
            _make_offer(
                c_repin.part_id,
                provider="mouser",
                sku="MS-REPIN",
                stock_qty=5000,
                unit_price="0.12",
            )
        )
        db.insert_claim(
            _make_claim(c_repin.base_electrical_key, "i_out_max_a", {"value": 0.6, "unit": "A"})
        )
        upsert_pinmap(
            db,
            _make_pinmap(
                c_repin.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "IN", PinDirection.POWER_IN, "VIN", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "OUT", PinDirection.POWER_OUT, "VOUT_1V8", []),
                    ("4", "EN", PinDirection.IN, "VIN", []),
                ],
            ),
        )

        # Candidate 3: RE_LAYOUT + PASS (different package SOT-23-5, 5 pins)
        c_relayout = _make_part(
            mfr_norm="microchip",
            mfr_display="Microchip",
            mpn="MIC5504-1.8",
            category="power_ics",
            package_code="SOT-23-5",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(c_relayout)
        db.upsert_offer(
            _make_offer(
                c_relayout.part_id,
                provider="digikey",
                sku="DK-RELAYOUT",
                stock_qty=8000,
                unit_price="0.09",
            )
        )
        db.insert_claim(
            _make_claim(c_relayout.base_electrical_key, "i_out_max_a", {"value": 0.3, "unit": "A"})
        )
        upsert_pinmap(
            db,
            _make_pinmap(
                c_relayout.base_electrical_key,
                package_code="SOT-23-5",
                pin_specs=[
                    ("1", "IN", PinDirection.POWER_IN, "VIN", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "EN", PinDirection.IN, "VIN", []),
                    ("4", "NC", PinDirection.NC, None, []),
                    ("5", "OUT", PinDirection.POWER_OUT, "VOUT_1V8", []),
                ],
            ),
        )

        # Candidate 4: DROP_IN_PIN_COMPATIBLE but FAILS i_out_max_a >= 0.15A constraint
        c_fail = _make_part(
            mfr_norm="onsemi",
            mfr_display="onsemi",
            mpn="NCP161-18",
            category="power_ics",
            package_code="QFN-4",
            openness=OpennessClass.OPEN_NO_BLOB,
        )
        db.upsert_part(c_fail)
        db.upsert_offer(
            _make_offer(
                c_fail.part_id,
                provider="digikey",
                sku="DK-FAIL",
                stock_qty=2000,
                unit_price="0.10",
            )
        )
        db.insert_claim(
            _make_claim(c_fail.base_electrical_key, "i_out_max_a", {"value": 0.05, "unit": "A"})
        )
        upsert_pinmap(
            db,
            _make_pinmap(
                c_fail.base_electrical_key,
                package_code="QFN-4",
                pin_specs=[
                    ("1", "IN", PinDirection.POWER_IN, "VIN", []),
                    ("2", "GND", PinDirection.POWER_IN, "GND", []),
                    ("3", "EN", PinDirection.IN, "VIN", []),
                    ("4", "OUT", PinDirection.POWER_OUT, "VOUT_1V8", []),
                ],
            ),
        )

        # Offline JLCPCB neighbor (basic tier, unverified pinout, passes i_out_max_a >= 0.15A)
        jlc_cat = _build_jlcpcb_catalog(
            tmp_path,
            [
                (
                    123456,
                    "Power Management ICs",
                    "Linear Voltage Regulators (LDO)",
                    "ME6211C18M5G",
                    "QFN-4",
                    4,
                    "Microne",
                    1,
                    0,
                    "1.8V 500mA LDO",
                    "https://example.invalid/me6211.pdf",
                    25000,
                    "1-99:0.05,100-:0.03",
                    int(_NOW.timestamp()),
                    "{}",
                    "base",
                    json.dumps({"Output Current": "500mA", "Output Voltage": "1.8V"}),
                    "{}",
                )
            ],
        )

        # Live provider returns TPS7A0518 (deduped with local KB) + a new sub.
        stub_dk = _StubProvider(
            "digikey",
            substitutes=[
                SubstituteCandidate(
                    manufacturer_norm="texas_instruments",
                    manufacturer_display="Texas Instruments",
                    mpn_norm="TPS7A0518",
                    mpn_display="TPS7A0518",
                    unit_price=Decimal("0.40"),
                    quantity_available=2000,
                    distributor_skus=["296-TPS7A0518-CT"],
                )
            ],
        )

        bom_line = BomLine(
            refdes=["U1"],
            mpn="TPS7A0218",
            package_code="QFN-4",
            category="power_ics",
        )

        report = find_alternates(
            "TPS7A0218",
            global_db=db,
            jlcpcb_catalog=jlc_cat,
            providers=[stub_dk],
            bom_line=bom_line,
            where=["i_out_max_a >= 0.15A"],
            limit=10,
        )

        assert report.degraded is False
        assert report.queried_mpn == "TPS7A0218"
        assert report.bom_line_id == "U1"
        mpns = [c.mpn for c in report.candidates]
        # Primary part must be excluded.
        assert "TPS7A0218" not in mpns

        # Verify exact ranking order:
        #   drop_in + PASS > repin + PASS > unverified (JLCPCB) + PASS > re_layout + PASS > FAIL
        assert mpns == [
            "TPS7A0518",
            "RT9080-18",
            "ME6211C18M5G",
            "MIC5504-1.8",
            "NCP161-18",
        ]
        by_mpn = {c.mpn: c for c in report.candidates}
        assert by_mpn["TPS7A0518"].pin_compatibility == PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE
        assert by_mpn["TPS7A0518"].verdict == ConstraintVerdict.PASS
        assert "digikey" in by_mpn["TPS7A0518"].sources
        assert "local_kb" in by_mpn["TPS7A0518"].sources
        assert by_mpn["TPS7A0518"].best_unit_price == Decimal("0.40")
        assert (
            by_mpn["RT9080-18"].pin_compatibility
            == PinCompatibilityClass.FOOTPRINT_COMPATIBLE_REPIN
        )
        assert by_mpn["ME6211C18M5G"].pin_compatibility is None
        assert by_mpn["ME6211C18M5G"].pcba_tier == PcbaTier.BASIC
        assert by_mpn["MIC5504-1.8"].pin_compatibility == PinCompatibilityClass.RE_LAYOUT
        assert by_mpn["NCP161-18"].verdict == ConstraintVerdict.FAIL

        # Approved alternate gets priority #1 bonus.
        bom_line_approved = bom_line.model_copy(
            update={"approved_alternates": [BomAlternateRef(mpn="RT9080-18")]}
        )
        report_approved = find_alternates(
            "TPS7A0218",
            global_db=db,
            jlcpcb_catalog=jlc_cat,
            bom_line=bom_line_approved,
            where=["i_out_max_a >= 0.15A"],
            limit=10,
        )
        assert report_approved.candidates[0].mpn == "RT9080-18"
        assert report_approved.candidates[0].approved is True
        assert "approved_alternate" in report_approved.candidates[0].sources
    finally:
        db.close()


def test_find_alternates_graceful_degradation_on_429_and_upstream_errors(
    tmp_path: Path,
) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        p_main = _make_part(mfr_norm="bosch", mpn="BMI270", category="sensors_cameras_displays")
        p_alt = _make_part(mfr_norm="bosch", mpn="BMI323", category="sensors_cameras_displays")
        db.upsert_part(p_main)
        db.upsert_part(p_alt)
        db.upsert_offer(_make_offer(p_alt.part_id, provider="mouser", sku="MS-323", stock_qty=400))

        quota_prov = _StubProvider(
            "digikey",
            error=QuotaExhaustedError("digikey", retry_after_seconds=60),
        )
        err_prov = _StubProvider(
            "mouser",
            error=UpstreamError("mouser", "503 Service Unavailable", status_code=503),
        )
        notfound_prov = _StubProvider(
            "arrow",
            error=PartNotFoundError("arrow", "BMI270"),
        )

        report = find_alternates(
            "BMI270",
            global_db=db,
            providers=[quota_prov, err_prov, notfound_prov],
            limit=5,
        )
        assert report.degraded is True
        assert any("RATE_LIMIT_EXHAUSTED" in w for w in report.warnings)
        assert any("UPSTREAM_ERROR" in w for w in report.warnings)
        assert any("PART_NOT_FOUND" in w for w in report.warnings)
        assert [c.mpn for c in report.candidates] == ["BMI323"]
    finally:
        db.close()


def test_find_alternates_strict_nda_isolation_zero_global_writes_and_no_live_leak(
    tmp_path: Path,
) -> None:
    global_path = tmp_path / "global.sqlite"
    proj_path = tmp_path / "project.sqlite"
    gdb = _new_db(global_path)
    pdb = _new_db(proj_path)
    try:
        # Global KB has one public part; project DB has an NDA modem and its project alternate.
        pub_part = _make_part(
            mfr_norm="quectel",
            mpn="PUBLIC-MODEM-1",
            category="rf_frontend",
            package_code="LGA-64",
        )
        gdb.upsert_part(pub_part)

        nda_primary = _make_part(
            mfr_norm="secretco",
            mpn="NDA-MODEM-X1",
            category="rf_frontend",
            package_code="LGA-64",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        nda_alt = _make_part(
            mfr_norm="secretco",
            mpn="NDA-MODEM-X2",
            category="rf_frontend",
            package_code="LGA-64",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        pdb.upsert_part(nda_primary)
        pdb.upsert_part(nda_alt)
        upsert_pinmap(
            pdb,
            _make_pinmap(
                nda_primary.base_electrical_key,
                package_code="LGA-64",
                scope=Scope.PROJECT,
            ),
        )
        upsert_pinmap(
            pdb,
            _make_pinmap(
                nda_alt.base_electrical_key,
                package_code="LGA-64",
                scope=Scope.PROJECT,
            ),
        )
    finally:
        gdb.close()

    # Open global DB strictly read-only: any attempted write will raise sqlite3.OperationalError.
    ro_global = Database(global_path, read_only=True)
    live_prov = _StubProvider("digikey")
    try:
        report = find_alternates(
            "NDA-MODEM-X1",
            global_db=ro_global,
            project_db=pdb,
            providers=[live_prov],
            limit=10,
        )
        # Live provider MUST NOT be called for a project-scoped/NDA part.
        assert live_prov.calls == []
        assert any("NDA_ISOLATION" in w for w in report.warnings)
        # Drop-in project alternate ranks ahead of global unverified neighbor.
        assert [c.mpn for c in report.candidates] == ["NDA-MODEM-X2", "PUBLIC-MODEM-1"]
        assert (
            report.candidates[0].pin_compatibility == PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE
        )

        # Verify global DB still contains zero NDA rows and zero alias rows.
        part_rows = ro_global.connection.execute("SELECT mpn_norm FROM parts").fetchall()
        assert [str(r["mpn_norm"]) for r in part_rows] == ["PUBLIC-MODEM-1"]
        alias_count = ro_global.connection.execute("SELECT COUNT(*) FROM mpn_aliases").fetchone()[0]
        assert alias_count == 0
    finally:
        ro_global.close()
        pdb.close()


def test_find_alternates_openness_policy_ranking(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    openness_path = tmp_path / "upstream.sqlite"
    try:
        with OpennessStore(openness_path) as ostore:
            ostore.replace_repo_drivers(
                UpstreamRepoName.LINUX,
                _SHA40,
                [
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.LINUX,
                        commit_sha=_SHA40,
                        file_path="drivers/iio/imu/bmi323/bmi323_i2c.c",
                        line_start=10,
                        line_end=25,
                        compatible_string="bosch,bmi323",
                        subsystem="iio",
                        driver_symbol="bmi323_i2c_driver",
                        bus_or_match_type=BusOrMatchType.I2C_DEVICE_ID,
                    )
                ],
            )
            ostore.put_override(
                OpennessOverride(
                    identifier="CLOSED-IMU-1",
                    openness_class=OpennessClass.NDA_LOCKED,
                    evidence_url_or_ref="https://example.invalid/nda-imu",
                )
            )

        p_main = _make_part(mfr_norm="bosch", mpn="BMI270", category="sensors_cameras_displays")
        p_open = _make_part(mfr_norm="bosch", mpn="BMI323", category="sensors_cameras_displays")
        p_closed = _make_part(
            mfr_norm="closedco", mpn="CLOSED-IMU-1", category="sensors_cameras_displays"
        )
        for p in (p_main, p_open, p_closed):
            db.upsert_part(p)
        upsert_pinmap(db, _make_pinmap(p_main.base_electrical_key, package_code="LGA-14"))
        # Even though CLOSED-IMU-1 is drop-in pin-compatible, open-phone-strict makes it FAIL
        # so mainline-supported BMI323 (PASS) ranks ahead!
        upsert_pinmap(db, _make_pinmap(p_closed.base_electrical_key, package_code="LGA-14"))

        report = find_alternates(
            "BMI270",
            global_db=db,
            openness_policy="open-phone-strict",
            openness_db_path=openness_path,
            limit=10,
        )
        assert [c.mpn for c in report.candidates] == ["BMI323", "CLOSED-IMU-1"]
        assert report.candidates[0].verdict == ConstraintVerdict.PASS
        assert report.candidates[0].openness_verdict == ConstraintVerdict.PASS
        assert report.candidates[1].verdict == ConstraintVerdict.FAIL
        assert report.candidates[1].openness_verdict == ConstraintVerdict.FAIL
        assert "NDA_LOCKED_SILICON" in report.candidates[1].openness_reasons
    finally:
        db.close()


def test_audit_group_category_min_trust_dnp_and_require_ecad_toggle(tmp_path: Path) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        p_cap = _make_part(
            mfr_norm="murata",
            mpn="GRM155R60J106M",
            category="capacitors",
            package_code="0402",
        )
        db.upsert_part(p_cap)
        db.upsert_offer(_make_offer(p_cap.part_id, provider="digikey", sku="DK-CAP", stock_qty=500))
        db.upsert_offer(_make_offer(p_cap.part_id, provider="mouser", sku="MS-CAP", stock_qty=500))
        # Distributor-tier claim: non-noisy without min_trust, flagged with DATASHEET_VERIFIED.
        db.insert_claim(
            _make_claim(
                p_cap.base_electrical_key,
                "capacitance_f",
                {"value": 1e-5, "unit": "F"},
                source_tier=SourceTier.DISTRIBUTOR_API,
                verification_status=VerificationStatus.UNVERIFIED,
            )
        )

        bom = BomDocument(
            project_name="passive-check",
            lines=[
                BomLine(
                    refdes=["C1"],
                    mpn="GRM155R60J106M",
                    package_code="0402",
                    category="capacitors",
                    group="decoupling",
                ),
                BomLine(
                    refdes=["C2"],
                    mpn="DOES-NOT-EXIST-DNP",
                    package_code="0402",
                    category="capacitors",
                    group="decoupling",
                    dnp=True,
                ),
            ],
        )

        # Without min_trust and with require_ecad=False: distributor claim is NOT noisy,
        # MISSING_ECAD is WARNING, ok=True, and DNP line has 0 flags.
        res_default = audit_bom(
            bom,
            constraints=ConstraintsDocument(
                require_ecad=False,
                rules=[
                    LineConstraintRule(
                        group="decoupling",
                        category="capacitors",
                        where=["capacitance_f >= 4.7uF"],
                    )
                ],
            ),
            global_db=db,
            now=_NOW,
        )
        assert res_default.ok is True
        assert RiskFlagCode.UNVERIFIED_SPEC not in {f.code for f in res_default.all_flags}
        ecad_flags = [f for f in res_default.all_flags if f.code == RiskFlagCode.MISSING_ECAD]
        assert len(ecad_flags) == 1
        assert ecad_flags[0].severity == RiskSeverity.WARNING
        dnp_audit = next(la for la in res_default.lines if la.line_id == "C2")
        assert dnp_audit.dnp is True
        assert dnp_audit.risk_flags == []

        # With min_trust=DATASHEET_VERIFIED and require_ecad=True: UNVERIFIED_SPEC +
        # CONSTRAINT_UNKNOWN + ERROR-severity MISSING_ECAD fire -> ok=False.
        res_verified = audit_bom(
            bom,
            constraints=ConstraintsDocument(
                require_ecad=True,
                rules=[
                    LineConstraintRule(
                        group="decoupling",
                        min_trust=SourceTier.DATASHEET_VERIFIED,
                        where=["capacitance_f >= 4.7uF"],
                    )
                ],
            ),
            global_db=db,
            now=_NOW,
        )
        assert res_verified.ok is False
        codes = {f.code for f in res_verified.all_flags}
        assert RiskFlagCode.UNVERIFIED_SPEC in codes
        assert RiskFlagCode.CONSTRAINT_UNKNOWN in codes
        ecad_err = [f for f in res_verified.all_flags if f.code == RiskFlagCode.MISSING_ECAD]
        assert len(ecad_err) == 1
        assert ecad_err[0].severity == RiskSeverity.ERROR
    finally:
        db.close()


def test_audit_glue_r2_same_line_dual_supply_max_only_and_mfr_mismatch(
    tmp_path: Path,
) -> None:
    db = _new_db(tmp_path / "kb.sqlite")
    try:
        # 1. Sensor with claim listing two selectable I2C addresses [72, 73]
        sensor = _make_part(
            mfr_norm="texas_instruments",
            mfr_display="Texas Instruments",
            mpn="TMP102",
            package_code="SOT563",
        )
        db.upsert_part(sensor)
        db.insert_claim(
            _make_claim(
                sensor.base_electrical_key,
                "i2c_addresses",
                {"values": [72, 73]},
                value_type=ValueType.LIST,
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        )

        # 2. Dual-supply part: core VDD on VDD_3V3, VDDIO/SDA/SCL with power_domain=None
        dual = _make_part(
            mfr_norm="bosch",
            mfr_display="Bosch",
            mpn="DUAL1",
            package_code="LGA-14",
        )
        db.upsert_part(dual)
        upsert_pinmap(
            db,
            PinMap(
                base_electrical_key=dual.base_electrical_key,
                package_code="LGA-14",
                pin_count=4,
                primary_source_tier=SourceTier.DATASHEET_VERIFIED,
                pins=[
                    PinRecord(
                        pin_number="1",
                        pin_name="VDD",
                        direction=PinDirection.POWER_IN,
                        power_domain="VDD_3V3",
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                    PinRecord(
                        pin_number="2",
                        pin_name="VDDIO",
                        direction=PinDirection.POWER_IN,
                        power_domain=None,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                    PinRecord(
                        pin_number="3",
                        pin_name="SDA",
                        direction=PinDirection.BIDIR,
                        power_domain=None,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                    PinRecord(
                        pin_number="4",
                        pin_name="SCL",
                        direction=PinDirection.IN,
                        power_domain=None,
                        source_tier=SourceTier.DATASHEET_VERIFIED,
                    ),
                ],
            ),
        )

        # 3. Acme AA101 with I2C claim (must NOT match BOM line claiming Texas Instruments)
        acme_aa = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="AA101",
            package_code="QFN-8",
        )
        db.upsert_part(acme_aa)
        db.insert_claim(
            _make_claim(
                acme_aa.base_electrical_key,
                "i2c_address",
                {"value": "0x50"},
                value_type=ValueType.ENUM,
                source_tier=SourceTier.DATASHEET_VERIFIED,
            )
        )

        constraints = ConstraintsDocument(
            buses=[
                BusConstraint(bus_segment="I2C1_1V8", nominal_voltage_v=1.8),
                BusConstraint(bus_segment="I2C_MAX", max_voltage_v=1.8),
            ]
        )

        # qty=2 with claim [72, 73] -> 0 collisions; dual-supply absent I/O domain -> 0 mismatches
        bom_ok = BomDocument(
            project_name="r2-ok",
            lines=[
                BomLine(
                    refdes=["U1", "U2"],
                    qty_per_board=2,
                    mpn="TMP102",
                    manufacturer="Texas Instruments",
                    bus_segment="I2C1_1V8",
                ),
                BomLine(
                    refdes=["U3"],
                    mpn="DUAL1",
                    manufacturer="Bosch",
                    package_code="LGA-14",
                    bus_segment="I2C1_1V8",
                ),
            ],
        )
        flags_ok = check_bus_consistency(bom_ok, constraints=constraints, global_db=db)
        assert flags_ok == []

        # qty=3 with claim [72, 73] -> exactly 1 collision (not 2!)
        # max-only bus constraint (1.8V) with 3.3V io_voltage_v -> clean mismatch (no TypeError)
        # explicit TI manufacturer for AA101 -> does NOT pull Acme's 0x50 claim
        bom_bad = BomDocument(
            project_name="r2-bad",
            lines=[
                BomLine(
                    refdes=["U1", "U2", "U3"],
                    qty_per_board=3,
                    mpn="TMP102",
                    manufacturer="Texas Instruments",
                    bus_segment="I2C1_1V8",
                ),
                BomLine(
                    refdes=["U4"],
                    mpn="HIGHV",
                    bus_segment="I2C_MAX",
                    io_voltage_v=3.3,
                ),
                BomLine(
                    refdes=["U5"],
                    mpn="AA101",
                    manufacturer="Texas Instruments",
                    bus_segment="I2C_MAX",
                ),
                BomLine(
                    refdes=["U6"],
                    mpn="OTHER50",
                    bus_segment="I2C_MAX",
                    i2c_address="0x50",
                ),
            ],
        )
        flags_bad = check_bus_consistency(bom_bad, constraints=constraints, global_db=db)
        coll = [f for f in flags_bad if f.code == RiskFlagCode.I2C_ADDRESS_COLLISION]
        assert len(coll) == 1
        assert coll[0].line_id == "U1,U2,U3"
        assert coll[0].details["same_line"] is True

        v_err = [f for f in flags_bad if f.code == RiskFlagCode.IO_VOLTAGE_DOMAIN_MISMATCH]
        assert len(v_err) == 1
        assert v_err[0].line_id == "U4"
        assert "<= 1.8 V" in v_err[0].message
    finally:
        db.close()


def test_audit_and_alternates_r2_isolation_mfr_lcsc_and_approved_mfr(tmp_path: Path) -> None:
    gdb = _new_db(tmp_path / "kb.sqlite")
    pdb = _new_db(tmp_path / "local.sqlite")
    try:
        # 1. Global placeholder AA101 (Acme) with I2C claim 0x50 + offer
        pub_aa = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="AA101",
            category="power_ics",
            package_code="QFN-8",
        )
        gdb.upsert_part(pub_aa)
        gdb.upsert_offer(_make_offer(pub_aa.part_id, sku="DK-PUB", stock_qty=100))
        gdb.insert_claim(
            _make_claim(
                pub_aa.base_electrical_key,
                "i2c_address",
                {"value": "0x50"},
                value_type=ValueType.ENUM,
            )
        )
        # 2. Empty project-scoped AA101 (no offers, no claims)
        priv_aa = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="AA101",
            category="power_ics",
            package_code="QFN-8",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        pdb.upsert_part(priv_aa)

        # 3. Primary part for alternate check where TI AA101 is approved (Acme AA101 is NOT)
        prim = _make_part(
            mfr_norm="texas_instruments",
            mfr_display="Texas Instruments",
            mpn="PRIM1",
            category="power_ics",
            package_code="QFN-8",
        )
        gdb.upsert_part(prim)

        # 4. Offline JLCPCB catalog with Acme CC106 (C9101)
        jlc_cat = _build_jlcpcb_catalog(
            tmp_path,
            [
                (
                    9101,
                    "Power Management (PMIC)",
                    "DC-DC Converters",
                    "CC106",
                    "QFN-8",
                    8,
                    "Acme",
                    1,
                    0,
                    "Acme buck",
                    "",
                    500,
                    "1-99:0.42",
                    1766200000,
                    "{}",
                    "base",
                    "{}",
                    "{}",
                )
            ],
        )
        try:
            # Project-scoped AA101 MUST NOT inherit global 0x50 claim -> 0 collisions with U2
            # TI CC106 with preferred Acme LCSC C9101 MUST NOT resolve Acme offer in audit_bom
            bom = BomDocument(
                project_name="r2-audit",
                lines=[
                    BomLine(
                        refdes=["U1"],
                        mpn="AA101",
                        manufacturer="Acme",
                        scope=Scope.PROJECT,
                        bus_segment="I2C1_1V8",
                    ),
                    BomLine(
                        refdes=["U2"],
                        mpn="PEER",
                        bus_segment="I2C1_1V8",
                        i2c_address="0x50",
                    ),
                    BomLine(
                        refdes=["U3"],
                        mpn="CC106",
                        manufacturer="Texas Instruments",
                        preferred_skus={"lcsc": "C9101"},
                    ),
                ],
            )
            audit_res = audit_bom(
                bom,
                global_db=gdb,
                project_db=pdb,
                jlcpcb_catalog=jlc_cat,
                now=_NOW,
            )
            assert RiskFlagCode.I2C_ADDRESS_COLLISION not in {f.code for f in audit_res.all_flags}
            u3_audit = next(la for la in audit_res.lines if la.line_id == "U3")
            assert u3_audit.source_providers == []

            # Approving Texas Instruments AA101 MUST NOT mark Acme AA101 as approved
            prim_line = BomLine(
                refdes=["U4"],
                mpn="PRIM1",
                manufacturer="Texas Instruments",
                category="power_ics",
                approved_alternates=[
                    BomAlternateRef(mpn="AA101", manufacturer="Texas Instruments")
                ],
            )
            alt_res = find_alternates(
                "PRIM1",
                global_db=gdb,
                project_db=pdb,
                jlcpcb_catalog=jlc_cat,
                bom_line=prim_line,
            )
            acme_cands = [c for c in alt_res.candidates if c.manufacturer_norm == "acme"]
            assert acme_cands
            for cand in acme_cands:
                assert cand.approved is False
                assert "approved_alternate" not in cand.sources
        finally:
            jlc_cat.close()
    finally:
        pdb.close()
        gdb.close()


def test_audit_r3_ecad_lookup_respects_explicit_manufacturer(tmp_path: Path) -> None:
    gdb = _new_db(tmp_path / "kb.sqlite")
    try:
        acme_cc = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="CC106",
            package_code="QFN-4",
        )
        gdb.upsert_part(acme_cc)
        upsert_pinmap(
            gdb,
            _make_pinmap(
                acme_cc.base_electrical_key,
                package_code="QFN-4",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                verification_status=VerificationStatus.HUMAN_VERIFIED,
            ),
        )
        # Deliberately mismatched symbol pin count on Acme CC106 (3 vs 4).
        upsert_ecad_ref(
            gdb,
            EcadRef(
                base_electrical_key=acme_cc.base_electrical_key,
                package_code="QFN-4",
                kicad_symbol_ref="Lib:CC106",
                kicad_pin_count=3,
                kicad_footprint_ref="Lib:QFN-4",
                kicad_pad_count=4,
            ),
        )

        bom = BomDocument(
            project_name="r3-ecad-mfr",
            lines=[
                BomLine(
                    refdes=["U1"],
                    mpn="CC106",
                    manufacturer="Texas Instruments",
                    package_code="QFN-4",
                )
            ],
        )
        res = audit_bom(bom, global_db=gdb, now=_NOW)
        codes = {f.code for f in res.all_flags}
        assert RiskFlagCode.SYMBOL_PIN_MISMATCH not in codes
        assert RiskFlagCode.MISSING_ECAD in codes
    finally:
        gdb.close()


def test_audit_r4_stale_preferred_lcsc_cannot_bypass_required_ecad(tmp_path: Path) -> None:
    gdb = _new_db(tmp_path / "kb.sqlite")
    jlc_cat = _build_jlcpcb_catalog(
        tmp_path,
        [
            (
                9101,
                "Power Management (PMIC)",
                "DC-DC Converters",
                "CC106",
                "QFN-4",
                4,
                "Acme",
                1,
                0,
                "Acme buck",
                "",
                500,
                "1-99:0.42",
                1766200000,
                "{}",
                "base",
                "{}",
                "{}",
            )
        ],
    )
    try:
        acme_cc106 = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="CC106",
            package_code="QFN-4",
        )
        gdb.upsert_part(acme_cc106)
        upsert_pinmap(
            gdb,
            _make_pinmap(
                acme_cc106.base_electrical_key,
                package_code="QFN-4",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                verification_status=VerificationStatus.HUMAN_VERIFIED,
            ),
        )
        for sym_pins in (4, 3):
            upsert_ecad_ref(
                gdb,
                EcadRef(
                    base_electrical_key=acme_cc106.base_electrical_key,
                    package_code="QFN-4",
                    kicad_symbol_ref="Lib:CC106",
                    kicad_pin_count=sym_pins,
                    kicad_footprint_ref="Lib:QFN-4",
                    kicad_pad_count=4,
                    step_source_url="https://example.invalid/cc106.step",
                ),
            )
            bom = BomDocument(
                project_name="r4-stale-lcsc",
                lines=[
                    BomLine(
                        refdes=["U1"],
                        mpn="CC107",
                        manufacturer="Acme",
                        package_code="SOD-123",
                        preferred_skus={"lcsc": "C9101"},
                    )
                ],
            )
            res = audit_bom(
                bom,
                constraints=ConstraintsDocument(require_ecad=True),
                global_db=gdb,
                jlcpcb_catalog=jlc_cat,
                now=_NOW,
            )
            codes = {f.code for f in res.all_flags}
            assert res.ok is False, sym_pins
            assert RiskFlagCode.MISSING_ECAD in codes, sym_pins
            assert RiskFlagCode.SYMBOL_PIN_MISMATCH not in codes, sym_pins
    finally:
        jlc_cat.close()
        gdb.close()


def test_fu021_audit_bom_loads_scope_isolated_curves(tmp_path: Path) -> None:
    from epf.silicon_truth.curves import BehavioralCurve, CurvePoint, CurveType, upsert_curve

    gdb = _new_db(tmp_path / "global.sqlite")
    pdb = _new_db(tmp_path / "project.sqlite")
    try:
        g_part = _make_part(
            mfr_norm="tdk",
            mfr_display="TDK",
            mpn="C1005X5R1A106M",
            category="capacitors",
            package_code="0402",
            scope=Scope.GLOBAL,
        )
        gdb.upsert_part(g_part)
        # Global curve sags to 3.4uF @ 3.8V -> should FAIL >= 4.7uF
        upsert_curve(
            gdb,
            BehavioralCurve(
                base_electrical_key=g_part.base_electrical_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                scope=Scope.GLOBAL,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=3.8, y=3.4e-6)],
            ),
        )
        # Put a PASSING curve in project_db for the SAME global key: GLOBAL line MUST NOT read it!
        upsert_curve(
            pdb,
            BehavioralCurve(
                base_electrical_key=g_part.base_electrical_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                scope=Scope.PROJECT,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=3.8, y=6.0e-6)],
            ),
        )

        # Project-only part with passing curve in project_db
        p_part = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="NDA-CAP-1",
            category="capacitors",
            package_code="0402",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        pdb.upsert_part(p_part)
        upsert_curve(
            pdb,
            BehavioralCurve(
                base_electrical_key=p_part.base_electrical_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                scope=Scope.PROJECT,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=3.8, y=5.5e-6)],
            ),
        )

        bom = BomDocument(
            project_name="fu021-curves",
            lines=[
                BomLine(
                    refdes=["C1"],
                    mpn="C1005X5R1A106M",
                    manufacturer="TDK",
                    category="capacitors",
                    package_code="0402",
                    scope=Scope.GLOBAL,
                ),
                BomLine(
                    refdes=["C2"],
                    mpn="NDA-CAP-1",
                    manufacturer="Acme",
                    category="capacitors",
                    package_code="0402",
                    scope=Scope.PROJECT,
                ),
            ],
        )
        constraints = ConstraintsDocument(
            rules=[
                LineConstraintRule(
                    category="capacitors",
                    where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
                )
            ]
        )
        report = audit_bom(bom, constraints=constraints, global_db=gdb, project_db=pdb, now=_NOW)
        by_ref = {la.refdes[0]: la for la in report.lines}
        # C1 (GLOBAL) ignores project_db curve and FAILS on global_db curve
        assert by_ref["C1"].verdict == ConstraintVerdict.FAIL
        assert RiskFlagCode.CONSTRAINT_FAIL in {f.code for f in by_ref["C1"].risk_flags}
        # C2 (PROJECT) reads project_db curve and PASSES
        assert by_ref["C2"].verdict == ConstraintVerdict.PASS
        assert RiskFlagCode.CONSTRAINT_FAIL not in {f.code for f in by_ref["C2"].risk_flags}
    finally:
        pdb.close()
        gdb.close()


def test_fu028_find_alternates_evaluates_layer_c_curves_and_respects_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.silicon_truth import curves as curves_mod

    gdb = _new_db(tmp_path / "kb.sqlite")
    pdb = _new_db(tmp_path / "proj.sqlite")
    try:
        primary = _make_part(
            mfr_norm="murata",
            mfr_display="Murata",
            mpn="CAP-PRIMARY",
            category="capacitors",
            package_code="0402",
        )
        alt_pass = _make_part(
            mfr_norm="tdk",
            mfr_display="TDK",
            mpn="CAP-ALT-PASS",
            category="capacitors",
            package_code="0402",
        )
        alt_fail = _make_part(
            mfr_norm="kemet",
            mfr_display="KEMET",
            mpn="CAP-ALT-FAIL",
            category="capacitors",
            package_code="0402",
        )
        alt_proj = _make_part(
            mfr_norm="acme",
            mfr_display="Acme",
            mpn="CAP-ALT-PROJ",
            category="capacitors",
            package_code="0402",
            scope=Scope.PROJECT,
            is_custom_nda=True,
        )
        gdb.upsert_part(primary)
        gdb.upsert_part(alt_pass)
        gdb.upsert_part(alt_fail)
        pdb.upsert_part(alt_proj)
        # Global DB also holds a failing curve for alt_proj's key; PROJECT scope must ignore it.
        curves_mod.upsert_curve(
            gdb,
            curves_mod.BehavioralCurve(
                base_electrical_key=alt_proj.base_electrical_key,
                package_code="0402",
                curve_type=curves_mod.CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[
                    curves_mod.CurvePoint(x=0.0, y=10e-6),
                    curves_mod.CurvePoint(x=3.8, y=1.5e-6),
                ],
            ),
        )
        curves_mod.upsert_curve(
            gdb,
            curves_mod.BehavioralCurve(
                base_electrical_key=alt_pass.base_electrical_key,
                package_code="0402",
                curve_type=curves_mod.CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[
                    curves_mod.CurvePoint(x=0.0, y=10e-6),
                    curves_mod.CurvePoint(x=3.8, y=5.5e-6),
                ],
            ),
        )
        curves_mod.upsert_curve(
            gdb,
            curves_mod.BehavioralCurve(
                base_electrical_key=alt_fail.base_electrical_key,
                package_code="0402",
                curve_type=curves_mod.CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[
                    curves_mod.CurvePoint(x=0.0, y=10e-6),
                    curves_mod.CurvePoint(x=3.8, y=2.5e-6),
                ],
            ),
        )
        curves_mod.upsert_curve(
            pdb,
            curves_mod.BehavioralCurve(
                base_electrical_key=alt_proj.base_electrical_key,
                package_code="0402",
                curve_type=curves_mod.CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                scope=Scope.PROJECT,
                points=[
                    curves_mod.CurvePoint(x=0.0, y=10e-6),
                    curves_mod.CurvePoint(x=3.8, y=6.0e-6),
                ],
            ),
        )

        res = find_alternates(
            "CAP-PRIMARY",
            where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
            global_db=gdb,
            project_db=pdb,
        )
        by_mpn = {c.mpn: c for c in res.candidates}
        assert by_mpn["CAP-ALT-PASS"].verdict == ConstraintVerdict.PASS
        assert by_mpn["CAP-ALT-FAIL"].verdict == ConstraintVerdict.FAIL
        assert by_mpn["CAP-ALT-PROJ"].verdict == ConstraintVerdict.PASS

        # Non-curve constraint MUST NOT invoke list_curves at all.
        calls: list[str] = []
        orig_list = curves_mod.list_curves

        def _spy_list(*args: Any, **kwargs: Any) -> Any:
            calls.append(str(args[1]))
            return orig_list(*args, **kwargs)

        monkeypatch.setattr(curves_mod, "list_curves", _spy_list)
        find_alternates(
            "CAP-PRIMARY",
            where=["max_height_m <= 1mm"],
            global_db=gdb,
            project_db=pdb,
        )
        assert calls == []
    finally:
        pdb.close()
        gdb.close()
