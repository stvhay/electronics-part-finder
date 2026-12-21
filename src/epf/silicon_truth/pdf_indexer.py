"""Tier-1 deterministic PDF fetcher, FTS5 indexer, locator, table extractor, and slicer."""

from __future__ import annotations

import hashlib
import io
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx
import orjson
import pdfplumber
import pymupdf
from pydantic import Field

from epf.core.blobs import BlobStore, validate_sha256
from epf.core.db import Database
from epf.core.models import EpfModel, Scope, new_id, utc_now
from epf.silicon_truth.docling_backend import (
    extract_tables_with_docling_pages,
    is_docling_available,
)
from epf.silicon_truth.pdf_normalize import (
    CORRUPTED_PDF_CMAP_FLAG,
    detect_corrupted_cmap,
    normalize_for_quote_match,
)
from epf.sourcing.jlcpcb import (
    JLCPCB_DATASHEET_HEADERS,
    requires_jlcpcb_datasheet_headers,
)

_logger = logging.getLogger(__name__)
_PDF_MAGIC = b"%PDF-"
_PAGE_RANGE_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")
_SANITIZE_FILE_URI_RE = re.compile(r"file://[^\s'\"<>)\]]+", re.IGNORECASE)
_SANITIZE_UNC_PATH_RE = re.compile(r"\\\\[^\s'\"<>)\]]+")
_SANITIZE_QUOTED_WIN_PATH_RE = re.compile(r"(['\"])[A-Za-z]:[\\/][^'\"]+\1")
_SANITIZE_SPACED_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/](?:Users|Temp|Program Files|ProgramData|Windows)[\\/]"
    r"[^\r\n'\"<>)\]]*?\.[A-Za-z0-9]{1,8}(?=[\s'\"<>)\]]|$)",
    re.IGNORECASE,
)
_SANITIZE_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"<>)\]]+")
_SANITIZE_QUOTED_POSIX_PATH_RE = re.compile(r"(['\"])/(?:[^'\"/\n]+/)*[^'\"/\n]+\1")
_SANITIZE_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s'\"<>)\]]*")
_SANITIZE_SPACED_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/(?:Users|home|tmp|var|private|opt|root)/"
    r"[^\r\n'\"<>)\]]*?\.[A-Za-z0-9]{1,8}(?=[\s'\"<>)\]]|$)"
)
_SANITIZE_UNIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/])/(?:[^\s/'\"<>)\]]+/)*[^\s/'\"<>)\]]+")
DEFAULT_MAX_PAGE_SPEC_PAGES = 50
DEFAULT_MAX_SLICE_PAGES = 20


def _sanitize_docling_error(exc: Exception, *, max_len: int = 160) -> str:
    """Return exception class + short path-stripped message so temp/abs paths never leak."""
    exc_name = type(exc).__name__
    raw = " ".join(str(exc).split())
    if not raw:
        return exc_name
    cleaned = _SANITIZE_FILE_URI_RE.sub("<path>", raw)
    cleaned = _SANITIZE_UNC_PATH_RE.sub("<path>", cleaned)
    cleaned = _SANITIZE_QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group(1)}<path>{m.group(1)}", cleaned)
    cleaned = _SANITIZE_SPACED_WIN_PATH_RE.sub("<path>", cleaned)
    cleaned = _SANITIZE_WIN_PATH_RE.sub("<path>", cleaned)
    cleaned = _SANITIZE_QUOTED_POSIX_PATH_RE.sub(
        lambda m: f"{m.group(1)}<path>{m.group(1)}", cleaned
    )
    cleaned = _SANITIZE_TILDE_PATH_RE.sub("<path>", cleaned)
    cleaned = _SANITIZE_SPACED_HOME_PATH_RE.sub("<path>", cleaned)
    cleaned = _SANITIZE_UNIX_ABS_PATH_RE.sub("<path>", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return f"{exc_name}: {cleaned}"


class DatasheetError(RuntimeError):
    """Base error for datasheet fetch, index, locate, or slice failures."""


class DatasheetFetchError(DatasheetError):
    """Raised when downloading or reading a datasheet PDF fails."""


class DatasheetNotIndexedError(DatasheetError):
    """Raised when an operation requires an indexed datasheet that is missing."""


class TocEntry(EpfModel):
    """Table-of-contents bookmark extracted from a PDF datasheet."""

    level: int = Field(ge=1)
    title: str
    page_num: int = Field(ge=1)


class IndexedDatasheet(EpfModel):
    """Metadata returned by ``index_datasheet``."""

    sha256: str
    part_id: str | None = None
    subject_key: str | None = None
    scope: Scope = Scope.GLOBAL
    source_url: str | None = None
    page_count: int = Field(ge=1)
    has_corrupted_cmap: bool = False
    corrupted_pages: list[int] = Field(default_factory=list)
    toc: list[TocEntry] = Field(default_factory=list)
    indexed_at: datetime
    already_indexed: bool = False
    warnings: list[str] = Field(default_factory=list)


class LocateHit(EpfModel):
    """Single FTS5 page hit returned by ``locate_in_datasheet``."""

    page_num: int = Field(ge=1)
    snippet: str
    score: float
    section_hint: str | None = None
    has_corrupted_cmap: bool = False
    warnings: list[str] = Field(default_factory=list)


class LocateResult(EpfModel):
    """Structured result of ``locate_in_datasheet``."""

    doc_sha256: str
    query: str
    hits: list[LocateHit] = Field(default_factory=list)
    toc_matches: list[TocEntry] = Field(default_factory=list)
    has_corrupted_cmap: bool = False
    warnings: list[str] = Field(default_factory=list)


class ExtractedTable(EpfModel):
    """Structured table extracted from a datasheet page."""

    table_id: str = Field(default_factory=new_id)
    doc_sha256: str
    page_num: int = Field(ge=1)
    table_index: int = Field(ge=0)
    extractor: str
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    bbox: list[float] | None = None


class SlicedPage(EpfModel):
    """Single sliced page with text, optional tables, and optional high-DPI PNG artifact."""

    page_num: int = Field(ge=1)
    raw_text: str
    norm_text: str
    section_hint: str | None = None
    has_corrupted_cmap: bool = False
    tables: list[ExtractedTable] = Field(default_factory=list)
    png_sha256: str | None = None
    png_path: str | None = None
    png_rel_path: str | None = None
    png_dpi: int | None = None
    warnings: list[str] = Field(default_factory=list)


class DatasheetSlice(EpfModel):
    """Result returned by ``slice_datasheet``."""

    doc_sha256: str
    pages: list[SlicedPage] = Field(default_factory=list)
    has_corrupted_cmap: bool = False
    warnings: list[str] = Field(default_factory=list)


@contextmanager
def _write_tx(db: Database) -> Iterator[None]:
    conn = db.connection
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def _open_pdf(pdf_bytes: bytes) -> Any:
    """Open PDF bytes via PyMuPDF behind an Any boundary for mypy --strict."""
    opener: Any = pymupdf.open
    try:
        return opener(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise DatasheetError(f"Failed to open PDF document: {exc}") from exc


def _assert_pdf_header(header: bytes, source_label: str) -> None:
    if _PDF_MAGIC not in header[:1024]:
        raise DatasheetFetchError(
            f"Source {source_label!r} does not appear to be a valid PDF (missing %PDF- header)."
        )


def parse_page_spec(
    spec: str,
    *,
    max_page: int | None = None,
    max_pages: int = DEFAULT_MAX_PAGE_SPEC_PAGES,
) -> list[int]:
    """Parse a 1-indexed page specification like ``'1,3-5,7'`` into sorted unique page numbers."""
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1, got {max_pages}")
    if max_page is not None and max_page < 1:
        raise ValueError(f"max_page must be >= 1, got {max_page}")

    pages: set[int] = set()
    parts = [part.strip() for part in spec.split(",") if part.strip()]
    if not parts:
        raise ValueError("Page specification must not be empty.")
    for part in parts:
        match = _PAGE_RANGE_RE.match(part)
        if not match:
            raise ValueError(f"Invalid page range segment: {part!r}")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) is not None else start
        if start < 1 or end < 1:
            raise ValueError(f"Page numbers must be >= 1, got {part!r}")
        if end < start:
            raise ValueError(f"Invalid descending page range: {part!r}")
        if max_page is not None and end > max_page:
            raise ValueError(f"Page {end} exceeds maximum page {max_page} in {part!r}")
        span_len = end - start + 1
        if span_len > max_pages:
            raise ValueError(
                f"Page range {part!r} requests {span_len} pages, exceeding limit of {max_pages}."
            )
        pages.update(range(start, end + 1))
        if len(pages) > max_pages:
            raise ValueError(f"Page specification requests more than {max_pages} unique pages.")
    return sorted(pages)


def fetch_datasheet(
    url_or_path: str | Path,
    blobs: BlobStore,
    client: httpx.Client | None = None,
    *,
    db: Database | None = None,
    scope: Scope = Scope.GLOBAL,
    pre_store_validator: Callable[[str], None] | None = None,
) -> tuple[str, int, str]:
    """Fetch an HTTP(S) or local PDF into ``blobs``, returning ``(sha256, size, rel_path)``."""
    raw_str = str(url_or_path).strip()
    is_http = not isinstance(url_or_path, Path) and raw_str.lower().startswith(
        ("http://", "https://")
    )

    if is_http:
        own_client = client is None
        http_client = (
            httpx.Client(follow_redirects=True, timeout=30.0) if client is None else client
        )
        try:
            req_headers = (
                dict(JLCPCB_DATASHEET_HEADERS)
                if requires_jlcpcb_datasheet_headers(raw_str)
                else None
            )
            response = http_client.get(raw_str, headers=req_headers)
            response.raise_for_status()
            data = response.content
        except httpx.HTTPError as exc:
            raise DatasheetFetchError(
                f"Failed to download datasheet from {raw_str}: {exc}"
            ) from exc
        finally:
            if own_client:
                http_client.close()

        _assert_pdf_header(data, raw_str)
        if pre_store_validator is not None:
            pre_store_validator(hashlib.sha256(data).hexdigest())
        record = blobs.put_bytes(data)
        source_url: str | None = raw_str
    else:
        if isinstance(url_or_path, Path):
            local_path = url_or_path.expanduser()
        elif raw_str.lower().startswith("file://"):
            local_path = Path(unquote(urlparse(raw_str).path)).expanduser()
        else:
            local_path = Path(raw_str).expanduser()

        if not local_path.is_file():
            raise DatasheetFetchError(f"Local datasheet file not found: {local_path}")
        with local_path.open("rb") as handle:
            head = handle.read(1024)
        _assert_pdf_header(head, str(local_path))
        if pre_store_validator is not None:
            hasher = hashlib.sha256()
            with local_path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    hasher.update(chunk)
            pre_store_validator(hasher.hexdigest())
        record = blobs.put_file(local_path)
        source_url = None

    if db is not None:
        db.register_blob(
            sha256=record.sha256,
            size_bytes=record.size_bytes,
            rel_path=record.rel_path,
            media_type="application/pdf",
            source_url=source_url,
            scope=scope,
        )

    return (record.sha256, record.size_bytes, record.rel_path)


def _toc_from_json(raw: str) -> list[TocEntry]:
    data = orjson.loads(raw)
    return [TocEntry.model_validate(item) for item in data]


def _section_hint_for_page(toc: list[TocEntry], page_num: int) -> str | None:
    hint: str | None = None
    for entry in toc:
        if entry.page_num <= page_num:
            hint = entry.title
        else:
            break
    return hint


def index_datasheet(
    db: Database,
    blobs: BlobStore,
    sha256: str,
    *,
    part_id: str | None = None,
    subject_key: str | None = None,
    scope: Scope = Scope.GLOBAL,
    source_url: str | None = None,
) -> IndexedDatasheet:
    """Extract TOC + per-page text with PyMuPDF and index atomically into Migration v2 tables."""
    digest = validate_sha256(sha256)

    existing = db.connection.execute(
        "SELECT * FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if existing is not None:
        # Idempotent: optionally backfill missing link metadata without re-indexing pages.
        new_part_id = existing["part_id"] if existing["part_id"] is not None else part_id
        new_subject = (
            existing["subject_key"] if existing["subject_key"] is not None else subject_key
        )
        new_url = existing["source_url"] if existing["source_url"] is not None else source_url
        if (
            new_part_id != existing["part_id"]
            or new_subject != existing["subject_key"]
            or new_url != existing["source_url"]
        ):
            with _write_tx(db):
                db.connection.execute(
                    """
                    UPDATE datasheet_documents
                    SET part_id = ?, subject_key = ?, source_url = ?
                    WHERE sha256 = ?
                    """,
                    (new_part_id, new_subject, new_url, digest),
                )

        existing_corrupt_pages = [int(p) for p in orjson.loads(existing["corrupted_pages_json"])]
        has_corrupt = bool(existing["has_corrupted_cmap"])
        warnings: list[str] = []
        if has_corrupt:
            warnings.append(
                f"{CORRUPTED_PDF_CMAP_FLAG}: corrupted CMap detected on pages "
                f"{existing_corrupt_pages}."
            )
        return IndexedDatasheet(
            sha256=digest,
            part_id=new_part_id,
            subject_key=new_subject,
            scope=Scope(existing["scope"]),
            source_url=new_url,
            page_count=int(existing["page_count"]),
            has_corrupted_cmap=has_corrupt,
            corrupted_pages=existing_corrupt_pages,
            toc=_toc_from_json(existing["toc_json"]),
            indexed_at=datetime.fromisoformat(existing["indexed_at"]),
            already_indexed=True,
            warnings=warnings,
        )

    pdf_bytes = blobs.read_bytes(digest)
    _assert_pdf_header(pdf_bytes, digest)
    rel_path = f"sha256/{digest[:2]}/{digest}"
    db.register_blob(
        sha256=digest,
        size_bytes=len(pdf_bytes),
        rel_path=rel_path,
        media_type="application/pdf",
        source_url=source_url,
        scope=scope,
    )

    doc = _open_pdf(pdf_bytes)
    try:
        page_count = len(doc)
        if page_count < 1:
            raise DatasheetError(f"PDF {digest} contains zero pages.")

        raw_toc = doc.get_toc() or []
        toc_entries: list[TocEntry] = []
        for item in raw_toc:
            if len(item) >= 3:
                level = max(1, int(item[0]))
                title = str(item[1]).strip()
                pnum = int(item[2])
                if title and 1 <= pnum <= page_count:
                    toc_entries.append(TocEntry(level=level, title=title, page_num=pnum))

        page_rows: list[tuple[str, int, str, str, int]] = []
        corrupted_pages: list[int] = []
        for idx in range(page_count):
            pnum = idx + 1
            raw_text = str(doc[idx].get_text("text") or "")
            norm_text = normalize_for_quote_match(raw_text)
            cmap = detect_corrupted_cmap(raw_text)
            if cmap.has_corrupted_cmap:
                corrupted_pages.append(pnum)
            page_rows.append((digest, pnum, raw_text, norm_text, int(cmap.has_corrupted_cmap)))
    finally:
        doc.close()

    has_corrupt = bool(corrupted_pages)
    indexed_at = utc_now()
    toc_payload = [entry.model_dump(mode="json") for entry in toc_entries]

    with _write_tx(db):
        db.connection.execute(
            """
            INSERT INTO datasheet_documents (
                sha256, part_id, subject_key, scope, source_url,
                page_count, has_corrupted_cmap, corrupted_pages_json,
                toc_json, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                part_id,
                subject_key,
                scope.value,
                source_url,
                page_count,
                int(has_corrupt),
                _dumps(corrupted_pages),
                _dumps(toc_payload),
                indexed_at.isoformat(),
            ),
        )
        db.connection.executemany(
            """
            INSERT INTO datasheet_pages (
                doc_sha256, page_num, raw_text, norm_text, has_corrupted_cmap
            ) VALUES (?, ?, ?, ?, ?)
            """,
            page_rows,
        )

    warnings = []
    if has_corrupt:
        warnings.append(
            f"{CORRUPTED_PDF_CMAP_FLAG}: corrupted CMap detected on pages {corrupted_pages}; "
            "use `epf datasheet slice --dpi 200` for visual verification."
        )

    return IndexedDatasheet(
        sha256=digest,
        part_id=part_id,
        subject_key=subject_key,
        scope=scope,
        source_url=source_url,
        page_count=page_count,
        has_corrupted_cmap=has_corrupt,
        corrupted_pages=corrupted_pages,
        toc=toc_entries,
        indexed_at=indexed_at,
        already_indexed=False,
        warnings=warnings,
    )


def _quote_fts_tokens(tokens: list[str], *, operator: str = " ") -> str:
    quoted = ['"' + tok.replace('"', '""') + '"' for tok in tokens if tok]
    if not quoted:
        return '""'
    return operator.join(quoted)


def _build_fts_queries(query: str) -> list[str]:
    norm = normalize_for_quote_match(query)
    raw_tokens = [tok.strip() for tok in query.split() if tok.strip()]
    norm_tokens = [tok.strip() for tok in norm.split() if tok.strip()]

    candidates: list[str] = []
    if norm_tokens:
        candidates.append(_quote_fts_tokens(norm_tokens, operator=" "))
    if raw_tokens:
        raw_q = _quote_fts_tokens(raw_tokens, operator=" ")
        if raw_q not in candidates:
            candidates.append(raw_q)
    if len(norm_tokens) > 1:
        or_q = _quote_fts_tokens(norm_tokens, operator=" OR ")
        if or_q not in candidates:
            candidates.append(or_q)
    return candidates


def locate_in_datasheet(
    db: Database,
    sha256: str,
    query: str,
    *,
    limit: int = 5,
) -> LocateResult:
    """Run safe quoted FTS5 search over ``datasheet_pages_fts`` with TOC hints and CMap warnings."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    digest = validate_sha256(sha256)

    doc_row = db.connection.execute(
        "SELECT * FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        raise DatasheetNotIndexedError(
            f"Datasheet {digest} is not indexed; run `epf datasheet index {digest}` first."
        )

    toc = _toc_from_json(doc_row["toc_json"])
    doc_corrupt = bool(doc_row["has_corrupted_cmap"])
    corrupted_pages = [int(p) for p in orjson.loads(doc_row["corrupted_pages_json"])]

    norm_query = normalize_for_quote_match(query)
    if not norm_query:
        raise ValueError("Search query must not be empty.")

    query_tokens = [tok for tok in norm_query.split() if tok]
    toc_matches = [
        entry
        for entry in toc
        if norm_query in normalize_for_quote_match(entry.title)
        or all(tok in normalize_for_quote_match(entry.title) for tok in query_tokens)
    ]

    rows: list[Any] = []
    for fts_q in _build_fts_queries(query):
        rows = db.connection.execute(
            """
            SELECT
                p.page_num,
                p.has_corrupted_cmap,
                snippet(datasheet_pages_fts, 3, '[', ']', '...', 24) AS snippet_text,
                bm25(datasheet_pages_fts) AS score
            FROM datasheet_pages_fts
            JOIN datasheet_pages p ON p.rowid = datasheet_pages_fts.rowid
            WHERE p.doc_sha256 = ?
              AND datasheet_pages_fts MATCH ?
            ORDER BY score ASC, p.page_num ASC
            LIMIT ?
            """,
            (digest, fts_q, limit),
        ).fetchall()
        if rows:
            break

    hits: list[LocateHit] = []
    for row in rows:
        pnum = int(row["page_num"])
        page_corrupt = bool(row["has_corrupted_cmap"])
        hit_warnings: list[str] = []
        if page_corrupt:
            hit_warnings.append(
                f"{CORRUPTED_PDF_CMAP_FLAG}: page {pnum} contains corrupted CMap bytes; "
                f"verify via `epf datasheet slice {digest} --pages {pnum} --dpi 200`."
            )
        hits.append(
            LocateHit(
                page_num=pnum,
                snippet=str(row["snippet_text"] or "").strip(),
                score=float(row["score"]),
                section_hint=_section_hint_for_page(toc, pnum),
                has_corrupted_cmap=page_corrupt,
                warnings=hit_warnings,
            )
        )

    warnings: list[str] = []
    if doc_corrupt:
        warnings.append(
            f"{CORRUPTED_PDF_CMAP_FLAG}: document has corrupted CMap glyphs on pages "
            f"{corrupted_pages}; text search may miss symbols on those pages."
        )

    return LocateResult(
        doc_sha256=digest,
        query=query,
        hits=hits,
        toc_matches=toc_matches,
        has_corrupted_cmap=doc_corrupt,
        warnings=warnings,
    )


def _clean_table_grid(raw_grid: list[list[str | None]]) -> list[list[str]]:
    cleaned: list[list[str]] = []
    for row in raw_grid:
        cells = ["" if cell is None else " ".join(str(cell).split()) for cell in row]
        if any(cells):
            cleaned.append(cells)
    return cleaned


def _is_fragmented_or_empty(tables: list[tuple[list[list[str]], list[float] | None]]) -> bool:
    """Detect empty or severely fragmented pdfplumber table grids (per Spike S2 §2.3)."""
    if not tables:
        return True
    non_empty = [grid for grid, _bbox in tables if len(grid) >= 2]
    if not non_empty:
        return True
    if len(tables) > 3:
        tiny = sum(1 for grid, _bbox in tables if len(grid) <= 2)
        if tiny >= len(tables) / 2:
            return True
    total_cells = sum(len(row) for grid, _ in tables for row in grid)
    empty_cells = sum(1 for grid, _ in tables for row in grid for cell in row if not cell)
    return bool(total_cells > 0 and (empty_cells / total_cells) > 0.65)


def _extract_tables_pdfplumber(
    pdf_bytes: bytes,
    page_num: int,
) -> list[tuple[list[list[str]], list[float] | None]]:
    out: list[tuple[list[list[str]], list[float] | None]] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[page_num - 1]
        found = page.find_tables() or []
        for tbl in found:
            raw_grid = tbl.extract() or []
            grid = _clean_table_grid(raw_grid)
            if grid:
                bbox = [round(float(v), 2) for v in tbl.bbox] if tbl.bbox else None
                out.append((grid, bbox))
    return out


def _extract_tables_pymupdf(
    pdf_bytes: bytes,
    page_num: int,
) -> list[tuple[list[list[str]], list[float] | None]]:
    out: list[tuple[list[list[str]], list[float] | None]] = []
    doc = _open_pdf(pdf_bytes)
    try:
        page = doc[page_num - 1]
        finder = page.find_tables()
        for tbl in finder.tables:
            raw_grid = tbl.extract() or []
            grid = _clean_table_grid(raw_grid)
            if grid:
                bbox = [round(float(v), 2) for v in tbl.bbox] if tbl.bbox else None
                out.append((grid, bbox))
    finally:
        doc.close()
    return out


def _table_quality_score(
    tables: list[tuple[list[list[str]], list[float] | None]],
) -> tuple[int, int]:
    """Higher tuple is better: more structured rows, fewer fragmented single-row pieces."""
    rows = sum(len(grid) for grid, _ in tables)
    fragments = sum(1 for grid, _ in tables if len(grid) <= 1)
    return (rows, -fragments)


TableBackend = Literal["auto", "pdfplumber", "docling"]
_VALID_TABLE_BACKENDS: frozenset[str] = frozenset({"auto", "pdfplumber", "docling"})


def _validate_table_backend(table_backend: str) -> TableBackend:
    if table_backend not in _VALID_TABLE_BACKENDS:
        raise ValueError(
            f"Invalid table_backend {table_backend!r}; "
            "expected one of 'auto', 'pdfplumber', 'docling'."
        )
    return table_backend  # type: ignore[return-value]


def extract_page_tables(
    blobs: BlobStore,
    db: Database,
    sha256: str,
    page_nums: list[int],
    *,
    force_refresh: bool = False,
    table_backend: Literal["auto", "pdfplumber", "docling"] = "auto",
    warnings_out: list[str] | None = None,
) -> list[ExtractedTable]:
    """Extract tables via pdfplumber/pymupdf with optional lazy Docling backend."""
    backend = _validate_table_backend(table_backend)
    digest = validate_sha256(sha256)
    unique_pages = sorted(set(page_nums))
    if not unique_pages:
        raise ValueError("page_nums must not be empty.")

    doc_row = db.connection.execute(
        "SELECT page_count FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        inferred_scope = (
            Scope.PROJECT
            if (db.path.parent.name == ".epf" and db.path.name == "local.sqlite")
            else Scope.GLOBAL
        )
        indexed = index_datasheet(db, blobs, digest, scope=inferred_scope)
        page_count = indexed.page_count
    else:
        page_count = int(doc_row["page_count"])

    for pnum in unique_pages:
        if pnum < 1 or pnum > page_count:
            raise ValueError(f"Page {pnum} out of range (1..{page_count}) for {digest}.")

    cached_by_page: dict[int, list[ExtractedTable]] = {}
    uncached_pages: list[int] = []

    for pnum in unique_pages:
        if not force_refresh:
            cached = db.connection.execute(
                """
                SELECT * FROM datasheet_tables
                WHERE doc_sha256 = ? AND page_num = ?
                ORDER BY table_index ASC
                """,
                (digest, pnum),
            ).fetchall()
            if cached and (
                backend == "auto" or all(str(row["extractor"]) == backend for row in cached)
            ):
                cached_by_page[pnum] = [
                    ExtractedTable(
                        table_id=str(row["table_id"]),
                        doc_sha256=str(row["doc_sha256"]),
                        page_num=int(row["page_num"]),
                        table_index=int(row["table_index"]),
                        extractor=str(row["extractor"]),
                        headers=[str(h) for h in orjson.loads(row["headers_json"])],
                        rows=[[str(c) for c in r] for r in orjson.loads(row["rows_json"])],
                        bbox=(
                            [float(v) for v in orjson.loads(row["bbox_json"])]
                            if row["bbox_json"] is not None
                            else None
                        ),
                    )
                    for row in cached
                ]
                continue
        uncached_pages.append(pnum)

    extracted_by_page: dict[int, list[ExtractedTable]] = {}
    if uncached_pages:
        pdf_bytes = blobs.read_bytes(digest)

        if backend == "docling":
            # Explicit Docling backend: convert once and propagate any errors directly.
            docling_by_page = extract_tables_with_docling_pages(
                pdf_bytes,
                digest,
                uncached_pages,
                total_pages=page_count,
                warnings_out=warnings_out,
            )
            for pnum in uncached_pages:
                extracted_by_page[pnum] = docling_by_page.get(pnum, [])
        else:
            chosen_by_page: dict[
                int, tuple[str, list[tuple[list[list[str]], list[float] | None]]]
            ] = {}
            docling_candidate_pages: list[int] = []

            for pnum in uncached_pages:
                plumber_tables = _extract_tables_pdfplumber(pdf_bytes, pnum)
                chosen_extractor = "pdfplumber"
                chosen_tables = plumber_tables

                if backend == "auto" and _is_fragmented_or_empty(plumber_tables):
                    mupdf_tables = _extract_tables_pymupdf(pdf_bytes, pnum)
                    if mupdf_tables and (
                        not plumber_tables
                        or _table_quality_score(mupdf_tables)
                        >= _table_quality_score(plumber_tables)
                    ):
                        chosen_extractor = "pymupdf"
                        chosen_tables = mupdf_tables

                    if _is_fragmented_or_empty(chosen_tables):
                        docling_candidate_pages.append(pnum)

                chosen_by_page[pnum] = (chosen_extractor, chosen_tables)

            docling_by_page = {}
            if docling_candidate_pages and is_docling_available():
                try:
                    docling_by_page = extract_tables_with_docling_pages(
                        pdf_bytes,
                        digest,
                        docling_candidate_pages,
                        total_pages=page_count,
                        warnings_out=warnings_out,
                    )
                except Exception as exc:
                    safe_detail = _sanitize_docling_error(exc)
                    warn_msg = (
                        f"Docling auto table extraction failed on page(s) "
                        f"{docling_candidate_pages}; retaining fallback tables "
                        f"({safe_detail})."
                    )
                    _logger.warning(warn_msg)
                    if warnings_out is not None:
                        warnings_out.append(warn_msg)
                    docling_by_page = {}

            for pnum in uncached_pages:
                chosen_extractor, chosen_tables = chosen_by_page[pnum]
                page_models: list[ExtractedTable] = []
                docling_models = docling_by_page.get(pnum) or []
                if docling_models:
                    docling_raw = [([m.headers, *m.rows], m.bbox) for m in docling_models]
                    if not chosen_tables or _table_quality_score(
                        docling_raw
                    ) > _table_quality_score(chosen_tables):
                        page_models = docling_models

                if not page_models:
                    for idx, (grid, bbox) in enumerate(chosen_tables):
                        headers = grid[0] if grid else []
                        data_rows = grid[1:] if len(grid) > 1 else []
                        page_models.append(
                            ExtractedTable(
                                doc_sha256=digest,
                                page_num=pnum,
                                table_index=idx,
                                extractor=chosen_extractor,
                                headers=headers,
                                rows=data_rows,
                                bbox=bbox,
                            )
                        )
                extracted_by_page[pnum] = page_models

        with _write_tx(db):
            for pnum in uncached_pages:
                db.connection.execute(
                    "DELETE FROM datasheet_tables WHERE doc_sha256 = ? AND page_num = ?",
                    (digest, pnum),
                )
                for tbl in extracted_by_page[pnum]:
                    db.connection.execute(
                        """
                        INSERT INTO datasheet_tables (
                            table_id, doc_sha256, page_num, table_index,
                            extractor, headers_json, rows_json, bbox_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tbl.table_id,
                            tbl.doc_sha256,
                            tbl.page_num,
                            tbl.table_index,
                            tbl.extractor,
                            _dumps(tbl.headers),
                            _dumps(tbl.rows),
                            _dumps(tbl.bbox) if tbl.bbox is not None else None,
                        ),
                    )

    results: list[ExtractedTable] = []
    for pnum in unique_pages:
        results.extend(cached_by_page.get(pnum) or extracted_by_page.get(pnum) or [])
    return results


def render_pages_png_bytes(
    blobs: BlobStore,
    sha256: str,
    page_nums: Sequence[int],
    *,
    dpi: int = 200,
) -> dict[int, bytes]:
    """Render selected 1-indexed datasheet pages to PNG bytes without DB or BlobStore writes."""
    if dpi < 72 or dpi > 600:
        raise ValueError(f"dpi must be between 72 and 600, got {dpi}")
    unique_pages = sorted(set(page_nums))
    if not unique_pages:
        return {}
    digest = validate_sha256(sha256)
    pdf_bytes = blobs.read_bytes(digest)
    doc = _open_pdf(pdf_bytes)
    try:
        page_count = len(doc)
        rendered: dict[int, bytes] = {}
        for pnum in unique_pages:
            if pnum < 1 or pnum > page_count:
                raise ValueError(f"Page {pnum} out of range (1..{page_count}) for {digest}.")
            pix = doc[pnum - 1].get_pixmap(dpi=dpi)
            rendered[pnum] = bytes(pix.tobytes("png"))
        return rendered
    finally:
        doc.close()


def slice_datasheet(
    db: Database,
    blobs: BlobStore,
    sha256: str,
    pages: list[int],
    *,
    dpi: int = 200,
    include_tables: bool = True,
    render_png: bool = True,
    max_pages: int = DEFAULT_MAX_SLICE_PAGES,
    scope: Scope | None = None,
    table_backend: Literal["auto", "pdfplumber", "docling"] = "auto",
) -> DatasheetSlice:
    """Slice text, extracted tables, and high-DPI PNG renders for targeted datasheet pages."""
    backend = _validate_table_backend(table_backend)
    if dpi < 72 or dpi > 600:
        raise ValueError(f"dpi must be between 72 and 600, got {dpi}")
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1, got {max_pages}")
    unique_pages = sorted(set(pages))
    if not unique_pages:
        raise ValueError("pages must not be empty.")
    if len(unique_pages) > max_pages:
        raise ValueError(
            f"Cannot slice {len(unique_pages)} pages at once; maximum allowed is {max_pages}."
        )

    digest = validate_sha256(sha256)
    doc_row = db.connection.execute(
        "SELECT * FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        inferred_scope = (
            scope
            if scope is not None
            else (
                Scope.PROJECT
                if (db.path.parent.name == ".epf" and db.path.name == "local.sqlite")
                else Scope.GLOBAL
            )
        )
        indexed = index_datasheet(db, blobs, digest, scope=inferred_scope)
        page_count = indexed.page_count
        doc_scope = indexed.scope
        toc = indexed.toc
    else:
        page_count = int(doc_row["page_count"])
        doc_scope = Scope(doc_row["scope"])
        toc = _toc_from_json(doc_row["toc_json"])

    for pnum in unique_pages:
        if pnum < 1 or pnum > page_count:
            raise ValueError(f"Page {pnum} out of range (1..{page_count}) for {digest}.")

    tables_by_page: dict[int, list[ExtractedTable]] = {p: [] for p in unique_pages}
    table_warnings: list[str] = []
    if include_tables:
        for tbl in extract_page_tables(
            blobs,
            db,
            digest,
            unique_pages,
            table_backend=backend,
            warnings_out=table_warnings,
        ):
            tables_by_page[tbl.page_num].append(tbl)

    png_by_page: dict[int, tuple[str, str, str]] = {}
    if render_png:
        pdf_bytes = blobs.read_bytes(digest)
        doc = _open_pdf(pdf_bytes)
        try:
            for pnum in unique_pages:
                pix = doc[pnum - 1].get_pixmap(dpi=dpi)
                png_bytes = bytes(pix.tobytes("png"))
                rec = blobs.put_bytes(png_bytes)
                db.register_blob(
                    sha256=rec.sha256,
                    size_bytes=rec.size_bytes,
                    rel_path=rec.rel_path,
                    media_type="image/png",
                    scope=doc_scope,
                )
                png_by_page[pnum] = (rec.sha256, str(rec.path), rec.rel_path)
        finally:
            doc.close()

    sliced_pages: list[SlicedPage] = []
    any_corrupt = False
    top_warnings: list[str] = list(table_warnings)

    for pnum in unique_pages:
        page_row = db.connection.execute(
            "SELECT raw_text, norm_text, has_corrupted_cmap FROM datasheet_pages "
            "WHERE doc_sha256 = ? AND page_num = ?",
            (digest, pnum),
        ).fetchone()
        if page_row is None:
            raise DatasheetNotIndexedError(
                f"Page {pnum} missing from datasheet_pages for {digest}."
            )
        page_corrupt = bool(page_row["has_corrupted_cmap"])
        page_warnings: list[str] = []
        if page_corrupt:
            any_corrupt = True
            msg = (
                f"{CORRUPTED_PDF_CMAP_FLAG}: page {pnum} has corrupted CMap glyphs; "
                "use the rendered high-DPI PNG crop for visual verification."
            )
            page_warnings.append(msg)
            top_warnings.append(msg)

        png_info = png_by_page.get(pnum)
        sliced_pages.append(
            SlicedPage(
                page_num=pnum,
                raw_text=str(page_row["raw_text"]),
                norm_text=str(page_row["norm_text"]),
                section_hint=_section_hint_for_page(toc, pnum),
                has_corrupted_cmap=page_corrupt,
                tables=tables_by_page[pnum],
                png_sha256=png_info[0] if png_info else None,
                png_path=png_info[1] if png_info else None,
                png_rel_path=png_info[2] if png_info else None,
                png_dpi=dpi if png_info else None,
                warnings=page_warnings,
            )
        )

    return DatasheetSlice(
        doc_sha256=digest,
        pages=sliced_pages,
        has_corrupted_cmap=any_corrupt,
        warnings=top_warnings,
    )
