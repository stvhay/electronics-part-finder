"""Shared pytest fixtures for electronics-part-finder unit tests."""

from __future__ import annotations

from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest

from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    LifecycleStatus,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)


@pytest.fixture()
def tmp_db(tmp_path: Path) -> Generator[Database, None, None]:
    """Return a migrated SQLite database rooted in ``tmp_path``."""
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    yield db
    db.close()


@pytest.fixture()
def tmp_blobs(tmp_path: Path) -> BlobStore:
    """Return a content-addressed BlobStore rooted in ``tmp_path``."""
    return BlobStore(tmp_path / "blobs")


@pytest.fixture()
def sample_part() -> CanonicalPart:
    """Return a representative CanonicalPart fixture."""
    return CanonicalPart(
        manufacturer_norm="texas_instruments",
        manufacturer_display="Texas Instruments",
        mpn_norm="TPS62840YBGR",
        mpn_display="TPS62840YBGR",
        base_electrical_key="texas_instruments:TPS62840YBG",
        category="power_ics",
        lifecycle_status=LifecycleStatus.ACTIVE,
        scope=Scope.GLOBAL,
        package_code="WLCSP-16",
        temp_min_c=-40.0,
        temp_max_c=125.0,
        description="60-nA IQ, 750-mA buck converter",
    )


@pytest.fixture()
def make_claim() -> Callable[..., SpecClaim]:
    """Factory fixture producing valid SpecClaim instances."""

    def _factory(
        *,
        scope: Scope = Scope.GLOBAL,
        subject_key: str = "texas_instruments:ESD123",
        attr_key: str = "capacitance_j_f",
        value_type: ValueType = ValueType.SCALAR,
        value_json: dict[str, Any] | None = None,
        conditions_json: dict[str, Any] | None = None,
        source_tier: SourceTier = SourceTier.DISTRIBUTOR_API,
        package_code: str | None = None,
        confidence: float = 0.8,
        extractor_id: str = "test-v1",
        verbatim_quote: str | None = None,
    ) -> SpecClaim:
        return SpecClaim(
            scope=scope,
            subject_key=subject_key,
            package_code=package_code,
            attr_key=attr_key,
            value_type=value_type,
            value_json=value_json if value_json is not None else {"value": 0.3e-12, "unit": "F"},
            conditions_json=conditions_json or {"vdc_v": 0.0, "freq_hz": 1e6},
            source_tier=source_tier,
            source_ref=SourceRef(provider="digikey"),
            verbatim_quote=verbatim_quote,
            extractor_id=extractor_id,
            confidence=confidence,
        )

    return _factory
