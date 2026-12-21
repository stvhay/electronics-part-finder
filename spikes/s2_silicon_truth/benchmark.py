#!/usr/bin/env python3
"""Spike S2 benchmark: PDF quote verification & BSDL/IBIS/pinmux parser evaluation.

Usage:
    uv run --python 3.12 --with pymupdf --with pdfplumber --with ecdtools \
        python spikes/s2_silicon_truth/benchmark.py
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import ecdtools.ibis
import pdfplumber
import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "tests/fixtures/spikes/silicon_truth/manifest.json"
RAW_DIR = Path("/tmp/epf-spike-s2")
RESULTS_PATH = Path(__file__).resolve().parent / "results.json"

# ---------------------------------------------------------------------------
# Normalization pipeline (candidate M2a spec)
# ---------------------------------------------------------------------------

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad]")
HYPHEN_WRAP_RE = re.compile(r"(?<=[A-Za-z0-9/])-\s*\n\s*(?=[A-Za-z0-9])")
SLASH_WRAP_RE = re.compile(r"/\s*\n\s*")
WS_RE = re.compile(r"\s+")

# Domain-specific replacements BEFORE/AFTER NFKC:
# - U+00B5 (MICRO SIGN) & U+03BC (GREEK SMALL LETTER MU) & U+F06D (Symbol PUA 'm') -> 'u'
# - U+03A9 (GREEK CAPITAL LETTER OMEGA) & U+2126 (OHM SIGN) -> 'ohm'
# - U+2103 (DEGREE CELSIUS) -> '°C'
# - U+F0B0 (Symbol PUA degree) -> '°'
# - U+0192 (LATIN SMALL LETTER F WITH HOOK) -> 'f'
# - Dash/minus variants -> ASCII '-'
# - Curly quotes -> ASCII quotes
CHAR_MAP = str.maketrans(
    {
        "\u00b5": "u",  # MICRO SIGN
        "\u03bc": "u",  # GREEK SMALL LETTER MU
        "\uf06d": "u",  # Symbol font PUA mu (seen in TI TMP102)
        "\u2126": "ohm",  # OHM SIGN
        "\u03a9": "ohm",  # GREEK CAPITAL LETTER OMEGA
        "\u2103": "\u00b0C",  # DEGREE CELSIUS (seen in TI TPD4E05U06)
        "\uf0b0": "\u00b0",  # Symbol font PUA degree (seen in TI TMP102)
        "\u0192": "f",  # LATIN SMALL LETTER F WITH HOOK (seen in TI TPD4E05U06)
        "\u2010": "-",  # HYPHEN
        "\u2011": "-",  # NON-BREAKING HYPHEN
        "\u2012": "-",  # FIGURE DASH
        "\u2013": "-",  # EN DASH
        "\u2014": "-",  # EM DASH
        "\u2212": "-",  # MINUS SIGN
        "\u2018": "'",  # LEFT SINGLE QUOTATION MARK
        "\u2019": "'",  # RIGHT SINGLE QUOTATION MARK
        "\u201c": '"',  # LEFT DOUBLE QUOTATION MARK
        "\u201d": '"',  # RIGHT DOUBLE QUOTATION MARK
        "\u00a0": " ",  # NO-BREAK SPACE
    }
)


def norm_ws(text: str) -> str:
    return WS_RE.sub(" ", text).strip()


def norm_m2a(text: str) -> str:
    """Candidate M2a deterministic normalization for datasheet quote verification."""
    # 1. Strip zero-width chars and soft hyphens
    s = ZERO_WIDTH_RE.sub("", text)
    # 2. Repair hyphenated and slash line wraps BEFORE collapsing newlines
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = SLASH_WRAP_RE.sub("/", s)
    s = HYPHEN_WRAP_RE.sub("-", s)
    # 3. Apply explicit EE glyph map before NFKC (preserves ohm/u distinctly)
    s = s.translate(CHAR_MAP)
    # 4. NFKC compatibility folding (handles ligatures, superscripts, fullwidth chars)
    s = unicodedata.normalize("NFKC", s)
    # 5. Re-apply glyph map for anything revealed by NFKC (e.g. U+00B5 from U+03BC)
    s = s.translate(CHAR_MAP)
    # 6. Collapse whitespace and normalize case
    s = WS_RE.sub(" ", s).strip().lower()
    return s


# Optional fallback for PDFs with missing CMap / control chars: diagnostic ONLY
# (NEVER enabled blindly for security/anti-hallucination verification)
MISSING_GLYPH_RE = re.compile(r"(?:\(cid:\d+\)|[\x00-\x08\x0b\x0c\x0e-\x1f])")


def norm_m2a_strip_space_punct(text: str) -> str:
    """Strict M2a + removes whitespace around punctuation separators (comma/hyphen)."""
    s = norm_m2a(text)
    s = re.sub(r"\s*([,;:])\s*", r"\1 ", s)
    return WS_RE.sub(" ", s).strip()


# ---------------------------------------------------------------------------
# PDF Quote Verification & Latency Benchmark
# ---------------------------------------------------------------------------


@dataclass
class QuoteResult:
    id: str
    file: str
    page: int
    section: str
    tags: list[str]
    pymupdf_raw: bool
    pymupdf_ws: bool
    pymupdf_m2a: bool
    pymupdf_m2a_punct: bool
    pdfplumber_raw: bool
    pdfplumber_ws: bool
    pdfplumber_m2a: bool
    pdfplumber_m2a_punct: bool
    pymupdf_note: str = ""
    pdfplumber_note: str = ""


def diagnose_mismatch(quote: str, page_text: str) -> str:
    if MISSING_GLYPH_RE.search(page_text):
        # Check if normalized tokens mostly appear around a CID/control byte
        q_n = norm_m2a(quote)
        p_n = norm_m2a(page_text)
        tokens = [t for t in q_n.split() if len(t) >= 3]
        present = sum(1 for t in tokens if t in p_n)
        if tokens and present / len(tokens) >= 0.5:
            return "corrupted_cmap_or_cid_glyph"
    q_n = norm_m2a(quote)
    p_n = norm_m2a(page_text)
    # Check if quote appears on an adjacent page or reading-order interleaved
    tokens = [t for t in q_n.split() if len(t) >= 3]
    if tokens:
        present = sum(1 for t in tokens if t in p_n)
        if present == len(tokens):
            return "reading_order_or_column_interleave"
        if present / len(tokens) >= 0.7:
            return f"partial_match({present}/{len(tokens)}_tokens)"
    return "no_match"


def bench_pdfs(manifest: dict[str, Any]) -> dict[str, Any]:
    pdf_entries = [s for s in manifest["sources"] if s["type"] == "pdf"]
    quotes = manifest["quotes"]

    pymupdf_pages: dict[tuple[str, int], str] = {}
    pdfplumber_pages: dict[tuple[str, int], str] = {}
    timings: list[dict[str, Any]] = []

    for entry in pdf_entries:
        fn = entry["filename"]
        path = RAW_DIR / fn
        pages = entry["pages"]

        # PyMuPDF full-doc extraction timing
        t0 = time.perf_counter()
        doc = pymupdf.open(str(path))
        for i, page in enumerate(doc, start=1):
            pymupdf_pages[(fn, i)] = page.get_text("text")
        doc.close()
        t_mupdf_ms = (time.perf_counter() - t0) * 1000.0

        # pdfplumber full-doc extraction timing
        t0 = time.perf_counter()
        with pdfplumber.open(str(path)) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                pdfplumber_pages[(fn, i)] = page.extract_text() or ""
        t_plumb_ms = (time.perf_counter() - t0) * 1000.0

        timings.append(
            {
                "file": fn,
                "pages": pages,
                "pymupdf_total_ms": round(t_mupdf_ms, 1),
                "pymupdf_ms_per_page": round(t_mupdf_ms / pages, 2),
                "pdfplumber_total_ms": round(t_plumb_ms, 1),
                "pdfplumber_ms_per_page": round(t_plumb_ms / pages, 2),
                "speedup_ratio": round(t_plumb_ms / max(t_mupdf_ms, 0.001), 1),
            }
        )

    q_results: list[QuoteResult] = []
    for q in quotes:
        key = (q["file"], q["page"])
        text_q = q["quote"]
        pm = pymupdf_pages[key]
        pp = pdfplumber_pages[key]

        pm_raw = text_q in pm
        pm_ws = norm_ws(text_q) in norm_ws(pm)
        pm_m2a = norm_m2a(text_q) in norm_m2a(pm)
        pm_m2a_p = norm_m2a_strip_space_punct(text_q) in norm_m2a_strip_space_punct(pm)

        pp_raw = text_q in pp
        pp_ws = norm_ws(text_q) in norm_ws(pp)
        pp_m2a = norm_m2a(text_q) in norm_m2a(pp)
        pp_m2a_p = norm_m2a_strip_space_punct(text_q) in norm_m2a_strip_space_punct(pp)

        q_results.append(
            QuoteResult(
                id=q["id"],
                file=q["file"],
                page=q["page"],
                section=q["section"],
                tags=q["tags"],
                pymupdf_raw=pm_raw,
                pymupdf_ws=pm_ws,
                pymupdf_m2a=pm_m2a,
                pymupdf_m2a_punct=pm_m2a_p,
                pdfplumber_raw=pp_raw,
                pdfplumber_ws=pp_ws,
                pdfplumber_m2a=pp_m2a,
                pdfplumber_m2a_punct=pp_m2a_p,
                pymupdf_note="" if pm_m2a_p else diagnose_mismatch(text_q, pm),
                pdfplumber_note="" if pp_m2a_p else diagnose_mismatch(text_q, pp),
            )
        )

    total_q = len(q_results)
    clean_q = [r for r in q_results if "corrupted_cmap" not in r.tags]
    n_clean = len(clean_q)

    def pct(n: int, d: int) -> float:
        return round(100.0 * n / d, 1) if d else 0.0

    summary = {
        "total_quotes": total_q,
        "clean_font_quotes": n_clean,
        "corrupted_cmap_quotes": total_q - n_clean,
        "pymupdf": {
            "raw_hits": sum(r.pymupdf_raw for r in q_results),
            "raw_pct": pct(sum(r.pymupdf_raw for r in q_results), total_q),
            "ws_hits": sum(r.pymupdf_ws for r in q_results),
            "ws_pct": pct(sum(r.pymupdf_ws for r in q_results), total_q),
            "m2a_hits": sum(r.pymupdf_m2a for r in q_results),
            "m2a_pct": pct(sum(r.pymupdf_m2a for r in q_results), total_q),
            "m2a_punct_hits": sum(r.pymupdf_m2a_punct for r in q_results),
            "m2a_punct_pct": pct(sum(r.pymupdf_m2a_punct for r in q_results), total_q),
            "clean_m2a_hits": sum(r.pymupdf_m2a for r in clean_q),
            "clean_m2a_pct": pct(sum(r.pymupdf_m2a for r in clean_q), n_clean),
        },
        "pdfplumber": {
            "raw_hits": sum(r.pdfplumber_raw for r in q_results),
            "raw_pct": pct(sum(r.pdfplumber_raw for r in q_results), total_q),
            "ws_hits": sum(r.pdfplumber_ws for r in q_results),
            "ws_pct": pct(sum(r.pdfplumber_ws for r in q_results), total_q),
            "m2a_hits": sum(r.pdfplumber_m2a for r in q_results),
            "m2a_pct": pct(sum(r.pdfplumber_m2a for r in q_results), total_q),
            "m2a_punct_hits": sum(r.pdfplumber_m2a_punct for r in q_results),
            "m2a_punct_pct": pct(sum(r.pdfplumber_m2a_punct for r in q_results), total_q),
            "clean_m2a_hits": sum(r.pdfplumber_m2a for r in clean_q),
            "clean_m2a_pct": pct(sum(r.pdfplumber_m2a for r in clean_q), n_clean),
        },
        "combined_or": {
            "m2a_hits": sum(r.pymupdf_m2a or r.pdfplumber_m2a for r in q_results),
            "m2a_pct": pct(sum(r.pymupdf_m2a or r.pdfplumber_m2a for r in q_results), total_q),
            "clean_m2a_hits": sum(r.pymupdf_m2a or r.pdfplumber_m2a for r in clean_q),
            "clean_m2a_pct": pct(sum(r.pymupdf_m2a or r.pdfplumber_m2a for r in clean_q), n_clean),
        },
        "total_pages": sum(t["pages"] for t in timings),
        "total_pymupdf_ms": round(sum(t["pymupdf_total_ms"] for t in timings), 1),
        "total_pdfplumber_ms": round(sum(t["pdfplumber_total_ms"] for t in timings), 1),
    }

    # Table structural fidelity comparison on 4 dense real-world tables
    table_targets = [
        ("tps62840.pdf", 7, "Electrical Characteristics (borderless horizontal-rule)"),
        ("tlv320aic3104.pdf", 5, "Pin Functions (32-pin QFN)"),
        ("lis2dw12.pdf", 4, "Pin description (12-pin LGA, merged cells)"),
        ("ntd18n06l-d.pdf", 2, "Electrical Characteristics (onsemi MOSFET)"),
    ]
    table_results: list[dict[str, Any]] = []
    for fn, pno, desc in table_targets:
        path = RAW_DIR / fn

        t0 = time.perf_counter()
        doc = pymupdf.open(str(path))
        ft = doc[pno - 1].find_tables()
        pm_tables = [t.extract() for t in ft.tables]
        doc.close()
        pm_t_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        with pdfplumber.open(str(path)) as pdf:
            pp_tables = pdf.pages[pno - 1].extract_tables() or []
        pp_t_ms = (time.perf_counter() - t0) * 1000.0

        def stats(tables: list[list[list[str | None]]]) -> dict[str, Any]:
            rows = sum(len(t) for t in tables)
            cols = sorted({len(r) for t in tables for r in t})
            total_cells = sum(len(r) for t in tables for r in t)
            empty_cells = sum(
                1 for t in tables for r in t for c in r if c is None or not str(c).strip()
            )
            return {
                "table_count": len(tables),
                "total_rows": rows,
                "col_counts": cols,
                "empty_cell_pct": round(100.0 * empty_cells / total_cells, 1)
                if total_cells
                else 0.0,
            }

        table_results.append(
            {
                "file": fn,
                "page": pno,
                "description": desc,
                "pymupdf_ms": round(pm_t_ms, 1),
                "pymupdf": stats(pm_tables),
                "pdfplumber_ms": round(pp_t_ms, 1),
                "pdfplumber": stats(pp_tables),
            }
        )

    return {
        "summary": summary,
        "timings": timings,
        "tables": table_results,
        "quotes": [asdict(r) for r in q_results],
    }


# ---------------------------------------------------------------------------
# Lightweight IEEE 1149.1 BSDL Parser (Python 3.12 prototype for M2b)
# ---------------------------------------------------------------------------


def strip_vhdl_comments(text: str) -> str:
    """Remove VHDL '-- ...' comments line by line (outside quoted strings)."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_str = False
        cut = len(line)
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str and ch == "-" and i + 1 < len(line) and line[i + 1] == "-":
                cut = i
                break
            i += 1
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def parse_bsdl(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    clean = strip_vhdl_comments(raw)

    entity_m = re.search(r"\bentity\s+(\w+)\s+is\b", clean, re.IGNORECASE)
    entity = entity_m.group(1) if entity_m else None

    pkg_m = re.search(
        r"generic\s*\(\s*PHYSICAL_PIN_MAP\s*:\s*string\s*:=\s*\"([^\"]+)\"",
        clean,
        re.IGNORECASE,
    )
    default_pkg = pkg_m.group(1) if pkg_m else None

    # Port declarations: balanced-parenthesis extraction because VHDL types
    # contain nested parens like `linkage bit_vector (1 to 83);`.
    ports: dict[str, dict[str, str]] = {}
    port_hdr = re.search(r"\bport\s*\(", clean, re.IGNORECASE)
    if port_hdr:
        depth = 1
        pos = port_hdr.end()
        while pos < len(clean) and depth > 0:
            if clean[pos] == "(":
                depth += 1
            elif clean[pos] == ")":
                depth -= 1
            pos += 1
        port_inner = clean[port_hdr.end() : pos - 1]
        for decl in port_inner.split(";"):
            decl = decl.strip()
            if not decl:
                continue
            m = re.match(r"(.+?)\s*:\s*(\w+)\s+(.+)", decl, re.DOTALL)
            if not m:
                continue
            names_part, direction, port_type = m.group(1), m.group(2).lower(), m.group(3).strip()
            for name in names_part.split(","):
                name = name.strip()
                if name:
                    ports[name] = {"direction": direction, "type": norm_ws(port_type)}

    # constant <pkg> : PIN_MAP_STRING := "..." & "..." ;
    # Match `PORT : BALL` or `PORT : (B1, B2, ...)` BEFORE splitting on commas,
    # otherwise multi-ball power/ground tuples silently drop balls.
    pin_entry_re = re.compile(r"([A-Za-z0-9_]+)\s*:\s*(\([^)]*\)|[A-Za-z0-9_]+)")
    pin_maps: dict[str, list[tuple[str, str]]] = {}
    for cm in re.finditer(
        r"\bconstant\s+(\w+)\s*:\s*PIN_MAP_STRING\s*:=\s*(.*?);",
        clean,
        re.IGNORECASE | re.DOTALL,
    ):
        map_name = cm.group(1)
        expr = cm.group(2)
        joined = "".join(re.findall(r'"([^"]*)"', expr))
        pairs: list[tuple[str, str]] = []
        for em in pin_entry_re.finditer(joined):
            port_name = em.group(1).strip()
            ball_part = em.group(2).strip()
            if ball_part.startswith("(") and ball_part.endswith(")"):
                balls = [b.strip() for b in ball_part[1:-1].split(",") if b.strip()]
            else:
                balls = [ball_part]
            for b in balls:
                pairs.append((port_name, b))
        pin_maps[map_name] = pairs

    # DESIGN_WARNING attribute (if present)
    warn_m = re.search(
        r"\battribute\s+DESIGN_WARNING\s+of\s+\w+\s*:\s*entity\s+is\s+(.*?);",
        clean,
        re.IGNORECASE | re.DOTALL,
    )
    design_warning = (
        "".join(re.findall(r'"([^"]*)"', warn_m.group(1))) if warn_m else None
    )

    active_pairs = pin_maps.get(default_pkg or "", next(iter(pin_maps.values()), []))
    unique_balls = {b for _, b in active_pairs}
    unmatched_ports = [p for p, _ in active_pairs if p not in ports]
    dir_counts: dict[str, int] = {}
    for _, info in ports.items():
        dir_counts[info["direction"]] = dir_counts.get(info["direction"], 0) + 1

    return {
        "file": path.name,
        "entity": entity,
        "default_pkg": default_pkg,
        "port_count": len(ports),
        "direction_counts": dir_counts,
        "pin_map_names": list(pin_maps.keys()),
        "mapped_pin_count": len(active_pairs),
        "unique_ball_count": len(unique_balls),
        "duplicate_balls": len(active_pairs) - len(unique_balls),
        "unmatched_ports": unmatched_ports[:10],
        "has_design_warning": design_warning is not None,
        "design_warning_preview": (design_warning[:120] + "...")
        if design_warning and len(design_warning) > 120
        else design_warning,
        "crlf_line_endings": b"\r\n" in path.read_bytes(),
    }


def parse_ibis_ecdtools(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    diff_kw_match = re.search(r"\[(diff[_ ]pin)\]", raw, re.IGNORECASE)
    diff_keyword_variant = f"[{diff_kw_match.group(1)}]" if diff_kw_match else None

    ibs = ecdtools.ibis.load_file(str(path))
    comps = []
    for c in ibs.components:
        pins = c.pins or []
        diff_pins = getattr(c, "diff_pins", None) or []
        pin_names = {p.name for p in pins}
        unique_pins = len(pin_names)
        orphan_diff = [
            (dp.name, dp.inv_pin)
            for dp in diff_pins
            if dp.name not in pin_names or dp.inv_pin not in pin_names
        ]
        rlc_present = sum(
            1 for p in pins if p.r_pin is not None or p.l_pin is not None or p.c_pin is not None
        )
        comps.append(
            {
                "component": c.name,
                "pin_count": len(pins),
                "unique_pin_count": unique_pins,
                "rlc_annotated_pins": rlc_present,
                "diff_pair_count": len(diff_pins),
                "orphan_diff_refs": orphan_diff,
                "sample_diff_pairs": [
                    {"p": dp.name, "n": dp.inv_pin, "vdiff": dp.vdiff} for dp in diff_pins[:5]
                ],
            }
        )
    return {
        "file": path.name,
        "diff_keyword_variant": diff_keyword_variant,
        "components": comps,
    }


def parse_stm32_xml(path: Path) -> dict[str, Any]:
    tree = ET.parse(path)
    root = tree.getroot()
    # Handle xmlns="http://dummy.com" transparently
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}", 1)[0] + "}"
    pins = root.findall(f"{ns}Pin")
    alt_total = 0
    gpio_count = 0
    for p in pins:
        sigs = p.findall(f"{ns}Signal")
        alt_total += len(sigs)
        if p.attrib.get("Type") == "I/O":
            gpio_count += 1
    # Group by physical Position to handle multi-bonded/remapped pads
    # (e.g., STM32G031 TSSOP20 bonds 4 die pads onto pins 15 and 20).
    by_pos: dict[str, dict[str, Any]] = {}
    for p in pins:
        pos_id = p.attrib.get("Position", "")
        name = p.attrib.get("Name", "")
        sigs = [s.attrib.get("Name", "") for s in p.findall(f"{ns}Signal") if s.attrib.get("Name")]
        slot = by_pos.setdefault(pos_id, {"names": [], "types": set(), "signals": set()})
        if name:
            slot["names"].append(name)
        slot["types"].add(p.attrib.get("Type", ""))
        slot["signals"].update(sigs)
    shared_positions = sum(1 for v in by_pos.values() if len(v["names"]) > 1)
    return {
        "file": path.name,
        "xml_namespace": ns.strip("{}") or None,
        "ref_name": root.attrib.get("RefName"),
        "package": root.attrib.get("Package"),
        "family": root.attrib.get("Family"),
        "raw_pin_elements": len(pins),
        "physical_pin_count": len(by_pos),
        "shared_bonded_positions": shared_positions,
        "io_pin_count": gpio_count,
        "total_signal_entries": alt_total,
        "avg_signals_per_physical_pin": round(alt_total / len(by_pos), 2) if by_pos else 0.0,
    }


def bench_silicon_files() -> dict[str, Any]:
    bsdl_files = ["STM32G431_441_UFBGA64.bsd", "lae5um25fcsfbga285.bsm"]
    ibis_files = ["90cr288.ibs", "diff_pecl_term.ibs", "sample2.ibs"]
    xml_files = ["STM32G031Fx.xml", "STM32F405RGTx.xml"]

    bsdl_res = []
    for f in bsdl_files:
        t0 = time.perf_counter()
        r = parse_bsdl(RAW_DIR / f)
        r["parse_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        bsdl_res.append(r)

    ibis_res = []
    for f in ibis_files:
        t0 = time.perf_counter()
        r = parse_ibis_ecdtools(RAW_DIR / f)
        r["parse_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        ibis_res.append(r)

    xml_res = []
    for f in xml_files:
        t0 = time.perf_counter()
        r = parse_stm32_xml(RAW_DIR / f)
        r["parse_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        xml_res.append(r)

    return {"bsdl": bsdl_res, "ibis_ecdtools": ibis_res, "stm32_xml": xml_res}


def main() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    pdf_results = bench_pdfs(manifest)
    silicon_results = bench_silicon_files()

    out = {
        "pymupdf_version": pymupdf.__version__,
        "pdfplumber_version": pdfplumber.__version__,
        "ecdtools_version": ecdtools.__version__,
        "pdf": pdf_results,
        "silicon": silicon_results,
    }
    RESULTS_PATH.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    s = pdf_results["summary"]
    print("=== PDF QUOTE VERIFICATION SUMMARY ===")
    print(f"Total quotes: {s['total_quotes']} (clean font: {s['clean_font_quotes']}, corrupted CMap: {s['corrupted_cmap_quotes']})")
    print(f"PyMuPDF    raw={s['pymupdf']['raw_hits']}/{s['total_quotes']} ({s['pymupdf']['raw_pct']}%) | ws={s['pymupdf']['ws_hits']} ({s['pymupdf']['ws_pct']}%) | m2a={s['pymupdf']['m2a_hits']} ({s['pymupdf']['m2a_pct']}%) | m2a+punct={s['pymupdf']['m2a_punct_hits']} ({s['pymupdf']['m2a_punct_pct']}%) | clean_m2a={s['pymupdf']['clean_m2a_hits']}/{s['clean_font_quotes']} ({s['pymupdf']['clean_m2a_pct']}%)")
    print(f"pdfplumber raw={s['pdfplumber']['raw_hits']}/{s['total_quotes']} ({s['pdfplumber']['raw_pct']}%) | ws={s['pdfplumber']['ws_hits']} ({s['pdfplumber']['ws_pct']}%) | m2a={s['pdfplumber']['m2a_hits']} ({s['pdfplumber']['m2a_pct']}%) | m2a+punct={s['pdfplumber']['m2a_punct_hits']} ({s['pdfplumber']['m2a_punct_pct']}%) | clean_m2a={s['pdfplumber']['clean_m2a_hits']}/{s['clean_font_quotes']} ({s['pdfplumber']['clean_m2a_pct']}%)")
    print(f"Union (OR) m2a={s['combined_or']['m2a_hits']}/{s['total_quotes']} ({s['combined_or']['m2a_pct']}%) | clean_m2a={s['combined_or']['clean_m2a_hits']}/{s['clean_font_quotes']} ({s['combined_or']['clean_m2a_pct']}%)")
    print(f"Total pages: {s['total_pages']} | PyMuPDF: {s['total_pymupdf_ms']} ms | pdfplumber: {s['total_pdfplumber_ms']} ms")

    print("\n=== MISMATCHES / FAILURES ===")
    for q in pdf_results["quotes"]:
        if not (q["pymupdf_m2a"] and q["pdfplumber_m2a"]):
            print(f"  {q['id']} {q['file']} p{q['page']} tags={q['tags']}: pm={q['pymupdf_m2a']} ({q['pymupdf_note']}) | pp={q['pdfplumber_m2a']} ({q['pdfplumber_note']})")

    print("\n=== TABLE EXTRACTION FIDELITY ===")
    for t in pdf_results["tables"]:
        print(f"  {t['file']} p{t['page']} ({t['description']}): pm={t['pymupdf_ms']}ms {t['pymupdf']} | pp={t['pdfplumber_ms']}ms {t['pdfplumber']}")

    print("\n=== BSDL / IBIS / XML PARSERS ===")
    for r in silicon_results["bsdl"]:
        print("  BSDL:", r["file"], "entity=", r["entity"], "mapped=", r["mapped_pin_count"], "unique_balls=", r["unique_ball_count"], "dups=", r["duplicate_balls"], "unmatched=", r["unmatched_ports"], "warn=", r["has_design_warning"], f"{r['parse_ms']}ms")
    for r in silicon_results["ibis_ecdtools"]:
        c = r["components"][0]
        print("  IBIS:", r["file"], "kw=", r["diff_keyword_variant"], "pins=", c["pin_count"], "rlc=", c["rlc_annotated_pins"], "diff_pairs=", c["diff_pair_count"], "orphans=", c["orphan_diff_refs"], f"{r['parse_ms']}ms")
    for r in silicon_results["stm32_xml"]:
        print(
            "  XML :",
            r["file"],
            "ns=",
            r["xml_namespace"],
            "pkg=",
            r["package"],
            "raw_xml_pins=",
            r["raw_pin_elements"],
            "physical_pins=",
            r["physical_pin_count"],
            "shared_bonded=",
            r["shared_bonded_positions"],
            "sigs=",
            r["total_signal_entries"],
            f"{r['parse_ms']}ms",
        )


if __name__ == "__main__":
    main()
