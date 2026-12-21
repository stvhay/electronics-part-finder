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
from epf.openness.indexers import parse_whence_text
from epf.openness.models import (
    SOC_FAMILY_ALIASES,
    BusOrMatchType,
    OpennessOverride,
    OpennessRiskFlag,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    expand_soc_aliases,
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
            check_openness("imx219", store=store, policy="strict").verdict == ConstraintVerdict.PASS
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

    res = runner.invoke(cli, ["openness", "check", "imx219", "--db", str(missing_db), "--json"])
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


def test_fu012_soc_family_aliases_and_strict_conservatism(tmp_path: Path) -> None:
    """FU-012: Curated SoC-family aliases resolve bidirectionally while staying conservative."""
    assert "sc7280" in SOC_FAMILY_ALIASES["qcm6490"]
    assert "qcm6490" in SOC_FAMILY_ALIASES["sc7280"]
    assert expand_soc_aliases("qcom,qcs6490") == ["qcom,qcs6490", "qcom,sc7280", "qcom,qcm6490"]

    db_path = tmp_path / "upstream_aliases.sqlite"
    with OpennessStore(db_path) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/qcom.yaml",
                    line_start=20,
                    line_end=20,
                    compatible_string="qcom,sc7280",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/qcom.yaml",
                    line_start=35,
                    line_end=35,
                    compatible_string="qcom,sm8250",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/rockchip.yaml",
                    line_start=50,
                    line_end=50,
                    compatible_string="rockchip,rk3588",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/fsl.yaml",
                    line_start=60,
                    line_end=60,
                    compatible_string="fsl,imx8mp",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="Documentation/devicetree/bindings/arm/bcm/brcm,bcm2835.yaml",
                    line_start=70,
                    line_end=70,
                    compatible_string="brcm,bcm2712",
                    subsystem="arm",
                    bus_or_match_type=BusOrMatchType.DT_BINDING,
                ),
            ],
        )
        store.replace_whence_entries(
            FW_SHA,
            [
                WhenceEntry(
                    driver_name="qcom_q6v5_pas",
                    firmware_files=["qcom/sc7280/adsp.mbn", "qcom/sm8250/adsp.mbn"],
                    license_summary="Redistributable. See LICENSE.qcom for details.",
                    redistributable_class=WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
                    soc_scopes=["qcom/sc7280", "qcom/sm8250"],
                    file_soc_scopes={
                        "qcom/sc7280/adsp.mbn": ["qcom/sc7280"],
                        "qcom/sm8250/adsp.mbn": ["qcom/sm8250"],
                    },
                    commit_sha=FW_SHA,
                    line_start=1,
                    line_end=10,
                ),
            ],
        )

        # qcm6490 and qcs6490 resolve to sc7280 driver + sc7280 WHENCE (NOT sm8250!).
        for q_ident in ("qcm6490", "qcs6490", "qcom,qcs6490"):
            res = check_openness(q_ident, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.PASS, q_ident
            assert res.openness_class == OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
            assert any(h.compatible_string == "qcom,sc7280" for h in res.driver_hits)
            assert len(res.whence_hits) == 1
            assert res.whence_hits[0].firmware_files == ["qcom/sc7280/adsp.mbn"]

        # qrb5165 -> sm8250 (NOT sc7280!)
        qrb = check_openness("qrb5165", store=store, policy="open-phone-strict")
        assert qrb.verdict == ConstraintVerdict.PASS
        assert qrb.openness_class == OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
        assert qrb.whence_hits[0].firmware_files == ["qcom/sm8250/adsp.mbn"]

        # rk3588s -> rk3588, imx8mplus -> imx8mp, rpi5 -> bcm2712
        for alias_q, expected_compat in (
            ("rk3588s", "rockchip,rk3588"),
            ("imx8mplus", "fsl,imx8mp"),
            ("fsl,imx8mplus", "fsl,imx8mp"),
            ("rpi5", "brcm,bcm2712"),
        ):
            res = check_openness(alias_q, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.PASS, alias_q
            assert any(h.compatible_string == expected_compat for h in res.driver_hits)

        # Wrong vendor prefix or unrelated chip prefixes MUST NOT falsely match.
        for non_match in ("sony,qcs6490", "qcm649", "rk3566", "imx8m", "bcm2711"):
            res = check_openness(non_match, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS, non_match


def test_fu012_per_file_whence_scoping_and_legacy_db_migration(tmp_path: Path) -> None:
    """FU-012: Per-file WHENCE avoids cross-SoC false positives and keeps old DBs readable."""
    db_path = tmp_path / "upstream_per_file.sqlite"
    with OpennessStore(db_path) as store:
        store.replace_whence_entries(
            FW_SHA,
            [
                WhenceEntry(
                    driver_name="qcom_q6v5_pas",
                    firmware_files=["qcom/sc7280/adsp.mbn", "qcom/sm8250/cdsp.mbn"],
                    license_summary="Redistributable. See LICENSE.qcom for details.",
                    redistributable_class=WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
                    soc_scopes=["qcom/sc7280", "qcom/sm8250"],
                    file_soc_scopes={
                        "qcom/sc7280/adsp.mbn": ["qcom/sc7280"],
                        "qcom/sm8250/cdsp.mbn": ["qcom/sm8250"],
                    },
                    commit_sha=FW_SHA,
                    line_start=1,
                    line_end=12,
                ),
            ],
        )

        # Per-file narrowing isolates each SoC's firmware files.
        sc = check_openness("sc7280", store=store, policy="open-phone-pragmatic")
        assert len(sc.whence_hits) == 1
        assert sc.whence_hits[0].firmware_files == ["qcom/sc7280/adsp.mbn"]
        assert sc.whence_hits[0].soc_scopes == ["qcom/sc7280"]

        sm = check_openness("sm8250", store=store, policy="open-phone-pragmatic")
        assert len(sm.whence_hits) == 1
        assert sm.whence_hits[0].firmware_files == ["qcom/sm8250/cdsp.mbn"]
        assert sm.whence_hits[0].soc_scopes == ["qcom/sm8250"]

        # Cross-SoC compound queries must NOT false-positive across separate File: lines.
        cross1 = check_openness("sc7280 cdsp", store=store, policy="open-phone-pragmatic")
        assert cross1.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
        assert cross1.whence_hits == []

        cross2 = check_openness("sm8250 adsp", store=store, policy="open-phone-pragmatic")
        assert cross2.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
        assert cross2.whence_hits == []

        # Direct driver-name query returns the full stanza.
        drv = check_openness("qcom_q6v5_pas", store=store, policy="open-phone-pragmatic")
        assert len(drv.whence_hits) == 1
        assert drv.whence_hits[0].firmware_files == [
            "qcom/sc7280/adsp.mbn",
            "qcom/sm8250/cdsp.mbn",
        ]

    # Legacy DB without file_soc_scopes_json column works read-only AND migrates cleanly RW.
    legacy_db = tmp_path / "legacy_upstream.sqlite"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        f"""
        CREATE TABLE sync_metadata (
            repo TEXT PRIMARY KEY,
            commit_sha TEXT NOT NULL,
            synced_at TEXT NOT NULL,
            entry_count INTEGER NOT NULL
        );
        CREATE TABLE driver_entries (
            id INTEGER PRIMARY KEY,
            repo TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            file_path TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            compatible_string TEXT NOT NULL,
            subsystem TEXT NOT NULL,
            driver_symbol TEXT,
            bus_or_match_type TEXT NOT NULL,
            kconfig_symbol TEXT
        );
        CREATE VIRTUAL TABLE driver_entries_fts USING fts5(
            compatible_string, driver_symbol, kconfig_symbol, subsystem, file_path,
            content='driver_entries', content_rowid='id', tokenize='unicode61'
        );
        CREATE TABLE whence_firmware (
            id INTEGER PRIMARY KEY,
            driver_name TEXT NOT NULL,
            firmware_files_json TEXT NOT NULL DEFAULT '[]',
            license_summary TEXT,
            redistributable_class TEXT NOT NULL,
            soc_scopes_json TEXT NOT NULL DEFAULT '[]',
            no_source_visible INTEGER NOT NULL DEFAULT 0,
            spdx_ids_json TEXT NOT NULL DEFAULT '[]',
            commit_sha TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE whence_firmware_fts USING fts5(
            driver_name, soc_scopes_json, firmware_files_json, license_summary,
            content='whence_firmware', content_rowid='id', tokenize='unicode61'
        );
        CREATE TABLE openness_overrides (
            identifier TEXT PRIMARY KEY,
            identifier_raw TEXT NOT NULL,
            openness_class TEXT NOT NULL,
            evidence_url_or_ref TEXT NOT NULL,
            commit_sha TEXT,
            file_path TEXT,
            line_range TEXT,
            compatible_string TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO whence_firmware (
            id, driver_name, firmware_files_json, license_summary,
            redistributable_class, soc_scopes_json, no_source_visible,
            spdx_ids_json, commit_sha, line_start, line_end
        ) VALUES (
            1, 'qcom_q6v5_pas',
            '["qcom/sc7280/adsp.mbn", "qcom/sm8250/cdsp.mbn"]',
            'Redistributable',
            'open_driver_redistributable_blob',
            '["qcom/sc7280", "qcom/sm8250"]',
            0, '[]', '{FW_SHA}', 1, 10
        );
        INSERT INTO whence_firmware_fts (
            rowid, driver_name, soc_scopes_json, firmware_files_json, license_summary
        ) VALUES (
            1, 'qcom_q6v5_pas', '["qcom/sc7280", "qcom/sm8250"]',
            '["qcom/sc7280/adsp.mbn", "qcom/sm8250/cdsp.mbn"]', 'Redistributable'
        );
        """
    )
    conn.commit()
    conn.close()

    # Read-only open on legacy DB works without error and still narrows per-file via path fallback.
    with OpennessStore(legacy_db, read_only=True) as ro_store:
        ro_res = check_openness("sc7280", store=ro_store, policy="open-phone-pragmatic")
        assert len(ro_res.whence_hits) == 1
        assert ro_res.whence_hits[0].firmware_files == ["qcom/sc7280/adsp.mbn"]

    # Read-write open migrates file_soc_scopes_json safely without losing existing rows.
    with OpennessStore(legacy_db, read_only=False) as rw_store:
        cols = {
            str(r["name"])
            for r in rw_store._conn.execute("PRAGMA table_info(whence_firmware)").fetchall()
        }
        assert "file_soc_scopes_json" in cols
        assert len(rw_store.search_whence("sc7280")) == 1


def test_fu012_cli_openness_check_description_option(tmp_path: Path) -> None:
    """FU-012: `epf openness check --description` disambiguates media roles via CLI."""
    runner = CliRunner()
    cli = _make_cli_app()
    db_path = tmp_path / "upstream_desc.sqlite"

    with OpennessStore(db_path) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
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
                    driver_symbol="rk8xx_of_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
            ],
        )

    # Without --description, composite category leaves DT-only panel ambiguous -> PASS.
    res_no_desc = runner.invoke(
        cli,
        [
            "openness",
            "check",
            "dtpanel",
            "--category",
            "sensors_cameras_displays",
            "--policy",
            "open-phone-strict",
            "--db",
            str(db_path),
            "--json",
        ],
    )
    assert res_no_desc.exit_code == int(ExitCode.OK)

    # With --description identifying an AMOLED MIPI DSI panel, open-phone-strict FAILS (no DRM).
    res_desc = runner.invoke(
        cli,
        [
            "openness",
            "check",
            "dtpanel",
            "--category",
            "sensors_cameras_displays",
            "--description",
            "6.1-inch FHD AMOLED MIPI DSI panel",
            "--policy",
            "open-phone-strict",
            "--db",
            str(db_path),
            "--json",
        ],
    )
    assert res_desc.exit_code == int(ExitCode.GATE_FAIL), res_desc.output
    payload = orjson.loads(res_desc.output)
    assert payload["ok"] is False
    assert payload["data"]["results"][0]["verdict"] == "FAIL"
    assert "NO_MAINLINE_DRIVER" in payload["data"]["results"][0]["risk_flags"]

    # Non-media category ignores display keywords in --description -> PASS.
    res_pmic = runner.invoke(
        cli,
        [
            "openness",
            "check",
            "rk809",
            "--category",
            "power_management",
            "--description",
            "PMIC powering AMOLED display and camera rails",
            "--policy",
            "open-phone-strict",
            "--db",
            str(db_path),
            "--json",
        ],
    )
    assert res_pmic.exit_code == int(ExitCode.OK)


# =============================================================================
# Verify-BL-C R1 Closure Tests: P1-4 & P1-5
# =============================================================================


def test_verify_blc_p1_4_soc_peripheral_only_rejected_and_all_10_families_verified(
    tmp_path: Path,
) -> None:
    """P1-4: Peripheral sub-blocks never grant whole-SoC PASS; all 10 curated families work."""
    # 1. Peripheral-only store (ONLY -gcc, -usb, -pcie sub-blocks, no whole-SoC binding).
    periph_db = tmp_path / "soc_periph_only.sqlite"
    with OpennessStore(periph_db) as store:
        store.replace_repo_drivers(
            UpstreamRepoName.LINUX,
            FULL_SHA,
            [
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/clk/qcom/gcc-sc7280.c",
                    line_start=42,
                    line_end=42,
                    compatible_string="qcom,sc7280-gcc",
                    subsystem="drivers/clk/qcom",
                    driver_symbol="gcc_sc7280_match_table",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/usb/dwc3/dwc3-qcom.c",
                    line_start=100,
                    line_end=100,
                    compatible_string="qcom,sc7280-usb",
                    subsystem="drivers/usb/dwc3",
                    driver_symbol="dwc3_qcom_of_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
                ),
                UpstreamDriverEntry(
                    repo=UpstreamRepoName.LINUX,
                    commit_sha=FULL_SHA,
                    file_path="drivers/pci/controller/dwc/pcie-qcom.c",
                    line_start=200,
                    line_end=200,
                    compatible_string="qcom,sc7280-pcie",
                    subsystem="drivers/pci/controller/dwc",
                    driver_symbol="qcom_pcie_match",
                    bus_or_match_type=BusOrMatchType.OF_DEVICE_ID,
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
                    file_path="drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c",
                    line_start=200,
                    line_end=200,
                    compatible_string="samsung,s6e3fa7-ams559nk06",
                    subsystem="drivers/gpu/drm/panel",
                    driver_symbol="s6e3fa7_of_match",
                    bus_or_match_type=BusOrMatchType.DRM_PANEL,
                ),
            ],
        )

        # Whole-chip SoC queries (direct and aliased) MUST stay UNKNOWN_OPENNESS.
        for whole_soc_q in ("sc7280", "qcom,sc7280", "qcm6490", "qcs6490", "qcom,qcs6490"):
            res = check_openness(whole_soc_q, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS, whole_soc_q
            assert res.driver_hits == []

        # Direct explicit peripheral queries and non-SoC parts still PASS.
        for direct_q in ("qcom,sc7280-gcc", "wcn3990", "s6e3fa7"):
            res = check_openness(direct_q, store=store, policy="open-phone-strict")
            assert res.verdict == ConstraintVerdict.PASS, direct_q

    # 2. All 10 curated SoC families work bidirectionally (forward & reverse) on exact bindings
    #    while rejecting wrong vendors and peripheral sub-blocks.
    all_10_families: list[tuple[str, str, str, str]] = [
        ("qcom", "sc7280", "qcm6490", "sony"),
        ("qcom", "sc7280", "qcs6490", "sony"),
        ("qcom", "sm8250", "qrb5165", "sony"),
        ("qcom", "sm6115", "qrb4210", "sony"),
        ("qcom", "qcm2290", "qrb2210", "sony"),
        ("rockchip", "rk3588", "rk3588s", "qcom"),
        ("fsl", "imx8mp", "imx8mplus", "qcom"),
        ("fsl", "imx8mm", "imx8mmini", "qcom"),
        ("fsl", "imx8mn", "imx8mnano", "qcom"),
        ("fsl", "imx8mq", "imx8mquad", "qcom"),
        ("brcm", "bcm2712", "rpi5", "sony"),
    ]

    for idx, (vendor, canonical, alias, wrong_vendor) in enumerate(all_10_families):
        # Forward: canonical indexed -> alias resolves; peripheral-only does not.
        fwd_db = tmp_path / f"fam_fwd_{idx}.sqlite"
        with OpennessStore(fwd_db) as store:
            store.replace_repo_drivers(
                UpstreamRepoName.LINUX,
                FULL_SHA,
                [
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.LINUX,
                        commit_sha=FULL_SHA,
                        file_path=f"Documentation/devicetree/bindings/arm/{vendor}.yaml",
                        line_start=10,
                        line_end=10,
                        compatible_string=f"{vendor},{canonical}",
                        subsystem="arm",
                        bus_or_match_type=BusOrMatchType.DT_BINDING,
                    ),
                ],
            )
            assert (
                check_openness(alias, store=store, policy="open-phone-strict").verdict
                == ConstraintVerdict.PASS
            )
            assert (
                check_openness(f"{vendor},{alias}", store=store, policy="open-phone-strict").verdict
                == ConstraintVerdict.PASS
            )
            assert (
                check_openness(
                    f"{wrong_vendor},{alias}", store=store, policy="open-phone-strict"
                ).verdict
                == ConstraintVerdict.UNKNOWN_OPENNESS
            )

        # Reverse: alias indexed -> canonical resolves; wrong vendor rejected.
        rev_db = tmp_path / f"fam_rev_{idx}.sqlite"
        with OpennessStore(rev_db) as store:
            store.replace_repo_drivers(
                UpstreamRepoName.LINUX,
                FULL_SHA,
                [
                    UpstreamDriverEntry(
                        repo=UpstreamRepoName.LINUX,
                        commit_sha=FULL_SHA,
                        file_path=f"Documentation/devicetree/bindings/arm/{vendor}.yaml",
                        line_start=10,
                        line_end=10,
                        compatible_string=f"{vendor},{alias}",
                        subsystem="arm",
                        bus_or_match_type=BusOrMatchType.DT_BINDING,
                    ),
                ],
            )
            assert (
                check_openness(canonical, store=store, policy="open-phone-strict").verdict
                == ConstraintVerdict.PASS
            )
            assert (
                check_openness(
                    f"{vendor},{canonical}", store=store, policy="open-phone-strict"
                ).verdict
                == ConstraintVerdict.PASS
            )
            assert (
                check_openness(
                    f"{wrong_vendor},{canonical}", store=store, policy="open-phone-strict"
                ).verdict
                == ConstraintVerdict.UNKNOWN_OPENNESS
            )


def test_verify_blc_p1_5_whence_vendor_isolation_and_orphan_comment_rejection(
    tmp_path: Path,
) -> None:
    """P1-5: Repro A (wrong-vendor multi-file), Repro B (orphan/superseded comment), & legacy DB."""
    db_path = tmp_path / "whence_p15.sqlite"
    whence_text = """\
--------------------------------------------------------------------------
Driver: mixed_vendor_drv
File: sony/other.bin
File: qcom/sc7280/adsp.mbn
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: superseded_file_drv
# qcom/qcm2290
File: qcom/sm8250/adsp.mbn
File: qcom/unscoped_shared.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: superseded_link_drv
# qcom/sm6115
Link: qcom/sm8250/ipa_fws.mbn -> ../common/ipa_fws.mbn
File: qcom/unscoped_after_link.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: blank_line_sep_drv
# rockchip/rk3588

File: rockchip/unscoped_rk.bin
Licence: Redistributable.
--------------------------------------------------------------------------
Driver: genuine_comment_drv
# qcom/qcm6490
File: qcom/shared_qcm6490.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: imx_sdma
File: imx/sdma/sdma-imx8mp.bin
Licence: Redistributable.
--------------------------------------------------------------------------
Driver: rpi_fw
File: raspberrypi/bcm2712/vl805.bin
Licence: Redistributable.
--------------------------------------------------------------------------
Driver: ath10k
# ath10k/WCN3990
File: ath10k/WCN3990/hw1.0/firmware-5.bin
Licence: Redistributable.
"""
    parsed = parse_whence_text(whence_text, FW_SHA)

    # Also add a pre-existing/manually crafted entry with an orphan soc_scope to verify gate safety
    # even against stale/legacy rows where soc_scopes has an unassigned scope.
    stale_orphan_entry = WhenceEntry(
        driver_name="stale_orphan_drv",
        firmware_files=["qcom/sm8250/cdsp.mbn", "qcom/unscoped_legacy.bin"],
        license_summary="Redistributable.",
        redistributable_class=WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
        soc_scopes=["qcom/qrb4210", "qcom/sm8250"],
        file_soc_scopes={"qcom/sm8250/cdsp.mbn": ["qcom/sm8250"]},
        commit_sha=FW_SHA,
        line_start=90,
        line_end=99,
    )

    with OpennessStore(db_path) as store:
        store.replace_whence_entries(FW_SHA, [*parsed, stale_orphan_entry])

        # Repro A: wrong-vendor multi-file stanza must NOT match sony,sc7280 / sony,qcm6490.
        for wrong_q in ("sony,sc7280", "sony,qcm6490", "sony sc7280"):
            res = check_openness(wrong_q, store=store, policy="open-phone-pragmatic")
            assert res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS, wrong_q
            assert res.whence_hits == []

        # Right-vendor DT query matches ONLY qcom/sc7280/adsp.mbn (and comment-scoped qcm6490).
        right_q = check_openness("qcom,sc7280", store=store, policy="open-phone-pragmatic")
        matched_files = [fw for h in right_q.whence_hits for fw in h.firmware_files]
        assert "qcom/sc7280/adsp.mbn" in matched_files
        assert "qcom/shared_qcm6490.bin" in matched_files
        assert "sony/other.bin" not in matched_files

        # Repro B: superseded/orphan/blank-line comments NEVER match or claim unscoped files.
        for orphan_q in (
            "qcm2290",
            "qcom,qcm2290",
            "sm6115",
            "qcom,sm6115",
            "qrb4210",
            "qcom,qrb4210",
            "rk3588",
            "rockchip,rk3588",
        ):
            res = check_openness(orphan_q, store=store, policy="open-phone-pragmatic")
            assert res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS, orphan_q
            assert res.whence_hits == []

        # Genuine comment-scoped firmware matches cleanly.
        gen = check_openness("qcom,qcm6490", store=store, policy="open-phone-pragmatic")
        assert any(
            h.driver_name == "genuine_comment_drv"
            and h.firmware_files == ["qcom/shared_qcm6490.bin"]
            for h in gen.whence_hits
        )

        # DT vendor -> WHENCE vendor prefix mapping works for fsl->imx, brcm->raspberrypi,
        # qcom->ath10k while rejecting wrong vendors.
        fsl_res = check_openness("fsl,imx8mp", store=store, policy="open-phone-pragmatic")
        assert any(h.firmware_files == ["imx/sdma/sdma-imx8mp.bin"] for h in fsl_res.whence_hits)
        assert (
            check_openness("sony,imx8mp", store=store, policy="open-phone-pragmatic").whence_hits
            == []
        )

        brcm_res = check_openness("brcm,bcm2712", store=store, policy="open-phone-pragmatic")
        assert any(
            h.firmware_files == ["raspberrypi/bcm2712/vl805.bin"] for h in brcm_res.whence_hits
        )
        assert (
            check_openness("sony,bcm2712", store=store, policy="open-phone-pragmatic").whence_hits
            == []
        )

        wifi_res = check_openness("qcom,wcn3990", store=store, policy="open-phone-pragmatic")
        assert any(
            h.firmware_files == ["ath10k/WCN3990/hw1.0/firmware-5.bin"]
            for h in wifi_res.whence_hits
        )
        assert (
            check_openness("sony,wcn3990", store=store, policy="open-phone-pragmatic").whence_hits
            == []
        )

    # Legacy DB (no file_soc_scopes_json column) enforces vendor check AND rejects orphan scopes.
    legacy_db = tmp_path / "legacy_p15.sqlite"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        f"""
        CREATE TABLE sync_metadata (
            repo TEXT PRIMARY KEY,
            commit_sha TEXT NOT NULL,
            synced_at TEXT NOT NULL,
            entry_count INTEGER NOT NULL
        );
        CREATE TABLE driver_entries (
            id INTEGER PRIMARY KEY,
            repo TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            file_path TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            compatible_string TEXT NOT NULL,
            subsystem TEXT NOT NULL,
            driver_symbol TEXT,
            bus_or_match_type TEXT NOT NULL,
            kconfig_symbol TEXT
        );
        CREATE VIRTUAL TABLE driver_entries_fts USING fts5(
            compatible_string, driver_symbol, kconfig_symbol, subsystem, file_path,
            content='driver_entries', content_rowid='id', tokenize='unicode61'
        );
        CREATE TABLE whence_firmware (
            id INTEGER PRIMARY KEY,
            driver_name TEXT NOT NULL,
            firmware_files_json TEXT NOT NULL DEFAULT '[]',
            license_summary TEXT,
            redistributable_class TEXT NOT NULL,
            soc_scopes_json TEXT NOT NULL DEFAULT '[]',
            no_source_visible INTEGER NOT NULL DEFAULT 0,
            spdx_ids_json TEXT NOT NULL DEFAULT '[]',
            commit_sha TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE whence_firmware_fts USING fts5(
            driver_name, soc_scopes_json, firmware_files_json, license_summary,
            content='whence_firmware', content_rowid='id', tokenize='unicode61'
        );
        CREATE TABLE openness_overrides (
            identifier TEXT PRIMARY KEY,
            identifier_raw TEXT NOT NULL,
            openness_class TEXT NOT NULL,
            evidence_url_or_ref TEXT NOT NULL,
            commit_sha TEXT,
            file_path TEXT,
            line_range TEXT,
            compatible_string TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO whence_firmware (
            id, driver_name, firmware_files_json, license_summary,
            redistributable_class, soc_scopes_json, no_source_visible,
            spdx_ids_json, commit_sha, line_start, line_end
        ) VALUES (
            1, 'legacy_qcom',
            '["sony/other.bin", "qcom/sc7280/adsp.mbn", "qcom/unscoped.bin"]',
            'Redistributable',
            'open_driver_redistributable_blob',
            '["qcom/sc7280", "qcom/sm6115"]',
            0, '[]', '{FW_SHA}', 1, 10
        );
        INSERT INTO whence_firmware_fts (
            rowid, driver_name, soc_scopes_json, firmware_files_json, license_summary
        ) VALUES (
            1, 'legacy_qcom', '["qcom/sc7280", "qcom/sm6115"]',
            '["sony/other.bin", "qcom/sc7280/adsp.mbn", "qcom/unscoped.bin"]', 'Redistributable'
        );
        """
    )
    conn.commit()
    conn.close()

    with OpennessStore(legacy_db, read_only=True) as ro_legacy:
        ok_leg = check_openness("qcom,sc7280", store=ro_legacy, policy="open-phone-pragmatic")
        assert len(ok_leg.whence_hits) == 1
        assert ok_leg.whence_hits[0].firmware_files == ["qcom/sc7280/adsp.mbn"]

        bad_vendor_leg = check_openness(
            "sony,sc7280", store=ro_legacy, policy="open-phone-pragmatic"
        )
        assert bad_vendor_leg.whence_hits == []

        orphan_leg = check_openness("qcom,sm6115", store=ro_legacy, policy="open-phone-pragmatic")
        assert orphan_leg.whence_hits == []
