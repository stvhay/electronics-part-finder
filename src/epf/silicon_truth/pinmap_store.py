"""SQLite CRUD, project-local overlay lookup, and mixed-source merge for PinMaps."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import orjson

from epf.core.db import Database
from epf.core.models import Scope, SourceTier, VerificationStatus, utc_now
from epf.silicon_truth.pinmap_models import (
    ActivePolarity,
    DiffPolarity,
    PinDirection,
    PinMap,
    PinRecord,
    PowerPhase,
    PowerSequenceRule,
)


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


@contextmanager
def _tx(db: Database) -> Iterator[sqlite3.Connection]:
    conn = db.connection
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _hydrate_pinmap(conn: sqlite3.Connection, row: sqlite3.Row) -> PinMap:
    pinmap_id = str(row["pinmap_id"])
    pin_rows = conn.execute(
        "SELECT * FROM pin_records WHERE pinmap_id = ? ORDER BY pin_number ASC",
        (pinmap_id,),
    ).fetchall()
    pins = [
        PinRecord(
            pin_number=str(pr["pin_number"]),
            ball_coord=pr["ball_coord"],
            pin_name=str(pr["pin_name"]),
            alt_functions=list(orjson.loads(pr["alt_functions_json"])),
            power_domain=pr["power_domain"],
            abs_max_min_v=pr["abs_max_min_v"],
            abs_max_max_v=pr["abs_max_max_v"],
            direction=PinDirection(pr["direction"]),
            active_polarity=ActivePolarity(pr["active_polarity"]),
            diff_pair_group=pr["diff_pair_group"],
            diff_polarity=DiffPolarity(pr["diff_polarity"]),
            strapping_role=pr["strapping_role"],
            power_sequence_group=pr["power_sequence_group"],
            errata_notes=list(orjson.loads(pr["errata_notes_json"])),
            source_tier=SourceTier(pr["source_tier"]),
            source_doc_sha256=pr["source_doc_sha256"],
            pdf_page=pr["pdf_page"],
            verbatim_quote=pr["verbatim_quote"],
        )
        for pr in pin_rows
    ]

    seq_rows = conn.execute(
        """
        SELECT * FROM power_sequencing
        WHERE pinmap_id = ?
        ORDER BY direction_phase ASC, order_index ASC, rail_name ASC
        """,
        (pinmap_id,),
    ).fetchall()
    power_sequencing = [
        PowerSequenceRule(
            seq_id=str(sr["seq_id"]),
            rail_name=str(sr["rail_name"]),
            nominal_v=sr["nominal_v"],
            min_v=sr["min_v"],
            max_v=sr["max_v"],
            direction_phase=PowerPhase(sr["direction_phase"]),
            order_index=int(sr["order_index"]),
            dependency_rule=sr["dependency_rule"],
            min_delay_s=sr["min_delay_s"],
            max_delay_s=sr["max_delay_s"],
            monotonic_required=bool(sr["monotonic_required"]),
            source_doc_sha256=sr["source_doc_sha256"],
            pdf_page=sr["pdf_page"],
            verbatim_quote=sr["verbatim_quote"],
        )
        for sr in seq_rows
    ]

    return PinMap(
        pinmap_id=pinmap_id,
        scope=Scope(row["scope"]),
        base_electrical_key=str(row["base_electrical_key"]),
        package_code=str(row["package_code"]),
        pin_count=int(row["pin_count"]),
        primary_source_tier=SourceTier(row["primary_source_tier"]),
        source_doc_sha256=row["source_doc_sha256"],
        verification_status=VerificationStatus(row["verification_status"]),
        pins=pins,
        power_sequencing=power_sequencing,
        metadata=dict(orjson.loads(row["metadata_json"])),
        content_hash=str(row["content_hash"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def upsert_pinmap(db: Database, pinmap: PinMap) -> PinMap:
    """Insert or replace a PinMap (including pin_records and power_sequencing) atomically."""
    now = utc_now()
    content_hash = pinmap.compute_content_hash()
    updated = pinmap.model_copy(update={"content_hash": content_hash, "updated_at": now})

    with _tx(db) as conn:
        row = conn.execute(
            """
            INSERT INTO pinmaps (
                pinmap_id, scope, base_electrical_key, package_code, pin_count,
                primary_source_tier, source_doc_sha256, verification_status,
                content_hash, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, base_electrical_key, package_code) DO UPDATE SET
                pin_count = excluded.pin_count,
                primary_source_tier = excluded.primary_source_tier,
                source_doc_sha256 = excluded.source_doc_sha256,
                verification_status = excluded.verification_status,
                content_hash = excluded.content_hash,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            RETURNING pinmap_id, created_at
            """,
            (
                updated.pinmap_id,
                updated.scope.value,
                updated.base_electrical_key,
                updated.package_code,
                updated.pin_count,
                updated.primary_source_tier.value,
                updated.source_doc_sha256,
                updated.verification_status.value,
                updated.content_hash,
                _dumps(updated.metadata),
                updated.created_at.isoformat(),
                updated.updated_at.isoformat(),
            ),
        ).fetchone()
        assert row is not None
        persisted_id = str(row["pinmap_id"])
        persisted_created = datetime.fromisoformat(str(row["created_at"]))

        conn.execute("DELETE FROM pin_records WHERE pinmap_id = ?", (persisted_id,))
        conn.execute("DELETE FROM power_sequencing WHERE pinmap_id = ?", (persisted_id,))

        if updated.pins:
            conn.executemany(
                """
                INSERT INTO pin_records (
                    pinmap_id, pin_number, ball_coord, pin_name, alt_functions_json,
                    power_domain, abs_max_min_v, abs_max_max_v, direction,
                    active_polarity, diff_pair_group, diff_polarity, strapping_role,
                    power_sequence_group, errata_notes_json, source_tier,
                    source_doc_sha256, pdf_page, verbatim_quote
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        persisted_id,
                        p.pin_number,
                        p.ball_coord,
                        p.pin_name,
                        _dumps(p.alt_functions),
                        p.power_domain,
                        p.abs_max_min_v,
                        p.abs_max_max_v,
                        p.direction.value,
                        p.active_polarity.value,
                        p.diff_pair_group,
                        p.diff_polarity.value,
                        p.strapping_role,
                        p.power_sequence_group,
                        _dumps(p.errata_notes),
                        p.source_tier.value,
                        p.source_doc_sha256,
                        p.pdf_page,
                        p.verbatim_quote,
                    )
                    for p in updated.pins
                ],
            )

        if updated.power_sequencing:
            conn.executemany(
                """
                INSERT INTO power_sequencing (
                    seq_id, pinmap_id, rail_name, nominal_v, min_v, max_v,
                    direction_phase, order_index, dependency_rule, min_delay_s,
                    max_delay_s, monotonic_required, source_doc_sha256, pdf_page,
                    verbatim_quote
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.seq_id,
                        persisted_id,
                        r.rail_name,
                        r.nominal_v,
                        r.min_v,
                        r.max_v,
                        r.direction_phase.value,
                        r.order_index,
                        r.dependency_rule,
                        r.min_delay_s,
                        r.max_delay_s,
                        int(r.monotonic_required),
                        r.source_doc_sha256,
                        r.pdf_page,
                        r.verbatim_quote,
                    )
                    for r in updated.power_sequencing
                ],
            )

    return updated.model_copy(update={"pinmap_id": persisted_id, "created_at": persisted_created})


def _fetch_pinmap_single_db(
    db: Database,
    base_electrical_key: str,
    package_code: str,
    *,
    scope: Scope | None = None,
) -> PinMap | None:
    conn = db.connection
    if scope is not None:
        row = conn.execute(
            """
            SELECT * FROM pinmaps
            WHERE scope = ? AND base_electrical_key = ? AND UPPER(package_code) = UPPER(?)
            """,
            (scope.value, base_electrical_key, package_code),
        ).fetchone()
        return _hydrate_pinmap(conn, row) if row is not None else None

    # Prefer project scope over global scope when querying a single DB without scope filter.
    row = conn.execute(
        """
        SELECT * FROM pinmaps
        WHERE base_electrical_key = ? AND UPPER(package_code) = UPPER(?)
        ORDER BY CASE scope WHEN 'project' THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (base_electrical_key, package_code),
    ).fetchone()
    return _hydrate_pinmap(conn, row) if row is not None else None


def get_pinmap(
    db: Database,
    base_electrical_key: str,
    package_code: str,
    *,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> PinMap | None:
    """Retrieve a PinMap by (base_electrical_key, package_code) with optional project overlay."""
    if scope == Scope.PROJECT:
        target = project_db if project_db is not None else db
        return _fetch_pinmap_single_db(
            target, base_electrical_key, package_code, scope=Scope.PROJECT
        )
    if scope == Scope.GLOBAL:
        return _fetch_pinmap_single_db(db, base_electrical_key, package_code, scope=Scope.GLOBAL)

    # Overlay lookup: project-local DB wins transparently over global DB.
    if project_db is not None:
        found = _fetch_pinmap_single_db(project_db, base_electrical_key, package_code)
        if found is not None:
            return found
    return _fetch_pinmap_single_db(db, base_electrical_key, package_code)


def get_pinmap_by_id(
    db: Database,
    pinmap_id: str,
    *,
    project_db: Database | None = None,
) -> PinMap | None:
    """Retrieve a PinMap by its primary ``pinmap_id``."""
    if project_db is not None:
        row = project_db.connection.execute(
            "SELECT * FROM pinmaps WHERE pinmap_id = ?", (pinmap_id,)
        ).fetchone()
        if row is not None:
            return _hydrate_pinmap(project_db.connection, row)
    row = db.connection.execute(
        "SELECT * FROM pinmaps WHERE pinmap_id = ?", (pinmap_id,)
    ).fetchone()
    return _hydrate_pinmap(db.connection, row) if row is not None else None


def list_pinmaps(
    db: Database,
    *,
    base_electrical_key: str | None = None,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> list[PinMap]:
    """List stored PinMaps, optionally filtered by base_electrical_key and scope."""

    def _query(target: Database, filter_scope: Scope | None) -> list[PinMap]:
        clauses: list[str] = []
        params: list[Any] = []
        if base_electrical_key is not None:
            clauses.append("base_electrical_key = ?")
            params.append(base_electrical_key)
        if filter_scope is not None:
            clauses.append("scope = ?")
            params.append(filter_scope.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = target.connection.execute(
            f"SELECT * FROM pinmaps {where} ORDER BY base_electrical_key, package_code",
            params,
        ).fetchall()
        return [_hydrate_pinmap(target.connection, r) for r in rows]

    if scope == Scope.PROJECT:
        return _query(project_db if project_db is not None else db, Scope.PROJECT)
    if scope == Scope.GLOBAL:
        return _query(db, Scope.GLOBAL)

    merged: dict[tuple[str, str], PinMap] = {}
    for pm in _query(db, None):
        merged[(pm.base_electrical_key, pm.package_code.upper())] = pm
    if project_db is not None:
        for pm in _query(project_db, None):
            merged[(pm.base_electrical_key, pm.package_code.upper())] = pm
    return sorted(merged.values(), key=lambda m: (m.base_electrical_key, m.package_code))


def resolve_base_electrical_key(
    db: Database,
    mpn_or_key: str,
    *,
    project_db: Database | None = None,
) -> str:
    """Resolve an MPN or base_electrical_key against pinmaps/parts (project over global)."""
    candidate = mpn_or_key.strip()
    dbs = [d for d in (project_db, db) if d is not None]

    for target in dbs:
        row = target.connection.execute(
            "SELECT base_electrical_key FROM pinmaps WHERE base_electrical_key = ? LIMIT 1",
            (candidate,),
        ).fetchone()
        if row is not None:
            return str(row["base_electrical_key"])

    for target in dbs:
        row = target.connection.execute(
            """
            SELECT base_electrical_key FROM parts
            WHERE UPPER(mpn_norm) = UPPER(?)
               OR UPPER(mpn_display) = UPPER(?)
               OR base_electrical_key = ?
               OR part_id = ?
            LIMIT 1
            """,
            (candidate, candidate, candidate, candidate),
        ).fetchone()
        if row is not None:
            return str(row["base_electrical_key"])

    for target in dbs:
        has_offers = (
            target.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='distributor_offers'"
            ).fetchone()
            is not None
        )
        if not has_offers:
            continue
        row = target.connection.execute(
            """
            SELECT p.base_electrical_key FROM parts p
            JOIN distributor_offers o ON p.part_id = o.part_id
            WHERE UPPER(o.distributor_sku) = UPPER(?)
            ORDER BY p.updated_at DESC
            LIMIT 1
            """,
            (candidate,),
        ).fetchone()
        if row is not None:
            return str(row["base_electrical_key"])

    return candidate


def _dedup_ordered(items_a: list[str], items_b: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in (*items_a, *items_b):
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _pin_fields_differ(a: PinRecord, b: PinRecord) -> bool:
    """Return True if any engineering field differs between two PinRecords."""
    return (
        a.pin_name != b.pin_name
        or a.ball_coord != b.ball_coord
        or a.alt_functions != b.alt_functions
        or a.power_domain != b.power_domain
        or a.abs_max_min_v != b.abs_max_min_v
        or a.abs_max_max_v != b.abs_max_max_v
        or a.direction != b.direction
        or a.active_polarity != b.active_polarity
        or a.diff_pair_group != b.diff_pair_group
        or a.diff_polarity != b.diff_polarity
        or a.strapping_role != b.strapping_role
        or a.power_sequence_group != b.power_sequence_group
        or a.errata_notes != b.errata_notes
    )


def _has_complete_citation(
    source_doc_sha256: str | None,
    pdf_page: int | None,
    verbatim_quote: str | None,
) -> bool:
    return (
        source_doc_sha256 is not None
        and bool(source_doc_sha256.strip())
        and pdf_page is not None
        and verbatim_quote is not None
        and bool(verbatim_quote.strip())
    )


def sanitize_pinmap_put(
    pinmap: PinMap,
    *,
    quote_verifier: Callable[[str, int, str], bool] | None = None,
) -> tuple[PinMap, list[str]]:
    """Enforce trust-tier caps and optional quote verification on ``pinmap put`` payloads.

    Never trusts caller-supplied ``primary_source_tier``, per-pin ``source_tier``, or
    ``verification_status``.
    """
    warnings: list[str] = []

    if pinmap.verification_status != VerificationStatus.UNVERIFIED:
        warnings.append(
            f"Stripped caller-supplied verification_status {pinmap.verification_status.value!r} "
            "to 'unverified'; use `epf pinmap verify` or quote verification to promote."
        )

    sanitized_pins: list[PinRecord] = []
    all_pins_verified = bool(pinmap.pins)
    clamped_pin_ids: list[str] = []

    for pin in pinmap.pins:
        if quote_verifier is not None and _has_complete_citation(
            pin.source_doc_sha256, pin.pdf_page, pin.verbatim_quote
        ):
            assert pin.source_doc_sha256 is not None
            assert pin.pdf_page is not None
            assert pin.verbatim_quote is not None
            if bool(quote_verifier(pin.source_doc_sha256, pin.pdf_page, pin.verbatim_quote)):
                new_tier = SourceTier.DATASHEET_VERIFIED
                if pin.source_tier.rank < SourceTier.DATASHEET_VERIFIED.rank:
                    clamped_pin_ids.append(pin.pin_number)
            else:
                all_pins_verified = False
                new_tier = (
                    pin.source_tier
                    if pin.source_tier.rank > SourceTier.DATASHEET_LLM_UNVERIFIED.rank
                    else SourceTier.DATASHEET_LLM_UNVERIFIED
                )
                warnings.append(
                    f"Quote verification failed for pin {pin.pin_number!r} "
                    f"(page {pin.pdf_page}); clamped source_tier to {new_tier.value!r}."
                )
        else:
            all_pins_verified = False
            if pin.source_tier.rank < SourceTier.DATASHEET_LLM_UNVERIFIED.rank:
                new_tier = SourceTier.DATASHEET_LLM_UNVERIFIED
                clamped_pin_ids.append(pin.pin_number)
            else:
                new_tier = pin.source_tier
            if quote_verifier is not None:
                warnings.append(
                    f"Pin {pin.pin_number!r} lacks complete citation "
                    "(source_doc_sha256, pdf_page, verbatim_quote); "
                    f"kept source_tier at {new_tier.value!r}."
                )

        sanitized_pins.append(pin.model_copy(update={"source_tier": new_tier}))

    if clamped_pin_ids:
        listed = ", ".join(clamped_pin_ids[:10])
        if len(clamped_pin_ids) > 10:
            listed += f", ... (+{len(clamped_pin_ids) - 10} more)"
        warnings.append(
            f"Clamped caller-supplied source_tier on {len(clamped_pin_ids)} pin(s): {listed}."
        )

    all_seq_verified = True
    if quote_verifier is not None:
        for rule in pinmap.power_sequencing:
            if _has_complete_citation(rule.source_doc_sha256, rule.pdf_page, rule.verbatim_quote):
                assert rule.source_doc_sha256 is not None
                assert rule.pdf_page is not None
                assert rule.verbatim_quote is not None
                if not bool(
                    quote_verifier(rule.source_doc_sha256, rule.pdf_page, rule.verbatim_quote)
                ):
                    all_seq_verified = False
                    warnings.append(
                        f"Quote verification failed for power_sequencing rail "
                        f"{rule.rail_name!r} (page {rule.pdf_page}); keeping PinMap unverified."
                    )
            else:
                all_seq_verified = False
                warnings.append(
                    f"Power sequencing rail {rule.rail_name!r} lacks complete citation "
                    "(source_doc_sha256, pdf_page, verbatim_quote); keeping PinMap unverified."
                )

    if (
        quote_verifier is not None
        and bool(sanitized_pins)
        and all_pins_verified
        and all_seq_verified
    ):
        new_primary_tier = SourceTier.DATASHEET_VERIFIED
        new_status = VerificationStatus.CROSS_CHECKED
        if pinmap.primary_source_tier.rank < SourceTier.DATASHEET_VERIFIED.rank:
            warnings.append(
                f"Clamped caller-supplied primary_source_tier "
                f"{pinmap.primary_source_tier.value!r} to 'datasheet_verified'."
            )
    else:
        new_status = VerificationStatus.UNVERIFIED
        if pinmap.primary_source_tier.rank < SourceTier.DATASHEET_LLM_UNVERIFIED.rank:
            new_primary_tier = SourceTier.DATASHEET_LLM_UNVERIFIED
            warnings.append(
                f"Clamped caller-supplied primary_source_tier "
                f"{pinmap.primary_source_tier.value!r} to 'datasheet_llm_unverified'."
            )
        else:
            new_primary_tier = pinmap.primary_source_tier

    sanitized = pinmap.model_copy(
        update={
            "primary_source_tier": new_primary_tier,
            "verification_status": new_status,
            "pins": sanitized_pins,
            "content_hash": "",
        }
    )
    sanitized = sanitized.model_copy(update={"content_hash": sanitized.compute_content_hash()})
    return sanitized, warnings


def _merge_pin_record(base: PinRecord, overlay: PinRecord) -> PinRecord:
    """Merge two PinRecords representing the same physical pin/ball across mixed sources."""
    overlay_outranks = overlay.source_tier.rank <= base.source_tier.rank

    def _pick_opt(a: Any, b: Any) -> Any:
        if a is None:
            return b
        if b is None:
            return a
        return b if overlay_outranks else a

    pin_name = overlay.pin_name if overlay_outranks else base.pin_name
    direction = overlay.direction if overlay_outranks else base.direction

    if base.active_polarity == ActivePolarity.NA:
        active_polarity = overlay.active_polarity
    elif overlay.active_polarity == ActivePolarity.NA:
        active_polarity = base.active_polarity
    else:
        active_polarity = overlay.active_polarity if overlay_outranks else base.active_polarity

    # Keep diff_pair_group and diff_polarity coupled atomically.
    if base.diff_pair_group is None:
        diff_pair_group = overlay.diff_pair_group
        diff_polarity = overlay.diff_polarity
    elif overlay.diff_pair_group is None:
        diff_pair_group = base.diff_pair_group
        diff_polarity = base.diff_polarity
    elif overlay_outranks:
        diff_pair_group = overlay.diff_pair_group
        diff_polarity = overlay.diff_polarity
    else:
        diff_pair_group = base.diff_pair_group
        diff_polarity = base.diff_polarity

    # Keep abs_max bounds coupled when both sides specify ranges.
    if base.abs_max_min_v is None and base.abs_max_max_v is None:
        abs_min = overlay.abs_max_min_v
        abs_max = overlay.abs_max_max_v
    elif overlay.abs_max_min_v is None and overlay.abs_max_max_v is None:
        abs_min = base.abs_max_min_v
        abs_max = base.abs_max_max_v
    elif overlay_outranks:
        abs_min = overlay.abs_max_min_v if overlay.abs_max_min_v is not None else base.abs_max_min_v
        abs_max = overlay.abs_max_max_v if overlay.abs_max_max_v is not None else base.abs_max_max_v
    else:
        abs_min = base.abs_max_min_v if base.abs_max_min_v is not None else overlay.abs_max_min_v
        abs_max = base.abs_max_max_v if base.abs_max_max_v is not None else overlay.abs_max_max_v

    ball_coord = _pick_opt(base.ball_coord, overlay.ball_coord)
    alt_functions = _dedup_ordered(base.alt_functions, overlay.alt_functions)
    power_domain = _pick_opt(base.power_domain, overlay.power_domain)
    strapping_role = _pick_opt(base.strapping_role, overlay.strapping_role)
    power_sequence_group = _pick_opt(base.power_sequence_group, overlay.power_sequence_group)
    errata_notes = _dedup_ordered(base.errata_notes, overlay.errata_notes)

    candidate = PinRecord(
        pin_number=base.pin_number,
        ball_coord=ball_coord,
        pin_name=pin_name,
        alt_functions=alt_functions,
        power_domain=power_domain,
        abs_max_min_v=abs_min,
        abs_max_max_v=abs_max,
        direction=direction,
        active_polarity=active_polarity,
        diff_pair_group=diff_pair_group,
        diff_polarity=diff_polarity,
        strapping_role=strapping_role,
        power_sequence_group=power_sequence_group,
        errata_notes=errata_notes,
        source_tier=base.source_tier,
        source_doc_sha256=base.source_doc_sha256 or overlay.source_doc_sha256,
        pdf_page=base.pdf_page if base.pdf_page is not None else overlay.pdf_page,
        verbatim_quote=base.verbatim_quote or overlay.verbatim_quote,
    )

    overlay_contributed = _pin_fields_differ(base, candidate)
    base_contributed = _pin_fields_differ(overlay, candidate)

    if overlay.source_tier.rank > base.source_tier.rank:
        merged_tier = overlay.source_tier if overlay_contributed else base.source_tier
    elif overlay.source_tier.rank < base.source_tier.rank:
        merged_tier = base.source_tier if base_contributed else overlay.source_tier
    else:
        merged_tier = base.source_tier

    return candidate.model_copy(update={"source_tier": merged_tier})


def merge_pinmap_overlay(base: PinMap, overlay: PinMap) -> PinMap:
    """Merge mixed-source PinMaps (e.g. BSDL physical ballout + PDF strapping/power-seq)."""
    if base.base_electrical_key != overlay.base_electrical_key:
        raise ValueError(
            f"Cannot merge PinMaps with different base_electrical_key: "
            f"{base.base_electrical_key!r} vs {overlay.base_electrical_key!r}"
        )
    if base.package_code.upper() != overlay.package_code.upper():
        raise ValueError(
            f"Cannot merge PinMaps with different package_code: "
            f"{base.package_code!r} vs {overlay.package_code!r}"
        )

    merged_by_pin: dict[str, PinRecord] = {p.pin_number: p for p in base.pins}
    ball_to_pin: dict[str, str] = {
        p.ball_coord.upper(): p.pin_number for p in base.pins if p.ball_coord is not None
    }
    overlay_contributed_any = False

    for op in overlay.pins:
        match_key: str | None = None
        if op.pin_number in merged_by_pin:
            match_key = op.pin_number
        elif op.ball_coord is not None and op.ball_coord.upper() in ball_to_pin:
            match_key = ball_to_pin[op.ball_coord.upper()]
        elif op.pin_number.upper() in ball_to_pin:
            match_key = ball_to_pin[op.pin_number.upper()]

        if match_key is not None:
            prior_pin = merged_by_pin[match_key]
            merged_pin = _merge_pin_record(prior_pin, op)
            if _pin_fields_differ(prior_pin, merged_pin):
                overlay_contributed_any = True
            merged_by_pin[match_key] = merged_pin
            if merged_pin.ball_coord is not None:
                ball_to_pin[merged_pin.ball_coord.upper()] = match_key
        else:
            merged_by_pin[op.pin_number] = op
            overlay_contributed_any = True
            if op.ball_coord is not None:
                ball_to_pin[op.ball_coord.upper()] = op.pin_number

    seq_by_key: dict[tuple[PowerPhase, int, str], PowerSequenceRule] = {
        (r.direction_phase, r.order_index, r.rail_name.upper()): r for r in base.power_sequencing
    }
    overlay_changed_seq = False
    for rule in overlay.power_sequencing:
        seq_key = (rule.direction_phase, rule.order_index, rule.rail_name.upper())
        prior_rule = seq_by_key.get(seq_key)
        if prior_rule is None or rule.model_dump(
            mode="json", exclude={"seq_id"}
        ) != prior_rule.model_dump(mode="json", exclude={"seq_id"}):
            overlay_changed_seq = True
            overlay_contributed_any = True
        seq_by_key[seq_key] = rule

    merged_seq = sorted(
        seq_by_key.values(),
        key=lambda r: (r.direction_phase.value, r.order_index, r.rail_name),
    )

    merged_pins = list(merged_by_pin.values())
    tier_candidates: list[SourceTier] = [p.source_tier for p in merged_pins]
    if base.power_sequencing:
        tier_candidates.append(base.primary_source_tier)
    if overlay_changed_seq:
        tier_candidates.append(overlay.primary_source_tier)
    if not tier_candidates:
        tier_candidates.append(base.primary_source_tier)
        if overlay_contributed_any:
            tier_candidates.append(overlay.primary_source_tier)
    merged_tier = max(tier_candidates, key=lambda t: t.rank)

    if overlay_contributed_any:
        merged_verification = max(
            (base.verification_status, overlay.verification_status),
            key=lambda s: s.rank,
        )
    else:
        merged_verification = base.verification_status

    merged_metadata = {**base.metadata, **overlay.metadata}
    pin_count = max(base.pin_count, overlay.pin_count, len(merged_pins))

    merged = PinMap(
        pinmap_id=base.pinmap_id,
        scope=base.scope,
        base_electrical_key=base.base_electrical_key,
        package_code=base.package_code,
        pin_count=pin_count,
        primary_source_tier=merged_tier,
        source_doc_sha256=base.source_doc_sha256 or overlay.source_doc_sha256,
        verification_status=merged_verification,
        pins=merged_pins,
        power_sequencing=merged_seq,
        metadata=merged_metadata,
        created_at=base.created_at,
        updated_at=utc_now(),
    )
    return merged


def verify_pinmap(
    db: Database,
    pinmap_id: str,
    *,
    status: VerificationStatus = VerificationStatus.HUMAN_VERIFIED,
    note: str | None = None,
) -> PinMap:
    """Update a PinMap's verification_status, promote LLM-unverified tiers, and persist."""
    existing = get_pinmap_by_id(db, pinmap_id)
    if existing is None:
        raise ValueError(f"PinMap not found: {pinmap_id!r}")

    metadata = dict(existing.metadata)
    if note is not None and note.strip():
        metadata["verification_note"] = note.strip()

    promotable_tiers = (
        SourceTier.DATASHEET_LLM_UNVERIFIED,
        SourceTier.ANALYTICAL_ESTIMATE,
    )
    promoted_primary = existing.primary_source_tier
    promoted_pins = existing.pins
    if status in (VerificationStatus.HUMAN_VERIFIED, VerificationStatus.CROSS_CHECKED):
        if promoted_primary in promotable_tiers:
            promoted_primary = SourceTier.DATASHEET_VERIFIED
        promoted_pins = [
            (
                pin.model_copy(update={"source_tier": SourceTier.DATASHEET_VERIFIED})
                if pin.source_tier in promotable_tiers
                else pin
            )
            for pin in existing.pins
        ]

    updated = existing.model_copy(
        update={
            "verification_status": status,
            "primary_source_tier": promoted_primary,
            "pins": promoted_pins,
            "metadata": metadata,
            "content_hash": "",
        }
    )
    updated = updated.model_copy(update={"content_hash": updated.compute_content_hash()})
    return upsert_pinmap(db, updated)
