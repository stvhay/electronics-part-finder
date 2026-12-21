#!/usr/bin/env python3
"""Spike S3: Offline JLCPCB/LCSC SQLite mirror ingestion & query latency probe.

Run with:
    uv run --python 3.12 --with httpx python spikes/s3_jlcpcb/probe.py

Downloads live mirror snapshots strictly into /tmp/epf-spike-s3/ (never into the repo).
Saves tiny (< 50 KB total) sanitized schema + 10-row sample + benchmark JSON fixtures
under tests/fixtures/spikes/jlcpcb/.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "spikes" / "jlcpcb"
DEFAULT_WORK_DIR = Path("/tmp/epf-spike-s3")

CDFER_SQLITE_URL = "https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components.sqlite3"
CDFER_CSV_URL = "https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components-basic-preferred.csv"
JLCPARTS_DATA_BASE = "https://yaqwsx.github.io/jlcparts/data"

# ---------------------------------------------------------------------------
# Minimal deterministic SI unit parsers (prototype for M0/M3 validation)
# ---------------------------------------------------------------------------

SI_PREFIX: dict[str, float] = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

CAP_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([pnuµμm]?)F\s*$", re.IGNORECASE)
CAP_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([pnuµμm])F\b")

# Matches "10kΩ", "4.7Ω", "100mΩ", "0Ω", "1MΩ", "10kohm", "4.7R"
RES_ATTR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mMkKµμu]?)\s*(?:Ω|ω|ohm|R)?\s*$")
RES_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([mMkKµμu]?)\s*(?:Ω|ω|ohm)\b")

VOLT_RE = re.compile(r"^\s*[±+-]?\s*(\d+(?:\.\d+)?)\s*([muµμkK]?)V\s*(?:DC|AC)?\s*$", re.IGNORECASE)
VOLT_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([mkK]?)V\b")

TOL_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*%")
TOL_ABS_CAP_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*([pnuµμ])F")

POWER_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mµμukK]?)W\s*$")
POWER_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([m])?W\b")

CURR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mµμu]?)A\s*$")
# Matches "12mΩ@10V", "12mΩ@10V,5A", "0.05Ω@4.5V"
RDSON_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([mµμukK]?)\s*(?:Ω|ω|ohm)\s*(?:@\s*(\d+(?:\.\d+)?)\s*V)?", re.IGNORECASE)
# Matches "4V", "1.5V@250uA", "1V~2.5V"
VGSTH_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([m]?V)(?:\s*~\s*(\d+(?:\.\d+)?)\s*([m]?V))?", re.IGNORECASE)
TCR_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*ppm\s*/\s*(?:℃|°C|C|K)")

DIEL_NORM = {
    "NP0": "C0G",
    "C0G": "C0G",
    "COG": "C0G",
    "X5R": "X5R",
    "X7R": "X7R",
    "X6S": "X6S",
    "X7S": "X7S",
    "X7T": "X7T",
    "Y5V": "Y5V",
    "Z5U": "Z5U",
    "X8R": "X8R",
    "X8L": "X8L",
    "U2J": "U2J",
    "CH": "CH",
    "SL": "SL",
}
DIEL_DESC_RE = re.compile(r"\b(C0G|NP0|COG|X5R|X7R|X6S|X7S|X7T|X8R|X8L|Y5V|Z5U|U2J)\b", re.IGNORECASE)

PRICE_BREAK_RE = re.compile(r"^(\d+)-(\d*):(\d+(?:\.\d+)?)$")

PKG_NORM_RE = re.compile(r"^(01005|0201|0402|0603|0805|1206|1210|1806|1812|2010|2220|2512)\b")


def parse_cap_f(val: str | None) -> float | None:
    if not val:
        return None
    m = CAP_RE.match(val.replace(" ", ""))
    if not m:
        return None
    num, prefix = float(m.group(1)), m.group(2)
    # Note: lowercase 'm' in mF vs uppercase 'M' rarely used; SI_PREFIX maps 'm' -> 1e-3
    scale = SI_PREFIX.get(prefix, SI_PREFIX.get(prefix.lower()))
    if scale is None:
        return None
    return num * scale


def parse_cap_from_desc(desc: str | None) -> float | None:
    if not desc:
        return None
    m = CAP_DESC_RE.search(desc)
    if not m:
        return None
    scale = SI_PREFIX.get(m.group(2))
    return float(m.group(1)) * scale if scale else None


def parse_res_ohm(val: str | None) -> float | None:
    if not val:
        return None
    cleaned = val.strip().replace(" ", "")
    # Reject ranges like "10Ω~100Ω"
    if "~" in cleaned or "/" in cleaned:
        return None
    m = RES_ATTR_RE.match(cleaned)
    if not m:
        return None
    num, prefix = float(m.group(1)), m.group(2)
    if prefix == "M":
        scale = 1e6
    elif prefix == "m":
        scale = 1e-3
    elif prefix in ("k", "K"):
        scale = 1e3
    elif prefix in ("u", "µ", "μ"):
        scale = 1e-6
    else:
        scale = 1.0
    return num * scale


def parse_res_from_desc(desc: str | None) -> float | None:
    if not desc:
        return None
    m = RES_DESC_RE.search(desc)
    if not m:
        return None
    prefix = m.group(2)
    scale = 1e6 if prefix == "M" else 1e-3 if prefix == "m" else 1e3 if prefix in ("k", "K") else 1e-6 if prefix in ("u", "µ", "μ") else 1.0
    return float(m.group(1)) * scale


def parse_voltage_v(val: str | None) -> float | None:
    if not val:
        return None
    cleaned = val.strip().replace("Vdc", "V").replace("VDC", "V")
    if "~" in cleaned:
        return None
    m = VOLT_RE.match(cleaned)
    if not m:
        return None
    num, prefix = float(m.group(1)), m.group(2)
    scale = 1e-3 if prefix == "m" else 1e-6 if prefix in ("u", "µ", "μ") else 1e3 if prefix in ("k", "K") else 1.0
    return num * scale


def parse_voltage_from_desc(desc: str | None) -> float | None:
    if not desc:
        return None
    m = VOLT_DESC_RE.search(desc)
    if not m:
        return None
    prefix = m.group(2)
    scale = 1e-3 if prefix == "m" else 1e3 if prefix in ("k", "K") else 1.0
    return float(m.group(1)) * scale


def parse_tolerance_pct(val: str | None) -> tuple[float | None, str]:
    """Returns (tolerance_pct, kind) where kind is 'pct', 'abs_cap', or 'none'."""
    if not val or val.strip() in ("-", "", "N/A"):
        return None, "none"
    m = TOL_RE.search(val)
    if m:
        return float(m.group(1)), "pct"
    if TOL_ABS_CAP_RE.search(val):
        return None, "abs_cap"
    return None, "none"


def parse_dielectric(val: str | None, desc: str | None = None) -> str | None:
    if val:
        key = val.strip().upper()
        if key in DIEL_NORM:
            return DIEL_NORM[key]
        m = DIEL_DESC_RE.search(val)
        if m:
            return DIEL_NORM[m.group(1).upper()]
    if desc:
        m = DIEL_DESC_RE.search(desc)
        if m:
            return DIEL_NORM[m.group(1).upper()]
    return None


def parse_power_w(val: str | None) -> float | None:
    if not val:
        return None
    cleaned = val.strip()
    # Handle fractional watt ratings like "1/16W", "1/10W", "1/4W"
    fm = re.match(r"^(\d+)\s*/\s*(\d+)\s*W$", cleaned, re.IGNORECASE)
    if fm:
        num, den = float(fm.group(1)), float(fm.group(2))
        return num / den if den else None
    m = POWER_RE.match(cleaned)
    if not m:
        return None
    num, prefix = float(m.group(1)), m.group(2)
    scale = 1e-3 if prefix == "m" else 1e-6 if prefix in ("u", "µ", "μ") else 1e3 if prefix in ("k", "K") else 1.0
    return num * scale


def parse_current_a(val: str | None) -> float | None:
    if not val:
        return None
    m = CURR_RE.match(val.strip())
    if not m:
        return None
    num, prefix = float(m.group(1)), m.group(2)
    scale = 1e-3 if prefix == "m" else 1e-6 if prefix in ("u", "µ", "μ") else 1.0
    return num * scale


def parse_rdson(val: str | None) -> tuple[float | None, float | None]:
    if not val:
        return None, None
    m = RDSON_RE.search(val.replace(" ", ""))
    if not m:
        return None, None
    num, prefix, vgs = float(m.group(1)), m.group(2), m.group(3)
    scale = 1e-3 if prefix == "m" else 1e-6 if prefix in ("u", "µ", "μ") else 1e3 if prefix in ("k", "K") else 1.0
    return num * scale, float(vgs) if vgs else None


def parse_vgsth(val: str | None) -> float | None:
    if not val:
        return None
    m = VGSTH_RE.search(val.replace(" ", ""))
    if not m:
        return None
    # Use upper bound if range (e.g. "1V~2.5V") to be conservative for logic-level checks
    if m.group(3):
        num = float(m.group(3))
        unit = m.group(4)
    else:
        num = float(m.group(1))
        unit = m.group(2)
    return num * 1e-3 if unit.lower() == "mv" else num


def parse_polarity(val: str | None) -> str | None:
    if not val:
        return None
    v = val.strip().lower()
    if "n-ch" in v and "p-ch" in v:
        return "NP"
    if "n-ch" in v or v == "n":
        return "N"
    if "p-ch" in v or v == "p":
        return "P"
    return None


def parse_price_breaks(raw: str | None) -> tuple[list[dict[str, Any]], str]:
    """Parse JLCPCB compact price string '1-999:0.0041,1000-:0.0017'."""
    if not raw or not raw.strip() or raw.strip() == "[]":
        return [], "empty"
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    breaks: list[dict[str, Any]] = []
    for p in parts:
        m = PRICE_BREAK_RE.match(p)
        if not m:
            return [], f"unmatched:{p[:40]}"
        breaks.append(
            {
                "qty": int(m.group(1)),
                "max_qty": int(m.group(2)) if m.group(2) else None,
                "unit_price": m.group(3),
                "currency": "USD",
            }
        )
    return breaks, "ok"


def canonical_pcba_tier(library_type: str, basic: int, preferred: int) -> str:
    if basic == 1 or library_type == "base":
        return "basic"
    if preferred == 1:
        return "preferred"
    if library_type == "expand":
        return "extended"
    return "none"


def norm_pkg(pkg: str | None) -> str:
    if not pkg:
        return ""
    s = pkg.strip()
    m = PKG_NORM_RE.match(s)
    if m:
        return m.group(1)
    return s


# ---------------------------------------------------------------------------
# Live metadata probe
# ---------------------------------------------------------------------------


def probe_live_metadata(work_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {"checked_at_utc": dt.datetime.now(dt.UTC).isoformat()}
    with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "epf-spike-s3"}) as client:
        repos: dict[str, Any] = {}
        for slug in [
            "CDFER/jlcpcb-parts-database",
            "yaqwsx/jlcparts",
            "tscircuit/jlcsearch",
        ]:
            entry: dict[str, Any] = {}
            r = client.get(f"https://api.github.com/repos/{slug}")
            if r.status_code == 200:
                d = r.json()
                entry.update(
                    {
                        "license": (d.get("license") or {}).get("spdx_id"),
                        "pushed_at": d.get("pushed_at"),
                        "default_branch": d.get("default_branch"),
                        "stars": d.get("stargazers_count"),
                        "description": d.get("description"),
                    }
                )
            else:
                entry["error"] = f"HTTP {r.status_code}"
            rel = client.get(f"https://api.github.com/repos/{slug}/releases?per_page=1")
            entry["release_count"] = len(rel.json()) if rel.status_code == 200 else None
            repos[slug] = entry
        results["github_repos"] = repos

        # CDFER live endpoints (HEAD/Range with identity to get exact uncompressed bytes)
        cdfer_assets: dict[str, Any] = {}
        for name, url in [("sqlite3", CDFER_SQLITE_URL), ("basic_preferred_csv", CDFER_CSV_URL)]:
            info: dict[str, Any] = {"url": url}
            try:
                r = client.get(url, headers={"Range": "bytes=0-15", "Accept-Encoding": "identity"})
                cr = r.headers.get("content-range", "")
                total_bytes = int(cr.split("/")[-1]) if "/" in cr else int(r.headers.get("content-length") or 0)
                info.update(
                    {
                        "status": r.status_code,
                        "uncompressed_bytes": total_bytes,
                        "last_modified": r.headers.get("last-modified"),
                        "etag": r.headers.get("etag"),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                info["error"] = str(exc)
            cdfer_assets[name] = info
        results["cdfer_assets"] = cdfer_assets

        # jlcparts multi-volume zip metadata
        jlc_vols: list[dict[str, Any]] = []
        jlc_total = 0
        for i in range(1, 25):
            u = f"{JLCPARTS_DATA_BASE}/cache.z{i:02d}"
            r = client.head(u, headers={"Accept-Encoding": "identity"})
            if r.status_code == 404:
                break
            cl = int(r.headers.get("content-length") or 0)
            jlc_vols.append({"name": f"cache.z{i:02d}", "bytes": cl, "last_modified": r.headers.get("last-modified")})
            jlc_total += cl
        rz = client.head(f"{JLCPARTS_DATA_BASE}/cache.zip", headers={"Accept-Encoding": "identity"})
        zcl = int(rz.headers.get("content-length") or 0)
        jlc_vols.append({"name": "cache.zip", "bytes": zcl, "last_modified": rz.headers.get("last-modified")})
        jlc_total += zcl
        results["jlcparts_archive"] = {
            "base_url": JLCPARTS_DATA_BASE,
            "volume_count": len(jlc_vols),
            "total_compressed_bytes": jlc_total,
            "last_modified": rz.headers.get("last-modified"),
        }

        # jlcsearch API live spot-check (shows unit/query quirks)
        jlcsearch_checks: dict[str, Any] = {}
        for label, url in [
            ("res_10k_str", "https://jlcsearch.tscircuit.com/resistors/list.json?package=0402&resistance=10k"),
            ("res_10000_num", "https://jlcsearch.tscircuit.com/resistors/list.json?package=0402&resistance=10000"),
            ("cap_10uF_str", "https://jlcsearch.tscircuit.com/capacitors/list.json?package=0402&capacitance=10uF"),
            ("cap_1e-5_num", "https://jlcsearch.tscircuit.com/capacitors/list.json?package=0402&capacitance=0.00001"),
        ]:
            t0 = time.perf_counter()
            try:
                r = client.get(url)
                dt_ms = (time.perf_counter() - t0) * 1000
                data = r.json()
                key = "resistors" if "resistors" in data else "capacitors"
                rows = data.get(key, [])
                sample_summary = None
                if rows:
                    s = rows[0]
                    sample_summary = {
                        k: s.get(k)
                        for k in (
                            "lcsc",
                            "mfr",
                            "package",
                            "resistance",
                            "power_watts",
                            "capacitance_farads",
                            "voltage_rating",
                            "tolerance_fraction",
                            "is_basic",
                            "is_preferred",
                            "price1",
                        )
                        if k in s
                    }
                jlcsearch_checks[label] = {
                    "url": url,
                    "status": r.status_code,
                    "latency_ms": round(dt_ms, 1),
                    "cache_control": r.headers.get("cache-control"),
                    "x_cache": r.headers.get("x-cache"),
                    "result_count": len(rows),
                    "sample_first": sample_summary,
                }
            except Exception as exc:  # noqa: BLE001
                jlcsearch_checks[label] = {"url": url, "error": str(exc)}
        results["jlcsearch_checks"] = jlcsearch_checks

    return results


def ensure_downloads(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = work_dir / "jlcpcb-components.sqlite3"
    csv_path = work_dir / "jlcpcb-components-basic-preferred.csv"
    stats: dict[str, Any] = {}

    def _download(url: str, dest: Path) -> dict[str, Any]:
        t0 = time.perf_counter()
        wire_bytes = 0
        with httpx.Client(timeout=180.0, follow_redirects=True, headers={"User-Agent": "epf-spike-s3"}) as client:
            with client.stream("GET", url, headers={"Accept-Encoding": "gzip"}) as r:
                r.raise_for_status()
                cl = r.headers.get("content-length")
                enc = r.headers.get("content-encoding")
                lm = r.headers.get("last-modified")
                with dest.open("wb") as f:
                    for chunk in r.iter_bytes(chunk_size=1 << 16):
                        f.write(chunk)
                        wire_bytes += len(chunk)
                stream_raw = r.num_bytes_downloaded
        elapsed = time.perf_counter() - t0
        return {
            "url": url,
            "content_encoding": enc,
            "content_length_header": int(cl) if cl else None,
            "wire_bytes_downloaded": stream_raw,
            "uncompressed_bytes": dest.stat().st_size,
            "last_modified": lm,
            "wall_seconds": round(elapsed, 2),
        }

    if not csv_path.exists():
        stats["csv"] = _download(CDFER_CSV_URL, csv_path)
    else:
        hdr_path = work_dir / "csv.headers"
        wire = None
        lm = None
        if hdr_path.exists():
            txt = hdr_path.read_text(errors="replace")
            m = re.search(r"^content-length:\s*(\d+)", txt, re.IGNORECASE | re.MULTILINE)
            wire = int(m.group(1)) if m else None
            m2 = re.search(r"^last-modified:\s*(.+)", txt, re.IGNORECASE | re.MULTILINE)
            lm = m2.group(1).strip() if m2 else None
        stats["csv"] = {
            "url": CDFER_CSV_URL,
            "reused_cached": True,
            "wire_bytes_downloaded": wire,
            "uncompressed_bytes": csv_path.stat().st_size,
            "last_modified": lm,
        }

    if not sqlite_path.exists():
        stats["sqlite"] = _download(CDFER_SQLITE_URL, sqlite_path)
    else:
        hdr_path = work_dir / "sqlite.headers"
        wire = None
        lm = None
        if hdr_path.exists():
            txt = hdr_path.read_text(errors="replace")
            m = re.search(r"^content-length:\s*(\d+)", txt, re.IGNORECASE | re.MULTILINE)
            wire = int(m.group(1)) if m else None
            m2 = re.search(r"^last-modified:\s*(.+)", txt, re.IGNORECASE | re.MULTILINE)
            lm = m2.group(1).strip() if m2 else None
        stats["sqlite"] = {
            "url": CDFER_SQLITE_URL,
            "reused_cached": True,
            "wire_bytes_downloaded": wire,
            "uncompressed_bytes": sqlite_path.stat().st_size,
            "last_modified": lm,
        }

    return stats


# ---------------------------------------------------------------------------
# Schema, counts, mapping & parse-rate analysis
# ---------------------------------------------------------------------------


def inspect_schema_and_counts(conn: sqlite3.Connection, csv_path: Path) -> dict[str, Any]:
    cur = conn.cursor()
    objects = [
        {"type": r[0], "name": r[1], "tbl_name": r[2], "sql": r[3]}
        for r in cur.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
    ]
    tables_info: dict[str, Any] = {}
    for tbl in ["jlc_components", "lcsc_components", "meta"]:
        tables_info[tbl] = [
            {"cid": r[0], "name": r[1], "type": r[2], "notnull": r[3], "dflt_value": r[4], "pk": r[5]}
            for r in cur.execute(f"PRAGMA table_info({tbl})")
        ]

    indexes = [
        r[0]
        for r in cur.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name")
    ]
    meta = {r[0]: r[1] for r in cur.execute("SELECT key, value FROM meta")}

    total = cur.execute("SELECT COUNT(*) FROM jlc_components").fetchone()[0]
    present_1 = cur.execute("SELECT COUNT(*) FROM jlc_components WHERE present = 1").fetchone()[0]
    stock_ge_5 = cur.execute("SELECT COUNT(*) FROM jlc_components WHERE stock >= 5").fetchone()[0]
    stock_ge_100 = cur.execute("SELECT COUNT(*) FROM jlc_components WHERE stock >= 100").fetchone()[0]
    stock_ge_1000 = cur.execute("SELECT COUNT(*) FROM jlc_components WHERE stock >= 1000").fetchone()[0]
    lcsc_table_rows = cur.execute("SELECT COUNT(*) FROM lcsc_components").fetchone()[0]
    lcsc_join_rows = cur.execute(
        "SELECT COUNT(*) FROM jlc_components j JOIN lcsc_components l ON j.lcsc = l.lcsc"
    ).fetchone()[0]

    # Verify whether CDFER's FTS5 table actually has indexed tokens!
    fts_test_hits: dict[str, Any] = {}
    for q in ["10uF", "0402", "LM393"]:
        try:
            n = cur.execute(
                "SELECT COUNT(*) FROM jlc_components_fts WHERE jlc_components_fts MATCH ?", (q,)
            ).fetchone()[0]
            fts_test_hits[q] = n
        except Exception as exc:  # noqa: BLE001
            fts_test_hits[q] = f"ERR: {exc}"

    tier_rows = [
        {"library_type": r[0], "preferred": r[1], "basic": r[2], "count": r[3]}
        for r in cur.execute(
            "SELECT library_type, preferred, basic, COUNT(*) FROM jlc_components "
            "GROUP BY library_type, preferred, basic ORDER BY COUNT(*) DESC"
        )
    ]

    # Freshness timestamps
    fa_min, fa_max, los_min, los_max = cur.execute(
        "SELECT MIN(fetched_at), MAX(fetched_at), MIN(last_on_stock), MAX(last_on_stock) FROM jlc_components"
    ).fetchone()

    def _iso(ts: int | None) -> str | None:
        return dt.datetime.fromtimestamp(ts, tz=dt.UTC).isoformat() if ts else None

    # CSV comparison
    csv_rows = 0
    csv_basic = 0
    csv_pref = 0
    csv_0201 = 0
    csv_lcsc_set: set[int] = set()
    with csv_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        csv_cols = reader.fieldnames or []
        for row in reader:
            csv_rows += 1
            if row.get("basic") == "1" or row.get("library_type") == "base":
                csv_basic += 1
            elif row.get("preferred") == "1":
                csv_pref += 1
            if (row.get("package") or "").strip() == "0201":
                csv_0201 += 1
            if row.get("lcsc"):
                csv_lcsc_set.add(int(row["lcsc"]))

    db_bp_set = {
        r[0] for r in cur.execute("SELECT lcsc FROM jlc_components WHERE basic = 1 OR preferred = 1")
    }

    # Field completeness on jlc_components
    completeness: dict[str, int] = {}
    checks = {
        "category_nonempty": "category != ''",
        "subcategory_nonempty": "subcategory != ''",
        "mfr_nonempty": "mfr != ''",
        "manufacturer_nonempty": "manufacturer != ''",
        "package_nonempty": "package != ''",
        "description_nonempty": "description != ''",
        "datasheet_nonempty": "datasheet != ''",
        "price_nonempty": "price != '' AND price != '[]'",
        "attributes_nonempty": "attributes != '' AND attributes != '{}'",
        "attrition_nonempty": "attrition != '' AND attrition != '{}'",
        "rohs_eq_1": "rohs = 1",
        "assembly_process_nonempty": "assembly_process IS NOT NULL AND assembly_process != ''",
        "eccn_nonempty": "eccn != ''",
    }
    for k, expr in checks.items():
        completeness[k] = cur.execute(f"SELECT COUNT(*) FROM jlc_components WHERE {expr}").fetchone()[0]

    # Top categories
    top_cats = [
        {"category": r[0], "count": r[1]}
        for r in cur.execute(
            "SELECT category, COUNT(*) FROM jlc_components GROUP BY category ORDER BY COUNT(*) DESC LIMIT 15"
        )
    ]

    # Assembly process breakdown
    asm_procs = [
        {"assembly_process": r[0], "count": r[1]}
        for r in cur.execute(
            "SELECT assembly_process, COUNT(*) FROM jlc_components GROUP BY assembly_process ORDER BY COUNT(*) DESC"
        )
    ]

    return {
        "objects": objects,
        "table_info": tables_info,
        "explicit_indexes": indexes,
        "meta": meta,
        "counts": {
            "total": total,
            "present_1": present_1,
            "stock_ge_5": stock_ge_5,
            "stock_ge_100": stock_ge_100,
            "stock_ge_1000": stock_ge_1000,
            "lcsc_components_rows": lcsc_table_rows,
            "lcsc_join_overlap": lcsc_join_rows,
            "lcsc_join_pct": round(100.0 * lcsc_join_rows / total, 2) if total else 0.0,
        },
        "fts5_actual_match_hits": fts_test_hits,
        "tier_breakdown": tier_rows,
        "freshness": {
            "fetched_at_min": _iso(fa_min),
            "fetched_at_max": _iso(fa_max),
            "last_on_stock_min": _iso(los_min),
            "last_on_stock_max": _iso(los_max),
        },
        "csv_summary": {
            "columns": csv_cols,
            "row_count": csv_rows,
            "basic_count": csv_basic,
            "preferred_count": csv_pref,
            "pkg_0201_count": csv_0201,
            "in_csv_not_db_bp": len(csv_lcsc_set - db_bp_set),
            "in_db_bp_not_csv": len(db_bp_set - csv_lcsc_set),
        },
        "field_completeness": {
            k: {"count": v, "pct": round(100.0 * v / total, 2) if total else 0.0}
            for k, v in completeness.items()
        },
        "top_categories": top_cats,
        "assembly_processes": asm_procs,
    }


def analyze_attribute_parsing(conn: sqlite3.Connection) -> dict[str, Any]:
    cur = conn.cursor()

    # 1) Global price_breaks + attrition parse check on 10,000 stratified/spread rows
    price_ok = 0
    price_empty = 0
    price_err = Counter()
    attrition_ok = 0
    attrition_keys = Counter()
    attrition_missing = 0
    mfr_count = 0
    total_checked = 0
    for (price_raw, attr_raw, mfr_name) in cur.execute(
        "SELECT price, attrition, manufacturer FROM jlc_components WHERE (lcsc % 61) = 0 LIMIT 10000"
    ):
        total_checked += 1
        breaks, status = parse_price_breaks(price_raw)
        if status == "ok":
            price_ok += 1
        elif status == "empty":
            price_empty += 1
        else:
            price_err[status] += 1
        try:
            aobj = json.loads(attr_raw) if attr_raw else {}
            if isinstance(aobj, dict) and aobj:
                attrition_ok += 1
                for k in aobj:
                    attrition_keys[k] += 1
            else:
                attrition_missing += 1
        except ValueError:
            attrition_missing += 1
        if mfr_name and mfr_name.strip():
            mfr_count += 1

    # 2) MLCC sample: 1,000 rows ordered deterministically (hash-like spread via lcsc % 19)
    mlcc_rows = cur.execute(
        "SELECT lcsc, mfr, package, description, attributes, basic, preferred, library_type, stock "
        "FROM jlc_components "
        "WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' "
        "ORDER BY (lcsc * 2654435761) % 4294967296 LIMIT 1000"
    ).fetchall()
    mlcc_stats: Counter[str] = Counter()
    mlcc_attr_keys: Counter[str] = Counter()
    mlcc_tol_kinds: Counter[str] = Counter()
    mlcc_examples_missing: dict[str, list[str]] = {"cap": [], "volt": [], "diel": [], "tol": []}
    for lcsc, mfr, pkg, desc, attrs_raw, basic, pref, lib, stock in mlcc_rows:
        try:
            attrs = json.loads(attrs_raw) if attrs_raw else {}
        except ValueError:
            attrs = {}
            mlcc_stats["bad_json"] += 1
        if not attrs:
            mlcc_stats["empty_attrs"] += 1
        for k in attrs:
            mlcc_attr_keys[k] += 1
        cap_a = parse_cap_f(attrs.get("Capacitance"))
        cap_d = parse_cap_from_desc(desc)
        if cap_a is not None:
            mlcc_stats["cap_from_attr"] += 1
        if cap_a is not None or cap_d is not None:
            mlcc_stats["cap_combined"] += 1
        elif len(mlcc_examples_missing["cap"]) < 3:
            mlcc_examples_missing["cap"].append(f"C{lcsc}: attr={attrs.get('Capacitance')!r} desc={desc[:70]!r}")

        volt_a = parse_voltage_v(attrs.get("Voltage Rating"))
        volt_d = parse_voltage_from_desc(desc)
        if volt_a is not None:
            mlcc_stats["volt_from_attr"] += 1
        if volt_a is not None or volt_d is not None:
            mlcc_stats["volt_combined"] += 1
        elif len(mlcc_examples_missing["volt"]) < 3:
            mlcc_examples_missing["volt"].append(f"C{lcsc}: attr={attrs.get('Voltage Rating')!r} desc={desc[:70]!r}")

        diel_a = parse_dielectric(attrs.get("Temperature Coefficient"))
        diel_c = parse_dielectric(attrs.get("Temperature Coefficient"), desc)
        if diel_a is not None:
            mlcc_stats["diel_from_attr"] += 1
        if diel_c is not None:
            mlcc_stats["diel_combined"] += 1
        elif len(mlcc_examples_missing["diel"]) < 3:
            mlcc_examples_missing["diel"].append(f"C{lcsc}: attr={attrs.get('Temperature Coefficient')!r} desc={desc[:70]!r}")

        tol_pct, tol_kind = parse_tolerance_pct(attrs.get("Tolerance"))
        mlcc_tol_kinds[tol_kind] += 1
        if tol_pct is not None:
            mlcc_stats["tol_pct_from_attr"] += 1
        elif tol_kind == "none":
            tol_pct2, tol_kind2 = parse_tolerance_pct(desc)
            if tol_pct2 is not None:
                mlcc_stats["tol_pct_from_desc_fallback"] += 1
            elif len(mlcc_examples_missing["tol"]) < 3:
                mlcc_examples_missing["tol"].append(f"C{lcsc}: attr={attrs.get('Tolerance')!r} desc={desc[:70]!r}")
        if norm_pkg(pkg):
            mlcc_stats["pkg_present"] += 1

    # 3) Resistor sample: 1,000 rows
    res_rows = cur.execute(
        "SELECT lcsc, mfr, package, description, attributes, basic, preferred, library_type, stock "
        "FROM jlc_components "
        "WHERE subcategory = 'Chip Resistor - Surface Mount' "
        "ORDER BY (lcsc * 2654435761) % 4294967296 LIMIT 1000"
    ).fetchall()
    res_stats: Counter[str] = Counter()
    res_attr_keys: Counter[str] = Counter()
    res_examples_missing: dict[str, list[str]] = {"res": [], "tol": [], "power": [], "tcr": []}
    for lcsc, mfr, pkg, desc, attrs_raw, basic, pref, lib, stock in res_rows:
        try:
            attrs = json.loads(attrs_raw) if attrs_raw else {}
        except ValueError:
            attrs = {}
            res_stats["bad_json"] += 1
        if not attrs:
            res_stats["empty_attrs"] += 1
        for k in attrs:
            res_attr_keys[k] += 1
        r_a = parse_res_ohm(attrs.get("Resistance"))
        r_d = parse_res_from_desc(desc)
        if r_a is not None:
            res_stats["res_from_attr"] += 1
        if r_a is not None or r_d is not None:
            res_stats["res_combined"] += 1
        elif len(res_examples_missing["res"]) < 3:
            res_examples_missing["res"].append(f"C{lcsc}: attr={attrs.get('Resistance')!r} desc={desc[:70]!r}")

        tol_pct, _ = parse_tolerance_pct(attrs.get("Tolerance"))
        if tol_pct is not None:
            res_stats["tol_from_attr"] += 1
        elif parse_tolerance_pct(desc)[0] is not None:
            res_stats["tol_combined_extra"] += 1
        elif len(res_examples_missing["tol"]) < 3:
            res_examples_missing["tol"].append(f"C{lcsc}: attr={attrs.get('Tolerance')!r} desc={desc[:70]!r}")

        p_a = parse_power_w(attrs.get("Power(Watts)"))
        if p_a is not None:
            res_stats["power_from_attr"] += 1
        elif len(res_examples_missing["power"]) < 3:
            res_examples_missing["power"].append(f"C{lcsc}: attr={attrs.get('Power(Watts)')!r} desc={desc[:70]!r}")

        v_a = parse_voltage_v(attrs.get("Voltage-Supply(Max)"))
        if v_a is not None:
            res_stats["volt_max_from_attr"] += 1

        if TCR_RE.search(attrs.get("Temperature Coefficient") or ""):
            res_stats["tcr_from_attr"] += 1
        elif len(res_examples_missing["tcr"]) < 3:
            res_examples_missing["tcr"].append(f"C{lcsc}: attr={attrs.get('Temperature Coefficient')!r}")

        if norm_pkg(pkg):
            res_stats["pkg_present"] += 1

    # 4) MOSFET sample: 500 rows
    mos_rows = cur.execute(
        "SELECT lcsc, mfr, package, description, attributes, basic, preferred, library_type, stock "
        "FROM jlc_components "
        "WHERE subcategory = 'MOSFETs' "
        "ORDER BY (lcsc * 2654435761) % 4294967296 LIMIT 500"
    ).fetchall()
    mos_stats: Counter[str] = Counter()
    mos_attr_keys: Counter[str] = Counter()
    for lcsc, mfr, pkg, desc, attrs_raw, basic, pref, lib, stock in mos_rows:
        try:
            attrs = json.loads(attrs_raw) if attrs_raw else {}
        except ValueError:
            attrs = {}
            mos_stats["bad_json"] += 1
        for k in attrs:
            mos_attr_keys[k] += 1
        if parse_polarity(attrs.get("Type")) or parse_polarity(attrs.get("Number")):
            mos_stats["polarity_from_attr"] += 1
        if parse_voltage_v(attrs.get("Drain to Source Voltage")):
            mos_stats["vds_from_attr"] += 1
        if parse_current_a(attrs.get("Current - Continuous Drain(Id)")):
            mos_stats["id_from_attr"] += 1
        rds, vgs = parse_rdson(attrs.get("RDS(on)"))
        if rds is not None:
            mos_stats["rdson_from_attr"] += 1
        if vgs is not None:
            mos_stats["rdson_vgs_cond_from_attr"] += 1
        if parse_vgsth(attrs.get("Gate Threshold Voltage (Vgs(th))")) is not None:
            mos_stats["vgsth_from_attr"] += 1

    def _pct_map(counter: Counter[str], denom: int) -> dict[str, Any]:
        return {k: {"count": v, "pct": round(100.0 * v / denom, 2)} for k, v in sorted(counter.items())}

    return {
        "offer_fields_sample_10k": {
            "rows_checked": total_checked,
            "price_ok": price_ok,
            "price_ok_pct": round(100.0 * price_ok / total_checked, 2),
            "price_empty": price_empty,
            "price_errors_sample": dict(price_err.most_common(5)),
            "attrition_ok": attrition_ok,
            "attrition_ok_pct": round(100.0 * attrition_ok / total_checked, 2),
            "attrition_missing": attrition_missing,
            "attrition_keys": dict(attrition_keys.most_common(10)),
            "manufacturer_nonempty_pct": round(100.0 * mfr_count / total_checked, 2),
        },
        "mlcc_sample_1000": {
            "n": len(mlcc_rows),
            "stats": _pct_map(mlcc_stats, len(mlcc_rows)),
            "tolerance_kinds": dict(mlcc_tol_kinds),
            "top_attr_keys": dict(mlcc_attr_keys.most_common(12)),
            "missing_examples": mlcc_examples_missing,
        },
        "resistor_sample_1000": {
            "n": len(res_rows),
            "stats": _pct_map(res_stats, len(res_rows)),
            "top_attr_keys": dict(res_attr_keys.most_common(12)),
            "missing_examples": res_examples_missing,
        },
        "mosfet_sample_500": {
            "n": len(mos_rows),
            "stats": _pct_map(mos_stats, len(mos_rows)),
            "top_attr_keys": dict(mos_attr_keys.most_common(15)),
        },
    }


# ---------------------------------------------------------------------------
# Prototype SI-materialized catalog build & latency benchmarks
# ---------------------------------------------------------------------------


def build_prototype_indexed_db(raw_path: Path, proto_path: Path) -> dict[str, Any]:
    """Build a compact epf-shaped offline catalog DB with materialized SI columns + indexes."""
    if proto_path.exists():
        proto_path.unlink()

    t0 = time.perf_counter()
    src = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True)
    dst = sqlite3.connect(proto_path)
    dst.execute("PRAGMA journal_mode = OFF")
    dst.execute("PRAGMA synchronous = OFF")
    dst.execute("PRAGMA temp_store = MEMORY")
    dst.execute("PRAGMA page_size = 4096")

    dst.execute(
        """
        CREATE TABLE parts (
            lcsc INTEGER PRIMARY KEY,
            mpn TEXT NOT NULL,
            manufacturer TEXT NOT NULL,
            category TEXT NOT NULL,
            subcategory TEXT NOT NULL,
            package_norm TEXT NOT NULL,
            pcba_tier TEXT NOT NULL,
            stock_qty INTEGER NOT NULL,
            unit_price_qty1 REAL,
            price_breaks TEXT NOT NULL,
            moq INTEGER,
            min_patch_qty INTEGER,
            attrition_qty INTEGER,
            rohs INTEGER,
            assembly_process TEXT,
            datasheet_url TEXT NOT NULL,
            description TEXT NOT NULL,
            -- Materialized typed SI columns for fast <50 ms passive/discrete screening
            capacitance_f REAL,
            resistance_ohm REAL,
            voltage_rated_v REAL,
            tolerance_pct REAL,
            dielectric TEXT,
            power_w REAL,
            polarity TEXT,
            vds_max_v REAL,
            vgsth_max_v REAL,
            rdson_ohm REAL,
            rdson_vgs_v REAL,
            id_cont_a REAL
        )
        """
    )

    batch: list[tuple[Any, ...]] = []
    t_etl = time.perf_counter()
    row_count = 0
    for row in src.execute(
        "SELECT lcsc, mfr, manufacturer, category, subcategory, package, library_type, "
        "basic, preferred, stock, price, attrition, rohs, assembly_process, datasheet, "
        "description, attributes FROM jlc_components WHERE stock >= 5"
    ):
        (
            lcsc, mfr, mfg, cat, subcat, pkg, lib, basic, pref, stock,
            price_raw, attr_raw, rohs, asm_proc, ds, desc, attrs_raw,
        ) = row
        tier = canonical_pcba_tier(lib, basic, pref)
        pkg_n = norm_pkg(pkg)
        breaks, bstatus = parse_price_breaks(price_raw)
        price1 = float(breaks[0]["unit_price"]) if bstatus == "ok" and breaks else None
        moq = min_patch = loss = None
        if attr_raw:
            try:
                ao = json.loads(attr_raw)
                moq = ao.get("minPurchaseNum")
                min_patch = ao.get("leastPatchNumber")
                loss = ao.get("lossNumber")
            except ValueError:
                pass

        cap_f = res_ohm = volt_v = tol_pct = power_w = vds_v = vgsth_v = rdson = rdson_vgs = id_a = None
        diel = polarity = None

        sub_l = subcat.lower()
        is_mlcc = "multilayer ceramic" in sub_l
        is_res = "chip resistor" in sub_l or "current sense" in sub_l
        is_mos = "mosfet" in sub_l

        if is_mlcc or is_res or is_mos:
            try:
                attrs = json.loads(attrs_raw) if attrs_raw else {}
            except ValueError:
                attrs = {}
            if is_mlcc:
                cap_f = parse_cap_f(attrs.get("Capacitance")) or parse_cap_from_desc(desc)
                volt_v = parse_voltage_v(attrs.get("Voltage Rating")) or parse_voltage_from_desc(desc)
                diel = parse_dielectric(attrs.get("Temperature Coefficient"), desc)
                tol_pct, _ = parse_tolerance_pct(attrs.get("Tolerance"))
            elif is_res:
                res_ohm = parse_res_ohm(attrs.get("Resistance")) or parse_res_from_desc(desc)
                volt_v = parse_voltage_v(attrs.get("Voltage-Supply(Max)"))
                tol_pct, _ = parse_tolerance_pct(attrs.get("Tolerance"))
                power_w = parse_power_w(attrs.get("Power(Watts)"))
            elif is_mos:
                polarity = parse_polarity(attrs.get("Type")) or parse_polarity(attrs.get("Number"))
                vds_v = parse_voltage_v(attrs.get("Drain to Source Voltage"))
                vgsth_v = parse_vgsth(attrs.get("Gate Threshold Voltage (Vgs(th))"))
                rdson, rdson_vgs = parse_rdson(attrs.get("RDS(on)"))
                id_a = parse_current_a(attrs.get("Current - Continuous Drain(Id)"))

        batch.append(
            (
                lcsc, mfr, mfg, cat, subcat, pkg_n, tier, stock, price1, price_raw,
                moq, min_patch, loss, rohs, asm_proc, ds, desc,
                cap_f, res_ohm, volt_v, tol_pct, diel, power_w,
                polarity, vds_v, vgsth_v, rdson, rdson_vgs, id_a,
            )
        )
        row_count += 1
        if len(batch) >= 20000:
            dst.executemany(
                "INSERT INTO parts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                batch,
            )
            batch.clear()

    if batch:
        dst.executemany(
            "INSERT INTO parts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            batch,
        )
    dst.commit()
    etl_sec = time.perf_counter() - t_etl
    table_only_bytes = proto_path.stat().st_size

    t_idx = time.perf_counter()
    dst.executescript(
        """
        CREATE INDEX idx_parts_mlcc ON parts(package_norm, capacitance_f, pcba_tier, voltage_rated_v, dielectric, stock_qty)
            WHERE capacitance_f IS NOT NULL;
        CREATE INDEX idx_parts_res ON parts(package_norm, resistance_ohm, tolerance_pct, pcba_tier, stock_qty)
            WHERE resistance_ohm IS NOT NULL;
        CREATE INDEX idx_parts_mosfet ON parts(polarity, rdson_ohm, vgsth_max_v, vds_max_v, stock_qty)
            WHERE rdson_ohm IS NOT NULL;
        CREATE INDEX idx_parts_mpn ON parts(mpn);
        CREATE INDEX idx_parts_tier_stock ON parts(pcba_tier, stock_qty);
        ANALYZE;
        """
    )
    dst.commit()
    idx_sec = time.perf_counter() - t_idx
    total_sec = time.perf_counter() - t0
    final_bytes = proto_path.stat().st_size

    # Materialized SI row coverage
    mlcc_mat = dst.execute("SELECT COUNT(*) FROM parts WHERE capacitance_f IS NOT NULL").fetchone()[0]
    res_mat = dst.execute("SELECT COUNT(*) FROM parts WHERE resistance_ohm IS NOT NULL").fetchone()[0]
    mos_mat = dst.execute("SELECT COUNT(*) FROM parts WHERE rdson_ohm IS NOT NULL").fetchone()[0]

    src.close()
    dst.close()

    return {
        "rows_ingested": row_count,
        "etl_seconds": round(etl_sec, 2),
        "index_build_seconds": round(idx_sec, 2),
        "total_build_seconds": round(total_sec, 2),
        "table_only_bytes": table_only_bytes,
        "indexed_db_bytes": final_bytes,
        "added_index_bytes": final_bytes - table_only_bytes,
        "raw_db_bytes": raw_path.stat().st_size,
        "size_delta_vs_raw_bytes": final_bytes - raw_path.stat().st_size,
        "materialized_counts": {
            "mlcc_with_cap_f": mlcc_mat,
            "resistors_with_ohm": res_mat,
            "mosfets_with_rdson": mos_mat,
        },
    }


def _bench_query(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = (), runs: int = 20) -> dict[str, Any]:
    # Warmup (2 runs)
    for _ in range(2):
        rows = conn.execute(sql, params).fetchall()
    row_count = len(rows)
    times_ms: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        conn.execute(sql, params).fetchall()
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    times_sorted = sorted(times_ms)
    # Nearest-rank P95
    p95_idx = min(len(times_sorted) - 1, max(0, int(round(0.95 * len(times_sorted))) - 1))
    plan = [r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
    return {
        "runs": runs,
        "row_count": row_count,
        "min_ms": round(times_sorted[0], 3),
        "median_ms": round(statistics.median(times_sorted), 3),
        "p95_ms": round(times_sorted[p95_idx], 3),
        "max_ms": round(times_sorted[-1], 3),
        "query_plan": plan,
    }


def run_benchmarks(raw_path: Path, proto_path: Path) -> dict[str, Any]:
    raw_conn = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True)
    raw_conn.execute("PRAGMA mmap_size = 536870912")
    raw_conn.execute("PRAGMA cache_size = -65536")

    proto_conn = sqlite3.connect(f"file:{proto_path}?mode=ro", uri=True)
    proto_conn.execute("PRAGMA mmap_size = 536870912")
    proto_conn.execute("PRAGMA cache_size = -65536")

    results: dict[str, Any] = {"raw_cdfer_schema": {}, "prototype_si_indexed": {}}

    # (a) Raw CDFER schema queries (0 added indexes)
    raw_queries = {
        "mlcc_0402_10uf_bp_stock100": (
            "SELECT lcsc, mfr, manufacturer, package, stock, price, library_type, basic, preferred, description "
            "FROM jlc_components "
            "WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' "
            "AND package = '0402' "
            "AND (basic = 1 OR preferred = 1) "
            "AND stock >= 100 "
            "AND (description LIKE '%10uF%' OR json_extract(attributes, '$.Capacitance') = '10uF')",
            (),
        ),
        "mlcc_0402_10uf_any_tier_stock100": (
            "SELECT lcsc, mfr, manufacturer, package, stock, price, description "
            "FROM jlc_components "
            "WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' "
            "AND package = '0402' "
            "AND stock >= 100 "
            "AND (json_extract(attributes, '$.Capacitance') = '10uF')",
            (),
        ),
        "res_0402_10k_1pct_basic": (
            "SELECT lcsc, mfr, manufacturer, package, stock, price, description "
            "FROM jlc_components "
            "WHERE subcategory = 'Chip Resistor - Surface Mount' "
            "AND package = '0402' "
            "AND (basic = 1 OR library_type = 'base') "
            "AND stock >= 100 "
            "AND json_extract(attributes, '$.Resistance') = '10kΩ' "
            "AND json_extract(attributes, '$.Tolerance') = '±1%'",
            (),
        ),
        "mosfet_n_instock_scan": (
            "SELECT lcsc, mfr, manufacturer, package, stock, price, description "
            "FROM jlc_components "
            "WHERE subcategory = 'MOSFETs' "
            "AND stock >= 100 "
            "AND json_extract(attributes, '$.Type') = 'N-Channel' "
            "LIMIT 50",
            (),
        ),
    }
    for name, (sql, params) in raw_queries.items():
        results["raw_cdfer_schema"][name] = _bench_query(raw_conn, sql, params, runs=20)

    # (b) Prototype SI-materialized indexed queries
    proto_queries = {
        "mlcc_0402_10uf_ge10v_x5r_x7r_bp": (
            "SELECT lcsc, mpn, manufacturer, package_norm, pcba_tier, stock_qty, unit_price_qty1, "
            "voltage_rated_v, dielectric, tolerance_pct "
            "FROM parts "
            "WHERE package_norm = '0402' "
            "AND capacitance_f BETWEEN 9.99e-6 AND 10.01e-6 "
            "AND pcba_tier IN ('basic', 'preferred') "
            "AND voltage_rated_v >= 10.0 "
            "AND dielectric IN ('X5R', 'X7R') "
            "AND stock_qty >= 100 "
            "ORDER BY unit_price_qty1 ASC LIMIT 50",
            (),
        ),
        "mlcc_0402_10uf_ge10v_x5r_x7r_any": (
            "SELECT lcsc, mpn, manufacturer, package_norm, pcba_tier, stock_qty, unit_price_qty1, "
            "voltage_rated_v, dielectric, tolerance_pct "
            "FROM parts "
            "WHERE package_norm = '0402' "
            "AND capacitance_f BETWEEN 9.99e-6 AND 10.01e-6 "
            "AND voltage_rated_v >= 10.0 "
            "AND dielectric IN ('X5R', 'X7R') "
            "AND stock_qty >= 100 "
            "ORDER BY pcba_tier = 'basic' DESC, pcba_tier = 'preferred' DESC, unit_price_qty1 ASC LIMIT 50",
            (),
        ),
        "res_0402_10k_1pct_basic": (
            "SELECT lcsc, mpn, manufacturer, package_norm, pcba_tier, stock_qty, unit_price_qty1, "
            "power_w, tolerance_pct "
            "FROM parts "
            "WHERE package_norm = '0402' "
            "AND resistance_ohm BETWEEN 9999.0 AND 10001.0 "
            "AND tolerance_pct = 1.0 "
            "AND pcba_tier = 'basic' "
            "AND stock_qty >= 100 "
            "ORDER BY unit_price_qty1 ASC LIMIT 50",
            (),
        ),
        "mosfet_n_logic_low_rdson_instock": (
            "SELECT lcsc, mpn, manufacturer, package_norm, pcba_tier, stock_qty, unit_price_qty1, "
            "vds_max_v, vgsth_max_v, rdson_ohm, rdson_vgs_v, id_cont_a "
            "FROM parts "
            "WHERE polarity = 'N' "
            "AND rdson_ohm <= 0.050 "
            "AND vgsth_max_v <= 2.0 "
            "AND stock_qty >= 100 "
            "ORDER BY rdson_ohm ASC LIMIT 50",
            (),
        ),
        "mpn_exact_lookup": (
            "SELECT lcsc, mpn, manufacturer, package_norm, pcba_tier, stock_qty, unit_price_qty1 "
            "FROM parts WHERE mpn = ?",
            ("CL05A106MQ5NUNC",),
        ),
    }
    for name, (sql, params) in proto_queries.items():
        results["prototype_si_indexed"][name] = _bench_query(proto_conn, sql, params, runs=20)

    # Also test exact-index on raw table's PK vs unindexed secondary build
    results["prototype_si_indexed"]["mlcc_0402_10uf_ge10v_x5r_x7r_bp_sample_rows"] = [
        dict(
            zip(
                ["lcsc", "mpn", "manufacturer", "pkg", "tier", "stock", "price1", "v_rated", "diel", "tol_pct"],
                r,
            )
        )
        for r in proto_conn.execute(proto_queries["mlcc_0402_10uf_ge10v_x5r_x7r_bp"][0]).fetchall()[:5]
    ]

    raw_conn.close()
    proto_conn.close()
    return results


def export_fixtures(conn: sqlite3.Connection, summary: dict[str, Any]) -> dict[str, int]:
    """Write < 50 KB total sanitized schema + 10-row sample + benchmark summary."""
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    cur = conn.cursor()
    conn.row_factory = sqlite3.Row

    # Select 10 representative real rows covering Basic/Preferred/Extended MLCCs,
    # resistors, logic-level N-MOSFETs, and an IC/edge case.
    sample_queries = [
        ("mlcc_basic_0402", "SELECT * FROM jlc_components WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' AND package = '0402' AND basic = 1 AND stock >= 10000 ORDER BY lcsc LIMIT 1"),
        ("mlcc_0402_10uf", "SELECT * FROM jlc_components WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' AND package = '0402' AND description LIKE '%10uF%' AND stock >= 10000 ORDER BY basic DESC, preferred DESC, stock DESC LIMIT 2"),
        ("mlcc_preferred", "SELECT * FROM jlc_components WHERE subcategory = 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' AND preferred = 1 AND stock >= 1000 ORDER BY lcsc LIMIT 1"),
        ("res_basic_0402_10k", "SELECT * FROM jlc_components WHERE subcategory = 'Chip Resistor - Surface Mount' AND package = '0402' AND basic = 1 AND description LIKE '%10kΩ%' AND description LIKE '%±1%%' ORDER BY stock DESC LIMIT 1"),
        ("res_extended_current_sense", "SELECT * FROM jlc_components WHERE subcategory LIKE 'Current Sense Resistor%' AND stock >= 1000 ORDER BY lcsc LIMIT 1"),
        ("mosfet_n_basic_or_pref", "SELECT * FROM jlc_components WHERE subcategory = 'MOSFETs' AND (basic = 1 OR preferred = 1) AND description LIKE '%N-Channel%' ORDER BY stock DESC LIMIT 1"),
        ("mosfet_n_smd_ext", "SELECT * FROM jlc_components WHERE subcategory = 'MOSFETs' AND package LIKE '%SOT%' AND description LIKE '%N-Channel%' AND stock >= 5000 ORDER BY lcsc LIMIT 1"),
        ("ic_basic_comparator", "SELECT * FROM jlc_components WHERE category = 'Amplifiers/Comparators' AND basic = 1 ORDER BY stock DESC LIMIT 1"),
        ("edge_empty_desc_or_mfg", "SELECT * FROM jlc_components WHERE (description = '' OR manufacturer = '' OR category = '') AND stock >= 100 ORDER BY preferred DESC, lcsc LIMIT 1"),
    ]
    sample_rows: list[dict[str, Any]] = []
    seen_lcsc: set[int] = set()
    for role, sql in sample_queries:
        for r in conn.execute(sql).fetchall():
            d = dict(r)
            if d["lcsc"] in seen_lcsc:
                continue
            seen_lcsc.add(d["lcsc"])
            # Parse JSON string fields into nested JSON for readability in fixture
            for jkey in ("attributes", "attrition"):
                if isinstance(d.get(jkey), str) and d[jkey]:
                    try:
                        d[jkey] = json.loads(d[jkey])
                    except ValueError:
                        pass
            sample_rows.append({"fixture_role": role, "row": d})
            if len(sample_rows) >= 10:
                break
        if len(sample_rows) >= 10:
            break

    schema_doc = {
        "source_repo": "CDFER/jlcpcb-parts-database",
        "upstream_repo": "yaqwsx/jlcparts",
        "source_url": CDFER_SQLITE_URL,
        "meta": summary["schema"]["meta"],
        "downloads": summary["downloads"],
        "counts": summary["schema"]["counts"],
        "fts5_actual_match_hits": summary["schema"]["fts5_actual_match_hits"],
        "tier_breakdown": summary["schema"]["tier_breakdown"],
        "freshness": summary["schema"]["freshness"],
        "explicit_indexes": summary["schema"]["explicit_indexes"],
        "objects": summary["schema"]["objects"],
        "table_info": summary["schema"]["table_info"],
        "csv_summary": summary["schema"]["csv_summary"],
    }

    bench_doc = {
        "mirror_metadata": summary["live_metadata"],
        "field_completeness": summary["schema"]["field_completeness"],
        "top_categories": summary["schema"]["top_categories"],
        "assembly_processes": summary["schema"]["assembly_processes"],
        "parse_rates": summary["parse_rates"],
        "prototype_build": summary["prototype_build"],
        "benchmarks": summary["benchmarks"],
    }

    sample_doc = {
        "note": "Sanitized 10-row representative excerpt from CDFER/jlcpcb-parts-database (jlc_components).",
        "source_last_modified": summary["downloads"]["sqlite"].get("last_modified"),
        "row_count": len(sample_rows),
        "rows": sample_rows,
    }

    files = {
        "schema.json": schema_doc,
        "sample_10_rows.json": sample_doc,
        "benchmark_results.json": bench_doc,
    }
    sizes: dict[str, int] = {}
    for fname, obj in files.items():
        p = FIXTURE_DIR / fname
        data = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        p.write_text(data, encoding="utf-8")
        sizes[fname] = p.stat().st_size
    sizes["total_bytes"] = sum(sizes.values())
    return sizes


def main() -> None:
    ap = argparse.ArgumentParser(description="Spike S3 JLCPCB/LCSC SQLite mirror probe")
    ap.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    ap.add_argument("--skip-live-metadata", action="store_true")
    ap.add_argument("--cleanup", action="store_true", help="Remove work dir after exporting fixtures")
    args = ap.parse_args()

    work_dir: Path = args.work_dir
    work_dir.mkdir(parents=True, exist_ok=True)

    print("[1/5] Probing live mirror metadata...")
    live_meta = {} if args.skip_live_metadata else probe_live_metadata(work_dir)

    print("[2/5] Ensuring CDFER SQLite & CSV snapshots in", work_dir)
    downloads = ensure_downloads(work_dir)
    raw_path = work_dir / "jlcpcb-components.sqlite3"
    csv_path = work_dir / "jlcpcb-components-basic-preferred.csv"
    proto_path = work_dir / "epf-jlcpcb-proto.sqlite3"

    print("[3/5] Inspecting schema, counts, tiers, and attribute parse rates...")
    conn = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True)
    schema = inspect_schema_and_counts(conn, csv_path)
    parse_rates = analyze_attribute_parsing(conn)

    print("[4/5] Building prototype SI-materialized indexed DB & running 20-run benchmarks...")
    proto_build = build_prototype_indexed_db(raw_path, proto_path)
    benchmarks = run_benchmarks(raw_path, proto_path)

    summary = {
        "live_metadata": live_meta,
        "downloads": downloads,
        "schema": schema,
        "parse_rates": parse_rates,
        "prototype_build": proto_build,
        "benchmarks": benchmarks,
    }

    print("[5/5] Exporting sanitized fixtures to", FIXTURE_DIR)
    fixture_sizes = export_fixtures(conn, summary)
    conn.close()

    print("\n=== FIXTURE SIZES ===")
    print(json.dumps(fixture_sizes, indent=2))
    print("\n=== PROTOTYPE BUILD ===")
    print(json.dumps(proto_build, indent=2))
    print("\n=== BENCHMARKS (raw vs prototype SI indexed, ms over 20 warmed runs) ===")
    for grp, qs in benchmarks.items():
        print(f"  [{grp}]")
        for k, v in qs.items():
            if isinstance(v, dict) and "median_ms" in v:
                print(f"    {k:40s} rows={v['row_count']:>5}  min={v['min_ms']:>7.3f}  med={v['median_ms']:>7.3f}  p95={v['p95_ms']:>7.3f}  max={v['max_ms']:>7.3f} ms")

    if args.cleanup and work_dir.exists():
        shutil.rmtree(work_dir)
        print(f"\nCleaned up {work_dir}")


if __name__ == "__main__":
    main()
