"""Quote-verified SpecClaim service with 3-part anti-hallucination guard and scope merging."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import orjson
from pydantic import Field

from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.categories import (
    CATEGORY_PROFILES,
    InvariantViolation,
    check_physics_invariants,
    get_attr_tolerances,
)
from epf.core.db import Database
from epf.core.models import (
    ClaimGroup,
    EpfModel,
    Scope,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
    any_pair_disagrees,
    validate_spec_claim_payload,
)
from epf.core.units import (
    UnitParseError,
    canonical_conditions_json,
    normalize_conditions,
    parse_quantity,
)
from epf.silicon_truth.pdf_indexer import DatasheetError, index_datasheet
from epf.silicon_truth.pdf_normalize import (
    CORRUPTED_PDF_CMAP_FLAG,
    QuoteMatchResult,
    validate_quote_for_claim,
    verify_quote_on_page,
)

# Tier-2 `spec put` write-back API strictly accepts only datasheet or analytical tiers.
ALLOWED_SPEC_PUT_TIERS: frozenset[SourceTier] = frozenset(
    {
        SourceTier.DATASHEET_VERIFIED,
        SourceTier.DATASHEET_LLM_UNVERIFIED,
        SourceTier.ANALYTICAL_ESTIMATE,
    }
)

# Canonical SI units used across Layer-2 CATEGORY_PROFILES and Layer-3 extra_specs.
_CANONICAL_UNITS: frozenset[str] = frozenset(
    {
        "",
        "ohm",
        "F",
        "H",
        "V",
        "A",
        "W",
        "Hz",
        "bps",
        "m",
        "C",
        "C_per_W",
        "ppm_per_C",
        "pct",
        "ppm",
        "dB",
        "dBm",
        "s",
        "V/s",
        "V/sqrt(Hz)",
        "bytes",
    }
    | {attr.unit for profile in CATEGORY_PROFILES.values() for attr in profile.attributes.values()}
)

_STRICTLY_POSITIVE_ATTRS: frozenset[str] = frozenset(
    {
        "rds_on_ohm",
        "capacitance_j_f",
        "max_height_m",
        "length_m",
        "width_m",
    }
)


class SpecVerificationError(ValueError):
    """Structured error raised when a SpecClaim fails validation, physics, or quote checks."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}


class SpecPutItemResult(EpfModel):
    """Outcome for a single claim processed by ``SpecService.put_specs``."""

    claim: SpecClaim
    quote_match: QuoteMatchResult | None = None
    promoted_to_verified: bool = False
    downgraded: bool = False
    warnings: list[str] = Field(default_factory=list)
    enrich_hints: list[str] = Field(default_factory=list)


class SpecPutResult(EpfModel):
    """Aggregate result returned by ``SpecService.put_specs``."""

    items: list[SpecPutItemResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    enrich_hints: list[str] = Field(default_factory=list)
    has_conflicts: bool = False


def _normalize_claim_payload(claim: SpecClaim) -> SpecClaim:
    """Part 1 of the anti-hallucination guard: strict SI/Pydantic payload validation."""
    attr_key = claim.attr_key.strip().lower()
    if not attr_key:
        raise SpecVerificationError("INVALID_ATTR_KEY", "Claim attr_key must not be empty.")

    try:
        validate_spec_claim_payload(claim.value_type, claim.value_json, claim.conditions_json)
    except ValueError as exc:
        raise SpecVerificationError("INVALID_PAYLOAD", str(exc)) from exc

    try:
        norm_conditions = normalize_conditions(claim.conditions_json)
    except UnitParseError as exc:
        raise SpecVerificationError("INVALID_CONDITION", str(exc)) from exc

    value_json = dict(claim.value_json)
    if claim.value_type == ValueType.SCALAR:
        raw_unit = str(value_json["unit"]).strip()
        raw_val = value_json["value"]
        if raw_unit not in _CANONICAL_UNITS:
            try:
                parsed = parse_quantity(f"{raw_val} {raw_unit}")
            except UnitParseError as exc:
                raise SpecVerificationError(
                    "INVALID_UNIT",
                    f"Unsupported SI unit {raw_unit!r} for {attr_key}: {exc}",
                    details={"attr_key": attr_key, "unit": raw_unit},
                ) from exc
            value_json["value"] = parsed.value
            value_json["unit"] = parsed.unit
        else:
            value_json["unit"] = raw_unit
    elif claim.value_type == ValueType.RANGE and "unit" in value_json:
        raw_unit = str(value_json["unit"]).strip()
        if raw_unit not in _CANONICAL_UNITS:
            converted_unit: str | None = None
            for bound in ("min", "max"):
                if value_json.get(bound) is not None:
                    try:
                        parsed = parse_quantity(f"{value_json[bound]} {raw_unit}")
                    except UnitParseError as exc:
                        raise SpecVerificationError(
                            "INVALID_UNIT",
                            f"Unsupported SI unit {raw_unit!r} for {attr_key}: {exc}",
                            details={"attr_key": attr_key, "unit": raw_unit},
                        ) from exc
                    value_json[bound] = parsed.value
                    converted_unit = parsed.unit
            if converted_unit is not None:
                value_json["unit"] = converted_unit
        else:
            value_json["unit"] = raw_unit

    return claim.model_copy(
        update={
            "attr_key": attr_key,
            "value_json": value_json,
            "conditions_json": norm_conditions,
        }
    )


def _load_active_scalars_for_subject(
    db: Database,
    *,
    scope: Scope,
    subject_key: str,
    package_code: str | None,
) -> dict[str, float]:
    """Load effective active scalar values for physics-invariant cross-checks."""
    rows = db.connection.execute(
        """
        SELECT attr_key, value_type, value_json, source_tier, verification_status,
               confidence, created_at
        FROM spec_claims
        WHERE scope = ?
          AND subject_key = ?
          AND COALESCE(package_code, '') = ?
          AND superseded_by IS NULL
          AND value_type = 'scalar'
        """,
        (scope.value, subject_key, package_code or ""),
    ).fetchall()

    best: dict[str, tuple[tuple[int, int, float, str], float]] = {}
    for row in rows:
        val_data = orjson.loads(row["value_json"])
        raw_num = val_data.get("value")
        if isinstance(raw_num, bool) or not isinstance(raw_num, (int, float)):
            continue
        tier = SourceTier(row["source_tier"])
        vstat = VerificationStatus(row["verification_status"])
        sort_key = (tier.rank, vstat.rank, -float(row["confidence"]), str(row["created_at"]))
        attr = str(row["attr_key"])
        prev = best.get(attr)
        if prev is None or sort_key < prev[0]:
            best[attr] = (sort_key, float(raw_num))
    return {attr: val for attr, (_k, val) in best.items()}


def _check_claim_batch_physics(db: Database, claims: Sequence[SpecClaim]) -> None:
    """Part 2 of the anti-hallucination guard: deterministic EE physics/sanity invariants."""
    # Group incoming claims by (scope, subject_key, package_code).
    grouped: dict[tuple[Scope, str, str | None], list[SpecClaim]] = {}
    for claim in claims:
        key = (claim.scope, claim.subject_key, claim.package_code)
        grouped.setdefault(key, []).append(claim)

    all_violations: list[InvariantViolation] = []
    for (scope, subject_key, package_code), batch in grouped.items():
        base_scalars = _load_active_scalars_for_subject(
            db,
            scope=scope,
            subject_key=subject_key,
            package_code=package_code,
        )
        combined = dict(base_scalars)

        # Validate each individual claim against existing scalars and standalone rules first.
        for claim in batch:
            if claim.value_type == ValueType.SCALAR:
                num = float(claim.value_json["value"])
                if claim.attr_key in _STRICTLY_POSITIVE_ATTRS and num <= 0.0:
                    all_violations.append(
                        InvariantViolation(
                            rule=f"{claim.attr_key}_positive",
                            message=f"{claim.attr_key} ({num}) must be > 0",
                            attrs=(claim.attr_key,),
                        )
                    )
                single_map = dict(base_scalars)
                single_map[claim.attr_key] = num
                all_violations.extend(check_physics_invariants(single_map))
                combined[claim.attr_key] = num

        # Validate combined batch together (e.g., temp_min_c + temp_max_c submitted together).
        all_violations.extend(check_physics_invariants(combined))

    if all_violations:
        # Deduplicate violations deterministically by (rule, message).
        seen: set[tuple[str, str]] = set()
        unique: list[InvariantViolation] = []
        for violation in all_violations:
            sig = (violation.rule, violation.message)
            if sig not in seen:
                seen.add(sig)
                unique.append(violation)
        summary = "; ".join(v.message for v in unique)
        raise SpecVerificationError(
            "PHYSICS_INVARIANT_VIOLATION",
            f"Physics/EE invariant violation(s): {summary}",
            details={
                "violations": [
                    {"rule": v.rule, "message": v.message, "attrs": list(v.attrs)} for v in unique
                ]
            },
        )


def infer_db_scope(db: Database) -> Scope | None:
    """Infer target scope from standard KB database paths when not explicitly supplied."""
    name = db.path.name.lower()
    parent_name = db.path.parent.name.lower()
    if parent_name == ".epf" or name in {"local.sqlite", "project.sqlite"}:
        return Scope.PROJECT
    if name in {"kb.sqlite", "global.sqlite"}:
        return Scope.GLOBAL
    return None


# Backwards-compatibility alias for internal callers.
_infer_db_scope = infer_db_scope


def _sanitize_caller_claim(claim: SpecClaim, *, expected_scope: Scope | None) -> SpecClaim:
    """Enforce allowed Tier-2 source tiers, scope match, and strip caller verification_status."""
    if claim.source_tier not in ALLOWED_SPEC_PUT_TIERS:
        raise SpecVerificationError(
            "DISALLOWED_SOURCE_TIER",
            (
                f"spec put only accepts source_tier in "
                f"{sorted(t.value for t in ALLOWED_SPEC_PUT_TIERS)}; "
                f"got {claim.source_tier.value!r}."
            ),
            details={
                "subject_key": claim.subject_key,
                "attr_key": claim.attr_key,
                "source_tier": claim.source_tier.value,
                "allowed_tiers": sorted(t.value for t in ALLOWED_SPEC_PUT_TIERS),
            },
        )
    if expected_scope is not None and claim.scope != expected_scope:
        raise SpecVerificationError(
            "SCOPE_MISMATCH",
            (
                f"Claim scope {claim.scope.value!r} does not match target database scope "
                f"{expected_scope.value!r}."
            ),
            details={
                "subject_key": claim.subject_key,
                "attr_key": claim.attr_key,
                "claim_scope": claim.scope.value,
                "target_scope": expected_scope.value,
            },
        )
    return claim.model_copy(update={"verification_status": VerificationStatus.UNVERIFIED})


def _needs_quote_verification(claim: SpecClaim) -> bool:
    """Return True when a claim asserts datasheet provenance requiring quote verification.

    FU-010 contract:
    - ``datasheet_verified`` and ``datasheet_llm_unverified`` always undergo quote verification.
    - ``analytical_estimate`` WITHOUT ``source_doc_sha256`` bypasses quote verification and
      remains ``analytical_estimate`` / ``unverified`` (rejected if ``require_verified=True``).
    - ``analytical_estimate`` WITH ``source_doc_sha256`` explicitly cites a datasheet source:
      if the cited page text, substance, and value binding all verify cleanly, it is promoted
      to ``datasheet_verified`` / ``cross_checked``; otherwise it is downgraded to
      ``datasheet_llm_unverified`` / ``unverified`` (or rejected if ``require_verified=True``).
    """
    return (
        claim.source_tier in (SourceTier.DATASHEET_VERIFIED, SourceTier.DATASHEET_LLM_UNVERIFIED)
        or claim.source_ref.source_doc_sha256 is not None
    )


def _verify_single_claim_quote(
    claim: SpecClaim,
    *,
    db: Database,
    blobs: BlobStore,
    require_verified: bool,
) -> tuple[SpecClaim, QuoteMatchResult | None, bool, bool, list[str], list[str]]:
    """Part 3 of the anti-hallucination guard: verbatim quote check on cited PDF page."""
    if not _needs_quote_verification(claim):
        if require_verified:
            raise SpecVerificationError(
                "UNVERIFIED_SOURCE_TIER",
                (
                    f"Claim with source_tier={claim.source_tier.value!r} cannot satisfy "
                    "require_verified=True (must be quote-verified to datasheet_verified)."
                ),
                details={
                    "subject_key": claim.subject_key,
                    "attr_key": claim.attr_key,
                    "source_tier": claim.source_tier.value,
                },
            )
        return (claim, None, False, False, [], [])

    doc_sha = claim.source_ref.source_doc_sha256
    page_num = claim.source_ref.page_num
    quote = claim.verbatim_quote

    if not doc_sha or page_num is None or not quote or not quote.strip():
        msg = (
            "Datasheet claim is missing source_doc_sha256, page_num, or verbatim_quote; "
            "cannot promote to datasheet_verified."
        )
        hint = (
            f"Provide source_doc_sha256, page_num, and verbatim_quote from "
            f"`epf datasheet slice {claim.subject_key} --pages <page>`."
        )
        if require_verified:
            raise SpecVerificationError(
                "MISSING_QUOTE_CITATION",
                msg,
                details={"subject_key": claim.subject_key, "attr_key": claim.attr_key},
            )
        downgraded_claim = claim.model_copy(
            update={
                "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                "verification_status": VerificationStatus.UNVERIFIED,
            }
        )
        return (downgraded_claim, None, False, True, [msg], [hint])

    try:
        digest = validate_sha256(doc_sha)
    except BlobError as exc:
        if require_verified:
            raise SpecVerificationError("INVALID_DOC_SHA256", str(exc)) from exc
        downgraded_claim = claim.model_copy(
            update={
                "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                "verification_status": VerificationStatus.UNVERIFIED,
            }
        )
        return (downgraded_claim, None, False, True, [str(exc)], [])

    # Ensure PDF is indexed in db; auto-index from blobs if available.
    doc_row = db.connection.execute(
        "SELECT sha256, page_count FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        if blobs.exists(digest):
            try:
                index_datasheet(
                    db,
                    blobs,
                    digest,
                    subject_key=claim.subject_key,
                    scope=claim.scope,
                )
            except (BlobError, DatasheetError) as exc:
                if require_verified:
                    raise SpecVerificationError("DATASHEET_INDEX_ERROR", str(exc)) from exc
                downgraded_claim = claim.model_copy(
                    update={
                        "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                        "verification_status": VerificationStatus.UNVERIFIED,
                    }
                )
                return (downgraded_claim, None, False, True, [str(exc)], [])
        else:
            msg = f"Datasheet {digest} is not indexed and blob was not found in BlobStore."
            hint = (
                "Fetch and index the datasheet first via `epf datasheet fetch` "
                f"and `epf datasheet index {digest}`."
            )
            if require_verified:
                raise SpecVerificationError(
                    "DATASHEET_NOT_INDEXED",
                    msg,
                    details={"doc_sha256": digest, "page_num": page_num},
                )
            downgraded_claim = claim.model_copy(
                update={
                    "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                    "verification_status": VerificationStatus.UNVERIFIED,
                }
            )
            return (downgraded_claim, None, False, True, [msg], [hint])

    page_row = db.connection.execute(
        """
        SELECT raw_text, has_corrupted_cmap
        FROM datasheet_pages
        WHERE doc_sha256 = ? AND page_num = ?
        """,
        (digest, page_num),
    ).fetchone()
    if page_row is None:
        msg = f"Cited page {page_num} does not exist in indexed datasheet {digest}."
        if require_verified:
            raise SpecVerificationError(
                "INVALID_PAGE_NUM",
                msg,
                details={"doc_sha256": digest, "page_num": page_num},
            )
        downgraded_claim = claim.model_copy(
            update={
                "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                "verification_status": VerificationStatus.UNVERIFIED,
            }
        )
        return (downgraded_claim, None, False, True, [msg], [])

    raw_text = str(page_row["raw_text"])
    match = verify_quote_on_page(quote, raw_text)
    page_corrupt = bool(page_row["has_corrupted_cmap"]) or match.corrupted_cmap

    if match.matched and not page_corrupt:
        valid_quote, mismatch_reason = validate_quote_for_claim(claim, quote)
        if valid_quote:
            promoted = claim.model_copy(
                update={
                    "source_tier": SourceTier.DATASHEET_VERIFIED,
                    "verification_status": VerificationStatus.CROSS_CHECKED,
                }
            )
            return (promoted, match, True, False, [], [])

        warn_msg = mismatch_reason or (
            f"QUOTE_VALUE_MISMATCH: verbatim quote on page {page_num} of {digest} "
            "does not bind the claimed value; downgraded to datasheet_llm_unverified."
        )
        hint_msg = (
            f"Run `epf datasheet slice {claim.subject_key} --pages {page_num}` and submit a "
            "substantive verbatim_quote containing the claimed value."
        )
        if require_verified:
            raise SpecVerificationError(
                "QUOTE_VALUE_MISMATCH",
                warn_msg,
                details={
                    "doc_sha256": digest,
                    "page_num": page_num,
                    "match_mode": match.mode.value,
                    "corrupted_cmap": False,
                    "enrich_hint": hint_msg,
                },
            )
        downgraded_claim = claim.model_copy(
            update={
                "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
                "verification_status": VerificationStatus.UNVERIFIED,
            }
        )
        return (downgraded_claim, match, False, True, [warn_msg], [hint_msg])

    warnings: list[str] = []
    hints: list[str] = []
    if page_corrupt:
        code = CORRUPTED_PDF_CMAP_FLAG
        warn_msg = (
            f"{CORRUPTED_PDF_CMAP_FLAG}: page {page_num} of {digest} contains corrupted CMap "
            "glyphs; downgraded claim to datasheet_llm_unverified pending visual PNG verification."
        )
        hint_msg = (
            f"Run `epf datasheet slice {claim.subject_key} --pages {page_num} --dpi 200` "
            "to render a high-DPI PNG crop and confirm via `epf spec verify`."
        )
    else:
        code = "QUOTE_NOT_FOUND"
        warn_msg = (
            f"Verbatim quote did not match page {page_num} of {digest}; "
            "downgraded claim to datasheet_llm_unverified."
        )
        hint_msg = (
            f"Run `epf datasheet slice {claim.subject_key} --pages {page_num}` to inspect "
            "the page text and submit an exact verbatim_quote."
        )

    warnings.append(warn_msg)
    hints.append(hint_msg)

    if require_verified:
        raise SpecVerificationError(
            code,
            warn_msg,
            details={
                "doc_sha256": digest,
                "page_num": page_num,
                "match_mode": match.mode.value,
                "corrupted_cmap": page_corrupt,
                "enrich_hint": hint_msg,
            },
        )

    downgraded_claim = claim.model_copy(
        update={
            "source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED,
            "verification_status": VerificationStatus.UNVERIFIED,
        }
    )
    return (downgraded_claim, match, False, True, warnings, hints)


def _fetch_groups_from_db(
    db: Database,
    *,
    subject_key: str | None = None,
    attr_key: str | None = None,
    package_code: str | None = None,
    only_conflicted: bool = False,
) -> dict[tuple[str, str, str, str], ClaimGroup]:
    """Fetch grouped SpecClaims from a single SQLite database."""
    clauses: list[str] = []
    params: list[Any] = []
    if subject_key is not None:
        clauses.append("subject_key = ?")
        params.append(subject_key)
    if attr_key is not None:
        clauses.append("attr_key = ?")
        params.append(attr_key.strip().lower())
    if package_code is not None:
        clauses.append("COALESCE(package_code, '') = ?")
        params.append(package_code)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.connection.execute(
        f"""
        SELECT DISTINCT scope, subject_key, package_code, attr_key, conditions_json
        FROM spec_claims
        {where_sql}
        ORDER BY subject_key ASC, attr_key ASC, COALESCE(package_code, '') ASC, conditions_json ASC
        """,
        params,
    ).fetchall()

    groups: dict[tuple[str, str, str, str], ClaimGroup] = {}
    for row in rows:
        scope = Scope(row["scope"])
        subj = str(row["subject_key"])
        pkg = str(row["package_code"]) if row["package_code"] is not None else None
        attr = str(row["attr_key"])
        cond_str = str(row["conditions_json"])
        cond_dict = orjson.loads(cond_str)

        group = db.get_claim_group(
            subj,
            attr,
            scope=scope,
            conditions_json=cond_dict,
            package_code=pkg,
        )
        if only_conflicted and not group.has_conflict:
            continue
        key = (subj, pkg or "", attr, cond_str)
        groups[key] = group
    return groups


class SpecService:
    """Service layer for quote-verified SpecClaim ingestion, retrieval, and conflict resolution."""

    @staticmethod
    def prevalidate_claim(
        claim: SpecClaim,
        *,
        expected_scope: Scope | None = None,
    ) -> SpecClaim:
        """Run pre-physics tier/scope sanitization and SI payload normalization with zero DB I/O."""
        sanitized = _sanitize_caller_claim(claim, expected_scope=expected_scope)
        return _normalize_claim_payload(sanitized)

    @staticmethod
    def put_specs(
        claims: Sequence[SpecClaim],
        *,
        db: Database,
        blobs: BlobStore,
        require_verified: bool = False,
        category_id: str | None = None,
        target_scope: Scope | None = None,
    ) -> SpecPutResult:
        """Validate, physics-check, quote-verify, and persist a batch of SpecClaims."""
        if not claims:
            return SpecPutResult()

        expected_scope = target_scope if target_scope is not None else infer_db_scope(db)
        # Part 1: Caller tier/scope sanitization + strict SI / Pydantic payload normalization.
        normalized_claims = [
            SpecService.prevalidate_claim(c, expected_scope=expected_scope) for c in claims
        ]

        # Part 2: Deterministic EE physics / sanity invariants.
        _check_claim_batch_physics(db, normalized_claims)

        # Part 3: Verbatim quote verification on cited PDF pages (all checked before writing).
        prepared: list[
            tuple[SpecClaim, QuoteMatchResult | None, bool, bool, list[str], list[str]]
        ] = [
            _verify_single_claim_quote(
                claim,
                db=db,
                blobs=blobs,
                require_verified=require_verified,
            )
            for claim in normalized_claims
        ]

        # Persist validated claims using category-aware tolerances so conflicts retain cleanly.
        items: list[SpecPutItemResult] = []
        top_warnings: list[str] = []
        top_hints: list[str] = []
        any_conflict = False

        for processed, match, promoted, downgraded, warns, hints in prepared:
            rel_tol, abs_tol = get_attr_tolerances(processed.attr_key, category_id=category_id)
            stored = db.insert_claim(processed, rel_tol=rel_tol, abs_tol=abs_tol)
            if stored.has_conflict:
                any_conflict = True
            items.append(
                SpecPutItemResult(
                    claim=stored,
                    quote_match=match,
                    promoted_to_verified=promoted,
                    downgraded=downgraded,
                    warnings=warns,
                    enrich_hints=hints,
                )
            )
            top_warnings.extend(warns)
            top_hints.extend(hints)

        return SpecPutResult(
            items=items,
            warnings=top_warnings,
            enrich_hints=top_hints,
            has_conflicts=any_conflict,
        )

    @staticmethod
    def get_specs(
        subject_key: str,
        *,
        global_db: Database | None = None,
        project_db: Database | None = None,
        attr_key: str | None = None,
        package_code: str | None = None,
    ) -> list[ClaimGroup]:
        """Return merged ClaimGroups for ``subject_key`` (``project_local`` over ``global_kb``)."""
        merged: dict[tuple[str, str, str, str], ClaimGroup] = (
            _fetch_groups_from_db(
                global_db,
                subject_key=subject_key,
                attr_key=attr_key,
                package_code=package_code,
            )
            if global_db is not None
            else {}
        )
        if project_db is not None:
            proj_groups = _fetch_groups_from_db(
                project_db,
                subject_key=subject_key,
                attr_key=attr_key,
                package_code=package_code,
            )
            for key, group in proj_groups.items():
                if group.active_claims or key not in merged:
                    merged[key] = group

        return [merged[key] for key in sorted(merged.keys())]

    @staticmethod
    def verify_spec(
        db: Database,
        accepted_claim_id: str,
        *,
        reject_ids: list[str] | None = None,
        note: str | None = None,
    ) -> ClaimGroup:
        """Accept ``accepted_claim_id`` and supersede conflicting siblings while keeping history."""
        return db.resolve_claim(accepted_claim_id, note=note, reject_ids=reject_ids)

    @staticmethod
    def reject_spec(
        db: Database,
        rejected_claim_id: str,
        *,
        note: str | None = None,
    ) -> ClaimGroup:
        """Mark a single active claim as superseded/rejected while preserving audit history."""
        claim = db.get_claim(rejected_claim_id)
        if claim is None:
            raise ValueError(f"Claim not found: {rejected_claim_id!r}")
        if not claim.is_active:
            raise ValueError(f"Claim is already superseded: {rejected_claim_id!r}")

        cond_str = canonical_conditions_json(claim.conditions_json)
        pkg_key = claim.package_code or ""
        rel_tol, abs_tol = get_attr_tolerances(claim.attr_key)

        conn = db.connection
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Self-reference satisfies FK constraint while marking claim inactive & keeping history.
            conn.execute(
                """
                UPDATE spec_claims
                SET superseded_by = ?, has_conflict = 0, resolution_note = ?
                WHERE claim_id = ?
                """,
                (rejected_claim_id, note, rejected_claim_id),
            )
            rows = conn.execute(
                """
                SELECT claim_id FROM spec_claims
                WHERE scope = ?
                  AND subject_key = ?
                  AND COALESCE(package_code, '') = ?
                  AND attr_key = ?
                  AND conditions_json = ?
                  AND superseded_by IS NULL
                """,
                (claim.scope.value, claim.subject_key, pkg_key, claim.attr_key, cond_str),
            ).fetchall()
            remaining_ids = [str(r["claim_id"]) for r in rows]
            if remaining_ids:
                remaining_claims = [
                    c for cid in remaining_ids if (c := db.get_claim(cid)) is not None
                ]
                still_conflict = any_pair_disagrees(
                    remaining_claims, rel_tol=rel_tol, abs_tol=abs_tol
                )
                placeholders = ",".join("?" for _ in remaining_ids)
                conn.execute(
                    f"UPDATE spec_claims SET has_conflict = ? WHERE claim_id IN ({placeholders})",
                    [int(still_conflict), *remaining_ids],
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        return db.get_claim_group(
            claim.subject_key,
            claim.attr_key,
            scope=claim.scope,
            conditions_json=claim.conditions_json,
            package_code=claim.package_code,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
        )

    @staticmethod
    def list_conflicts(
        global_db: Database | None,
        project_db: Database | None = None,
        subject_key: str | None = None,
    ) -> list[ClaimGroup]:
        """Return all active conflicted ClaimGroups across global and optional project overlay."""
        merged: dict[tuple[str, str, str, str], ClaimGroup] = (
            _fetch_groups_from_db(global_db, subject_key=subject_key)
            if global_db is not None
            else {}
        )
        if project_db is not None:
            proj_groups = _fetch_groups_from_db(project_db, subject_key=subject_key)
            for key, group in proj_groups.items():
                if group.active_claims or key not in merged:
                    merged[key] = group

        return [merged[key] for key in sorted(merged.keys()) if merged[key].has_conflict]
