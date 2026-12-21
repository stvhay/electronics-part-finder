"""Unit tests for RateLimitBudgeter, UTC-midnight fallback, thresholds, and caches."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from epf.core.db import Database
from epf.core.models import QuotaEntry
from epf.sourcing.base import QuotaExhaustedError
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    WARN_RATE_LIMIT_WARNING,
    RateLimitBudgeter,
    next_utc_midnight,
    parse_reset_header,
    parse_retry_after,
)


def _make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    return db


def test_next_utc_midnight_and_header_parsers() -> None:
    now = datetime(2026, 12, 21, 14, 30, 0, tzinfo=UTC)
    assert next_utc_midnight(now) == datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)

    sec, dt = parse_retry_after("120", now)
    assert sec == 120
    assert dt == now + timedelta(seconds=120)

    sec_http, dt_http = parse_retry_after("Mon, 21 Dec 2026 15:00:00 GMT", now)
    assert sec_http == 1800
    assert dt_http == datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)

    # Reset header: epoch seconds, delta seconds, and ISO-8601
    midnight_epoch = str(int(datetime(2026, 12, 22, 0, 0, tzinfo=UTC).timestamp()))
    epoch_dt = parse_reset_header(midnight_epoch, now)
    assert epoch_dt == datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
    delta_dt = parse_reset_header("600", now)
    assert delta_dt == now + timedelta(seconds=600)
    iso_dt = parse_reset_header("2026-12-22T00:00:00Z", now)
    assert iso_dt == datetime(2026, 12, 22, 0, 0, tzinfo=UTC)


def test_record_response_updates_headers_and_utc_midnight_fallback(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 1, 49, 15, tzinfo=UTC)
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: now)

        # Spike S1 observed headers: x-ratelimit-limit + x-ratelimit-remaining, NO x-ratelimit-reset
        quota, warnings, retry_after = budgeter.record_response(
            "digikey",
            200,
            {"X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "999"},
        )
        assert quota.limit_day == 1000
        assert quota.remaining_day == 999
        assert quota.reset_at == datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)
        assert warnings == []
        assert retry_after is None

        # 404 still decrements and persists quota
        quota_404, warnings_404, _ = budgeter.record_response(
            "digikey",
            404,
            {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "991"},
        )
        assert quota_404.remaining_day == 991
        assert warnings_404 == []

        persisted = budgeter.get_status("digikey")
        assert persisted.remaining_day == 991
        assert persisted.limit_day == 1000
        assert persisted.reset_at == datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def test_thresholds_80_pct_warn_and_95_pct_hard_stop(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: now)

        # 79.9% used (201 remaining) -> clean
        budgeter.record_response(
            "digikey", 200, {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "201"}
        )
        assert budgeter.check_before_request("digikey") == []

        # 80.0% used (200 remaining) -> soft warning
        _q, post_warns, _ = budgeter.record_response(
            "digikey", 200, {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "200"}
        )
        assert any(WARN_RATE_LIMIT_WARNING in w for w in post_warns)
        pre_warns = budgeter.check_before_request("digikey")
        assert any(WARN_RATE_LIMIT_WARNING in w for w in pre_warns)

        # 95.0% used (50 remaining) -> hard stop QuotaExhaustedError
        _q, post_warns_95, _ = budgeter.record_response(
            "digikey", 200, {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "50"}
        )
        assert WARN_RATE_LIMIT_EXHAUSTED in post_warns_95
        with pytest.raises(QuotaExhaustedError) as exc_info:
            budgeter.check_before_request("digikey")
        assert exc_info.value.reason == WARN_RATE_LIMIT_EXHAUSTED
        assert exc_info.value.quota is not None
        assert exc_info.value.quota.remaining_day == 50


def test_http_429_with_retry_after_and_window_rollover(tmp_path: Path) -> None:
    current = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: current[0])

        # Seed initial quota
        budgeter.record_response(
            "digikey", 200, {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "500"}
        )

        # Simulated 429 with Retry-After: 90 and remaining 0
        q, warns, retry_s = budgeter.record_response(
            "digikey",
            429,
            {
                "x-ratelimit-limit": "1000",
                "x-ratelimit-remaining": "0",
                "Retry-After": "90",
            },
        )
        assert retry_s == 90
        assert q.remaining_day == 0
        assert q.reset_at == current[0] + timedelta(seconds=90)
        assert WARN_RATE_LIMIT_EXHAUSTED in warns

        with pytest.raises(QuotaExhaustedError):
            budgeter.check_before_request("digikey")

        # Advance past Retry-After window -> quota rolls over cleanly
        current[0] = current[0] + timedelta(seconds=91)
        rolled = budgeter.get_status("digikey")
        assert rolled.remaining_day == 1000
        assert budgeter.check_before_request("digikey") == []


def test_negative_cache_24h_ttl(tmp_path: Path) -> None:
    current = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: current[0])
        assert budgeter.is_negative_cached("digikey", "part:NO_SUCH_MPN") is None

        budgeter.record_negative_cache("digikey", "part:NO_SUCH_MPN", reason="404 Not Found")
        assert budgeter.is_negative_cached("digikey", "part:NO_SUCH_MPN") == "404 Not Found"

        # Still cached at 23h59m
        current[0] = current[0] + timedelta(hours=23, minutes=59)
        assert budgeter.is_negative_cached("digikey", "part:NO_SUCH_MPN") == "404 Not Found"

        # Expired at 24h
        current[0] = current[0] + timedelta(minutes=2)
        assert budgeter.is_negative_cached("digikey", "part:NO_SUCH_MPN") is None


def test_taxonomy_cache_7_day_ttl(tmp_path: Path) -> None:
    current = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: current[0])
        payload = {"nodes": [{"category_id": 60, "name": "Ceramic Capacitors"}]}
        budgeter.set_taxonomy_cache("digikey", "categories_v4", payload)

        cached, stale = budgeter.get_taxonomy_cache("digikey", "categories_v4")
        assert cached == payload
        assert stale is False

        # Still fresh at day 6
        current[0] = current[0] + timedelta(days=6, hours=23)
        cached2, stale2 = budgeter.get_taxonomy_cache("digikey", "categories_v4")
        assert cached2 == payload
        assert stale2 is False

        # Expired at day 7 -> None by default, available with allow_stale=True
        current[0] = current[0] + timedelta(hours=2)
        cached3, stale3 = budgeter.get_taxonomy_cache("digikey", "categories_v4")
        assert cached3 is None
        assert stale3 is False

        cached4, stale4 = budgeter.get_taxonomy_cache(
            "digikey", "categories_v4", allow_stale=True
        )
        assert cached4 == payload
        assert stale4 is True


def test_get_all_statuses_persists_multiple_providers(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: now)
        budgeter.set_quota(
            "digikey",
            QuotaEntry(remaining_day=800, limit_day=1000, reset_at=next_utc_midnight(now)),
        )
        budgeter.set_quota(
            "mouser",
            QuotaEntry(remaining_day=950, limit_day=1000, reset_at=next_utc_midnight(now)),
        )
        all_q = budgeter.get_all_statuses()
        assert set(all_q.keys()) == {"digikey", "mouser"}
        assert all_q["digikey"].remaining_day == 800
        assert all_q["mouser"].remaining_day == 950
