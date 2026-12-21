"""Integration latency & offline-zero-network tests on a 25,000-row JLCPCB catalog."""

from __future__ import annotations

import json
import socket
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from epf.core.models import PcbaTier
from epf.sourcing.jlcpcb import CDFER_EXPECTED_FORMAT, JlcpcbCatalog, JlcpcbCatalogSyncer

_UPSTREAM_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
CREATE TABLE jlc_components (
    lcsc INTEGER PRIMARY KEY NOT NULL,
    fetched_at INTEGER NOT NULL,
    present INTEGER NOT NULL,
    sync_seen INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    mfr TEXT NOT NULL,
    package TEXT NOT NULL,
    joints INTEGER NOT NULL,
    manufacturer TEXT NOT NULL,
    library_type TEXT NOT NULL,
    preferred INTEGER NOT NULL,
    last_on_stock INTEGER NOT NULL,
    description TEXT NOT NULL,
    datasheet TEXT NOT NULL,
    stock INTEGER NOT NULL,
    price TEXT NOT NULL,
    attributes TEXT NOT NULL,
    rohs INTEGER,
    eccn TEXT NOT NULL,
    assembly INTEGER,
    assembly_process TEXT,
    assembly_mode TEXT,
    website_component_id TEXT,
    attrition TEXT NOT NULL,
    basic INTEGER DEFAULT 0
);
"""


def _generate_25k_cdfer_db(path: Path) -> Path:
    """Create a realistic 25,000-row synthetic CDFER source-db-v2 catalog across all 6 families."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = OFF;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.executescript(_UPSTREAM_DDL)
    conn.execute("INSERT INTO meta VALUES ('format', ?)", (CDFER_EXPECTED_FORMAT,))

    base_ts = int(datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC).timestamp())
    att_json = '{"minPurchaseNum":1,"leastNumber":20,"leastPatchNumber":20,"lossNumber":10}'

    cap_vals = ["10pF", "100pF", "1nF", "10nF", "100nF", "1uF", "4.7uF", "10uF", "22uF"]
    cap_volts = ["6.3V", "10V", "16V", "25V", "50V"]
    cap_diels = ["C0G", "X5R", "X7R"]
    pkgs_passive = ["0402", "0603", "0805", "1206"]

    res_vals = ["10Ω", "100Ω", "1kΩ", "4.7kΩ", "10kΩ", "47kΩ", "100kΩ", "1MΩ"]
    res_tols = ["±0.1%", "±1%", "±5%"]

    mos_vgs_opts = ["4.5V", "10V"]
    mos_rds_opts = ["12mΩ", "25mΩ", "48mΩ", "120mΩ", "500mΩ"]
    mos_vds_opts = ["20V", "30V", "40V", "60V", "100V"]

    ind_vals = ["1uH", "2.2uH", "4.7uH", "10uH", "22uH", "47uH"]
    tvs_vrwm = ["3.3V", "5V", "5.25V", "12V", "24V"]
    pwr_topos = [
        ("Buck", "DC-DC Converters"),
        ("Boost", "DC-DC Converters"),
        ("LDO", "Linear Voltage Regulators"),
    ]

    rows: list[tuple[Any, ...]] = []
    total = 25_000

    for i in range(1, total + 1):
        lcsc = 100_000 + i
        fetched_at = base_ts - (i % 90) * 86400
        stock = 50 + (i * 37) % 500_000
        is_basic = 1 if (i % 53 == 0) else 0
        is_pref = 1 if (not is_basic and i % 19 == 0) else 0
        lib_type = "base" if is_basic else "expand"
        unit_p = f"{0.002 + (i % 200) * 0.001:.4f}"
        p100 = f"{0.001 + (i % 150) * 0.0008:.4f}"
        p1000 = f"{0.0008 + (i % 100) * 0.0005:.4f}"
        price = f"1-99:{unit_p},100-999:{p100},1000-:{p1000}"
        ds = f"https://jlcpcb.com/api/file/downloadByFileSystemAccessId/{800000000000 + i}"

        bucket = i % 7
        if bucket == 0:
            # Capacitors (~3,571 rows)
            cval = cap_vals[i % len(cap_vals)]
            vval = cap_volts[(i // 3) % len(cap_volts)]
            diel = cap_diels[(i // 5) % len(cap_diels)]
            pkg = pkgs_passive[i % len(pkgs_passive)]
            cat, sub = "Capacitors", "Multilayer Ceramic Capacitors MLCC - SMD/SMT"
            mfr = f"CL05CAP{i:06d}"
            mfg = "Samsung Electro Mechanics" if i % 3 else ""
            desc = f"{cval} {vval} {diel} ±10% {pkg} MLCC ROHS"
            attrs = json.dumps(
                {
                    "Capacitance": cval,
                    "Voltage Rating": vval,
                    "Temperature Coefficient": diel,
                    "Tolerance": "±10%",
                }
            )
        elif bucket == 1:
            # Resistors (~3,571 rows)
            rval = res_vals[i % len(res_vals)]
            tol = res_tols[(i // 3) % len(res_tols)]
            pkg = pkgs_passive[i % len(pkgs_passive)]
            cat, sub = "Resistors", "Chip Resistor - Surface Mount"
            mfr = f"RC{pkg}RES{i:06d}"
            mfg = "UNI-ROYAL(Uniroyal Elec)"
            desc = f"{rval} 62.5mW {tol} ±100ppm/℃ {pkg} Chip Resistor ROHS"
            attrs = json.dumps(
                {
                    "Resistance": rval,
                    "Power(Watts)": "62.5mW",
                    "Tolerance": tol,
                    "Temperature Coefficient": "±100ppm/℃",
                    "Voltage-Supply(Max)": "50V",
                }
            )
        elif bucket == 2:
            # MOSFETs (~3,571 rows)
            k = i // 7
            rds = mos_rds_opts[k % len(mos_rds_opts)]
            vgs = mos_vgs_opts[(k // 5) % len(mos_vgs_opts)]
            vds = mos_vds_opts[(k // 3) % len(mos_vds_opts)]
            ch = "N-Channel" if k % 4 != 0 else "P-Channel"
            pkg = "SOT-23" if i % 2 == 0 else "DFN-8"
            cat = "Transistors/Thyristors" if i % 5 else "Triode/MOS Tube/Transistor"
            sub = "MOSFETs"
            mfr = f"MOSFET{i:06d}"
            mfg = "Infineon Technologies"
            desc = f"{vds} {rds}@{vgs} {ch} {pkg} MOSFETs ROHS"
            attrs = json.dumps(
                {
                    "Type": ch,
                    "Drain to Source Voltage": vds,
                    "Current - Continuous Drain(Id)": f"{1 + (i % 20)}A",
                    "RDS(on)": f"{rds}@{vgs}",
                    "Gate Threshold Voltage (Vgs(th))": "1.2V" if vgs == "4.5V" else "2.5V",
                    "Gate Charge(Qg)": "8nC",
                }
            )
        elif bucket == 3:
            # Inductors (~3,571 rows)
            ival = ind_vals[i % len(ind_vals)]
            pkg = "SMD,4x4mm"
            cat, sub = "Inductors", "Power Inductors"
            mfr = f"IND{i:06d}"
            mfg = "Sunlord"
            sh = "Shielded" if i % 2 == 0 else "Unshielded"
            desc = f"{ival} {1 + (i % 5)}A 40mΩ {sh} Power Inductor"
            attrs = json.dumps(
                {
                    "Inductance": ival,
                    "Current Rating": f"{1 + (i % 5)}A",
                    "DC Resistance (DCR)": f"{20 + (i % 80)}mΩ",
                    "Current - Saturation": f"{1.5 + (i % 5)}A",
                    "Shielding": sh,
                }
            )
        elif bucket == 4:
            # Diodes / TVS (~3,571 rows)
            vrwm = tvs_vrwm[i % len(tvs_vrwm)]
            pkg = "SOT-23-6" if i % 2 == 0 else "SOD-123"
            cat, sub = "Diodes", "ESD and Surge Protection (TVS/ESD)"
            mfr = f"TVS{i:06d}"
            mfg = "STMicroelectronics"
            desc = f"{vrwm} 0.8pF ±15kV ESD Protection TVS Diode"
            attrs = json.dumps(
                {
                    "Reverse Standoff Voltage (Vrwm)": vrwm,
                    "Breakdown Voltage (Vbr)": "6.5V",
                    "Reverse Voltage (Vr)": vrwm,
                    "Forward Voltage (Vf@If)": "0.9V@10mA",
                    "Average Rectified Current (Io)": "1A",
                    "Junction Capacitance": f"{0.5 + (i % 10) * 0.5:.1f}pF",
                    "ESD Protection": "±15kV",
                }
            )
        elif bucket == 5:
            # Power ICs (~3,571 rows)
            topo, sub = pwr_topos[i % len(pwr_topos)]
            pkg = "SOT-23-5" if topo == "LDO" else "QFN-16"
            cat = "Power Management (PMIC)"
            mfr = f"PWR{topo.upper()}{i:06d}"
            mfg = "Texas Instruments"
            desc = f"2.7V~5.5V {topo} Regulator {300 + (i % 10) * 200}mA {pkg}"
            attrs = json.dumps(
                {
                    "Topology": topo,
                    "Input Voltage": "2.7V~5.5V",
                    "Output Voltage": "0.8V~3.3V",
                    "Current - Output": f"{300 + (i % 10) * 200}mA",
                    "Current - Quiescent (Iq)": f"{10 + (i % 50)}uA",
                    "Frequency - Switching": "2.2MHz" if topo != "LDO" else "",
                }
            )
        else:
            # Uncategorized rows (~3,571 rows, mimicking real 26% blank category)
            pkg = "QFN-24"
            cat, sub = "", ""
            mfr = f"UNCAT{i:06d}"
            mfg = ""
            desc = f"Special telemetry controller module batch{i % 100} {pkg}"
            attrs = "{}"

        rows.append(
            (
                lcsc,
                fetched_at,
                1,
                1,
                cat,
                sub,
                mfr,
                pkg,
                2,
                mfg,
                lib_type,
                is_pref,
                fetched_at,
                desc,
                ds,
                stock,
                price,
                attrs,
                1,
                "EAR99",
                0,
                "SMT",
                "smtWeld",
                str(i),
                att_json,
                is_basic,
            )
        )

    conn.executemany(
        "INSERT INTO jlc_components VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def _measure_p95_ms(
    fn: Callable[[], list[Any]],
    *,
    warmup: int = 2,
    runs: int = 20,
) -> tuple[float, int]:
    result: list[Any] = []
    for _ in range(warmup):
        result = fn()
    samples_ms: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        result = fn()
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    samples_ms.sort()
    p95_idx = min(len(samples_ms) - 1, max(0, round(0.95 * len(samples_ms)) - 1))
    return (samples_ms[p95_idx], len(result))


def test_jlcpcb_25k_parametric_and_fts_latency_under_50ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outbound_attempts = 0

    def _fail_network(*args: Any, **kwargs: Any) -> Any:
        nonlocal outbound_attempts
        outbound_attempts += 1
        raise AssertionError("Outbound network call attempted during offline JLCPCB query!")

    monkeypatch.setattr(socket.socket, "connect", _fail_network)
    monkeypatch.setattr(socket, "getaddrinfo", _fail_network)

    src_db = _generate_25k_cdfer_db(tmp_path / "cdfer_25k.sqlite3")
    catalog_path = tmp_path / "catalogs" / "jlcpcb.sqlite"

    sync_result = JlcpcbCatalogSyncer(catalog_path=catalog_path).sync_catalog(source_file=src_db)
    assert sync_result.total_rows == 25_000
    assert all(count > 3000 for count in sync_result.family_counts.values())

    with JlcpcbCatalog(catalog_path) as cat:
        benchmarks: dict[str, Callable[[], list[Any]]] = {
            "capacitors_0402_10uf_ge10v_x5r": lambda: cat.search(
                category="capacitors",
                package_code="0402",
                constraints=[
                    "capacitance_f == 10uF",
                    "voltage_rating_v >= 10V",
                    "dielectric == X5R",
                ],
                limit=20,
            ),
            "resistors_0402_10k_1pct_basic": lambda: cat.search(
                category="resistors",
                package_code="0402",
                constraints=["resistance_ohm == 10kOhm", "tolerance_pct == 1%"],
                pcba_tier=PcbaTier.BASIC,
                limit=20,
            ),
            "mosfets_n_rdson_vgs_4v5_bp": lambda: cat.search(
                category="mosfets",
                constraints=[
                    "channel_type == N",
                    "rds_on_ohm@vgs=4.5V <= 50mOhm",
                    "vds_max_v >= 30V",
                ],
                basic_or_preferred_only=True,
                limit=20,
            ),
            "inductors_4u7_shielded": lambda: cat.search(
                category="inductors",
                constraints=[
                    "inductance_h == 4.7uH",
                    "saturation_current_a >= 2A",
                    "shielded == true",
                ],
                limit=20,
            ),
            "diodes_tvs_5v_low_cj": lambda: cat.search(
                category="diodes_tvs",
                constraints=["vrwm_v >= 5V", "cj_f <= 2pF", "esd_kv >= 15"],
                limit=20,
            ),
            "power_ics_buck_ge1a": lambda: cat.search(
                category="power_ics",
                constraints=["topology == buck", "iout_max_a >= 1A", "vin_max_v >= 5V"],
                limit=20,
            ),
            "fts5_uncategorized_telemetry": lambda: cat.search(
                "telemetry batch42",
                limit=20,
            ),
            "mpn_exact_lookup": lambda: cat.lookup_by_mpn("CL05CAP000070"),
        }

        timings_ms: dict[str, float] = {}
        for name, fn in benchmarks.items():
            p95_ms, count = _measure_p95_ms(fn)
            timings_ms[name] = round(p95_ms, 3)
            assert count > 0, f"Expected non-empty matches for {name}"
            assert p95_ms < 50.0, f"{name} P95 latency {p95_ms:.3f} ms exceeded 50 ms target"

        # Verify MOSFET vgs=1.8V returns 0 hits (never false-matches 4.5V or 10V specs)
        p95_1v8, count_1v8 = _measure_p95_ms(
            lambda: cat.search(
                category="mosfets",
                constraints=["channel_type == N", "rds_on_ohm@vgs=1.8V <= 50mOhm"],
                limit=20,
            )
        )
        assert count_1v8 == 0
        assert p95_1v8 < 50.0

    assert outbound_attempts == 0
