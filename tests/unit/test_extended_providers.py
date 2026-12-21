"""Unit tests for Arrow, Nexar, and Farnell ProviderAdapter implementations."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx
import pytest

from epf.core.db import Database
from epf.core.models import (
    LifecycleStatus,
    PackagingType,
    QuotaEntry,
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

    # GraphQL quota error and HTTP 429 each run on isolated DBs with exact call-count checks (P3).
    gql_before_limit = gql_calls
    with pytest.raises(QuotaExhaustedError) as gql_qerr:
        adapter.get_part("GQL_LIMIT")
    assert "NEXAR-SEC-456" not in str(gql_qerr.value)
    assert gql_calls == gql_before_limit + 1
    # Subsequent call on same DB is blocked locally without hitting transport.
    with pytest.raises(QuotaExhaustedError):
        adapter.get_part("BMI270")
    assert gql_calls == gql_before_limit + 1

    adapter.close()

    # Isolated DB for HTTP 429 so transport is genuinely exercised.
    db_429 = _new_db(tmp_path, "nexar_429_isolated.sqlite")
    gql_before_429 = gql_calls
    with NexarAdapter(
        db_429,
        client_id="NEXAR-CID-123",
        client_secret="NEXAR-SEC-456",
        token_cache_path=tok_cache,
        transport=httpx.MockTransport(handler),
    ) as adapter_429:
        with pytest.raises(QuotaExhaustedError):
            adapter_429.search(SearchRequest(query="LIMIT_429"))
        assert gql_calls == gql_before_429 + 1
        # Blocked locally after 429 persistence (0 extra GraphQL calls).
        with pytest.raises(QuotaExhaustedError):
            adapter_429.search(SearchRequest(query="BMI270"))
        assert gql_calls == gql_before_429 + 1
    db_429.close()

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


# =============================================================================
# Verify-M7c R1 Closure Tests: F6, F7, F8
# =============================================================================


def _assert_no_sentinels(text: str, sentinels: list[str], *, context: str) -> None:
    for secret in sentinels:
        for variant in (secret, quote(secret, safe=""), quote_plus(secret)):
            assert variant not in text, f"Secret sentinel leaked in {context}: {variant!r}"


def test_f6_all_providers_scrub_credentials_before_models_raw_logs_and_db(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F6: All 3 providers scrub raw/encoded credentials & refreshed bearer tokens everywhere."""
    caplog.set_level(logging.DEBUG)

    # --- 1. Arrow ---
    arrow_login = "ARW/LOGIN+SECRET 111"
    arrow_key = "ARW/KEY+SECRET=222"
    arrow_secrets = [arrow_login, arrow_key]
    arrow_db_path = tmp_path / "arrow_f6.sqlite"
    arrow_db = _new_db(tmp_path, "arrow_f6.sqlite")

    def arrow_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("search_token", "")
        if tok == "BOOM":
            return httpx.Response(
                500,
                text=f"err login={quote_plus(arrow_login)} apikey={quote(arrow_key, safe='')}",
            )
        ds_url = f"https://example.invalid/ds.pdf?apikey={quote(arrow_key, safe='')}"
        buy_url = f"https://example.invalid/buy?login={quote_plus(arrow_login)}"
        payload = {
            "itemserviceresult": {
                "metadata": {"totalResults": 1},
                "data": [
                    {
                        "PartList": [
                            {
                                "partNum": "TPS62840DLCR",
                                "manufacturer": {"mfrName": "Texas Instruments"},
                                "desc": (
                                    f"Buck {arrow_key} enc={quote(arrow_key, safe='')} "
                                    f"login={quote_plus(arrow_login)}"
                                ),
                                "packageType": "VSON-8",
                                "lifeCycleStatus": "Active",
                                "dataSheetUrl": ds_url,
                                f"echo_{arrow_key}": f"val_{arrow_login}",
                                "InvOrg": {
                                    "webSites": [
                                        {
                                            "sources": [
                                                {
                                                    "currency": "USD",
                                                    "sourceParts": [
                                                        {
                                                            "sourcePartId": "ARROW-SKU-1",
                                                            "buyUrl": buy_url,
                                                            "Availability": [{"fohQty": 100}],
                                                            "Prices": {
                                                                "resaleList": [
                                                                    {"minQty": 1, "price": "1.0"}
                                                                ]
                                                            },
                                                        }
                                                    ],
                                                }
                                            ]
                                        }
                                    ]
                                },
                                "crossReferences": [
                                    {
                                        "partNum": "TPS62841DLCR",
                                        "manufacturer": "Texas Instruments",
                                        "desc": f"Sub echo {arrow_key}",
                                        "buyUrl": f"https://example.invalid/sub?k={arrow_key}",
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        }
        return httpx.Response(200, json=payload)

    with ArrowAdapter(
        arrow_db,
        api_login=arrow_login,
        api_key=arrow_key,
        transport=httpx.MockTransport(arrow_handler),
    ) as arrow:
        for raw_flag in (False, True):
            sr = arrow.search(SearchRequest(query="TPS62840DLCR", raw=raw_flag))
            _assert_no_sentinels(sr.model_dump_json(), arrow_secrets, context="arrow.search")
            gp = arrow.get_part("TPS62840DLCR", raw=raw_flag)
            _assert_no_sentinels(gp.model_dump_json(), arrow_secrets, context="arrow.get_part")
            persisted = arrow_db.upsert_part(gp.part)
            for off in gp.offers:
                arrow_db.upsert_offer(off.model_copy(update={"part_id": persisted.part_id}))
            for cl in gp.claims:
                arrow_db.insert_claim(cl)
        ps = arrow.get_pricing_stock(["TPS62840DLCR"])
        _assert_no_sentinels(ps.model_dump_json(), arrow_secrets, context="arrow.pricing")
        subs = arrow.get_substitutions("TPS62840DLCR")
        _assert_no_sentinels(subs.model_dump_json(), arrow_secrets, context="arrow.subs")
        with pytest.raises(UpstreamError) as err:
            arrow.get_part("BOOM")
        _assert_no_sentinels(str(err.value), arrow_secrets, context="arrow.error")

    arrow_db.close()
    _assert_no_sentinels(
        arrow_db_path.read_bytes().decode("latin1"), arrow_secrets, context="arrow.sqlite"
    )

    # --- 2. Nexar (including refreshed OAuth bearer token!) ---
    nexar_cid = "NEXAR/CID+111"
    nexar_sec = "NEXAR/SEC+222"
    tok1 = "NEXAR-BEARER-TOK-1111"
    tok2 = "NEXAR-BEARER-TOK-2222-REFRESHED"
    nexar_secrets = [nexar_cid, nexar_sec, tok1, tok2]
    nexar_db_path = tmp_path / "nexar_f6.sqlite"
    nexar_db = _new_db(tmp_path, "nexar_f6.sqlite")
    tok_num = 0
    gql_num = 0

    def nexar_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tok_num, gql_num
        if str(request.url).endswith("/connect/token"):
            tok_num += 1
            return httpx.Response(
                200, json={"access_token": tok1 if tok_num == 1 else tok2, "expires_in": 3600}
            )
        gql_num += 1
        if gql_num == 2:
            return httpx.Response(401, json={"error": "expired"})
        req_body = json.loads(request.content.decode("utf-8"))
        qtext = req_body.get("query", "")
        vars_dict = req_body.get("variables", {})
        active_tok = tok1 if tok_num == 1 else tok2
        if "GQL_BOOM" in json.dumps(vars_dict):
            return httpx.Response(
                200,
                json={"errors": [{"message": f"Denied for {nexar_sec} bearer {active_tok}"}]},
            )
        part_obj = {
            "mpn": "BMI270",
            "shortDescription": f"IMU {nexar_sec} {active_tok} {quote(nexar_cid, safe='')}",
            "manufacturer": {"name": "Bosch Sensortec"},
            "bestDatasheet": {
                "url": f"https://example.invalid/bmi.pdf?token={quote_plus(active_tok)}"
            },
            f"key_{active_tok}": f"v_{nexar_sec}",
            "specs": [
                {
                    "attribute": {"name": "Package", "shortname": "case_package"},
                    "displayValue": "LGA-14",
                }
            ],
            "similarParts": [
                {
                    "mpn": "BMI323",
                    "shortDescription": f"Sim {active_tok} {nexar_cid}",
                    "manufacturer": {"name": "Bosch Sensortec"},
                }
            ],
            "sellers": [
                {
                    "company": {"name": "DigiKey"},
                    "offers": [
                        {
                            "sku": "828-BMI270-CT-ND",
                            "inventoryLevel": 500,
                            "clickUrl": (
                                f"https://example.invalid/dk?auth={tok1}&ref={active_tok}"
                                f"&s={nexar_sec}"
                            ),
                            "prices": [{"quantity": 1, "price": 2.5, "currency": "USD"}],
                        }
                    ],
                }
            ],
        }
        if "supSearchMpn" in qtext:
            return httpx.Response(
                200, json={"data": {"supSearchMpn": {"hits": 1, "results": [{"part": part_obj}]}}}
            )
        return httpx.Response(
            200, json={"data": {"supMultiMatch": [{"hits": 1, "parts": [part_obj]}]}}
        )

    with NexarAdapter(
        nexar_db,
        client_id=nexar_cid,
        client_secret=nexar_sec,
        transport=httpx.MockTransport(nexar_handler),
    ) as nexar:
        for raw_flag in (False, True):
            sr = nexar.search(SearchRequest(query="BMI270", raw=raw_flag))
            _assert_no_sentinels(sr.model_dump_json(), nexar_secrets, context="nexar.search")
            gp = nexar.get_part("BMI270", raw=raw_flag)
            _assert_no_sentinels(gp.model_dump_json(), nexar_secrets, context="nexar.get_part")
            persisted = nexar_db.upsert_part(gp.part)
            for off in gp.offers:
                nexar_db.upsert_offer(off.model_copy(update={"part_id": persisted.part_id}))
            for cl in gp.claims:
                nexar_db.insert_claim(cl)
        ps = nexar.get_pricing_stock(["BMI270"])
        _assert_no_sentinels(ps.model_dump_json(), nexar_secrets, context="nexar.pricing")
        subs = nexar.get_substitutions("BMI270")
        _assert_no_sentinels(subs.model_dump_json(), nexar_secrets, context="nexar.subs")
        with pytest.raises(UpstreamError) as nerr:
            nexar.get_part("GQL_BOOM")
        _assert_no_sentinels(str(nerr.value), nexar_secrets, context="nexar.error")

    nexar_db.close()
    _assert_no_sentinels(
        nexar_db_path.read_bytes().decode("latin1"), nexar_secrets, context="nexar.sqlite"
    )

    # --- 3. Farnell ---
    farnell_key = "FNL/KEY+SECRET 333"
    farnell_secrets = [farnell_key]
    farnell_db_path = tmp_path / "farnell_f6.sqlite"
    farnell_db = _new_db(tmp_path, "farnell_f6.sqlite")

    def farnell_handler(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("term", "")
        if "BOOM" in term:
            return httpx.Response(502, text=f"bad callInfo.apiKey={quote(farnell_key, safe='')}")
        prod_url = f"https://example.invalid/f?callInfo.apiKey={quote(farnell_key, safe='')}"
        product = {
            "sku": "3682951",
            "translatedManufacturerPartNumber": "STM32U575RIT6",
            "vendorName": "STMICROELECTRONICS",
            "displayName": f"MCU {farnell_key} {quote_plus(farnell_key)}",
            "productStatus": "STOCKED",
            "productUrl": prod_url,
            f"k_{farnell_key}": "v",
            "datasheets": [
                {"url": f"https://example.invalid/ds.pdf?key={quote_plus(farnell_key)}"}
            ],
            "stock": {"level": 100, "leastLeadTime": 14},
            "prices": [{"from": 1, "cost": 5.0}],
            "alternativeProducts": [
                {
                    "sku": "3682999",
                    "translatedManufacturerPartNumber": "STM32U585RIT6",
                    "vendorName": "STMICROELECTRONICS",
                    "displayName": f"Alt {farnell_key}",
                    "productUrl": f"https://example.invalid/alt?apiKey={farnell_key}",
                }
            ],
        }
        return httpx.Response(
            200,
            json={"keywordSearchReturn": {"numberOfResults": 1, "products": [product]}},
        )

    with FarnellAdapter(
        farnell_db,
        api_key=farnell_key,
        transport=httpx.MockTransport(farnell_handler),
    ) as farnell:
        for raw_flag in (False, True):
            sr = farnell.search(SearchRequest(query="STM32U575RIT6", raw=raw_flag))
            _assert_no_sentinels(sr.model_dump_json(), farnell_secrets, context="farnell.search")
            gp = farnell.get_part("STM32U575RIT6", raw=raw_flag)
            _assert_no_sentinels(gp.model_dump_json(), farnell_secrets, context="farnell.get_part")
            persisted = farnell_db.upsert_part(gp.part)
            for off in gp.offers:
                farnell_db.upsert_offer(off.model_copy(update={"part_id": persisted.part_id}))
            for cl in gp.claims:
                farnell_db.insert_claim(cl)
        ps = farnell.get_pricing_stock(["3682951"])
        _assert_no_sentinels(ps.model_dump_json(), farnell_secrets, context="farnell.pricing")
        subs = farnell.get_substitutions("STM32U575RIT6")
        _assert_no_sentinels(subs.model_dump_json(), farnell_secrets, context="farnell.subs")
        with pytest.raises(UpstreamError) as ferr:
            farnell.get_part("BOOM")
        _assert_no_sentinels(str(ferr.value), farnell_secrets, context="farnell.error")

    farnell_db.close()
    _assert_no_sentinels(
        farnell_db_path.read_bytes().decode("latin1"), farnell_secrets, context="farnell.sqlite"
    )
    _assert_no_sentinels(
        caplog.text, [*arrow_secrets, *nexar_secrets, *farnell_secrets], context="logs"
    )


def test_f7_nexar_token_cache_permissions_symlink_and_atomic_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F7: Nexar refuses 0644/symlink/malformed/expired caches, reuses 0600, cleans up on error."""
    db = _new_db(tmp_path, "nexar_f7.sqlite")
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url).endswith("/connect/token"):
            token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"fresh-tok-{token_calls}", "expires_in": 3600},
            )
        return httpx.Response(200, json={"data": {"supSearchMpn": {"hits": 0, "results": []}}})

    future_iso = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    past_iso = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    # 1. 0644 world-readable cache is refused -> fresh token fetched & written with 0600.
    cache_0644 = tmp_path / "tok_0644.json"
    cache_0644.write_text(
        json.dumps({"access_token": "stale-insecure-tok", "expires_at": future_iso}),
        encoding="utf-8",
    )
    os.chmod(cache_0644, 0o644)
    with NexarAdapter(
        db,
        client_id="cid",
        client_secret="sec",
        token_cache_path=cache_0644,
        transport=httpx.MockTransport(handler),
    ) as adapter:
        adapter.search(SearchRequest(query="BMI270"))
        assert token_calls == 1
        assert (os.stat(cache_0644).st_mode & 0o777) == 0o600

    # 2. Fresh 0600 cache is reused by a new adapter instance with 0 new token calls.
    with NexarAdapter(
        db,
        client_id="cid",
        client_secret="sec",
        token_cache_path=cache_0644,
        transport=httpx.MockTransport(handler),
    ) as adapter2:
        adapter2.search(SearchRequest(query="BMI270"))
        assert token_calls == 1

    # 3. Symlink cache is refused -> fetches fresh token.
    real_target = tmp_path / "real_target.json"
    real_target.write_text(
        json.dumps({"access_token": "symlink-tok", "expires_at": future_iso}),
        encoding="utf-8",
    )
    os.chmod(real_target, 0o600)
    symlink_cache = tmp_path / "tok_symlink.json"
    symlink_cache.symlink_to(real_target)
    with NexarAdapter(
        db,
        client_id="cid",
        client_secret="sec",
        token_cache_path=symlink_cache,
        transport=httpx.MockTransport(handler),
    ) as adapter3:
        adapter3.search(SearchRequest(query="BMI270"))
        assert token_calls == 2
        assert not symlink_cache.is_symlink()

    # 4. Malformed and expired 0600 caches are gracefully ignored -> fetch fresh token.
    for name, body in (
        ("malformed.json", "{not-json"),
        ("expired.json", json.dumps({"access_token": "old", "expires_at": past_iso})),
    ):
        p = tmp_path / name
        p.write_text(body, encoding="utf-8")
        os.chmod(p, 0o600)
        before = token_calls
        with NexarAdapter(
            db,
            client_id="cid",
            client_secret="sec",
            token_cache_path=p,
            transport=httpx.MockTransport(handler),
        ) as adapter4:
            adapter4.search(SearchRequest(query="BMI270"))
            assert token_calls == before + 1

    # 5. Atomic write failure cleans up unique temp file.
    err_dir = tmp_path / "atomic_err"
    err_dir.mkdir()
    err_cache = err_dir / "token.json"

    def _fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace failure")

    with (
        monkeypatch.context() as mp,
        NexarAdapter(
            db,
            client_id="cid",
            client_secret="sec",
            token_cache_path=err_cache,
            transport=httpx.MockTransport(handler),
        ) as adapter5,
    ):
        mp.setattr(os, "replace", _fail_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            adapter5.search(SearchRequest(query="BMI270"))
    assert list(err_dir.glob(".nexar_token_*.tmp")) == []
    db.close()


def test_f8_exact_identity_matching_disambiguation_and_nexar_seller_skus(tmp_path: Path) -> None:
    """F8: Never blindly pick candidates[0]; handle exact/ambiguous/SKU/seller-SKU/subs."""
    # --- 1. Arrow ---
    arrow_db = _new_db(tmp_path, "arrow_f8.sqlite")

    def _arrow_rec(mpn: str, mfr: str, sku: str) -> dict[str, Any]:
        return {
            "partNum": mpn,
            "manufacturer": {"mfrName": mfr},
            "InvOrg": {
                "webSites": [
                    {
                        "sources": [
                            {
                                "currency": "USD",
                                "sourceParts": [
                                    {
                                        "sourcePartId": sku,
                                        "Availability": [{"fohQty": 100}],
                                        "Prices": {"resaleList": [{"minQty": 1, "price": "1.0"}]},
                                    }
                                ],
                            }
                        ]
                    }
                ]
            },
            "crossReferences": [{"partNum": "ALT-1", "manufacturer": mfr}],
        }

    def arrow_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("search_token", "")
        if tok == "EXACT_FIRST":
            parts = [
                _arrow_rec("EXACT_FIRST", "Texas Instruments", "ARW-EF"),
                _arrow_rec("OTHER_PART", "TI", "ARW-O"),
            ]
        elif tok == "EXACT_LAST":
            parts = [
                _arrow_rec("UNRELATED_1", "Acme", "ARW-U1"),
                _arrow_rec("EXACT_LAST", "Texas Instruments", "ARW-EL"),
            ]
        elif tok in ("UNRELATED_ONLY", "UNRELATED_SUB"):
            parts = [_arrow_rec("TOTALLY_DIFFERENT", "Acme", "ARW-DIFF")]
        elif tok == "LM358":
            parts = [
                _arrow_rec("LM358", "Texas Instruments", "ARW-TI-358"),
                _arrow_rec("LM358", "STMicroelectronics", "ARW-ST-358"),
            ]
        elif tok == "ARW-SKU-ONLY":
            parts = [
                _arrow_rec("OTHER", "Acme", "ARW-NOPE"),
                _arrow_rec("MPN-999", "TI", "ARW-SKU-ONLY"),
            ]
        else:
            parts = []
        return httpx.Response(200, json={"itemserviceresult": {"data": [{"PartList": parts}]}})

    with ArrowAdapter(
        arrow_db,
        api_login="login1234",
        api_key="key1234",
        transport=httpx.MockTransport(arrow_handler),
    ) as arrow:
        assert arrow.get_part("EXACT_FIRST").part.mpn_display == "EXACT_FIRST"
        assert arrow.get_part("EXACT_LAST").part.mpn_display == "EXACT_LAST"
        assert arrow.get_part("ARW-SKU-ONLY").part.mpn_display == "MPN-999"
        with pytest.raises(PartNotFoundError):
            arrow.get_part("UNRELATED_ONLY")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            arrow.get_part("LM358")
        with pytest.raises(PartNotFoundError):
            arrow.get_substitutions("UNRELATED_SUB")
        ps = arrow.get_pricing_stock(["EXACT_LAST", "UNRELATED_ONLY", "ARW-SKU-ONLY"])
        assert {o.distributor_sku for o in ps.offers} == {"ARW-EL", "ARW-SKU-ONLY"}
        assert ps.missing_skus == ["UNRELATED_ONLY"]
    arrow_db.close()

    # --- 2. Nexar (including seller-qualified SKU round-trip!) ---
    nexar_db = _new_db(tmp_path, "nexar_f8.sqlite")
    seen_queries: list[list[dict[str, Any]]] = []

    def _nexar_part(mpn: str, mfr: str, seller: str, sku: str) -> dict[str, Any]:
        return {
            "mpn": mpn,
            "manufacturer": {"name": mfr},
            "similarParts": [{"mpn": "SIM-1", "manufacturer": {"name": mfr}}],
            "sellers": [
                {
                    "company": {"name": seller},
                    "offers": [
                        {
                            "sku": sku,
                            "inventoryLevel": 250,
                            "prices": [{"quantity": 1, "price": 1.25, "currency": "USD"}],
                        }
                    ],
                }
            ],
        }

    def nexar_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/connect/token"):
            return httpx.Response(200, json={"access_token": "tok-f8-1234", "expires_in": 3600})
        body = json.loads(request.content.decode("utf-8"))
        queries = body.get("variables", {}).get("queries", [])
        seen_queries.append(queries)
        out_matches: list[dict[str, Any]] = []
        for q in queries:
            if q.get("sku") == "828-BMI270-CT-ND" and q.get("seller") == "DigiKey":
                parts = [
                    _nexar_part("BMI270", "Bosch Sensortec", "Mouser", "MOUSER-BMI270"),
                    _nexar_part("BMI270", "Bosch Sensortec", "DigiKey", "828-BMI270-CT-ND"),
                ]
            elif q.get("mpn") == "EXACT_FIRST":
                parts = [
                    _nexar_part("EXACT_FIRST", "Bosch", "DigiKey", "DK-EF"),
                    _nexar_part("OTHER", "Acme", "DigiKey", "DK-O"),
                ]
            elif q.get("mpn") == "EXACT_LAST":
                parts = [
                    _nexar_part("WRONG", "Acme", "DigiKey", "DK-W"),
                    _nexar_part("EXACT_LAST", "Bosch", "DigiKey", "DK-EL"),
                ]
            elif q.get("mpn") in ("UNRELATED_ONLY", "UNRELATED_SUB"):
                parts = [_nexar_part("SOMETHING_ELSE", "Acme", "DigiKey", "DK-SE")]
            elif q.get("mpn") == "LM358":
                parts = [
                    _nexar_part("LM358", "Texas Instruments", "DigiKey", "DK-TI"),
                    _nexar_part("LM358", "STMicroelectronics", "DigiKey", "DK-ST"),
                ]
            elif q.get("mpn") == "BARE-SKU-77":
                parts = [_nexar_part("REAL-MPN", "Bosch", "DigiKey", "BARE-SKU-77")]
            else:
                parts = []
            out_matches.append({"hits": len(parts), "parts": parts})
        return httpx.Response(200, json={"data": {"supMultiMatch": out_matches}})

    with NexarAdapter(
        nexar_db,
        client_id="cid1234",
        client_secret="sec1234",
        transport=httpx.MockTransport(nexar_handler),
    ) as nexar:
        assert nexar.get_part("EXACT_FIRST").part.mpn_display == "EXACT_FIRST"
        assert nexar.get_part("EXACT_LAST").part.mpn_display == "EXACT_LAST"
        assert nexar.get_part("BARE-SKU-77").part.mpn_display == "REAL-MPN"
        with pytest.raises(PartNotFoundError):
            nexar.get_part("UNRELATED_ONLY")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            nexar.get_part("LM358")
        with pytest.raises(PartNotFoundError):
            nexar.get_substitutions("UNRELATED_SUB")

        # Seller-qualified SKU round-trip: must send seller + sku (NOT verbatim mpn) & filter!
        qual_part = nexar.get_part("DigiKey:828-BMI270-CT-ND")
        assert qual_part.part.mpn_display == "BMI270"
        assert [o.distributor_sku for o in qual_part.offers] == ["DigiKey:828-BMI270-CT-ND"]
        assert seen_queries[-1][0]["sku"] == "828-BMI270-CT-ND"
        assert seen_queries[-1][0]["seller"] == "DigiKey"
        assert "mpn" not in seen_queries[-1][0]

        ps = nexar.get_pricing_stock(
            ["DigiKey:828-BMI270-CT-ND", "UNRELATED_ONLY", "Mouser:MISSING-99"]
        )
        assert [o.distributor_sku for o in ps.offers] == ["DigiKey:828-BMI270-CT-ND"]
        assert ps.missing_skus == ["UNRELATED_ONLY", "Mouser:MISSING-99"]
    nexar_db.close()

    # --- 3. Farnell ---
    farnell_db = _new_db(tmp_path, "farnell_f8.sqlite")

    def _farnell_rec(mpn: str, mfr: str, sku: str) -> dict[str, Any]:
        return {
            "sku": sku,
            "translatedManufacturerPartNumber": mpn,
            "vendorName": mfr,
            "stock": {"level": 50},
            "prices": [{"from": 1, "cost": 2.0}],
            "alternativeProducts": [
                {"sku": "9999999", "translatedManufacturerPartNumber": "ALT-F", "vendorName": mfr}
            ],
        }

    def farnell_handler(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("term", "")
        if term == "manuPartNum:EXACT_FIRST":
            prods = [
                _farnell_rec("EXACT_FIRST", "STMicroelectronics", "1001"),
                _farnell_rec("OTHER", "Acme", "1002"),
            ]
        elif term == "manuPartNum:EXACT_LAST":
            prods = [
                _farnell_rec("WRONG", "Acme", "1003"),
                _farnell_rec("EXACT_LAST", "STMicroelectronics", "1004"),
            ]
        elif term in ("manuPartNum:UNRELATED_ONLY", "manuPartNum:UNRELATED_SUB"):
            prods = [_farnell_rec("DIFFERENT_MPN", "Acme", "1005")]
        elif term == "manuPartNum:LM358":
            prods = [
                _farnell_rec("LM358", "Texas Instruments", "2001"),
                _farnell_rec("LM358", "STMicroelectronics", "2002"),
            ]
        elif term == "id:3682951":
            prods = [
                _farnell_rec("OTHER", "Acme", "9999"),
                _farnell_rec("STM32U575RIT6", "STMicroelectronics", "3682951"),
            ]
        else:
            prods = []
        return httpx.Response(
            200, json={"keywordSearchReturn": {"numberOfResults": len(prods), "products": prods}}
        )

    with FarnellAdapter(
        farnell_db,
        api_key="fnl-key-1234",
        transport=httpx.MockTransport(farnell_handler),
    ) as farnell:
        assert farnell.get_part("EXACT_FIRST").part.mpn_display == "EXACT_FIRST"
        assert farnell.get_part("EXACT_LAST").part.mpn_display == "EXACT_LAST"
        assert farnell.get_part("3682951").part.mpn_display == "STM32U575RIT6"
        with pytest.raises(PartNotFoundError):
            farnell.get_part("UNRELATED_ONLY")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            farnell.get_part("LM358")
        with pytest.raises(PartNotFoundError):
            farnell.get_substitutions("UNRELATED_SUB")
        ps = farnell.get_pricing_stock(["3682951", "UNRELATED_ONLY", "EXACT_LAST"])
        assert {o.distributor_sku for o in ps.offers} == {"3682951", "1004"}
        assert ps.missing_skus == ["UNRELATED_ONLY"]
    farnell_db.close()


# =============================================================================
# Verify-M7c R2 Closure Tests: F6, F8
# =============================================================================


def test_f6_r2_oauth_validation_http_reason_phrase_logs_and_short_secrets(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F6 R2: Safe OAuth parsing, reason-phrase log scrubbing, and short (<4 char) redaction."""
    caplog.set_level(logging.DEBUG)

    # 1. Malformed Nexar OAuth2 expires_in & access_token never leak payloads.
    secret_sentinel = "OAUTH_SECRET_ECHO_999"
    bad_oauth_bodies: list[Any] = [
        {"access_token": "valid-tok-1", "expires_in": secret_sentinel},
        {"access_token": "valid-tok-1", "expires_in": True},
        {"access_token": "valid-tok-1", "expires_in": False},
        {"access_token": "valid-tok-1", "expires_in": 0},
        {"access_token": "valid-tok-1", "expires_in": -60},
        {"access_token": "valid-tok-1", "expires_in": 3.5},
        {"access_token": "valid-tok-1", "expires_in": 10**20},
        {"access_token": "valid-tok-1", "expires_in": {"leaked": secret_sentinel}},
        {"access_token": "", "expires_in": 3600},
        {"access_token": "   ", "expires_in": 3600},
        {"access_token": 12345, "expires_in": 3600},
        ["not", "an", "object", secret_sentinel],
    ]
    for idx, body_obj in enumerate(bad_oauth_bodies):
        db_bad = _new_db(tmp_path, f"nexar_oauth_bad_{idx}.sqlite")

        def _bad_oauth_handler(_req: httpx.Request, _body: Any = body_obj) -> httpx.Response:
            return httpx.Response(200, json=_body)

        with NexarAdapter(
            db_bad,
            client_id="cid-f6r2",
            client_secret=secret_sentinel,
            transport=httpx.MockTransport(_bad_oauth_handler),
        ) as nexar_bad:
            with pytest.raises(UpstreamError) as exc_info:
                nexar_bad.search(SearchRequest(query="BMI270"))
            _assert_no_sentinels(
                str(exc_info.value),
                [secret_sentinel],
                context=f"nexar.bad_oauth[{idx}]",
            )
            assert exc_info.value.__cause__ is None
        db_bad.close()

    # 2. HTTP reason phrases echoing raw & URL-encoded credentials (WITHOUT marker prefixes)
    #    across Arrow, Farnell, and Nexar (OAuth + initial bearer + refreshed bearer).
    arw_login = "ARW/LOG+77"
    arw_key = "ARW/KEY+88"
    arw_db = _new_db(tmp_path, "arrow_reason.sqlite")

    def _arrow_reason_handler(_req: httpx.Request) -> httpx.Response:
        reason = f"UpstreamFail {arw_key} {quote(arw_login, safe='')}".encode()
        return httpx.Response(502, extensions={"reason_phrase": reason}, text="fail")

    with ArrowAdapter(
        arw_db,
        api_login=arw_login,
        api_key=arw_key,
        transport=httpx.MockTransport(_arrow_reason_handler),
    ) as arrow_r:
        with pytest.raises(UpstreamError) as a_err:
            arrow_r.get_part("TPS62840")
        _assert_no_sentinels(str(a_err.value), [arw_login, arw_key], context="arrow.reason.err")
    arw_db.close()

    fnl_key = "FNL/KEY+99"
    fnl_db = _new_db(tmp_path, "farnell_reason.sqlite")

    def _farnell_reason_handler(_req: httpx.Request) -> httpx.Response:
        reason = f"GatewayErr {fnl_key} {quote_plus(fnl_key)}".encode()
        return httpx.Response(502, extensions={"reason_phrase": reason}, text="fail")

    with FarnellAdapter(
        fnl_db,
        api_key=fnl_key,
        transport=httpx.MockTransport(_farnell_reason_handler),
    ) as farnell_r:
        with pytest.raises(UpstreamError) as f_err:
            farnell_r.get_part("STM32U575RIT6")
        _assert_no_sentinels(str(f_err.value), [fnl_key], context="farnell.reason.err")
    fnl_db.close()

    nx_cid = "NX/CID+11"
    nx_sec = "NX/SEC+22"
    nx_tok1 = "NX_TOK_INITIAL_111"
    nx_tok2 = "NX_TOK_REFRESHED_222"
    nx_db = _new_db(tmp_path, "nexar_reason.sqlite")
    nx_tok_calls = 0
    nx_gql_calls = 0

    def _nexar_reason_handler(req: httpx.Request) -> httpx.Response:
        nonlocal nx_tok_calls, nx_gql_calls
        if str(req.url).endswith("/connect/token"):
            nx_tok_calls += 1
            reason = f"TokenOK {nx_cid} {quote(nx_sec, safe='')}".encode()
            tok_val = nx_tok1 if nx_tok_calls == 1 else nx_tok2
            return httpx.Response(
                200,
                extensions={"reason_phrase": reason},
                json={"access_token": tok_val, "expires_in": 3600},
            )
        nx_gql_calls += 1
        if nx_gql_calls == 1:
            reason = f"Expired {nx_tok1} {nx_sec}".encode()
            return httpx.Response(401, extensions={"reason_phrase": reason}, json={})
        reason = f"BadGql {nx_tok2} {quote(nx_tok2, safe='')}".encode()
        return httpx.Response(502, extensions={"reason_phrase": reason}, json={})

    with NexarAdapter(
        nx_db,
        client_id=nx_cid,
        client_secret=nx_sec,
        transport=httpx.MockTransport(_nexar_reason_handler),
    ) as nexar_r:
        with pytest.raises(UpstreamError) as n_err:
            nexar_r.search(SearchRequest(query="BMI270"))
        _assert_no_sentinels(
            str(n_err.value),
            [nx_cid, nx_sec, nx_tok1, nx_tok2],
            context="nexar.reason.err",
        )
    nx_db.close()

    # 3. Short (<4 char) credential sentinels scrubbed across payloads, errors, and HTTP logs.
    short_login = "q7"
    short_key = "z/9"
    short_fnl = "x+8"
    short_cid = "j3"
    short_sec = "w/4"
    short_tok = "v7k"

    short_arw_db = _new_db(tmp_path, "short_arrow.sqlite")

    def _short_arw_handler(_req: httpx.Request) -> httpx.Response:
        short_desc = f"Buck {short_key} {quote(short_key, safe='')} {short_login}"
        resale_entry = {"minQty": 1, "price": "1.0"}
        return httpx.Response(
            200,
            extensions={"reason_phrase": f"OK {short_key} {short_login}".encode()},
            json={
                "itemserviceresult": {
                    "metadata": {"totalResults": 1},
                    "data": [
                        {
                            "PartList": [
                                {
                                    "partNum": "TPS62840DLCR",
                                    "manufacturer": {"mfrName": "Texas Instruments"},
                                    "desc": short_desc,
                                    "InvOrg": {
                                        "webSites": [
                                            {
                                                "sources": [
                                                    {
                                                        "currency": "USD",
                                                        "sourceParts": [
                                                            {
                                                                "sourcePartId": "ARW-1",
                                                                "Availability": [{"fohQty": 10}],
                                                                "Prices": {
                                                                    "resaleList": [resale_entry]
                                                                },
                                                            }
                                                        ],
                                                    }
                                                ]
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    ],
                }
            },
        )

    with ArrowAdapter(
        short_arw_db,
        api_login=short_login,
        api_key=short_key,
        transport=httpx.MockTransport(_short_arw_handler),
    ) as s_arw:
        res_s_arw = s_arw.get_part("TPS62840DLCR", raw=True)
        _assert_no_sentinels(
            res_s_arw.model_dump_json(),
            [short_login, short_key],
            context="short.arrow.payload",
        )
    short_arw_db.close()

    short_fnl_db = _new_db(tmp_path, "short_farnell.sqlite")

    def _short_fnl_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            extensions={"reason_phrase": f"OK {short_fnl}".encode()},
            json={
                "keywordSearchReturn": {
                    "numberOfResults": 1,
                    "products": [
                        {
                            "sku": "3682951",
                            "translatedManufacturerPartNumber": "STM32U575RIT6",
                            "vendorName": "STMicroelectronics",
                            "displayName": f"MCU {short_fnl} {quote_plus(short_fnl)}",
                            "stock": {"level": 50},
                            "prices": [{"from": 1, "cost": 4.5}],
                        }
                    ],
                }
            },
        )

    with FarnellAdapter(
        short_fnl_db,
        api_key=short_fnl,
        transport=httpx.MockTransport(_short_fnl_handler),
    ) as s_fnl:
        res_s_fnl = s_fnl.get_part("STM32U575RIT6", raw=True)
        _assert_no_sentinels(
            res_s_fnl.model_dump_json(),
            [short_fnl],
            context="short.farnell.payload",
        )
    short_fnl_db.close()

    short_nx_db = _new_db(tmp_path, "short_nexar.sqlite")

    def _short_nx_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/connect/token"):
            return httpx.Response(
                200,
                extensions={"reason_phrase": f"OK {short_cid} {short_sec}".encode()},
                json={"access_token": short_tok, "expires_in": 3600},
            )
        return httpx.Response(
            200,
            extensions={"reason_phrase": f"OK {short_tok}".encode()},
            json={
                "data": {
                    "supSearchMpn": {
                        "hits": 1,
                        "results": [
                            {
                                "part": {
                                    "mpn": "BMI270",
                                    "shortDescription": f"IMU {short_cid} {short_sec} {short_tok}",
                                    "manufacturer": {"name": "Bosch Sensortec"},
                                    "sellers": [],
                                }
                            }
                        ],
                    }
                }
            },
        )

    with NexarAdapter(
        short_nx_db,
        client_id=short_cid,
        client_secret=short_sec,
        transport=httpx.MockTransport(_short_nx_handler),
    ) as s_nx:
        res_s_nx = s_nx.search(SearchRequest(query="BMI270", raw=True))
        _assert_no_sentinels(
            res_s_nx.model_dump_json(),
            [short_cid, short_sec, short_tok],
            context="short.nexar.payload",
        )
    short_nx_db.close()

    # Also verify httpcore sublogger & dict-args log records scrub active secrets cleanly.
    from epf.sourcing.arrow import redact_http_logs

    with redact_http_logs([short_key, arw_key]):
        logging.getLogger("httpcore.http11").debug(
            "receive_response_headers reason=%(reason)s",
            {"reason": f"Bad {short_key} {arw_key}"},
        )

    all_sentinels = [
        secret_sentinel,
        arw_login,
        arw_key,
        fnl_key,
        nx_cid,
        nx_sec,
        nx_tok1,
        nx_tok2,
        short_login,
        short_key,
        short_fnl,
        short_cid,
        short_sec,
        short_tok,
    ]
    _assert_no_sentinels(caplog.text, all_sentinels, context="httpx_httpcore_logs")


@pytest.mark.parametrize("ti_first", [True, False])
def test_f8_r2_sku_precedence_never_hides_multi_manufacturer_ambiguity(
    tmp_path: Path,
    ti_first: bool,
) -> None:
    """F8 R2: Mixed SKU+MPN multi-manufacturer LM358 is ambiguous in both result orders."""

    # --- 1. Arrow ---
    arrow_db = _new_db(tmp_path, f"arrow_f8r2_{ti_first}.sqlite")

    def _arrow_rec(mpn: str, mfr: str, sku: str) -> dict[str, Any]:
        return {
            "partNum": mpn,
            "manufacturer": {"mfrName": mfr},
            "InvOrg": {
                "webSites": [
                    {
                        "sources": [
                            {
                                "currency": "USD",
                                "sourceParts": [
                                    {
                                        "sourcePartId": sku,
                                        "Availability": [{"fohQty": 100}],
                                        "Prices": {"resaleList": [{"minQty": 1, "price": "1.0"}]},
                                    }
                                ],
                            }
                        ]
                    }
                ]
            },
            "crossReferences": [{"partNum": "ALT-358", "manufacturer": mfr}],
        }

    def arrow_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("search_token", "")
        if tok == "LM358":
            ti = _arrow_rec("LM358", "Texas Instruments", "LM358")
            st = _arrow_rec("LM358", "STMicroelectronics", "ST-358")
            parts = [ti, st] if ti_first else [st, ti]
        elif tok == "UNAMBIG":
            parts = [_arrow_rec("UNAMBIG", "Texas Instruments", "ARW-UNAMBIG")]
        elif tok == "TI-SINGLE":
            parts = [
                _arrow_rec("TI-SINGLE", "Texas Instruments", "TI-SINGLE"),
                _arrow_rec("TI-SINGLE", "Texas Instruments", "TI-SINGLE-CT"),
            ]
        else:
            parts = []
        return httpx.Response(200, json={"itemserviceresult": {"data": [{"PartList": parts}]}})

    with ArrowAdapter(
        arrow_db,
        api_login="login1234",
        api_key="key1234",
        transport=httpx.MockTransport(arrow_handler),
    ) as arrow:
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            arrow.get_part("LM358")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            arrow.get_substitutions("LM358")
        ps_arw = arrow.get_pricing_stock(["LM358", "UNAMBIG"])
        assert [o.distributor_sku for o in ps_arw.offers] == ["ARW-UNAMBIG"]
        assert ps_arw.missing_skus == ["LM358"]
        # Single-manufacturer SKU precedence remains intact.
        assert arrow.get_part("TI-SINGLE").part.manufacturer_norm == "texas_instruments"
    arrow_db.close()

    # --- 2. Nexar ---
    nexar_db = _new_db(tmp_path, f"nexar_f8r2_{ti_first}.sqlite")

    def _nexar_part(mpn: str, mfr: str, seller: str, sku: str) -> dict[str, Any]:
        return {
            "mpn": mpn,
            "manufacturer": {"name": mfr},
            "similarParts": [{"mpn": "SIM-358", "manufacturer": {"name": mfr}}],
            "sellers": [
                {
                    "company": {"name": seller},
                    "offers": [
                        {
                            "sku": sku,
                            "inventoryLevel": 250,
                            "prices": [{"quantity": 1, "price": 0.50, "currency": "USD"}],
                        }
                    ],
                }
            ],
        }

    def nexar_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/connect/token"):
            return httpx.Response(200, json={"access_token": "tok-f8r2-1234", "expires_in": 3600})
        body = json.loads(request.content.decode("utf-8"))
        queries = body.get("variables", {}).get("queries", [])
        out_matches: list[dict[str, Any]] = []
        for q in queries:
            if (q.get("sku") == "LM358" and q.get("seller") == "DigiKey") or q.get(
                "mpn"
            ) == "LM358":
                ti = _nexar_part("LM358", "Texas Instruments", "DigiKey", "LM358")
                st = _nexar_part("LM358", "STMicroelectronics", "DigiKey", "ST-358")
                parts = [ti, st] if ti_first else [st, ti]
            elif q.get("mpn") == "UNAMBIG":
                parts = [_nexar_part("UNAMBIG", "Texas Instruments", "DigiKey", "DK-UNAMBIG")]
            else:
                parts = []
            out_matches.append({"hits": len(parts), "parts": parts})
        return httpx.Response(200, json={"data": {"supMultiMatch": out_matches}})

    with NexarAdapter(
        nexar_db,
        client_id="cid1234",
        client_secret="sec1234",
        transport=httpx.MockTransport(nexar_handler),
    ) as nexar:
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            nexar.get_part("LM358")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            nexar.get_substitutions("LM358")
        ps_nx = nexar.get_pricing_stock(["LM358", "UNAMBIG"])
        assert [o.distributor_sku for o in ps_nx.offers] == ["DigiKey:DK-UNAMBIG"]
        assert ps_nx.missing_skus == ["LM358"]
        # Explicitly seller-qualified SKU remains unambiguously selectable.
        qual = nexar.get_part("DigiKey:LM358")
        assert qual.part.manufacturer_norm == "texas_instruments"
        assert [o.distributor_sku for o in qual.offers] == ["DigiKey:LM358"]
    nexar_db.close()

    # --- 3. Farnell ---
    farnell_db = _new_db(tmp_path, f"farnell_f8r2_{ti_first}.sqlite")

    def _farnell_rec(mpn: str, mfr: str, sku: str) -> dict[str, Any]:
        return {
            "sku": sku,
            "translatedManufacturerPartNumber": mpn,
            "vendorName": mfr,
            "stock": {"level": 50},
            "prices": [{"from": 1, "cost": 1.0}],
            "alternativeProducts": [
                {
                    "sku": "8888888",
                    "translatedManufacturerPartNumber": "ALT-F358",
                    "vendorName": mfr,
                }
            ],
        }

    def farnell_handler(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("term", "")
        if term == "manuPartNum:LM358":
            ti = _farnell_rec("LM358", "Texas Instruments", "LM358")
            st = _farnell_rec("LM358", "STMicroelectronics", "ST-358")
            prods = [ti, st] if ti_first else [st, ti]
        elif term == "manuPartNum:UNAMBIG":
            prods = [_farnell_rec("UNAMBIG", "Texas Instruments", "9001")]
        else:
            prods = []
        return httpx.Response(
            200, json={"keywordSearchReturn": {"numberOfResults": len(prods), "products": prods}}
        )

    with FarnellAdapter(
        farnell_db,
        api_key="fnl-key-1234",
        transport=httpx.MockTransport(farnell_handler),
    ) as farnell:
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            farnell.get_part("LM358")
        with pytest.raises(PartNotFoundError, match="Ambiguous"):
            farnell.get_substitutions("LM358")
        ps_fnl = farnell.get_pricing_stock(["LM358", "UNAMBIG"])
        assert [o.distributor_sku for o in ps_fnl.offers] == ["9001"]
        assert ps_fnl.missing_skus == ["LM358"]
    farnell_db.close()


# =============================================================================
# Verify-M7c R3 Closure Tests: F6 (loopback OAuth logs), R3-1 (short secrets)
# =============================================================================


def test_f6_r3_loopback_oauth_issuance_and_refresh_suppress_http_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F6 R3: Real loopback HTTP server never leaks OAuth tokens or creds in httpx/httpcore logs."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")

    client_id = "NX/CID+R3 101"
    client_secret = "NX/SEC+R3=202"
    tok_initial = "NX/TOK1+INIT 303"
    tok_refreshed = "NX/TOK2+REF=404"
    search_payload = _load_fixture("nexar", "search_imu.json")

    state: dict[str, Any] = {
        "token_calls": 0,
        "gql_calls": 0,
        "auth_headers": [],
    }
    lock = threading.Lock()

    class _NexarLoopbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)

            if self.path == "/connect/token":
                with lock:
                    state["token_calls"] += 1
                    call_idx = state["token_calls"]
                issued = tok_initial if call_idx == 1 else tok_refreshed
                reason = (
                    f"TokenOK {issued} {quote(issued, safe='')} {quote_plus(issued)} "
                    f"{client_id} {quote(client_id, safe='')} {quote_plus(client_id)} "
                    f"{client_secret} {quote(client_secret, safe='')} {quote_plus(client_secret)}"
                )
                body = json.dumps({"access_token": issued, "expires_in": 3600}).encode("utf-8")
                self.send_response(200, reason)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/graphql":
                auth_header = self.headers.get("Authorization", "")
                with lock:
                    state["gql_calls"] += 1
                    gql_idx = state["gql_calls"]
                    state["auth_headers"].append(auth_header)

                if gql_idx == 1:
                    reason = (
                        f"Expired {tok_initial} {quote(tok_initial, safe='')} "
                        f"{quote_plus(tok_initial)}"
                    )
                    body = b'{"error":"expired"}'
                    self.send_response(401, reason)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                reason = (
                    f"OK {tok_refreshed} {quote(tok_refreshed, safe='')} "
                    f"{quote_plus(tok_refreshed)}"
                )
                self.send_response(200, reason)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(search_payload)))
                self.end_headers()
                self.wfile.write(search_payload)
                return

            self.send_response(404, "Not Found")
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _NexarLoopbackHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    db = _new_db(tmp_path, "nexar_f6_r3_loopback.sqlite")
    try:
        with NexarAdapter(
            db,
            client_id=client_id,
            client_secret=client_secret,
            base_url=f"http://127.0.0.1:{port}/graphql",
            token_url=f"http://127.0.0.1:{port}/connect/token",
        ) as adapter:
            sr = adapter.search(SearchRequest(query="BMI270"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        db.close()

    assert state["token_calls"] == 2
    assert state["gql_calls"] == 2
    assert state["auth_headers"] == [f"Bearer {tok_initial}", f"Bearer {tok_refreshed}"]
    assert len(sr.candidates) == 1
    assert sr.candidates[0].part.mpn_display == "BMI270"

    # Confirm caplog genuinely captured httpx & httpcore.http11 records for GraphQL traffic
    # while emitting zero records for /connect/token and zero credential-bearing records.
    captured_loggers = {rec.name for rec in caplog.records}
    assert "httpx" in captured_loggers
    assert "httpcore.http11" in captured_loggers
    assert not any("/connect/token" in rec.getMessage() for rec in caplog.records)

    sentinels = [client_id, client_secret, tok_initial, tok_refreshed]
    _assert_no_sentinels(caplog.text, sentinels, context="loopback.caplog.text")
    for rec in caplog.records:
        _assert_no_sentinels(rec.getMessage(), sentinels, context=f"loopback.{rec.name}.msg")
        _assert_no_sentinels(repr(rec.args), sentinels, context=f"loopback.{rec.name}.args")


def _snapshot_offers(offers: list[Any]) -> list[tuple[Any, ...]]:
    return [
        (
            o.distributor_sku,
            o.stock_qty,
            o.moq,
            o.order_multiple,
            [(pb.qty, pb.unit_price, pb.currency) for pb in o.price_breaks],
        )
        for o in offers
    ]


def _snapshot_part(part: Any) -> tuple[Any, ...]:
    return (
        part.manufacturer_norm,
        part.mpn_norm,
        part.base_electrical_key,
        part.package_code,
        part.rohs_status,
        part.lifecycle_status,
    )


def _snapshot_subs(sub_res: Any) -> tuple[int, list[tuple[Any, ...]]]:
    return (
        sub_res.total_raw_count,
        [
            (
                s.manufacturer_norm,
                s.mpn_norm,
                list(s.distributor_skus),
                s.unit_price,
                s.quantity_available,
            )
            for s in sub_res.substitutes
        ],
    )


def test_r3_1_short_colliding_credentials_never_corrupt_structured_fields_and_still_scrub_outputs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R3-1: Short colliding credentials preserve parsed fields while scrubbing free-text/raw."""
    caplog.set_level(logging.DEBUG)

    # --- 1. Arrow (arrow/search_buck.json): api_login="min", api_key="qty" ---
    arrow_fixture = _load_fixture("arrow", "search_buck.json")

    def _run_arrow(db_name: str, api_login: str, api_key: str) -> dict[str, Any]:
        db = _new_db(tmp_path, db_name)

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=arrow_fixture)

        with ArrowAdapter(
            db,
            api_login=api_login,
            api_key=api_key,
            transport=httpx.MockTransport(handler),
        ) as adapter:
            sr = adapter.search(SearchRequest(query="TPS62840DLCR", raw=True))
            gp = adapter.get_part("TPS62840DLCR", raw=True)
            ps = adapter.get_pricing_stock(["ARROW-TPS62840DLCR-TR"])
            subs = adapter.get_substitutions("TPS62840DLCR")
        db.close()
        return {"sr": sr, "gp": gp, "ps": ps, "subs": subs}

    arw_collide = _run_arrow("r3_arrow_collide.sqlite", "min", "qty")
    arw_safe = _run_arrow("r3_arrow_safe.sqlite", "ARW-SAFE-LOGIN-99", "ARW-SAFE-KEY-99")

    assert _snapshot_part(arw_collide["sr"].candidates[0].part) == _snapshot_part(
        arw_safe["sr"].candidates[0].part
    )
    assert _snapshot_offers(arw_collide["sr"].candidates[0].offers) == _snapshot_offers(
        arw_safe["sr"].candidates[0].offers
    )
    assert _snapshot_part(arw_collide["gp"].part) == _snapshot_part(arw_safe["gp"].part)
    assert _snapshot_offers(arw_collide["gp"].offers) == _snapshot_offers(arw_safe["gp"].offers)
    assert _snapshot_offers(arw_collide["ps"].offers) == _snapshot_offers(arw_safe["ps"].offers)
    assert _snapshot_subs(arw_collide["subs"]) == _snapshot_subs(arw_safe["subs"])

    # Explicit regression checks on Arrow MOQ and price-break quantities.
    arw_offer = arw_collide["gp"].offers[0]
    assert arw_offer.moq == 3000
    assert arw_offer.order_multiple == 3000
    assert arw_offer.stock_qty == 12000
    assert [pb.qty for pb in arw_offer.price_breaks] == [3000, 9000]
    assert arw_collide["sr"].raw_payload is not None
    assert arw_collide["gp"].raw_payload is not None
    _assert_no_sentinels(
        json.dumps(arw_collide["sr"].raw_payload), ["min", "qty"], context="r3.arrow.search.raw"
    )
    _assert_no_sentinels(
        json.dumps(arw_collide["gp"].raw_payload), ["min", "qty"], context="r3.arrow.get_part.raw"
    )

    # --- 2. Farnell (farnell/search_mcu.json): api_key="pri" ---
    farnell_fixture = _load_fixture("farnell", "search_mcu.json")

    def _run_farnell(db_name: str, api_key: str) -> dict[str, Any]:
        db = _new_db(tmp_path, db_name)

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=farnell_fixture)

        with FarnellAdapter(
            db,
            api_key=api_key,
            transport=httpx.MockTransport(handler),
        ) as adapter:
            sr = adapter.search(SearchRequest(query="STM32U575RIT6", raw=True))
            gp = adapter.get_part("STM32U575RIT6", raw=True)
            ps = adapter.get_pricing_stock(["3682951"])
            subs = adapter.get_substitutions("STM32U575RIT6")
        db.close()
        return {"sr": sr, "gp": gp, "ps": ps, "subs": subs}

    fnl_collide = _run_farnell("r3_farnell_collide.sqlite", "pri")
    fnl_safe = _run_farnell("r3_farnell_safe.sqlite", "FNL-SAFE-KEY-99")

    assert _snapshot_part(fnl_collide["sr"].candidates[0].part) == _snapshot_part(
        fnl_safe["sr"].candidates[0].part
    )
    assert _snapshot_offers(fnl_collide["sr"].candidates[0].offers) == _snapshot_offers(
        fnl_safe["sr"].candidates[0].offers
    )
    assert _snapshot_part(fnl_collide["gp"].part) == _snapshot_part(fnl_safe["gp"].part)
    assert _snapshot_offers(fnl_collide["gp"].offers) == _snapshot_offers(fnl_safe["gp"].offers)
    assert _snapshot_offers(fnl_collide["ps"].offers) == _snapshot_offers(fnl_safe["ps"].offers)
    assert _snapshot_subs(fnl_collide["subs"]) == _snapshot_subs(fnl_safe["subs"])

    assert [pb.qty for pb in fnl_collide["gp"].offers[0].price_breaks] == [1, 25]
    assert fnl_collide["sr"].raw_payload is not None
    assert fnl_collide["gp"].raw_payload is not None
    _assert_no_sentinels(
        json.dumps(fnl_collide["sr"].raw_payload), ["pri"], context="r3.farnell.search.raw"
    )
    _assert_no_sentinels(
        json.dumps(fnl_collide["gp"].raw_payload), ["pri"], context="r3.farnell.get_part.raw"
    )

    # --- 3. Nexar (nexar/search_imu.json & multi_match_imu.json): cid="min", sec="sku" ---
    nexar_search_fixture = _load_fixture("nexar", "search_imu.json")
    nexar_match_fixture = _load_fixture("nexar", "multi_match_imu.json")

    def _run_nexar(db_name: str, client_id: str, client_secret: str) -> dict[str, Any]:
        db = _new_db(tmp_path, db_name)

        def handler(req: httpx.Request) -> httpx.Response:
            if str(req.url).endswith("/connect/token"):
                return httpx.Response(
                    200, json={"access_token": "nx-tok-r3-safe", "expires_in": 3600}
                )
            body = json.loads(req.content.decode("utf-8"))
            if "supSearchMpn" in body.get("query", ""):
                return httpx.Response(200, content=nexar_search_fixture)
            return httpx.Response(200, content=nexar_match_fixture)

        with NexarAdapter(
            db,
            client_id=client_id,
            client_secret=client_secret,
            transport=httpx.MockTransport(handler),
        ) as adapter:
            sr = adapter.search(SearchRequest(query="BMI270", raw=True))
            gp = adapter.get_part("BMI270", raw=True)
            ps = adapter.get_pricing_stock(["DigiKey:828-BMI270-CT-ND"])
            subs = adapter.get_substitutions("BMI270")
        db.close()
        return {"sr": sr, "gp": gp, "ps": ps, "subs": subs}

    nx_collide = _run_nexar("r3_nexar_collide.sqlite", "min", "sku")
    nx_safe = _run_nexar("r3_nexar_safe.sqlite", "NX-SAFE-CID-99", "NX-SAFE-SEC-99")

    assert _snapshot_part(nx_collide["sr"].candidates[0].part) == _snapshot_part(
        nx_safe["sr"].candidates[0].part
    )
    assert _snapshot_offers(nx_collide["sr"].candidates[0].offers) == _snapshot_offers(
        nx_safe["sr"].candidates[0].offers
    )
    assert _snapshot_part(nx_collide["gp"].part) == _snapshot_part(nx_safe["gp"].part)
    assert _snapshot_offers(nx_collide["gp"].offers) == _snapshot_offers(nx_safe["gp"].offers)
    assert _snapshot_offers(nx_collide["ps"].offers) == _snapshot_offers(nx_safe["ps"].offers)
    assert _snapshot_subs(nx_collide["subs"]) == _snapshot_subs(nx_safe["subs"])

    assert nx_collide["sr"].candidates[0].offers[0].distributor_sku == "Mouser:262-BMI270"
    assert nx_collide["gp"].offers[0].distributor_sku == "DigiKey:828-BMI270-CT-ND"
    assert nx_collide["sr"].raw_payload is not None
    assert nx_collide["gp"].raw_payload is not None
    _assert_no_sentinels(
        json.dumps(nx_collide["sr"].raw_payload), ["min", "sku"], context="r3.nexar.search.raw"
    )
    _assert_no_sentinels(
        json.dumps(nx_collide["gp"].raw_payload), ["min", "sku"], context="r3.nexar.get_part.raw"
    )

    # --- 4. Verify short colliding credentials are still scrubbed from description, URLs,
    #        raw_payload, logs, and exceptions across all 3 providers ---
    caplog.clear()

    # Arrow echo check
    arw_echo_obj = json.loads(arrow_fixture)
    arw_part_node = arw_echo_obj["itemserviceresult"]["data"][0]["PartList"][0]
    arw_part_node["desc"] = "Buck converter min qty details"
    arw_part_node["dataSheetUrl"] = "https://example.invalid/ds.pdf?a=min&b=qty"
    arw_sp_node = arw_part_node["InvOrg"]["webSites"][0]["sources"][0]["sourceParts"][0]
    arw_sp_node["buyUrl"] = "https://example.invalid/buy?login=min&k=qty"

    arw_echo_db = _new_db(tmp_path, "r3_arrow_echo.sqlite")

    def arw_echo_handler(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("search_token") == "ERR_ECHO":
            return httpx.Response(
                502,
                extensions={"reason_phrase": b"Bad min qty"},
                text="failed min qty",
            )
        return httpx.Response(
            200,
            extensions={"reason_phrase": b"OK min qty"},
            json=arw_echo_obj,
        )

    with ArrowAdapter(
        arw_echo_db,
        api_login="min",
        api_key="qty",
        transport=httpx.MockTransport(arw_echo_handler),
    ) as arw_e:
        res_a = arw_e.get_part("TPS62840DLCR", raw=True)
        assert res_a.offers[0].moq == 3000
        assert [pb.qty for pb in res_a.offers[0].price_breaks] == [3000, 9000]
        _assert_no_sentinels(res_a.part.description or "", ["min", "qty"], context="r3.arw.desc")
        _assert_no_sentinels(
            res_a.part.primary_datasheet_url or "", ["min", "qty"], context="r3.arw.ds_url"
        )
        _assert_no_sentinels(
            res_a.offers[0].product_url or "", ["min", "qty"], context="r3.arw.buy_url"
        )
        _assert_no_sentinels(
            json.dumps(res_a.raw_payload), ["min", "qty"], context="r3.arw.raw_echo"
        )
        with pytest.raises(UpstreamError) as a_exc:
            arw_e.get_part("ERR_ECHO")
        _assert_no_sentinels(str(a_exc.value), ["min", "qty"], context="r3.arw.exc")
    arw_echo_db.close()

    # Farnell echo check
    fnl_echo_obj = json.loads(farnell_fixture)
    fnl_prod_node = fnl_echo_obj["keywordSearchReturn"]["products"][0]
    fnl_prod_node["displayName"] = "MCU pri secret text"
    fnl_prod_node["datasheets"][0]["url"] = "https://example.invalid/ds.pdf?k=pri"
    fnl_prod_node["productUrl"] = "https://example.invalid/farnell?callInfo.apiKey=pri"

    fnl_echo_db = _new_db(tmp_path, "r3_farnell_echo.sqlite")

    def fnl_echo_handler(req: httpx.Request) -> httpx.Response:
        if "ERR_ECHO" in req.url.params.get("term", ""):
            return httpx.Response(
                502,
                extensions={"reason_phrase": b"Bad pri"},
                text="failed pri",
            )
        return httpx.Response(
            200,
            extensions={"reason_phrase": b"OK pri"},
            json=fnl_echo_obj,
        )

    with FarnellAdapter(
        fnl_echo_db,
        api_key="pri",
        transport=httpx.MockTransport(fnl_echo_handler),
    ) as fnl_e:
        res_f = fnl_e.get_part("STM32U575RIT6", raw=True)
        assert [pb.qty for pb in res_f.offers[0].price_breaks] == [1, 25]
        _assert_no_sentinels(res_f.part.description or "", ["pri"], context="r3.fnl.desc")
        _assert_no_sentinels(
            res_f.part.primary_datasheet_url or "", ["pri"], context="r3.fnl.ds_url"
        )
        _assert_no_sentinels(res_f.offers[0].product_url or "", ["pri"], context="r3.fnl.prod_url")
        _assert_no_sentinels(json.dumps(res_f.raw_payload), ["pri"], context="r3.fnl.raw_echo")
        with pytest.raises(UpstreamError) as f_exc:
            fnl_e.get_part("ERR_ECHO")
        _assert_no_sentinels(str(f_exc.value), ["pri"], context="r3.fnl.exc")
    fnl_echo_db.close()

    # Nexar echo check
    nx_echo_obj = json.loads(nexar_match_fixture)
    nx_part_node = nx_echo_obj["data"]["supMultiMatch"][0]["parts"][0]
    nx_part_node["shortDescription"] = "IMU min sku text"
    nx_part_node["bestDatasheet"]["url"] = "https://example.invalid/imu.pdf?a=min&b=sku"
    nx_part_node["sellers"][0]["offers"][0]["clickUrl"] = "https://example.invalid/dk?c=min&d=sku"

    nx_echo_db = _new_db(tmp_path, "r3_nexar_echo.sqlite")

    def nx_echo_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/connect/token"):
            return httpx.Response(
                200,
                extensions={"reason_phrase": b"OK min sku"},
                json={"access_token": "nx-tok-r3-echo", "expires_in": 3600},
            )
        body = json.loads(req.content.decode("utf-8"))
        if "ERR_ECHO" in json.dumps(body):
            return httpx.Response(
                200,
                extensions={"reason_phrase": b"OK min sku"},
                json={"errors": [{"message": "upstream failure min sku"}]},
            )
        return httpx.Response(
            200,
            extensions={"reason_phrase": b"OK min sku"},
            json=nx_echo_obj,
        )

    with NexarAdapter(
        nx_echo_db,
        client_id="min",
        client_secret="sku",
        transport=httpx.MockTransport(nx_echo_handler),
    ) as nx_e:
        res_n = nx_e.get_part("BMI270", raw=True)
        assert res_n.offers[0].distributor_sku == "DigiKey:828-BMI270-CT-ND"
        _assert_no_sentinels(res_n.part.description or "", ["min", "sku"], context="r3.nx.desc")
        _assert_no_sentinels(
            res_n.part.primary_datasheet_url or "", ["min", "sku"], context="r3.nx.ds_url"
        )
        _assert_no_sentinels(
            res_n.offers[0].product_url or "", ["min", "sku"], context="r3.nx.click_url"
        )
        _assert_no_sentinels(
            json.dumps(res_n.raw_payload), ["min", "sku"], context="r3.nx.raw_echo"
        )
        with pytest.raises(UpstreamError) as n_exc:
            nx_e.get_part("ERR_ECHO")
        _assert_no_sentinels(str(n_exc.value), ["min", "sku"], context="r3.nx.exc")
    nx_echo_db.close()

    # Ensure HTTP logs emitted during the echo checks never leaked the short colliding secrets.
    _assert_no_sentinels(caplog.text, ["min", "qty", "pri", "sku"], context="r3.echo.caplog")


# =============================================================================
# FU-025 Extended Provider Hardening Tests
# =============================================================================


def test_fu025_nexar_oauth_429_and_graphql_quota_persisted_without_leaks(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FU-025: Nexar persists OAuth 429 and GraphQL quota exhaustion into RateLimitBudgeter."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")

    cid = "NX_CID_FU025_SECRET"
    csec = "NX_SEC_FU025_SECRET"
    tok = "NX_TOK_FU025_BEARER"

    # 1. OAuth HTTP 429 with Retry-After + rate-limit headers persists into RateLimitBudgeter
    #    and suppresses HTTP logs without leaking credentials.
    oauth_db = _new_db(tmp_path, "nexar_oauth_429.sqlite")
    oauth_calls = 0

    def oauth_429_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls
        oauth_calls += 1
        return httpx.Response(
            429,
            headers={
                "Retry-After": "120",
                "X-BurstLimit-Limit": "10",
                "X-BurstLimit-Remaining": "0",
            },
            extensions={"reason_phrase": f"TooMany {cid} {csec}".encode()},
            json={"error": f"rate_limited {csec}"},
        )

    with NexarAdapter(
        oauth_db,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(oauth_429_handler),
    ) as adapter_oauth:
        with pytest.raises(QuotaExhaustedError) as qerr:
            adapter_oauth.search(SearchRequest(query="BMI270"))
        assert qerr.value.retry_after_seconds == 120
        _assert_no_sentinels(str(qerr.value), [cid, csec], context="nexar.oauth_429.err")
        status = adapter_oauth.rate_limit_status()
        assert status.remaining_minute == 0
        assert status.limit_minute == 10
        assert status.reset_at is not None

        # Subsequent request is blocked locally by RateLimitBudgeter (0 extra HTTP calls).
        with pytest.raises(QuotaExhaustedError):
            adapter_oauth.search(SearchRequest(query="BMI270"))
        assert oauth_calls == 1
    oauth_db.close()

    # 2. GraphQL HTTP 200 quota error persists remaining_day=0 even when headers report positive
    #    quota, blocking subsequent calls locally with zero credential leaks.
    gql_db = _new_db(tmp_path, "nexar_gql_quota.sqlite")
    gql_calls = 0

    def gql_quota_handler(req: httpx.Request) -> httpx.Response:
        nonlocal gql_calls
        if str(req.url).endswith("/connect/token"):
            return httpx.Response(200, json={"access_token": tok, "expires_in": 3600})
        gql_calls += 1
        return httpx.Response(
            200,
            headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "25"},
            json={
                "errors": [
                    {"message": f"Evaluation lifetime part limit reached for {csec} / {tok}"}
                ]
            },
        )

    with NexarAdapter(
        gql_db,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(gql_quota_handler),
    ) as adapter_gql:
        with pytest.raises(QuotaExhaustedError) as gql_err:
            adapter_gql.get_part("BMI270")
        _assert_no_sentinels(str(gql_err.value), [cid, csec, tok], context="nexar.gql_quota.err")
        status_gql = adapter_gql.rate_limit_status()
        assert status_gql.remaining_day == 0
        assert status_gql.limit_day == 100

        # Subsequent call is short-circuited locally by RateLimitBudgeter (0 extra GQL calls).
        with pytest.raises(QuotaExhaustedError):
            adapter_gql.get_part("BMI270")
        assert gql_calls == 1
    gql_db.close()

    _assert_no_sentinels(caplog.text, [cid, csec, tok], context="fu025.nexar.caplog")


def test_fu025_farnell_negative_cache_scoped_by_store_id(tmp_path: Path) -> None:
    """FU-025: A miss on uk.farnell.com must NOT poison www.newark.com negative cache."""
    db = _new_db(tmp_path, "farnell_store_scope.sqlite")
    miss_payload = _load_fixture("farnell", "empty_miss.json")
    hit_payload = _load_fixture("farnell", "search_mcu.json")
    seen_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        store = request.url.params.get("storeInfo.id", "")
        term = request.url.params.get("term", "")
        seen_calls.append((store, term))
        if store.lower() == "uk.farnell.com":
            return httpx.Response(200, content=miss_payload)
        return httpx.Response(200, content=hit_payload)

    with (
        FarnellAdapter(
            db,
            api_key="fnl-store-test-key",
            store_id="uk.farnell.com",
            transport=httpx.MockTransport(handler),
        ) as uk,
        FarnellAdapter(
            db,
            api_key="fnl-store-test-key",
            store_id="UK.FARNELL.COM",
            transport=httpx.MockTransport(handler),
        ) as uk_upper,
        FarnellAdapter(
            db,
            api_key="fnl-store-test-key",
            store_id="www.newark.com",
            transport=httpx.MockTransport(handler),
        ) as newark,
    ):
        # 1. Miss on uk.farnell.com is cached under normalized uk.farnell.com key.
        with pytest.raises(PartNotFoundError) as err1:
            uk.get_part("STM32U575RIT6")
        assert err1.value.from_negative_cache is False
        assert len(seen_calls) == 1

        # Repeat lookup on UK.FARNELL.COM hits the normalized uk.farnell.com negative cache.
        with pytest.raises(PartNotFoundError) as err2:
            uk_upper.get_part("STM32U575RIT6")
        assert err2.value.from_negative_cache is True
        assert len(seen_calls) == 1

        # 2. Lookup on www.newark.com is NOT poisoned and fetches successfully.
        us_details = newark.get_part("STM32U575RIT6")
        assert us_details.part.mpn_display == "STM32U575RIT6"
        assert us_details.offers[0].price_breaks[0].currency == "USD"
        assert seen_calls[-1][0] == "www.newark.com"
        assert len(seen_calls) == 2

    db.close()


# =============================================================================
# Verify-BL-C R1 Closure Tests: P1-2 & P1-3
# =============================================================================


@pytest.mark.parametrize("endpoint", ["oauth", "graphql"])
@pytest.mark.parametrize(
    "case_name,headers,expect_min_zero,expect_day_val,advance_s",
    [
        (
            "positive_remaining_short_retry_after",
            {
                "Retry-After": "120",
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "25",
            },
            True,
            25,
            121,
        ),
        (
            "positive_remaining_short_retry_after_with_midnight_reset",
            {
                "Retry-After": "120",
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "25",
                "X-RateLimit-Reset": "2026-12-22T00:00:00Z",
            },
            True,
            25,
            121,
        ),
        (
            "positive_remaining_no_retry_after",
            {
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "25",
            },
            False,
            0,
            86401,
        ),
        (
            "positive_remaining_long_retry_after",
            {
                "Retry-After": "7200",
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "25",
            },
            False,
            0,
            7201,
        ),
        (
            "zero_remaining_short_retry_after",
            {
                "Retry-After": "90",
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "0",
            },
            True,
            0,
            91,
        ),
        (
            "absent_remaining_short_retry_after",
            {"Retry-After": "60"},
            True,
            None,
            61,
        ),
        (
            "absent_remaining_absent_retry_after",
            {},
            False,
            0,
            86401,
        ),
    ],
)
def test_verify_blc_p1_2_nexar_429_persists_blocks_across_reopen_and_resumes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    endpoint: str,
    case_name: str,
    headers: dict[str, str],
    expect_min_zero: bool,
    expect_day_val: int | None,
    advance_s: int,
) -> None:
    """P1-2: OAuth & GraphQL 429 persist exhaustion, survive reopen, and resume after reset_at."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")

    cid = "NX_CID_P12_SECRET"
    csec = "NX_SEC_P12_SECRET"
    tok = "NX_TOK_P12_BEARER"
    search_payload = _load_fixture("nexar", "search_imu.json")

    current_time = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]

    def fake_clock() -> datetime:
        return current_time[0]

    db_path = tmp_path / f"nexar_p12_{endpoint}_{case_name}.sqlite"
    db = Database(db_path)
    db.migrate()

    fail_next = [True]
    oauth_calls = 0
    gql_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls, gql_calls
        if str(req.url).endswith("/connect/token"):
            oauth_calls += 1
            if endpoint == "oauth" and fail_next[0]:
                return httpx.Response(
                    429,
                    headers=headers,
                    extensions={"reason_phrase": f"TooMany {cid} {csec}".encode()},
                    json={"error": f"rate_limited {csec}"},
                )
            return httpx.Response(200, json={"access_token": tok, "expires_in": 864000})
        gql_calls += 1
        if endpoint == "graphql" and fail_next[0]:
            return httpx.Response(
                429,
                headers=headers,
                extensions={"reason_phrase": f"TooMany {tok}".encode()},
                json={"error": f"rate_limited {tok}"},
            )
        return httpx.Response(200, content=search_payload)

    with NexarAdapter(
        db,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(handler),
        clock=fake_clock,
    ) as adapter:
        with pytest.raises(QuotaExhaustedError) as qerr:
            adapter.search(SearchRequest(query="BMI270"))
        _assert_no_sentinels(str(qerr.value), [cid, csec, tok], context=f"p12.{endpoint}.err")

        status = adapter.rate_limit_status()
        if expect_min_zero:
            assert status.remaining_minute == 0
        assert status.remaining_day == expect_day_val
        assert status.reset_at is not None

        calls_after_429 = (oauth_calls, gql_calls)
        # Immediate retry is blocked locally (0 extra HTTP calls).
        with pytest.raises(QuotaExhaustedError):
            adapter.search(SearchRequest(query="BMI270"))
        assert (oauth_calls, gql_calls) == calls_after_429

    db.close()

    # Reopen DB + fresh adapter: STILL blocked before reset_at!
    db2 = Database(db_path)
    fail_next[0] = False
    with NexarAdapter(
        db2,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(handler),
        clock=fake_clock,
    ) as adapter2:
        with pytest.raises(QuotaExhaustedError):
            adapter2.search(SearchRequest(query="BMI270"))
        assert (oauth_calls, gql_calls) == calls_after_429

        # Advance clock past reset_at -> resumes cleanly and preserves positive remaining_day!
        current_time[0] = current_time[0] + timedelta(seconds=advance_s)
        res = adapter2.search(SearchRequest(query="BMI270"))
        assert len(res.candidates) == 1
        if expect_min_zero and expect_day_val is not None and expect_day_val > 0:
            assert adapter2.rate_limit_status().remaining_day == expect_day_val

    # Verify zero credential leaks in SQLite rate_limits table and HTTP logs.
    rows = db2.connection.execute("SELECT * FROM rate_limits").fetchall()
    db_dump = " ".join(str(dict(r)) for r in rows)
    _assert_no_sentinels(db_dump, [cid, csec, tok], context=f"p12.{endpoint}.sqlite")
    _assert_no_sentinels(caplog.text, [cid, csec, tok], context=f"p12.{endpoint}.caplog")
    db2.close()


@pytest.mark.parametrize("path", ["oauth_429", "graphql_429", "graphql_200_quota"])
@pytest.mark.parametrize("seeded_remaining_minute", [None, 7])
def test_verify_blc_r2_p1_2_short_cooldown_normalizes_remaining_minute_on_day_zero(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    path: str,
    seeded_remaining_minute: int | None,
) -> None:
    """R2 P1-2: Short cooldown persists remaining_minute=0 even when remaining_day=0."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")

    cid = "NX_CID_R2P12_SECRET"
    csec = "NX_SEC_R2P12_SECRET"
    tok = "NX_TOK_R2P12_BEARER"
    search_payload = _load_fixture("nexar", "search_imu.json")
    headers = {
        "X-RateLimit-Limit": "100",
        "X-RateLimit-Remaining": "0",
        "Retry-After": "120",
    }

    current_time = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]

    def fake_clock() -> datetime:
        return current_time[0]

    db_path = tmp_path / f"nexar_r2p12_{path}_{seeded_remaining_minute}.sqlite"
    db = Database(db_path)
    db.migrate()

    fail_next = [True]
    oauth_calls = 0
    gql_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls, gql_calls
        if str(req.url).endswith("/connect/token"):
            oauth_calls += 1
            if path == "oauth_429" and fail_next[0]:
                return httpx.Response(
                    429,
                    headers=headers,
                    extensions={"reason_phrase": f"TooMany {cid} {csec}".encode()},
                    json={"error": f"rate_limited {csec}"},
                )
            return httpx.Response(200, json={"access_token": tok, "expires_in": 864000})
        gql_calls += 1
        if path == "graphql_429" and fail_next[0]:
            return httpx.Response(
                429,
                headers=headers,
                extensions={"reason_phrase": f"TooMany {tok}".encode()},
                json={"error": f"rate_limited {tok}"},
            )
        if path == "graphql_200_quota" and fail_next[0]:
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "errors": [
                        {
                            "message": f"Request rejected for {csec} / {tok}",
                            "extensions": {"code": "RATE_LIMITED"},
                        }
                    ]
                },
            )
        return httpx.Response(200, content=search_payload)

    with NexarAdapter(
        db,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(handler),
        clock=fake_clock,
    ) as adapter:
        if seeded_remaining_minute is not None:
            adapter.budgeter.set_quota(
                "nexar",
                QuotaEntry(
                    remaining_day=50,
                    limit_day=100,
                    remaining_minute=seeded_remaining_minute,
                    limit_minute=10,
                    reset_at=current_time[0] + timedelta(hours=12),
                ),
            )

        with pytest.raises(QuotaExhaustedError) as qerr:
            adapter.search(SearchRequest(query="BMI270"))
        _assert_no_sentinels(
            str(qerr.value),
            [cid, csec, tok],
            context=f"r2p12.{path}.{seeded_remaining_minute}.err",
        )

        status = adapter.rate_limit_status()
        assert status.remaining_minute == 0
        assert status.remaining_day == 0
        assert status.reset_at is not None

        calls_after_block = (oauth_calls, gql_calls)
        with pytest.raises(QuotaExhaustedError):
            adapter.search(SearchRequest(query="BMI270"))
        assert (oauth_calls, gql_calls) == calls_after_block

    db.close()

    # Reopen DB + fresh adapter: STILL blocked before reset with 0 extra HTTP calls.
    db2 = Database(db_path)
    fail_next[0] = False
    with NexarAdapter(
        db2,
        client_id=cid,
        client_secret=csec,
        transport=httpx.MockTransport(handler),
        clock=fake_clock,
    ) as adapter2:
        reopened_status = adapter2.rate_limit_status()
        assert reopened_status.remaining_minute == 0
        assert reopened_status.remaining_day == 0
        with pytest.raises(QuotaExhaustedError):
            adapter2.search(SearchRequest(query="BMI270"))
        assert (oauth_calls, gql_calls) == calls_after_block

        # Advance controlled clock past reset -> recovers cleanly.
        current_time[0] = current_time[0] + timedelta(seconds=121)
        res = adapter2.search(SearchRequest(query="BMI270"))
        assert len(res.candidates) == 1

    rows = db2.connection.execute("SELECT * FROM rate_limits").fetchall()
    db_dump = " ".join(str(dict(r)) for r in rows)
    _assert_no_sentinels(
        db_dump,
        [cid, csec, tok],
        context=f"r2p12.{path}.{seeded_remaining_minute}.sqlite",
    )
    _assert_no_sentinels(
        caplog.text,
        [cid, csec, tok],
        context=f"r2p12.{path}.{seeded_remaining_minute}.caplog",
    )
    db2.close()


def test_verify_blc_r2_p1_2_preserves_daily_reset_at_on_day_zero(tmp_path: Path) -> None:
    """R2 P1-2: Normalizing remaining_minute=0 must NOT shorten an existing daily reset_at."""
    midnight = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)
    current_time = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]

    def fake_clock() -> datetime:
        return current_time[0]

    db = _new_db(tmp_path, "nexar_r2p12_daily_reset.sqlite")

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "0",
                "Retry-After": "120",
                "X-RateLimit-Reset": "2026-12-22T00:00:00Z",
            },
        )

    with NexarAdapter(
        db,
        client_id="cid-r2p12-reset",
        client_secret="sec-r2p12-reset",
        transport=httpx.MockTransport(handler),
        clock=fake_clock,
    ) as adapter:
        adapter.budgeter.set_quota(
            "nexar",
            QuotaEntry(
                remaining_day=50,
                limit_day=100,
                remaining_minute=7,
                limit_minute=10,
                reset_at=midnight,
            ),
        )
        with pytest.raises(QuotaExhaustedError):
            adapter.search(SearchRequest(query="BMI270"))
        status = adapter.rate_limit_status()
        assert status.remaining_minute == 0
        assert status.remaining_day == 0
        assert status.reset_at == midnight
    db.close()


def test_verify_blc_p1_3_nexar_graphql_error_classification(tmp_path: Path) -> None:
    """P1-3: Non-quota GraphQL errors raise UpstreamError without poisoning quota; real ones do."""
    search_payload = _load_fixture("nexar", "search_imu.json")
    current_time = [datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC)]

    def fake_clock() -> datetime:
        return current_time[0]

    # 1. Non-quota GraphQL HTTP 200 errors must raise UpstreamError with ZERO quota persistence
    #    and allow subsequent lookups to succeed cleanly.
    for non_quota_msg in (
        "Could not generate response",
        "Invalid value for argument limit",
    ):
        db = _new_db(tmp_path, f"non_quota_{abs(hash(non_quota_msg))}.sqlite")
        gql_calls = 0

        def non_quota_handler(
            req: httpx.Request,
            msg: str = non_quota_msg,
        ) -> httpx.Response:
            nonlocal gql_calls
            if str(req.url).endswith("/connect/token"):
                return httpx.Response(200, json={"access_token": "nx-tok-ok", "expires_in": 3600})
            gql_calls += 1
            if gql_calls == 1:
                return httpx.Response(200, json={"errors": [{"message": msg}]})
            return httpx.Response(200, content=search_payload)

        with NexarAdapter(
            db,
            client_id="cid-p13",
            client_secret="sec-p13",
            transport=httpx.MockTransport(non_quota_handler),
            clock=fake_clock,
        ) as adapter:
            with pytest.raises(UpstreamError, match=non_quota_msg):
                adapter.search(SearchRequest(query="BMI270"))
            # Zero quota rows persisted.
            assert db.connection.execute("SELECT COUNT(*) FROM rate_limits").fetchone()[0] == 0
            status = adapter.rate_limit_status()
            assert status.remaining_day is None
            assert status.remaining_minute is None
            # Subsequent lookup succeeds cleanly.
            sr = adapter.search(SearchRequest(query="BMI270"))
            assert len(sr.candidates) == 1
            assert gql_calls == 2
        db.close()

    # 2. Structured extensions.code=RATE_LIMITED and explicit quota messages persist exhaustion.
    quota_cases: list[tuple[str, dict[str, Any], dict[str, str], bool]] = [
        (
            "ext_code_rate_limited",
            {"message": "Request rejected", "extensions": {"code": "RATE_LIMITED"}},
            {"Retry-After": "120", "X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "25"},
            True,
        ),
        (
            "eval_lifetime_part_limit",
            {"message": "Evaluation lifetime part limit reached"},
            {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "10"},
            False,
        ),
        (
            "explicit_rate_limit_msg",
            {"message": "API rate limit exceeded, please retry later"},
            {"Retry-After": "60", "X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "50"},
            True,
        ),
    ]
    for label, err_obj, resp_headers, expect_short in quota_cases:
        db = _new_db(tmp_path, f"quota_{label}.sqlite")
        gql_calls = 0

        def quota_handler(
            req: httpx.Request,
            e_obj: dict[str, Any] = err_obj,
            hdrs: dict[str, str] = resp_headers,
        ) -> httpx.Response:
            nonlocal gql_calls
            if str(req.url).endswith("/connect/token"):
                return httpx.Response(200, json={"access_token": "nx-tok-q", "expires_in": 3600})
            gql_calls += 1
            return httpx.Response(200, headers=hdrs, json={"errors": [e_obj]})

        with NexarAdapter(
            db,
            client_id="cid-p13",
            client_secret="sec-p13",
            transport=httpx.MockTransport(quota_handler),
            clock=fake_clock,
        ) as adapter:
            with pytest.raises(QuotaExhaustedError):
                adapter.search(SearchRequest(query="BMI270"))
            assert gql_calls == 1
            st = adapter.rate_limit_status()
            if expect_short:
                assert st.remaining_minute == 0
                assert st.remaining_day is not None and st.remaining_day > 0
            else:
                assert st.remaining_day == 0
            # Subsequent lookup is blocked locally (0 extra GraphQL calls).
            with pytest.raises(QuotaExhaustedError):
                adapter.search(SearchRequest(query="BMI270"))
            assert gql_calls == 1
        db.close()
