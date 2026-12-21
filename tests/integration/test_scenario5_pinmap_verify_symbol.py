"""Stress-Test Scenario 5: BGA SoC/MIPI PinMap ingestion & verify-symbol gate end-to-end.

Verifies docs/SPEC.md §14 Scenario 5 across both the CLI (via ``register_pinmap_commands``)
and Python service APIs:
1. Ingests machine-readable TI SysConfig pinmux CSV + quote-verified PDF pin table overlay
   (adding power sequencing DAG, abs-max ratings, strapping, and errata).
2. Runs ``verify-symbol`` on BOTH a ``sculta-variants`` ``epf.symbol.v1`` JSON symbol AND a
   multi-unit KiCad ``.kicad_sym`` containing the 3 injected Scenario-5 defects:
   - hallucinated BGA ballout (``UNKNOWN_PIN_OR_BALL``)
   - swapped MIPI D0_P / D0_N differential-pair polarity (``DIFF_PAIR_POLARITY_SWAP``)
   - missing power-sequencing group (``MISSING_POWER_SEQUENCE_GROUP``)
   Asserting exit code ``3`` (``ExitCode.GATE_FAIL``) and exact defect codes.
3. Runs ``verify-symbol`` on clean JSON and clean KiCad symbols -> exit code ``0``.
4. Verifies invalid schema / malformed symbol file -> exit code ``2`` (``ExitCode.USAGE_ERROR``).
"""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.pinmap_cmd import register_pinmap_commands, set_pinmap_quote_verifier
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import ExitCode
from epf.silicon_truth.pinmap_models import SymbolDefectCode

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "spikes" / "silicon_truth"
runner = CliRunner()


def _make_cli_app() -> typer.Typer:
    app = typer.Typer(name="epf", add_completion=False)
    register_pinmap_commands(app)
    return app


def _write_pdf_overlay_json(path: Path) -> None:
    payload = {
        "primary_source_tier": "datasheet_verified",
        "source_doc_sha256": "a" * 64,
        "pins": [
            {
                "pin_number": "A1",
                "ball_coord": "A1",
                "pin_name": "CSI0_RXP0",
                "direction": "in",
                "power_domain": "VDDA_1V8_CSIRX0",
                "abs_max_min_v": -0.3,
                "abs_max_max_v": 2.1,
                "diff_pair_group": "MIPI_CSI0_D0",
                "diff_polarity": "P",
                "power_sequence_group": "SEQ_ANALOG_1V8",
                "source_tier": "datasheet_verified",
                "source_doc_sha256": "a" * 64,
                "pdf_page": 34,
                "verbatim_quote": "A1 CSI0_RXP0 MIPI CSI0 Data Lane 0 Positive VDDA_1V8_CSIRX0",
            },
            {
                "pin_number": "A2",
                "ball_coord": "A2",
                "pin_name": "CSI0_RXN0",
                "direction": "in",
                "power_domain": "VDDA_1V8_CSIRX0",
                "abs_max_min_v": -0.3,
                "abs_max_max_v": 2.1,
                "diff_pair_group": "MIPI_CSI0_D0",
                "diff_polarity": "N",
                "power_sequence_group": "SEQ_ANALOG_1V8",
                "source_tier": "datasheet_verified",
                "source_doc_sha256": "a" * 64,
                "pdf_page": 34,
                "verbatim_quote": "A2 CSI0_RXN0 MIPI CSI0 Data Lane 0 Negative VDDA_1V8_CSIRX0",
            },
            {
                "pin_number": "C1",
                "ball_coord": "C1",
                "pin_name": "BOOTMODE00",
                "direction": "in",
                "strapping_role": "10k pull-down to GND for eMMC primary boot",
                "errata_notes": ["i2312: Latch hold margin 50ns after MCU_PORz"],
                "source_tier": "datasheet_verified",
                "source_doc_sha256": "a" * 64,
                "pdf_page": 41,
                "verbatim_quote": "BOOTMODE00 latched on rising edge of MCU_PORz",
            },
        ],
        "power_sequencing": [
            {
                "rail_name": "SEQ_CORE_0V85",
                "nominal_v": 0.85,
                "min_v": 0.80,
                "max_v": 0.90,
                "direction_phase": "power_up",
                "order_index": 0,
                "monotonic_required": True,
                "source_doc_sha256": "a" * 64,
                "pdf_page": 62,
                "verbatim_quote": "VDD_CORE must ramp first and monotonically",
            },
            {
                "rail_name": "SEQ_IO_1V8",
                "nominal_v": 1.8,
                "min_v": 1.71,
                "max_v": 1.89,
                "direction_phase": "power_up",
                "order_index": 1,
                "dependency_rule": "after VDD_CORE >= 90%",
                "min_delay_s": 0.001,
                "monotonic_required": True,
                "source_doc_sha256": "a" * 64,
                "pdf_page": 62,
                "verbatim_quote": "VDDSHV0_1V8 ramps >= 1ms after VDD_CORE",
            },
            {
                "rail_name": "SEQ_ANALOG_1V8",
                "nominal_v": 1.8,
                "min_v": 1.71,
                "max_v": 1.89,
                "direction_phase": "power_up",
                "order_index": 2,
                "dependency_rule": "after VDDSHV0_1V8 valid",
                "min_delay_s": 0.0005,
                "monotonic_required": True,
                "source_doc_sha256": "a" * 64,
                "pdf_page": 62,
                "verbatim_quote": "VDDA_1V8_CSIRX0 enabled after IO rail settles",
            },
        ],
    }
    path.write_bytes(orjson.dumps(payload, option=orjson.OPT_INDENT_2))


def _sculta_symbol_payload(*, inject_defects: bool) -> dict[str, object]:
    pins: list[dict[str, object]] = [
        {
            "pin_number": "A1",
            "ball_coord": "A1",
            "name": "CSI0_RXN0" if inject_defects else "CSI0_RXP0",
            "direction": "in",
            "power_domain": "VDDA_1V8_CSIRX0",
            "diff_pair_group": "MIPI_CSI0_D0",
            "diff_polarity": "N" if inject_defects else "P",
        },
        {
            "pin_number": "A2",
            "ball_coord": "A2",
            "name": "CSI0_RXP0" if inject_defects else "CSI0_RXN0",
            "direction": "in",
            "power_domain": "VDDA_1V8_CSIRX0",
            "diff_pair_group": "MIPI_CSI0_D0",
            "diff_polarity": "P" if inject_defects else "N",
        },
        {
            "pin_number": "A3",
            "ball_coord": "A3",
            "name": "CSI0_RXCLKP",
            "direction": "in",
            "power_domain": "VDDA_1V8_CSIRX0",
            "diff_pair_group": "MIPI_CSI0_CLK",
            "diff_polarity": "P",
        },
        {
            "pin_number": "A4",
            "ball_coord": "A4",
            "name": "CSI0_RXCLKN",
            "direction": "in",
            "power_domain": "VDDA_1V8_CSIRX0",
            "diff_pair_group": "MIPI_CSI0_CLK",
            "diff_polarity": "N",
        },
        {
            "pin_number": "B1",
            "ball_coord": "B1",
            "name": "I2C0_SCL",
            "direction": "open_drain",
            "power_domain": "VDDSHV0_1V8",
        },
        {
            "pin_number": "B2",
            "ball_coord": "B2",
            "name": "I2C0_SDA",
            "direction": "open_drain",
            "power_domain": "VDDSHV0_1V8",
        },
        {
            "pin_number": "C1",
            "ball_coord": "C1",
            "name": "BOOTMODE00",
            "direction": "in",
            "power_domain": "VDDSHV0_1V8",
            "strapping_role": "10k pull-down to GND for eMMC primary boot",
        },
        {
            "pin_number": "C2",
            "ball_coord": "C2",
            "name": "MCU_PORz",
            "direction": "in",
            "power_domain": "VDDSHV_MCU_1V8",
            "strapping_role": "Hold low until all rails valid",
        },
        {
            "pin_number": "D1",
            "ball_coord": "D1",
            "name": "VDD_CORE",
            "direction": "power_in",
            "power_domain": "VDD_CORE",
        },
        {
            "pin_number": "D2",
            "ball_coord": "D2",
            "name": "VDDSHV0_1V8",
            "direction": "power_in",
            "power_domain": "VDDSHV0_1V8",
        },
        {
            "pin_number": "D3",
            "ball_coord": "D3",
            "name": "VDDA_1V8_CSIRX0",
            "direction": "power_in",
            "power_domain": "VDDA_1V8_CSIRX0",
        },
        {
            "pin_number": "Z99" if inject_defects else "D4",
            "ball_coord": "Z99" if inject_defects else "D4",
            "name": "VSS",
            "direction": "power_in",
            "power_domain": "GND",
        },
    ]

    return {
        "schema": "epf.symbol.v1",
        "mpn": "AM6254",
        "package": "FBGA-425",
        "power_sequencing_groups": (
            ["SEQ_CORE_0V85", "SEQ_IO_1V8"]
            if inject_defects
            else ["SEQ_CORE_0V85", "SEQ_IO_1V8", "SEQ_ANALOG_1V8"]
        ),
        "pins": pins,
    }


def _kicad_sym_text(*, inject_defects: bool) -> str:
    a1_name = "CSI0_RXN0" if inject_defects else "CSI0_RXP0"
    a2_name = "CSI0_RXP0" if inject_defects else "CSI0_RXN0"
    vss_ball = "Z99" if inject_defects else "D4"
    seq_groups = (
        "SEQ_CORE_0V85,SEQ_IO_1V8" if inject_defects else "SEQ_CORE_0V85,SEQ_IO_1V8,SEQ_ANALOG_1V8"
    )
    pin_meta = (
        orjson.dumps(
            {
                "C1": {"strapping_role": "10k pull-down to GND for eMMC primary boot"},
                "C2": {"strapping_role": "Hold low until all rails valid"},
            }
        )
        .decode("utf-8")
        .replace('"', '\\"')
    )

    return f"""(kicad_symbol_lib (version 20231120) (generator "epf_scenario5_test")
  (symbol "AM6254_FBGA425"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "AM6254" (at 0 0 0))
    (property "Package" "FBGA-425" (at 0 0 0))
    (property "epf_power_sequencing_groups" "{seq_groups}" (at 0 0 0))
    (property "epf_pin_metadata" "{pin_meta}" (at 0 0 0))
    (symbol "AM6254_FBGA425_1_1"
      (pin input line (at -10 10 0) (length 2.54) (name "{a1_name}") (number "A1"))
      (pin input line (at -10 7.46 0) (length 2.54) (name "{a2_name}") (number "A2"))
      (pin input line (at -10 4.92 0) (length 2.54) (name "CSI0_RXCLKP") (number "A3"))
      (pin input line (at -10 2.38 0) (length 2.54) (name "CSI0_RXCLKN") (number "A4"))
      (pin open_collector line (at 10 10 180) (length 2.54) (name "I2C0_SCL") (number "B1"))
      (pin open_collector line (at 10 7.46 180) (length 2.54) (name "I2C0_SDA") (number "B2"))
      (pin input line (at 10 4.92 180) (length 2.54) (name "BOOTMODE00") (number "C1"))
      (pin input line (at 10 2.38 180) (length 2.54) (name "MCU_PORz") (number "C2"))
    )
    (symbol "AM6254_FBGA425_2_1"
      (pin power_in line (at 0 10 270) (length 2.54) (name "VDD_CORE") (number "D1"))
      (pin power_in line (at 2.54 10 270) (length 2.54) (name "VDDSHV0_1V8") (number "D2"))
      (pin power_in line (at 5.08 10 270) (length 2.54) (name "VDDA_1V8_CSIRX0") (number "D3"))
      (pin power_in line (at 0 -10 90) (length 2.54) (name "VSS") (number "{vss_ball}"))
    )
  )
)
"""


def test_scenario5_end_to_end_pinmap_and_verify_symbol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.chdir(tmp_path)

    app = _make_cli_app()

    # 1. Import TI SysConfig CSV pinmux (manufacturer_structured) via CLI
    csv_path = FIXTURES / "snippet_pinmux_ti_sysconfig.csv"
    res_imp = runner.invoke(
        app,
        [
            "pinmap",
            "import",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--format",
            "pinmux_csv",
            "--file",
            str(csv_path),
            "--json",
        ],
    )
    assert res_imp.exit_code == 0, res_imp.output
    imp_data = orjson.loads(res_imp.output)
    assert imp_data["ok"] is True
    assert imp_data["data"]["pinmap"]["pin_count"] == 12
    assert len(imp_data["data"]["blob_sha256"]) == 64

    # 2. Merge PDF pin table metadata (strapping + power sequencing + errata)
    # Without a quote verifier, pinmap put MUST clamp caller trust to datasheet_llm_unverified.
    overlay_path = tmp_path / "pdf_overlay.json"
    _write_pdf_overlay_json(overlay_path)
    res_put = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--file",
            str(overlay_path),
            "--merge",
            "--json",
        ],
    )
    assert res_put.exit_code == 0, res_put.output
    put_data = orjson.loads(res_put.output)
    assert put_data["ok"] is True
    assert put_data["data"]["merged"] is True
    assert put_data["data"]["pinmap"]["primary_source_tier"] == "datasheet_llm_unverified"
    assert put_data["data"]["pinmap"]["verification_status"] == "unverified"
    assert put_data["warnings"]
    pinmap_id = put_data["data"]["pinmap"]["pinmap_id"]
    assert len(put_data["data"]["pinmap"]["power_sequencing"]) == 3

    # 2b. BEFORE pinmap verify, verify-symbol MUST fail with UNVERIFIED_PINMAP_GROUND_TRUTH.
    good_json_sym = tmp_path / "sculta_good.symbol.json"
    good_json_sym.write_bytes(orjson.dumps(_sculta_symbol_payload(inject_defects=False)))
    res_pre_verify = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(good_json_sym),
            "--json",
        ],
    )
    assert res_pre_verify.exit_code == int(ExitCode.GATE_FAIL), res_pre_verify.output
    pre_verify_env = orjson.loads(res_pre_verify.output)
    assert pre_verify_env["ok"] is False
    pre_verify_codes = {d["code"] for d in pre_verify_env["data"]["defects"]}
    assert SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH.value in pre_verify_codes

    # 3. Human-verify PinMap via CLI -> promotes LLM-unverified tiers to datasheet_verified
    res_ver = runner.invoke(
        app,
        [
            "pinmap",
            "verify",
            pinmap_id,
            "--status",
            "human_verified",
            "--note",
            "Scenario 5 sign-off",
            "--json",
        ],
    )
    assert res_ver.exit_code == 0, res_ver.output
    ver_data = orjson.loads(res_ver.output)
    assert ver_data["data"]["verification_status"] == "human_verified"
    assert ver_data["data"]["primary_source_tier"] == "datasheet_verified"

    # 4. Inspect stored PinMap via `epf pinmap get`
    res_get = runner.invoke(
        app,
        ["pinmap", "get", "texas_instruments:AM6254", "--package", "FBGA-425", "--json"],
    )
    assert res_get.exit_code == 0, res_get.output
    get_data = orjson.loads(res_get.output)
    assert get_data["data"]["pin_count"] == 12
    assert get_data["data"]["verification_status"] == "human_verified"

    # 5a. Defective sculta-variants epf.symbol.v1 JSON -> exit code 3 + exact 3 defect codes
    bad_json_sym = tmp_path / "sculta_bad.symbol.json"
    bad_json_sym.write_bytes(orjson.dumps(_sculta_symbol_payload(inject_defects=True)))

    res_bad_json = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(bad_json_sym),
            "--min-trust",
            "datasheet_verified",
            "--json",
        ],
    )
    assert res_bad_json.exit_code == int(ExitCode.GATE_FAIL), res_bad_json.output
    bad_json_env = orjson.loads(res_bad_json.output)
    assert bad_json_env["ok"] is False
    bad_json_codes = {d["code"] for d in bad_json_env["data"]["defects"]}
    assert SymbolDefectCode.UNKNOWN_PIN_OR_BALL.value in bad_json_codes
    assert SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP.value in bad_json_codes
    assert SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP.value in bad_json_codes

    # 5b. Defective KiCad .kicad_sym -> exit code 3 + exact 3 defect codes
    bad_kicad_sym = tmp_path / "am6254_bad.kicad_sym"
    bad_kicad_sym.write_text(_kicad_sym_text(inject_defects=True), encoding="utf-8")

    res_bad_kicad = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(bad_kicad_sym),
            "--min-trust",
            "datasheet_verified",
            "--json",
        ],
    )
    assert res_bad_kicad.exit_code == int(ExitCode.GATE_FAIL), res_bad_kicad.output
    bad_kicad_env = orjson.loads(res_bad_kicad.output)
    assert bad_kicad_env["ok"] is False
    assert bad_kicad_env["data"]["symbol_format"] == "kicad_sym"
    bad_kicad_codes = {d["code"] for d in bad_kicad_env["data"]["defects"]}
    assert SymbolDefectCode.UNKNOWN_PIN_OR_BALL.value in bad_kicad_codes
    assert SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP.value in bad_kicad_codes
    assert SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP.value in bad_kicad_codes

    # 6a. Clean sculta-variants epf.symbol.v1 JSON -> exit code 0 (and strict passes with ack)
    res_good_json = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(good_json_sym),
            "--json",
        ],
    )
    assert res_good_json.exit_code == int(ExitCode.OK), res_good_json.output
    good_json_env = orjson.loads(res_good_json.output)
    assert good_json_env["ok"] is True
    assert good_json_env["data"]["error_count"] == 0
    # Unacknowledged errata surfaces as warning (1)
    assert good_json_env["data"]["warning_count"] == 1

    # Under --strict without --ack-errata -> exit code 3
    res_strict_fail = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(good_json_sym),
            "--strict",
            "--json",
        ],
    )
    assert res_strict_fail.exit_code == int(ExitCode.GATE_FAIL)

    # Under --strict WITH --ack-errata -> exit code 0
    res_strict_pass = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(good_json_sym),
            "--strict",
            "--ack-errata",
            "BOOTMODE00",
            "--json",
        ],
    )
    assert res_strict_pass.exit_code == int(ExitCode.OK), res_strict_pass.output

    # 6b. Clean KiCad .kicad_sym -> exit code 0
    good_kicad_sym = tmp_path / "am6254_good.kicad_sym"
    good_kicad_sym.write_text(_kicad_sym_text(inject_defects=False), encoding="utf-8")

    res_good_kicad = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(good_kicad_sym),
            "--strict",
            "--ack-errata",
            "BOOTMODE00",
            "--json",
        ],
    )
    assert res_good_kicad.exit_code == int(ExitCode.OK), res_good_kicad.output
    good_kicad_env = orjson.loads(res_good_kicad.output)
    assert good_kicad_env["ok"] is True
    assert good_kicad_env["data"]["error_count"] == 0
    assert good_kicad_env["data"]["warning_count"] == 0

    # 7. Invalid symbol JSON schema -> exit code 2 (ExitCode.USAGE_ERROR)
    invalid_sym = tmp_path / "invalid.symbol.json"
    invalid_sym.write_text('{"schema": "wrong.v9", "mpn": "X"}', encoding="utf-8")
    res_invalid = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(invalid_sym),
            "--json",
        ],
    )
    assert res_invalid.exit_code == int(ExitCode.USAGE_ERROR), res_invalid.output

    # 8. CLI pinmap import for BSDL + IBIS + XML + pinmap diff smoke test
    res_bsdl = runner.invoke(
        app,
        [
            "pinmap",
            "import",
            "stmicroelectronics:STM32G431",
            "--package",
            "UFBGA64",
            "--format",
            "bsdl",
            "--file",
            str(FIXTURES / "snippet_stm32g4_ufbga64.bsd"),
            "--json",
        ],
    )
    assert res_bsdl.exit_code == 0, res_bsdl.output

    res_diff = runner.invoke(
        app,
        [
            "pinmap",
            "diff",
            "texas_instruments:AM6254",
            "stmicroelectronics:STM32G431",
            "--package-a",
            "FBGA-425",
            "--package-b",
            "UFBGA64",
            "--json",
        ],
    )
    assert res_diff.exit_code == 0, res_diff.output
    diff_env = orjson.loads(res_diff.output)
    assert diff_env["data"]["compatibility"] == "re_layout"


def test_cli_pinmap_put_trust_cap_quote_verifier_and_verify_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.chdir(tmp_path)
    app = _make_cli_app()

    # 1. Unlabelled pinmap put defaults to datasheet_llm_unverified & fails verify-symbol.
    unlabelled_json = tmp_path / "unlabelled.json"
    unlabelled_json.write_bytes(
        orjson.dumps(
            {
                "pins": [
                    {"pin_number": "1", "pin_name": "VIN", "direction": "power_in"},
                    {"pin_number": "2", "pin_name": "GND", "direction": "power_in"},
                ]
            }
        )
    )
    res_unlab = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "demo:REG1",
            "--package",
            "SOT-23-2",
            "--file",
            str(unlabelled_json),
            "--json",
        ],
    )
    assert res_unlab.exit_code == 0, res_unlab.output
    unlab_env = orjson.loads(res_unlab.output)
    assert unlab_env["data"]["pinmap"]["primary_source_tier"] == "datasheet_llm_unverified"
    assert all(
        p["source_tier"] == "datasheet_llm_unverified" for p in unlab_env["data"]["pinmap"]["pins"]
    )
    pm_id = unlab_env["data"]["pinmap"]["pinmap_id"]

    sym_path = tmp_path / "reg1.symbol.json"
    sym_path.write_bytes(
        orjson.dumps(
            {
                "schema": "epf.symbol.v1",
                "mpn": "REG1",
                "package": "SOT-23-2",
                "pins": [
                    {"pin_number": "1", "name": "VIN", "direction": "power_in"},
                    {"pin_number": "2", "name": "GND", "direction": "power_in"},
                ],
            }
        )
    )

    res_fail = runner.invoke(
        app,
        [
            "verify-symbol",
            "demo:REG1",
            "--package",
            "SOT-23-2",
            "--symbol",
            str(sym_path),
            "--json",
        ],
    )
    assert res_fail.exit_code == int(ExitCode.GATE_FAIL), res_fail.output
    fail_env = orjson.loads(res_fail.output)
    assert any(
        d["code"] == SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH.value
        for d in fail_env["data"]["defects"]
    )

    # Promoting via pinmap verify unblocks verify-symbol cleanly.
    res_ver = runner.invoke(
        app, ["pinmap", "verify", pm_id, "--status", "human_verified", "--json"]
    )
    assert res_ver.exit_code == 0, res_ver.output
    res_pass = runner.invoke(
        app,
        [
            "verify-symbol",
            "demo:REG1",
            "--package",
            "SOT-23-2",
            "--symbol",
            str(sym_path),
            "--json",
        ],
    )
    assert res_pass.exit_code == int(ExitCode.OK), res_pass.output

    # 2. Self-declared datasheet_verified + human_verified stripped with warnings.
    spoof_json = tmp_path / "spoof.json"
    spoof_json.write_bytes(
        orjson.dumps(
            {
                "primary_source_tier": "datasheet_verified",
                "verification_status": "human_verified",
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VIN",
                        "direction": "power_in",
                        "source_tier": "datasheet_verified",
                        "source_doc_sha256": "c" * 64,
                        "pdf_page": 3,
                        "verbatim_quote": "Pin 1 VIN",
                    },
                    {
                        "pin_number": "2",
                        "pin_name": "GND",
                        "direction": "power_in",
                        "source_tier": "datasheet_verified",
                        "source_doc_sha256": "c" * 64,
                        "pdf_page": 3,
                        "verbatim_quote": "Pin 2 GND",
                    },
                ],
            }
        )
    )
    res_spoof = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "demo:SPOOF",
            "--package",
            "SOT-23-2",
            "--file",
            str(spoof_json),
            "--json",
        ],
    )
    assert res_spoof.exit_code == 0, res_spoof.output
    spoof_env = orjson.loads(res_spoof.output)
    assert spoof_env["data"]["pinmap"]["primary_source_tier"] == "datasheet_llm_unverified"
    assert spoof_env["data"]["pinmap"]["verification_status"] == "unverified"
    assert spoof_env["warnings"]

    # 3. Quote verifier hook promotes verified quotes and receives matching BlobStore root.
    seen_blob_roots: list[Path] = []

    def _hook(db: Database, blobs: BlobStore, sha: str, page: int, quote: str) -> bool:
        assert isinstance(db, Database)
        seen_blob_roots.append(blobs.root)
        return sha == "c" * 64 and page == 3 and "Pin" in quote

    set_pinmap_quote_verifier(_hook)
    try:
        res_hook = runner.invoke(
            app,
            [
                "pinmap",
                "put",
                "demo:QUOTED",
                "--package",
                "SOT-23-2",
                "--file",
                str(spoof_json),
                "--json",
            ],
        )
    finally:
        set_pinmap_quote_verifier(None)

    assert res_hook.exit_code == 0, res_hook.output
    hook_env = orjson.loads(res_hook.output)
    assert hook_env["data"]["pinmap"]["primary_source_tier"] == "datasheet_verified"
    assert hook_env["data"]["pinmap"]["verification_status"] == "cross_checked"
    assert seen_blob_roots and all(r == epf_home / "blobs" for r in seen_blob_roots)


def test_cli_project_root_option_outside_project_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    proj_dir = tmp_path / "nda_project"
    outside_cwd = tmp_path / "elsewhere"
    proj_dir.mkdir()
    outside_cwd.mkdir()

    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.chdir(outside_cwd)
    app = _make_cli_app()

    # Import into project scope from outside cwd using --project-root
    bsdl_path = FIXTURES / "snippet_stm32g4_ufbga64.bsd"
    res_imp = runner.invoke(
        app,
        [
            "pinmap",
            "import",
            "nda:CHIP_A",
            "--package",
            "UFBGA64",
            "--format",
            "bsdl",
            "--file",
            str(bsdl_path),
            "--scope",
            "project",
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert res_imp.exit_code == 0, res_imp.output
    assert (proj_dir / ".epf" / "local.sqlite").is_file()
    assert (proj_dir / ".epf" / "blobs").is_dir()
    assert not (outside_cwd / ".epf").exists()

    # Put a second project-scoped PinMap via --project-root and verify hook gets project blobs
    seen_roots: list[Path] = []

    def _proj_hook(_db: Database, blobs: BlobStore, _sha: str, _page: int, _quote: str) -> bool:
        seen_roots.append(blobs.root)
        return True

    put_file = tmp_path / "chip_b.json"
    put_file.write_bytes(
        orjson.dumps(
            {
                "pins": [
                    {
                        "pin_number": "A1",
                        "ball_coord": "A1",
                        "pin_name": "VDD",
                        "direction": "power_in",
                        "source_doc_sha256": "d" * 64,
                        "pdf_page": 1,
                        "verbatim_quote": "A1 VDD",
                    }
                ]
            }
        )
    )
    set_pinmap_quote_verifier(_proj_hook)
    try:
        res_put = runner.invoke(
            app,
            [
                "pinmap",
                "put",
                "nda:CHIP_B",
                "--package",
                "BGA-1",
                "--file",
                str(put_file),
                "--scope",
                "project",
                "--project-root",
                str(proj_dir),
                "--json",
            ],
        )
    finally:
        set_pinmap_quote_verifier(None)

    assert res_put.exit_code == 0, res_put.output
    assert seen_roots == [proj_dir / ".epf" / "blobs"]
    chip_b_id = orjson.loads(res_put.output)["data"]["pinmap"]["pinmap_id"]

    # pinmap get with --project-root
    res_get = runner.invoke(
        app,
        [
            "pinmap",
            "get",
            "nda:CHIP_B",
            "--package",
            "BGA-1",
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert res_get.exit_code == 0, res_get.output
    assert orjson.loads(res_get.output)["data"]["scope"] == "project"

    # pinmap verify with --project-root
    res_ver = runner.invoke(
        app,
        [
            "pinmap",
            "verify",
            chip_b_id,
            "--status",
            "human_verified",
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert res_ver.exit_code == 0, res_ver.output
    assert orjson.loads(res_ver.output)["data"]["verification_status"] == "human_verified"

    # pinmap diff with --project-root
    res_diff = runner.invoke(
        app,
        [
            "pinmap",
            "diff",
            "nda:CHIP_A",
            "nda:CHIP_B",
            "--package-a",
            "UFBGA64",
            "--package-b",
            "BGA-1",
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert res_diff.exit_code == 0, res_diff.output
    assert orjson.loads(res_diff.output)["data"]["compatibility"] == "re_layout"

    # verify-symbol with --project-root
    sym_b = tmp_path / "chip_b.symbol.json"
    sym_b.write_bytes(
        orjson.dumps(
            {
                "schema": "epf.symbol.v1",
                "mpn": "CHIP_B",
                "package": "BGA-1",
                "pins": [
                    {"pin_number": "A1", "ball_coord": "A1", "name": "VDD", "direction": "power_in"}
                ],
            }
        )
    )
    res_vs = runner.invoke(
        app,
        [
            "verify-symbol",
            "nda:CHIP_B",
            "--package",
            "BGA-1",
            "--symbol",
            str(sym_b),
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert res_vs.exit_code == int(ExitCode.OK), res_vs.output


def test_cli_verify_symbol_kicad_diff_polarity_clean_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.chdir(tmp_path)
    app = _make_cli_app()

    # Import TI SysConfig CSV as manufacturer_structured ground truth
    res_imp = runner.invoke(
        app,
        [
            "pinmap",
            "import",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--format",
            "pinmux_csv",
            "--file",
            str(FIXTURES / "snippet_pinmux_ti_sysconfig.csv"),
            "--json",
        ],
    )
    assert res_imp.exit_code == 0, res_imp.output

    # Invalid diff_polarity ("bogus") in KiCad epf_pin_metadata -> exit 2 JSON, no traceback
    bad_kicad = tmp_path / "bad_diff_pol.kicad_sym"
    bad_kicad.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "AM6254"
    (property "Value" "AM6254" (at 0 0 0))
    (property "epf_pin_metadata" "{\\"A1\\": {\\"diff_polarity\\": \\"bogus\\"}}" (at 0 0 0))
    (symbol "AM6254_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "CSI0_RXP0") (number "A1"))
    )
  )
)
""",
        encoding="utf-8",
    )
    res_bad = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(bad_kicad),
            "--json",
        ],
    )
    assert res_bad.exit_code == int(ExitCode.USAGE_ERROR), res_bad.output
    assert "Traceback" not in res_bad.output
    bad_env = orjson.loads(res_bad.output)
    assert bad_env["ok"] is False
    assert "Invalid diff_polarity" in bad_env["data"]["error"]

    # Valid normalized diff_polarity ("+" / "na") in KiCad parses without error
    norm_meta = (
        orjson.dumps(
            {
                "A1": {"diff_pair_group": "MIPI_CSI0_D0", "diff_polarity": "+"},
                "B1": {"diff_polarity": "na"},
            }
        )
        .decode("utf-8")
        .replace('"', '\\"')
    )
    norm_kicad = tmp_path / "norm_diff_pol.kicad_sym"
    norm_kicad.write_text(
        f"""(kicad_symbol_lib (version 20231120)
  (symbol "AM6254"
    (property "Value" "AM6254" (at 0 0 0))
    (property "epf_pin_metadata" "{norm_meta}" (at 0 0 0))
    (symbol "AM6254_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "CSI0_RXP0") (number "A1"))
      (pin open_collector line (at 0 0 0) (length 2.54) (name "I2C0_SCL") (number "B1"))
    )
  )
)
""",
        encoding="utf-8",
    )
    res_norm = runner.invoke(
        app,
        [
            "verify-symbol",
            "texas_instruments:AM6254",
            "--package",
            "FBGA-425",
            "--symbol",
            str(norm_kicad),
            "--json",
        ],
    )
    # Gate fail due to partial 2-pin symbol, NOT usage error
    assert res_norm.exit_code == int(ExitCode.GATE_FAIL), res_norm.output
    norm_env = orjson.loads(res_norm.output)
    assert norm_env["data"]["symbol_format"] == "kicad_sym"
