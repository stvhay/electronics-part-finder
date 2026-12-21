"""Pydantic v2 models for the Silicon Openness & Driver-Availability Gate (M4)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import Field, field_validator, model_validator

from epf.core.models import ConstraintVerdict, EpfModel, OpennessClass, utc_now

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

# Curated, strictly conservative SoC-family alias groups aligned with mainline Linux
# devicetree compatibles and linux-firmware directory conventions (FU-012).
_SOC_FAMILY_GROUPS: tuple[tuple[str, ...], ...] = (
    ("sc7280", "qcm6490", "qcs6490"),
    ("sm8250", "qrb5165"),
    ("sm6115", "qrb4210"),
    ("qcm2290", "qrb2210"),
    ("rk3588", "rk3588s"),
    ("imx8mp", "imx8mplus"),
    ("imx8mm", "imx8mmini"),
    ("imx8mn", "imx8mnano"),
    ("imx8mq", "imx8mquad"),
    ("bcm2712", "rpi5"),
)

SOC_FAMILY_ALIASES: dict[str, tuple[str, ...]] = {
    member: tuple(other for other in group if other != member)
    for group in _SOC_FAMILY_GROUPS
    for member in group
}


def expand_soc_aliases(identifier: str) -> list[str]:
    """Return ``[identifier, *curated_aliases]``, preserving any ``vendor,`` DT prefix."""
    cleaned = identifier.strip()
    if not cleaned:
        return []
    results: list[str] = [cleaned]
    if "," in cleaned:
        vendor, model = (part.strip() for part in cleaned.split(",", 1))
        if vendor and model:
            for alias in SOC_FAMILY_ALIASES.get(model.lower(), ()):
                candidate = f"{vendor},{alias}"
                if candidate.lower() != cleaned.lower():
                    results.append(candidate)
        return results
    for alias in SOC_FAMILY_ALIASES.get(cleaned.lower(), ()):
        if alias != cleaned.lower():
            results.append(alias)
    return results


def validate_commit_sha40(value: str) -> str:
    """Validate and normalize a full 40-character hexadecimal Git commit SHA (FU-006)."""
    sha = value.strip()
    if not _COMMIT_SHA_RE.fullmatch(sha):
        raise ValueError(
            f"commit_sha must be a full 40-character hex SHA (never truncated), got {value!r}"
        )
    return sha.lower()


class UpstreamRepoName(StrEnum):
    """Supported upstream open-source repositories indexed by ``epf openness``."""

    LINUX = "linux"
    LIBCAMERA = "libcamera"
    LINUX_FIRMWARE = "linux-firmware"
    U_BOOT = "u-boot"
    ZEPHYR = "zephyr"
    COREBOOT = "coreboot"


class BusOrMatchType(StrEnum):
    """Driver or binding match-table mechanism recorded for an upstream hit."""

    DT_BINDING = "dt_binding"
    OF_DEVICE_ID = "of_device_id"
    I2C_DEVICE_ID = "i2c_device_id"
    SPI_DEVICE_ID = "spi_device_id"
    PCI_DEVICE_ID = "pci_device_id"
    USB_DEVICE_ID = "usb_device_id"
    DRM_PANEL = "drm_panel"
    V4L2_SENSOR = "v4l2_sensor"
    LIBCAMERA_SENSOR = "libcamera_sensor"
    LIBCAMERA_IPA = "libcamera_ipa"
    UBOOT_UDEVICE_ID = "uboot_udevice_id"
    ZEPHYR_DT = "zephyr_dt"
    ZEPHYR_DRV_COMPAT = "zephyr_drv_compat"
    COREBOOT_DRIVER = "coreboot_driver"
    ACPI_ID = "acpi_id"


class WhenceRedistributableClass(StrEnum):
    """Firmware redistribution classification parsed from ``linux-firmware/WHENCE``."""

    OPEN_DRIVER_REDISTRIBUTABLE_BLOB = "open_driver_redistributable_blob"
    OPEN_DRIVER_VENDOR_BLOB = "open_driver_vendor_blob"
    UNKNOWN = "unknown"


class OpennessRiskFlag(StrEnum):
    """Risk flags emitted by the openness gate per docs/SPEC.md §12.3."""

    NO_MAINLINE_DRIVER = "NO_MAINLINE_DRIVER"
    NDA_LOCKED_SILICON = "NDA_LOCKED_SILICON"
    UNKNOWN_OPENNESS = "UNKNOWN_OPENNESS"


class OpennessPolicyName(StrEnum):
    """Built-in named openness policy presets per docs/SPEC.md §9.4."""

    OPEN_PHONE_STRICT = "open-phone-strict"
    OPEN_PHONE_PRAGMATIC = "open-phone-pragmatic"
    EMBEDDED_ZEPHYR = "embedded-zephyr"


class UpstreamDriverEntry(EpfModel):
    """Single indexed upstream driver or binding citation with full commit SHA provenance."""

    repo: UpstreamRepoName
    commit_sha: str
    file_path: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    compatible_string: str
    subsystem: str
    driver_symbol: str | None = None
    bus_or_match_type: BusOrMatchType
    kconfig_symbol: str | None = None

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return validate_commit_sha40(value)

    @model_validator(mode="after")
    def _validate_lines(self) -> UpstreamDriverEntry:
        if self.line_end < self.line_start:
            raise ValueError(
                f"line_end ({self.line_end}) must be >= line_start ({self.line_start})"
            )
        return self

    @property
    def line_range(self) -> str:
        """Compact ``start-end`` line-range citation."""
        return f"{self.line_start}-{self.line_end}"


class WhenceEntry(EpfModel):
    """Parsed ``linux-firmware/WHENCE`` stanza with SoC scoping and license status."""

    driver_name: str
    firmware_files: list[str] = Field(default_factory=list)
    license_summary: str | None = None
    redistributable_class: WhenceRedistributableClass = WhenceRedistributableClass.UNKNOWN
    soc_scopes: list[str] = Field(default_factory=list)
    file_soc_scopes: dict[str, list[str]] = Field(default_factory=dict)
    no_source_visible: bool = False
    commit_sha: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    spdx_ids: list[str] = Field(default_factory=list)

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return validate_commit_sha40(value)

    @model_validator(mode="after")
    def _validate_lines(self) -> WhenceEntry:
        if self.line_end < self.line_start:
            raise ValueError(
                f"line_end ({self.line_end}) must be >= line_start ({self.line_start})"
            )
        return self

    @property
    def line_range(self) -> str:
        """Compact ``start-end`` line-range citation."""
        return f"{self.line_start}-{self.line_end}"


class OpennessOverride(EpfModel):
    """Manual or curated openness claim overriding automated index heuristics."""

    identifier: str = Field(min_length=1)
    openness_class: OpennessClass
    evidence_url_or_ref: str = Field(min_length=1)
    commit_sha: str | None = None
    file_path: str | None = None
    line_range: str | None = None
    compatible_string: str | None = None
    note: str | None = None
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_commit_sha40(value)


class SyncMetadata(EpfModel):
    """Recorded sync state for an upstream repository in ``upstream.sqlite``."""

    repo: UpstreamRepoName
    commit_sha: str
    synced_at: datetime
    entry_count: int = Field(ge=0)

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return validate_commit_sha40(value)


class OpennessPolicy(EpfModel):
    """Evaluation policy preset matching docs/SPEC.md §9.4."""

    name: str
    allowed_classes: list[OpennessClass]
    warn_classes: list[OpennessClass] = Field(default_factory=list)
    require_mainline_linux: bool = False
    require_zephyr: bool = False
    require_camera_libcamera: bool = False
    require_display_drm: bool = False


POLICY_PRESETS: dict[str, OpennessPolicy] = {
    OpennessPolicyName.OPEN_PHONE_STRICT.value: OpennessPolicy(
        name=OpennessPolicyName.OPEN_PHONE_STRICT.value,
        allowed_classes=[
            OpennessClass.OPEN_NO_BLOB,
            OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
        ],
        warn_classes=[],
        require_mainline_linux=True,
        require_camera_libcamera=True,
        require_display_drm=True,
    ),
    OpennessPolicyName.OPEN_PHONE_PRAGMATIC.value: OpennessPolicy(
        name=OpennessPolicyName.OPEN_PHONE_PRAGMATIC.value,
        allowed_classes=[
            OpennessClass.OPEN_NO_BLOB,
            OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
            OpennessClass.OPEN_DRIVER_VENDOR_BLOB,
        ],
        warn_classes=[OpennessClass.OPEN_DRIVER_VENDOR_BLOB],
        require_mainline_linux=True,
    ),
    OpennessPolicyName.EMBEDDED_ZEPHYR.value: OpennessPolicy(
        name=OpennessPolicyName.EMBEDDED_ZEPHYR.value,
        allowed_classes=[
            OpennessClass.OPEN_NO_BLOB,
            OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
            OpennessClass.OPEN_DRIVER_VENDOR_BLOB,
            OpennessClass.OUT_OF_TREE_VENDOR_SDK,
        ],
        warn_classes=[OpennessClass.OPEN_DRIVER_VENDOR_BLOB],
        require_zephyr=True,
    ),
}


_POLICY_ALIASES: dict[str, str] = {
    "strict": OpennessPolicyName.OPEN_PHONE_STRICT.value,
    "pragmatic": OpennessPolicyName.OPEN_PHONE_PRAGMATIC.value,
    "zephyr": OpennessPolicyName.EMBEDDED_ZEPHYR.value,
}


def get_policy(policy: str | OpennessPolicy) -> OpennessPolicy:
    """Resolve a policy preset (or shorthand alias) or return an ``OpennessPolicy``."""
    if isinstance(policy, OpennessPolicy):
        return policy
    key = policy.strip().lower()
    key = _POLICY_ALIASES.get(key, key)
    if key not in POLICY_PRESETS:
        valid = ", ".join(sorted(POLICY_PRESETS))
        raise ValueError(f"Unknown openness policy {policy!r}; expected one of: {valid}")
    return POLICY_PRESETS[key]


class OpennessCheckResult(EpfModel):
    """Structured openness-gate verdict with exact upstream provenance citations."""

    identifier: str
    verdict: ConstraintVerdict
    openness_class: OpennessClass
    policy: str
    risk_flags: list[OpennessRiskFlag] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    driver_hits: list[UpstreamDriverEntry] = Field(default_factory=list)
    whence_hits: list[WhenceEntry] = Field(default_factory=list)
    override_used: OpennessOverride | None = None
