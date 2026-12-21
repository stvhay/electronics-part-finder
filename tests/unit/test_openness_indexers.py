"""Unit tests for offline upstream openness indexers (M4, FU-006, FU-008)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from epf.openness.indexers import (
    LINUX_DEFAULT_SPARSE_SUBTREES,
    index_coreboot_tree,
    index_libcamera_tree,
    index_linux_tree,
    index_uboot_tree,
    index_zephyr_tree,
    parse_makefile_kconfigs,
    parse_whence_text,
    sync_upstream_repos,
)
from epf.openness.models import (
    BusOrMatchType,
    UpstreamRepoName,
    WhenceRedistributableClass,
)
from epf.openness.store import OpennessStore

LINUX_SHA = "87b69755cfd30f028f8f8822a7f1ea88036f7d88"
LIBCAM_SHA = "9b18b4427c28a51ceb895f92847adc5f60cfbdfd"
UBOOT_SHA = "901903cd41243df6d3c0a724cfe50d504e87ec3b"
ZEPHYR_SHA = "0b2eef3fa26e079cbc33f09088ba6bdafaa8abfd"
COREBOOT_SHA = "9723bb546f0a2bf4a94805b3b2feb87d04895cb4"
FW_SHA = "8ac1360fee2a2144c9ece5a629fc868562ac5985"


def test_default_linux_sparse_subtrees_expanded_fu006() -> None:
    expected = {
        "Documentation/devicetree/bindings",
        "drivers/media/i2c",
        "drivers/gpu/drm/panel",
        "drivers/gpu/drm/msm",
        "drivers/mfd",
        "drivers/regulator",
        "drivers/input/touchscreen",
        "drivers/net/wireless",
        "drivers/power/supply",
        "drivers/soc/qcom",
        "drivers/clk",
        "drivers/pinctrl",
        "drivers/bluetooth",
        "drivers/usb/typec",
        "sound/soc/codecs",
    }
    assert expected.issubset(set(LINUX_DEFAULT_SPARSE_SUBTREES))


def test_parse_makefile_kconfigs_handles_composite_modules(tmp_path: Path) -> None:
    mk = tmp_path / "Makefile"
    mk.write_text(
        "\n".join(
            [
                "obj-$(CONFIG_VIDEO_IMX219) += imx219.o",
                "obj-$(CONFIG_TOUCHSCREEN_GOODIX) += goodix_ts.o",
                "goodix_ts-objs := goodix.o goodix_fwupload.o",
                "obj-$(CONFIG_ATH10K_SNOC) += ath10k_snoc.o",
                "ath10k_snoc-y += snoc.o qmi.o",
            ]
        ),
        encoding="utf-8",
    )
    mapping = parse_makefile_kconfigs(tmp_path)
    assert mapping["imx219"] == "CONFIG_VIDEO_IMX219"
    assert mapping["goodix"] == "CONFIG_TOUCHSCREEN_GOODIX"
    assert mapping["goodix_fwupload"] == "CONFIG_TOUCHSCREEN_GOODIX"
    assert mapping["snoc"] == "CONFIG_ATH10K_SNOC"
    assert mapping["qmi"] == "CONFIG_ATH10K_SNOC"


def test_index_linux_tree_yaml_and_all_match_tables(tmp_path: Path) -> None:
    # 1. DT binding YAML where $id mentions sony,imx219 before compatible:
    dt_dir = tmp_path / "Documentation" / "devicetree" / "bindings" / "media" / "i2c"
    dt_dir.mkdir(parents=True)
    (dt_dir / "sony,imx219.yaml").write_text(
        "\n".join(
            [
                "%YAML 1.2",
                "---",
                "$id: http://devicetree.org/schemas/media/i2c/sony,imx219.yaml#",
                "title: Sony IMX219",
                "properties:",
                "  compatible:",
                "    const: sony,imx219",
            ]
        ),
        encoding="utf-8",
    )

    # 2. Malformed YAML falls back to line scan safely
    (dt_dir / "broken.yaml").write_text(
        "properties:\n  compatible:\n    const: acme,broken-cam\n  bad: [unclosed\n",
        encoding="utf-8",
    )

    # 3. Power supply charger bq25890_charger.c matching ti,bq25895
    ps_dir = tmp_path / "drivers" / "power" / "supply"
    ps_dir.mkdir(parents=True)
    (ps_dir / "Makefile").write_text("obj-$(CONFIG_CHARGER_BQ25890) += bq25890_charger.o\n")
    (ps_dir / "bq25890_charger.c").write_text(
        "\n".join(
            [
                "static const struct of_device_id bq25890_of_match[] = {",
                '    { .compatible = "ti,bq25890" },',
                '    { .compatible = "ti,bq25895" },',
                "    { /* sentinel */ }",
                "};",
                "static const struct i2c_device_id bq25890_i2c_ids[] = {",
                '    { "bq25895", 0 },',
                "    { }",
                "};",
                "static const struct acpi_device_id bq25890_acpi_ids[] = {",
                '    { "TXN25895", 0 },',
                "    { }",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    # 4. V4L2 camera sensor driver
    media_dir = tmp_path / "drivers" / "media" / "i2c"
    media_dir.mkdir(parents=True)
    (media_dir / "Makefile").write_text("obj-$(CONFIG_VIDEO_IMX219) += imx219.o\n")
    (media_dir / "imx219.c").write_text(
        "\n".join(
            [
                "/* v4l2_subdev driver */",
                "static const struct of_device_id imx219_dt_ids[] = {",
                '    { .compatible = "sony,imx219" },',
                "    { /* sentinel */ }",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    # 5. DRM panel driver
    panel_dir = tmp_path / "drivers" / "gpu" / "drm" / "panel"
    panel_dir.mkdir(parents=True)
    (panel_dir / "Makefile").write_text(
        "obj-$(CONFIG_DRM_PANEL_SAMSUNG_S6E3FA7) += panel-s6e3fa7.o\n"
    )
    (panel_dir / "panel-s6e3fa7.c").write_text(
        "\n".join(
            [
                "static const struct of_device_id s6e3fa7_of_match[] = {",
                '    { .compatible = "samsung,s6e3fa7-ams559nk06" },',
                "    { }",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    # 6. SPI, PCI, and USB match tables
    misc_dir = tmp_path / "drivers" / "misc"
    misc_dir.mkdir(parents=True)
    (misc_dir / "multi.c").write_text(
        "\n".join(
            [
                "static const struct spi_device_id my_spi[] = {",
                '    { .name = "demo-spi-ic" },',
                "    { }",
                "};",
                "static const struct pci_device_id my_pci[] = {",
                "    { PCI_DEVICE(0x17cb, 0x1103) },",
                "    { }",
                "};",
                "static const struct usb_device_id my_usb[] = {",
                "    { USB_DEVICE(0x0cf3, 0xe300) },",
                "    { }",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    entries = index_linux_tree(tmp_path, LINUX_SHA)
    assert all(e.commit_sha == LINUX_SHA and len(e.commit_sha) == 40 for e in entries)
    assert all(e.repo == UpstreamRepoName.LINUX for e in entries)

    # DT binding cites line 7 (const: sony,imx219), NOT line 3 ($id URL)
    dt_imx = [
        e
        for e in entries
        if e.bus_or_match_type == BusOrMatchType.DT_BINDING and e.compatible_string == "sony,imx219"
    ]
    assert len(dt_imx) == 1
    assert dt_imx[0].line_start == 7

    # Broken YAML fallback
    assert any(e.compatible_string == "acme,broken-cam" for e in entries)

    # bq25895 charger OF + I2C + ACPI + Kconfig
    bq_of = [
        e
        for e in entries
        if e.compatible_string == "ti,bq25895"
        and e.bus_or_match_type == BusOrMatchType.OF_DEVICE_ID
    ]
    assert len(bq_of) == 1
    assert bq_of[0].file_path == "drivers/power/supply/bq25890_charger.c"
    assert bq_of[0].kconfig_symbol == "CONFIG_CHARGER_BQ25890"
    assert any(
        e.bus_or_match_type == BusOrMatchType.I2C_DEVICE_ID and e.compatible_string == "bq25895"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.ACPI_ID and e.compatible_string == "TXN25895"
        for e in entries
    )

    # V4L2, DRM, SPI, PCI, USB
    assert any(
        e.bus_or_match_type == BusOrMatchType.V4L2_SENSOR
        and e.compatible_string == "sony,imx219"
        and e.kconfig_symbol == "CONFIG_VIDEO_IMX219"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.DRM_PANEL
        and e.compatible_string == "samsung,s6e3fa7-ams559nk06"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.SPI_DEVICE_ID and e.compatible_string == "demo-spi-ic"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.PCI_DEVICE_ID
        and e.compatible_string == "pci:0x17cb:0x1103"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.USB_DEVICE_ID
        and e.compatible_string == "usb:0x0cf3:0xe300"
        for e in entries
    )


def test_index_libcamera_tree(tmp_path: Path) -> None:
    sensor_dir = tmp_path / "src" / "libcamera" / "sensor"
    sensor_dir.mkdir(parents=True)
    (sensor_dir / "camera_sensor_properties.cpp").write_text(
        "\n".join(
            [
                "static const std::map<std::string, Properties> sensorProps = {",
                '    { "imx219", {',
                "        .unitCellSize = { 1120, 1120 },",
                "    } },",
                '    { "ov5640", {',
                "        .unitCellSize = { 1400, 1400 },",
                "    } },",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    ipa_dir = tmp_path / "src" / "ipa" / "rkisp1" / "data"
    ipa_dir.mkdir(parents=True)
    (ipa_dir / "imx219.yaml").write_text("version: 1\n", encoding="utf-8")
    (ipa_dir / "uncalibrated.yaml").write_text("version: 1\n", encoding="utf-8")

    pipe_dir = tmp_path / "src" / "libcamera" / "pipeline" / "rkisp1"
    pipe_dir.mkdir(parents=True)

    entries = index_libcamera_tree(tmp_path, LIBCAM_SHA)
    assert all(e.commit_sha == LIBCAM_SHA for e in entries)
    assert any(
        e.bus_or_match_type == BusOrMatchType.LIBCAMERA_SENSOR and e.compatible_string == "imx219"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.LIBCAMERA_IPA and e.compatible_string == "imx219"
        for e in entries
    )
    assert not any(e.compatible_string == "uncalibrated" for e in entries)
    assert any(
        e.bus_or_match_type == BusOrMatchType.LIBCAMERA_IPA and e.subsystem == "pipeline"
        for e in entries
    )


def test_index_uboot_skips_linux_upstream_bindings_mirror(tmp_path: Path) -> None:
    legacy = tmp_path / "doc" / "device-tree-bindings" / "power"
    legacy.mkdir(parents=True)
    (legacy / "pmic.yaml").write_text("properties:\n  compatible:\n    const: rockchip,rk809\n")

    # Mirrored Linux DT bindings MUST be skipped (FU-006)
    mirror = tmp_path / "dts" / "upstream" / "Bindings" / "media"
    mirror.mkdir(parents=True)
    (mirror / "sony,imx219.yaml").write_text("properties:\n  compatible:\n    const: sony,imx219\n")

    drv = tmp_path / "drivers" / "power" / "pmic"
    drv.mkdir(parents=True)
    (drv / "rk8xx.c").write_text(
        "static const struct udevice_id rk8xx_ids[] = {\n"
        '  { .compatible = "rockchip,rk809" },\n  { }\n};\n'
    )

    entries = index_uboot_tree(tmp_path, UBOOT_SHA)
    assert any(
        e.bus_or_match_type == BusOrMatchType.UBOOT_UDEVICE_ID
        and e.compatible_string == "rockchip,rk809"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.DT_BINDING
        and e.file_path == "doc/device-tree-bindings/power/pmic.yaml"
        for e in entries
    )
    assert not any("dts/upstream/Bindings" in e.file_path for e in entries)
    assert not any(e.compatible_string == "sony,imx219" for e in entries)


def test_index_zephyr_flat_string_and_dt_drv_compat(tmp_path: Path) -> None:
    dt = tmp_path / "dts" / "bindings" / "input"
    dt.mkdir(parents=True)
    (dt / "goodix,gt911.yaml").write_text(
        'description: Goodix GT911\ncompatible: "goodix,gt911"\n', encoding="utf-8"
    )
    (dt / "adi,ade7978.yaml").write_text('compatible: "adi,ade7978"\n', encoding="utf-8")

    drv = tmp_path / "drivers" / "input"
    drv.mkdir(parents=True)
    (drv / "input_gt911.c").write_text("#define DT_DRV_COMPAT goodix_gt911\n", encoding="utf-8")

    entries = index_zephyr_tree(tmp_path, ZEPHYR_SHA)
    assert any(
        e.bus_or_match_type == BusOrMatchType.ZEPHYR_DT and e.compatible_string == "goodix,gt911"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.ZEPHYR_DT and e.compatible_string == "adi,ade7978"
        for e in entries
    )
    assert any(
        e.bus_or_match_type == BusOrMatchType.ZEPHYR_DRV_COMPAT
        and e.compatible_string == "goodix_gt911"
        for e in entries
    )


def test_index_coreboot_tree_fu008(tmp_path: Path) -> None:
    drv = tmp_path / "src" / "drivers" / "i2c" / "tps6598x"
    drv.mkdir(parents=True)
    (drv / "Kconfig").write_text(
        'config DRIVERS_I2C_TPS6598X\n\tbool "TI TPS6598x USB-C PD"\n',
        encoding="utf-8",
    )
    (drv / "chip.h").write_text(
        "struct drivers_i2c_tps6598x_config {\n\tconst char *desc;\n};\n",
        encoding="utf-8",
    )
    (drv / "tps6598x.c").write_text(
        "\n".join(
            [
                "static struct device_operations tps6598x_ops = {",
                '    .name = "tps6598x",',
                "    .read_resources = noop_read_resources,",
                "};",
            ]
        ),
        encoding="utf-8",
    )

    soc = tmp_path / "src" / "soc" / "qualcomm" / "sc7280"
    soc.mkdir(parents=True)
    (soc / "Kconfig").write_text("config SOC_QUALCOMM_SC7280\n\tbool\n", encoding="utf-8")

    entries = index_coreboot_tree(tmp_path, COREBOOT_SHA)
    assert all(e.repo == UpstreamRepoName.COREBOOT for e in entries)
    assert all(e.bus_or_match_type == BusOrMatchType.COREBOOT_DRIVER for e in entries)
    assert all(e.commit_sha == COREBOOT_SHA for e in entries)
    assert any(
        e.compatible_string == "tps6598x" and e.driver_symbol == "tps6598x_ops" for e in entries
    )
    assert any(e.kconfig_symbol == "CONFIG_DRIVERS_I2C_TPS6598X" for e in entries)
    assert any(e.driver_symbol == "drivers_i2c_tps6598x_config" for e in entries)
    assert any(e.kconfig_symbol == "CONFIG_SOC_QUALCOMM_SC7280" for e in entries)


def test_parse_whence_text_handles_all_spike_s4_quirks_fu006() -> None:
    whence = """\
--------------------------------------------------------------------------
Driver: qcom_q6v5_pas - Qualcomm PAS remoteproc
# qcom/sc7280
File: qcom/sc7280/adsp.mbn
RawFile: qcom/sc7280/cdsp.mbn
# qcom/qcm6490
File: qcom/qcm6490/ipa_fws.mbn
Link: qcom/qcm6490/ipa_fws_link.mbn -> ipa_fws.mbn
Licence: Redistributable. See LICENSE.qcom for details.
SPDX-License-Identifier: LicenseRef-LICENSE.qcom
SPDX-License-Identifier: LicenseRef-LICENSE.qcom
--------------------------------------------------------------------------
Driver: Qualcomm ASoC tplg Firmware
File: qcom/sc7280/tplg.bin
License: Redistributable under BSD-3-Clause terms.
  Continued license line.
SPDX-License-Identifier: BSD-3-Clause
--------------------------------------------------------------------------
Driver: mystery_nic - Old NIC
File: mystery/fw.bin
Licence: Allegedly GPLv2+, but no source visible
--------------------------------------------------------------------------
Driver: closed_dsp - Restricted DSP
File: vendor/dsp.bin
License: Non-redistributable binary only.
--------------------------------------------------------------------------
Driver: multi_a - First driver
Driver: multi_b - Second driver
File: multi/shared.bin
Licence: Redistributable GPLv2
"""
    entries = parse_whence_text(whence, FW_SHA)
    assert all(e.commit_sha == FW_SHA and len(e.commit_sha) == 40 for e in entries)

    by_name = {e.driver_name: e for e in entries}
    assert set(by_name) == {
        "qcom_q6v5_pas",
        "Qualcomm ASoC tplg Firmware",
        "mystery_nic",
        "closed_dsp",
        "multi_a",
        "multi_b",
    }

    q6 = by_name["qcom_q6v5_pas"]
    assert q6.redistributable_class == WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
    assert q6.no_source_visible is False
    assert "qcom/sc7280" in q6.soc_scopes
    assert "qcom/qcm6490" in q6.soc_scopes
    assert q6.firmware_files == [
        "qcom/sc7280/adsp.mbn",
        "qcom/sc7280/cdsp.mbn",
        "qcom/qcm6490/ipa_fws.mbn",
        "qcom/qcm6490/ipa_fws_link.mbn",
    ]
    assert q6.spdx_ids == ["LicenseRef-LICENSE.qcom"]

    asoc = by_name["Qualcomm ASoC tplg Firmware"]
    assert asoc.redistributable_class == WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
    assert "Continued license line." in (asoc.license_summary or "")

    mystery = by_name["mystery_nic"]
    assert mystery.no_source_visible is True
    assert mystery.redistributable_class == WhenceRedistributableClass.UNKNOWN

    closed = by_name["closed_dsp"]
    assert closed.no_source_visible is False
    assert closed.redistributable_class == WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB

    assert by_name["multi_a"].firmware_files == ["multi/shared.bin"]
    assert by_name["multi_b"].firmware_files == ["multi/shared.bin"]


def test_parse_whence_negated_and_substring_licenses_f3() -> None:
    whence = """\
--------------------------------------------------------------------------
Driver: no_perm_drv
File: vendor/noperm.bin
Licence: Redistribution not permitted without written consent.
--------------------------------------------------------------------------
Driver: may_not_drv
File: vendor/maynot.bin
License: Firmware may not be redistributed.
--------------------------------------------------------------------------
Driver: limited_dist_drv
File: vendor/limited.bin
Licence: Distribution limited to licensed OEM partners.
--------------------------------------------------------------------------
Driver: prohibited_drv
File: vendor/prohib.bin
Licence: Redistribution prohibited.
--------------------------------------------------------------------------
Driver: restricted_drv
File: vendor/restr.bin
Licence: Restricted proprietary firmware.
--------------------------------------------------------------------------
Driver: substring_mit_drv
File: vendor/nda.bin
Licence: Use permitted under NDA; limited warranty applies.
--------------------------------------------------------------------------
Driver: no_src_restricted_drv
File: vendor/nosrc.bin
Licence: No source visible; redistribution not permitted.
--------------------------------------------------------------------------
Driver: true_mit_drv
File: vendor/open.bin
Licence: Licensed under the MIT license.
"""
    entries = parse_whence_text(whence, FW_SHA)
    by_name = {e.driver_name: e for e in entries}

    for drv in (
        "no_perm_drv",
        "may_not_drv",
        "limited_dist_drv",
        "prohibited_drv",
        "restricted_drv",
    ):
        assert (
            by_name[drv].redistributable_class == WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB
        ), f"{drv} should be OPEN_DRIVER_VENDOR_BLOB"
        assert by_name[drv].no_source_visible is False

    # "permitted" / "limited" must NOT false-match "mit"
    assert by_name["substring_mit_drv"].redistributable_class == WhenceRedistributableClass.UNKNOWN
    assert by_name["substring_mit_drv"].no_source_visible is False

    assert (
        by_name["no_src_restricted_drv"].redistributable_class
        == WhenceRedistributableClass.OPEN_DRIVER_VENDOR_BLOB
    )
    assert by_name["no_src_restricted_drv"].no_source_visible is True

    assert (
        by_name["true_mit_drv"].redistributable_class
        == WhenceRedistributableClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB
    )


def test_fu012_parse_whence_per_file_soc_scopes() -> None:
    """FU-012: Track per-file SoC scopes accurately across multi-SoC WHENCE stanzas."""
    whence = """\
--------------------------------------------------------------------------
Driver: qcom_q6v5_pas - Qualcomm PAS remoteproc
# qcom/sc7280
File: qcom/sc7280/adsp.mbn
RawFile: qcom/sc7280/cdsp.mbn
File: qcom/sm8250/slpi.mbn
# qcom/qcm6490
File: qcom/shared_qcm6490.bin
Link: qcom/qcm6490/ipa_fws.mbn -> ipa_fws_base.mbn

File: qcom/unscoped_common.bin
Licence: Redistributable. See LICENSE.qcom for details.
SPDX-License-Identifier: LicenseRef-LICENSE.qcom
"""
    entries = parse_whence_text(whence, FW_SHA)
    assert len(entries) == 1
    q6 = entries[0]
    assert q6.file_soc_scopes == {
        "qcom/sc7280/adsp.mbn": ["qcom/sc7280"],
        "qcom/sc7280/cdsp.mbn": ["qcom/sc7280"],
        "qcom/sm8250/slpi.mbn": ["qcom/sm8250"],
        "qcom/shared_qcm6490.bin": ["qcom/qcm6490"],
        "qcom/qcm6490/ipa_fws.mbn": ["qcom/qcm6490"],
    }
    assert "qcom/unscoped_common.bin" not in q6.file_soc_scopes
    assert q6.soc_scopes == ["qcom/sc7280", "qcom/sm8250", "qcom/qcm6490"]


def test_verify_blc_p1_5_whence_orphan_superseded_and_blank_line_comments() -> None:
    """P1-5: Superseded, blank-line-separated, and orphan comments never pollute soc_scopes."""
    whence = """\
--------------------------------------------------------------------------
Driver: superseded_file_drv
# qcom/sc7280
File: qcom/sm8250/adsp.mbn
File: qcom/unscoped_common.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: superseded_link_drv
# qcom/sc7280
Link: qcom/sm8250/ipa_fws.mbn -> ../common/ipa_fws.mbn
File: qcom/unscoped_after_link.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: blank_line_comment_drv
# qcom/sc7280

File: qcom/unscoped_blank.bin
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: orphan_comment_drv
File: qcom/sm8250/cdsp.mbn
# qcom/sc7280
Licence: Redistributable. See LICENSE.qcom for details.
--------------------------------------------------------------------------
Driver: genuine_comment_scoped_drv
# qcom/qcm6490
File: qcom/shared_qcm6490.bin
Link: qcom/shared_qcm6490_link.bin -> shared_qcm6490.bin
Licence: Redistributable. See LICENSE.qcom for details.
"""
    entries = parse_whence_text(whence, FW_SHA)
    by_name = {e.driver_name: e for e in entries}

    # Superseded by different path-scoped File:
    sf = by_name["superseded_file_drv"]
    assert sf.soc_scopes == ["qcom/sm8250"]
    assert sf.file_soc_scopes == {"qcom/sm8250/adsp.mbn": ["qcom/sm8250"]}

    # Superseded by different path-scoped Link:
    sl = by_name["superseded_link_drv"]
    assert sl.soc_scopes == ["qcom/sm8250"]
    assert sl.file_soc_scopes == {"qcom/sm8250/ipa_fws.mbn": ["qcom/sm8250"]}

    # Blank line clears active comment scope before any file inherits it:
    bl = by_name["blank_line_comment_drv"]
    assert bl.soc_scopes == []
    assert bl.file_soc_scopes == {}

    # Orphan comment before Licence: with zero inheriting files:
    oc = by_name["orphan_comment_drv"]
    assert oc.soc_scopes == ["qcom/sm8250"]
    assert oc.file_soc_scopes == {"qcom/sm8250/cdsp.mbn": ["qcom/sm8250"]}

    # Genuine comment-scoped File: and Link: without path-derived scope inherit it:
    gc = by_name["genuine_comment_scoped_drv"]
    assert gc.soc_scopes == ["qcom/qcm6490"]
    assert gc.file_soc_scopes == {
        "qcom/shared_qcm6490.bin": ["qcom/qcm6490"],
        "qcom/shared_qcm6490_link.bin": ["qcom/qcm6490"],
    }


@pytest.mark.live
def test_fu012_live_upstream_sync_smoke(tmp_path: Path) -> None:
    """FU-012: Opt-in live sparse upstream sync smoke test (requires EPF_RUN_LIVE_TESTS=1)."""
    if os.environ.get("EPF_RUN_LIVE_TESTS") != "1":
        pytest.skip(
            "Set EPF_RUN_LIVE_TESTS=1 and run `pytest -m live` for live upstream sync smoke test."
        )

    cache_dir = tmp_path / "repos"
    db_path = tmp_path / "upstream.sqlite"
    with OpennessStore(db_path) as store:
        synced = sync_upstream_repos([UpstreamRepoName.LINUX_FIRMWARE], cache_dir, store)
        assert UpstreamRepoName.LINUX_FIRMWARE.value in synced
        meta = synced[UpstreamRepoName.LINUX_FIRMWARE.value]
        assert len(meta.commit_sha) == 40
        assert meta.entry_count > 0
        hits = store.search_whence("ath10k")
        assert hits
        assert all(len(h.commit_sha) == 40 for h in hits)
