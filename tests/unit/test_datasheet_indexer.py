"""Unit tests for Tier-1 PDF fetcher, FTS5 indexer, locator, table extractor, and slicer."""

from __future__ import annotations

import logging
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest

from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import Scope
from epf.silicon_truth import pdf_indexer
from epf.silicon_truth.pdf_indexer import (
    DEFAULT_MAX_SLICE_PAGES,
    DatasheetFetchError,
    DatasheetNotIndexedError,
    extract_page_tables,
    fetch_datasheet,
    index_datasheet,
    locate_in_datasheet,
    parse_page_spec,
    render_pages_png_bytes,
    slice_datasheet,
)
from epf.silicon_truth.pdf_normalize import CORRUPTED_PDF_CMAP_FLAG


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _make_clean_datasheet_pdf(path: Path) -> Path:
    """Create a synthetic 3-page digital PDF with TOC bookmarks and a ruled electrical table."""
    doc = _new_pdf()

    # Page 1: Features / Overview
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 72), "1 Features and Overview", fontsize=16)
    p1.insert_text(
        (50, 110),
        "SI2302-1V8 Logic-Level N-Channel MOSFET\n"
        "Ultra-low RDS(on) at 1.8 V gate drive\n"
        "Operating temperature -40 degC to +150 degC",
        fontsize=11,
    )

    # Page 2: Electrical Characteristics with a crisp ruled table
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((50, 60), "2 Electrical Characteristics", fontsize=16)

    col_xs = [50, 140, 310, 410, 490, 550]
    row_ys = [95, 125, 155, 185, 215]
    table_data = [
        ["Parameter", "Conditions", "Min", "Typ", "Max"],
        ["VGS(th)", "VDS = VGS, ID = 250 uA", "0.45 V", "0.75 V", "1.0 V"],
        ["RDS(on)", "VGS = 1.8 V, ID = 1.0 A", "-", "14 mohm", "18 mohm"],
        ["RDS(on)", "VGS = 4.5 V, ID = 3.0 A", "-", "9 mohm", "12 mohm"],
    ]
    # Draw grid lines so pdfplumber detects the table cleanly.
    for y in row_ys:
        p2.draw_line((col_xs[0], y), (col_xs[-1], y), width=0.8)
    for x in col_xs:
        p2.draw_line((x, row_ys[0]), (x, row_ys[-1]), width=0.8)
    for r_idx, row in enumerate(table_data):
        y_text = row_ys[r_idx] + 20
        for c_idx, cell in enumerate(row):
            p2.insert_text((col_xs[c_idx] + 5, y_text), cell, fontsize=9)

    # Page 3: Package & Mechanical
    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((50, 72), "3 Mechanical Dimensions", fontsize=16)
    p3.insert_text(
        (50, 110),
        "Package SOT-23-3\nMaximum height 1.12 mm\nThermal resistance RthetaJA 250 degC/W",
        fontsize=11,
    )

    doc.set_toc(
        [
            [1, "1 Features and Overview", 1],
            [1, "2 Electrical Characteristics", 2],
            [1, "3 Mechanical Dimensions", 3],
        ]
    )
    doc.save(str(path))
    doc.close()
    return path


def _make_corrupted_cmap_pdf(path: Path) -> Path:
    """Create a synthetic 2-page PDF whose page 2 contains (cid:2) / broken CMap tokens."""
    doc = _new_pdf()
    p1 = doc.new_page()
    p1.insert_text((50, 72), "NTD18N06L Power MOSFET\nClean cover page", fontsize=12)
    p2 = doc.new_page()
    p2.insert_text(
        (50, 72),
        "Electrical Characteristics\n"
        "RDS(on) VGS = 4.5 V 65 m(cid:2) max\n"
        "Thermal resistance R(cid:4)JA 100 C/W",
        fontsize=11,
    )
    doc.save(str(path))
    doc.close()
    return path


def test_fetch_datasheet_local_and_dedup(
    tmp_path: Path, tmp_blobs: BlobStore, tmp_db: Database
) -> None:
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "mosfet.pdf")

    sha1, size1, rel1 = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    sha2, size2, rel2 = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)

    assert sha1 == sha2
    assert size1 == size2 == pdf_path.stat().st_size
    assert rel1 == rel2 == f"sha256/{sha1[:2]}/{sha1}"
    assert tmp_blobs.exists(sha1)

    blob_row = tmp_db.connection.execute(
        "SELECT sha256, media_type FROM blobs WHERE sha256 = ?", (sha1,)
    ).fetchone()
    assert blob_row is not None
    assert blob_row["media_type"] == "application/pdf"


def test_fetch_datasheet_http_mock_and_non_pdf_rejection(
    tmp_path: Path, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "remote.pdf")
    pdf_bytes = pdf_path.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ds.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if request.url.path == "/html":
            return httpx.Response(200, content=b"<html>Not a PDF</html>")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        sha, size, rel = fetch_datasheet("https://example.test/ds.pdf", tmp_blobs, client=client)
        assert size == len(pdf_bytes)
        assert tmp_blobs.exists(sha)
        assert rel.startswith("sha256/")

        with pytest.raises(DatasheetFetchError, match="valid PDF"):
            fetch_datasheet("https://example.test/html", tmp_blobs, client=client)

        with pytest.raises(DatasheetFetchError, match="Failed to download"):
            fetch_datasheet("https://example.test/missing.pdf", tmp_blobs, client=client)


def test_index_datasheet_idempotent_and_fts_locate(
    tmp_path: Path, tmp_blobs: BlobStore, tmp_db: Database
) -> None:
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "mosfet.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)

    idx1 = index_datasheet(
        tmp_db,
        tmp_blobs,
        sha,
        subject_key="vishay:SI2302-1V8",
        scope=Scope.GLOBAL,
    )
    assert idx1.already_indexed is False
    assert idx1.page_count == 3
    assert idx1.has_corrupted_cmap is False
    assert len(idx1.toc) == 3
    assert idx1.toc[1].title == "2 Electrical Characteristics"

    # Re-indexing same SHA-256 is idempotent and does not duplicate pages.
    idx2 = index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:SI2302-1V8")
    assert idx2.already_indexed is True
    assert idx2.page_count == 3
    row_count = tmp_db.connection.execute(
        "SELECT COUNT(*) AS n FROM datasheet_pages WHERE doc_sha256 = ?", (sha,)
    ).fetchone()
    assert row_count is not None and int(row_count["n"]) == 3

    # Safe quoted FTS5 search handles punctuation like RDS(on) and 1.8 V.
    located = locate_in_datasheet(tmp_db, sha, "RDS(on) 1.8 V")
    assert located.hits
    assert located.hits[0].page_num == 2
    assert located.hits[0].section_hint == "2 Electrical Characteristics"
    assert located.has_corrupted_cmap is False

    # TOC matching surfaces Electrical Characteristics when queried.
    toc_loc = locate_in_datasheet(tmp_db, sha, "Electrical Characteristics")
    assert any(t.page_num == 2 for t in toc_loc.toc_matches)


def test_locate_unindexed_raises(tmp_db: Database) -> None:
    with pytest.raises(DatasheetNotIndexedError):
        locate_in_datasheet(tmp_db, "a" * 64, "RDS(on)")


def test_extract_page_tables_pdfplumber_and_pymupdf_fallback(
    tmp_path: Path,
    tmp_blobs: BlobStore,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "tables.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    # Primary pdfplumber extraction on ruled table.
    tables = extract_page_tables(tmp_blobs, tmp_db, sha, [2])
    assert len(tables) >= 1
    assert tables[0].extractor == "pdfplumber"
    assert tables[0].headers[0] == "Parameter"
    assert any("18 mohm" in cell for row in tables[0].rows for cell in row)

    # Verify persisted into datasheet_tables.
    stored = tmp_db.connection.execute(
        "SELECT COUNT(*) AS n FROM datasheet_tables WHERE doc_sha256 = ? AND page_num = 2",
        (sha,),
    ).fetchone()
    assert stored is not None and int(stored["n"]) == len(tables)

    # Force fragmented/empty pdfplumber output to verify pymupdf.find_tables() fallback.
    def _empty_plumber(
        _pdf_bytes: bytes, _page_num: int
    ) -> list[tuple[list[list[str]], list[float] | None]]:
        return []

    monkeypatch.setattr(pdf_indexer, "_extract_tables_pdfplumber", _empty_plumber)
    fallback_tables = extract_page_tables(tmp_blobs, tmp_db, sha, [2], force_refresh=True)
    assert len(fallback_tables) >= 1
    assert fallback_tables[0].extractor == "pymupdf"
    assert any("18 mohm" in cell for row in fallback_tables[0].rows for cell in row)


def test_slice_datasheet_renders_png_and_flags_corrupted_cmap(
    tmp_path: Path, tmp_blobs: BlobStore, tmp_db: Database
) -> None:
    clean_pdf = _make_clean_datasheet_pdf(tmp_path / "clean.pdf")
    sha_clean, _, _ = fetch_datasheet(clean_pdf, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha_clean)

    sliced = slice_datasheet(tmp_db, tmp_blobs, sha_clean, [2], dpi=200)
    assert len(sliced.pages) == 1
    page2 = sliced.pages[0]
    assert page2.page_num == 2
    assert page2.has_corrupted_cmap is False
    assert page2.section_hint == "2 Electrical Characteristics"
    assert len(page2.tables) >= 1
    assert page2.png_sha256 is not None
    assert page2.png_path is not None
    assert page2.png_dpi == 200

    png_bytes = tmp_blobs.read_bytes(page2.png_sha256)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    blob_row = tmp_db.connection.execute(
        "SELECT media_type FROM blobs WHERE sha256 = ?", (page2.png_sha256,)
    ).fetchone()
    assert blob_row is not None and blob_row["media_type"] == "image/png"

    # Corrupted CMap PDF flags page 2 and emits CORRUPTED_PDF_CMAP warning.
    corrupt_pdf = _make_corrupted_cmap_pdf(tmp_path / "corrupt.pdf")
    sha_corrupt, _, _ = fetch_datasheet(corrupt_pdf, tmp_blobs, db=tmp_db)
    idx_corrupt = index_datasheet(tmp_db, tmp_blobs, sha_corrupt)
    assert idx_corrupt.has_corrupted_cmap is True
    assert idx_corrupt.corrupted_pages == [2]

    loc_corrupt = locate_in_datasheet(tmp_db, sha_corrupt, "RDS(on)")
    assert loc_corrupt.has_corrupted_cmap is True
    assert any(CORRUPTED_PDF_CMAP_FLAG in w for w in loc_corrupt.warnings)

    slice_corrupt = slice_datasheet(tmp_db, tmp_blobs, sha_corrupt, [2], dpi=200)
    assert slice_corrupt.has_corrupted_cmap is True
    assert slice_corrupt.pages[0].has_corrupted_cmap is True
    assert slice_corrupt.pages[0].png_sha256 is not None
    assert any(CORRUPTED_PDF_CMAP_FLAG in w for w in slice_corrupt.warnings)


def test_parse_page_spec() -> None:
    assert parse_page_spec("1,3-5,7") == [1, 3, 4, 5, 7]
    assert parse_page_spec("2") == [2]
    assert parse_page_spec("1-3", max_page=5, max_pages=10) == [1, 2, 3]
    with pytest.raises(ValueError):
        parse_page_spec("")
    with pytest.raises(ValueError):
        parse_page_spec("5-2")
    with pytest.raises(ValueError):
        parse_page_spec("abc")
    with pytest.raises(ValueError, match="exceeds maximum page"):
        parse_page_spec("1-6", max_page=5)
    with pytest.raises(ValueError, match="exceeding limit"):
        parse_page_spec("1-10", max_pages=5)
    with pytest.raises(ValueError, match="more than 5"):
        parse_page_spec("1,2,3,4,5,6", max_pages=5)


def test_parse_page_spec_huge_range_fails_fast_o1() -> None:
    """P2-A4: 1-2000000000 must fail instantaneously before range() expansion."""
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="exceeding limit"):
        parse_page_spec("1-2000000000")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.2


def test_slice_invalid_dpi_page_cap_and_page_out_of_range(
    tmp_path: Path, tmp_blobs: BlobStore, tmp_db: Database
) -> None:
    clean_pdf = _make_clean_datasheet_pdf(tmp_path / "bounds.pdf")
    sha, _, _ = fetch_datasheet(clean_pdf, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    with pytest.raises(ValueError, match="dpi"):
        slice_datasheet(tmp_db, tmp_blobs, sha, [1], dpi=10)
    with pytest.raises(ValueError, match="out of range"):
        slice_datasheet(tmp_db, tmp_blobs, sha, [99])
    # P2-A4: enforce slice page cap (default 20).
    too_many = list(range(1, DEFAULT_MAX_SLICE_PAGES + 2))
    with pytest.raises(ValueError, match=f"maximum allowed is {DEFAULT_MAX_SLICE_PAGES}"):
        slice_datasheet(tmp_db, tmp_blobs, sha, too_many)


def test_fu023_docling_auto_warning_sanitizes_paths_and_internals(
    tmp_path: Path,
    tmp_blobs: BlobStore,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FU-023: Auto Docling fallback warning includes exception class & strips abs/temp paths."""
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "sanitize.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    monkeypatch.setattr(pdf_indexer, "_extract_tables_pdfplumber", lambda _b, _p: [])
    monkeypatch.setattr(pdf_indexer, "_extract_tables_pymupdf", lambda _b, _p: [])
    monkeypatch.setattr(pdf_indexer, "is_docling_available", lambda: True)

    leaked_unix = "/var/folders/ab/cd/T/epf-docling-secret99/datasheet.pdf"
    leaked_home = "/Users/alice/private-nda/.epf/blobs/aa/secret.pdf"
    leaked_win = r"C:\Users\alice\AppData\Local\Temp\epf-docling-win\datasheet.pdf"
    leaked_uri = "file:///tmp/epf-docling-uri/datasheet.pdf"
    long_tail = "X" * 300

    class _LeakyConverter:
        def convert(self, path: str) -> Any:
            raise OSError(
                f"Parser crash on {path}\n"
                f"also saw {leaked_unix} and {leaked_home} and {leaked_win} and {leaked_uri} "
                f"{long_tail}"
            )

    fake_pkg = types.ModuleType("docling")
    fake_mod = types.ModuleType("docling.document_converter")
    fake_mod.DocumentConverter = _LeakyConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_mod)

    with caplog.at_level(logging.WARNING, logger="epf.silicon_truth.pdf_indexer"):
        sliced = slice_datasheet(
            tmp_db, tmp_blobs, sha, [1], render_png=False, table_backend="auto"
        )

    assert sliced.warnings
    warn = sliced.warnings[0]
    assert "OSError:" in warn
    assert "<path>" in warn
    for leaked in (
        leaked_unix,
        leaked_home,
        leaked_win,
        leaked_uri,
        "epf-docling-",
        "/Users/alice",
        "datasheet.pdf",
        "\n",
    ):
        assert leaked not in warn
    assert len(warn) < 280
    # Logger output must also be sanitized.
    assert any(
        "OSError:" in rec.message and "epf-docling-" not in rec.message for rec in caplog.records
    )


def test_render_pages_png_bytes_read_only(
    tmp_path: Path, tmp_blobs: BlobStore, tmp_db: Database
) -> None:
    pdf_path = _make_clean_datasheet_pdf(tmp_path / "render_ro.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    before_blobs = tmp_db.connection.execute("SELECT COUNT(*) AS n FROM blobs").fetchone()
    rendered = render_pages_png_bytes(tmp_blobs, sha, [1, 2], dpi=120)
    after_blobs = tmp_db.connection.execute("SELECT COUNT(*) AS n FROM blobs").fetchone()

    assert sorted(rendered.keys()) == [1, 2]
    assert all(raw.startswith(b"\x89PNG\r\n\x1a\n") for raw in rendered.values())
    assert before_blobs is not None and after_blobs is not None
    assert int(before_blobs["n"]) == int(after_blobs["n"])


def test_fu028_sanitize_docling_error_spaces_unicode_unc_and_url() -> None:
    exc = OSError(
        "Failed on /Users/john doe/secret.pdf and /Users/jöhn/priv.pdf "
        "and '/Users/jane doe/q.pdf' "
        r"and \\fileserver\share\nda\doc.pdf "
        "and C:\\Users\\john doe\\x.pdf "
        "see https://example.com/datasheet.pdf"
    )
    sanitized = pdf_indexer._sanitize_docling_error(exc)
    for leaked in (
        "john doe",
        "secret.pdf",
        "jöhn",
        "priv.pdf",
        "jane doe",
        "q.pdf",
        "fileserver",
        "nda",
        "doc.pdf",
        "x.pdf",
        "öhn",
    ):
        assert leaked not in sanitized
    assert "https://example.com/datasheet.pdf" in sanitized
