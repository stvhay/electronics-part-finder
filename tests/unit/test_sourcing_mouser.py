"""Offline fixture-replay and unit tests for MouserAdapter (Search API v1)."""

from __future__ import annotations

import logging
import os
import traceback
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import orjson
import pytest

from epf.core.config import EpfConfig, SecretHookConfig
from epf.core.db import Database
from epf.core.models import (
    LifecycleStatus,
    PackagingType,
    QuotaEntry,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.sourcing.base import (
    MissingCredentialsError,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    SearchRequest,
    UpstreamError,
)
from epf.sourcing.mouser import (
    MOUSER_DEFAULT_BASE_URL,
    MOUSER_MAX_PARTNUMBERS_PER_CALL,
    MOUSER_MAX_RESULTS_PER_CALL,
    MOUSER_PROVIDER,
    MOUSER_RATE_LIMIT_DAY,
    MOUSER_RATE_LIMIT_MINUTE,
    MouserAdapter,
    normalize_mouser_lifecycle,
    parse_mouser_availability,
    parse_mouser_lead_time,
    parse_mouser_price,
)
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    WARN_RATE_LIMIT_WARNING,
    RateLimitBudgeter,
    next_utc_midnight,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "sourcing" / "mouser"


def _load_fixture(name: str) -> dict[str, Any]:
    return dict(orjson.loads((FIXTURE_DIR / name).read_bytes()))


def _make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    return db


def test_mouser_implements_provider_adapter_and_constants(tmp_path: Path) -> None:
    assert MOUSER_PROVIDER == "mouser"
    assert MOUSER_DEFAULT_BASE_URL == "https://api.mouser.com/api/v1"
    assert MOUSER_RATE_LIMIT_MINUTE == 30
    assert MOUSER_RATE_LIMIT_DAY == 1000
    assert MOUSER_MAX_RESULTS_PER_CALL == 50
    assert MOUSER_MAX_PARTNUMBERS_PER_CALL == 10

    with _make_db(tmp_path) as db, MouserAdapter(db, api_key="SYNTHETIC_KEY") as mouser:
        assert isinstance(mouser, ProviderAdapter)
        assert mouser.provider_name == "mouser"
        assert mouser.rate_limit_status() == QuotaEntry()


def test_missing_credentials_and_secret_resolution(tmp_path: Path) -> None:
    # Missing key raises MissingCredentialsError with zero HTTP calls.
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_load_fixture("partnumber_empty_miss.json"))

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(db, environ={}, transport=httpx.MockTransport(handler)) as mouser,
        pytest.raises(MissingCredentialsError) as exc_info,
    ):
        mouser.get_part("TPS62840YBGR")
    assert exc_info.value.provider == "mouser"
    assert called is False

    # Resolves from EPF_MOUSER_API_KEY env var.
    seen_keys: list[str] = []

    def capture_handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.url.params.get("apiKey", ""))
        return httpx.Response(200, json=_load_fixture("partnumber_exact_match.json"))

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            environ={"EPF_MOUSER_API_KEY": "ENV_MOUSER_KEY_123"},
            transport=httpx.MockTransport(capture_handler),
        ) as mouser,
    ):
        res = mouser.get_part("TPS62840YBGR")
        assert res.part.mpn_norm == "TPS62840YBGR"
    assert seen_keys == ["ENV_MOUSER_KEY_123"]

    # Resolves from [secrets.mouser_api_key] command hook in EpfConfig.
    cfg = EpfConfig(secrets={"mouser_api_key": SecretHookConfig(command="printf HOOK_KEY_456")})
    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            config=cfg,
            environ={},
            transport=httpx.MockTransport(capture_handler),
        ) as mouser,
    ):
        mouser.get_part("TPS62840YBGR")
    assert seen_keys[-1] == "HOOK_KEY_456"


def test_zero_secret_leakage_across_errors_tracebacks_logs_and_sqlite(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_marker = "SYNTHETIC_MOUSER_KEY_999"

    # 1. httpx transport error whose message explicitly contains ?apiKey=SYNTHETIC_MOUSER_KEY_999
    def transport_boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"Connection failed for {request.url}",
            request=request,
        )

    with (
        caplog.at_level(logging.DEBUG),
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key=secret_marker,
            transport=httpx.MockTransport(transport_boom),
        ) as mouser,
    ):
        with pytest.raises(UpstreamError) as exc_info:
            mouser.search(SearchRequest(query="10uF"))

        err = exc_info.value
        assert secret_marker not in str(err)
        assert secret_marker not in repr(err)
        assert "apiKey=" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        formatted_tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        assert secret_marker not in formatted_tb

    # 2. QuotaExhaustedError when upstream error JSON echoes the URL + key
    def rate_limit_echo_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Errors": [
                    {
                        "Id": 0,
                        "Code": "TooManyRequests",
                        "Message": f"Rate limit exceeded for {request.url}",
                    }
                ],
                "SearchResults": None,
            },
        )

    with (
        caplog.at_level(logging.DEBUG),
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key=secret_marker,
            transport=httpx.MockTransport(rate_limit_echo_handler),
        ) as mouser,
    ):
        with pytest.raises(QuotaExhaustedError) as q_exc:
            mouser.get_part("TPS62840YBGR")

        q_err = q_exc.value
        assert secret_marker not in str(q_err)
        assert "apiKey=SYNTHETIC" not in str(q_err)
        assert q_err.__cause__ is None
        assert q_err.__context__ is None

    # 3. Successful call logs (httpx INFO) and SQLite database bytes must NEVER contain secret
    def ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_load_fixture("partnumber_exact_match.json"))

    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    with (
        caplog.at_level(logging.DEBUG),
        _make_db(ok_dir) as db,
        MouserAdapter(
            db,
            api_key=secret_marker,
            transport=httpx.MockTransport(ok_handler),
        ) as mouser,
    ):
        mouser.get_part("TPS62840YBGR", raw=True)

    assert len(caplog.records) > 0
    for record in caplog.records:
        rendered = record.getMessage()
        assert secret_marker not in rendered

    db_bytes = (ok_dir / "kb.sqlite").read_bytes()
    assert secret_marker.encode("utf-8") not in db_bytes


def test_keyword_search_50_cap_instock_and_normalization(tmp_path: Path) -> None:
    fixture = _load_fixture("keyword_search_mlcc.json")
    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path.endswith("/search/keyword")
        assert request.url.params.get("apiKey") == "SYNTHETIC_KEY"
        captured_payloads.append(dict(orjson.loads(request.content)))
        return httpx.Response(200, json=fixture)

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
        ) as mouser,
    ):
        res = mouser.search(
            SearchRequest(
                query="10uF 0402 X5R",
                in_stock_only=True,
                limit=100,  # Must be capped to 50
                offset=10,
                raw=True,
            )
        )

        req_body = captured_payloads[0]["SearchByKeywordRequest"]
        assert req_body["keyword"] == "10uF 0402 X5R"
        assert req_body["records"] == 50
        assert req_body["startingRecord"] == 10
        assert req_body["searchOptions"] == "InStock"

        assert res.provider == "mouser"
        assert res.total_count == 42
        assert res.next_cursor == "12"
        assert len(res.candidates) == 2
        assert res.raw_payload is not None

        # Candidate 1: Murata MLCC
        c1 = res.candidates[0]
        assert c1.part.manufacturer_norm == "murata"
        assert c1.part.mpn_norm == "GRM155R60J106ME05D"
        assert c1.part.base_electrical_key == "murata:GRM155R60J106ME05"
        assert c1.part.category == "capacitors"
        assert c1.part.lifecycle_status == LifecycleStatus.ACTIVE
        assert c1.part.rohs_status == "RoHS Compliant"
        assert c1.part.package_code == "0402_1005M"
        assert c1.part.length_m == pytest.approx(0.001)
        assert c1.part.width_m == pytest.approx(0.0005)
        assert c1.part.max_height_m == pytest.approx(0.0007)
        assert c1.part.temp_min_c == pytest.approx(-55.0)
        assert c1.part.temp_max_c == pytest.approx(85.0)

        assert len(c1.offers) == 1
        o1 = c1.offers[0]
        assert o1.distributor_sku == "81-GRM155R60J106ME05"
        assert o1.stock_qty == 1234
        assert o1.packaging_type == PackagingType.CT
        assert o1.moq == 1
        assert o1.order_multiple == 1
        assert o1.lead_time_weeks == pytest.approx(12.0)
        assert [pb.unit_price for pb in o1.price_breaks] == [
            Decimal("0.1234"),
            Decimal("0.0450"),
            Decimal("0.0215"),
        ]
        assert all(pb.currency == "USD" for pb in o1.price_breaks)

        # SpecClaims emitted with DISTRIBUTOR_API & UNVERIFIED
        claim_by_key = {cl.attr_key: cl for cl in c1.claims}
        assert claim_by_key["capacitance_f"].value_json["value"] == pytest.approx(10e-6)
        assert claim_by_key["voltage_rated_v"].value_json["value"] == pytest.approx(6.3)
        assert claim_by_key["dielectric"].value_json["value"] == "X5R"
        assert claim_by_key["tolerance_pct"].value_json["value"] == pytest.approx(20.0)
        assert all(cl.source_tier == SourceTier.DISTRIBUTOR_API for cl in c1.claims)
        assert all(cl.verification_status == VerificationStatus.UNVERIFIED for cl in c1.claims)

        # Candidate 2: Samsung MLCC (Factory Special Order, EUR prices, 84 Days, New Product)
        c2 = res.candidates[1]
        assert c2.part.manufacturer_norm == "samsung_electro_mechanics"
        assert c2.part.lifecycle_status == LifecycleStatus.ACTIVE
        o2 = c2.offers[0]
        assert o2.stock_qty == 0
        assert o2.lead_time_weeks == pytest.approx(12.0)
        assert o2.moq == 10
        assert o2.order_multiple == 10
        assert o2.packaging_type == PackagingType.TR
        assert o2.price_breaks[0].unit_price == Decimal("1.23")
        assert o2.price_breaks[0].currency == "EUR"
        assert o2.price_breaks[1].unit_price == Decimal("1234.56")
        assert o2.price_breaks[1].currency == "EUR"


def test_get_part_exact_match_and_negative_cache_24h(tmp_path: Path) -> None:
    exact_fixture = _load_fixture("partnumber_exact_match.json")
    miss_fixture = _load_fixture("partnumber_empty_miss.json")
    current = [datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)]
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        body = orjson.loads(request.content)
        pn = body["SearchByPartRequest"]["mouserPartNumber"]
        if pn == "TPS62840YBGR":
            return httpx.Response(200, json=exact_fixture)
        return httpx.Response(200, json=miss_fixture)

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
            clock=lambda: current[0],
        ) as mouser,
    ):
        res = mouser.get_part("TPS62840YBGR")
        assert res.part.manufacturer_norm == "texas_instruments"
        assert res.part.mpn_norm == "TPS62840YBGR"
        assert res.part.base_electrical_key == "texas_instruments:TPS62840YBG"
        assert res.part.lifecycle_status == LifecycleStatus.NRND
        assert res.part.category == "power_ics"
        assert res.part.aec_q_grade == "AEC-Q100"
        assert res.part.msl_level == "Level 1"
        assert res.part.temp_min_c == pytest.approx(-40.0)
        assert res.part.temp_max_c == pytest.approx(125.0)
        assert res.part.max_height_m == pytest.approx(0.0005)
        assert (
            res.part.primary_datasheet_url
            == "https://www.mouser.com/datasheet/2/405/tps62840-example.pdf"
        )

        offer = res.offers[0]
        assert offer.stock_qty == 2450
        assert offer.lead_time_weeks == pytest.approx(10.0 / 7.0)
        # Malformed third price break ("bad-price") skipped cleanly without crashing
        assert len(offer.price_breaks) == 2
        assert offer.price_breaks[0].unit_price == Decimal("1.8900")
        assert offer.price_breaks[0].currency == "USD"
        assert offer.price_breaks[1].unit_price == Decimal("1.42")
        assert offer.price_breaks[1].currency == "EUR"

        claims = {cl.attr_key: cl for cl in res.claims}
        assert claims["v_in_min_v"].value_json["value"] == pytest.approx(1.8)
        assert claims["v_in_max_v"].value_json["value"] == pytest.approx(6.5)
        assert claims["v_out_min_v"].value_json["value"] == pytest.approx(0.8)
        assert claims["v_out_max_v"].value_json["value"] == pytest.approx(3.6)
        assert claims["i_out_max_a"].value_json["value"] == pytest.approx(0.75)
        assert claims["f_sw_hz"].value_json["value"] == pytest.approx(1.8e6)
        assert claims["topology"].value_json["value"] == "buck"

        # Miss -> PartNotFoundError and negative cached for 24h
        calls_before_miss = http_calls
        with pytest.raises(PartNotFoundError) as exc1:
            mouser.get_part("NON_EXISTENT_PART_99")
        assert exc1.value.from_negative_cache is False
        assert http_calls == calls_before_miss + 1

        # Immediate repeat -> 0 HTTP calls!
        with pytest.raises(PartNotFoundError) as exc2:
            mouser.get_part("NON_EXISTENT_PART_99")
        assert exc2.value.from_negative_cache is True
        assert http_calls == calls_before_miss + 1

        # Still negative-cached at 23h59m
        current[0] = current[0] + timedelta(hours=23, minutes=59)
        with pytest.raises(PartNotFoundError) as exc3:
            mouser.get_part("NON_EXISTENT_PART_99")
        assert exc3.value.from_negative_cache is True
        assert http_calls == calls_before_miss + 1

        # Expired after 24h -> hits HTTP again
        current[0] = current[0] + timedelta(minutes=2)
        with pytest.raises(PartNotFoundError) as exc4:
            mouser.get_part("NON_EXISTENT_PART_99")
        assert exc4.value.from_negative_cache is False
        assert http_calls == calls_before_miss + 2


def test_get_pricing_stock_batches_12_skus_into_10_plus_2_with_partial_miss(
    tmp_path: Path,
) -> None:
    batch_10 = _load_fixture("partnumber_batch_10.json")
    exact_1 = _load_fixture("partnumber_exact_match.json")
    captured_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        query = body["SearchByPartRequest"]["mouserPartNumber"]
        captured_queries.append(query)
        parts_in_query = query.split("|")
        if len(parts_in_query) == 10:
            return httpx.Response(200, json=batch_10)
        # Second batch of 2: 1 found (595-TPS62840YBGR), 1 missing (999-MISSING-SKU)
        return httpx.Response(200, json=exact_1)

    ten_skus = [p["MouserPartNumber"] for p in batch_10["SearchResults"]["Parts"]]
    assert len(ten_skus) == 10
    # Include a duplicate and whitespace to test deduplication + order preservation
    input_skus = [
        *ten_skus,
        ten_skus[0],  # duplicate
        "  ",  # blank
        "595-TPS62840YBGR",
        "999-MISSING-SKU",
    ]

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
        ) as mouser,
    ):
        res = mouser.get_pricing_stock(input_skus)

        # Exactly 2 batched HTTP calls: 10 SKUs + 2 SKUs
        assert len(captured_queries) == 2
        assert len(captured_queries[0].split("|")) == 10
        assert captured_queries[1] == "595-TPS62840YBGR|999-MISSING-SKU"

        assert len(res.offers) == 11
        assert res.missing_skus == ["999-MISSING-SKU"]
        assert [o.distributor_sku for o in res.offers] == [*ten_skus, "595-TPS62840YBGR"]

        # Empty input makes 0 calls
        empty_res = mouser.get_pricing_stock(["", "  "])
        assert empty_res.offers == []
        assert empty_res.missing_skus == []
        assert len(captured_queries) == 2


def test_get_substitutions_extracts_suggested_replacement(tmp_path: Path) -> None:
    exact_fixture = _load_fixture("partnumber_exact_match.json")
    kw_fixture = _load_fixture("keyword_search_mlcc.json")

    def handler(request: httpx.Request) -> httpx.Response:
        pn = orjson.loads(request.content)["SearchByPartRequest"]["mouserPartNumber"]
        if pn == "TPS62840YBGR":
            return httpx.Response(200, json=exact_fixture)
        # Return Samsung part with empty SuggestedReplacement
        return httpx.Response(
            200,
            json={
                "Errors": [],
                "SearchResults": {
                    "NumberOfResult": 1,
                    "Parts": [kw_fixture["SearchResults"]["Parts"][1]],
                },
            },
        )

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
        ) as mouser,
    ):
        sub_res = mouser.get_substitutions("TPS62840YBGR")
        assert sub_res.provider == "mouser"
        assert sub_res.queried_identifier == "TPS62840YBGR"
        assert sub_res.total_raw_count == 2
        assert len(sub_res.substitutes) == 2
        assert sub_res.substitutes[0].mpn_norm == "TPS62840DLCR"
        assert sub_res.substitutes[0].manufacturer_norm == "texas_instruments"
        assert sub_res.substitutes[0].substitute_type == "SuggestedReplacement"
        assert sub_res.substitutes[1].mpn_norm == "595-TPS62842DGRR"
        assert sub_res.substitutes[1].distributor_skus == ["595-TPS62842DGRR"]

        empty_subs = mouser.get_substitutions("CL05A106MQ5NUNC")
        assert empty_subs.substitutes == []
        assert empty_subs.total_raw_count == 0


def test_client_side_quota_decrement_and_minute_rollover_preserves_daily_quota(
    tmp_path: Path,
) -> None:
    fixture = _load_fixture("partnumber_exact_match.json")
    current = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        # No rate-limit headers from Mouser -> pure client-side tracking
        return httpx.Response(200, json=fixture)

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
            clock=lambda: current[0],
        ) as mouser,
    ):
        # First call initializes 30/min and 1000/day, decrements to 29/min and 999/day
        mouser.get_part("TPS62840YBGR")
        q1 = mouser.rate_limit_status()
        assert q1.limit_day == 1000
        assert q1.remaining_day == 999
        assert q1.limit_minute == 30
        assert q1.remaining_minute == 29

        # Make 4 more calls within the same minute -> 25/min, 995/day
        current[0] = current[0] + timedelta(seconds=10)
        for _ in range(4):
            mouser.get_part("TPS62840YBGR")
        q5 = mouser.rate_limit_status()
        assert q5.remaining_day == 995
        assert q5.remaining_minute == 25

        # Advance 61s past minute window start -> minute resets to 30, daily MUST stay 995!
        current[0] = datetime(2026, 12, 21, 12, 1, 1, tzinfo=UTC)
        q_rolled = mouser.rate_limit_status()
        assert q_rolled.remaining_minute == 30
        assert q_rolled.remaining_day == 995

        # Exhaust all 30 calls in a burst within 10s -> 31st call raises QuotaExhaustedError
        for _ in range(30):
            mouser.get_part("TPS62840YBGR")
        q_burst = mouser.rate_limit_status()
        assert q_burst.remaining_minute == 0
        assert q_burst.remaining_day == 965

        calls_at_burst = http_calls
        with pytest.raises(QuotaExhaustedError):
            mouser.get_part("TPS62840YBGR")
        assert http_calls == calls_at_burst  # Blocked before HTTP!

        # Advance 61s -> minute burst recovers to 30, daily STILL 965!
        current[0] = current[0] + timedelta(seconds=61)
        q_after_burst = mouser.rate_limit_status()
        assert q_after_burst.remaining_minute == 30
        assert q_after_burst.remaining_day == 965

        # Advance past UTC midnight -> BOTH daily (1000) and minute (30) reset!
        current[0] = datetime(2026, 12, 22, 0, 0, 1, tzinfo=UTC)
        q_midnight = mouser.rate_limit_status()
        assert q_midnight.remaining_day == 1000
        assert q_midnight.remaining_minute == 30


def test_quota_80_pct_warning_95_pct_hard_stop_and_header_sync(tmp_path: Path) -> None:
    fixture = _load_fixture("partnumber_exact_match.json")
    now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC)
    http_calls = 0

    def header_sync_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(
            200,
            json=fixture,
            headers={
                "X-RateLimit-Limit": "1000",
                "X-RateLimit-Remaining": "195",
                "X-RateLimit-Limit-Minute": "30",
                "X-RateLimit-Remaining-Minute": "22",
            },
        )

    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db, clock=lambda: now)
        with MouserAdapter(
            db,
            budgeter=budgeter,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(header_sync_handler),
            clock=lambda: now,
        ) as mouser:
            # Seed 80% used (200/1000 remaining) -> soft warning returned, call allowed
            budgeter.set_quota(
                MOUSER_PROVIDER,
                QuotaEntry(
                    remaining_day=200,
                    limit_day=1000,
                    remaining_minute=30,
                    limit_minute=30,
                    reset_at=next_utc_midnight(now),
                ),
            )
            res = mouser.get_part("TPS62840YBGR")
            assert any(WARN_RATE_LIMIT_WARNING in w for w in res.warnings)
            # Server headers synced into SQLite
            q = mouser.rate_limit_status()
            assert q.remaining_day == 195
            assert q.remaining_minute == 22

            # Seed 95% used (50/1000 remaining) -> hard stop, 0 HTTP calls!
            budgeter.set_quota(
                MOUSER_PROVIDER,
                QuotaEntry(
                    remaining_day=50,
                    limit_day=1000,
                    remaining_minute=30,
                    limit_minute=30,
                    reset_at=next_utc_midnight(now),
                ),
            )
            calls_before = http_calls
            with pytest.raises(QuotaExhaustedError) as exc_info:
                mouser.get_part("TPS62840YBGR")
            assert exc_info.value.reason == WARN_RATE_LIMIT_EXHAUSTED
            assert http_calls == calls_before


def test_http_429_and_json_too_many_requests_handling(tmp_path: Path) -> None:
    tmr_fixture = _load_fixture("error_too_many_requests.json")
    current = [datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)]

    # 1. HTTP 429 with Retry-After
    def handler_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "45"})

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler_429),
            clock=lambda: current[0],
        ) as mouser,
    ):
        with pytest.raises(QuotaExhaustedError) as exc_429:
            mouser.search(SearchRequest(query="resistor"))
        assert exc_429.value.provider == "mouser"
        assert exc_429.value.retry_after_seconds == 45
        assert exc_429.value.quota is not None
        assert exc_429.value.quota.remaining_minute == 0
        # Daily quota was decremented (999), not wiped to 0 by short 45s Retry-After
        assert exc_429.value.quota.remaining_day == 999

    # 2. HTTP 200 with JSON Errors[].Code == "TooManyRequests"
    calls = 0

    def handler_json_tmr(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=tmr_fixture)

    with (
        _make_db(tmp_path / "tmr") as db2,
        MouserAdapter(
            db2,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler_json_tmr),
            clock=lambda: current[0],
        ) as mouser2,
    ):
        with pytest.raises(QuotaExhaustedError) as exc_tmr:
            mouser2.get_part("TPS62840YBGR")
        assert exc_tmr.value.reason == WARN_RATE_LIMIT_EXHAUSTED
        assert "TooManyRequests" in str(exc_tmr.value)
        assert exc_tmr.value.quota is not None
        assert exc_tmr.value.quota.remaining_minute == 0
        assert calls == 1

        # Subsequent call immediately blocked by persisted exhaustion (0 extra HTTP calls)
        with pytest.raises(QuotaExhaustedError):
            mouser2.get_part("TPS62840YBGR")
        assert calls == 1

    # 3. JSON DailyLimitExceeded marks daily remaining = 0
    def handler_daily_limit(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Errors": [
                    {
                        "Id": 0,
                        "Code": "RequestLimitExceeded",
                        "Message": "Maximum number of calls per day exceeded.",
                    }
                ],
                "SearchResults": None,
            },
        )

    with (
        _make_db(tmp_path / "daily") as db3,
        MouserAdapter(
            db3,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler_daily_limit),
            clock=lambda: current[0],
        ) as mouser3,
    ):
        with pytest.raises(QuotaExhaustedError) as exc_daily:
            mouser3.get_part("TPS62840YBGR")
        assert exc_daily.value.quota is not None
        assert exc_daily.value.quota.remaining_day == 0


def test_auth_errors_and_base_url_override(tmp_path: Path) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(f"{request.url.scheme}://{request.url.host}{request.url.path}")
        if "partnumber" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "Errors": [
                        {"Id": 0, "Code": "InvalidUniqueIdentifier", "Message": "Invalid API key."}
                    ],
                    "SearchResults": None,
                },
            )
        return httpx.Response(401, text="Unauthorized")

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="BAD_KEY",
            base_url="https://mock.mouser.local/v1/",
            transport=httpx.MockTransport(handler),
        ) as mouser,
    ):
        with pytest.raises(MissingCredentialsError):
            mouser.search(SearchRequest(query="test"))
        with pytest.raises(MissingCredentialsError):
            mouser.get_part("TPS62840YBGR")

    assert seen_urls == [
        "https://mock.mouser.local/v1/search/keyword",
        "https://mock.mouser.local/v1/search/partnumber",
    ]


def test_malformed_json_non_dict_root_and_http_500_raise_upstream_error(tmp_path: Path) -> None:
    responses = [
        httpx.Response(
            200,
            content=b"{not-valid-json",
            headers={"content-type": "application/json"},
        ),
        httpx.Response(200, json=["not", "a", "dict"]),
        httpx.Response(500, text="Internal Server Error"),
        httpx.Response(503, text="Service Unavailable"),
    ]
    idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    with (
        _make_db(tmp_path) as db,
        MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
        ) as mouser,
    ):
        with pytest.raises(UpstreamError) as e1:
            mouser.search(SearchRequest(query="a"))
        assert "Malformed JSON" in str(e1.value)

        with pytest.raises(UpstreamError) as e2:
            mouser.search(SearchRequest(query="b"))
        assert "Malformed JSON" in str(e2.value)

        with pytest.raises(UpstreamError) as e3:
            mouser.search(SearchRequest(query="c"))
        assert e3.value.status_code == 500

        with pytest.raises(UpstreamError) as e4:
            mouser.search(SearchRequest(query="d"))
        assert e4.value.status_code == 503


def test_mouser_preserves_higher_trust_datasheet_claim_conflict(tmp_path: Path) -> None:
    fixture = _load_fixture("keyword_search_mlcc.json")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture)

    with _make_db(tmp_path) as db:
        db.insert_claim(
            SpecClaim(
                scope=Scope.GLOBAL,
                subject_key="murata:GRM155R60J106ME05",
                package_code="0402_1005M",
                attr_key="max_height_m",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.00065, "unit": "m"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256="b" * 64, page_num=3),
                verbatim_quote="Max thickness 0.65 mm",
                extractor_id="agent-tier2",
                verification_status=VerificationStatus.CROSS_CHECKED,
            )
        )
        with MouserAdapter(
            db,
            api_key="SYNTHETIC_KEY",
            transport=httpx.MockTransport(handler),
        ) as mouser:
            mouser.search(SearchRequest(query="GRM155R60J106ME05D"))

        group = db.get_claim_group(
            "murata:GRM155R60J106ME05",
            "max_height_m",
            package_code="0402_1005M",
        )
        assert len(group.active_claims) == 2
        assert group.has_conflict is True
        assert group.effective_claim is not None
        assert group.effective_claim.source_tier == SourceTier.DATASHEET_VERIFIED
        assert group.effective_claim.value_json["value"] == pytest.approx(0.00065)


def test_defensive_parsers_availability_price_lead_time_lifecycle() -> None:
    # Availability
    assert parse_mouser_availability("1,234 In Stock") == 1234
    assert parse_mouser_availability("42 in stock") == 42
    assert parse_mouser_availability("0") == 0
    assert parse_mouser_availability("None") == 0
    assert parse_mouser_availability("Factory Special Order") == 0
    assert parse_mouser_availability("On Order") == 0
    assert parse_mouser_availability("500 On Order") == 0
    assert parse_mouser_availability("", fallback_in_stock="350") == 350
    assert parse_mouser_availability(None) == 0

    # PriceBreaks Decimal + currency normalization
    assert parse_mouser_price("$0.1234", "USD") == (Decimal("0.1234"), "USD")
    assert parse_mouser_price("$1,234.56", None) == (Decimal("1234.56"), "USD")
    assert parse_mouser_price("$1,200", "USD") == (Decimal("1200"), "USD")
    assert parse_mouser_price("€1,23", "EUR") == (Decimal("1.23"), "EUR")
    assert parse_mouser_price("€1,23", None) == (Decimal("1.23"), "EUR")
    assert parse_mouser_price("1.234,56", "EUR") == (Decimal("1234.56"), "EUR")
    assert parse_mouser_price("€0,125", "EUR") == (Decimal("0.125"), "EUR")
    assert parse_mouser_price("£0.50", None) == (Decimal("0.50"), "GBP")
    assert parse_mouser_price("Call", "USD") == (None, "USD")
    assert parse_mouser_price("-1.25", "USD") == (None, "USD")
    assert parse_mouser_price(None, "USD") == (None, "USD")

    # LeadTime
    assert parse_mouser_lead_time("12 Weeks") == pytest.approx(12.0)
    assert parse_mouser_lead_time("1 Week") == pytest.approx(1.0)
    assert parse_mouser_lead_time("84 Days") == pytest.approx(12.0)
    assert parse_mouser_lead_time("10 Days") == pytest.approx(10.0 / 7.0)
    assert parse_mouser_lead_time("6-8 Weeks") == pytest.approx(8.0)
    assert parse_mouser_lead_time("None") is None
    assert parse_mouser_lead_time("Factory Special Order") is None
    assert parse_mouser_lead_time(None) is None

    # LifecycleStatus
    assert normalize_mouser_lifecycle("New Product") == LifecycleStatus.ACTIVE
    assert normalize_mouser_lifecycle("Active") == LifecycleStatus.ACTIVE
    assert normalize_mouser_lifecycle("Not Recommended for New Designs") == LifecycleStatus.NRND
    assert normalize_mouser_lifecycle("NRND") == LifecycleStatus.NRND
    assert normalize_mouser_lifecycle("End of Life") == LifecycleStatus.EOL
    assert normalize_mouser_lifecycle("Obsolete") == LifecycleStatus.OBSOLETE
    assert normalize_mouser_lifecycle("Last Time Buy") == LifecycleStatus.LTB
    assert normalize_mouser_lifecycle("Preliminary") == LifecycleStatus.PREVIEW
    assert normalize_mouser_lifecycle("", is_discontinued="true") == LifecycleStatus.OBSOLETE
    assert normalize_mouser_lifecycle("") == LifecycleStatus.UNKNOWN


@pytest.mark.live
def test_mouser_live_smoke(tmp_path: Path) -> None:
    """Opt-in live Mouser API smoke test (skipped unless explicitly enabled)."""
    if os.environ.get("EPF_RUN_LIVE_TESTS") != "1" or not os.environ.get("EPF_MOUSER_API_KEY"):
        pytest.skip(
            "Set EPF_RUN_LIVE_TESTS=1 and EPF_MOUSER_API_KEY and run `pytest -m live` "
            "for live Mouser smoke test."
        )

    with _make_db(tmp_path) as db, MouserAdapter(db) as mouser:
        res = mouser.get_part("TPS62840YBGR")
        assert res.part.mpn_norm == "TPS62840YBGR"
        assert res.quota is not None
        assert res.quota.limit_day == MOUSER_RATE_LIMIT_DAY
