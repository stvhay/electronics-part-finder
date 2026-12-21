"""Opt-in integration smoke test exercising real ``docling>=2.0`` table extraction (FU-027).

Skipped automatically when the optional ``docling`` extra is not installed. Run isolated via:
    uv run --isolated --python 3.12 --no-project --with-editable . \\
        --with "docling>=2.0" --with pytest pytest tests/integration/test_docling_smoke.py -v
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.silicon_truth.docling_backend import (
    extract_tables_with_docling_pages,
    is_docling_available,
)
from epf.silicon_truth.pdf_indexer import (
    extract_page_tables,
    fetch_datasheet,
    index_datasheet,
    slice_datasheet,
)


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _draw_ruled_table(
    page: Any,
    *,
    title: str,
    col_xs: list[float],
    row_ys: list[float],
    rows: list[list[str]],
) -> None:
    page.insert_text((col_xs[0], row_ys[0] - 18), title, fontsize=12)
    for y in row_ys:
        page.draw_line((col_xs[0], y), (col_xs[-1], y), width=0.9)
    for x in col_xs:
        page.draw_line((x, row_ys[0]), (x, row_ys[-1]), width=0.9)
    for r_idx, row in enumerate(rows):
        y_text = row_ys[r_idx] + 18
        for c_idx, cell in enumerate(row):
            page.insert_text((col_xs[c_idx] + 6, y_text), cell, fontsize=9)


def _make_two_page_datasheet_pdf(path: Path) -> Path:
    doc = _new_pdf()

    p1 = doc.new_page(width=595, height=842)
    _draw_ruled_table(
        p1,
        title="Electrical Characteristics - MOSFET",
        col_xs=[45, 195, 295, 395, 495, 555],
        row_ys=[110, 140, 170, 200],
        rows=[
            ["Parameter", "Min", "Typ", "Max", "Unit"],
            ["Rds(on)", "-", "4.5", "6.0", "mOhm"],
            ["Vgs(th)", "1.2", "1.8", "2.4", "V"],
        ],
    )

    p2 = doc.new_page(width=595, height=842)
    _draw_ruled_table(
        p2,
        title="Power Rail Summary",
        col_xs=[45, 225, 395, 555],
        row_ys=[110, 140, 170, 200],
        rows=[
            ["Rail", "Voltage", "Current"],
            ["VDD_CORE", "1.8 V", "500 mA"],
            ["VDD_IO", "3.3 V", "200 mA"],
        ],
    )

    doc.save(str(path))
    doc.close()
    return path


@pytest.mark.skipif(not is_docling_available(), reason="optional docling extra not installed")
def test_real_docling_multipage_tables_bbox_cache_and_slice(tmp_path: Path) -> None:
    assert is_docling_available() is True

    pdf_path = _make_two_page_datasheet_pdf(tmp_path / "docling_smoke.pdf")
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")

    try:
        sha, _size, _rel = fetch_datasheet(pdf_path, blobs, db=db)
        indexed = index_datasheet(db, blobs, sha, subject_key="acme:DOCLING-SMOKE")
        assert indexed.page_count == 2

        pdf_bytes = blobs.read_bytes(sha)
        by_page = extract_tables_with_docling_pages(pdf_bytes, sha, [1, 2], total_pages=2)
        assert set(by_page.keys()) == {1, 2}
        assert len(by_page[1]) >= 1
        assert len(by_page[2]) >= 1

        p1_flat = " ".join(
            " ".join(t.headers) + " " + " ".join(c for r in t.rows for c in r) for t in by_page[1]
        )
        p2_flat = " ".join(
            " ".join(t.headers) + " " + " ".join(c for r in t.rows for c in r) for t in by_page[2]
        )
        assert "Rds" in p1_flat or "4.5" in p1_flat
        assert "VDD_CORE" in p2_flat or "500" in p2_flat
        # Ensure page 1 and page 2 tables were NOT duplicated across pages.
        assert "VDD_CORE" not in p1_flat
        assert "Rds" not in p2_flat

        for pnum in (1, 2):
            for tbl in by_page[pnum]:
                assert tbl.extractor == "docling"
                assert tbl.page_num == pnum
                assert tbl.headers
                assert tbl.rows
                assert tbl.bbox is not None
                assert len(tbl.bbox) == 4
                assert all(math.isfinite(v) for v in tbl.bbox)
                assert tbl.bbox[2] != tbl.bbox[0]
                assert tbl.bbox[3] != tbl.bbox[1]

        # extract_page_tables caches under extractor="docling" and serves cache on repeat.
        extracted = extract_page_tables(blobs, db, sha, [1, 2], table_backend="docling")
        assert len(extracted) >= 2
        assert all(t.extractor == "docling" for t in extracted)
        cached = extract_page_tables(blobs, db, sha, [1, 2], table_backend="docling")
        assert len(cached) == len(extracted)
        assert all(t.extractor == "docling" for t in cached)

        # slice_datasheet returns Docling-extracted tables cleanly.
        sl = slice_datasheet(db, blobs, sha, pages=[1, 2], table_backend="docling")
        sl_tables = [t for pg in sl.pages for t in pg.tables]
        assert len(sl_tables) >= 2
        assert all(t.extractor == "docling" for t in sl_tables)
    finally:
        db.close()
