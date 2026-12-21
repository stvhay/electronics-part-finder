"""Unit tests for Arrow, Nexar, and Farnell ProviderAdapter implementations."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from epf.core.db import Database
from epf.core.models import (
    LifecycleStatus,
    PackagingType,
    SourceTier,
    VerificationStatus,
)
from epf.sourcing.arrow import ArrowAdapter, sanitize_arrow_text
from epf.sourcing.base import (
    MissingCredentialsError,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    SearchRequest,
    UpstreamError,
)
from epf.sourcing.farnell import FarnellAdapter, sanitize_farnell_text
from epf.sourcing.nexar import WARN_NEXAR_EVAL_LIMIT, NexarAdapter

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sourcing"


def _new_db(tmp_path: Path, name: str = "kb.sqlite") -> Database:
    db = Database(tmp_path / name)
    db.migrate()
    return db


def _load_fixture(provider: str, filename: str) -> bytes:
    return (_FIXTURES / provider / filename).read_bytes()


def test_arrow_adapter_full_contract_and_guards(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    calls: list[httpx.Request] = []
    search_payload = _load_fixture("arrow", "search_buck.json")
    miss_payload = _load_fixture("arrow", "empty_miss.json")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        token = request.url.params.get("search_token", "")
        if token == "MISSING_MPN":
            return httpx.Response(200, content=miss_payload)
        if token == "RATE_LIMIT":
            return httpx.Response(429, headers={"Retry-After": "120"}, text="Too Many Requests")
        if token == "UPSTREAM_500":
            return httpx.Response(500, text="bad apikey=ARROW-SECRET-KEY-999 login=ARROW-LOGIN-888")
        return httpx.Response(200, content=search_payload)

    adapter = ArrowAdapter(
        db,
        api_login="ARROW-LOGIN-888",
        api_key="ARROW-SECRET-KEY-999",
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(adapter, ProviderAdapter)
    assert adapter.provider_name == "arrow"

    # Search
    sr = adapter.search(SearchRequest(query="TPS62840DLCR", limit=10))
    assert sr.provider == "arrow"
    assert sr.total_count == 1
    cand = sr.candidates[0]
    assert cand.part.mpn_display == "TPS62840DLCR"
    assert cand.part.lifecycle_status == LifecycleStatus.ACTIVE
    assert cand.offers[0].packaging_type == PackagingType.TR
    assert cand.offers[0].stock_qty == 12000
    assert cand.offers[0].moq == 3000
    assert cand.offers[0].lead_time_weeks == 12.0
    assert cand.offers[0].price_breaks[0].unit_price == Decimal("1.1200")
    assert all(c.source_tier == SourceTier.DISTRIBUTOR_API for c in cand.claims)
    assert all(c.verification_status == VerificationStatus.UNVERIFIED for c in cand.claims)

    # get_part + raw payload redaction
    details = adapter.get_part("TPS62840DLCR", raw=True)
    assert details.part.mpn_display == "TPS62840DLCR"
    assert details.raw_payload is not None
    raw_dump = json.dumps(details.raw_payload)
    assert "ARROW-SECRET-KEY-999" not in raw_dump
    assert "ARROW-LOGIN-888" not in raw_dump

    # get_pricing_stock
    ps = adapter.get_pricing_stock(["TPS62840DLCR", "MISSING_MPN"])
    assert len(ps.offers) == 1
    assert ps.missing_skus == ["MISSING_MPN"]

    # Negative cache prevents duplicate network request for MISSING_MPN.
    calls_before = len(calls)
    with pytest.raises(PartNotFoundError) as exc_info:
        adapter.get_part("MISSING_MPN")
    assert exc_info.value.from_negative_cache is True
    assert len(calls) == calls_before

    # get_substitutions deduplicates by (mfr, mpn).
    subs = adapter.get_substitutions("TPS62840DLCR")
    assert subs.total_raw_count == 2
    assert len(subs.substitutes) == 1
    assert subs.substitutes[0].mpn_display == "TPS62841DLCR"
    assert set(subs.substitutes[0].distributor_skus) == {
        "ARROW-TPS62841DLCR-TR",
        "ARROW-TPS62841DLCR-CT",
    }

    # Upstream error redaction.
    with pytest.raises(UpstreamError) as up_err:
        adapter.get_part("UPSTREAM_500")
    assert "ARROW-SECRET-KEY-999" not in str(up_err.value)
    assert "ARROW-LOGIN-888" not in str(up_err.value)
    assert "[REDACTED]" in sanitize_arrow_text(
        "https://api.arrow.com/x?login=abc&apikey=xyz", ["abc", "xyz"]
    )

    # 429 quota exhaustion.
    with pytest.raises(QuotaExhaustedError):
        adapter.get_part("RATE_LIMIT")
    assert adapter.rate_limit_status().remaining_minute == 0

    adapter.close()

    # Missing credentials (on a fresh DB before quota exhaustion).
    no_cred_db = _new_db(tmp_path, "no_cred_arrow.sqlite")
    no_cred = ArrowAdapter(no_cred_db, environ={})
    with pytest.raises(MissingCredentialsError):
        no_cred.search(SearchRequest(query="TPS62840"))
    no_cred.close()
    no_cred_db.close()
    db.close()


def test_nexar_adapter_oauth_graphql_eval_warning_and_guards(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    search_payload = _load_fixture("nexar", "search_imu.json")
    match_payload = _load_fixture("nexar", "multi_match_imu.json")
    token_calls = 0
    gql_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, gql_calls
        if str(request.url).endswith("/connect/token"):
            token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"nexar-tok-{token_calls}", "expires_in": 3600},
            )
        gql_calls += 1
        body: dict[str, Any] = json.loads(request.content.decode("utf-8"))
        qtext = body.get("query", "")
        variables = body.get("variables", {})

        # Simulate expired token once to test proactive 401 refresh.
        if gql_calls == 2:
            return httpx.Response(401, json={"error": "expired"})

        if "supSearchMpn" in qtext:
            qval = variables.get("q", "")
            if qval == "LIMIT_429":
                return httpx.Response(429, headers={"Retry-After": "60"}, json={})
            return httpx.Response(200, content=search_payload)

        queries = variables.get("queries", [])
        mpn_val = queries[0]["mpn"] if queries else ""
        if mpn_val == "NO_SUCH_PART":
            return httpx.Response(200, json={"data": {"supMultiMatch": [{"hits": 0, "parts": []}]}})
        if mpn_val == "GQL_LIMIT":
            return httpx.Response(
                200, json={"errors": [{"message": "Evaluation lifetime part limit reached"}]}
            )
        return httpx.Response(200, content=match_payload)

    tok_cache = tmp_path / "nexar_token.json"
    adapter = NexarAdapter(
        db,
        client_id="NEXAR-CID-123",
        client_secret="NEXAR-SEC-456",
        token_cache_path=tok_cache,
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(adapter, ProviderAdapter)
    assert adapter.provider_name == "nexar"

    # Search includes explicit evaluation cap warning.
    sr = adapter.search(SearchRequest(query="BMI270"))
    assert WARN_NEXAR_EVAL_LIMIT in sr.warnings
    assert sr.candidates[0].part.mpn_display == "BMI270"
    assert sr.candidates[0].part.package_code == "LGA-14"
    assert sr.candidates[0].part.lifecycle_status == LifecycleStatus.ACTIVE
    assert sr.candidates[0].offers[0].packaging_type == PackagingType.CT
    assert sr.candidates[0].offers[0].lead_time_weeks == 8.0
    assert all(c.source_tier == SourceTier.DISTRIBUTOR_API for c in sr.candidates[0].claims)
    assert tok_cache.is_file()

    # get_part hits 401 once, refreshes token, succeeds on retry.
    details = adapter.get_part("BMI270")
    assert token_calls == 2
    assert WARN_NEXAR_EVAL_LIMIT in details.warnings
    assert details.offers[0].stock_qty == 1800

    # get_pricing_stock
    ps = adapter.get_pricing_stock(["BMI270"])
    assert len(ps.offers) == 1
    assert WARN_NEXAR_EVAL_LIMIT in ps.warnings

    # get_substitutions deduplicates similarParts.
    subs = adapter.get_substitutions("BMI270")
    assert subs.total_raw_count == 2
    assert len(subs.substitutes) == 1
    assert subs.substitutes[0].mpn_display == "BMI323"

    # Negative caching on miss.
    with pytest.raises(PartNotFoundError):
        adapter.get_part("NO_SUCH_PART")
    gql_before = gql_calls
    with pytest.raises(PartNotFoundError) as cached_err:
        adapter.get_part("NO_SUCH_PART")
    assert cached_err.value.from_negative_cache is True
    assert gql_calls == gql_before

    # GraphQL quota error and HTTP 429 both raise QuotaExhaustedError without leaking secrets.
    with pytest.raises(QuotaExhaustedError) as gql_qerr:
        adapter.get_part("GQL_LIMIT")
    assert "NEXAR-SEC-456" not in str(gql_qerr.value)
    with pytest.raises(QuotaExhaustedError):
        adapter.search(SearchRequest(query="LIMIT_429"))

    adapter.close()

    # Missing credentials (on a fresh DB before quota exhaustion).
    no_cred_db = _new_db(tmp_path, "no_cred_nexar.sqlite")
    no_cred = NexarAdapter(no_cred_db, environ={})
    with pytest.raises(MissingCredentialsError):
        no_cred.search(SearchRequest(query="BMI270"))
    no_cred.close()
    no_cred_db.close()
    db.close()


def test_farnell_adapter_stores_redaction_and_guards(tmp_path: Path) -> None:
    db = _new_db(tmp_path)
    search_payload = _load_fixture("farnell", "search_mcu.json")
    miss_payload = _load_fixture("farnell", "empty_miss.json")
    seen_stores: list[str] = []
    req_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal req_count
        req_count += 1
        seen_stores.append(request.url.params.get("storeInfo.id", ""))
        term = request.url.params.get("term", "")
        if "NO_SUCH" in term:
            return httpx.Response(200, content=miss_payload)
        if "LIMIT_429" in term:
            return httpx.Response(429, headers={"Retry-After": "90"}, text="rate limited")
        if "ERR_502" in term:
            return httpx.Response(502, text="bad gateway callInfo.apiKey=FARNELL-SECRET-777")
        return httpx.Response(200, content=search_payload)

    uk = FarnellAdapter(
        db,
        api_key="FARNELL-SECRET-777",
        store_id="uk.farnell.com",
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(uk, ProviderAdapter)
    assert uk.provider_name == "farnell"

    sr = uk.search(SearchRequest(query="STM32U575"))
    assert sr.candidates[0].part.mpn_display == "STM32U575RIT6"
    assert sr.candidates[0].part.package_code == "LQFP-64"
    assert sr.candidates[0].offers[0].packaging_type == PackagingType.TRAY
    assert sr.candidates[0].offers[0].price_breaks[0].currency == "GBP"
    assert sr.candidates[0].offers[0].lead_time_weeks == 4.0
    assert all(c.source_tier == SourceTier.DISTRIBUTOR_API for c in sr.candidates[0].claims)

    # Newark US store defaults currency to USD.
    us = FarnellAdapter(
        db,
        api_key="FARNELL-SECRET-777",
        store_id="www.newark.com",
        transport=httpx.MockTransport(handler),
    )
    us_part = us.get_part("STM32U575RIT6")
    assert us_part.offers[0].price_breaks[0].currency == "USD"
    assert "uk.farnell.com" in seen_stores and "www.newark.com" in seen_stores
    us.close()

    # Substitutions & pricing/stock.
    subs = uk.get_substitutions("STM32U575RIT6")
    assert len(subs.substitutes) == 1
    assert subs.substitutes[0].mpn_display == "STM32U585RIT6"
    ps = uk.get_pricing_stock(["3682951", "NO_SUCH"])
    assert len(ps.offers) == 1
    assert ps.missing_skus == ["NO_SUCH"]

    # Negative cache prevents repeat HTTP calls.
    before = req_count
    with pytest.raises(PartNotFoundError) as nerr:
        uk.get_part("NO_SUCH")
    assert nerr.value.from_negative_cache is True
    assert req_count == before

    # Redaction check on upstream errors.
    with pytest.raises(UpstreamError) as uerr:
        uk.get_part("ERR_502")
    assert "FARNELL-SECRET-777" not in str(uerr.value)
    assert "[REDACTED]" in sanitize_farnell_text(
        "https://api.element14.com/catalog/products?callInfo.apiKey=SECRET", "SECRET"
    )

    # 429 quota exhaustion.
    with pytest.raises(QuotaExhaustedError):
        uk.get_part("LIMIT_429")
    assert uk.rate_limit_status().remaining_minute == 0
    uk.close()

    # Missing credentials (on a fresh DB before quota exhaustion).
    no_cred_db = _new_db(tmp_path, "no_cred_farnell.sqlite")
    no_cred = FarnellAdapter(no_cred_db, environ={})
    with pytest.raises(MissingCredentialsError):
        no_cred.search(SearchRequest(query="STM32"))
    no_cred.close()
    no_cred_db.close()
    db.close()
