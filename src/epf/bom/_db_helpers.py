"""Shared strictly read-only SQLite lookup helpers for BOM audit and alternates (M5)."""

from __future__ import annotations

from epf.core.db import Database
from epf.core.models import CanonicalPart, DistributorOffer, SpecClaim
from epf.core.units import canonicalize_manufacturer, normalize_mpn
from epf.silicon_truth.pinmap_models import PinMap
from epf.silicon_truth.pinmap_store import get_pinmap, list_pinmaps
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.query import _load_active_claims


def table_exists(db: Database, table_name: str) -> bool:
    """Return True if ``table_name`` exists in ``db``."""
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def find_part_readonly(
    db: Database,
    mpn: str,
    manufacturer: str | None = None,
) -> CanonicalPart | None:
    """Look up a ``CanonicalPart`` read-only without falling back across known manufacturers."""
    if not table_exists(db, "parts"):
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
        # Never silently fall back to a different known manufacturer's claims/offers.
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


def load_offers_readonly(db: Database, part_id: str) -> list[DistributorOffer]:
    """Return distributor offers for ``part_id`` if the table exists."""
    if not table_exists(db, "distributor_offers"):
        return []
    return db.get_offers_for_part(part_id)


def load_claims_readonly(db: Database, part: CanonicalPart) -> list[SpecClaim]:
    """Return active spec claims for ``part`` if the table exists."""
    if not table_exists(db, "spec_claims"):
        return []
    return _load_active_claims(db, part)


def collect_part_artifacts_readonly(
    mpn: str,
    *,
    manufacturer: str | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    preferred_lcsc: str | None = None,
) -> tuple[CanonicalPart | None, list[DistributorOffer], list[SpecClaim]]:
    """Collect deduplicated part, offers, and active claims strictly read-only.

    Callers control scope isolation by passing only the DBs permitted for the target line.
    When ``manufacturer`` resolves to a known manufacturer, ``preferred_lcsc`` and fallback
    catalog matches require both manufacturer compatibility and matching normalized MPN.
    """
    explicit_mfr_norm: str | None = None
    if manufacturer and manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None

    proj_part = (
        find_part_readonly(project_db, mpn, manufacturer) if project_db is not None else None
    )
    glob_part = find_part_readonly(global_db, mpn, manufacturer) if global_db is not None else None

    offers: list[DistributorOffer] = []
    claims: list[SpecClaim] = []
    seen_offers: set[tuple[str, str]] = set()
    seen_claims: set[str] = set()

    if proj_part is not None and project_db is not None:
        for o in load_offers_readonly(project_db, proj_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in load_claims_readonly(project_db, proj_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    if glob_part is not None and global_db is not None:
        for o in load_offers_readonly(global_db, glob_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in load_claims_readonly(global_db, glob_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    primary = proj_part or glob_part

    if jlcpcb_catalog is not None and jlcpcb_catalog.status().exists:
        jlc_hits = []
        mpn_norm = normalize_mpn(mpn)
        if preferred_lcsc:
            by_sku = jlcpcb_catalog.get_by_lcsc(preferred_lcsc)
            if (
                by_sku is not None
                and (
                    explicit_mfr_norm is None
                    or by_sku.part.manufacturer_norm in (explicit_mfr_norm, "unknown")
                )
                and (
                    normalize_mpn(by_sku.part.mpn_norm) == mpn_norm
                    or normalize_mpn(by_sku.part.mpn_display) == mpn_norm
                )
            ):
                jlc_hits.append(by_sku)
        if not jlc_hits:
            jlc_hits = jlcpcb_catalog.lookup_by_mpn(
                mpn_norm,
                manufacturer_norm=(
                    canonicalize_manufacturer(manufacturer) if manufacturer else None
                ),
            )
            if not jlc_hits and manufacturer:
                mpn_only = jlcpcb_catalog.lookup_by_mpn(mpn_norm)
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

    return primary, offers, claims


def lookup_pinmap_readonly(
    base_electrical_key: str,
    package_code: str | None,
    *,
    global_db: Database | None,
    project_db: Database | None,
) -> PinMap | None:
    """Resolve a PinMap strictly read-only across the provided DBs."""
    valid_global = (
        global_db if global_db is not None and table_exists(global_db, "pinmaps") else None
    )
    valid_proj = (
        project_db if project_db is not None and table_exists(project_db, "pinmaps") else None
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


__all__ = [
    "collect_part_artifacts_readonly",
    "find_part_readonly",
    "load_claims_readonly",
    "load_offers_readonly",
    "lookup_pinmap_readonly",
    "table_exists",
]
