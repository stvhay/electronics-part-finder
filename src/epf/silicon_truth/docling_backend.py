"""Optional lazy Docling PDF table extraction backend.

Install the optional dependency with:
    uv sync --extra docling

Zero top-level ``docling`` imports occur here so environments without the
``docling`` extra can import ``epf`` with no overhead or errors.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from epf.silicon_truth.pdf_indexer import ExtractedTable

_logger = logging.getLogger(__name__)

DOCLING_INSTALL_HINT = "uv sync --extra docling"


class DoclingNotAvailableError(RuntimeError):
    """Raised when the optional ``docling`` extra is requested but not installed."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or (
                "Optional Docling table extraction backend is not installed. "
                f"Install it with: {DOCLING_INSTALL_HINT}"
            )
        )


def is_docling_available() -> bool:
    """Return True if ``docling.document_converter`` can be located without importing it."""
    try:
        return importlib.util.find_spec("docling.document_converter") is not None
    except (ImportError, ValueError):
        return False


def _clean_grid(raw_grid: list[list[Any]]) -> list[list[str]]:
    cleaned: list[list[str]] = []
    for row in raw_grid:
        cells = ["" if cell is None else " ".join(str(cell).split()) for cell in row]
        if any(cells):
            cleaned.append(cells)
    return cleaned


def _table_page_numbers(table: Any) -> set[int]:
    """Collect 1-indexed page numbers from a Docling table's provenance items, if present."""
    pages: set[int] = set()
    prov = getattr(table, "prov", None) or []
    for item in prov:
        pno = getattr(item, "page_no", None)
        if isinstance(pno, int) and pno >= 1:
            pages.add(pno)
    return pages


def _table_bbox(table: Any) -> list[float] | None:
    prov = getattr(table, "prov", None) or []
    for item in prov:
        bbox = getattr(item, "bbox", None)
        if bbox is None:
            continue
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                return [round(float(v), 2) for v in bbox]
            except (TypeError, ValueError):
                return None
        coords = [getattr(bbox, attr, None) for attr in ("l", "t", "r", "b")]
        if all(isinstance(v, (int, float)) for v in coords):
            return [round(float(v), 2) for v in coords]  # type: ignore[arg-type]
    return None


def _extract_grid_from_docling_table(table: Any, doc: Any) -> list[list[str]]:
    """Convert a Docling table object into a normalized 2D list of strings."""
    export_df = getattr(table, "export_to_dataframe", None)
    if callable(export_df):
        try:
            df = export_df(doc=doc)
        except TypeError:
            df = export_df()
        columns = getattr(df, "columns", None)
        values = getattr(df, "values", None)
        if columns is not None and values is not None:
            header_row = [str(c) for c in list(columns)]
            body_rows = [
                ["" if cell is None else str(cell) for cell in list(r)] for r in values.tolist()
            ]
            return _clean_grid([header_row, *body_rows])

    data = getattr(table, "data", None)
    if data is not None:
        raw_grid = getattr(data, "grid", None)
        if isinstance(raw_grid, list) and raw_grid:
            normalized_rows: list[list[Any]] = []
            for row in raw_grid:
                if isinstance(row, list):
                    normalized_rows.append(
                        [getattr(cell, "text", cell) if cell is not None else "" for cell in row]
                    )
            return _clean_grid(normalized_rows)

        cells = getattr(data, "table_cells", None)
        num_rows = getattr(data, "num_rows", 0)
        num_cols = getattr(data, "num_cols", 0)
        if (
            isinstance(cells, list)
            and cells
            and isinstance(num_rows, int)
            and isinstance(num_cols, int)
            and num_rows > 0
            and num_cols > 0
        ):
            grid = [["" for _ in range(num_cols)] for _ in range(num_rows)]
            for cell in cells:
                r = getattr(cell, "start_row_offset_idx", None)
                c = getattr(cell, "start_col_offset_idx", None)
                txt = getattr(cell, "text", "")
                if (
                    isinstance(r, int)
                    and isinstance(c, int)
                    and 0 <= r < num_rows
                    and 0 <= c < num_cols
                ):
                    grid[r][c] = "" if txt is None else str(txt)
            return _clean_grid(grid)

    return []


def _infer_doc_page_count(doc: Any) -> int | None:
    """Best-effort extraction of total page count from a Docling document object."""
    num_pages_attr = getattr(doc, "num_pages", None)
    if callable(num_pages_attr):
        try:
            val = num_pages_attr()
            if isinstance(val, int) and val >= 1:
                return val
        except Exception:
            pass
    elif isinstance(num_pages_attr, int) and num_pages_attr >= 1:
        return num_pages_attr
    doc_pages = getattr(doc, "pages", None)
    if isinstance(doc_pages, (dict, list, tuple)) and len(doc_pages) >= 1:
        return len(doc_pages)
    return None


def extract_tables_with_docling_pages(
    pdf_bytes: bytes,
    doc_sha256: str,
    page_nums: list[int],
    *,
    total_pages: int | None = None,
    warnings_out: list[str] | None = None,
) -> dict[int, list[ExtractedTable]]:
    """Extract tables across ``page_nums`` with a single lazy-imported Docling conversion.

    Provenance-less table rule:
        When a Docling table lacks ``prov`` page numbers, it is assigned to page 1 ONLY when
        the document is known to have a single page (``total_pages == 1``) or when total page
        count is unknown and the caller requested solely the page-1 fallback slot
        (``unique_pages == [1]``). For multi-page documents or multi-page/non-page-1 requests,
        unattributed tables are skipped cleanly with a logged warning rather than duplicated
        across every requested page.

    Security:
        Writes ``pdf_bytes`` into a private ``0700`` temporary directory (file mode ``0600``)
        and removes it automatically on exit.

    Raises:
        DoclingNotAvailableError: If ``docling`` is not installed in the active environment.
    """
    unique_pages = sorted(set(page_nums))
    if not unique_pages:
        raise ValueError("page_nums must not be empty.")
    for page_num in unique_pages:
        if page_num < 1:
            raise ValueError(f"page_num must be >= 1, got {page_num}")
    if total_pages is not None and total_pages < 1:
        raise ValueError(f"total_pages must be >= 1, got {total_pages}")

    try:
        converter_mod = importlib.import_module("docling.document_converter")
    except ImportError as exc:
        raise DoclingNotAvailableError() from exc

    converter_cls = getattr(converter_mod, "DocumentConverter", None)
    if converter_cls is None:
        raise DoclingNotAvailableError(
            "Imported docling.document_converter is missing DocumentConverter. "
            f"Reinstall with: {DOCLING_INSTALL_HINT}"
        )

    from epf.silicon_truth.pdf_indexer import ExtractedTable

    target_set = set(unique_pages)
    extracted: dict[int, list[ExtractedTable]] = {p: [] for p in unique_pages}

    with tempfile.TemporaryDirectory(prefix="epf-docling-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        tmp_path = Path(tmpdir) / "datasheet.pdf"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(pdf_bytes)

        converter = converter_cls()
        conv_result = converter.convert(str(tmp_path))
        doc = getattr(conv_result, "document", conv_result)
        raw_tables = getattr(doc, "tables", None) or []
        eff_total_pages = total_pages if total_pages is not None else _infer_doc_page_count(doc)

        for tbl_idx, raw_tbl in enumerate(raw_tables):
            pages = _table_page_numbers(raw_tbl)
            if pages:
                matched_pages = sorted(pages & target_set)
            elif (eff_total_pages == 1 and 1 in target_set) or (
                eff_total_pages is None and unique_pages == [1]
            ):
                matched_pages = [1]
            else:
                warn_msg = (
                    f"Skipping Docling table #{tbl_idx} without provenance page metadata "
                    f"(requested pages={unique_pages}, total_pages={eff_total_pages}); "
                    "avoiding multi-page duplication."
                )
                _logger.warning(warn_msg)
                if warnings_out is not None:
                    warnings_out.append(warn_msg)
                continue

            if not matched_pages:
                continue
            grid = _extract_grid_from_docling_table(raw_tbl, doc)
            if not grid:
                continue
            headers = grid[0]
            rows = grid[1:] if len(grid) > 1 else []
            bbox = _table_bbox(raw_tbl)
            for pnum in matched_pages:
                page_list = extracted[pnum]
                page_list.append(
                    ExtractedTable(
                        doc_sha256=doc_sha256,
                        page_num=pnum,
                        table_index=len(page_list),
                        extractor="docling",
                        headers=headers,
                        rows=rows,
                        bbox=bbox,
                    )
                )
        return extracted


def extract_tables_with_docling(
    pdf_bytes: bytes,
    doc_sha256: str,
    page_num: int,
    *,
    total_pages: int | None = None,
    warnings_out: list[str] | None = None,
) -> list[ExtractedTable]:
    """Extract tables for ``page_num`` using optional lazy-imported Docling.

    Raises:
        DoclingNotAvailableError: If ``docling`` is not installed in the active environment.
    """
    if page_num < 1:
        raise ValueError(f"page_num must be >= 1, got {page_num}")
    return extract_tables_with_docling_pages(
        pdf_bytes,
        doc_sha256,
        [page_num],
        total_pages=total_pages,
        warnings_out=warnings_out,
    )[page_num]
