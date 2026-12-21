"""Integration test for Stress-Test Scenario 8: Quota exhaustion & offline resilience."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import orjson
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.sourcing_cmd import register_sourcing_commands
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    ExitCode,
    LifecycleStatus,
    PackagingType,
    PriceBreak,
    QuotaEntry,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.sourcing.base import QuotaExhaustedError
from epf.sourcing.digikey import DigiKeyAdapter
from epf.sourcing.query import get_part_with_fallback, search_parts
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    WARN_STALE_CACHE_USED,
    RateLimitBudgeter,
    next_utc_midnight,
)

runner = CliRunner()


def _seed_cached_kb(db: Database, *, stale_at: datetime) -> CanonicalPart:
    part = db.upsert_part(
        CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="texas_instruments:TPS62840YBG",
            category="power_ics",
            lifecycle_status=LifecycleStatus.ACTIVE,
            package_code="6-XFBGA, DSBGA",
            description="Buck Switching Regulator IC 750mA 6-DSBGA",
        )
    )
    # Seed a stale commercial offer (fetched 4 hours ago, TTL 1 hour)
    db.upsert_offer(
        DistributorOffer(
            provider="digikey",
            distributor_sku="296-TPS62840YBGRCT-ND",
            part_id=part.part_id,
            packaging_type=PackagingType.CT,
            moq=1,
            stock_qty=8051,
            price_breaks=[PriceBreak(qty=1, unit_price=Decimal("2.15"))],
            fetched_at=stale_at - timedelta(hours=4),
            ttl_seconds=3600,
        )
    )
    db.insert_claim(
        SpecClaim(
            subject_key=part.base_electrical_key,
            attr_key="i_out_max_a",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.75, "unit": "A"},
            source_tier=SourceTier.DISTRIBUTOR_API,
            source_ref=SourceRef(provider="digikey", fetched_at=stale_at - timedelta(hours=4)),
            extractor_id="digikey-v4",
        )
    )
    return part


def test_scenario8_http_429_degrades_cleanly_to_local_kb(tmp_path: Path) -> None:
    """Simulated HTTP 429 degrades gracefully to cached local KB with degraded metadata."""
    now = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)

    def handler_429(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        return httpx.Response(
            429,
            json={"detail": "Daily rate limit exceeded"},
            headers={
                "x-ratelimit-limit": "1000",
                "x-ratelimit-remaining": "0",
                "Retry-After": "3600",
            },
        )

    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        _seed_cached_kb(db, stale_at=now)
        budgeter = RateLimitBudgeter(db, clock=lambda: now)

        with DigiKeyAdapter(
            db,
            budgeter=budgeter,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler_429),
            clock=lambda: now,
        ) as dk:
            res = search_parts(
                db,
                provider=dk,
                budgeter=budgeter,
                query="TPS62840",
                where=["i_out_max_a >= 500mA"],
                source="digikey",
                clock=lambda: now,
            )

            assert res.degraded is True
            assert res.cache_hit is True
            assert res.stale is True
            assert WARN_RATE_LIMIT_EXHAUSTED in res.warnings
            assert WARN_STALE_CACHE_USED in res.warnings
            assert len(res.candidates) == 1
            assert res.candidates[0].part.mpn_norm == "TPS62840YBGR"
            assert res.candidates[0].verdict == ConstraintVerdict.PASS
            assert res.quota["digikey"].remaining_day == 0

            # Follow-up part lookup also degrades cleanly without crashing.
            part_res = get_part_with_fallback(
                db,
                "TPS62840YBGR",
                provider=dk,
                budgeter=budgeter,
                source="digikey",
                clock=lambda: now,
            )
            assert part_res.degraded is True
            assert part_res.stale is True
            assert WARN_RATE_LIMIT_EXHAUSTED in part_res.warnings
            assert WARN_STALE_CACHE_USED in part_res.warnings
            assert part_res.part.mpn_norm == "TPS62840YBGR"


def test_scenario8_zero_persisted_quota_cli_degrades_with_zero_outbound_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero remaining daily quota degrades via CLI without touching network or dumping traceback."""
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.setenv("EPF_DIGIKEY_CLIENT_ID", "synthetic_id")
    monkeypatch.setenv("EPF_DIGIKEY_CLIENT_SECRET", "synthetic_secret")
    monkeypatch.chdir(tmp_path)

    now = datetime.now(UTC)
    with Database(home / "kb.sqlite") as db:
        db.migrate()
        _seed_cached_kb(db, stale_at=now)
        budgeter = RateLimitBudgeter(db)
        budgeter.set_quota(
            "digikey",
            QuotaEntry(remaining_day=0, limit_day=1000, reset_at=next_utc_midnight(now)),
        )

    # Guard against ANY outbound httpx call — budgeter hard stop must prevent network access!
    def fail_if_called(self: object, *args: object, **kwargs: object) -> None:
        raise AssertionError("No outbound HTTP call should occur when remaining_day == 0")

    monkeypatch.setattr(httpx.Client, "request", fail_if_called)

    root = typer.Typer(name="epf")
    cfg_app = typer.Typer(name="config")
    root.add_typer(cfg_app, name="config")
    register_sourcing_commands(root, cfg_app)

    res = runner.invoke(
        root,
        ["search", "TPS62840", "--source", "digikey", "--json"],
    )
    assert res.exit_code == int(ExitCode.OK)
    assert "Traceback" not in res.output
    payload = orjson.loads(res.output)
    assert payload["ok"] is True
    assert payload["meta"]["degraded"] is True
    assert payload["meta"]["cache_hit"] is True
    assert payload["meta"]["stale"] is True
    assert WARN_RATE_LIMIT_EXHAUSTED in payload["warnings"]
    assert WARN_STALE_CACHE_USED in payload["warnings"]
    assert payload["data"]["results"][0]["mpn"] == "TPS62840YBGR"

    # epf config quota reflects exhausted state
    q_res = runner.invoke(root, ["config", "quota", "--json"])
    assert q_res.exit_code == int(ExitCode.OK)
    q_payload = orjson.loads(q_res.output)
    assert q_payload["data"]["providers"]["digikey"]["status"] == "exhausted"


def test_scenario8_zero_quota_and_empty_kb_exits_5_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When quota is exhausted AND no cached KB fallback exists, exit cleanly with code 5."""
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.setenv("EPF_DIGIKEY_CLIENT_ID", "synthetic_id")
    monkeypatch.setenv("EPF_DIGIKEY_CLIENT_SECRET", "synthetic_secret")
    monkeypatch.chdir(tmp_path)

    now = datetime.now(UTC)
    with Database(home / "kb.sqlite") as db:
        db.migrate()
        budgeter = RateLimitBudgeter(db)
        budgeter.set_quota(
            "digikey",
            QuotaEntry(remaining_day=0, limit_day=1000, reset_at=next_utc_midnight(now)),
        )

    root = typer.Typer(name="epf")
    cfg_app = typer.Typer(name="config")
    root.add_typer(cfg_app, name="config")
    register_sourcing_commands(root, cfg_app)

    res = runner.invoke(root, ["search", "UNSEEN_PART", "--source", "digikey", "--json"])
    assert res.exit_code == int(ExitCode.UPSTREAM_ERROR)
    assert "Traceback" not in res.output
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["meta"]["degraded"] is True
    assert WARN_RATE_LIMIT_EXHAUSTED in payload["warnings"]

    # Direct service-level assertion as well
    with Database(home / "kb.sqlite") as db:
        budgeter = RateLimitBudgeter(db)
        with (
            DigiKeyAdapter(db, budgeter=budgeter, client_id="id", client_secret="sec") as dk,
            pytest.raises(QuotaExhaustedError),
        ):
            search_parts(db, provider=dk, budgeter=budgeter, query="UNSEEN", source="digikey")
