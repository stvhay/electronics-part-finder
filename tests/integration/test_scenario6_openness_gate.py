"""Stress-Test Scenario 6 — Open-phone Silicon Openness & Driver-Availability Gate (M4)."""

from __future__ import annotations

import statistics
import time
from pathlib import Path

import orjson
import typer
from typer.testing import CliRunner

from epf.cli.openness_cmd import register_openness_commands
from epf.core.models import ConstraintVerdict, ExitCode, OpennessClass
from epf.openness.gate import check_openness
from epf.openness.indexers import (
    index_libcamera_tree,
    index_linux_tree,
    index_whence_file,
)
from epf.openness.models import OpennessOverride, OpennessRiskFlag
from epf.openness.store import OpennessStore

LINUX_SHA = "87b69755cfd30f028f8f8822a7f1ea88036f7d88"
LIBCAM_SHA = "9b18b4427c28a51ceb895f92847adc5f60cfbdfd"
FW_SHA = "8ac1360fee2a2144c9ece5a629fc868562ac5985"


def _build_scenario6_store(tmp_path: Path) -> Path:
    linux_dir = tmp_path / "linux"
    libcam_dir = tmp_path / "libcamera"
    fw_dir = tmp_path / "linux-firmware"

    # Linux DT bindings
    (linux_dir / "Documentation/devicetree/bindings/media/i2c").mkdir(parents=True)
    (linux_dir / "Documentation/devicetree/bindings/media/i2c/sony,imx219.yaml").write_text(
        "---\n$id: http://devicetree.org/schemas/media/i2c/sony,imx219.yaml#\n"
        "properties:\n  compatible:\n    const: sony,imx219\n",
        encoding="utf-8",
    )
    (linux_dir / "Documentation/devicetree/bindings/display/panel").mkdir(parents=True)
    (
        linux_dir / "Documentation/devicetree/bindings/display/panel/panel-simple-dsi.yaml"
    ).write_text(
        "properties:\n  compatible:\n    enum:\n      - samsung,s6e3fa7-ams559nk06\n",
        encoding="utf-8",
    )
    (linux_dir / "Documentation/devicetree/bindings/regulator").mkdir(parents=True)
    (linux_dir / "Documentation/devicetree/bindings/regulator/qcom,wcn3990-pmu.yaml").write_text(
        "properties:\n  compatible:\n    enum:\n"
        "      - qcom,wcn3950-pmu\n      - qcom,wcn3990-pmu\n",
        encoding="utf-8",
    )
    (linux_dir / "Documentation/devicetree/bindings/arm").mkdir(parents=True)
    (linux_dir / "Documentation/devicetree/bindings/arm/qcom.yaml").write_text(
        "properties:\n  compatible:\n    enum:\n      - qcom,qcm6490\n",
        encoding="utf-8",
    )

    # Linux C drivers
    (linux_dir / "drivers/media/i2c").mkdir(parents=True)
    (linux_dir / "drivers/media/i2c/Makefile").write_text(
        "obj-$(CONFIG_VIDEO_IMX219) += imx219.o\n"
    )
    (linux_dir / "drivers/media/i2c/imx219.c").write_text(
        "/* v4l2_subdev */\n"
        "static const struct of_device_id imx219_dt_ids[] = {\n"
        '    { .compatible = "sony,imx219" },\n'
        "    { /* sentinel */ }\n"
        "};\n",
        encoding="utf-8",
    )

    (linux_dir / "drivers/gpu/drm/panel").mkdir(parents=True)
    (linux_dir / "drivers/gpu/drm/panel/Makefile").write_text(
        "obj-$(CONFIG_DRM_PANEL_SAMSUNG_S6E3FA7) += panel-samsung-s6e3fa7.o\n"
    )
    (linux_dir / "drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c").write_text(
        "static const struct of_device_id s6e3fa7_of_match[] = {\n"
        '    { .compatible = "samsung,s6e3fa7-ams559nk06" },\n'
        "    { }\n"
        "};\n",
        encoding="utf-8",
    )

    (linux_dir / "drivers/net/wireless/ath/ath10k").mkdir(parents=True)
    (linux_dir / "drivers/net/wireless/ath/ath10k/Makefile").write_text(
        "obj-$(CONFIG_ATH10K_SNOC) += ath10k_snoc.o\nath10k_snoc-y += snoc.o\n"
    )
    (linux_dir / "drivers/net/wireless/ath/ath10k/snoc.c").write_text(
        "static const struct of_device_id ath10k_snoc_dt_match[] = {\n"
        '    { .compatible = "qcom,wcn3990-wifi" },\n'
        "    { }\n"
        "};\n",
        encoding="utf-8",
    )

    # libcamera sensor props + tuning YAML
    (libcam_dir / "src/libcamera/sensor").mkdir(parents=True)
    (libcam_dir / "src/libcamera/sensor/camera_sensor_properties.cpp").write_text(
        "static const std::map<std::string, Properties> sensorProps = {\n"
        '    { "imx219", {\n'
        "        .unitCellSize = { 1120, 1120 },\n"
        "    } },\n"
        "};\n",
        encoding="utf-8",
    )
    (libcam_dir / "src/ipa/rkisp1/data").mkdir(parents=True)
    (libcam_dir / "src/ipa/rkisp1/data/imx219.yaml").write_text("version: 1\n", encoding="utf-8")

    # linux-firmware WHENCE
    fw_dir.mkdir(parents=True)
    (fw_dir / "WHENCE").write_text(
        "\n".join(
            [
                "--------------------------------------------------------------------------",
                "Driver: ath10k - Qualcomm Atheros 802.11ac wireless driver",
                "# ath10k/WCN3990",
                "File: ath10k/WCN3990/hw1.0/firmware-5.bin",
                "Licence: Redistributable. See LICENSE.QualcommAtheros_ath10k for details.",
                "SPDX-License-Identifier: LicenseRef-LICENSE.QualcommAtheros-ath10k",
                "--------------------------------------------------------------------------",
                "Driver: qcom_q6v5_pas - Qualcomm PAS remoteproc",
                "# qcom/sc7280",
                "File: qcom/sc7280/adsp.mbn",
                "# qcom/qcm6490",
                "File: qcom/qcm6490/ipa_fws.mbn",
                "Licence: Redistributable. See LICENSE.qcom for details.",
                "SPDX-License-Identifier: LicenseRef-LICENSE.qcom",
            ]
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "openness" / "upstream.sqlite"
    with OpennessStore(db_path) as store:
        index_linux_tree(linux_dir, LINUX_SHA, store)
        index_libcamera_tree(libcam_dir, LIBCAM_SHA, store)
        index_whence_file(fw_dir, FW_SHA, store)

        # Closed / NDA / out-of-tree overrides
        store.put_override(
            OpennessOverride(
                identifier="closed-cam-999",
                openness_class=OpennessClass.OUT_OF_TREE_VENDOR_SDK,
                evidence_url_or_ref="https://example.invalid/vendor-bsp-only",
                note="Downstream BSP kernel fork only",
            )
        )
        store.put_override(
            OpennessOverride(
                identifier="nda-modem-42",
                openness_class=OpennessClass.NDA_LOCKED,
                evidence_url_or_ref="https://example.invalid/nda-required",
                note="Requires signed NDA for SDK and init sequence",
            )
        )
    return db_path


def test_scenario6_open_phone_openness_gate_and_latency(tmp_path: Path) -> None:
    db_path = _build_scenario6_store(tmp_path)

    with OpennessStore(db_path, read_only=True) as store:
        # 1. Camera sensor (imx219 + libcamera) -> PASS
        cam = check_openness("imx219", store=store, category="camera", policy="open-phone-strict")
        assert cam.verdict == ConstraintVerdict.PASS
        assert cam.openness_class == OpennessClass.OPEN_NO_BLOB
        assert any(
            h.commit_sha == LINUX_SHA and h.file_path == "drivers/media/i2c/imx219.c"
            for h in cam.driver_hits
        )
        assert any(
            h.commit_sha == LIBCAM_SHA
            and h.file_path == "src/libcamera/sensor/camera_sensor_properties.cpp"
            for h in cam.driver_hits
        )

        # 2. OLED panel (s6e3fa7 DRM panel) -> PASS
        oled = check_openness(
            "s6e3fa7", store=store, category="display", policy="open-phone-strict"
        )
        assert oled.verdict == ConstraintVerdict.PASS
        assert oled.openness_class == OpennessClass.OPEN_NO_BLOB
        assert any(
            h.commit_sha == LINUX_SHA
            and h.file_path == "drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c"
            for h in oled.driver_hits
        )

        # 3. Wi-Fi/BT chip (wcn3990 + redistributable WHENCE blob) -> PASS
        wifi = check_openness("wcn3990", store=store, policy="open-phone-strict")
        assert wifi.verdict == ConstraintVerdict.PASS
        assert wifi.openness_class == OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
        assert wifi.driver_hits[0].compatible_string in ("qcom,wcn3990-pmu", "qcom,wcn3990-wifi")
        assert any(h.commit_sha == FW_SHA and h.driver_name == "ath10k" for h in wifi.whence_hits)

        # 4. SoC (qcm6490 + scoped WHENCE qcom_q6v5_pas) -> PASS
        soc = check_openness("qcm6490", store=store, policy="open-phone-strict")
        assert soc.verdict == ConstraintVerdict.PASS
        assert soc.openness_class == OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
        assert any(
            h.commit_sha == LINUX_SHA
            and h.file_path == "Documentation/devicetree/bindings/arm/qcom.yaml"
            for h in soc.driver_hits
        )
        assert any(
            h.commit_sha == FW_SHA
            and h.driver_name == "qcom_q6v5_pas"
            and "qcom/qcm6490" in h.soc_scopes
            for h in soc.whence_hits
        )

        # 5. Out-of-tree camera -> FAIL (NO_MAINLINE_DRIVER)
        closed_cam = check_openness(
            "closed-cam-999", store=store, category="camera", policy="open-phone-strict"
        )
        assert closed_cam.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NO_MAINLINE_DRIVER in closed_cam.risk_flags

        # 6. NDA-locked part -> FAIL (NDA_LOCKED_SILICON)
        nda_part = check_openness("nda-modem-42", store=store, policy="open-phone-strict")
        assert nda_part.verdict == ConstraintVerdict.FAIL
        assert OpennessRiskFlag.NDA_LOCKED_SILICON in nda_part.risk_flags

        # 7. Unknown part & bogus prefix/vendor/generic queries -> UNKNOWN_OPENNESS
        for probe in ("unindexed-ic-777", "imx", "imx2", "s6e3", "panel", "drivers", "qcom"):
            unknown = check_openness(probe, store=store, policy="open-phone-strict")
            assert unknown.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
            assert OpennessRiskFlag.UNKNOWN_OPENNESS in unknown.risk_flags

        # 8. Latency benchmark: < 20 ms per lookup (median and P95)
        probes = ["imx219", "s6e3fa7", "wcn3990", "qcm6490", "unindexed-ic-777"]
        timings_ms: list[float] = []
        for _ in range(25):
            for chip in probes:
                t0 = time.perf_counter()
                check_openness(chip, store=store, policy="open-phone-strict")
                timings_ms.append((time.perf_counter() - t0) * 1000.0)
        timings_ms.sort()
        median_ms = statistics.median(timings_ms)
        p95_ms = timings_ms[int(len(timings_ms) * 0.95) - 1]
        assert median_ms < 20.0
        assert p95_ms < 20.0

    # 9. CLI end-to-end exit codes
    root = typer.Typer(no_args_is_help=True)
    register_openness_commands(root)
    runner = CliRunner()

    ok_res = runner.invoke(
        root,
        [
            "openness",
            "check",
            "imx219",
            "s6e3fa7",
            "wcn3990",
            "qcm6490",
            "--db",
            str(db_path),
            "--json",
        ],
    )
    assert ok_res.exit_code == int(ExitCode.OK)
    payload = orjson.loads(ok_res.output)
    assert payload["ok"] is True
    assert all(r["verdict"] == "PASS" for r in payload["data"]["results"])

    fail_res = runner.invoke(
        root,
        ["openness", "check", "imx219", "nda-modem-42", "--db", str(db_path), "--json"],
    )
    assert fail_res.exit_code == int(ExitCode.GATE_FAIL)
    fail_payload = orjson.loads(fail_res.output)
    assert fail_payload["ok"] is False
