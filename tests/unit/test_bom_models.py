"""Unit tests for M5 shared BOM, constraints, lockfile schemas, attrition & I2C helpers."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from epf.bom.models import (
    BomDocument,
    BomLine,
    BomSchemaError,
    BusConstraint,
    ConstraintsDocument,
    LineConstraintRule,
    PcbaFeeSchedule,
    RiskFlagCode,
    compute_attrition,
    contains_private_path,
    load_bom_yaml,
    load_constraints_yaml,
    normalize_i2c_address,
    save_bom_yaml,
    save_constraints_yaml,
)
from epf.core.models import PcbaTier


def test_risk_flag_enum_contains_all_19_canonical_flags() -> None:
    expected = {
        "LIFECYCLE_NRND_EOL",
        "SINGLE_SOURCE",
        "STOCK_CLIFF",
        "MOQ_PENALTY",
        "LONG_LEAD_TIME",
        "STALE_COMMERCIAL_DATA",
        "UNVERIFIED_SPEC",
        "CONSTRAINT_UNKNOWN",
        "CONSTRAINT_FAIL",
        "SPEC_CONFLICT",
        "I2C_ADDRESS_COLLISION",
        "IO_VOLTAGE_DOMAIN_MISMATCH",
        "UNVERIFIED_PINMAP",
        "SYMBOL_PIN_MISMATCH",
        "ERRATA_UNACKNOWLEDGED",
        "MISSING_ECAD",
        "NO_MAINLINE_DRIVER",
        "NDA_LOCKED_SILICON",
        "UNKNOWN_OPENNESS",
    }
    assert {f.value for f in RiskFlagCode} == expected
    assert len(RiskFlagCode) == 19


def test_attrition_defaults_for_passives_discretes_and_ics() -> None:
    # 0402/0201/0603: +5% min +10
    assert compute_attrition("0402", 5) == 10
    assert compute_attrition("0402_1005M", 100) == 10
    assert compute_attrition("0201", 1000) == 50
    assert compute_attrition("0603", 201) == 11  # ceil(10.05)

    # 0805/1206/SOT-23: +2% min +2
    assert compute_attrition("0805", 5) == 2
    assert compute_attrition("SOT-23-5", 1000) == 20

    # BGAs / ICs / unknown: +0
    assert compute_attrition("UFBGA-144", 1000) == 0
    assert compute_attrition("DSBGA-6", 100) == 0
    assert compute_attrition(None, 100) == 0
    assert compute_attrition("0402", 0) == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0x68", "0x68"),
        ("0X76", "0x76"),
        ("68h", "0x68"),
        ("0x68 (7-bit)", "0x68"),
        (104, "0x68"),
        ("104", "0x68"),
        ("0x00", "0x00"),
        ("0x7F", "0x7f"),
    ],
)
def test_normalize_i2c_address_valid(raw: str | int, expected: str) -> None:
    assert normalize_i2c_address(raw) == expected


@pytest.mark.parametrize("raw", ["", "0x80", "128", "0x100", "not-hex", True])
def test_normalize_i2c_address_invalid(raw: object) -> None:
    with pytest.raises(BomSchemaError):
        normalize_i2c_address(raw)  # type: ignore[arg-type]


def test_bom_and_constraints_yaml_roundtrip_and_errors(tmp_path: Path) -> None:
    bom = BomDocument(
        project_name="open-phone-rev1",
        lines=[
            BomLine(
                refdes="C2, C1",  # type: ignore[arg-type]
                mpn="CL05A106MQ5NUNC",
                package_code="0402",
                category="capacitors",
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
    assert bom.lines[0].refdes == ["C1", "C2"]
    assert bom.lines[0].qty_per_board == 2
    assert bom.lines[0].line_id == "C1,C2"
    assert bom.pcba_fees.fee_for_tier(PcbaTier.BASIC) == Decimal("0")
    assert bom.pcba_fees.fee_for_tier(PcbaTier.EXTENDED) == Decimal("3.00")
    assert PcbaFeeSchedule().fee_for_tier(PcbaTier.PREFERRED) == Decimal("0")

    bom_path = tmp_path / "bom.yaml"
    save_bom_yaml(bom, bom_path)
    loaded_bom = load_bom_yaml(bom_path)
    assert loaded_bom == bom

    constraints = ConstraintsDocument(
        openness_policy="open-phone-strict",
        buses=[BusConstraint(bus_segment="I2C1_1V8", nominal_voltage_v=1.8)],
        rules=[LineConstraintRule(group="power", where=["max_height_m <= 0.65mm"])],
    )
    c_path = tmp_path / "constraints.yaml"
    save_constraints_yaml(constraints, c_path)
    assert load_constraints_yaml(c_path) == constraints

    bad = tmp_path / "bad.yaml"
    bad.write_text("lines: [unclosed", encoding="utf-8")
    with pytest.raises(BomSchemaError):
        load_bom_yaml(bad)

    bad_list = tmp_path / "list.yaml"
    bad_list.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(BomSchemaError):
        load_constraints_yaml(bad_list)


def test_float_i2c_address_and_invalid_types_raise_schema_error() -> None:
    assert normalize_i2c_address(72.0) == "0x48"
    line = BomLine(
        refdes=["U1"],
        mpn="TMP102",
        i2c_address=72.0,  # type: ignore[arg-type]
        i2c_addresses=[72.0, 73],  # type: ignore[list-item]
    )
    assert line.i2c_address == "0x48"
    assert line.i2c_addresses == ["0x48", "0x49"]

    bad_inputs: tuple[object, ...] = (72.5, float("inf"), float("nan"), {}, True)
    for bad_addr in bad_inputs:
        with pytest.raises(BomSchemaError):
            normalize_i2c_address(bad_addr)  # type: ignore[arg-type]

    with pytest.raises((BomSchemaError, ValidationError)):
        BomLine(refdes=["U2"], mpn="BAD", i2c_addresses={})  # type: ignore[arg-type]


def test_bom_document_rejects_duplicate_refdes_across_lines() -> None:
    with pytest.raises(ValidationError, match="Duplicate reference designator"):
        BomDocument(
            project_name="dup-ref",
            lines=[
                BomLine(refdes=["U1"], mpn="AA101"),
                BomLine(refdes=["u1"], mpn="BB202"),
            ],
        )


def test_case_insensitive_private_paths_and_intraline_duplicate_refdes() -> None:
    assert contains_private_path("FILE:///USERS/ALICE/X") is True
    assert contains_private_path(".EPF/BLOBS/PRIVATE") is True
    assert contains_private_path(".EPF/LOCAL.SQLITE") is True

    with pytest.raises(ValidationError, match="Duplicate reference designator"):
        BomLine(refdes="U1, U1", mpn="AA101")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="Duplicate reference designator"):
        BomLine(refdes=["C1", "c1"], mpn="X")
    with pytest.raises(ValidationError, match="Duplicate reference designator"):
        BomLine(refdes=["U1,U1"], mpn="DUPE")


def test_private_path_regex_avoids_https_and_embedded_substring_false_positives() -> None:
    for allowed in (
        "https://docs.example.com/.EPF/BLOBS/item",
        "https://docs.example.com/spec?ids=1,2&next=/catalog/item",
        "https://[2001:db8::1]/.EPF/BLOBS/item",
        "https://[2001:db8::1]:8443/docs?a=1,2#sec",
        "https://docs.example.com/a,b/c",
        "VENDOR/PROFILE:/ABC",
        '=HYPERLINK("http://evil.example","click")',
        "use /reset or /enable pin",
        "Active low /CS and /RST signals",
        "Active low /CS (I/O)",
        "Active low /CS, /RST",
        "Active low /CS,/RST",
        "'/CS' and I/O",
        "(see /CS) and foo/bar",
        "Active low /CS and I/O",
        "Active low /CS and I/O.",
        "Active low /CS and R/W.",
        "Active low /CS and I/O. Next sentence.",
        "Active low /CS and I/O-enabled",
        "Active low /CS and I/O-enabled.",
        "Active low /CS and SCL/SDA",
        "Active low /CS and SCL/SDA.",
        "Active low /CS, SCL/SDA",
        "Active low /CS or TX/RX",
        "Active low /CS and VBUS/VCONN",
        "Active low /CS and I/O, R/W",
        "Active low /CS (/CS)",
        "Active low /CS and '/RST'",
        "'/CS' and foo/bar",
        "'/CS' and 'foo/bar'",
        "'/CS' signal I/O (Bob's note)",
        "'/CS' pin (I/O) 'foo'",
        "See '/CS' and I/O (Bob's), 'baz'",
        "'/CS' and I/O,'/RST'",
        "Active low /CS or R/W",
        "Active low /CS; /RST",
        "Active low /CS;/RST",
        "ftp://example.org/pub/file.pdf",
        "See // comment about /CS signal",
    ):
        assert contains_private_path(allowed) is False, allowed
    assert contains_private_path("see https://example.com and /Users/alice/secret") is True
    for leaked in (
        "<file:///Users/alice/nda/drawing.pdf>",
        "source:file:///Users/alice/nda/drawing.pdf",
        "[file:///Users/alice/nda/drawing.pdf]",
        "https://docs.example.com,/Users/alice/nda/drawing.pdf",
        "https://docs.example.com|.epf/blobs/private",
        "https://docs.example.com/page,/Users/alice/nda/drawing.pdf",
        "https://docs.example.com/spec?a=1,/Users/alice/nda/drawing.pdf",
        "https://docs.example.com/spec?a=1,file:///Users/alice/x",
        "https://example.org/pinout.pdf,./.epf/nda/private.pdf",
        "https://example.org/pinout.pdf,subdir/.epf/nda/private.pdf",
        "Source: /NDA Files/private.pdf",
        "# Source: /NDA Files/private.pdf",
        'Source: "/NDA Files/noext"',
        "<!-- Source: /NDA Files/private.pdf -->",
        "Source: /Users/Alice Smith/noext",
        "Source:/Users/Alice Smith/private.pdf",
        "Source: /NDA Files/noext",
        "Source: /NDA Files (Rev A)/private.pdf",
        "Source: /NDA Files/private pin map revision A.pdf",
        "Source: /NDA Files/設計.pdf",
        "Source: /NDA Files/private/secret",
        'Source: "/NDA, Inc/private.pdf"',
        "https://example.org/pinout.pdf,Source:/Users/Alice Smith/private.pdf",
        "Source: /NDA, Inc/private.pdf",
        "Source: /O'Brien/private.pdf",
        "Source: /NDA Files (Rev A (draft))/private.pdf",
        "Active low /CS (I/O) and /Users/alice/secret",
        "Source: /Clients' Files/private.pdf",
        "Source: '/O'Brien/private.pdf'",
        "Source: /Users//alice/private.pdf",
        "Source: //Users/alice/private.pdf",
        "Source: /NDA; Inc/private.pdf",
        "Source: /NDA Files/a/b",
        "Source: /Project A/B-private.pdf",
        "Source: /Project A/B",
        "Source: /Project I/O.pdf",
        "Source: '/Clients' Files/private.pdf'",
        "Source: /NDA Files (Rev A/B)/private.pdf",
        "Active low /CS (see /Users/alice/secret",
        "Active low /CS and I/O in /Users/alice/secret",
        "Active low /CS (/Users/alice/private.pdf)",
        "<!-- Active low /CS (/Users/alice/private.pdf) -->",
        "Active low /CS (see /Users/alice/private.pdf)",
        "Active low /CS (I/O) and (/Users/alice/private.pdf)",
        "Active low /CS and '/Users/alice/private.pdf'",
        "Source: /Project I/O Files/private.pdf",
        "Source: /Project SCL/SDA Files/private.pdf",
        "Source: /Project I/O-files/private.pdf",
        "Source: /Project I/O-private.pdf",
        "Source: /Project and NDA/SECRET",
        "Source: /Files in NDA/DOC",
        "Source: '/Clients' Files/private.pdf' (Bob's copy)",
        "Source: '/Clients' Files/O'Brien.pdf' (Bob's copy)",
        "Source: '/Clients' and Partners/private.pdf' (Bob's copy)",
        "Source: /Clients'/private.pdf",
        "Active low /CS and I/O-enabled in /Users/alice/secret",
        "Active low /CS and SCL/SDA in /Users/alice/secret",
    ):
        assert contains_private_path(leaked) is True, leaked


def test_contains_private_path_linear_time_no_backtracking() -> None:
    import time

    for sample in (
        "Active low /" + "A" * 32,
        "Active low /" + "A" * 50_000,
        "Active low " + "/" * 50_000,
        "'/a' " * 10_000,
        "'/s' " * 10_000,
        "'/s' / " + "a'b " * 10_000,
        "Active low /" + "(" * 5_000 + "a/b" + ")" * 5_000,
        "Active low /CS" + " SCL/SDA" * 80_000,
        "Active low /CS" + " I/O" * 80_000,
    ):
        t0 = time.monotonic()
        assert contains_private_path(sample) is False
        assert time.monotonic() - t0 < 0.5
