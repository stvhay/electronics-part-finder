"""Offline fixture-replay tests for DigiKeyAdapter (Spike S1 fixtures + FU-001 hardening)."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import orjson
import pytest

from epf.core.db import Database
from epf.core.models import (
    PackagingType,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.sourcing.base import (
    MissingCredentialsError,
    ParameterFilter,
    PartNotFoundError,
    ProviderAdapter,
    SearchRequest,
)
from epf.sourcing.digikey import (
    DigiKeyAdapter,
    derive_base_electrical_key,
)
from epf.sourcing.quota import RateLimitBudgeter

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "spikes" / "digikey"


def _load_fixture(name: str) -> dict[str, Any]:
    return dict(orjson.loads((FIXTURE_DIR / name).read_bytes()))


def _make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "kb.sqlite")
    db.migrate()
    return db


def _build_categories_api_payload() -> dict[str, Any]:
    """Build a realistic DigiKey /categories payload from 02_categories_summary.json."""
    summary = _load_fixture("02_categories_summary.json")
    return {
        "ProductCount": summary["ProductCount"],  # Misleading 50 (root count)
        "SearchLocaleUsed": summary["SearchLocaleUsed"],
        "Categories": [
            {
                "CategoryId": 3,
                "Name": "Capacitors",
                "ProductCount": 1453938,
                "Children": [
                    {
                        "CategoryId": 60,
                        "Name": "Ceramic Capacitors",
                        "ProductCount": 958757,
                        "Children": [],
                    }
                ],
            },
            {
                "CategoryId": 19,
                "Name": "Discrete Semiconductor Products",
                "ProductCount": 261356,
                "Children": [
                    {
                        "CategoryId": 2045,
                        "Name": "Transistors",
                        "ProductCount": 100000,
                        "Children": [
                            {
                                "CategoryId": 2088,
                                "Name": "FETs, MOSFETs",
                                "ProductCount": 58107,
                                "Children": [
                                    {
                                        "CategoryId": 278,
                                        "Name": "Single FETs, MOSFETs",
                                        "ProductCount": 48109,
                                        "Children": [],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "CategoryId": 32,
                "Name": "Integrated Circuits (ICs)",
                "ProductCount": 641996,
                "Children": [
                    {
                        "CategoryId": 2025,
                        "Name": "Power Management (PMIC)",
                        "ProductCount": 228712,
                        "Children": [
                            {
                                "CategoryId": 739,
                                "Name": "Voltage Regulators - DC DC Switching Regulators",
                                "ProductCount": 37229,
                                "Children": [],
                            }
                        ],
                    }
                ],
            },
        ],
    }


def test_digikey_implements_provider_adapter_protocol(tmp_path: Path) -> None:
    with _make_db(tmp_path) as db, DigiKeyAdapter(db, client_id="id", client_secret="sec") as dk:
        assert isinstance(dk, ProviderAdapter)
        assert dk.provider_name == "digikey"


def test_missing_credentials_raises_without_network(tmp_path: Path) -> None:
    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(db, environ={}) as dk,
        pytest.raises(MissingCredentialsError),
    ):
        dk.get_part("TPS62840YBGR")


def test_oauth2_caching_proactive_refresh_and_0600_file_not_in_sqlite(tmp_path: Path) -> None:
    token_calls = 0
    current = [datetime(2026, 12, 21, 1, 0, 0, tzinfo=UTC)]
    tok_meta = _load_fixture("01_oauth2_token_meta.json")
    pd_fixture = _load_fixture("07_productdetails_tps62840.json")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == "/v1/oauth2/token":
            token_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"SYNTHETIC_ACCESS_TOKEN_{token_calls}",
                    "expires_in": tok_meta["body"]["expires_in"],  # 599s observed
                    "token_type": "Bearer",
                },
            )
        assert request.headers["X-DIGIKEY-Client-Id"] == "SYNTHETIC_CLIENT_ID"
        assert request.headers["X-DIGIKEY-Locale-Site"] == "US"
        assert request.headers["X-DIGIKEY-Locale-Language"] == "en"
        assert request.headers["X-DIGIKEY-Locale-Currency"] == "USD"
        assert request.headers["X-DIGIKEY-Account-Id"] == "ACCT-99"
        return httpx.Response(
            200,
            json={
                "AccountIdUsed": 987654,
                "CustomerIdUsed": 123456,
                "Product": pd_fixture["Product"],
                "SearchLocaleUsed": pd_fixture["SearchLocaleUsed"],
            },
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "995"},
        )

    token_file = tmp_path / ".digikey_token.json"
    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="SYNTHETIC_CLIENT_ID",
            client_secret="SYNTHETIC_CLIENT_SECRET",
            account_id="ACCT-99",
            token_cache_path=token_file,
            transport=httpx.MockTransport(handler),
            clock=lambda: current[0],
        ) as dk,
    ):
        res1 = dk.get_part("296-TPS62840YBGRTR-ND", raw=True)
        assert token_calls == 1
        assert res1.part.mpn_norm == "TPS62840YBGR"

        # Token cached on disk with strict 0600 permissions.
        assert token_file.is_file()
        mode = stat.S_IMODE(token_file.stat().st_mode)
        assert mode == 0o600

        # FU-001: AccountIdUsed, CustomerIdUsed, and MyPricing stripped even in raw_payload!
        assert res1.raw_payload is not None
        assert "AccountIdUsed" not in res1.raw_payload
        assert "CustomerIdUsed" not in res1.raw_payload
        for var in res1.raw_payload["Product"]["ProductVariations"]:
            assert "MyPricing" not in var

        # Verify token and secrets NEVER appear anywhere in kb.sqlite!
        db_bytes = (tmp_path / "kb.sqlite").read_bytes()
        assert b"SYNTHETIC_ACCESS_TOKEN" not in db_bytes
        assert b"SYNTHETIC_CLIENT_SECRET" not in db_bytes
        assert b"AccountIdUsed" not in db_bytes
        assert b"CustomerIdUsed" not in db_bytes

        # Second call within TTL reuses cached token (still 1 token call).
        current[0] = current[0] + timedelta(seconds=300)
        dk.get_part("296-TPS62840YBGRTR-ND")
        assert token_calls == 1

        # Advance to within 60s refresh margin (599 - 60 = 539s) -> proactive refresh!
        current[0] = current[0] + timedelta(seconds=245)
        dk.get_part("296-TPS62840YBGRTR-ND")
        assert token_calls == 2


def test_categories_tree_ignores_root_count_50_and_caches_7_days(tmp_path: Path) -> None:
    calls = 0
    cat_payload = _build_categories_api_payload()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        calls += 1
        return httpx.Response(
            200,
            json=cat_payload,
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "999"},
        )

    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk,
    ):
        nodes = dk.get_categories()
        assert calls == 1
        assert 60 in nodes and nodes[60].is_leaf is True
        assert 278 in nodes and nodes[278].is_leaf is True
        assert 739 in nodes and nodes[739].is_leaf is True
        assert nodes[60].path == "Capacitors > Ceramic Capacitors"
        assert sum(n.product_count for n in nodes.values() if n.is_leaf) > 50

        # Second call served strictly from 7-day taxonomy_cache (0 HTTP calls).
        nodes2 = dk.get_categories()
        assert calls == 1
        assert nodes2[60].name == "Ceramic Capacitors"
        assert dk.resolve_category_id("Ceramic Capacitors") == 60
        assert dk.resolve_category_id("capacitors") == 60


def test_mlcc_param_filter_unicode_mu_and_height_1500_to_1501_fallback(tmp_path: Path) -> None:
    kw_fixture = _load_fixture("04_keyword_mlcc_param_filter.json")
    captured_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        captured_body.update(orjson.loads(request.content))
        # Real DigiKey response omits ExactMatches when ParameterFilterRequest is used (S1 #12).
        return httpx.Response(
            200,
            json={
                "AppliedParametricFiltersDto": kw_fixture["AppliedParametricFiltersDto"],
                "FilterOptions": kw_fixture["FilterOptions"],
                "Products": kw_fixture["ProductsSample"],
                "ProductsCount": kw_fixture["ProductsCount"],
                "SearchLocaleUsed": kw_fixture["SearchLocaleUsed"],
            },
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "990"},
        )

    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk,
    ):
        req = SearchRequest(
            query="",
            category="capacitors",
            in_stock_only=True,
            limit=5,
            parameter_filters=[
                ParameterFilter(parameter_id=2049, filter_values=["10 µF"]),
                ParameterFilter(parameter_id=16, filter_values=["39158"]),
            ],
        )
        res = dk.search(req)

        # Literal Unicode µ (U+00B5) preserved in ParameterFilterRequest!
        pf_req = captured_body["FilterOptionsRequest"]["ParameterFilterRequest"]
        assert pf_req["CategoryFilter"] == {"Id": "60"}
        assert pf_req["ParameterFilters"][0]["FilterValues"] == [{"Id": "10 \u00b5F"}]
        assert len(res.applied_filters) == 2  # Client-side tracking despite empty DTO

        assert res.total_count == 42
        assert len(res.candidates) == 1
        cand = res.candidates[0]
        assert cand.part.mpn_norm == "GRM155R60J106ME05D"
        assert cand.part.package_code == "0402_1005M"
        assert cand.part.category == "capacitors"

        # FU-001: 1500 is "-" (ValueId "1"), so max_height_m falls back to 1501 (0.70mm)!
        assert cand.part.max_height_m == pytest.approx(0.0007)
        assert cand.part.length_m == pytest.approx(0.001)
        assert cand.part.width_m == pytest.approx(0.0005)
        assert cand.part.temp_min_c == pytest.approx(-55.0)
        assert cand.part.temp_max_c == pytest.approx(85.0)

        # Packaging normalization: TR (MOQ 10000), CT (MOQ 1), DKR (MOQ 1 + $7.00 reel_fee)
        by_pkg = {o.packaging_type: o for o in cand.offers}
        assert by_pkg[PackagingType.TR].moq == 10000
        assert by_pkg[PackagingType.TR].reel_fee is None
        assert by_pkg[PackagingType.CT].moq == 1
        assert by_pkg[PackagingType.CT].price_breaks[0].unit_price == Decimal("0.1")
        assert by_pkg[PackagingType.DKR].moq == 1
        assert by_pkg[PackagingType.DKR].reel_fee == Decimal("7.0")

        # FilterOptions parsed using ValueName and excluding ValueId "1" ("-")
        assert res.filter_options is not None
        pfs = {pf["parameter_id"]: pf for pf in res.filter_options["parametric_filters"]}
        assert pfs[2049]["values"][0]["value_name"] == "10 µF"
        assert all(v["value_id"] != "1" for v in pfs[707]["values"])


def test_mosfet_malformed_rds_on_degrades_gracefully_without_raising(tmp_path: Path) -> None:
    mosfet_fixture = _load_fixture("05_keyword_mosfet_logic_nch.json")
    products = list(mosfet_fixture["ProductsSample"])
    # Inject the exact malformed live string observed in Spike S1 §7 #2: "11mOhm @ 35A, 10"
    malformed_prod = orjson.loads(orjson.dumps(products[0]))
    malformed_prod["ManufacturerProductNumber"] = "SYNTH-MALFORMED-FET"
    for p in malformed_prod["Parameters"]:
        if p["ParameterId"] == 612:
            p["ValueId"] = "726739"
            p["ValueText"] = "11mOhm @ 35A, 10"
    products.append(malformed_prod)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        return httpx.Response(
            200,
            json={
                "AppliedParametricFiltersDto": [],
                "ExactMatches": [],
                "FilterOptions": mosfet_fixture["FilterOptions"],
                "Products": products,
                "ProductsCount": len(products),
                "SearchLocaleUsed": mosfet_fixture["SearchLocaleUsed"],
            },
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "997"},
        )

    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk,
    ):
        res = dk.search(
            SearchRequest(query="logic level N-channel MOSFET", category="mosfets_bjts")
        )
        assert len(res.candidates) == 3

        # Clean MOSFET has parsed rds_on_ohm @ {id_a: 5.0, vgs_v: 10.0}
        good = next(c for c in res.candidates if c.part.mpn_norm == "NVRGS042N04CLT1G")
        rds_claims = [c for c in good.claims if c.attr_key == "rds_on_ohm"]
        assert len(rds_claims) == 1
        assert rds_claims[0].value_json["value"] == pytest.approx(0.034)
        assert rds_claims[0].conditions_json == {"id_a": 5.0, "vgs_v": 10.0}
        assert rds_claims[0].source_tier == SourceTier.DISTRIBUTOR_API

        # Malformed MOSFET produces warning and NO bogus rds_on_ohm claim -> UNKNOWN_SPEC!
        bad = next(c for c in res.candidates if c.part.mpn_norm == "SYNTH-MALFORMED-FET")
        assert [c for c in bad.claims if c.attr_key == "rds_on_ohm"] == []
        assert any(
            "MALFORMED_PARAMETER_VALUE" in w and "11mOhm @ 35A, 10" in w for w in bad.warnings
        )

        # Dual (Ta), (Tc) current rating on NVMFS4C305NET1G-YE parses both cleanly
        dual = next(c for c in res.candidates if c.part.mpn_norm == "NVMFS4C305NET1G-YE")
        id_claims = [c for c in dual.claims if c.attr_key == "i_d_cont_a"]
        assert len(id_claims) == 2
        assert {c.conditions_json.get("temp_ref") for c in id_claims} == {"ta", "tc"}


def test_substitutions_dedup_string_price_and_404_negative_cache(tmp_path: Path) -> None:
    sub_fixture = _load_fixture("08_substitutions_tps62840_dkpn.json")
    err_fixture = _load_fixture("11_substitutions_tps62840_base_error.json")
    sub_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sub_calls
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        sub_calls += 1
        if "TPS62840/substitutions" in request.url.path:
            return httpx.Response(
                404,
                content=err_fixture["body"].encode("utf-8"),
                headers={
                    "content-type": "application/json",
                    "x-ratelimit-limit": "1000",
                    "x-ratelimit-remaining": "991",
                },
            )
        return httpx.Response(
            200,
            json={
                "ProductSubstitutes": sub_fixture["ProductSubstitutesSample"],
                "ProductSubstitutesCount": sub_fixture["ProductSubstitutesCount"],
                "SearchLocaleUsed": sub_fixture["SearchLocaleUsed"],
            },
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "994"},
        )

    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk,
    ):
        res = dk.get_substitutions("296-TPS62840YBGRTR-ND")
        assert res.total_raw_count == 3
        # 3 packaging SKUs (TR/CT/DKR) deduplicated into 1 canonical substitute!
        assert len(res.substitutes) == 1
        sub = res.substitutes[0]
        assert sub.mpn_norm == "RT5707AWSC"
        assert sub.manufacturer_norm == "richtek"
        assert sub.unit_price == Decimal("1.17")
        assert sub.quantity_available == 3402
        assert len(sub.distributor_skus) == 3
        assert (
            sub.product_url
            == "https://www.digikey.com/en/products/detail/richtek-usa-inc/RT5707AWSC/9178343"
        )

        # Ambiguous base MPN returns 404 -> helpful hint + 24h negative cache!
        with pytest.raises(PartNotFoundError) as exc1:
            dk.get_substitutions("TPS62840")
        assert "exact orderable MPN" in str(exc1.value)
        assert exc1.value.from_negative_cache is False
        calls_after_404 = sub_calls

        # Repeat call hits 24h negative cache with ZERO extra HTTP requests!
        with pytest.raises(PartNotFoundError) as exc2:
            dk.get_substitutions("TPS62840")
        assert exc2.value.from_negative_cache is True
        assert sub_calls == calls_after_404


def test_conservative_base_electrical_key_rules() -> None:
    # Murata MLCCs: packaging suffix D/J stripped, thickness E05 vs E15 preserved!
    assert derive_base_electrical_key("murata", "GRM155R60J106ME05D", "capacitors") == (
        "murata:GRM155R60J106ME05"
    )
    assert derive_base_electrical_key("murata", "GRM155R60J106ME05J", "capacitors") == (
        "murata:GRM155R60J106ME05"
    )
    assert derive_base_electrical_key("murata", "GRM155R60J106ME15D", "capacitors") == (
        "murata:GRM155R60J106ME15"
    )
    # TI reel-size suffix R/T stripped, package code YBG vs DLC preserved!
    assert derive_base_electrical_key("texas_instruments", "TPS62840YBGR") == (
        "texas_instruments:TPS62840YBG"
    )
    assert derive_base_electrical_key("texas_instruments", "TPS62840YBGT") == (
        "texas_instruments:TPS62840YBG"
    )
    assert derive_base_electrical_key("texas_instruments", "TPS62840DLCR") == (
        "texas_instruments:TPS62840DLC"
    )
    # Ambiguous/unknown manufacturer stays distinct
    assert derive_base_electrical_key("onsemi", "NVMFS4C305NET1G-YE") == (
        "onsemi:NVMFS4C305NET1G-YE"
    )


def test_digikey_preserves_higher_trust_datasheet_claim_conflict(tmp_path: Path) -> None:
    mlcc_fixture = _load_fixture("10_productdetails_mlcc.json")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        return httpx.Response(
            200,
            json={
                "Product": mlcc_fixture["Product"],
                "SearchLocaleUsed": mlcc_fixture["SearchLocaleUsed"],
            },
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "992"},
        )

    with _make_db(tmp_path) as db:
        # Pre-seed a higher-trust DATASHEET_VERIFIED max_height_m claim (0.65mm vs DigiKey 0.70mm)
        ds_claim = SpecClaim(
            scope=Scope.GLOBAL,
            subject_key="murata:GRM155R60J106ME05",
            package_code="0402_1005M",
            attr_key="max_height_m",
            value_type=ValueType.SCALAR,
            value_json={"value": 0.00065, "unit": "m"},
            source_tier=SourceTier.DATASHEET_VERIFIED,
            source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=2),
            verbatim_quote="Thickness max 0.65 mm",
            extractor_id="agent-tier2",
            verification_status=VerificationStatus.CROSS_CHECKED,
        )
        db.insert_claim(ds_claim)

        with DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk:
            dk.get_part("490-GRM155R60J106ME05DTR-ND")

        group = db.get_claim_group(
            "murata:GRM155R60J106ME05",
            "max_height_m",
            package_code="0402_1005M",
        )
        assert len(group.active_claims) == 2
        assert group.has_conflict is True
        # Higher-trust DATASHEET_VERIFIED claim remains effective first!
        assert group.effective_claim is not None
        assert group.effective_claim.source_tier == SourceTier.DATASHEET_VERIFIED
        assert group.effective_claim.value_json["value"] == pytest.approx(0.00065)


def test_get_pricing_stock_and_bulk_moq_1500(tmp_path: Path) -> None:
    pd_fixture = _load_fixture("07_productdetails_tps62840.json")
    bulk_prod = orjson.loads(orjson.dumps(pd_fixture["Product"]))
    bulk_prod["ManufacturerProductNumber"] = "NVMFS4C05NWFET1G"
    bulk_prod["ProductVariations"] = [
        {
            "DigiKeyProductNumber": "488-NVMFS4C05NWFET1G-ND",
            "PackageType": {"Id": 3, "Name": "Bulk"},
            "StandardPricing": [{"BreakQuantity": 1500, "UnitPrice": 0.42, "TotalPrice": 630.0}],
            "QuantityAvailableforPackageType": 4500,
            "MinimumOrderQuantity": 1500,
            "DigiReelFee": 0.0,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 599})
        if "MISSING-SKU" in request.url.path:
            return httpx.Response(
                404,
                json={"detail": "Not Found"},
                headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "988"},
            )
        return httpx.Response(
            200,
            json={"Product": bulk_prod, "SearchLocaleUsed": {"Currency": "USD"}},
            headers={"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "989"},
        )

    with (
        _make_db(tmp_path) as db,
        DigiKeyAdapter(
            db,
            client_id="id",
            client_secret="sec",
            transport=httpx.MockTransport(handler),
        ) as dk,
    ):
        res = dk.get_pricing_stock(["488-NVMFS4C05NWFET1G-ND", "MISSING-SKU"])
        assert res.missing_skus == ["MISSING-SKU"]
        assert len(res.offers) == 1
        assert res.offers[0].packaging_type == PackagingType.BULK
        assert res.offers[0].moq == 1500
        assert res.offers[0].price_breaks[0].unit_price == Decimal("0.42")


@pytest.mark.live
def test_digikey_live_smoke(tmp_path: Path) -> None:
    """Opt-in live DigiKey smoke test (NEVER runs during default offline pytest)."""
    if os.environ.get("EPF_RUN_LIVE_TESTS") != "1":
        pytest.skip("Set EPF_RUN_LIVE_TESTS=1 and run `pytest -m live` for live DigiKey test.")

    with _make_db(tmp_path) as db:
        budgeter = RateLimitBudgeter(db)
        with DigiKeyAdapter(db, budgeter=budgeter) as dk:
            res = dk.get_part("296-TPS62840YBGRTR-ND")
            assert res.part.mpn_norm == "TPS62840YBGR"
            assert res.quota is not None
            assert res.quota.limit_day is not None
