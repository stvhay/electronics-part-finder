"""Cross-provider MPN alias persistence and conservative candidate deduplication (M3)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime

from pydantic import Field

from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    EpfModel,
    LifecycleStatus,
    OpennessClass,
    Scope,
    SpecClaim,
    new_id,
    utc_now,
)
from epf.core.units import (
    canonical_conditions_json,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
)
from epf.sourcing.base import PartCandidate

MIN_UNKNOWN_MFR_MERGE_MPN_LEN = 6


class MpnAlias(EpfModel):
    """Cross-provider alias linking an orderable/vendor MPN pair to a canonical base key."""

    alias_id: str = Field(default_factory=new_id)
    alias_manufacturer_norm: str
    alias_mpn_norm: str
    canonical_part_id: str | None = None
    canonical_base_electrical_key: str
    provider: str | None = None
    reason: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    created_at: datetime = Field(default_factory=utc_now)


def upsert_mpn_alias(db: Database, alias: MpnAlias) -> MpnAlias:
    """Insert or update an ``mpn_aliases`` record inside an immediate write transaction."""
    mfr = (
        "unknown"
        if alias.alias_manufacturer_norm.strip().lower() in ("", "unknown")
        else canonicalize_manufacturer(alias.alias_manufacturer_norm)
    )
    mpn = normalize_mpn(alias.alias_mpn_norm)
    with db._write_tx():
        row = db.connection.execute(
            """
            INSERT INTO mpn_aliases (
                alias_id, alias_manufacturer_norm, alias_mpn_norm,
                canonical_part_id, canonical_base_electrical_key,
                provider, reason, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(
                alias_manufacturer_norm, alias_mpn_norm, canonical_base_electrical_key
            ) DO UPDATE SET
                canonical_part_id = COALESCE(
                    excluded.canonical_part_id, mpn_aliases.canonical_part_id
                ),
                provider = COALESCE(excluded.provider, mpn_aliases.provider),
                reason = excluded.reason,
                confidence = excluded.confidence
            RETURNING alias_id
            """,
            (
                alias.alias_id,
                mfr,
                mpn,
                alias.canonical_part_id,
                alias.canonical_base_electrical_key,
                alias.provider,
                alias.reason,
                alias.confidence,
                alias.created_at.isoformat(),
            ),
        ).fetchone()
    assert row is not None
    persisted_id = str(row["alias_id"])
    return alias.model_copy(
        update={
            "alias_id": persisted_id,
            "alias_manufacturer_norm": mfr,
            "alias_mpn_norm": mpn,
        }
    )


def lookup_mpn_aliases(
    db: Database,
    manufacturer_norm: str,
    mpn_norm: str,
) -> list[MpnAlias]:
    """Return matching ``mpn_aliases`` rows ordered by descending confidence."""
    mfr = (
        "unknown"
        if manufacturer_norm.strip().lower() in ("", "unknown")
        else canonicalize_manufacturer(manufacturer_norm)
    )
    mpn = normalize_mpn(mpn_norm)
    try:
        rows = db.connection.execute(
            """
            SELECT * FROM mpn_aliases
            WHERE alias_manufacturer_norm = ? AND alias_mpn_norm = ?
            ORDER BY confidence DESC, created_at ASC
            """,
            (mfr, mpn),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    result: list[MpnAlias] = []
    for row in rows:
        raw_dt = str(row["created_at"])
        dt_val = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=UTC)
        result.append(
            MpnAlias(
                alias_id=str(row["alias_id"]),
                alias_manufacturer_norm=str(row["alias_manufacturer_norm"]),
                alias_mpn_norm=str(row["alias_mpn_norm"]),
                canonical_part_id=(
                    str(row["canonical_part_id"]) if row["canonical_part_id"] is not None else None
                ),
                canonical_base_electrical_key=str(row["canonical_base_electrical_key"]),
                provider=str(row["provider"]) if row["provider"] is not None else None,
                reason=str(row["reason"]),
                confidence=float(row["confidence"]),
                created_at=dt_val,
            )
        )
    return result


def resolve_canonical_key(
    db: Database | None,
    manufacturer_norm: str,
    mpn_norm: str,
    *,
    category: str | None = None,
) -> str:
    """Resolve explicit ``mpn_aliases`` mapping or fall back to ``derive_base_electrical_key``."""
    mfr = (
        "unknown"
        if manufacturer_norm.strip().lower() in ("", "unknown")
        else canonicalize_manufacturer(manufacturer_norm)
    )
    mpn = normalize_mpn(mpn_norm)
    if db is not None:
        aliases = lookup_mpn_aliases(db, mfr, mpn)
        if aliases:
            return aliases[0].canonical_base_electrical_key
    return derive_base_electrical_key(mfr, mpn, category)


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _merge_part_fields(primary: CanonicalPart, secondary: CanonicalPart) -> CanonicalPart:
    """Merge non-null metadata from ``secondary`` into ``primary`` without losing NDA scope."""
    if primary.manufacturer_norm == "unknown" and secondary.manufacturer_norm != "unknown":
        primary, secondary = secondary, primary

    updates: dict[str, object] = {}
    for field in (
        "family_id",
        "category",
        "rohs_status",
        "reach_status",
        "aec_q_grade",
        "msl_level",
        "package_code",
        "length_m",
        "width_m",
        "max_height_m",
        "temp_min_c",
        "temp_max_c",
        "primary_datasheet_sha256",
        "primary_datasheet_url",
        "ecad_readiness_summary",
        "pinmap_status_summary",
        "description",
    ):
        if getattr(primary, field) is None and getattr(secondary, field) is not None:
            updates[field] = getattr(secondary, field)

    if not primary.manufacturer_display.strip() and secondary.manufacturer_display.strip():
        updates["manufacturer_display"] = secondary.manufacturer_display

    if (
        primary.lifecycle_status == LifecycleStatus.UNKNOWN
        and secondary.lifecycle_status != LifecycleStatus.UNKNOWN
    ):
        updates["lifecycle_status"] = secondary.lifecycle_status

    if secondary.openness_class_summary == OpennessClass.NDA_LOCKED:
        updates["openness_class_summary"] = OpennessClass.NDA_LOCKED
    elif (
        primary.openness_class_summary == OpennessClass.UNKNOWN
        and secondary.openness_class_summary != OpennessClass.UNKNOWN
    ):
        updates["openness_class_summary"] = secondary.openness_class_summary

    if secondary.is_custom_nda and not primary.is_custom_nda:
        updates["is_custom_nda"] = True
    if secondary.scope == Scope.PROJECT and primary.scope != Scope.PROJECT:
        updates["scope"] = Scope.PROJECT

    if primary.base_electrical_key.startswith("unknown:") and not (
        secondary.base_electrical_key.startswith("unknown:")
    ):
        updates["base_electrical_key"] = secondary.base_electrical_key

    return primary.model_copy(update=updates) if updates else primary


def _merge_offers(
    offers: Sequence[DistributorOffer],
    canonical_part_id: str,
) -> list[DistributorOffer]:
    """Deduplicate offers by ``(provider, distributor_sku)``, keeping freshest ``fetched_at``."""
    by_key: dict[tuple[str, str], DistributorOffer] = {}
    for offer in offers:
        key = (offer.provider, offer.distributor_sku)
        candidate = (
            offer
            if offer.part_id == canonical_part_id
            else offer.model_copy(update={"part_id": canonical_part_id})
        )
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = candidate
            continue
        cand_ts = _as_utc(candidate.fetched_at)
        exist_ts = _as_utc(existing.fetched_at)
        if cand_ts > exist_ts or (
            cand_ts == exist_ts
            and (len(candidate.price_breaks), candidate.stock_qty)
            > (len(existing.price_breaks), existing.stock_qty)
        ):
            by_key[key] = candidate
    return list(by_key.values())


def _merge_claims(claims: Sequence[SpecClaim]) -> list[SpecClaim]:
    """Deduplicate only identical active claims while preserving every conflicting claim."""
    seen_ids: set[str] = set()
    seen_sigs: set[tuple[object, ...]] = set()
    merged: list[SpecClaim] = []
    for claim in claims:
        if claim.claim_id in seen_ids:
            continue
        sig = (
            claim.scope.value,
            claim.attr_key,
            claim.package_code or "",
            canonical_conditions_json(claim.conditions_json),
            claim.source_tier.value,
            claim.extractor_id,
            claim.value_type.value,
            canonical_conditions_json(claim.value_json),
            claim.superseded_by or "",
        )
        if sig in seen_sigs:
            continue
        seen_ids.add(claim.claim_id)
        seen_sigs.add(sig)
        merged.append(claim)
    return merged


def _part_exists_in_db(db: Database, part_id: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM parts WHERE part_id = ? LIMIT 1",
        (part_id,),
    ).fetchone()
    return row is not None


def deduplicate_candidates(
    candidates: Sequence[PartCandidate],
    *,
    db: Database | None = None,
    record_aliases: bool = False,
) -> list[PartCandidate]:
    """Merge cross-provider candidates representing the same physical part.

    Rules:
    - Exact normalized ``(manufacturer_norm, mpn_norm)`` merges into one ``CanonicalPart``.
    - Explicit ``mpn_aliases`` entries in ``db`` merge matching aliases onto their
      ``canonical_base_electrical_key``.
    - An ``manufacturer_norm == "unknown"`` candidate merges into a known-manufacturer
      candidate with the exact same ``mpn_norm`` ONLY when ``len(mpn_norm) >= 6`` AND
      exactly ONE known manufacturer exists for that ``mpn_norm`` (never guesses across
      multiple vendors or merges short MPNs).
    - All disagreeing claims and provider offers are retained.
    """
    if not candidates:
        return []

    norm_pairs: list[tuple[str, str]] = []
    known_mfrs_by_mpn: dict[str, set[str]] = {}
    alias_target_by_index: dict[int, str] = {}

    for cand in candidates:
        raw_mfr = cand.part.manufacturer_norm.strip().lower()
        mfr = "unknown" if raw_mfr in ("", "unknown") else canonicalize_manufacturer(raw_mfr)
        mpn = normalize_mpn(cand.part.mpn_norm)
        norm_pairs.append((mfr, mpn))
        if mfr != "unknown":
            known_mfrs_by_mpn.setdefault(mpn, set()).add(mfr)

    if db is not None:
        for idx, (mfr, mpn) in enumerate(norm_pairs):
            aliases = lookup_mpn_aliases(db, mfr, mpn)
            for alias in aliases:
                # Never let a previously auto-recorded single-vendor alias bypass the
                # multi-vendor ambiguity guard once multiple known vendors appear.
                if (
                    alias.reason == "unknown_manufacturer_exact_mpn"
                    and mfr == "unknown"
                    and len(known_mfrs_by_mpn.get(mpn, set())) > 1
                ):
                    continue
                alias_target_by_index[idx] = alias.canonical_base_electrical_key
                break

    # Map known (mfr, mpn) -> base_key group when an explicit alias targets that base key.
    alias_targets = set(alias_target_by_index.values())
    base_key_owner: dict[str, str] = {}
    for idx, cand in enumerate(candidates):
        mfr, mpn = norm_pairs[idx]
        if mfr != "unknown" and cand.part.base_electrical_key in alias_targets:
            base_key_owner.setdefault(
                cand.part.base_electrical_key, f"alias:{cand.part.base_electrical_key}"
            )

    group_order: list[str] = []
    groups: dict[str, list[tuple[int, PartCandidate, str, str]]] = {}
    auto_alias_records: list[tuple[str, str, str, str | None]] = []

    for idx, cand in enumerate(candidates):
        mfr, mpn = norm_pairs[idx]
        if idx in alias_target_by_index:
            target_key = alias_target_by_index[idx]
            group_key = base_key_owner.get(target_key, f"alias:{target_key}")
        elif mfr != "unknown":
            if cand.part.base_electrical_key in alias_targets:
                group_key = f"alias:{cand.part.base_electrical_key}"
            else:
                group_key = f"mfr:{mfr}:{mpn}"
        else:
            known_mfrs = known_mfrs_by_mpn.get(mpn, set())
            if len(mpn) >= MIN_UNKNOWN_MFR_MERGE_MPN_LEN and len(known_mfrs) == 1:
                sole_mfr = next(iter(known_mfrs))
                group_key = f"mfr:{sole_mfr}:{mpn}"
                provider_name = cand.offers[0].provider if cand.offers else None
                auto_alias_records.append((mfr, mpn, group_key, provider_name))
            else:
                group_key = f"unknown:{mpn}"

        if group_key not in groups:
            groups[group_key] = []
            group_order.append(group_key)
        groups[group_key].append((idx, cand, mfr, mpn))

    merged_results: list[PartCandidate] = []
    canonical_by_group: dict[str, CanonicalPart] = {}

    for group_key in group_order:
        members = groups[group_key]
        # Prefer known manufacturer candidate as primary.
        members_sorted = sorted(
            members, key=lambda item: (1 if item[2] == "unknown" else 0, item[0])
        )
        part = members_sorted[0][1].part
        all_offers: list[DistributorOffer] = []
        all_claims: list[SpecClaim] = []
        all_warnings: list[str] = []
        raw_payload: dict[str, object] | None = None

        for _idx, cand, _mfr, _mpn in members_sorted[1:]:
            part = _merge_part_fields(part, cand.part)
        for _idx, cand, _mfr, _mpn in members:
            all_offers.extend(cand.offers)
            all_claims.extend(cand.claims)
            all_warnings.extend(cand.warnings)
            if raw_payload is None and cand.raw_payload is not None:
                raw_payload = dict(cand.raw_payload)

        canonical_by_group[group_key] = part
        merged_results.append(
            PartCandidate(
                part=part,
                offers=_merge_offers(all_offers, part.part_id),
                claims=_merge_claims(all_claims),
                warnings=list(dict.fromkeys(all_warnings)),
                raw_payload=raw_payload,
            )
        )

    if record_aliases and db is not None and not db._read_only:
        for alias_mfr, alias_mpn, group_key, provider_name in auto_alias_records:
            target_part = canonical_by_group.get(group_key)
            if target_part is None:
                continue
            part_id = (
                target_part.part_id if _part_exists_in_db(db, target_part.part_id) else None
            )
            upsert_mpn_alias(
                db,
                MpnAlias(
                    alias_manufacturer_norm=alias_mfr,
                    alias_mpn_norm=alias_mpn,
                    canonical_part_id=part_id,
                    canonical_base_electrical_key=target_part.base_electrical_key,
                    provider=provider_name,
                    reason="unknown_manufacturer_exact_mpn",
                    confidence=0.95,
                ),
            )

    return merged_results


__all__ = [
    "MIN_UNKNOWN_MFR_MERGE_MPN_LEN",
    "MpnAlias",
    "deduplicate_candidates",
    "lookup_mpn_aliases",
    "resolve_canonical_key",
    "upsert_mpn_alias",
]
