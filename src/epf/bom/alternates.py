"""Constraint-checked, PinMap-compared alternate part ranker (M5)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from epf.bom.models import (
    AlternateCandidateReport,
    AlternatesReport,
    BomLine,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    OpennessClass,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
    SourceTier,
    SpecClaim,
)
from epf.core.units import (
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
)
from epf.openness.gate import check_openness
from epf.openness.models import OpennessRiskFlag, get_policy
from epf.openness.store import OpennessStore
from epf.silicon_truth.pinmap_models import PinCompatibilityClass, PinMap
from epf.silicon_truth.pinmap_store import get_pinmap, list_pinmaps
from epf.silicon_truth.verify_symbol import diff_pinmaps
from epf.sourcing.base import (
    MissingCredentialsError,
    PartCandidate,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    SourcingError,
    SubstituteCandidate,
    UpstreamError,
)
from epf.sourcing.dedup import deduplicate_candidates
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.query import _load_active_claims, evaluate_part, parse_constraint

_FAMILY_STEM_RE = re.compile(r"^([A-Z]{2,}[0-9]{2,})")

_PCBA_TIER_PRIORITY: dict[PcbaTier, int] = {
    PcbaTier.BASIC: 3,
    PcbaTier.PREFERRED: 2,
    PcbaTier.EXTENDED: 1,
    PcbaTier.NONE: 0,
}

# Non-overlapping deterministic rank_score bands:
#   1. approved bonus (10,000)
#   2. verdict: PASS (4,000) > UNKNOWN_* (2,000) > FAIL (0)
#   3. PinCompatibilityClass: DROP_IN (900) > REPIN (600) > unverified (300) > RE_LAYOUT (0)
#   4. in-stock (+100) & PCBA tier: BASIC (+50) > PREFERRED (+30) > EXTENDED (+10) > NONE (0)
_APPROVED_BONUS = 10_000
_VERDICT_POINTS: dict[ConstraintVerdict, int] = {
    ConstraintVerdict.PASS: 4_000,
    ConstraintVerdict.UNKNOWN_SPEC: 2_000,
    ConstraintVerdict.UNKNOWN_OPENNESS: 2_000,
    ConstraintVerdict.FAIL: 0,
}
_PIN_COMPAT_POINTS: dict[PinCompatibilityClass | None, int] = {
    PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE: 900,
    PinCompatibilityClass.FOOTPRINT_COMPATIBLE_REPIN: 600,
    None: 300,
    PinCompatibilityClass.RE_LAYOUT: 0,
}
_PCBA_SCORE_POINTS: dict[PcbaTier, int] = {
    PcbaTier.BASIC: 50,
    PcbaTier.PREFERRED: 30,
    PcbaTier.EXTENDED: 10,
    PcbaTier.NONE: 0,
}


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _find_part_readonly(
    db: Database,
    mpn: str,
    manufacturer: str | None = None,
) -> CanonicalPart | None:
    if not _table_exists(db, "parts"):
        return None
    mpn_norm = normalize_mpn(mpn)
    if not mpn_norm:
        return None
    explicit_mfr_norm: str | None = None
    if manufacturer and manufacturer.strip():
        mfg_norm = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = mfg_norm if mfg_norm != "unknown" else None
        exact = db.find_part_by_mpn(mfg_norm, mpn_norm)
        if exact is not None:
            return exact
    if explicit_mfr_norm is not None:
        # Never silently fall back to a different known manufacturer's candidate.
        row = db.connection.execute(
            """
            SELECT * FROM parts
            WHERE (mpn_norm = ? OR UPPER(mpn_display) = UPPER(?))
              AND manufacturer_norm = 'unknown'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (mpn_norm, mpn.strip()),
        ).fetchone()
    else:
        row = db.connection.execute(
            """
            SELECT * FROM parts
            WHERE mpn_norm = ? OR UPPER(mpn_display) = UPPER(?)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (mpn_norm, mpn.strip()),
        ).fetchone()
    return db._row_to_part(row) if row is not None else None


def _load_offers_readonly(db: Database, part_id: str) -> list[DistributorOffer]:
    if not _table_exists(db, "distributor_offers"):
        return []
    return db.get_offers_for_part(part_id)


def _load_claims_readonly(db: Database, part: CanonicalPart) -> list[SpecClaim]:
    if not _table_exists(db, "spec_claims"):
        return []
    return _load_active_claims(db, part)


def _lookup_local_candidate(
    mpn: str,
    *,
    manufacturer: str | None = None,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
) -> PartCandidate | None:
    """Resolve a single part with offers & claims read-only across project/global/JLCPCB."""
    proj_part = (
        _find_part_readonly(project_db, mpn, manufacturer) if project_db is not None else None
    )
    glob_part = _find_part_readonly(global_db, mpn, manufacturer) if global_db is not None else None

    offers: list[DistributorOffer] = []
    claims: list[SpecClaim] = []
    seen_offers: set[tuple[str, str]] = set()
    seen_claims: set[str] = set()

    if proj_part is not None and project_db is not None:
        for o in _load_offers_readonly(project_db, proj_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in _load_claims_readonly(project_db, proj_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    if glob_part is not None and global_db is not None:
        for o in _load_offers_readonly(global_db, glob_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in _load_claims_readonly(global_db, glob_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    primary = proj_part or glob_part

    if jlcpcb_catalog is not None and jlcpcb_catalog.status().exists:
        explicit_mfr_norm: str | None = None
        if manufacturer and manufacturer.strip():
            cand_mfr = canonicalize_manufacturer(manufacturer)
            explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None
        jlc_hits = jlcpcb_catalog.lookup_by_mpn(
            normalize_mpn(mpn),
            manufacturer_norm=(canonicalize_manufacturer(manufacturer) if manufacturer else None),
        )
        if not jlc_hits and manufacturer:
            mpn_only = jlcpcb_catalog.lookup_by_mpn(normalize_mpn(mpn))
            jlc_hits = (
                [c for c in mpn_only if c.part.manufacturer_norm == "unknown"]
                if explicit_mfr_norm is not None
                else mpn_only
            )
        for cand in jlc_hits:
            if primary is None:
                primary = cand.part
            for o in cand.offers:
                key = (o.provider, o.distributor_sku)
                if key not in seen_offers:
                    seen_offers.add(key)
                    offers.append(o)
            for c in cand.claims:
                if c.claim_id not in seen_claims:
                    seen_claims.add(c.claim_id)
                    claims.append(c)

    if primary is None:
        return None
    return PartCandidate(part=primary, offers=offers, claims=claims)


def _lookup_pinmap_readonly(
    base_electrical_key: str,
    package_code: str | None,
    *,
    global_db: Database | None,
    project_db: Database | None,
) -> PinMap | None:
    valid_global = (
        global_db if global_db is not None and _table_exists(global_db, "pinmaps") else None
    )
    valid_proj = (
        project_db if project_db is not None and _table_exists(project_db, "pinmaps") else None
    )
    primary = valid_global if valid_global is not None else valid_proj
    if primary is None:
        return None
    overlay = valid_proj if valid_global is not None else None

    pkg = (package_code or "").strip()
    if pkg:
        found = get_pinmap(primary, base_electrical_key, pkg, project_db=overlay)
        if found is not None:
            return found

    all_pms = list_pinmaps(primary, base_electrical_key=base_electrical_key, project_db=overlay)
    if len(all_pms) == 1:
        return all_pms[0]
    return None


def _family_prefix_from_key(base_electrical_key: str) -> str | None:
    if ":" not in base_electrical_key:
        return None
    mfr_part, stem = base_electrical_key.split(":", 1)
    if not mfr_part or mfr_part == "unknown" or len(stem) < 4:
        return None
    match = _FAMILY_STEM_RE.match(stem.upper())
    if match:
        prefix = match.group(1)
        if len(prefix) >= 4:
            return f"{mfr_part}:{prefix}"
    return f"{mfr_part}:{stem[: min(len(stem), 6)]}"


def _query_kb_neighbors(
    db: Database,
    *,
    category: str | None,
    base_electrical_key: str | None,
    family_id: str | None,
    limit: int,
) -> list[PartCandidate]:
    if not _table_exists(db, "parts"):
        return []

    seen_ids: set[str] = set()
    parts: list[CanonicalPart] = []

    def _add_rows(rows: Sequence[Any]) -> None:
        for row in rows:
            part = db._row_to_part(row)
            if part.part_id not in seen_ids:
                seen_ids.add(part.part_id)
                parts.append(part)

    # 1. Exact same base_electrical_key (packaging variants) or family_id.
    if base_electrical_key:
        _add_rows(
            db.connection.execute(
                "SELECT * FROM parts WHERE base_electrical_key = ? ORDER BY mpn_norm ASC LIMIT ?",
                (base_electrical_key, limit),
            ).fetchall()
        )
        prefix = _family_prefix_from_key(base_electrical_key)
        if prefix is not None:
            _add_rows(
                db.connection.execute(
                    """
                    SELECT * FROM parts
                    WHERE base_electrical_key LIKE ?
                    ORDER BY mpn_norm ASC
                    LIMIT ?
                    """,
                    (f"{prefix}%", limit),
                ).fetchall()
            )

    if family_id:
        _add_rows(
            db.connection.execute(
                "SELECT * FROM parts WHERE family_id = ? ORDER BY mpn_norm ASC LIMIT ?",
                (family_id, limit),
            ).fetchall()
        )

    # 2. Same category parametric neighbors.
    if category:
        _add_rows(
            db.connection.execute(
                """
                SELECT * FROM parts
                WHERE LOWER(category) = LOWER(?)
                ORDER BY mpn_norm ASC
                LIMIT ?
                """,
                (category.strip(), limit * 3),
            ).fetchall()
        )

    return [
        PartCandidate(
            part=p,
            offers=_load_offers_readonly(db, p.part_id),
            claims=_load_claims_readonly(db, p),
        )
        for p in parts
    ]


def _candidate_from_substitute(
    provider_name: str,
    sub: SubstituteCandidate,
    *,
    fallback_category: str | None,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None,
) -> PartCandidate:
    existing = _lookup_local_candidate(
        sub.mpn_display,
        manufacturer=sub.manufacturer_norm,
        global_db=global_db,
        project_db=project_db,
        jlcpcb_catalog=jlcpcb_catalog,
    )
    if existing is not None:
        part = existing.part
        offers = list(existing.offers)
        claims = list(existing.claims)
    else:
        mfg_norm = canonicalize_manufacturer(sub.manufacturer_norm)
        mpn_norm = normalize_mpn(sub.mpn_norm or sub.mpn_display)
        part = CanonicalPart(
            manufacturer_norm=mfg_norm,
            manufacturer_display=sub.manufacturer_display or sub.manufacturer_norm,
            mpn_norm=mpn_norm,
            mpn_display=sub.mpn_display or mpn_norm,
            base_electrical_key=derive_base_electrical_key(mfg_norm, mpn_norm, fallback_category),
            category=fallback_category,
            description=sub.description,
        )
        offers = []
        claims = []

    seen_skus = {(o.provider, o.distributor_sku) for o in offers}
    price_breaks = (
        [PriceBreak(qty=1, unit_price=sub.unit_price, currency=sub.currency)]
        if sub.unit_price is not None
        else []
    )
    skus = sub.distributor_skus or [sub.mpn_norm]
    for sku in skus:
        key = (provider_name, sku)
        if key in seen_skus:
            continue
        seen_skus.add(key)
        offers.append(
            DistributorOffer(
                provider=provider_name,
                distributor_sku=sku,
                part_id=part.part_id,
                packaging_type=PackagingType.UNKNOWN,
                stock_qty=sub.quantity_available if sub.quantity_available is not None else 0,
                price_breaks=price_breaks,
                product_url=sub.product_url,
            )
        )

    return PartCandidate(part=part, offers=offers, claims=claims)


def _best_price_and_currency(offers: Sequence[DistributorOffer]) -> tuple[Decimal | None, str]:
    best_price: Decimal | None = None
    best_currency = "USD"
    for offer in offers:
        for pb in offer.price_breaks:
            if best_price is None or pb.unit_price < best_price:
                best_price = pb.unit_price
                best_currency = pb.currency
    return best_price, best_currency


def _best_pcba_tier(offers: Sequence[DistributorOffer]) -> PcbaTier:
    if not offers:
        return PcbaTier.NONE
    return max((o.pcba_tier for o in offers), key=lambda t: _PCBA_TIER_PRIORITY[t])


def _make_openness_checker(
    openness_store: OpennessStore | None,
) -> Any:
    def _check(part: CanonicalPart, policy: str) -> tuple[str, list[str]]:
        policy_obj = get_policy(policy)
        if openness_store is not None:
            res = check_openness(
                part.mpn_norm,
                store=openness_store,
                category=part.category,
                description=part.description,
                policy=policy_obj,
            )
            if res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS:
                alt = part.mpn_display.strip()
                if alt and alt.lower() != part.mpn_norm.lower():
                    res = check_openness(
                        alt,
                        store=openness_store,
                        category=part.category,
                        description=part.description,
                        policy=policy_obj,
                    )
            if (
                res.verdict != ConstraintVerdict.UNKNOWN_OPENNESS
                or part.openness_class_summary == OpennessClass.UNKNOWN
            ):
                return res.verdict.value, [f.value for f in res.risk_flags]

        # Fallback to cached openness_class_summary when store has no entry or is absent.
        oclass = part.openness_class_summary
        if oclass == OpennessClass.UNKNOWN:
            return (
                ConstraintVerdict.UNKNOWN_OPENNESS.value,
                [OpennessRiskFlag.UNKNOWN_OPENNESS.value],
            )
        if oclass == OpennessClass.NDA_LOCKED:
            return (
                ConstraintVerdict.FAIL.value,
                [OpennessRiskFlag.NDA_LOCKED_SILICON.value],
            )
        if oclass in policy_obj.allowed_classes:
            reasons = [f"openness_class={oclass.value}"]
            if oclass in policy_obj.warn_classes:
                reasons.append("VENDOR_BLOB_WARNING")
            return ConstraintVerdict.PASS.value, reasons
        return (
            ConstraintVerdict.FAIL.value,
            [OpennessRiskFlag.NO_MAINLINE_DRIVER.value],
        )

    return _check


def _compute_rank_score(
    *,
    approved: bool,
    verdict: ConstraintVerdict,
    pin_compatibility: PinCompatibilityClass | None,
    total_stock: int,
    pcba_tier: PcbaTier,
) -> int:
    score = 0
    if approved:
        score += _APPROVED_BONUS if verdict != ConstraintVerdict.FAIL else 500
    score += _VERDICT_POINTS[verdict]
    score += _PIN_COMPAT_POINTS[pin_compatibility]
    if total_stock > 0:
        score += 100
    score += _PCBA_SCORE_POINTS[pcba_tier]
    return score


def find_alternates(
    mpn: str,
    *,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    providers: Sequence[ProviderAdapter] | None = None,
    bom_line: BomLine | None = None,
    where: Sequence[str] = (),
    openness_policy: str | None = None,
    openness_db_path: Path | None = None,
    min_trust: SourceTier | None = None,
    limit: int = 10,
) -> AlternatesReport:
    """Discover, deduplicate, PinMap-compare, constraint-check, and rank alternate parts."""
    queried_mpn = mpn.strip()
    queried_mpn_norm = normalize_mpn(queried_mpn)
    bounded_limit = max(1, limit)
    parsed_constraints = [parse_constraint(expr) for expr in where]

    primary_cand = _lookup_local_candidate(
        queried_mpn,
        manufacturer=bom_line.manufacturer if bom_line is not None else None,
        global_db=global_db,
        project_db=project_db,
        jlcpcb_catalog=jlcpcb_catalog,
    )
    primary_part = primary_cand.part if primary_cand is not None else None
    primary_base_key = primary_part.base_electrical_key if primary_part is not None else None
    primary_pkg = (
        bom_line.package_code if bom_line is not None and bom_line.package_code else None
    ) or (primary_part.package_code if primary_part is not None else None)
    primary_category = (
        bom_line.category if bom_line is not None and bom_line.category else None
    ) or (primary_part.category if primary_part is not None else None)
    primary_mfr_norm = (
        primary_part.manufacturer_norm
        if primary_part is not None
        else (
            canonicalize_manufacturer(bom_line.manufacturer)
            if bom_line is not None and bom_line.manufacturer
            else None
        )
    )
    primary_is_project_nda = (bom_line is not None and bom_line.scope == Scope.PROJECT) or (
        primary_part is not None
        and (primary_part.scope == Scope.PROJECT or primary_part.is_custom_nda)
    )

    primary_pinmap: PinMap | None = None
    if primary_base_key is not None:
        primary_pinmap = _lookup_pinmap_readonly(
            primary_base_key,
            primary_pkg,
            global_db=global_db,
            project_db=project_db,
        )

    raw_candidates: list[PartCandidate] = []
    sources_by_part: dict[tuple[str, str], set[str]] = {}
    approved_specs: list[tuple[str, str | None]] = []
    warnings: list[str] = []
    degraded = False

    def _record_source(mpn_norm_val: str, mfr_norm_val: str | None, src_label: str) -> None:
        key = (normalize_mpn(mpn_norm_val), (mfr_norm_val or "").strip().lower())
        sources_by_part.setdefault(key, set()).add(src_label)

    def _is_approved_candidate(cand_mpn_keys: set[str], cand_mfr_norm: str) -> bool:
        for a_mpn, a_mfr in approved_specs:
            if a_mpn in cand_mpn_keys and (a_mfr is None or cand_mfr_norm in (a_mfr, "unknown")):
                return True
        return False

    # ------------------------------------------------------------------------
    # Source 1: bom_line.approved_alternates (flagged approved=True)
    # ------------------------------------------------------------------------
    if bom_line is not None:
        for alt_ref in bom_line.approved_alternates:
            alt_mpn_norm = normalize_mpn(alt_ref.mpn)
            if not alt_mpn_norm:
                continue
            alt_explicit_mfr: str | None = None
            if alt_ref.manufacturer and alt_ref.manufacturer.strip():
                cand_mfr = canonicalize_manufacturer(alt_ref.manufacturer)
                alt_explicit_mfr = cand_mfr if cand_mfr != "unknown" else None
            approved_specs.append((alt_mpn_norm, alt_explicit_mfr))
            resolved = _lookup_local_candidate(
                alt_ref.mpn,
                manufacturer=alt_ref.manufacturer,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_catalog,
            )
            _record_source(
                alt_mpn_norm,
                alt_explicit_mfr
                or (resolved.part.manufacturer_norm if resolved is not None else ""),
                "approved_alternate",
            )
            if resolved is not None:
                if resolved.part.package_code is None and alt_ref.package_code is not None:
                    resolved = resolved.model_copy(
                        update={
                            "part": resolved.part.model_copy(
                                update={"package_code": alt_ref.package_code}
                            )
                        }
                    )
                raw_candidates.append(resolved)
            else:
                mfg_disp = (alt_ref.manufacturer or "").strip()
                mfg_norm = canonicalize_manufacturer(mfg_disp) if mfg_disp else "unknown"
                raw_candidates.append(
                    PartCandidate(
                        part=CanonicalPart(
                            manufacturer_norm=mfg_norm,
                            manufacturer_display=mfg_disp or "unknown",
                            mpn_norm=alt_mpn_norm,
                            mpn_display=alt_ref.mpn.strip(),
                            base_electrical_key=derive_base_electrical_key(
                                mfg_norm, alt_mpn_norm, primary_category
                            ),
                            category=primary_category,
                            package_code=alt_ref.package_code,
                        )
                    )
                )

    # ------------------------------------------------------------------------
    # Source 2: Live provider get_substitutions(mpn) (never leaks NDA parts)
    # ------------------------------------------------------------------------
    if providers:
        if primary_is_project_nda:
            warnings.append(
                f"NDA_ISOLATION: Skipped live provider substitution calls for "
                f"project-scoped/NDA part {queried_mpn!r}."
            )
        else:
            for prov in providers:
                try:
                    sub_res = prov.get_substitutions(queried_mpn)
                except MissingCredentialsError as exc:
                    degraded = True
                    warnings.append(f"MISSING_CREDENTIALS ({prov.provider_name}): {exc}")
                    continue
                except QuotaExhaustedError as exc:
                    degraded = True
                    warnings.append(f"RATE_LIMIT_EXHAUSTED ({prov.provider_name}): {exc}")
                    continue
                except PartNotFoundError as exc:
                    degraded = True
                    warnings.append(f"PART_NOT_FOUND ({prov.provider_name}): {exc}")
                    continue
                except (UpstreamError, SourcingError, httpx.HTTPError) as exc:
                    degraded = True
                    warnings.append(f"UPSTREAM_ERROR ({prov.provider_name}): {exc}")
                    continue

                warnings.extend(sub_res.warnings)
                for sub in sub_res.substitutes:
                    cand = _candidate_from_substitute(
                        prov.provider_name,
                        sub,
                        fallback_category=primary_category,
                        global_db=global_db,
                        project_db=project_db,
                        jlcpcb_catalog=jlcpcb_catalog,
                    )
                    _record_source(
                        cand.part.mpn_norm, cand.part.manufacturer_norm, prov.provider_name
                    )
                    raw_candidates.append(cand)

    # ------------------------------------------------------------------------
    # Source 3: Local KB (global_db + project_db overlay) parametric neighbors
    # ------------------------------------------------------------------------
    neighbor_limit = max(bounded_limit * 3, 25)
    if project_db is not None:
        for cand in _query_kb_neighbors(
            project_db,
            category=primary_category,
            base_electrical_key=primary_base_key,
            family_id=primary_part.family_id if primary_part is not None else None,
            limit=neighbor_limit,
        ):
            _record_source(cand.part.mpn_norm, cand.part.manufacturer_norm, "project_kb")
            raw_candidates.append(cand)

    if global_db is not None:
        for cand in _query_kb_neighbors(
            global_db,
            category=primary_category,
            base_electrical_key=primary_base_key,
            family_id=primary_part.family_id if primary_part is not None else None,
            limit=neighbor_limit,
        ):
            _record_source(cand.part.mpn_norm, cand.part.manufacturer_norm, "local_kb")
            raw_candidates.append(cand)

    # ------------------------------------------------------------------------
    # Source 4: Offline JLCPCB/LCSC catalog neighbors (0 live API calls)
    # ------------------------------------------------------------------------
    if jlcpcb_catalog is not None:
        jlc_status = jlcpcb_catalog.status()
        if jlc_status.exists:
            warnings.extend(jlc_status.warnings)
            jlc_hits: list[PartCandidate] = []
            if primary_category:
                jlc_hits = jlcpcb_catalog.search(
                    query="",
                    category=primary_category,
                    package_code=primary_pkg,
                    in_stock_only=True,
                    limit=neighbor_limit,
                )
                if len(jlc_hits) < bounded_limit and primary_pkg is not None:
                    broader = jlcpcb_catalog.search(
                        query="",
                        category=primary_category,
                        in_stock_only=True,
                        limit=neighbor_limit,
                    )
                    seen_jlc = {c.part.part_id for c in jlc_hits}
                    jlc_hits.extend(c for c in broader if c.part.part_id not in seen_jlc)
            elif primary_base_key is not None and ":" in primary_base_key:
                stem = primary_base_key.split(":", 1)[1]
                if len(stem) >= 4:
                    jlc_hits = jlcpcb_catalog.search(
                        query=stem[: min(len(stem), 6)],
                        in_stock_only=True,
                        limit=neighbor_limit,
                    )

            for cand in jlc_hits:
                _record_source(cand.part.mpn_norm, cand.part.manufacturer_norm, "jlcpcb")
                local_extra = _lookup_local_candidate(
                    cand.part.mpn_display,
                    manufacturer=(
                        cand.part.manufacturer_norm
                        if cand.part.manufacturer_norm != "unknown"
                        else None
                    ),
                    global_db=global_db,
                    project_db=project_db,
                    jlcpcb_catalog=None,
                )
                if local_extra is not None:
                    raw_candidates.append(
                        cand.model_copy(
                            update={
                                "offers": [*cand.offers, *local_extra.offers],
                                "claims": [*cand.claims, *local_extra.claims],
                            }
                        )
                    )
                else:
                    raw_candidates.append(cand)

    # Deduplicate merged candidates strictly read-only (record_aliases=False).
    deduped = deduplicate_candidates(
        raw_candidates,
        db=global_db,
        record_aliases=False,
    )

    # Filter out the queried part itself.
    filtered: list[PartCandidate] = []
    for cand in deduped:
        cand_norms = {
            normalize_mpn(cand.part.mpn_norm),
            normalize_mpn(cand.part.mpn_display),
        }
        is_self = queried_mpn_norm in cand_norms and (
            primary_mfr_norm is None
            or primary_mfr_norm == "unknown"
            or cand.part.manufacturer_norm == primary_mfr_norm
            or cand.part.manufacturer_norm == "unknown"
        )
        if not is_self:
            filtered.append(cand)

    # Open read-only OpennessStore once if file exists.
    openness_store: OpennessStore | None = None
    if openness_db_path is not None and openness_db_path.is_file():
        openness_store = OpennessStore(openness_db_path, read_only=True)

    reports: list[AlternateCandidateReport] = []
    try:
        checker = _make_openness_checker(openness_store) if openness_policy else None

        for cand in filtered:
            part = cand.part
            pin_compat: PinCompatibilityClass | None = None
            pin_diff_summary: str | None = None

            if primary_pinmap is not None:
                cand_pinmap = _lookup_pinmap_readonly(
                    part.base_electrical_key,
                    part.package_code,
                    global_db=global_db,
                    project_db=project_db,
                )
                if cand_pinmap is not None:
                    diff = diff_pinmaps(primary_pinmap, cand_pinmap)
                    pin_compat = diff.compatibility
                    pin_diff_summary = diff.summary

            ev = evaluate_part(
                part,
                cand.claims,
                parsed_constraints,
                offers=cand.offers,
                min_trust=min_trust,
                openness_policy=openness_policy,
                openness_checker=checker,
            )

            best_price, currency = _best_price_and_currency(cand.offers)
            total_stock = sum(o.stock_qty for o in cand.offers)
            pcba_tier = _best_pcba_tier(cand.offers)
            cand_mpn_keys = {
                normalize_mpn(part.mpn_norm),
                normalize_mpn(part.mpn_display),
            }
            is_approved = _is_approved_candidate(cand_mpn_keys, part.manufacturer_norm)

            rank_score = _compute_rank_score(
                approved=is_approved,
                verdict=ev.verdict,
                pin_compatibility=pin_compat,
                total_stock=total_stock,
                pcba_tier=pcba_tier,
            )

            cand_mfr_key = (part.manufacturer_norm or "").strip().lower()
            recorded_sources: set[str] = set()
            for key in cand_mpn_keys:
                recorded_sources.update(sources_by_part.get((key, cand_mfr_key), set()))
                recorded_sources.update(sources_by_part.get((key, ""), set()))
            cand_sources = sorted(recorded_sources | {o.provider.lower() for o in cand.offers})

            reports.append(
                AlternateCandidateReport(
                    mpn=part.mpn_display,
                    mpn_norm=part.mpn_norm,
                    manufacturer_display=part.manufacturer_display,
                    manufacturer_norm=part.manufacturer_norm,
                    base_electrical_key=part.base_electrical_key,
                    sources=cand_sources,
                    pin_compatibility=pin_compat,
                    pin_diff_summary=pin_diff_summary,
                    verdict=ev.verdict,
                    openness_verdict=ev.openness_verdict,
                    openness_reasons=list(ev.openness_reasons),
                    best_unit_price=best_price,
                    currency=currency,
                    total_stock=total_stock,
                    pcba_tier=pcba_tier,
                    rank_score=rank_score,
                    approved=is_approved,
                    missing_attrs=list(ev.missing_attrs),
                    warnings=list(cand.warnings),
                )
            )
    finally:
        if openness_store is not None:
            openness_store.close()

    reports.sort(
        key=lambda r: (
            -r.rank_score,
            r.best_unit_price if r.best_unit_price is not None else Decimal("999999999"),
            r.mpn_norm,
            r.manufacturer_norm,
        )
    )

    return AlternatesReport(
        queried_mpn=queried_mpn,
        base_electrical_key=primary_base_key,
        package_code=primary_pkg,
        bom_line_id=bom_line.line_id if bom_line is not None else None,
        openness_policy=openness_policy,
        degraded=degraded,
        warnings=list(dict.fromkeys(warnings)),
        candidates=reports[:bounded_limit],
    )


__all__ = [
    "find_alternates",
]
