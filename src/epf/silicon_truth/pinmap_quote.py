"""Shared PinMap verbatim-quote verification helper (used by CLI and MCP)."""

from __future__ import annotations

import re

from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.db import Database
from epf.core.models import Scope
from epf.silicon_truth.pdf_indexer import DatasheetError, index_datasheet
from epf.silicon_truth.pdf_normalize import normalize_for_quote_match, verify_quote_on_page

_MIN_PINMAP_QUOTE_NON_WS_CHARS = 8
_MIN_PINMAP_QUOTE_TOKENS = 2


def verify_pinmap_quote(
    db: Database,
    blobs: BlobStore,
    doc_sha: str,
    page_num: int,
    quote: str,
) -> bool:
    """Verify a PinMap verbatim quote against an indexed datasheet page (M2b <-> M2a hook)."""
    if page_num < 1:
        return False
    try:
        digest = validate_sha256(doc_sha)
    except BlobError:
        return False

    norm_quote = normalize_for_quote_match(quote)
    if (
        len(re.sub(r"\s+", "", norm_quote)) < _MIN_PINMAP_QUOTE_NON_WS_CHARS
        or len(re.findall(r"[a-z0-9]+", norm_quote)) < _MIN_PINMAP_QUOTE_TOKENS
    ):
        return False

    doc_row = db.connection.execute(
        "SELECT sha256 FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        if not blobs.exists(digest):
            return False
        try:
            inferred_scope = (
                Scope.PROJECT
                if (db.path.parent.name == ".epf" and db.path.name == "local.sqlite")
                else Scope.GLOBAL
            )
            index_datasheet(db, blobs, digest, scope=inferred_scope)
        except (BlobError, DatasheetError, RuntimeError, ValueError):
            return False

    page_row = db.connection.execute(
        """
        SELECT raw_text, has_corrupted_cmap
        FROM datasheet_pages
        WHERE doc_sha256 = ? AND page_num = ?
        """,
        (digest, page_num),
    ).fetchone()
    if page_row is None or bool(page_row["has_corrupted_cmap"]):
        return False

    match = verify_quote_on_page(quote, str(page_row["raw_text"]))
    return bool(match.matched and not match.corrupted_cmap)
