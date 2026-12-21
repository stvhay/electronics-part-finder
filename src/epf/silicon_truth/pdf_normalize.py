"""Deterministic PDF text normalization, CMap corruption detection, and quote verification.

Implements the Spike S2 canonical normalization algorithm and CORRUPTED_PDF_CMAP guard
specified in docs/SPEC.md §5.3 and spikes/s2_silicon_truth/REPORT.md §3.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

from pydantic import Field

from epf.core.models import EpfModel

CORRUPTED_PDF_CMAP_FLAG = "CORRUPTED_PDF_CMAP"

# Zero-width characters and soft hyphens stripped prior to wrap repair and translation.
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad]")

# Repair wrapped slashes and hyphenated line breaks before collapsing whitespace.
SLASH_WRAP_RE = re.compile(r"/\s*\n\s*")
HYPHEN_WRAP_RE = re.compile(r"(?<=[A-Za-z0-9/])-\s*\n\s*(?=[A-Za-z0-9])")
WORD_HYPHEN_WRAP_RE = re.compile(r"(?<=[A-Za-z])-\s*\n\s*(?=[a-z])")
WS_RE = re.compile(r"\s+")

# Control bytes U+0000..U+001F excluding tab (\x09), LF (\x0a), CR (\x0d).
# Covers U+0001..U+001D missing-ToUnicode CMap bytes observed in Spike S2.
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
CID_ARTIFACT_RE = re.compile(r"\(cid:\d+\)")

# Explicit EE glyph normalization table applied before and after NFKC folding.
CHAR_MAP: dict[int, str] = str.maketrans(
    {
        # Micro / Mu variants -> 'u'
        "\u00b5": "u",  # MICRO SIGN
        "\u03bc": "u",  # GREEK SMALL LETTER MU
        "\uf06d": "u",  # Windows Symbol font PUA mu
        # Ohm / Omega variants -> 'ohm'
        "\u03a9": "ohm",  # GREEK CAPITAL LETTER OMEGA
        "\u2126": "ohm",  # OHM SIGN
        "\u03c9": "ohm",  # GREEK SMALL LETTER OMEGA
        # Degree & Celsius variants -> 'deg' / 'degC'
        "\u00b0": "deg",  # DEGREE SIGN
        "\uf0b0": "deg",  # Windows Symbol font PUA degree
        "\u2103": "degC",  # DEGREE CELSIUS ligature
        # Plus-minus variants -> '+-'
        "\u00b1": "+-",  # PLUS-MINUS SIGN
        "\uf0b1": "+-",  # Windows Symbol font PUA plus-minus
        # Frequency f-with-hook -> 'f'
        "\u0192": "f",  # LATIN SMALL LETTER F WITH HOOK
        # Dash and minus variants -> ASCII '-'
        "\u2010": "-",  # HYPHEN
        "\u2011": "-",  # NON-BREAKING HYPHEN
        "\u2012": "-",  # FIGURE DASH
        "\u2013": "-",  # EN DASH
        "\u2014": "-",  # EM DASH
        "\u2015": "-",  # HORIZONTAL BAR
        "\u2212": "-",  # MINUS SIGN
        # Common typographic ligatures (also folded by NFKC)
        "\ufb00": "ff",  # LATIN SMALL LIGATURE FF
        "\ufb01": "fi",  # LATIN SMALL LIGATURE FI
        "\ufb02": "fl",  # LATIN SMALL LIGATURE FL
        "\ufb03": "ffi",  # LATIN SMALL LIGATURE FFI
        "\ufb04": "ffl",  # LATIN SMALL LIGATURE FFL
        # Curly quotes -> ASCII quotes
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        # Non-breaking & thin spaces -> ASCII space
        "\u00a0": " ",
        "\u2009": " ",
        "\u202f": " ",
    }
)


class QuoteMatchMode(StrEnum):
    """Deterministic quote-verification outcome mode."""

    EXACT = "exact"
    NORMALIZED = "normalized"
    CORRUPTED_CMAP = "corrupted_cmap"
    NOT_FOUND = "not_found"


class CorruptedCmapReport(EpfModel):
    """Diagnostic report for PDF pages with missing/broken ToUnicode CMap glyphs."""

    has_corrupted_cmap: bool = False
    flag: str | None = None
    control_char_count: int = 0
    cid_artifact_count: int = 0
    sample_codepoints: list[str] = Field(default_factory=list)
    sample_cid_tokens: list[str] = Field(default_factory=list)
    warning: str | None = None


class QuoteMatchResult(EpfModel):
    """Result of deterministic quote verification against a single PDF page."""

    matched: bool
    mode: QuoteMatchMode
    normalized_quote: str
    matched_span: tuple[int, int] | None = None
    corrupted_cmap: bool = False
    warning: str | None = None
    enrich_hint: str | None = None


def _normalize_core(text: str, *, join_word_hyphens: bool = False) -> str:
    # 1. Strip zero-width characters and soft hyphens.
    cleaned = ZERO_WIDTH_RE.sub("", text)
    # 2. Normalize line endings and repair line wraps before collapsing newlines.
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = SLASH_WRAP_RE.sub("/", cleaned)
    if join_word_hyphens:
        cleaned = WORD_HYPHEN_WRAP_RE.sub("", cleaned)
    cleaned = HYPHEN_WRAP_RE.sub("-", cleaned)
    # 3. Apply explicit EE glyph translation before NFKC.
    cleaned = cleaned.translate(CHAR_MAP)
    # 4. NFKC compatibility folding (ligatures, superscripts, fullwidth glyphs).
    cleaned = unicodedata.normalize("NFKC", cleaned)
    # 5. Re-apply EE glyph map for any characters revealed by NFKC.
    cleaned = cleaned.translate(CHAR_MAP)
    # 6. Collapse whitespace and fold case.
    return WS_RE.sub(" ", cleaned).strip().lower()


def normalize_for_quote_match(text: str) -> str:
    """Apply canonical Spike S2 normalization for deterministic quote matching & indexing."""
    return _normalize_core(text, join_word_hyphens=False)


def detect_corrupted_cmap(raw_text: str) -> CorruptedCmapReport:
    """Detect ASCII control bytes (U+0001..U+001D, excl. whitespace) and ``(cid:N)`` artifacts."""
    ctrl_matches = CONTROL_CHAR_RE.findall(raw_text)
    cid_matches = CID_ARTIFACT_RE.findall(raw_text)

    if not ctrl_matches and not cid_matches:
        return CorruptedCmapReport(has_corrupted_cmap=False)

    unique_codepoints = sorted({f"U+{ord(ch):04X}" for ch in ctrl_matches})[:10]
    unique_cids = sorted(set(cid_matches))[:10]

    details: list[str] = []
    if ctrl_matches:
        details.append(f"{len(ctrl_matches)} control byte(s) ({', '.join(unique_codepoints)})")
    if cid_matches:
        details.append(f"{len(cid_matches)} CID token(s) ({', '.join(unique_cids)})")

    warning = (
        f"{CORRUPTED_PDF_CMAP_FLAG}: detected {' and '.join(details)}; "
        "verify affected specs visually via `epf datasheet slice --dpi 200`."
    )
    return CorruptedCmapReport(
        has_corrupted_cmap=True,
        flag=CORRUPTED_PDF_CMAP_FLAG,
        control_char_count=len(ctrl_matches),
        cid_artifact_count=len(cid_matches),
        sample_codepoints=unique_codepoints,
        sample_cid_tokens=unique_cids,
        warning=warning,
    )


def verify_quote_on_page(quote: str, page_raw_text: str) -> QuoteMatchResult:
    """Deterministically verify that ``quote`` appears on ``page_raw_text``."""
    cmap = detect_corrupted_cmap(page_raw_text)
    norm_quote = normalize_for_quote_match(quote)
    if not quote.strip() or not norm_quote:
        return QuoteMatchResult(
            matched=False,
            mode=QuoteMatchMode.NOT_FOUND,
            normalized_quote="",
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning="Verbatim quote must not be empty.",
        )

    # 1. Exact substring match in raw page text.
    exact_idx = page_raw_text.find(quote)
    if exact_idx != -1:
        return QuoteMatchResult(
            matched=True,
            mode=QuoteMatchMode.EXACT,
            normalized_quote=norm_quote,
            matched_span=(exact_idx, exact_idx + len(quote)),
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning=cmap.warning,
            enrich_hint=(
                "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                "`epf datasheet slice --dpi 200` to visually confirm."
                if cmap.has_corrupted_cmap
                else None
            ),
        )

    # 2. Canonical normalized substring match.
    norm_page = normalize_for_quote_match(page_raw_text)
    norm_idx = norm_page.find(norm_quote)
    if norm_idx != -1:
        return QuoteMatchResult(
            matched=True,
            mode=QuoteMatchMode.NORMALIZED,
            normalized_quote=norm_quote,
            matched_span=(norm_idx, norm_idx + len(norm_quote)),
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning=cmap.warning,
            enrich_hint=(
                "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                "`epf datasheet slice --dpi 200` to visually confirm."
                if cmap.has_corrupted_cmap
                else None
            ),
        )

    # 3. Line-break word-hyphenation join fallback (only when an actual -\n break exists).
    if WORD_HYPHEN_WRAP_RE.search(page_raw_text):
        dehyph_page = _normalize_core(page_raw_text, join_word_hyphens=True)
        dehyph_quote = _normalize_core(quote, join_word_hyphens=True)
        didx = dehyph_page.find(dehyph_quote)
        if didx != -1:
            return QuoteMatchResult(
                matched=True,
                mode=QuoteMatchMode.NORMALIZED,
                normalized_quote=dehyph_quote,
                matched_span=(didx, didx + len(dehyph_quote)),
                corrupted_cmap=cmap.has_corrupted_cmap,
                warning=cmap.warning,
                enrich_hint=(
                    "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                    "`epf datasheet slice --dpi 200` to visually confirm."
                    if cmap.has_corrupted_cmap
                    else None
                ),
            )

    # 4. Unmatched: classify corrupted CMap vs clean not_found.
    if cmap.has_corrupted_cmap:
        tokens = [tok for tok in norm_quote.split() if len(tok) >= 3]
        present = sum(1 for tok in tokens if tok in norm_page)
        overlap_note = (
            f" ({present}/{len(tokens)} tokens matched on page)"
            if tokens
            else ""
        )
        return QuoteMatchResult(
            matched=False,
            mode=QuoteMatchMode.CORRUPTED_CMAP,
            normalized_quote=norm_quote,
            corrupted_cmap=True,
            warning=(
                f"{CORRUPTED_PDF_CMAP_FLAG}: quote could not be text-verified due to corrupted "
                f"PDF CMap glyphs{overlap_note}."
            ),
            enrich_hint=(
                "Run `epf datasheet slice <mpn> --pages <page> --dpi 200` to inspect a high-DPI "
                "PNG crop and confirm via `epf spec verify`."
            ),
        )

    return QuoteMatchResult(
        matched=False,
        mode=QuoteMatchMode.NOT_FOUND,
        normalized_quote=norm_quote,
        corrupted_cmap=False,
        warning="Verbatim quote not found on cited page after deterministic normalization.",
        enrich_hint=(
            "Run `epf datasheet locate <mpn> <query>` or `epf datasheet slice <mpn> "
            "--pages <page>` to confirm the exact quote and page number."
        ),
    )
