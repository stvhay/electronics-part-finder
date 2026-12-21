"""Packaging-aware BOM pricing solver & multi-quantity build ladders (M5, SPEC §12.1-§12.2)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from epf.bom.models import (
    AttritionRule,
    BomDocument,
    BomLine,
    BomPricingReport,
    BuildLadderTier,
    LinePriceTier,
    OfferAllocation,
    PcbaFeeSchedule,
    PcbaProfile,
    compute_attrition,
    contains_private_path,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    PcbaTier,
    PriceBreak,
    Scope,
    utc_now,
)
from epf.core.units import canonicalize_manufacturer, normalize_mpn
from epf.sourcing.dedup import lookup_mpn_aliases
from epf.sourcing.jlcpcb import JLCPCB_PROVIDER, JlcpcbCatalog

_JLCPCB_PROVIDERS: frozenset[str] = frozenset({JLCPCB_PROVIDER, "jlcpcb"})
_MOQ_EXCESS_COST_RATIO_THRESHOLD = Decimal("0.25")
_OUTLAY_PER_BOARD_QUANT = Decimal("0.000001")


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _divide_money(total: Decimal, divisor: int) -> Decimal:
    """Divide a Decimal monetary total by an integer build quantity without losing exactness.

    Exact base-10 quotients (e.g. build quantities 5, 100, 1000, 10000, or multiples of
    ``divisor``) are preserved verbatim; non-terminating quotients (e.g. divisor 3 or 7)
    are rounded half-up to 6 decimal places.
    """
    if divisor <= 0:
        raise ValueError(f"divisor must be >= 1, got {divisor}")
    if total == Decimal("0"):
        return Decimal("0")
    rem = divisor
    while rem % 2 == 0:
        rem //= 2
    while rem % 5 == 0:
        rem //= 5
    quotient = total / Decimal(divisor)
    if rem == 1:
        return quotient
    exp = quotient.normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < -6:
        return quotient.quantize(_OUTLAY_PER_BOARD_QUANT, rounding=ROUND_HALF_UP)
    return quotient


def _select_price_break(
    price_breaks: Sequence[PriceBreak],
    order_qty: int,
) -> PriceBreak | None:
    """Select the highest applicable ``PriceBreak`` where ``pb.qty <= order_qty``.

    Returns ``None`` if ``price_breaks`` is empty or all breaks require a quantity strictly
    greater than ``order_qty`` (preventing mispricing of unfulfillable reel/tier breaks).
    """
    applicable = [pb for pb in price_breaks if pb.qty <= order_qty]
    if not applicable:
        return None
    # Highest qualifying qty break; lowest unit_price breaks duplicate-qty ties.
    applicable.sort(key=lambda pb: (-pb.qty, pb.unit_price))
    return applicable[0]


def solve_offer_allocation(
    offer: DistributorOffer,
    *,
    mpn: str,
    manufacturer_norm: str,
    required_qty: int,
    pcba_profile: PcbaProfile = PcbaProfile.NONE,
    fee_schedule: PcbaFeeSchedule | None = None,
    used_alternate: bool = False,
    now: datetime | None = None,
    allow_partial_stock: bool = False,
    source_scope: Scope = Scope.GLOBAL,
) -> OfferAllocation | None:
    """Solve packaging-aware order quantity and exact ``Decimal`` outlay for a single offer.

    Handles ``CT``, ``DKR`` (adds ``offer.reel_fee``), ``TR`` (rounds up to ``moq`` and
    ``order_multiple``), ``TUBE``, ``TRAY``, ``BULK``, and ``UNKNOWN`` packaging.

    Pricing rules:
    - ``order_qty`` is ``max(required_qty, offer.moq)`` rounded up to the next multiple of
      ``max(1, offer.order_multiple)``.
    - Returns ``None`` if ``required_qty <= 0``, if ``not allow_partial_stock`` and
      ``offer.stock_qty < order_qty``, or if no ``PriceBreak`` has ``pb.qty <= order_qty``.
    - ``reel_fee`` is added whenever ``offer.reel_fee`` is set and positive (including ``DKR``).
    - ``pcba_feeder_fee`` is applied only when ``pcba_profile == PcbaProfile.JLCPCB`` and the
      offer is from LCSC/JLCPCB or carries a non-``NONE`` ``pcba_tier`` (basic/preferred = ``$0``,
      extended = ``$3.00`` by default).
    """
    if required_qty <= 0:
        return None

    moq = max(1, offer.moq)
    order_multiple = max(1, offer.order_multiple)
    base_order_qty = max(required_qty, moq)
    order_qty = ((base_order_qty + order_multiple - 1) // order_multiple) * order_multiple

    if not allow_partial_stock and offer.stock_qty < order_qty:
        return None

    selected_break = _select_price_break(offer.price_breaks, order_qty)
    if selected_break is None:
        return None

    unit_price = Decimal(selected_break.unit_price)
    parts_cost = unit_price * Decimal(order_qty)

    reel_fee = (
        Decimal(offer.reel_fee)
        if offer.reel_fee is not None and offer.reel_fee > Decimal("0")
        else Decimal("0")
    )

    pcba_feeder_fee = Decimal("0")
    if pcba_profile == PcbaProfile.JLCPCB and (
        offer.provider.strip().lower() in _JLCPCB_PROVIDERS or offer.pcba_tier != PcbaTier.NONE
    ):
        schedule = fee_schedule if fee_schedule is not None else PcbaFeeSchedule()
        if schedule.currency.strip().upper() == selected_break.currency.strip().upper():
            pcba_feeder_fee = Decimal(schedule.fee_for_tier(offer.pcba_tier))

    total_outlay = parts_cost + reel_fee + pcba_feeder_fee
    excess_qty = max(0, order_qty - required_qty)
    now_utc = _as_utc(now) if now is not None else utc_now()

    def _safe_field(val: str) -> str:
        return "redacted" if contains_private_path(val) else val

    return OfferAllocation(
        provider=_safe_field(offer.provider),
        distributor_sku=_safe_field(offer.distributor_sku),
        mpn=_safe_field(mpn),
        manufacturer_norm=_safe_field(manufacturer_norm),
        packaging_type=offer.packaging_type,
        pcba_tier=offer.pcba_tier,
        used_alternate=used_alternate,
        required_qty=required_qty,
        order_qty=order_qty,
        excess_qty=excess_qty,
        unit_price=unit_price,
        currency=selected_break.currency,
        parts_cost=parts_cost,
        reel_fee=reel_fee,
        pcba_feeder_fee=pcba_feeder_fee,
        total_outlay=total_outlay,
        stock_qty=offer.stock_qty,
        lead_time_weeks=offer.lead_time_weeks,
        fetched_at=offer.fetched_at,
        is_stale=offer.check_stale(now_utc),
        source_scope=source_scope,
    )


def _find_parts_for_mpn(
    db: Database,
    mpn: str,
    manufacturer: str | None = None,
) -> list[CanonicalPart]:
    """Read-only lookup of matching ``CanonicalPart`` rows in ``db``."""
    if not _table_exists(db, "parts"):
        return []

    mpn_norm = normalize_mpn(mpn)
    if not mpn_norm:
        return []

    parts: list[CanonicalPart] = []
    explicit_mfr_norm: str | None = None
    if manufacturer is not None and manufacturer.strip():
        mfr_norm = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = mfr_norm if mfr_norm != "unknown" else None
        exact = db.find_part_by_mpn(mfr_norm, mpn_norm)
        if exact is not None:
            return [exact]

    if explicit_mfr_norm is not None:
        # Never silently fall back to a different known manufacturer's part.
        rows = db.connection.execute(
            """
            SELECT part_id FROM parts
            WHERE mpn_norm = ? AND manufacturer_norm = 'unknown'
            ORDER BY updated_at DESC
            """,
            (mpn_norm,),
        ).fetchall()
    else:
        rows = db.connection.execute(
            "SELECT part_id FROM parts WHERE mpn_norm = ? ORDER BY updated_at DESC",
            (mpn_norm,),
        ).fetchall()
    for row in rows:
        found = db.get_part(str(row["part_id"]))
        if found is not None:
            parts.append(found)

    if parts:
        return parts

    # Fallback: check explicit cross-provider MPN aliases if table exists.
    alias_mfr = explicit_mfr_norm if explicit_mfr_norm is not None else "unknown"
    aliases = lookup_mpn_aliases(db, alias_mfr, mpn_norm)
    for alias in aliases:
        if alias.canonical_part_id is not None:
            aliased_part = db.get_part(alias.canonical_part_id)
            if aliased_part is not None and (
                explicit_mfr_norm is None
                or aliased_part.manufacturer_norm in (explicit_mfr_norm, "unknown")
            ):
                parts.append(aliased_part)
        else:
            alias_rows = db.connection.execute(
                "SELECT part_id FROM parts WHERE base_electrical_key = ? ORDER BY updated_at DESC",
                (alias.canonical_base_electrical_key,),
            ).fetchall()
            for arow in alias_rows:
                aliased_part = db.get_part(str(arow["part_id"]))
                if aliased_part is not None and (
                    explicit_mfr_norm is None
                    or aliased_part.manufacturer_norm in (explicit_mfr_norm, "unknown")
                ):
                    parts.append(aliased_part)
    return parts


def _fetch_preferred_sku_offers_from_db(
    db: Database,
    preferred_skus: dict[str, str],
    fallback_mpn: str,
    fallback_mfr: str,
    *,
    explicit_mfr_norm: str | None = None,
) -> list[tuple[DistributorOffer, str, str]]:
    """Read-only lookup of explicit preferred SKUs from ``distributor_offers``."""
    if not preferred_skus or not _table_exists(db, "distributor_offers"):
        return []

    results: list[tuple[DistributorOffer, str, str]] = []
    for provider, sku in sorted(preferred_skus.items()):
        prov_clean = provider.strip()
        sku_clean = sku.strip()
        if not prov_clean or not sku_clean:
            continue
        row = db.connection.execute(
            """
            SELECT * FROM distributor_offers
            WHERE LOWER(provider) = LOWER(?) AND UPPER(distributor_sku) = UPPER(?)
            LIMIT 1
            """,
            (prov_clean, sku_clean),
        ).fetchone()
        if row is None:
            continue
        part = db.get_part(str(row["part_id"]))
        if (
            explicit_mfr_norm is not None
            and part is not None
            and part.manufacturer_norm not in (explicit_mfr_norm, "unknown")
        ):
            continue
        offers = db.get_offers_for_part(str(row["part_id"]))
        for offer in offers:
            if (
                offer.provider.lower() == prov_clean.lower()
                and offer.distributor_sku.upper() == sku_clean.upper()
            ):
                mpn_val = part.mpn_display if part is not None else fallback_mpn
                mfr_val = part.manufacturer_norm if part is not None else fallback_mfr
                results.append((offer, mpn_val, mfr_val))
                break
    return results


def _collect_offers_readonly(
    *,
    mpn: str,
    manufacturer: str | None,
    scope: Scope,
    preferred_skus: dict[str, str] | None,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None,
    warnings: list[str] | None = None,
) -> list[tuple[DistributorOffer, str, str, Scope]]:
    """Collect deduplicated ``(offer, mpn, manufacturer_norm, source_scope)`` read-only.

    Overlay precedence: ``project_db`` > ``global_db`` > ``jlcpcb_catalog``.
    Strictly isolates ``project_db`` to ``Scope.PROJECT`` lines so global lines (and their
    alternates) never pull confidential overlay offers.
    """
    explicit_mfr_norm: str | None = None
    if manufacturer is not None and manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None
    fallback_mfr = explicit_mfr_norm if explicit_mfr_norm is not None else "unknown"
    merged: dict[tuple[str, str], tuple[int, DistributorOffer, str, str, Scope]] = {}

    def _add(
        priority: int,
        offer: DistributorOffer,
        o_mpn: str,
        o_mfr: str,
        o_scope: Scope,
    ) -> None:
        key = (offer.provider.strip().lower(), offer.distributor_sku.strip().upper())
        existing = merged.get(key)
        if existing is None:
            merged[key] = (priority, offer, o_mpn, o_mfr, o_scope)
            return
        ex_prio, ex_offer, _ex_mpn, _ex_mfr, _ex_scope = existing
        # Lower priority number wins (project_db=0 > global_db=1 > jlcpcb_catalog=2);
        # within the same tier, fresher fetched_at wins.
        if priority < ex_prio or (
            priority == ex_prio and _as_utc(offer.fetched_at) > _as_utc(ex_offer.fetched_at)
        ):
            merged[key] = (priority, offer, o_mpn, o_mfr, o_scope)

    is_nda_shadowed = scope == Scope.PROJECT
    if project_db is not None and scope == Scope.PROJECT:
        proj_parts = _find_parts_for_mpn(project_db, mpn, manufacturer)
        for part in proj_parts:
            if part.is_custom_nda or part.scope == Scope.PROJECT:
                is_nda_shadowed = True
            for offer in project_db.get_offers_for_part(part.part_id):
                _add(0, offer, part.mpn_display, part.manufacturer_norm, Scope.PROJECT)
        if preferred_skus:
            for offer, o_mpn, o_mfr in _fetch_preferred_sku_offers_from_db(
                project_db,
                preferred_skus,
                mpn,
                fallback_mfr,
                explicit_mfr_norm=explicit_mfr_norm,
            ):
                _add(0, offer, o_mpn, o_mfr, Scope.PROJECT)

    if scope == Scope.PROJECT and is_nda_shadowed:
        return [
            (offer, o_mpn, o_mfr, o_scope)
            for _prio, offer, o_mpn, o_mfr, o_scope in (merged[k] for k in sorted(merged))
        ]

    if global_db is not None and not is_nda_shadowed:
        glob_parts = _find_parts_for_mpn(global_db, mpn, manufacturer)
        for part in glob_parts:
            o_scope = (
                Scope.PROJECT
                if (part.is_custom_nda or part.scope == Scope.PROJECT)
                else Scope.GLOBAL
            )
            for offer in global_db.get_offers_for_part(part.part_id):
                _add(1, offer, part.mpn_display, part.manufacturer_norm, o_scope)
        if preferred_skus:
            for offer, o_mpn, o_mfr in _fetch_preferred_sku_offers_from_db(
                global_db,
                preferred_skus,
                mpn,
                fallback_mfr,
                explicit_mfr_norm=explicit_mfr_norm,
            ):
                _add(1, offer, o_mpn, o_mfr, Scope.GLOBAL)

    if jlcpcb_catalog is not None and not is_nda_shadowed:
        try:
            if preferred_skus:
                for prov, sku in sorted(preferred_skus.items()):
                    if prov.strip().lower() in _JLCPCB_PROVIDERS:
                        cand = jlcpcb_catalog.get_by_lcsc(sku)
                        if cand is not None and (
                            explicit_mfr_norm is None
                            or cand.part.manufacturer_norm in (explicit_mfr_norm, "unknown")
                        ):
                            for offer in cand.offers:
                                _add(
                                    2,
                                    offer,
                                    cand.part.mpn_display,
                                    cand.part.manufacturer_norm,
                                    Scope.GLOBAL,
                                )

            jlc_candidates = jlcpcb_catalog.lookup_by_mpn(mpn, manufacturer)
            if not jlc_candidates and manufacturer is not None:
                # JLCPCB mirror has blank/unknown manufacturer on ~33% of rows (FU-005);
                # never fall back to a different known manufacturer.
                mpn_only = jlcpcb_catalog.lookup_by_mpn(mpn)
                jlc_candidates = (
                    [c for c in mpn_only if c.part.manufacturer_norm == "unknown"]
                    if explicit_mfr_norm is not None
                    else mpn_only
                )
            for cand in jlc_candidates:
                for offer in cand.offers:
                    _add(
                        2,
                        offer,
                        cand.part.mpn_display,
                        cand.part.manufacturer_norm,
                        Scope.GLOBAL,
                    )
        except sqlite3.OperationalError as exc:
            if warnings is not None:
                warnings.append(
                    f"Offline JLCPCB catalog error ({exc}); skipped catalog lookup for {mpn}."
                )

    return [
        (offer, o_mpn, o_mfr, o_scope)
        for _prio, offer, o_mpn, o_mfr, o_scope in (merged[k] for k in sorted(merged))
    ]


def _pick_best_allocation(
    allocations: Sequence[OfferAllocation],
    *,
    target_currency: str,
    warnings: list[str],
    line_id: str,
) -> OfferAllocation | None:
    """Pick the cheapest fulfilling allocation, preferring ``target_currency``."""
    if not allocations:
        return None

    target_upper = target_currency.strip().upper()
    matching = [a for a in allocations if a.currency.strip().upper() == target_upper]
    non_matching = [a for a in allocations if a.currency.strip().upper() != target_upper]

    if matching:
        if non_matching:
            other_cur = sorted({a.currency.strip().upper() for a in non_matching})
            warnings.append(
                f"Mixed offer currencies on {line_id} (target {target_upper}; "
                f"ignored {', '.join(other_cur)} offers)."
            )
        pool = matching
    else:
        found_cur = sorted({a.currency.strip().upper() for a in non_matching})
        warnings.append(
            f"No {target_upper} offers available on {line_id}; "
            f"selected offer priced in {', '.join(found_cur)}."
        )
        pool = non_matching

    return min(
        pool,
        key=lambda a: (
            a.total_outlay,
            a.is_stale,
            a.excess_qty,
            a.provider.lower(),
            a.distributor_sku.upper(),
        ),
    )


def _has_moq_penalty(allocation: OfferAllocation, required_qty: int) -> bool:
    if allocation.excess_qty <= 0:
        return False
    if allocation.excess_qty > max(required_qty, 1):
        return True
    if allocation.parts_cost > Decimal("0"):
        excess_spend = Decimal(allocation.excess_qty) * allocation.unit_price
        if excess_spend >= _MOQ_EXCESS_COST_RATIO_THRESHOLD * allocation.parts_cost:
            return True
    return False


def price_bom_line(
    line: BomLine,
    build_qty: int,
    *,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    attrition_rules: Sequence[AttritionRule] | None = None,
    pcba_profile: PcbaProfile = PcbaProfile.NONE,
    fee_schedule: PcbaFeeSchedule | None = None,
    currency: str = "USD",
    now: datetime | None = None,
) -> LinePriceTier:
    """Price a single ``BomLine`` at ``build_qty`` strictly read-only with zero network calls."""
    if build_qty < 1:
        raise ValueError(f"build_qty must be >= 1, got {build_qty}")

    if line.dnp:
        return LinePriceTier(
            line_id=line.line_id,
            refdes=list(line.refdes),
            primary_mpn=line.mpn,
            selected_mpn=None,
            qty_per_board=line.qty_per_board,
            base_qty=0,
            attrition_qty=0,
            required_qty=0,
            dnp=True,
            in_stock=False,
            has_stock_cliff=False,
            has_moq_penalty=False,
            unpriced=False,
            allocation=None,
            amortized_per_board=Decimal("0"),
            total_outlay=Decimal("0"),
            warnings=[],
        )

    base_qty = build_qty * line.qty_per_board
    attrition_qty = compute_attrition(line.package_code, base_qty, attrition_rules)
    required_qty = base_qty + attrition_qty
    now_utc = _as_utc(now) if now is not None else utc_now()
    warnings: list[str] = []

    primary_entries = _collect_offers_readonly(
        mpn=line.mpn,
        manufacturer=line.manufacturer,
        scope=line.scope,
        preferred_skus=line.preferred_skus,
        global_db=global_db,
        project_db=project_db,
        jlcpcb_catalog=jlcpcb_catalog,
        warnings=warnings,
    )

    preferred_keys = {
        (prov.strip().lower(), sku.strip().upper())
        for prov, sku in line.preferred_skus.items()
        if prov.strip() and sku.strip()
    }

    primary_preferred_allocs: list[OfferAllocation] = []
    primary_other_allocs: list[OfferAllocation] = []
    for offer, o_mpn, o_mfr, o_scope in primary_entries:
        alloc = solve_offer_allocation(
            offer,
            mpn=o_mpn,
            manufacturer_norm=o_mfr,
            required_qty=required_qty,
            pcba_profile=pcba_profile,
            fee_schedule=fee_schedule,
            used_alternate=False,
            now=now_utc,
            source_scope=o_scope,
        )
        if alloc is None:
            continue
        key = (offer.provider.strip().lower(), offer.distributor_sku.strip().upper())
        if preferred_keys and key in preferred_keys:
            primary_preferred_allocs.append(alloc)
        else:
            primary_other_allocs.append(alloc)

    selected_alloc: OfferAllocation | None = None
    if primary_preferred_allocs:
        selected_alloc = _pick_best_allocation(
            primary_preferred_allocs,
            target_currency=currency,
            warnings=warnings,
            line_id=line.line_id,
        )
    elif primary_other_allocs:
        if preferred_keys:
            warnings.append(
                f"Preferred SKU unavailable for {line.line_id} ({line.mpn}) at qty={required_qty}; "
                "fell back to another primary MPN offer."
            )
        selected_alloc = _pick_best_allocation(
            primary_other_allocs,
            target_currency=currency,
            warnings=warnings,
            line_id=line.line_id,
        )

    primary_had_any_stock = any(offer.stock_qty > 0 for offer, _, _, _ in primary_entries)
    primary_lacked_stock = selected_alloc is None and bool(primary_entries)
    any_offer_had_stock = primary_had_any_stock

    # Fall back to approved alternates if no primary offer covers required_qty.
    if selected_alloc is None and line.approved_alternates:
        alt_allocs: list[OfferAllocation] = []
        for alt in line.approved_alternates:
            alt_entries = _collect_offers_readonly(
                mpn=alt.mpn,
                manufacturer=alt.manufacturer or line.manufacturer,
                scope=line.scope,
                preferred_skus=None,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_catalog,
                warnings=warnings,
            )
            if any(offer.stock_qty > 0 for offer, _, _, _ in alt_entries):
                any_offer_had_stock = True
            for offer, o_mpn, o_mfr, o_scope in alt_entries:
                alloc = solve_offer_allocation(
                    offer,
                    mpn=o_mpn,
                    manufacturer_norm=o_mfr,
                    required_qty=required_qty,
                    pcba_profile=pcba_profile,
                    fee_schedule=fee_schedule,
                    used_alternate=True,
                    now=now_utc,
                    source_scope=o_scope,
                )
                if alloc is not None:
                    alt_allocs.append(alloc)

        if alt_allocs:
            selected_alloc = _pick_best_allocation(
                alt_allocs,
                target_currency=currency,
                warnings=warnings,
                line_id=line.line_id,
            )
            if selected_alloc is not None:
                warnings.append(
                    f"Primary MPN {line.mpn} on {line.line_id} lacked stock for "
                    f"required_qty={required_qty}; fell back to approved alternate "
                    f"{selected_alloc.mpn}."
                )

    if selected_alloc is None:
        has_stock_cliff = any_offer_had_stock
        if has_stock_cliff:
            warnings.append(
                f"Stock cliff on {line.line_id} ({line.mpn}): partial stock exists, "
                f"but no offer covers required_qty={required_qty}."
            )
        else:
            warnings.append(
                f"No fulfilling commercial offer found for {line.line_id} ({line.mpn}) "
                f"at required_qty={required_qty}."
            )
        return LinePriceTier(
            line_id=line.line_id,
            refdes=list(line.refdes),
            primary_mpn=line.mpn,
            selected_mpn=None,
            qty_per_board=line.qty_per_board,
            base_qty=base_qty,
            attrition_qty=attrition_qty,
            required_qty=required_qty,
            dnp=False,
            in_stock=False,
            has_stock_cliff=has_stock_cliff,
            has_moq_penalty=False,
            unpriced=True,
            allocation=None,
            amortized_per_board=Decimal("0"),
            total_outlay=Decimal("0"),
            warnings=warnings,
        )

    amortized_per_board = selected_alloc.unit_price * Decimal(line.qty_per_board)
    total_outlay = selected_alloc.total_outlay
    has_moq_penalty = _has_moq_penalty(selected_alloc, required_qty)
    has_stock_cliff = bool(selected_alloc.used_alternate and primary_lacked_stock)

    if selected_alloc.is_stale:
        warnings.append(
            f"Selected offer {selected_alloc.provider}:{selected_alloc.distributor_sku} on "
            f"{line.line_id} is stale."
        )
    if has_moq_penalty:
        warnings.append(
            f"MOQ penalty on {line.line_id} ({selected_alloc.mpn}): ordered "
            f"{selected_alloc.order_qty} pcs for required_qty={required_qty} "
            f"(excess {selected_alloc.excess_qty} pcs)."
        )

    return LinePriceTier(
        line_id=line.line_id,
        refdes=list(line.refdes),
        primary_mpn=line.mpn,
        selected_mpn=selected_alloc.mpn,
        qty_per_board=line.qty_per_board,
        base_qty=base_qty,
        attrition_qty=attrition_qty,
        required_qty=required_qty,
        dnp=False,
        in_stock=True,
        has_stock_cliff=has_stock_cliff,
        has_moq_penalty=has_moq_penalty,
        unpriced=False,
        allocation=selected_alloc,
        amortized_per_board=amortized_per_board,
        total_outlay=total_outlay,
        warnings=warnings,
    )


def price_bom_ladder(
    bom: BomDocument,
    *,
    build_quantities: Sequence[int] | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    pcba_profile: PcbaProfile = PcbaProfile.NONE,
    fee_schedule: PcbaFeeSchedule | None = None,
    now: datetime | None = None,
) -> BomPricingReport:
    """Evaluate a BOM across multi-quantity build tiers (default ``[5, 100, 1000, 10000]``).

    Performs zero live network calls and reads ``project_db``, ``global_db``, and
    ``jlcpcb_catalog`` strictly read-only. Detects cross-tier stock cliffs where a line
    is fulfilled at a smaller build quantity and runs out (or falls back to an alternate)
    at a larger build quantity.
    """
    raw_qtys = (
        list(build_quantities)
        if build_quantities is not None
        else list(bom.default_build_quantities)
    )
    if not raw_qtys:
        raise ValueError("build_quantities must not be empty")
    qtys = sorted({int(q) for q in raw_qtys})
    if any(q < 1 for q in qtys):
        raise ValueError("all build_quantities must be >= 1")

    effective_schedule = fee_schedule if fee_schedule is not None else bom.pcba_fees
    now_utc = _as_utc(now) if now is not None else utc_now()

    tiers: list[BuildLadderTier] = []
    report_warnings: list[str] = []
    seen_in_stock_any: set[str] = set()
    seen_in_stock_primary: set[str] = set()

    for build_qty in qtys:
        line_tiers: list[LinePriceTier] = []
        for line in bom.lines:
            lt = price_bom_line(
                line,
                build_qty,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_catalog,
                attrition_rules=bom.attrition_rules,
                pcba_profile=pcba_profile,
                fee_schedule=effective_schedule,
                currency=bom.currency,
                now=now_utc,
            )

            # Detect cross-tier stock cliffs across ascending build quantities.
            if not lt.dnp:
                crossed_to_oos = not lt.in_stock and lt.line_id in seen_in_stock_any
                crossed_to_alt = (
                    lt.in_stock
                    and lt.allocation is not None
                    and lt.allocation.used_alternate
                    and lt.line_id in seen_in_stock_primary
                )
                if (crossed_to_oos or crossed_to_alt) and not lt.has_stock_cliff:
                    cliff_msg = (
                        f"Cross-tier stock cliff on {lt.line_id} ({lt.primary_mpn}) "
                        f"at build_qty={build_qty}."
                    )
                    lt = lt.model_copy(
                        update={
                            "has_stock_cliff": True,
                            "warnings": [*lt.warnings, cliff_msg],
                        }
                    )

                if lt.in_stock:
                    seen_in_stock_any.add(lt.line_id)
                    if lt.allocation is not None and not lt.allocation.used_alternate:
                        seen_in_stock_primary.add(lt.line_id)

            line_tiers.append(lt)

        target_cur = bom.currency.strip().upper()
        adjusted_tiers: list[LinePriceTier] = []
        matching_tiers: list[LinePriceTier] = []
        for lt in line_tiers:
            for w in lt.warnings:
                if w.startswith("Offline JLCPCB catalog error"):
                    report_warnings.append(w)
            if lt.allocation is not None:
                alloc_cur = lt.allocation.currency.strip().upper()
                if alloc_cur != target_cur:
                    msg = (
                        f"build_qty={build_qty}: currency mismatch on {lt.line_id} "
                        f"({alloc_cur} != {target_cur}); excluded from {target_cur} totals."
                    )
                    report_warnings.append(msg)
                    adjusted_tiers.append(
                        lt.model_copy(
                            update={
                                "unpriced": True,
                                "warnings": [*lt.warnings, msg],
                            }
                        )
                    )
                    continue
            adjusted_tiers.append(lt)
            matching_tiers.append(lt)
        line_tiers = adjusted_tiers

        amortized_per_board = sum(
            (lt.amortized_per_board for lt in matching_tiers),
            Decimal("0"),
        )
        total_parts_cost = sum(
            (lt.allocation.parts_cost for lt in matching_tiers if lt.allocation is not None),
            Decimal("0"),
        )
        total_reel_fees = sum(
            (lt.allocation.reel_fee for lt in matching_tiers if lt.allocation is not None),
            Decimal("0"),
        )
        total_pcba_feeder_fees = sum(
            (lt.allocation.pcba_feeder_fee for lt in matching_tiers if lt.allocation is not None),
            Decimal("0"),
        )
        total_cash_outlay = sum((lt.total_outlay for lt in matching_tiers), Decimal("0"))
        outlay_per_board = _divide_money(total_cash_outlay, build_qty)

        unpriced_lines = [lt.line_id for lt in line_tiers if lt.unpriced]
        stock_cliff_lines = [lt.line_id for lt in line_tiers if lt.has_stock_cliff]
        moq_penalty_lines = [lt.line_id for lt in line_tiers if lt.has_moq_penalty]

        if unpriced_lines:
            report_warnings.append(
                f"build_qty={build_qty}: {len(unpriced_lines)} unpriced line(s): "
                f"{', '.join(unpriced_lines)}"
            )
        if stock_cliff_lines:
            report_warnings.append(
                f"build_qty={build_qty}: stock cliff on {', '.join(stock_cliff_lines)}"
            )

        tiers.append(
            BuildLadderTier(
                build_qty=build_qty,
                pcba_profile=pcba_profile,
                currency=bom.currency,
                amortized_per_board=amortized_per_board,
                total_parts_cost=total_parts_cost,
                total_reel_fees=total_reel_fees,
                total_pcba_feeder_fees=total_pcba_feeder_fees,
                total_cash_outlay=total_cash_outlay,
                outlay_per_board=outlay_per_board,
                unpriced_lines=unpriced_lines,
                stock_cliff_lines=stock_cliff_lines,
                moq_penalty_lines=moq_penalty_lines,
                lines=line_tiers,
            )
        )

    return BomPricingReport(
        project_name=bom.project_name,
        pcba_profile=pcba_profile,
        currency=bom.currency,
        evaluated_at=now_utc,
        tiers=tiers,
        warnings=list(dict.fromkeys(report_warnings)),
    )


__all__ = [
    "price_bom_ladder",
    "price_bom_line",
    "solve_offer_allocation",
]
