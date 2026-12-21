"""Unit tests for OpennessStore, BM25 ranking, policy gate, overrides, and CLI (M4)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import orjson
import pytest
import typer
from pydantic import ValidationError
from typer.testing import CliRunner

from epf.cli.openness_cmd import register_openness_commands
from epf.core.models import CanonicalPart, ConstraintVerdict, ExitCode, OpennessClass
from epf.openness import evaluate_part_openness
from epf.openness.gate import check_openness, evaluate_for_search
from epf.openness.models import (
    BusOrMatchType,
    OpennessOverride,
    OpennessRiskFlag,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    get_policy,
)
from epf.openness.store import OpennessStore

FULL_SHA = "87b69755cfd30f028f8f8822a7f1ea88036f7d88"
FW_SHA = "8ac1360fee2a2144c9ece5a629fc868562ac5985"
ZEPHYR_SHA = "0b2eef3fa26e079cbc33f09088ba6bdafaa8abfd"
LIBCAM_SHA = "9b18b4427c28a51ceb895f92847adc5f60cfbdfd"


def _make_cli_app() -> typer.Typer:
    root = typer.Typer(no_args_is_help=True)
    register_openness_commands(root)
    return root


def test_truncated_commit_sha_rejected_fu006(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        UpstreamDriverEntry(
            repo=UpstreamRepoName.LINUX,
            commit_sha="87b69755cfd3",  # truncated 12 chars — MUST fail
            file_path="drivers/media/i2c/imx219.c",
            line_start=1,
            line_end=1,
            compatible_string="sony,imx219",
            subsystem="media",
            bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
        )

    with pytest.raises(ValidationError):
        WhenceEntry(
            driver_name="ath10k",
            commit_sha="8ac1360fee2a",
            line_start=1,
            line_end=5,
        )

    with pytest.raises(ValidationError):
        OpennessOverride(
            identifier="foo",
            openness_class=OpennessClass.NDA_LOCKED,
            evidence_url_or_ref="internal://note",
            commit_sha="deadbeef1234",
        )

    # SQLite CHECK constraint also rejects truncated SHAs
    db_path = tmp_path / "upstream.sqlite"
    with OpennessStore(db_path) as store, pytest.raises(sqlite3.IntegrityError):
        store._conn.execute(
            """
            INSERT INTO sync_metadata (repo, commit_sha, synced_at, entry_count)
            VALUES ('linux', '87b69755cfd3', '2026-12-20T00:00:00+00:00', 0)
            """
        )


def test_bm25_weighting_prefers_compatible_string_over_file_path_fu006(tmp_path: Path) -> None:
    db_path = tmp_path / "upstream.sqlite"
    entries = [
        # Sibling entries whose FILE_PATH mentions wcn3990, but compatible is another chip!
        UpstreamDriverEntry(
            repo=UpstreamRepoName.LINUX,
            commit_sha=FULL_SHA,
            file_path="Documentation/devicetree/bindings/regulator/qcom,wcn3990-pmu.yaml",
            line_start=20,
            line_end=20,
            compatible_string="qcom,wcn3950-pmu",
            subsystem="regulator",
            bus_or_match_type=BusOrMatchType.DT_BINDING,
        ),
        UpstreamDriverEntry(
            repo=UpstreamRepoName.LINUX,
            commit_sha=FULL_SHA,
            file_path="Documentation/devicetree/bindings/net/bluetooth/qcom,wcn3990-bt.yaml",
            line_start=22,
            line_end=22,
            compatible_string="qcom,wcn3991-bt",
            subsystem="net",
            bus_or_match_type=BusOrMatchType.DT_BINDING,
        ),
        # Exact compatible_string match in a file whose path does NOT contain wcn3990
        UpstreamDriverEntry(
            repo=UpstreamRepoName.LINUX,
            commit_sha=FULL_SHA,
            file_path="drivers/net/wireless/ath/ath10k/snoc.c",
            line_start=1723,
            line_end=1723,
            compatible_string="qcom,wcn3990-wifi",
            subsystem="drivers/net/wireless/ath/ath10k",
            driver_symbol="ath10k_snoc_dt_match",
            bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
            kconfig_symbol="CONFIG_ATH10K_SNOC",
        ),
    ]
    with OpennessStore(db_path) as store:
        count = store.replace_repo_drivers(UpstreamRepoName.LINUX, FULL_SHA, entries)
        assert count == 3
        hits = store.search_drivers("wcn3990")
        assert len(hits) == 3
        assert hits[0].compatible_string == "qcom,wcn3990-wifi"
        assert hits[0].commit_sha == FULL_SHA
        assert len(hits[0].commit_sha) == 40
        meta = store.get_sync_metadata()
        assert len(meta) == 1
        assert meta[0].commit_sha == FULL_SHA
        assert meta[0].entry_count == 3


def test_policy_presets_and_overrides(tmp_path: Path) -> None:
    db_path = tmp_path / "upstream.sqlite"
    with OpennessStore(db_path) as store:
        # Linux-only camera (no libcamera)
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/media/i2c/barecam.c",
                    line_start=100,
                    line_end=100,
                    compatible_string="acme,barecam",
                    subsystem="drivers/media/i2c",
                    bus_or_match_type=BusOrMatchType.V4L2_SENSOR,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/net/wireless/vendorwifi.c",
                    line_start=50,
                    line_end=50,
                    compatible_string="acme,vendorwifi",
                    subsystem="drivers/net/wireless",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/media/i2c/imx219.c",
                    line_start=1344,
                    line_end=1344,
                    compatible_string="sony,imx219",
                    subsystem="drivers/media/i2c",
                    bus_or_match_type=BusOrMatchType.V4L2_SENSOR,
                ),
            ],
        )
        store.replace_repo_drivers(
            UpstreamRepoName.LIBCAMERA,
            LIBCAM_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LIBCAMERA,
                    commit_sha=LIBCAM_SHA,
                    file_path="src/libcamera/sensor/camera_sensor_properties.cpp",
                    line_start=197,
                    line_end=197,
                    compatible_string="imx219",
                    subsystem="sensor",
                    driver_symbol="libcamera::imx219",
                    bus_or_match_type=BusOrMatchType.LIBCAMERA_SENSOR,
                ),
            ],
        )
        store.replace_repo_drivers(
            UpstreamRepoName.ZEPHYR,
            ZEPHYR_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.ZEPHYR,
                    commit_sha=ZEPHYR_SHA,
                    file_path="drivers/sensor/bme280/bme280.c",
                    line_start=12,
                    line_end=12,
                    compatible_string="bosch_bme280",
                    subsystem="drivers/sensor/bme280",
                    bus_or_match_type=BusOrMatchType.ZEPHYR_DRV_COMPAT,
                ),
            ],
        )
        store.replace_whence_entries(
            FW_SHA,
            [
                WhenceEntry(
                    driver_name="vendorwifi",
                    firmware_files=["acme/vendorwifi.bin"],
                    license_summary="Non-redistributable vendor binary",
                    redistributable_class=WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB,
                    commit_sha=FW_SHA,
                    line_start=10,
                    line_end=15,
                ),
            ],
        )
        store.put_override(
            OpennessOverride(
                identifier="NDA-BME280-MOD",
                openness_class=OpennessClass.NDA_LOCKED,
                evidence_url_or_ref="https://example.invalid/nda-notice",
                note="NDA-gated firmware",
            )
        )

        # Camera without libcamera fails open-phone-strict, passes open-phone-pragmatic
        strict_cam = check_openness(
            "barecam", store=store, category="camera", policy="open-phone-strict"
        )
        assert strict_cam.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NO_MAINLINE_DRIVER in strict_cam.risk_flags

        prag_cam = check_openness(
            "barecam", store=store, category="camera", policy="open-phone-pragmatic"
        )
        assert prag_cam.verdict == ConstraintVerdict.PASS

        # Vendor-prefixed sony,imx219 still finds libcamera's bare "imx219"
        imx = check_openness(
            "sony,imx219", store=store, category="camera", policy="open-phone-strict"
        )
        assert imx.verdict == ConstraintVerdict.PASS
        assert imx.openness_class == OpennessClass.OPEN_NO_BLOB

        # Vendor blob fails open-phone-strict, passes open-phone-pragmatic with warning
        vw_strict = check_openness("vendorwifi", store=store, policy="open-phone-strict")
        assert vw_strict.verdict == ConstraintVerdict.FAIL
        assert vw_strict.openness_class == OpennessClass.OPEN_DRIVER_VENDOR_BLOB

        vw_prag = check_openness("vendorwifi", store=store, policy="open-phone-pragmatic")
        assert vw_prag.verdict == ConstraintVerdict.PASS
        assert vw_prag.warnings

        # embedded-zephyr passes Zephyr match, fails Linux-only, fails NDA override
        z_ok = check_openness("bme280", store=store, policy="embedded-zephyr")
        assert z_ok.verdict == ConstraintVerdict.PASS

        z_fail = check_openness("barecam", store=store, policy="embedded-zephyr")
        assert z_fail.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NO_MAINLINE_DRIVER in z_fail.risk_flags

        z_nda = check_openness("nda-bme280-mod", store=store, policy="embedded-zephyr")
        assert z_nda.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NDA_LOCKED_SILICON in z_nda.risk_flags
        assert z_nda.override_used is not None

        # evaluate_for_search callback shape matches M1 contract
        verdict_str, flags = evaluate_for_search(
            "unknownpart999", None, "open-phone-strict", store=store
        )
        assert verdict_str == "UNKNOWN_OPENNESS"
        assert flags == ["UNKNOWN_OPENNESS"]


def test_cli_openness_exit_codes(tmp_path: Path) -> None:
    runner = CliRunner()
    cli = _make_cli_app()
    db_path = tmp_path / "upstream.sqlite"

    with OpennessStore(db_path) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/mfd/rk8xx-i2c.c",
                    line_start=261,
                    line_end=261,
                    compatible_string="rockchip,rk809",
                    subsystem="drivers/mfd",
                    driver_symbol="rk8xx_of_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
            ],
        )

    # put valid override
    override_json = json.dumps(
        {
            "openness_class": "nda_locked",
            "evidence_url_or_ref": "https://example.invalid/nda",
            "commit_sha": FULL_SHA,
        }
    )
    put_res = runner.invoke(
        cli, ["openness", "put", "closed-ic-1", "--json", override_json, "--db", str(db_path)]
    )
    assert put_res.exit_code == int(ExitCode.OK)

    # put truncated SHA -> exit 2
    bad_put = runner.invoke(
        cli,
        [
            "openness",
            "put",
            "bad-ic",
            "--json",
            json.dumps(
                {
                    "openness_class": "nda_locked",
                    "evidence_url_or_ref": "ref",
                    "commit_sha": "87b69755cfd3",
                }
            ),
            "--db",
            str(db_path),
        ],
    )
    assert bad_put.exit_code == int(ExitCode.USAGE_ERROR)

    # PASS -> exit 0
    pass_res = runner.invoke(cli, ["openness", "check", "rk809", "--db", str(db_path), "--json"])
    assert pass_res.exit_code == int(ExitCode.OK)
    assert orjson.loads(pass_res.output)["data"]["results"][0]["verdict"] == "PASS"

    # Non-strict UNKNOWN_OPENNESS -> exit 0
    unk_res = runner.invoke(
        cli, ["openness", "check", "mystery999", "--db", str(db_path), "--json"]
    )
    assert unk_res.exit_code == int(ExitCode.OK)
    assert orjson.loads(unk_res.output)["data"]["results"][0]["verdict"] == "UNKNOWN_OPENNESS"

    # Strict UNKNOWN_OPENNESS -> exit 3
    unk_strict = runner.invoke(
        cli, ["openness", "check", "mystery999", "--strict", "--db", str(db_path), "--json"]
    )
    assert unk_strict.exit_code == int(ExitCode.GATE_FAIL)

    # FAIL -> exit 3
    fail_res = runner.invoke(
        cli, ["openness", "check", "closed-ic-1", "--db", str(db_path), "--json"]
    )
    assert fail_res.exit_code == int(ExitCode.GATE_FAIL)

    # Invalid policy -> exit 2
    bad_pol = runner.invoke(
        cli, ["openness", "check", "rk809", "--policy", "does-not-exist", "--db", str(db_path)]
    )
    assert bad_pol.exit_code == int(ExitCode.USAGE_ERROR)

    # Status -> exit 0 with full 40-char commit SHA
    status_res = runner.invoke(cli, ["openness", "status", "--db", str(db_path), "--json"])
    assert status_res.exit_code == int(ExitCode.OK)
    status_data = orjson.loads(status_res.output)["data"]
    assert status_data["total_driver_entries"] == 1
    assert status_data["total_overrides"] == 1
    assert status_data["repos"][0]["commit_sha"] == FULL_SHA


def test_non_hex_commit_sha_rejected_all_tables_f4(tmp_path: Path) -> None:
    db_path = tmp_path / "upstream.sqlite"
    bad_sha = "z" * 40
    with OpennessStore(db_path) as store:
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO sync_metadata (repo, commit_sha, synced_at, entry_count)
                VALUES ('linux', ?, '2026-12-20T00:00:00+00:00', 0)
                """,
                (bad_sha,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO driver_entries (
                    repo, commit_sha, file_path, line_start, line_end,
                    compatible_string, subsystem, bus_or_match_type
                ) VALUES ('linux', ?, 'drivers/mfd/x.c', 1, 1, 'v,x', 'mfd', 'of_device_id')
                """,
                (bad_sha,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO whence_firmware (
                    driver_name, redistributable_class, commit_sha, line_start, line_end
                ) VALUES ('drv', 'unknown', ?, 1, 2)
                """,
                (bad_sha,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO openness_overrides (
                    identifier, identifier_raw, openness_class,
                    evidence_url_or_ref, commit_sha, created_at
                ) VALUES ('x', 'x', 'nda_locked', 'ref', ?, '2026-12-20T00:00:00+00:00')
                """,
                (bad_sha,),
            )
        # NULL commit_sha remains allowed on openness_overrides
        store._conn.execute(
            """
            INSERT INTO openness_overrides (
                identifier, identifier_raw, openness_class,
                evidence_url_or_ref, commit_sha, created_at
            ) VALUES (
                'null-sha', 'null-sha', 'nda_locked', 'ref', NULL, '2026-12-20T00:00:00+00:00'
            )
            """
        )
        assert store.get_override("null-sha") is not None


def test_policy_aliases_composite_category_and_canonical_part_adapter_f1(tmp_path: Path) -> None:
    assert get_policy("strict").name == "open-phone-strict"
    assert get_policy("pragmatic").name == "open-phone-pragmatic"
    assert get_policy("zephyr").name == "embedded-zephyr"
    with pytest.raises(ValueError, match="Unknown openness policy"):
        get_policy("nonexistent-policy")

    db_path = tmp_path / "upstream.sqlite"
    with OpennessStore(db_path) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/media/i2c/barecam.c",
                    line_start=100,
                    line_end=100,
                    compatible_string="acme,barecam",
                    subsystem="drivers/media/i2c",
                    bus_or_match_type=BusOrMatchType.V4L2_SENSOR,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/media/i2c/imx219.c",
                    line_start=1344,
                    line_end=1344,
                    compatible_string="sony,imx219",
                    subsystem="drivers/media/i2c",
                    bus_or_match_type=BusOrMatchType.V4L2_SENSOR,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c",
                    line_start=200,
                    line_end=200,
                    compatible_string="samsung,s6e3fa7-ams559nk06",
                    subsystem="drivers/gpu/drm/panel",
                    bus_or_match_type=BusOrMatchType.DRM_PANEL,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/display/panel/acme,dtpanel.yaml",
                    line_start=10,
                    line_end=10,
                    compatible_string="acme,dtpanel",
                    subsystem="display/panel",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/mfd/rk8xx-i2c.c",
                    line_start=261,
                    line_end=261,
                    compatible_string="rockchip,rk809",
                    subsystem="drivers/mfd",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
            ],
        )
        store.replace_repo_drivers(
            UpstreamRepoName.LIBCAMERA,
            LIBCAM_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LIBCAMERA,
                    commit_sha=LIBCAM_SHA,
                    file_path="src/libcamera/sensor/camera_sensor_properties.cpp",
                    line_start=197,
                    line_end=197,
                    compatible_string="imx219",
                    subsystem="sensor",
                    bus_or_match_type=BusOrMatchType.LIBCAMERA_SENSOR,
                ),
            ],
        )

        # Composite category "sensors_cameras_displays" disambiguated via driver hits
        bare_strict = check_openness(
            "barecam", store=store, category="sensors_cameras_displays", policy="strict"
        )
        assert bare_strict.verdict == ConstraintVerdict.FAIL
        assert bare_strict.policy == "open-phone-strict"
        assert OpennessRiskFlag.NO_MAINLINE_DRIVER in bare_strict.risk_flags

        bare_prag = check_openness(
            "barecam", store=store, category="sensors_cameras_displays", policy="pragmatic"
        )
        assert bare_prag.verdict == ConstraintVerdict.PASS
        assert bare_prag.policy == "open-phone-pragmatic"

        imx_comp = check_openness(
            "imx219", store=store, category="sensors_cameras_displays", policy="strict"
        )
        assert imx_comp.verdict == ConstraintVerdict.PASS

        oled_comp = check_openness(
            "s6e3fa7", store=store, category="sensors_cameras_displays", policy="strict"
        )
        assert oled_comp.verdict == ConstraintVerdict.PASS

        # Composite category + description disambiguates DT-only panel -> FAIL without DRM driver
        dt_panel = check_openness(
            "dtpanel",
            store=store,
            category="sensors_cameras_displays",
            description="6.1-inch FHD AMOLED MIPI DSI panel",
            policy="strict",
        )
        assert dt_panel.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NO_MAINLINE_DRIVER in dt_panel.risk_flags

        # Non-media category does NOT inherit camera/display requirement from description
        pmic = check_openness(
            "rk809",
            store=store,
            category="power_management",
            description="PMIC powering AMOLED display and camera rails",
            policy="strict",
        )
        assert pmic.verdict == ConstraintVerdict.PASS

    # evaluate_part_openness adapter with mpn_norm -> mpn_display fallback
    part_cam = CanonicalPart(
        manufacturer_norm="sony",
        manufacturer_display="Sony",
        mpn_norm="SONYIMX219",
        mpn_display="sony,imx219",
        base_electrical_key="sony:imx219",
        category="sensors_cameras_displays",
        description="8MP CMOS image sensor",
    )
    verdict, flags = evaluate_part_openness(part_cam, policy="strict", db_path=db_path)
    assert verdict == "PASS"
    assert flags == []

    part_bare = CanonicalPart(
        manufacturer_norm="acme",
        manufacturer_display="Acme",
        mpn_norm="BARECAM",
        mpn_display="BARECAM",
        base_electrical_key="acme:barecam",
        category="sensors_cameras_displays",
        description="CMOS camera sensor",
    )
    verdict_b, flags_b = evaluate_part_openness(part_bare, policy="strict", db_path=db_path)
    assert verdict_b == "FAIL"
    assert "NO_MAINLINE_DRIVER" in flags_b

    # Missing DB returns UNKNOWN_OPENNESS without creating any file on disk
    missing_db = tmp_path / "does_not_exist" / "upstream.sqlite"
    miss_v, miss_f = evaluate_part_openness(part_cam, policy="strict", db_path=missing_db)
    assert miss_v == "UNKNOWN_OPENNESS"
    assert miss_f == ["UNKNOWN_OPENNESS"]
    assert not missing_db.exists()
    assert not missing_db.parent.exists()

    # evaluate_for_search also supports db_path + description without creating missing DB
    s_v, s_f = evaluate_for_search(
        "dtpanel",
        "sensors_cameras_displays",
        "strict",
        description="AMOLED display panel",
        db_path=db_path,
    )
    assert s_v == "FAIL"
    assert "NO_MAINLINE_DRIVER" in s_f

    s_miss_v, s_miss_f = evaluate_for_search("imx219", db_path=missing_db)
    assert s_miss_v == "UNKNOWN_OPENNESS"
    assert s_miss_f == ["UNKNOWN_OPENNESS"]
    assert not missing_db.exists()


def test_false_pass_rejected_for_prefix_vendor_and_generic_tokens_f2(tmp_path: Path) -> None:
    db_path = tmp_path / "upstream.sqlite"
    with OpennessStore(db_path) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/media/i2c/imx219.c",
                    line_start=1344,
                    line_end=1344,
                    compatible_string="sony,imx219",
                    subsystem="drivers/media/i2c",
                    driver_symbol="imx219_dt_ids",
                    bus_or_match_type=BusOrMatchType.V4L2_SENSOR,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c",
                    line_start=200,
                    line_end=200,
                    compatible_string="samsung,s6e3fa7-ams559nk06",
                    subsystem="drivers/gpu/drm/panel",
                    driver_symbol="s6e3fa7_of_match",
                    bus_or_match_type=BusOrMatchType.DRM_PANEL,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/net/wireless/ath/ath10k/snoc.c",
                    line_start=1723,
                    line_end=1723,
                    compatible_string="qcom,wcn3990-wifi",
                    subsystem="drivers/net/wireless/ath/ath10k",
                    driver_symbol="ath10k_snoc_dt_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/qcom.yaml",
                    line_start=12,
                    line_end=12,
                    compatible_string="qcom,qcm6490",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/mfd/rk8xx-i2c.c",
                    line_start=261,
                    line_end=261,
                    compatible_string="rockchip,rk809",
                    subsystem="drivers/mfd",
                    driver_symbol="rk8xx_of_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
            ],
        )
        store.replace_repo_drivers(
            UpstreamRepoName.LIBCAMERA,
            LIBCAM_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LIBCAMERA,
                    commit_sha=LIBCAM_SHA,
                    file_path="src/libcamera/sensor/camera_sensor_properties.cpp",
                    line_start=197,
                    line_end=197,
                    compatible_string="imx219",
                    subsystem="sensor",
                    bus_or_match_type=BusOrMatchType.LIBCAMERA_SENSOR,
                ),
            ],
        )
        store.replace_repo_drivers(
            UpstreamRepoName.ZEPHYR,
            ZEPHYR_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.ZEPHYR,
                    commit_sha=ZEPHYR_SHA,
                    file_path="drivers/sensor/bme280/bme280.c",
                    line_start=12,
                    line_end=12,
                    compatible_string="bosch_bme280",
                    subsystem="drivers/sensor/bme280",
                    bus_or_match_type=BusOrMatchType.ZEPHYR_DRV_COMPAT,
                ),
            ],
        )
        store.replace_whence_entries(
            FW_SHA,
            [
                WhenceEntry(
                    driver_name="qcom_q6v5_pas",
                    firmware_files=["qcom/qcm6490/ipa_fws.mbn"],
                    license_summary="Redistributable. See LICENSE.qcom for details.",
                    redistributable_class=WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
                    soc_scopes=["qcom/qcm6490"],
                    commit_sha=FW_SHA,
                    line_start=1,
                    line_end=8,
                ),
            ],
        )

        for bogus in (
            "imx",
            "imx2",
            "s6e3",
            "panel",
            "drivers",
            "qcom",
            "sony",
            "bosch",
            "qcom,wifi",
            "qcom wifi",
            "redistributable",
        ):
            res = check_openness(bogus, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS, f"{bogus!r} falsely matched"
            assert res.driver_hits == []
            assert res.whence_hits == []

        # Genuine parts still match accurately
        assert (
            check_openness("imx219", store=store, policy="strict").verdict
            == ConstraintVerdict.PASS
        )
        assert (
            check_openness("sony,imx219", store=store, policy="strict").verdict
            == ConstraintVerdict.PASS
        )
        assert (
            check_openness("s6e3fa7", store=store, policy="strict").verdict
            == ConstraintVerdict.PASS
        )
        assert (
            check_openness("wcn3990", store=store, policy="strict").verdict
            == ConstraintVerdict.PASS
        )
        assert (
            check_openness("qcm6490", store=store, policy="strict").verdict
            == ConstraintVerdict.PASS
        )
        assert (
            check_openness("rk809", store=store, policy="strict").verdict == ConstraintVerdict.PASS
        )
        assert (
            check_openness("bme280", store=store, policy="zephyr").verdict == ConstraintVerdict.PASS
        )


def test_cli_openness_check_missing_db_does_not_create_file_f5(tmp_path: Path) -> None:
    runner = CliRunner()
    cli = _make_cli_app()
    missing_db = tmp_path / "never_created" / "upstream.sqlite"

    res = runner.invoke(
        cli, ["openness", "check", "imx219", "--db", str(missing_db), "--json"]
    )
    assert res.exit_code == int(ExitCode.OK)
    payload = orjson.loads(res.output)
    assert payload["ok"] is True
    assert payload["data"]["results"][0]["verdict"] == "UNKNOWN_OPENNESS"
    assert any("epf openness sync" in w and str(missing_db) in w for w in payload["warnings"])
    assert not missing_db.exists()
    assert not missing_db.parent.exists()

    strict_res = runner.invoke(
        cli,
        [
            "openness",
            "check",
            "imx219",
            "--strict",
            "--policy",
            "strict",
            "--db",
            str(missing_db),
            "--json",
        ],
    )
    assert strict_res.exit_code == int(ExitCode.GATE_FAIL)
    strict_payload = orjson.loads(strict_res.output)
    assert strict_payload["ok"] is False
    assert strict_payload["data"]["policy"] == "open-phone-strict"
    assert strict_payload["data"]["results"][0]["verdict"] == "UNKNOWN_OPENNESS"
    assert not missing_db.exists()
    assert not missing_db.parent.exists()
