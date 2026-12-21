"""End-to-end integration tests for wired ``epf`` CLI, cross-module hooks, and verifier polish."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import orjson
import pymupdf
import pytest
from typer.testing import CliRunner

from epf.cli.main import app
from epf.core.blobs import BlobStore
from epf.core.config import EpfConfig
from epf.core.db import Database
from epf.core.models import CanonicalPart, ExitCode
from epf.openness.gate import check_openness, evaluate_for_search
from epf.openness.indexers import (
    index_libcamera_tree,
    index_linux_tree,
    index_whence_file,
)
from epf.openness.models import OpennessOverride
from epf.openness.store import OpennessStore
from epf.sourcing.base import QuotaExhaustedError, UpstreamError
from epf.sourcing.digikey import DIGIKEY_PROVIDER, DigiKeyAdapter
from epf.sourcing.query import ConstraintParseError, parse_constraint
from epf.sourcing.quota import RateLimitBudgeter

LINUX_SHA = "87b69755cfd30f028f8f8822a7f1ea88036f7d88"
LIBCAM_SHA = "9b18b4427c28a51ceb895f92847adc5f60cfbdfd"
FW_SHA = "8ac1360fee2a2144c9ece5a629fc868562ac5985"

runner = CliRunner()


def _new_pdf(text: str) -> bytes:
    opener: Any = pymupdf.open
    doc: Any = opener()
    page: Any = doc.new_page()
    page.insert_text((72, 72), text)
    pdf_bytes: bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _build_corrupted_cmap_pdf() -> bytes:
    """Create a valid PDF whose extracted text contains missing-ToUnicode control bytes."""
    opener: Any = pymupdf.open
    doc: Any = opener()
    page: Any = doc.new_page()
    # Embed literal control byte U+0003 inside the text layer to simulate broken ToUnicode CMap.
    page.insert_text((72, 72), "PIN 1 VCC\x03 1.8V POWER_IN SEQ_CORE")
    pdf_bytes: bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _setup_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    epf_home = tmp_path / "epf_home"
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_SECRET", raising=False)
    return epf_home, cfg_path


def _build_openness_index(epf_home: Path, tmp_path: Path) -> Path:
    linux_dir = tmp_path / "linux"
    libcam_dir = tmp_path / "libcamera"
    fw_dir = tmp_path / "linux-firmware"

    (linux_dir / "drivers/media/i2c").mkdir(parents=True)
    (linux_dir / "drivers/media/i2c/imx219.c").write_text(
        "static const struct of_device_id imx219_dt_ids[] = {\n"
        '    { .compatible = "sony,imx219" },\n'
        "};\n",
        encoding="utf-8",
    )
    (linux_dir / "drivers/media/i2c/barecam.c").write_text(
        "static const struct of_device_id barecam_dt_ids[] = {\n"
        '    { .compatible = "omnivision,barecam" },\n'
        "};\n",
        encoding="utf-8",
    )
    (linux_dir / "drivers/gpu/drm/panel").mkdir(parents=True)
    (linux_dir / "drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c").write_text(
        "static const struct of_device_id s6e3fa7_of_match[] = {\n"
        '    { .compatible = "samsung,s6e3fa7-ams559nk06" },\n'
        "};\n",
        encoding="utf-8",
    )
    (libcam_dir / "src/libcamera/sensor").mkdir(parents=True)
    (libcam_dir / "src/libcamera/sensor/camera_sensor_properties.cpp").write_text(
        "static const std::map<std::string, Properties> sensorProps = {\n"
        '    { "imx219", {\n'
        "        .unitCellSize = { 1120, 1120 },\n"
        "    } },\n"
        "};\n",
        encoding="utf-8",
    )
    fw_dir.mkdir(parents=True)
    (fw_dir / "WHENCE").write_text(
        "--------------------------------------------------------------------------\n"
        "Driver: ath10k - Qualcomm Atheros wireless driver\n"
        "File: ath10k/WCN3990/hw1.0/firmware-5.bin\n"
        "Licence: Redistributable. See LICENSE.ath10k.\n",
        encoding="utf-8",
    )

    openness_db = epf_home / "openness" / "upstream.sqlite"
    with OpennessStore(openness_db) as store:
        index_linux_tree(linux_dir, LINUX_SHA, store)
        index_libcamera_tree(libcam_dir, LIBCAM_SHA, store)
        index_whence_file(fw_dir, FW_SHA, store)
        assert isinstance(
            OpennessOverride(
                identifier="dummy",
                openness_class="unknown",  # type: ignore[arg-type]
                evidence_url_or_ref="ref",
            ),
            OpennessOverride,
        )
    return openness_db


def test_cli_help_lists_all_wired_commands() -> None:
    root_res = runner.invoke(app, ["--help"])
    assert root_res.exit_code == 0
    for expected in (
        "config",
        "search",
        "part",
        "datasheet",
        "spec",
        "pinmap",
        "verify-symbol",
        "openness",
        "catalog",
        "ecad",
        "bom",
    ):
        assert expected in root_res.output

    sub_checks = {
        ("part",): ("get", "compare", "alternates", "add-custom", "promote"),
        ("datasheet",): ("fetch", "index", "locate", "slice"),
        ("spec",): ("get", "put", "verify", "conflicts"),
        ("pinmap",): ("import", "get", "put", "verify", "diff"),
        ("openness",): ("sync", "check", "put", "status"),
        ("catalog",): ("sync", "status"),
        ("ecad",): ("check", "link"),
        ("bom",): ("init", "add", "import", "export", "check", "price", "risk", "lock", "diff"),
        ("config",): ("init", "doctor", "quota"),
    }
    for cmd_path, subcmds in sub_checks.items():
        res = runner.invoke(app, [*cmd_path, "--help"])
        assert res.exit_code == 0, f"{cmd_path} --help failed: {res.output}"
        for sub in subcmds:
            assert sub in res.output, f"Missing {sub!r} under {cmd_path}"


def test_m1_m4_openness_hook_end_to_end_and_r2_fixes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    epf_home, _ = _setup_env(monkeypatch, tmp_path)
    openness_db = _build_openness_index(epf_home, tmp_path)

    # Seed local KB parts spanning cases A, B, D.
    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        for mfr, mpn, desc in (
            ("omnivision", "BARECAM", "CMOS camera module without libcamera"),
            ("sony", "IMX219", "8MP CMOS camera sensor"),
            ("samsung", "S6E3FA7", "AMOLED display panel"),
            ("sony", "IMX219PQH5-C", "Orderable camera sensor SKU"),
        ):
            db.upsert_part(
                CanonicalPart(
                    manufacturer_norm=mfr,
                    manufacturer_display=mfr.title(),
                    mpn_norm=mpn.upper().replace("-", ""),
                    mpn_display=mpn,
                    base_electrical_key=f"{mfr}:{mpn}",
                    category="sensors_cameras_displays",
                    description=desc,
                )
            )

    # Cases A, B, D via wired CLI using `--openness strict` alias (Case E).
    res = runner.invoke(
        app,
        [
            "search",
            "--category",
            "sensors_cameras_displays",
            "--source",
            "local",
            "--openness",
            "strict",
            "--include-failed",
            "--json",
        ],
    )
    assert res.exit_code == int(ExitCode.OK), res.output
    data = orjson.loads(res.output)["data"]
    verdicts = {row["mpn"]: row["openness_verdict"] for row in data["results"]}
    assert verdicts["BARECAM"] == "FAIL"
    assert verdicts["IMX219"] == "PASS"
    assert verdicts["S6E3FA7"] == "PASS"
    assert verdicts["IMX219PQH5-C"] == "UNKNOWN_OPENNESS"

    # Case E: invalid --openness policy exits 2 with clean JSON envelope, no traceback.
    bad_pol = runner.invoke(
        app,
        ["search", "--source", "local", "--openness", "bogus", "--json"],
    )
    assert bad_pol.exit_code == int(ExitCode.USAGE_ERROR)
    assert "Traceback" not in bad_pol.output
    bad_payload = orjson.loads(bad_pol.output)
    assert bad_payload["ok"] is False

    # R2-1: evaluate_for_search still catches V4L2 camera under unrecognized category string.
    with OpennessStore(openness_db, read_only=True) as store:
        v_r21, _flags = evaluate_for_search("barecam", "acme", "open-phone-strict", store=store)
        assert v_r21 == "FAIL"

        # R2-2: version segment "hw1" does not falsely match ath10k/WCN3990/hw1.0.
        hw_res = check_openness("hw1", store=store, policy="open-phone-strict")
        assert hw_res.verdict.value == "UNKNOWN_OPENNESS"

        # R2-3: malformed leading/trailing empty-segment comma queries return UNKNOWN_OPENNESS.
        for bad_ident in (",imx219", "sony,"):
            mal_res = check_openness(bad_ident, store=store, policy="open-phone-strict")
            assert mal_res.verdict.value == "UNKNOWN_OPENNESS"


def test_m2b_m2a_quote_verifier_hook_and_p3_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    epf_home, _ = _setup_env(monkeypatch, tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()

    # Create and fetch/index a clean PDF and a corrupted-CMap PDF in global BlobStore.
    clean_pdf_path = tmp_path / "clean_ic.pdf"
    clean_pdf_path.write_bytes(
        _new_pdf("Pin 1 VDD 1.8V Power Supply Input\nPin 2 GND Ground Reference")
    )
    corrupt_pdf_path = tmp_path / "corrupt_ic.pdf"
    corrupt_pdf_path.write_bytes(_build_corrupted_cmap_pdf())

    fetch_clean = runner.invoke(app, ["datasheet", "fetch", str(clean_pdf_path), "--json"])
    assert fetch_clean.exit_code == 0, fetch_clean.output
    clean_sha = orjson.loads(fetch_clean.output)["data"]["sha256"]

    idx_clean = runner.invoke(app, ["datasheet", "index", clean_sha, "--json"])
    assert idx_clean.exit_code == 0, idx_clean.output

    fetch_corrupt = runner.invoke(app, ["datasheet", "fetch", str(corrupt_pdf_path), "--json"])
    assert fetch_corrupt.exit_code == 0, fetch_corrupt.output
    corrupt_sha = orjson.loads(fetch_corrupt.output)["data"]["sha256"]

    idx_corrupt = runner.invoke(app, ["datasheet", "index", corrupt_sha, "--json"])
    assert idx_corrupt.exit_code == 0, idx_corrupt.output

    # 1. Valid quote -> promotes to datasheet_verified and verify-symbol exits 0.
    valid_pinmap = tmp_path / "valid_pinmap.json"
    valid_pinmap.write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VDD",
                        "direction": "power_in",
                        "source_doc_sha256": clean_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "Pin 1 VDD 1.8V Power Supply Input",
                    },
                    {
                        "pin_number": "2",
                        "pin_name": "GND",
                        "direction": "power_in",
                        "source_doc_sha256": clean_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "Pin 2 GND Ground Reference",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    put_ok = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "acme:GOODIC",
            "--package",
            "SOT-23-2",
            "--file",
            str(valid_pinmap),
            "--json",
        ],
    )
    assert put_ok.exit_code == 0, put_ok.output
    stored_ok = orjson.loads(put_ok.output)["data"]["pinmap"]
    assert stored_ok["primary_source_tier"] == "datasheet_verified"

    sym_file = tmp_path / "sym.json"
    sym_file.write_text(
        json.dumps(
            {
                "schema": "epf.symbol.v1",
                "mpn": "acme:GOODIC",
                "package": "SOT-23-2",
                "pins": [
                    {"pin_number": "1", "name": "VDD", "direction": "power_in"},
                    {"pin_number": "2", "name": "GND", "direction": "power_in"},
                ],
            }
        ),
        encoding="utf-8",
    )
    ver_ok = runner.invoke(
        app,
        [
            "verify-symbol",
            "acme:GOODIC",
            "--package",
            "SOT-23-2",
            "--symbol",
            str(sym_file),
            "--json",
        ],
    )
    assert ver_ok.exit_code == 0, ver_ok.output

    # 2. Fabricated quote -> stays datasheet_llm_unverified and verify-symbol exits 3.
    fake_pinmap = tmp_path / "fake_pinmap.json"
    fake_pinmap.write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VDD",
                        "direction": "power_in",
                        "source_doc_sha256": clean_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "Completely fabricated pin quote line",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    put_fake = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "acme:FAKEIC",
            "--package",
            "SOT-23-1",
            "--file",
            str(fake_pinmap),
            "--json",
        ],
    )
    assert put_fake.exit_code == 0, put_fake.output
    assert (
        orjson.loads(put_fake.output)["data"]["pinmap"]["primary_source_tier"]
        == "datasheet_llm_unverified"
    )
    sym_fake = tmp_path / "sym_fake.json"
    sym_fake.write_text(
        json.dumps(
            {
                "schema": "epf.symbol.v1",
                "mpn": "acme:FAKEIC",
                "package": "SOT-23-1",
                "pins": [{"pin_number": "1", "name": "VDD", "direction": "power_in"}],
            }
        ),
        encoding="utf-8",
    )
    ver_fake = runner.invoke(
        app,
        [
            "verify-symbol",
            "acme:FAKEIC",
            "--package",
            "SOT-23-1",
            "--symbol",
            str(sym_fake),
            "--json",
        ],
    )
    assert ver_fake.exit_code == int(ExitCode.GATE_FAIL)

    # 3. Corrupted-CMap PDF quote -> never promotes even if substring matches.
    corrupt_pinmap = tmp_path / "corrupt_pinmap.json"
    corrupt_pinmap.write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VCC",
                        "direction": "power_in",
                        "source_doc_sha256": corrupt_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "PIN 1 VCC 1.8V POWER_IN SEQ_CORE",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    put_corrupt = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "acme:CORRUPTIC",
            "--package",
            "SOT-23-1",
            "--file",
            str(corrupt_pinmap),
            "--json",
        ],
    )
    assert put_corrupt.exit_code == 0, put_corrupt.output
    assert (
        orjson.loads(put_corrupt.output)["data"]["pinmap"]["primary_source_tier"]
        == "datasheet_llm_unverified"
    )

    # 4. M2b P3 guards: reject --status unverified and payload key/package mismatch.
    bad_ver = runner.invoke(
        app,
        [
            "pinmap",
            "verify",
            stored_ok["pinmap_id"],
            "--status",
            "unverified",
            "--json",
        ],
    )
    assert bad_ver.exit_code == int(ExitCode.USAGE_ERROR)

    mismatch_pm = tmp_path / "mismatch.json"
    mismatch_pm.write_text(
        json.dumps(
            {
                "base_electrical_key": "evil:OTHER",
                "package_code": "QFN-99",
                "pins": [{"pin_number": "1", "pin_name": "VDD"}],
            }
        ),
        encoding="utf-8",
    )
    bad_put = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "acme:CLIKEY",
            "--package",
            "SOT-23-2",
            "--file",
            str(mismatch_pm),
            "--json",
        ],
    )
    assert bad_put.exit_code == int(ExitCode.USAGE_ERROR)
    assert isinstance(BlobStore(epf_home / "blobs"), BlobStore)


def test_nda_isolation_across_wired_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    epf_home, _ = _setup_env(monkeypatch, tmp_path)
    project_root = tmp_path / "nda_proj"
    project_root.mkdir()
    monkeypatch.chdir(project_root)

    nda_pdf = tmp_path / "secret_soc.pdf"
    nda_pdf.write_bytes(_new_pdf("CONFIDENTIAL SOC X999 Datasheet"))

    add_res = runner.invoke(
        app,
        [
            "part",
            "add-custom",
            "--manufacturer",
            "SecretCorp",
            "--mpn",
            "SOC-X999-NDA",
            "--datasheet",
            str(nda_pdf),
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert add_res.exit_code == 0, add_res.output
    assert not (epf_home / "kb.sqlite").exists()

    search_res = runner.invoke(app, ["search", "SOC-X999-NDA", "--source", "local", "--json"])
    assert search_res.exit_code == 0, search_res.output
    results = orjson.loads(search_res.output)["data"]["results"]
    assert [r["mpn"] for r in results] == ["SOC-X999-NDA"]

    with Database(epf_home / "kb.sqlite", read_only=True) as global_db:
        count = int(global_db.connection.execute("SELECT COUNT(*) FROM parts").fetchone()[0])
        assert count == 0


def test_f6_f7_f8_f9_regressions(tmp_path: Path) -> None:
    # F6: non-object JSON in DigiKey token cache returns None instead of AttributeError.
    token_path = tmp_path / "token.json"
    token_path.write_bytes(b"[]")
    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        adapter = DigiKeyAdapter(
            db,
            config=EpfConfig(),
            token_cache_path=token_path,
            client_id="cid",
            client_secret="csec",
        )
        try:
            assert adapter._load_token_from_file() is None
        finally:
            adapter.close()

    # F7: short 429 retry-after preserves remaining_day after burst window elapses.
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    clock = [now]
    with Database(tmp_path / "quota.sqlite") as db:
        db.migrate()
        budgeter = RateLimitBudgeter(db, clock=lambda: clock[0])
        budgeter.record_response(
            DIGIKEY_PROVIDER,
            200,
            {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "10"},
        )
        budgeter.record_response(DIGIKEY_PROVIDER, 429, {"retry-after": "30"})
        clock[0] = now + timedelta(seconds=31)
        status = budgeter.get_status(DIGIKEY_PROVIDER)
        assert status.remaining_day == 10
        with pytest.raises(QuotaExhaustedError):
            budgeter.check_before_request(DIGIKEY_PROVIDER)

    # F8: mixed-case mOhm constraint parses; non-numeric SI condition rejected.
    c_ohm = parse_constraint("rds_on_ohm <= 10mOhm")
    assert c_ohm.target_num == pytest.approx(0.01)
    assert c_ohm.target_unit == "ohm"
    with pytest.raises(ConstraintParseError):
        parse_constraint("rds_on_ohm@vgs=abc <= 10mOhm")

    # F9: malformed JSON on HTTP 200 raises UpstreamError cleanly.
    def _bad_json_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 600})
        return httpx.Response(200, content=b"{", headers={"content-type": "application/json"})

    with Database(tmp_path / "dk_badjson.sqlite") as db:
        db.migrate()
        adapter = DigiKeyAdapter(
            db,
            config=EpfConfig(),
            transport=httpx.MockTransport(_bad_json_handler),
            client_id="cid",
            client_secret="csec",
        )
        try:
            with pytest.raises(UpstreamError, match="Malformed JSON"):
                adapter.get_part("TPS62840DLCR")
        finally:
            adapter.close()


def test_glue_r2_regressions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    epf_home, _ = _setup_env(monkeypatch, tmp_path)

    # P1-1: short 429 near UTC midnight rolls over to full daily quota once midnight passes,
    # while mid-day burst cooldown preserves remaining_day until midnight.
    with Database(tmp_path / "quota_midnight.sqlite") as db:
        db.migrate()
        clock = [datetime(2026, 12, 20, 23, 59, 40, tzinfo=UTC)]
        budgeter = RateLimitBudgeter(db, clock=lambda: clock[0])
        budgeter.record_response(
            DIGIKEY_PROVIDER,
            200,
            {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "60"},
        )
        clock[0] = datetime(2026, 12, 20, 23, 59, 50, tzinfo=UTC)
        budgeter.record_response(
            DIGIKEY_PROVIDER,
            429,
            {
                "x-ratelimit-limit": "1000",
                "x-ratelimit-remaining": "30",
                "x-burstlimit-limit": "60",
                "x-burstlimit-remaining": "0",
                "retry-after": "30",
            },
        )
        for check_dt in (
            datetime(2026, 12, 21, 0, 0, 25, tzinfo=UTC),
            datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC),
        ):
            clock[0] = check_dt
            status = budgeter.get_status(DIGIKEY_PROVIDER)
            assert status.remaining_day == 1000
            budgeter.check_before_request(DIGIKEY_PROVIDER)

        # Mid-day burst preserves remaining_day until midnight, then resets after midnight.
        clock[0] = datetime(2027, 1, 16, 12, 0, 0, tzinfo=UTC)
        budgeter.record_response(
            DIGIKEY_PROVIDER,
            200,
            {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "10"},
        )
        budgeter.record_response(DIGIKEY_PROVIDER, 429, {"retry-after": "30"})
        clock[0] = datetime(2027, 1, 16, 12, 0, 31, tzinfo=UTC)
        assert budgeter.get_status(DIGIKEY_PROVIDER).remaining_day == 10
        with pytest.raises(QuotaExhaustedError):
            budgeter.check_before_request(DIGIKEY_PROVIDER)
        clock[0] = datetime(2027, 1, 17, 0, 0, 1, tzinfo=UTC)
        assert budgeter.get_status(DIGIKEY_PROVIDER).remaining_day == 1000
        budgeter.check_before_request(DIGIKEY_PROVIDER)

    # P1-2: non-media parts mentioning "display"/"camera" in description stay PASS,
    # while real V4L2 camera under unrecognized category "acme" still returns FAIL.
    linux_dir = tmp_path / "linux_p12"
    (linux_dir / "drivers/regulator").mkdir(parents=True)
    (linux_dir / "drivers/regulator/tps65132.c").write_text(
        "static const struct of_device_id tps65132_dt[] = {\n"
        '    { .compatible = "ti,tps65132" },\n'
        "};\n",
        encoding="utf-8",
    )
    (linux_dir / "drivers/usb/typec").mkdir(parents=True)
    (linux_dir / "drivers/usb/typec/tps6598x.c").write_text(
        "static const struct of_device_id tps6598x_dt[] = {\n"
        '    { .compatible = "ti,tps6598x" },\n'
        "};\n",
        encoding="utf-8",
    )
    (linux_dir / "drivers/media/i2c").mkdir(parents=True)
    (linux_dir / "drivers/media/i2c/barecam.c").write_text(
        "static const struct of_device_id barecam_dt[] = {\n"
        '    { .compatible = "omnivision,barecam" },\n'
        "};\n",
        encoding="utf-8",
    )
    openness_db = epf_home / "openness" / "upstream.sqlite"
    with OpennessStore(openness_db) as store:
        index_linux_tree(linux_dir, LINUX_SHA, store)
        pmic_res = check_openness(
            "tps65132",
            store=store,
            category="pmic",
            description="Dual-output bias supply for AMOLED display panels",
            policy="open-phone-strict",
        )
        assert pmic_res.verdict.value == "PASS"
        usb_res = check_openness(
            "tps6598x",
            store=store,
            category="usb_typec",
            description="USB Type-C controller for camera dock",
            policy="open-phone-strict",
        )
        assert usb_res.verdict.value == "PASS"
        cam_res = check_openness(
            "barecam",
            store=store,
            category="acme",
            policy="open-phone-strict",
        )
        assert cam_res.verdict.value == "FAIL"

    # P3-1: invalid --openness policy exits 2 even when KB is completely empty.
    empty_bad = runner.invoke(
        app,
        ["search", "anything", "--source", "local", "--openness", "bogus-policy", "--json"],
    )
    assert empty_bad.exit_code == int(ExitCode.USAGE_ERROR), empty_bad.output
    assert "Traceback" not in empty_bad.output
    assert orjson.loads(empty_bad.output)["ok"] is False

    # P2-1: corrupt %PDF- body referenced by pinmap put demotes cleanly with no traceback.
    bad_pdf = tmp_path / "corrupt_body.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4\ngarbage-body-not-a-valid-pdf")
    fetch_bad = runner.invoke(app, ["datasheet", "fetch", str(bad_pdf), "--json"])
    assert fetch_bad.exit_code == 0, fetch_bad.output
    bad_sha = orjson.loads(fetch_bad.output)["data"]["sha256"]
    bad_pm = tmp_path / "bad_pdf_pm.json"
    bad_pm.write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VDD",
                        "source_doc_sha256": bad_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "Pin 1 VDD 1.8V Power Supply Input",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    put_bad = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "acme:BADPDF",
            "--package",
            "SOT-23-1",
            "--file",
            str(bad_pm),
            "--json",
        ],
    )
    assert put_bad.exit_code == 0, put_bad.output
    assert "Traceback" not in put_bad.output
    assert (
        orjson.loads(put_bad.output)["data"]["pinmap"]["primary_source_tier"]
        == "datasheet_llm_unverified"
    )

    # P2-2: auto-indexing a project-scoped PDF during pinmap put --scope project records
    # scope="project" in .epf/local.sqlite and never creates global kb.sqlite.
    fresh_home = tmp_path / "fresh_home"
    monkeypatch.setenv("EPF_HOME", str(fresh_home))
    proj_root = tmp_path / "proj_p22"
    proj_root.mkdir()
    proj_pdf = tmp_path / "nda_auto.pdf"
    proj_pdf.write_bytes(_new_pdf("Pin 1 VIN_NDA 3.3V Regulated Input"))
    fetch_proj = runner.invoke(
        app,
        [
            "datasheet",
            "fetch",
            str(proj_pdf),
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert fetch_proj.exit_code == 0, fetch_proj.output
    proj_sha = orjson.loads(fetch_proj.output)["data"]["sha256"]
    proj_pm = tmp_path / "proj_pm.json"
    proj_pm.write_text(
        json.dumps(
            {
                "pins": [
                    {
                        "pin_number": "1",
                        "pin_name": "VIN_NDA",
                        "direction": "power_in",
                        "source_doc_sha256": proj_sha,
                        "pdf_page": 1,
                        "verbatim_quote": "Pin 1 VIN_NDA 3.3V Regulated Input",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    put_proj = runner.invoke(
        app,
        [
            "pinmap",
            "put",
            "nda:AUTOPDF",
            "--package",
            "QFN-1",
            "--file",
            str(proj_pm),
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert put_proj.exit_code == 0, put_proj.output
    assert (
        orjson.loads(put_proj.output)["data"]["pinmap"]["primary_source_tier"]
        == "datasheet_verified"
    )
    assert not (fresh_home / "kb.sqlite").exists()
    with Database(proj_root / ".epf" / "local.sqlite", read_only=True) as proj_db:
        row = proj_db.connection.execute(
            "SELECT scope FROM datasheet_documents WHERE sha256 = ?",
            (proj_sha,),
        ).fetchone()
        assert row is not None and row["scope"] == "project"
