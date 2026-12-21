"""Unit tests for SQLite WAL + foreign_keys + FTS5 storage spine and conflict resolution."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from epf.core.db import (
    Database,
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
    SourceTier,
    SpecClaim,
    VerificationStatus,
)


def test_path_resolution_precedence(tmp_path: Path) -> None:
    assert resolve_epf_home({"EPF_HOME": str(tmp_path / "custom")}) == tmp_path / "custom"
    assert resolve_epf_home({"XDG_DATA_HOME": str(tmp_path / "xdg")}) == tmp_path / "xdg" / "epf"
    assert resolve_global_db_path({"EPF_HOME": str(tmp_path)}) == tmp_path / "kb.sqlite"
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
        assert first == [1]
        assert second == []
        assert db.schema_version() == 1

        tables = {
            row[0]
            for row in db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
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
        }.issubset(tables)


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
