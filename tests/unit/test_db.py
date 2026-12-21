"""Unit tests for SQLite WAL + foreign_keys + FTS5 storage spine and conflict resolution."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from epf.core.db import (
    Database,
    resolve_catalogs_dir,
    resolve_epf_home,
    resolve_global_db_path,
    resolve_project_db_path,
)
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)


def test_path_resolution_precedence(tmp_path: Path) -> None:
    assert resolve_epf_home({"EPF_HOME": str(tmp_path / "custom")}) == tmp_path / "custom"
    assert resolve_epf_home({"XDG_DATA_HOME": str(tmp_path / "xdg")}) == tmp_path / "xdg" / "epf"
    assert resolve_global_db_path({"EPF_HOME": str(tmp_path)}) == tmp_path / "kb.sqlite"
    assert resolve_catalogs_dir({"EPF_HOME": str(tmp_path)}) == tmp_path / "catalogs"
    assert resolve_project_db_path(tmp_path) == tmp_path / ".epf" / "local.sqlite"


def test_wal_fk_and_idempotent_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "kb.sqlite"
    with Database(db_path) as db:
        mode = db.connection.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = db.connection.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert int(fk) == 1

        first = db.migrate()
        second = db.migrate()
        assert first == [1, 2, 3, 4]
        assert second == []
        assert db.schema_version() == 4

        tables = {
            row[0]
            for row in db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        assert {
            "schema_migrations",
            "device_families",
            "parts",
            "parts_fts",
            "distributor_offers",
            "spec_claims",
            "blobs",
            "rate_limits",
            "negative_cache",
            "taxonomy_cache",
            "datasheet_documents",
            "datasheet_pages",
            "datasheet_pages_fts",
            "datasheet_tables",
            "pinmaps",
            "pin_records",
            "power_sequencing",
            "extra_specs",
            "ecad_refs",
            "mpn_aliases",
            "behavioral_curves",
            "simulation_models",
            "design_collateral",
        }.issubset(tables)

        indexes = {
            row[0]
            for row in db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "idx_ecad_refs_key",
            "idx_ecad_refs_lcsc",
            "idx_mpn_aliases_lookup",
            "idx_mpn_aliases_key",
            "idx_curves_lookup",
            "idx_sim_models_lookup",
            "idx_collateral_lookup",
        }.issubset(indexes)


def test_foreign_key_enforced_on_offers(tmp_db: Database) -> None:
    offer = DistributorOffer(
        provider="digikey",
        distributor_sku="MISSING-PART-ND",
        part_id="does-not-exist",
    )
    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.upsert_offer(offer)


def test_fts5_insert_update_delete_triggers(tmp_db: Database, sample_part: CanonicalPart) -> None:
    tmp_db.upsert_part(sample_part)
    hits = tmp_db.search_parts_fts("TPS62840YBGR")
    assert len(hits) == 1
    assert hits[0].part_id == sample_part.part_id

    # Update description and verify FTS5 updates automatically.
    updated = sample_part.model_copy(update={"description": "ultralow quiescent buck regulator"})
    tmp_db.upsert_part(updated)
    assert len(tmp_db.search_parts_fts("ultralow")) == 1
    assert tmp_db.search_parts_fts("60-nA") == []

    # Delete and verify FTS5 removes entry.
    assert tmp_db.delete_part(sample_part.part_id) is True
    assert tmp_db.search_parts_fts("TPS62840YBGR") == []


def test_offer_roundtrip_preserves_decimal(tmp_db: Database, sample_part: CanonicalPart) -> None:
    tmp_db.upsert_part(sample_part)
    offer = DistributorOffer(
        provider="lcsc",
        distributor_sku="C123456",
        part_id=sample_part.part_id,
        packaging_type=PackagingType.TR,
        moq=10,
        order_multiple=10,
        stock_qty=5000,
        price_breaks=[
            PriceBreak(qty=10, unit_price=Decimal("0.12345")),
            PriceBreak(qty=100, unit_price=Decimal("0.09876")),
        ],
        pcba_tier=PcbaTier.BASIC,
    )
    tmp_db.upsert_offer(offer)
    loaded = tmp_db.get_offers_for_part(sample_part.part_id)
    assert len(loaded) == 1
    assert loaded[0].price_breaks[0].unit_price == Decimal("0.12345")
    assert loaded[0].pcba_tier == PcbaTier.BASIC


def test_claim_conflict_retention_and_resolution(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    c_dist = make_claim(
        value_json={"value": 0.3e-12, "unit": "F"},
        conditions_json={"vdc_v": "0 V", "freq_hz": "1 MHz"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    c_ds = make_claim(
        value_json={"value": 0.65e-12, "unit": "F"},
        conditions_json={"freq_hz": 1e6, "vdc_v": 0.0},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        verbatim_quote="Cj = 0.65 pF",
    )

    tmp_db.insert_claim(c_dist)
    tmp_db.insert_claim(c_ds)

    group = tmp_db.get_claim_group(
        c_dist.subject_key,
        c_dist.attr_key,
        conditions_json={"vdc_v": 0.0, "freq_hz": 1e6},
    )
    assert len(group.claims) == 2
    assert len(group.active_claims) == 2
    assert group.has_conflict is True
    assert all(c.has_conflict for c in group.claims)
    assert group.effective_claim is not None
    assert group.effective_claim.claim_id == c_ds.claim_id

    resolved = tmp_db.resolve_claim(c_ds.claim_id, note="Verified against Table 5 p.4")
    assert resolved.has_conflict is False
    assert len(resolved.claims) == 2  # history retained
    assert len(resolved.active_claims) == 1
    accepted = tmp_db.get_claim(c_ds.claim_id)
    rejected = tmp_db.get_claim(c_dist.claim_id)
    assert (
        accepted is not None and accepted.verification_status == VerificationStatus.HUMAN_VERIFIED
    )
    assert rejected is not None and rejected.superseded_by == c_ds.claim_id
    assert rejected.resolution_note == "Verified against Table 5 p.4"


def test_upsert_part_conflict_returns_persisted_part_id(tmp_db: Database) -> None:
    p1 = CanonicalPart(
        manufacturer_norm="texas_instruments",
        manufacturer_display="Texas Instruments",
        mpn_norm="TPS62840YBGR",
        mpn_display="TPS62840YBGR",
        base_electrical_key="texas_instruments:TPS62840YBGR",
    )
    p2 = CanonicalPart(
        manufacturer_norm="texas_instruments",
        manufacturer_display="TI",
        mpn_norm="TPS62840YBGR",
        mpn_display="TPS62840YBGR",
        base_electrical_key="texas_instruments:TPS62840YBGR",
        description="Updated description",
    )
    assert p1.part_id != p2.part_id
    saved1 = tmp_db.upsert_part(p1)
    saved2 = tmp_db.upsert_part(p2)
    assert saved2.part_id == saved1.part_id

    offer = DistributorOffer(
        provider="digikey",
        distributor_sku="296-TPS62840YBGR-ND",
        part_id=saved2.part_id,
    )
    tmp_db.upsert_offer(offer)
    loaded = tmp_db.get_offers_for_part(saved1.part_id)
    assert len(loaded) == 1


def test_claim_condition_decimal_conflict_detection(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    c1 = make_claim(
        value_json={"value": 0.05, "unit": "ohm"},
        conditions_json={"vgs_v": "3300 mV"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    c2 = make_claim(
        value_json={"value": 0.09, "unit": "ohm"},
        conditions_json={"vgs_v": "3.3 V"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    tmp_db.insert_claim(c1)
    tmp_db.insert_claim(c2)

    group = tmp_db.get_claim_group(
        c1.subject_key,
        c1.attr_key,
        conditions_json={"vgs_v": 3.3},
    )
    assert len(group.active_claims) == 2
    assert group.has_conflict is True
    assert all(c.has_conflict for c in group.claims)


def test_resolve_claim_integrity_and_recompute_conflict(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    a = make_claim(
        value_json={"value": 1.0, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    b = make_claim(
        value_json={"value": 2.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    c = make_claim(
        value_json={"value": 1.0, "unit": "ohm"},
        source_tier=SourceTier.MANUFACTURER_STRUCTURED,
    )
    other_group = make_claim(
        attr_key="other_attr",
        value_json={"value": 5.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    for item in (a, b, c, other_group):
        tmp_db.insert_claim(item)

    with pytest.raises(ValueError, match="not found"):
        tmp_db.resolve_claim("missing-claim")
    with pytest.raises(ValueError, match="Cannot reject accepted"):
        tmp_db.resolve_claim(a.claim_id, reject_ids=[a.claim_id])
    with pytest.raises(ValueError, match="not found"):
        tmp_db.resolve_claim(a.claim_id, reject_ids=["missing-reject"])
    with pytest.raises(ValueError, match="same claim group"):
        tmp_db.resolve_claim(a.claim_id, reject_ids=[other_group.claim_id])

    # Partial resolution rejecting only B leaves identical A and C active -> conflict clears.
    resolved = tmp_db.resolve_claim(a.claim_id, reject_ids=[b.claim_id], note="drop bad B")
    assert resolved.has_conflict is False
    assert all(cl.has_conflict is False for cl in resolved.active_claims)
    assert len(resolved.active_claims) == 2

    # Accepting superseded B or rejecting superseded B must fail (prevents A->B->A cycles).
    with pytest.raises(ValueError, match="superseded"):
        tmp_db.resolve_claim(b.claim_id, reject_ids=[a.claim_id])
    with pytest.raises(ValueError, match="superseded"):
        tmp_db.resolve_claim(a.claim_id, reject_ids=[b.claim_id])


def test_insert_claim_concurrent_begin_immediate(
    tmp_path: Path,
    make_claim: Callable[..., SpecClaim],
) -> None:
    db_path = tmp_path / "concurrent.sqlite"
    with Database(db_path) as init_db:
        init_db.migrate()

    c1 = make_claim(
        value_json={"value": 10.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    c2 = make_claim(
        value_json={"value": 25.0, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def writer(claim: SpecClaim) -> None:
        try:
            with Database(db_path) as db:
                barrier.wait(timeout=5.0)
                db.insert_claim(claim)
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    t1 = threading.Thread(target=writer, args=(c1,))
    t2 = threading.Thread(target=writer, args=(c2,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == []
    with Database(db_path) as db:
        group = db.get_claim_group(
            c1.subject_key,
            c1.attr_key,
            conditions_json=c1.conditions_json,
        )
        assert len(group.active_claims) == 2
        assert group.has_conflict is True
        assert all(c.has_conflict for c in group.claims)


def test_claim_scope_isolation(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    g_claim = make_claim(
        scope=Scope.GLOBAL,
        value_json={"value": 10.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    p_claim = make_claim(
        scope=Scope.PROJECT,
        value_json={"value": 50.0, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    tmp_db.insert_claim(g_claim)
    tmp_db.insert_claim(p_claim)

    g_group = tmp_db.get_claim_group(
        g_claim.subject_key,
        g_claim.attr_key,
        scope=Scope.GLOBAL,
        conditions_json=g_claim.conditions_json,
    )
    p_group = tmp_db.get_claim_group(
        p_claim.subject_key,
        p_claim.attr_key,
        scope=Scope.PROJECT,
        conditions_json=p_claim.conditions_json,
    )
    assert len(g_group.active_claims) == 1
    assert len(p_group.active_claims) == 1
    assert g_group.has_conflict is False
    assert p_group.has_conflict is False

    # Resolving inside project scope cannot reject global claim.
    with pytest.raises(ValueError, match="same claim group"):
        tmp_db.resolve_claim(p_claim.claim_id, reject_ids=[g_claim.claim_id])


def test_insert_claim_rejects_model_copy_nan_bypass(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    base = make_claim(value_json={"value": 1.0, "unit": "ohm"})
    bad = base.model_copy(update={"value_json": {"value": float("nan"), "unit": "ohm"}})
    with pytest.raises(ValueError, match="Non-finite"):
        tmp_db.insert_claim(bad)


@pytest.mark.parametrize(
    ("rel_tol", "abs_tol"),
    [
        (-1.0, 1e-18),
        (float("nan"), 1e-18),
        (float("inf"), 1e-18),
        (float("-inf"), 1e-18),
        (True, 1e-18),
        (0.01, -1.0),
        (0.01, float("nan")),
        (0.01, False),
    ],
)
def test_claim_tolerance_validation_happens_before_db_writes(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
    rel_tol: object,
    abs_tol: object,
) -> None:
    a = make_claim(
        value_json={"value": 10.0, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    b = make_claim(
        value_json={"value": 20.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    tmp_db.insert_claim(a)
    tmp_db.insert_claim(b)

    # resolve_claim must reject bad tolerances before touching SQLite rows.
    with pytest.raises(ValueError):
        tmp_db.resolve_claim(
            a.claim_id,
            rel_tol=rel_tol,  # type: ignore[arg-type]
            abs_tol=abs_tol,  # type: ignore[arg-type]
        )

    a_after = tmp_db.get_claim(a.claim_id)
    b_after = tmp_db.get_claim(b.claim_id)
    assert a_after is not None
    assert b_after is not None
    assert a_after.verification_status == VerificationStatus.UNVERIFIED
    assert a_after.superseded_by is None
    assert b_after.superseded_by is None
    assert a_after.has_conflict is True
    assert b_after.has_conflict is True

    # insert_claim and get_claim_group must also reject bad tolerances before touching SQLite.
    c = make_claim(value_json={"value": 30.0, "unit": "ohm"})
    with pytest.raises(ValueError):
        tmp_db.insert_claim(
            c,
            rel_tol=rel_tol,  # type: ignore[arg-type]
            abs_tol=abs_tol,  # type: ignore[arg-type]
        )
    assert tmp_db.get_claim(c.claim_id) is None

    with pytest.raises(ValueError):
        tmp_db.get_claim_group(
            a.subject_key,
            a.attr_key,
            conditions_json=a.conditions_json,
            rel_tol=rel_tol,  # type: ignore[arg-type]
            abs_tol=abs_tol,  # type: ignore[arg-type]
        )


def test_insert_claim_rejects_large_int_reversed_range_via_copy_and_construct(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    reversed_range = {"min": 2**53 + 1, "max": 2**53, "unit": "ohm"}
    valid = make_claim(
        value_type=ValueType.RANGE,
        value_json={"min": 1, "max": 2, "unit": "ohm"},
    )
    copied = valid.model_copy(update={"value_json": reversed_range})
    with pytest.raises(ValueError, match="min"):
        tmp_db.insert_claim(copied)
    assert tmp_db.get_claim(copied.claim_id) is None

    constructed = SpecClaim.model_construct(
        claim_id="constructed-bad-range",
        scope=Scope.GLOBAL,
        subject_key=valid.subject_key,
        package_code=None,
        attr_key=valid.attr_key,
        value_type=ValueType.RANGE,
        value_json=reversed_range,
        conditions_json={},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="test"),
        verbatim_quote=None,
        extractor_id="test",
        verification_status=VerificationStatus.UNVERIFIED,
        confidence=0.8,
        has_conflict=False,
        created_at=valid.created_at,
        superseded_by=None,
        resolution_note=None,
    )
    with pytest.raises(ValueError, match="min"):
        tmp_db.insert_claim(constructed)
    assert tmp_db.get_claim(constructed.claim_id) is None


def test_insert_claim_persists_uniform_group_has_conflict_flags(
    tmp_db: Database,
    make_claim: Callable[..., SpecClaim],
) -> None:
    # 100 and 101.8 disagree at rel_tol=0.01; 100.9 agrees with both individually,
    # so all 3 active rows in the group must persist uniform has_conflict = 1.
    c1 = make_claim(value_json={"value": 100.0, "unit": "ohm"})
    c2 = make_claim(value_json={"value": 101.8, "unit": "ohm"})
    c3 = make_claim(value_json={"value": 100.9, "unit": "ohm"})

    tmp_db.insert_claim(c1)
    tmp_db.insert_claim(c2)
    stored_c3 = tmp_db.insert_claim(c3)
    assert stored_c3.has_conflict is True

    rows = tmp_db.connection.execute(
        "SELECT claim_id, has_conflict FROM spec_claims WHERE claim_id IN (?, ?, ?)",
        (c1.claim_id, c2.claim_id, c3.claim_id),
    ).fetchall()
    flags_by_id = {str(r["claim_id"]): int(r["has_conflict"]) for r in rows}
    assert [flags_by_id[c1.claim_id], flags_by_id[c2.claim_id], flags_by_id[c3.claim_id]] == [
        1,
        1,
        1,
    ]


@pytest.mark.parametrize(
    ("column_type", "raw_sql_value"),
    [
        ("TEXT", "'bad'"),
        ("INTEGER", "-1"),
        ("REAL", "1.5"),
        ("INTEGER", "NULL"),
    ],
)
def test_schema_version_rejects_corrupt_values(
    tmp_path: Path,
    column_type: str,
    raw_sql_value: str,
) -> None:
    db_path = tmp_path / "corrupt_version.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"CREATE TABLE schema_migrations (version {column_type})")
    conn.execute(f"INSERT INTO schema_migrations VALUES ({raw_sql_value})")
    conn.commit()
    conn.close()

    with (
        Database(db_path, read_only=True) as db,
        pytest.raises(sqlite3.DatabaseError, match="Corrupt schema_migrations version"),
    ):
        db.schema_version()


def test_insert_claim_preserves_existing_explicit_conflict_flag(
    tmp_path: Path, make_claim: Callable[..., SpecClaim]
) -> None:
    db_path = tmp_path / "kb.sqlite"
    with Database(db_path) as db:
        db.migrate()
        first = make_claim().model_copy(update={"has_conflict": True})
        second = make_claim()
        db.insert_claim(first)
        db.insert_claim(second)
        rows = db.connection.execute(
            "SELECT has_conflict FROM spec_claims ORDER BY rowid"
        ).fetchall()
        assert [row[0] for row in rows] == [1, 1]
        group = db.get_claim_group(
            first.subject_key,
            first.attr_key,
            conditions_json=first.conditions_json,
            package_code=first.package_code,
        )
        assert group.has_conflict is True
