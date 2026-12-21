"""Layer-2 typed SI category profiles (12 families), extra_specs helper, and EE physics checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from epf.core.models import SourceRef, SourceTier, SpecClaim, ValueType


@dataclass(frozen=True, slots=True)
class AttributeSpec:
    """Typed specification metadata for a category attribute."""

    key: str
    value_type: ValueType
    unit: str = ""
    rel_tol: float = 0.01
    abs_tol: float = 1e-18
    description: str = ""


@dataclass(frozen=True, slots=True)
class CategoryProfile:
    """One of the 12 core typed PCB component families (docs/SPEC.md §6.2)."""

    category_id: str
    display_name: str
    attributes: dict[str, AttributeSpec]


@dataclass(frozen=True, slots=True)
class InvariantViolation:
    """Deterministic EE physics/sanity invariant violation."""

    rule: str
    message: str
    attrs: tuple[str, ...]


def _specs(*items: AttributeSpec) -> dict[str, AttributeSpec]:
    return {item.key: item for item in items}


def _s(key: str, unit: str = "", desc: str = "", rel_tol: float = 0.01) -> AttributeSpec:
    return AttributeSpec(
        key=key,
        value_type=ValueType.SCALAR,
        unit=unit,
        rel_tol=rel_tol,
        description=desc,
    )


def _b(key: str, desc: str = "") -> AttributeSpec:
    return AttributeSpec(key=key, value_type=ValueType.BOOL, description=desc)


def _e(key: str, desc: str = "") -> AttributeSpec:
    return AttributeSpec(key=key, value_type=ValueType.ENUM, description=desc)


def _l(key: str, desc: str = "") -> AttributeSpec:
    return AttributeSpec(key=key, value_type=ValueType.LIST, description=desc)


CATEGORY_PROFILES: dict[str, CategoryProfile] = {
    "resistors": CategoryProfile(
        category_id="resistors",
        display_name="Resistors",
        attributes=_specs(
            _s("resistance_ohm", "ohm", "Nominal resistance"),
            _s("tolerance_pct", "pct", "Resistance tolerance"),
            _s("power_w", "W", "Rated power dissipation @ temp_c"),
            _s("tcr_ppm_per_c", "ppm_per_C", "Temperature coefficient of resistance"),
            _s("max_working_v", "V", "Maximum working voltage"),
            _b("current_sense_bool", "Current-sense resistor flag"),
            _s("pulse_rating_w", "W", "Pulse power rating"),
        ),
    ),
    "capacitors": CategoryProfile(
        category_id="capacitors",
        display_name="Capacitors / MLCCs",
        attributes=_specs(
            _s("capacitance_f", "F", "Nominal capacitance"),
            _s("capacitance_eff_f", "F", "Effective capacitance @ {vdc_v, temp_c, freq_hz}"),
            _s("voltage_rated_v", "V", "Rated DC voltage"),
            _e("dielectric", "Dielectric class (C0G/NP0/X5R/X7R/X6S)"),
            _s("tolerance_pct", "pct", "Capacitance tolerance"),
            _s("esr_ohm", "ohm", "ESR @ freq_hz"),
            _s("ripple_current_a", "A", "Rated ripple current"),
        ),
    ),
    "inductors": CategoryProfile(
        category_id="inductors",
        display_name="Inductors / Ferrites",
        attributes=_specs(
            _s("inductance_h", "H", "Inductance @ freq_hz"),
            _s("i_sat_a", "A", "Saturation current @ drop_pct"),
            _s("i_rms_a", "A", "Thermal RMS current @ temp_rise_c"),
            _s("dcr_ohm", "ohm", "DC resistance"),
            _s("srf_hz", "Hz", "Self-resonant frequency"),
            _s("impedance_ohm", "ohm", "Ferrite bead impedance @ freq_hz"),
            _b("shielded_bool", "Magnetically shielded flag"),
        ),
    ),
    "diodes_tvs": CategoryProfile(
        category_id="diodes_tvs",
        display_name="Diodes / TVS / ESD",
        attributes=_specs(
            _s("v_rwm_v", "V", "Reverse standoff working voltage"),
            _s("v_br_v", "V", "Breakdown voltage"),
            _s("v_clamp_v", "V", "Clamping voltage @ ipp_a"),
            _s("esd_air_kv", "V", "IEC 61000-4-2 air ESD rating (SI volts)"),
            _s("esd_contact_kv", "V", "IEC 61000-4-2 contact ESD rating (SI volts)"),
            _s("capacitance_j_f", "F", "Junction capacitance @ {vdc_v, freq_hz}"),
            _s("v_f_v", "V", "Forward voltage @ if_a"),
            _s("i_f_max_a", "A", "Maximum forward current"),
            _s("t_rr_s", "s", "Reverse recovery time"),
            _b("bidirectional_bool", "Bidirectional TVS flag"),
        ),
    ),
    "mosfets_bjts": CategoryProfile(
        category_id="mosfets_bjts",
        display_name="MOSFETs / BJTs",
        attributes=_specs(
            _e("polarity", "N/P/NPN/PNP"),
            _s("v_ds_max_v", "V", "Drain-source max voltage"),
            _s("v_gs_max_v", "V", "Gate-source max voltage"),
            _s("v_gs_th_v", "V", "Gate threshold voltage"),
            _s("rds_on_ohm", "ohm", "On resistance @ {vgs_v, id_a, tj_c}"),
            _s("i_d_cont_a", "A", "Continuous drain current"),
            _s("q_g_c", "C", "Total gate charge @ vgs_v"),
            _s("c_iss_f", "F", "Input capacitance"),
            _s("r_theta_ja_c_per_w", "C_per_W", "Junction-to-ambient thermal resistance"),
        ),
    ),
    "power_ics": CategoryProfile(
        category_id="power_ics",
        display_name="Power ICs (LDO / Buck / Boost / PMIC)",
        attributes=_specs(
            _e("topology", "Regulator topology"),
            _s("v_in_min_v", "V", "Minimum input voltage"),
            _s("v_in_max_v", "V", "Maximum input voltage"),
            _s("v_out_min_v", "V", "Minimum output voltage"),
            _s("v_out_max_v", "V", "Maximum output voltage"),
            _s("i_out_max_a", "A", "Maximum output current"),
            _s("i_q_a", "A", "Quiescent current"),
            _s("f_sw_hz", "Hz", "Switching frequency"),
            _s("v_dropout_v", "V", "Dropout voltage @ i_out_a"),
            _s("psrr_db", "dB", "PSRR @ freq_hz"),
            _s("output_noise_vrms", "V", "Output noise voltage RMS"),
            _s("rail_count", "", "Number of output rails"),
            _l("required_ext_passives_json", "Required external passives"),
        ),
    ),
    "opamps_comparators": CategoryProfile(
        category_id="opamps_comparators",
        display_name="Op-Amps / Comparators",
        attributes=_specs(
            _s("channel_count", "", "Number of channels"),
            _s("v_supply_min_v", "V", "Minimum supply voltage"),
            _s("v_supply_max_v", "V", "Maximum supply voltage"),
            _s("gbw_hz", "Hz", "Gain-bandwidth product"),
            _s("slew_rate_v_per_s", "V/s", "Slew rate"),
            _s("v_os_v", "V", "Input offset voltage"),
            _s("i_b_a", "A", "Input bias current"),
            _s("input_noise_v_per_sqrt_hz", "V/sqrt(Hz)", "Input noise density"),
            _b("rr_input_bool", "Rail-to-rail input"),
            _b("rr_output_bool", "Rail-to-rail output"),
            _s("i_q_a", "A", "Quiescent current"),
        ),
    ),
    "crystals_oscillators": CategoryProfile(
        category_id="crystals_oscillators",
        display_name="Crystals / Oscillators",
        attributes=_specs(
            _s("freq_hz", "Hz", "Nominal frequency"),
            _s("freq_stability_ppm", "ppm", "Frequency stability"),
            _s("freq_tolerance_ppm", "ppm", "Frequency tolerance"),
            _s("load_cap_f", "F", "Load capacitance"),
            _s("esr_ohm", "ohm", "Equivalent series resistance"),
            _s("drive_level_w", "W", "Drive level"),
            _e("output_logic", "Output logic family"),
            _s("jitter_rms_s", "s", "RMS jitter"),
            _s("startup_time_s", "s", "Startup time"),
        ),
    ),
    "mcus_socs_memory": CategoryProfile(
        category_id="mcus_socs_memory",
        display_name="MCUs / SoCs / Memory",
        attributes=_specs(
            _e("core_arch", "CPU core architecture"),
            _s("clock_max_hz", "Hz", "Max clock frequency"),
            _s("flash_bytes", "bytes", "Flash capacity in bytes"),
            _s("ram_bytes", "bytes", "RAM capacity in bytes"),
            _s("v_core_v", "V", "Core supply voltage"),
            _s("v_io_min_v", "V", "Min I/O voltage"),
            _s("v_io_max_v", "V", "Max I/O voltage"),
            _s("gpio_count", "", "GPIO pin count"),
            _l("interfaces_json", "Supported peripheral interfaces"),
            _s("pkg_ball_pitch_m", "m", "Package ball pitch"),
        ),
    ),
    "rf_frontend": CategoryProfile(
        category_id="rf_frontend",
        display_name="RF Front-End / Antennas",
        attributes=_specs(
            _s("freq_min_hz", "Hz", "Minimum operating frequency"),
            _s("freq_max_hz", "Hz", "Maximum operating frequency"),
            _l("bands_json", "Supported RF bands"),
            _s("gain_db", "dB", "Gain"),
            _s("noise_figure_db", "dB", "Noise figure"),
            _s("p1db_dbm", "dBm", "1 dB compression point"),
            _s("ip3_dbm", "dBm", "Third-order intercept point"),
            _s("insertion_loss_db", "dB", "Insertion loss"),
            _s("vswr", "", "Voltage standing wave ratio"),
            _s("impedance_ohm", "ohm", "Characteristic impedance"),
        ),
    ),
    "sensors_cameras_displays": CategoryProfile(
        category_id="sensors_cameras_displays",
        display_name="Sensors / MEMS / Cameras / Displays",
        attributes=_specs(
            _e("sensor_type", "Sensor/display subtype"),
            _e("interface", "Primary interface (I2C/SPI/MIPI_CSI/MIPI_DSI)"),
            _l("i2c_addresses_json", "Fixed + strap-selectable I2C addresses"),
            _s("v_dd_min_v", "V", "Minimum VDD supply"),
            _s("v_dd_max_v", "V", "Maximum VDD supply"),
            _s("v_io_min_v", "V", "Minimum VDDIO supply"),
            _s("v_io_max_v", "V", "Maximum VDDIO supply"),
            _s("i_active_a", "A", "Active supply current"),
            _s("i_sleep_a", "A", "Sleep/standby current"),
            _l("resolution_json", "Resolution"),
            _s("mipi_lanes", "", "MIPI lane count"),
            _e("panel_driver_ic", "Display panel driver IC"),
        ),
    ),
    "connectors": CategoryProfile(
        category_id="connectors",
        display_name="Connectors",
        attributes=_specs(
            _e("connector_family", "Connector family"),
            _s("pin_count", "", "Pin/contact count"),
            _s("pitch_m", "m", "Contact pitch"),
            _s("current_per_pin_a", "A", "Current rating per pin"),
            _s("voltage_max_v", "V", "Maximum rated voltage"),
            _s("data_rate_bps", "bps", "Rated data rate"),
            _s("mated_height_m", "m", "Mated height"),
            _e("orientation", "Mounting orientation"),
            _b("shielded_bool", "Shielded flag"),
            _s("mating_cycles", "", "Rated mating cycles"),
            _e("ip_rating", "Ingress protection rating"),
        ),
    ),
}


def get_category_profile(category_id: str) -> CategoryProfile:
    """Return the CategoryProfile for ``category_id`` or raise KeyError."""
    key = category_id.strip().lower()
    if key not in CATEGORY_PROFILES:
        raise KeyError(f"Unknown category: {category_id!r}")
    return CATEGORY_PROFILES[key]


def is_known_attr(category_id: str | None, attr_key: str) -> bool:
    """Return True if ``attr_key`` is defined in the typed Layer-2 category profile."""
    if not category_id:
        return False
    profile = CATEGORY_PROFILES.get(category_id.strip().lower())
    if profile is None:
        return False
    return attr_key in profile.attributes


def get_attr_tolerances(
    attr_key: str,
    category_id: str | None = None,
) -> tuple[float, float]:
    """Return ``(rel_tol, abs_tol)`` for ``attr_key`` from CATEGORY_PROFILES, or defaults."""
    key = attr_key.strip().lower()
    if category_id:
        profile = CATEGORY_PROFILES.get(category_id.strip().lower())
        if profile is not None and key in profile.attributes:
            spec = profile.attributes[key]
            return (spec.rel_tol, spec.abs_tol)
    for profile in CATEGORY_PROFILES.values():
        if key in profile.attributes:
            spec = profile.attributes[key]
            return (spec.rel_tol, spec.abs_tol)
    return (0.01, 1e-18)


def build_extra_spec_claim(
    *,
    subject_key: str,
    attr_key: str,
    value_type: ValueType,
    value_json: dict[str, Any],
    source_tier: SourceTier,
    source_ref: SourceRef,
    extractor_id: str,
    conditions_json: dict[str, Any] | None = None,
    package_code: str | None = None,
    verbatim_quote: str | None = None,
    confidence: float = 0.8,
) -> SpecClaim:
    """Create a Layer-3 open extension SpecClaim without requiring a schema migration."""
    return SpecClaim(
        subject_key=subject_key,
        package_code=package_code,
        attr_key=attr_key.strip().lower(),
        value_type=value_type,
        value_json=value_json,
        conditions_json=conditions_json or {},
        source_tier=source_tier,
        source_ref=source_ref,
        verbatim_quote=verbatim_quote,
        extractor_id=extractor_id,
        confidence=confidence,
    )


def _num(specs: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = specs.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def check_physics_invariants(specs: Mapping[str, Any]) -> list[InvariantViolation]:
    """Validate deterministic EE physics and sanity invariants across a spec dictionary."""
    violations: list[InvariantViolation] = []

    # 1. Temperature range: temp_min_c < temp_max_c
    t_min = _num(specs, "temp_min_c")
    t_max = _num(specs, "temp_max_c")
    if t_min is not None and t_max is not None and not (t_min < t_max):
        violations.append(
            InvariantViolation(
                rule="temp_min_lt_max",
                message=f"temp_min_c ({t_min}) must be < temp_max_c ({t_max})",
                attrs=("temp_min_c", "temp_max_c"),
            )
        )

    # 2. MOSFET gate threshold vs gate max: vgs_th_max_v < vgs_max_v
    vgs_th = _num(specs, "vgs_th_max_v", "v_gs_th_max_v", "v_gs_th_v")
    vgs_max = _num(specs, "vgs_max_v", "v_gs_max_v")
    if vgs_th is not None and vgs_max is not None and not (vgs_th < vgs_max):
        violations.append(
            InvariantViolation(
                rule="vgs_th_lt_vgs_max",
                message=f"vgs_th_max_v ({vgs_th}) must be < vgs_max_v ({vgs_max})",
                attrs=("vgs_th_max_v", "vgs_max_v"),
            )
        )

    # 3. TVS / ESD voltage ladder: vrwm_v < vbr_v <= vclamp_v
    vrwm = _num(specs, "vrwm_v", "v_rwm_v")
    vbr = _num(specs, "vbr_v", "v_br_v")
    vclamp = _num(specs, "vclamp_v", "v_clamp_v")
    if vrwm is not None and vbr is not None and not (vrwm < vbr):
        violations.append(
            InvariantViolation(
                rule="vrwm_lt_vbr",
                message=f"vrwm_v ({vrwm}) must be < vbr_v ({vbr})",
                attrs=("vrwm_v", "vbr_v"),
            )
        )
    if vbr is not None and vclamp is not None and not (vbr <= vclamp):
        violations.append(
            InvariantViolation(
                rule="vbr_le_vclamp",
                message=f"vbr_v ({vbr}) must be <= vclamp_v ({vclamp})",
                attrs=("vbr_v", "vclamp_v"),
            )
        )

    # 4. Per-pin absolute max bounds: abs_max_min_v < abs_max_max_v
    abs_min = _num(specs, "abs_max_min_v")
    abs_max = _num(specs, "abs_max_max_v")
    if abs_min is not None and abs_max is not None and not (abs_min < abs_max):
        violations.append(
            InvariantViolation(
                rule="abs_max_min_lt_max",
                message=f"abs_max_min_v ({abs_min}) must be < abs_max_max_v ({abs_max})",
                attrs=("abs_max_min_v", "abs_max_max_v"),
            )
        )

    # 5. Inductor saturation current: i_sat_a > 0
    i_sat = _num(specs, "i_sat_a")
    if i_sat is not None and not (i_sat > 0.0):
        violations.append(
            InvariantViolation(
                rule="i_sat_positive",
                message=f"i_sat_a ({i_sat}) must be > 0",
                attrs=("i_sat_a",),
            )
        )

    # 6. MLCC DC-bias derated capacitance <= nominal * (1 + tol)
    dc_bias_cap = _num(specs, "dc_bias_cap_f", "capacitance_eff_f")
    nominal_cap = _num(specs, "nominal_cap_f", "capacitance_f")
    tol_raw = _num(specs, "tolerance_pct")
    tol = (tol_raw / 100.0) if tol_raw is not None else 0.0
    if dc_bias_cap is not None and nominal_cap is not None:
        upper = nominal_cap * (1.0 + tol)
        if dc_bias_cap > upper * (1.0 + 1e-12):
            violations.append(
                InvariantViolation(
                    rule="dc_bias_cap_le_nominal_upper",
                    message=(
                        f"dc_bias_cap_f ({dc_bias_cap}) exceeds nominal_cap_f * (1 + tol) ({upper})"
                    ),
                    attrs=("dc_bias_cap_f", "nominal_cap_f"),
                )
            )

    # 7. Basic positivity / non-negativity checks on passive values (0 ohm jumpers allowed)
    r_val = _num(specs, "resistance_ohm")
    if r_val is not None and r_val < 0.0:
        violations.append(
            InvariantViolation(
                rule="resistance_ohm_non_negative",
                message=f"resistance_ohm ({r_val}) must be >= 0",
                attrs=("resistance_ohm",),
            )
        )
    for pos_key in ("capacitance_f", "inductance_h"):
        val = _num(specs, pos_key)
        if val is not None and val <= 0.0:
            violations.append(
                InvariantViolation(
                    rule=f"{pos_key}_positive",
                    message=f"{pos_key} ({val}) must be > 0",
                    attrs=(pos_key,),
                )
            )

    # 8. Supply / frequency ranges
    for lo_key, hi_key in (
        ("v_in_min_v", "v_in_max_v"),
        ("v_out_min_v", "v_out_max_v"),
        ("v_supply_min_v", "v_supply_max_v"),
        ("v_io_min_v", "v_io_max_v"),
        ("freq_min_hz", "freq_max_hz"),
    ):
        lo = _num(specs, lo_key)
        hi = _num(specs, hi_key)
        if lo is not None and hi is not None and lo > hi:
            violations.append(
                InvariantViolation(
                    rule=f"{lo_key}_le_{hi_key}",
                    message=f"{lo_key} ({lo}) must be <= {hi_key} ({hi})",
                    attrs=(lo_key, hi_key),
                )
            )

    return violations
