"""Spike S1: Live DigiKey API v4 probe (strictly bounded to <= 12 HTTP requests).

Reads credentials from dev-pass at runtime via subprocess (`pass show`).
Never logs, prints, or persists client IDs, client secrets, bearer tokens,
Authorization headers, account/customer IDs, emails, or cookies.

Run:
    uv run --python 3.12 --with httpx python spikes/s1_digikey/probe.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

BASE_URL = "https://api.digikey.com"
MAX_REQUESTS = 12

ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = ROOT / "tests" / "fixtures" / "spikes" / "digikey"

PASS_STORE_DIR = Path.home() / ".local" / "share" / "dev-pass"
CLIENT_ID_PATH = "projects/electronics-part-finder/digikey/client-id"
CLIENT_SECRET_PATH = "projects/electronics-part-finder/digikey/client-secret"

# Only retain non-identifying operational / rate-limit / caching headers.
ALLOWED_HEADER_PREFIXES = (
    "x-ratelimit-",
    "x-burstlimit-",
    "x-rate-limit-",
    "ratelimit-",
    "retry-",
    "x-quota-",
    "x-digikey-locale-",
    "x-digikey-api-",
    "cf-cache-",
    "x-cache",
)
ALLOWED_HEADER_EXACT = frozenset(
    {
        "content-type",
        "content-length",
        "cache-control",
        "vary",
        "pragma",
        "expires",
        "age",
        "etag",
        "server",
        "x-envoy-upstream-service-time",
        "x-response-time",
        "date",
    }
)

# Any header name matching these is also captured (unless secret-bearing).
INTERESTING_HEADER_RE = re.compile(
    r"(limit|quota|burst|retry|throttle|rate|remaining|reset)",
    re.IGNORECASE,
)
FORBIDDEN_HEADER_RE = re.compile(
    r"(auth|cookie|token|secret|key|account|customer|session|email|bearer)",
    re.IGNORECASE,
)

SENSITIVE_KEY_RE = re.compile(
    r"^(access_token|refresh_token|id_token|client_id|client_secret|authorization|"
    r"account_id|accountid|customer_id|customerid|email|user_id|userid|cookie|"
    r"set-cookie|mypricing|my_pricing|token|password|secret)$",
    re.IGNORECASE,
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b")
BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")


def read_dev_pass(entry_path: str) -> str:
    env = dict(os.environ)
    env["PASSWORD_STORE_DIR"] = str(PASS_STORE_DIR)
    proc = subprocess.run(
        ["pass", "show", entry_path],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = proc.stdout.splitlines()
    if not lines:
        raise RuntimeError(f"Empty dev-pass entry: {entry_path}")
    val = lines[0].strip()
    if not val:
        raise RuntimeError(f"Blank first line in dev-pass entry: {entry_path}")
    return val


def sanitize_headers(headers: httpx.Headers) -> dict[str, Any]:
    kept: dict[str, str] = {}
    other_header_names: list[str] = []
    for k, v in headers.items():
        kl = k.lower()
        if FORBIDDEN_HEADER_RE.search(kl):
            other_header_names.append(f"{kl} [redacted-name-category]")
            continue
        if (
            kl in ALLOWED_HEADER_EXACT
            or kl.startswith(ALLOWED_HEADER_PREFIXES)
            or INTERESTING_HEADER_RE.search(kl)
        ):
            kept[k] = sanitize_string(v, secrets=())
        else:
            other_header_names.append(kl)
    return {
        "captured": dict(sorted(kept.items(), key=lambda kv: kv[0].lower())),
        "other_header_names": sorted(set(other_header_names)),
    }


def sanitize_string(text: str, secrets: tuple[str, ...]) -> str:
    out = text
    for sec in secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDACTED_SECRET]")
    out = BEARER_RE.sub("Bearer [REDACTED_TOKEN]", out)
    out = JWT_RE.sub("[REDACTED_JWT]", out)
    out = EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    out = UUID_RE.sub("[REDACTED_UUID]", out)
    return out


def sanitize_obj(obj: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if SENSITIVE_KEY_RE.match(str(k)):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = sanitize_obj(v, secrets)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_obj(item, secrets) for item in obj]
    if isinstance(obj, str):
        return sanitize_string(obj, secrets)
    return obj


def write_json(path: Path, data: Any) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.write_text(raw, encoding="utf-8")
    return len(raw.encode("utf-8"))


class BudgetedClient:
    def __init__(self, max_requests: int = MAX_REQUESTS) -> None:
        self.max_requests = max_requests
        self.count = 0
        self.client = httpx.Client(base_url=BASE_URL, timeout=30.0)
        self.log: list[dict[str, Any]] = []

    def close(self) -> None:
        self.client.close()

    def request(
        self,
        label: str,
        method: str,
        path: str,
        *,
        secrets: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        if self.count >= self.max_requests:
            raise RuntimeError(f"Request budget exhausted ({self.max_requests})")
        self.count += 1
        t0 = time.perf_counter()
        resp = self.client.request(method, path, **kwargs)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        hdrs = sanitize_headers(resp.headers)
        entry = {
            "seq": self.count,
            "label": label,
            "method": method,
            "path": path,
            "status_code": resp.status_code,
            "elapsed_ms": elapsed_ms,
            "response_bytes": len(resp.content),
            "headers": hdrs,
        }
        self.log.append(entry)
        print(
            f"[{self.count:02d}/{self.max_requests}] {method} {path} -> "
            f"{resp.status_code} ({elapsed_ms} ms, {len(resp.content)} B)"
        )
        return resp


def count_categories(nodes: list[dict[str, Any]]) -> tuple[int, int]:
    total = 0
    leaves = 0
    for n in nodes:
        total += 1
        children = n.get("Children") or []
        if not children:
            leaves += 1
        else:
            sub_t, sub_l = count_categories(children)
            total += sub_t
            leaves += sub_l
    return total, leaves


def find_category_matches(
    nodes: list[dict[str, Any]],
    patterns: dict[str, re.Pattern[str]],
    ancestors: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    anc = ancestors or []
    hits: dict[str, list[dict[str, Any]]] = {k: [] for k in patterns}
    for n in nodes:
        name = str(n.get("Name") or "")
        path_names = [str(a.get("Name") or "") for a in anc] + [name]
        entry = {
            "CategoryId": n.get("CategoryId"),
            "ParentId": n.get("ParentId"),
            "Name": name,
            "Path": " > ".join(path_names),
            "ProductCount": n.get("ProductCount"),
            "NewProductCount": n.get("NewProductCount"),
            "ChildCount": len(n.get("Children") or []),
            "SampleChildren": [
                {
                    "CategoryId": c.get("CategoryId"),
                    "Name": c.get("Name"),
                    "ProductCount": c.get("ProductCount"),
                }
                for c in (n.get("Children") or [])[:12]
            ],
        }
        for key, pat in patterns.items():
            if pat.search(name):
                hits[key].append(entry)
        children = n.get("Children") or []
        if children:
            sub = find_category_matches(children, patterns, anc + [n])
            for key, items in sub.items():
                hits[key].extend(items)
    return hits


def trim_product(prod: dict[str, Any]) -> dict[str, Any]:
    """Keep all structurally meaningful fields of a DigiKey v4 product."""
    keep_keys = (
        "Description",
        "Manufacturer",
        "ManufacturerProductNumber",
        "UnitPrice",
        "ProductUrl",
        "DatasheetUrl",
        "PhotoUrl",
        "ProductVariations",
        "QuantityAvailable",
        "ProductStatus",
        "BackOrderNotAllowed",
        "NormallyStocking",
        "Discontinued",
        "EndOfLife",
        "Ncnr",
        "PrimaryVideoUrl",
        "Parameters",
        "BaseProductNumber",
        "Category",
        "DateLastBuyChance",
        "ManufacturerLeadWeeks",
        "ManufacturerPublicQuantity",
        "Series",
        "ShippingInfo",
        "Classifications",
        "OtherNames",
    )
    trimmed: dict[str, Any] = {}
    for k in keep_keys:
        if k in prod:
            trimmed[k] = prod[k]
    # Note any unexpected keys we didn't copy so schema discovery stays lossless.
    extra = sorted(set(prod.keys()) - set(keep_keys))
    if extra:
        trimmed["_omitted_keys"] = extra
    return trimmed


def trim_filter_options(filter_opts: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(filter_opts, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in filter_opts.items():
        if k == "ParametricFilters" and isinstance(v, list):
            pf_summary = []
            for pf in v:
                if not isinstance(pf, dict):
                    continue
                vals = pf.get("FilterValues") or []
                pf_summary.append(
                    {
                        "Category": pf.get("Category"),
                        "ParameterId": pf.get("ParameterId"),
                        "ParameterName": pf.get("ParameterName"),
                        "ParameterType": pf.get("ParameterType"),
                        "ValueCount": len(vals),
                        "SampleValues": vals[:8],
                    }
                )
            out["ParametricFiltersCount"] = len(v)
            out["ParametricFilters"] = pf_summary
        elif isinstance(v, list):
            out[k] = {
                "count": len(v),
                "sample": v[:8],
            }
        else:
            out[k] = v
    return out


def trim_keyword_response(
    data: dict[str, Any], max_products: int = 3
) -> dict[str, Any]:
    products = data.get("Products") or []
    exact = data.get("ExactMatches") or []
    return {
        "top_level_keys": sorted(data.keys()),
        "ProductsCount": data.get("ProductsCount"),
        "ExactMatchesCount": len(exact),
        "ProductsReturnedInResponse": len(products),
        "SearchLocaleUsed": data.get("SearchLocaleUsed"),
        "AppliedParametricFiltersDto": data.get("AppliedParametricFiltersDto"),
        "FilterOptions": trim_filter_options(data.get("FilterOptions")),
        "ExactMatchesSample": [trim_product(p) for p in exact[:1]],
        "ProductsSample": [trim_product(p) for p in products[:max_products]],
    }


def extract_mlcc_param_filters(
    data: dict[str, Any],
) -> tuple[int | None, list[dict[str, Any]]]:
    """Find Capacitance (~10 uF) and Package/Case (~0402) parameter filter IDs live."""
    fo = data.get("FilterOptions") or {}
    pfs = fo.get("ParametricFilters") or []
    cat_id: int | None = None
    # Try to find a Ceramic Capacitors category id from returned products or filters
    products = data.get("Products") or []
    if products:
        cat = products[0].get("Category") or {}
        if cat.get("ChildCategories"):
            cat_id = cat["ChildCategories"][0].get("CategoryId")
        elif cat.get("CategoryId"):
            cat_id = cat.get("CategoryId")

    chosen: list[dict[str, Any]] = []
    for pf in pfs:
        pname = str(pf.get("ParameterName") or "")
        pid = pf.get("ParameterId")
        vals = pf.get("FilterValues") or []
        if re.fullmatch(r"Capacitance", pname, re.IGNORECASE):
            match_ids = [
                str(v.get("ValueId"))
                for v in vals
                if re.search(
                    r"\b10\s*[µuμ]F\b",
                    str(v.get("ValueName") or v.get("ValueFilter") or ""),
                    re.IGNORECASE,
                )
                and v.get("ValueId") is not None
            ]
            if match_ids and pid is not None:
                chosen.append(
                    {
                        "ParameterId": pid,
                        "ParameterName": pname,
                        "FilterValues": [{"Id": match_ids[0]}],
                        "_matched_text": next(
                            v.get("ValueName") or v.get("ValueFilter")
                            for v in vals
                            if str(v.get("ValueId")) == match_ids[0]
                        ),
                    }
                )
        elif re.search(r"Package\s*/\s*Case", pname, re.IGNORECASE):
            match_ids = [
                str(v.get("ValueId"))
                for v in vals
                if "0402" in str(v.get("ValueName") or v.get("ValueFilter") or "")
                and v.get("ValueId") is not None
            ]
            if match_ids and pid is not None:
                chosen.append(
                    {
                        "ParameterId": pid,
                        "ParameterName": pname,
                        "FilterValues": [{"Id": match_ids[0]}],
                        "_matched_text": next(
                            v.get("ValueName") or v.get("ValueFilter")
                            for v in vals
                            if str(v.get("ValueId")) == match_ids[0]
                        ),
                    }
                )
    return cat_id, chosen


def find_category_id_from_hits(
    hits: list[dict[str, Any]], preferred_re: re.Pattern[str]
) -> int | None:
    for h in hits:
        if preferred_re.fullmatch(h["Name"].strip()):
            return int(h["CategoryId"])
    for h in hits:
        if preferred_re.search(h["Name"]):
            return int(h["CategoryId"])
    return None


def main() -> int:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    client_id = read_dev_pass(CLIENT_ID_PATH)
    client_secret = read_dev_pass(CLIENT_SECRET_PATH)
    secrets: tuple[str, ...] = (client_id, client_secret)

    bc = BudgetedClient(max_requests=MAX_REQUESTS)
    summary: dict[str, Any] = {
        "base_url": BASE_URL,
        "max_requests": MAX_REQUESTS,
        "auth": {},
        "requests": [],
        "findings": {},
    }

    try:
        # 1. 2-legged OAuth2 client_credentials token request
        resp = bc.request(
            "oauth2_token",
            "POST",
            "/v1/oauth2/token",
            secrets=secrets,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        token_json = resp.json() if "json" in resp.headers.get("content-type", "") else {}
        access_token = token_json.get("access_token")
        if access_token:
            secrets = (client_id, client_secret, str(access_token))

        summary["auth"] = {
            "status_code": resp.status_code,
            "response_keys": sorted(token_json.keys()),
            "token_type": token_json.get("token_type"),
            "expires_in": token_json.get("expires_in"),
            "scope": token_json.get("scope"),
            "has_access_token": bool(access_token),
            "has_refresh_token": "refresh_token" in token_json,
        }
        write_json(
            FIXTURES_DIR / "01_oauth2_token_meta.json",
            sanitize_obj(
                {
                    "status_code": resp.status_code,
                    "headers": sanitize_headers(resp.headers),
                    "body": token_json,
                },
                secrets,
            ),
        )
        if resp.status_code != 200 or not access_token:
            print(f"Auth failed with HTTP {resp.status_code}; aborting without retries.")
            summary["requests"] = bc.log
            summary["total_requests_used"] = bc.count
            write_json(FIXTURES_DIR / "probe_summary.json", sanitize_obj(summary, secrets))
            return 1

        api_headers = {
            "Authorization": f"Bearer {access_token}",
            "X-DIGIKEY-Client-Id": client_id,
            "X-DIGIKEY-Locale-Site": "US",
            "X-DIGIKEY-Locale-Language": "en",
            "X-DIGIKEY-Locale-Currency": "USD",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        # 2. GET /products/v4/search/categories
        cat_resp = bc.request(
            "categories",
            "GET",
            "/products/v4/search/categories",
            secrets=secrets,
            headers=api_headers,
        )
        mlcc_cat_id: int | None = None
        mosfet_cat_id: int | None = None
        buck_cat_id: int | None = None

        if cat_resp.status_code == 200:
            cat_data = cat_resp.json()
            roots = cat_data.get("Categories") or []
            total_nodes, leaf_nodes = count_categories(roots)
            patterns = {
                "mlcc": re.compile(r"ceramic\s+capacitors|^capacitors$", re.IGNORECASE),
                "mosfet": re.compile(r"single\s+fets|mosfets|transistors\s*-\s*fets", re.IGNORECASE),
                "pmic_voltage_reg": re.compile(
                    r"dc\s*dc\s+switching\s+regulators|voltage\s+regulators|power\s+management\s*\(pmic\)",
                    re.IGNORECASE,
                ),
            }
            matches = find_category_matches(roots, patterns)
            mlcc_cat_id = find_category_id_from_hits(
                matches["mlcc"], re.compile(r"Ceramic Capacitors", re.IGNORECASE)
            )
            mosfet_cat_id = find_category_id_from_hits(
                matches["mosfet"], re.compile(r"Single FETs,\s*MOSFETs|MOSFETs", re.IGNORECASE)
            )
            buck_cat_id = find_category_id_from_hits(
                matches["pmic_voltage_reg"],
                re.compile(r"Voltage Regulators\s*-\s*DC DC Switching Regulators", re.IGNORECASE),
            )
            cat_fixture = {
                "top_level_keys": sorted(cat_data.keys()),
                "ProductCount": cat_data.get("ProductCount"),
                "SearchLocaleUsed": cat_data.get("SearchLocaleUsed"),
                "root_category_count": len(roots),
                "total_category_nodes": total_nodes,
                "leaf_category_nodes": leaf_nodes,
                "selected_ids": {
                    "ceramic_capacitors": mlcc_cat_id,
                    "single_fets_mosfets": mosfet_cat_id,
                    "dc_dc_switching_regulators": buck_cat_id,
                },
                "root_categories": [
                    {
                        "CategoryId": r.get("CategoryId"),
                        "Name": r.get("Name"),
                        "ProductCount": r.get("ProductCount"),
                        "ChildCount": len(r.get("Children") or []),
                    }
                    for r in roots
                ],
                "matched_subtrees": matches,
            }
            write_json(
                FIXTURES_DIR / "02_categories_summary.json",
                sanitize_obj(cat_fixture, secrets),
            )
            summary["findings"]["category_ids"] = cat_fixture["selected_ids"]
            summary["findings"]["category_tree_stats"] = {
                "root_count": len(roots),
                "total_nodes": total_nodes,
                "leaf_nodes": leaf_nodes,
                "product_count": cat_data.get("ProductCount"),
            }
        else:
            write_json(
                FIXTURES_DIR / "02_categories_error.json",
                sanitize_obj(
                    {"status_code": cat_resp.status_code, "body": cat_resp.text[:2000]},
                    secrets,
                ),
            )

        # 3. Keyword search: 0402 10 uF MLCC
        mlcc_payload: dict[str, Any] = {
            "Keywords": "10uF 0402 ceramic capacitor",
            "Limit": 10,
            "Offset": 0,
            "FilterOptionsRequest": {
                "MarketPlaceFilter": "ExcludeMarketPlace",
                "MinimumQuantityAvailable": 1,
            },
        }
        if mlcc_cat_id is not None:
            mlcc_payload["FilterOptionsRequest"]["CategoryFilter"] = [
                {"Id": str(mlcc_cat_id)}
            ]
        mlcc_resp = bc.request(
            "keyword_mlcc",
            "POST",
            "/products/v4/search/keyword",
            secrets=secrets,
            headers=api_headers,
            json=mlcc_payload,
        )
        mlcc_dkpn: str | None = None
        mlcc_param_filters: list[dict[str, Any]] = []
        mlcc_param_cat: int | None = mlcc_cat_id
        if mlcc_resp.status_code == 200:
            mlcc_data = mlcc_resp.json()
            trimmed_mlcc = trim_keyword_response(mlcc_data, max_products=3)
            trimmed_mlcc["request_payload"] = mlcc_payload
            write_json(
                FIXTURES_DIR / "03_keyword_mlcc_0402_10uf.json",
                sanitize_obj(trimmed_mlcc, secrets),
            )
            prods = mlcc_data.get("Products") or []
            if prods:
                # Prefer a product with >= 2 ProductVariations (CT/TR/DKR)
                chosen_prod = max(
                    prods, key=lambda p: len(p.get("ProductVariations") or [])
                )
                vars_ = chosen_prod.get("ProductVariations") or []
                if vars_:
                    mlcc_dkpn = vars_[0].get("DigiKeyProductNumber")
            extracted_cat, mlcc_param_filters = extract_mlcc_param_filters(mlcc_data)
            if mlcc_param_cat is None:
                mlcc_param_cat = extracted_cat
        else:
            write_json(
                FIXTURES_DIR / "03_keyword_mlcc_error.json",
                sanitize_obj(
                    {
                        "status_code": mlcc_resp.status_code,
                        "request_payload": mlcc_payload,
                        "body": mlcc_resp.text[:2000],
                    },
                    secrets,
                ),
            )

        # 4. Keyword search with ParameterFilterRequest (using live IDs from #3!)
        if mlcc_param_cat is not None and mlcc_param_filters:
            pf_req_filters = [
                {
                    "ParameterId": f["ParameterId"],
                    "FilterValues": f["FilterValues"],
                }
                for f in mlcc_param_filters
            ]
            mlcc_pf_payload: dict[str, Any] = {
                "Keywords": "",
                "Limit": 5,
                "Offset": 0,
                "FilterOptionsRequest": {
                    "MarketPlaceFilter": "ExcludeMarketPlace",
                    "MinimumQuantityAvailable": 1,
                    "ParameterFilterRequest": {
                        "CategoryFilter": {"Id": str(mlcc_param_cat)},
                        "ParameterFilters": pf_req_filters,
                    },
                },
            }
            pf_resp = bc.request(
                "keyword_mlcc_param_filter",
                "POST",
                "/products/v4/search/keyword",
                secrets=secrets,
                headers=api_headers,
                json=mlcc_pf_payload,
            )
            if pf_resp.status_code == 200:
                pf_data = pf_resp.json()
                trimmed_pf = trim_keyword_response(pf_data, max_products=2)
                trimmed_pf["request_payload"] = mlcc_pf_payload
                trimmed_pf["resolved_filter_labels"] = [
                    {
                        "ParameterId": f["ParameterId"],
                        "ParameterName": f["ParameterName"],
                        "ValueId": f["FilterValues"][0]["Id"],
                        "Label": f["_matched_text"],
                    }
                    for f in mlcc_param_filters
                ]
                write_json(
                    FIXTURES_DIR / "04_keyword_mlcc_param_filter.json",
                    sanitize_obj(trimmed_pf, secrets),
                )
            else:
                write_json(
                    FIXTURES_DIR / "04_keyword_mlcc_param_filter_error.json",
                    sanitize_obj(
                        {
                            "status_code": pf_resp.status_code,
                            "request_payload": mlcc_pf_payload,
                            "body": pf_resp.text[:2000],
                        },
                        secrets,
                    ),
                )

        # 5. Keyword search: Logic-level N-channel MOSFET
        mosfet_payload: dict[str, Any] = {
            "Keywords": "logic level N-channel MOSFET",
            "Limit": 10,
            "Offset": 0,
            "FilterOptionsRequest": {
                "MarketPlaceFilter": "ExcludeMarketPlace",
                "MinimumQuantityAvailable": 1,
            },
        }
        if mosfet_cat_id is not None:
            mosfet_payload["FilterOptionsRequest"]["CategoryFilter"] = [
                {"Id": str(mosfet_cat_id)}
            ]
        mosfet_resp = bc.request(
            "keyword_mosfet",
            "POST",
            "/products/v4/search/keyword",
            secrets=secrets,
            headers=api_headers,
            json=mosfet_payload,
        )
        if mosfet_resp.status_code == 200:
            mosfet_data = mosfet_resp.json()
            trimmed_mos = trim_keyword_response(mosfet_data, max_products=4)
            trimmed_mos["request_payload"] = mosfet_payload
            write_json(
                FIXTURES_DIR / "05_keyword_mosfet_logic_nch.json",
                sanitize_obj(trimmed_mos, secrets),
            )
        else:
            write_json(
                FIXTURES_DIR / "05_keyword_mosfet_error.json",
                sanitize_obj(
                    {
                        "status_code": mosfet_resp.status_code,
                        "request_payload": mosfet_payload,
                        "body": mosfet_resp.text[:2000],
                    },
                    secrets,
                ),
            )

        # 6. Keyword search: TI buck regulator TPS62840
        buck_payload: dict[str, Any] = {
            "Keywords": "TPS62840",
            "Limit": 10,
            "Offset": 0,
            "FilterOptionsRequest": {
                "MarketPlaceFilter": "NoFilter",
            },
        }
        buck_resp = bc.request(
            "keyword_tps62840",
            "POST",
            "/products/v4/search/keyword",
            secrets=secrets,
            headers=api_headers,
            json=buck_payload,
        )
        tps_dkpn: str | None = None
        tps_mpn: str | None = None
        if buck_resp.status_code == 200:
            buck_data = buck_resp.json()
            trimmed_buck = trim_keyword_response(buck_data, max_products=3)
            trimmed_buck["request_payload"] = buck_payload
            write_json(
                FIXTURES_DIR / "06_keyword_tps62840.json",
                sanitize_obj(trimmed_buck, secrets),
            )
            prods = buck_data.get("Products") or buck_data.get("ExactMatches") or []
            if prods:
                chosen = max(prods, key=lambda p: len(p.get("ProductVariations") or []))
                tps_mpn = chosen.get("ManufacturerProductNumber")
                vars_ = chosen.get("ProductVariations") or []
                if vars_:
                    tps_dkpn = vars_[0].get("DigiKeyProductNumber")
        else:
            write_json(
                FIXTURES_DIR / "06_keyword_tps62840_error.json",
                sanitize_obj(
                    {
                        "status_code": buck_resp.status_code,
                        "request_payload": buck_payload,
                        "body": buck_resp.text[:2000],
                    },
                    secrets,
                ),
            )

        # 7. ProductDetails for TPS62840 (by DKPN)
        target_tps_id = tps_dkpn or "TPS62840YBGR"
        pd_resp = bc.request(
            "productdetails_tps62840",
            "GET",
            f"/products/v4/search/{quote(target_tps_id, safe='')}/productdetails",
            secrets=secrets,
            headers=api_headers,
        )
        if pd_resp.status_code == 200:
            pd_data = pd_resp.json()
            if isinstance(pd_data.get("Product"), dict):
                pd_fixture = {
                    "top_level_keys": sorted(pd_data.keys()),
                    "SearchLocaleUsed": pd_data.get("SearchLocaleUsed"),
                    "Product": trim_product(pd_data["Product"]),
                }
            else:
                pd_fixture = pd_data
            write_json(
                FIXTURES_DIR / "07_productdetails_tps62840.json",
                sanitize_obj(pd_fixture, secrets),
            )
        else:
            write_json(
                FIXTURES_DIR / "07_productdetails_tps62840_error.json",
                sanitize_obj(
                    {"status_code": pd_resp.status_code, "body": pd_resp.text[:2000]},
                    secrets,
                ),
            )

        # 8. Substitutions by DKPN
        if tps_dkpn:
            sub_dk_resp = bc.request(
                "substitutions_tps62840_dkpn",
                "GET",
                f"/products/v4/search/{quote(tps_dkpn, safe='')}/substitutions",
                secrets=secrets,
                headers=api_headers,
            )
            if sub_dk_resp.status_code == 200:
                sd = sub_dk_resp.json()
                subs = sd.get("ProductSubstitutes") or []
                sub_fixture = {
                    "queried_identifier_type": "DKPN",
                    "queried_identifier": tps_dkpn,
                    "top_level_keys": sorted(sd.keys()),
                    "ProductSubstitutesCount": sd.get("ProductSubstitutesCount"),
                    "SearchLocaleUsed": sd.get("SearchLocaleUsed"),
                    "ProductSubstitutesSample": subs[:5],
                }
                write_json(
                    FIXTURES_DIR / "08_substitutions_tps62840_dkpn.json",
                    sanitize_obj(sub_fixture, secrets),
                )
            else:
                write_json(
                    FIXTURES_DIR / "08_substitutions_tps62840_dkpn_error.json",
                    sanitize_obj(
                        {
                            "queried_identifier_type": "DKPN",
                            "queried_identifier": tps_dkpn,
                            "status_code": sub_dk_resp.status_code,
                            "body": sub_dk_resp.text[:2000],
                        },
                        secrets,
                    ),
                )

        # 9. Substitutions by exact MPN (compare DKPN vs MPN behavior)
        if tps_mpn:
            sub_mpn_resp = bc.request(
                "substitutions_tps62840_mpn",
                "GET",
                f"/products/v4/search/{quote(tps_mpn, safe='')}/substitutions",
                secrets=secrets,
                headers=api_headers,
            )
            if sub_mpn_resp.status_code == 200:
                sm = sub_mpn_resp.json()
                subs = sm.get("ProductSubstitutes") or []
                sub_fixture = {
                    "queried_identifier_type": "MPN",
                    "queried_identifier": tps_mpn,
                    "top_level_keys": sorted(sm.keys()),
                    "ProductSubstitutesCount": sm.get("ProductSubstitutesCount"),
                    "SearchLocaleUsed": sm.get("SearchLocaleUsed"),
                    "ProductSubstitutesSample": subs[:5],
                }
                write_json(
                    FIXTURES_DIR / "09_substitutions_tps62840_mpn.json",
                    sanitize_obj(sub_fixture, secrets),
                )
            else:
                write_json(
                    FIXTURES_DIR / "09_substitutions_tps62840_mpn_error.json",
                    sanitize_obj(
                        {
                            "queried_identifier_type": "MPN",
                            "queried_identifier": tps_mpn,
                            "status_code": sub_mpn_resp.status_code,
                            "body": sub_mpn_resp.text[:2000],
                        },
                        secrets,
                    ),
                )

        # 10. ProductDetails for an MLCC (compare ProductVariations/DigiReelFee/Parameters)
        if mlcc_dkpn:
            mlcc_pd_resp = bc.request(
                "productdetails_mlcc",
                "GET",
                f"/products/v4/search/{quote(mlcc_dkpn, safe='')}/productdetails",
                secrets=secrets,
                headers=api_headers,
            )
            if mlcc_pd_resp.status_code == 200:
                mpd = mlcc_pd_resp.json()
                if isinstance(mpd.get("Product"), dict):
                    mpd_fixture = {
                        "top_level_keys": sorted(mpd.keys()),
                        "SearchLocaleUsed": mpd.get("SearchLocaleUsed"),
                        "Product": trim_product(mpd["Product"]),
                    }
                else:
                    mpd_fixture = mpd
                write_json(
                    FIXTURES_DIR / "10_productdetails_mlcc.json",
                    sanitize_obj(mpd_fixture, secrets),
                )
            else:
                write_json(
                    FIXTURES_DIR / "10_productdetails_mlcc_error.json",
                    sanitize_obj(
                        {
                            "status_code": mlcc_pd_resp.status_code,
                            "body": mlcc_pd_resp.text[:2000],
                        },
                        secrets,
                    ),
                )

        # 11. Substitutions by base/ambiguous MPN ("TPS62840")
        sub_base_resp = bc.request(
            "substitutions_tps62840_base",
            "GET",
            "/products/v4/search/TPS62840/substitutions",
            secrets=secrets,
            headers=api_headers,
        )
        if sub_base_resp.status_code == 200:
            sb = sub_base_resp.json()
            subs = sb.get("ProductSubstitutes") or []
            sub_fixture = {
                "queried_identifier_type": "BASE_MPN",
                "queried_identifier": "TPS62840",
                "top_level_keys": sorted(sb.keys()),
                "ProductSubstitutesCount": sb.get("ProductSubstitutesCount"),
                "SearchLocaleUsed": sb.get("SearchLocaleUsed"),
                "ProductSubstitutesSample": subs[:5],
            }
            write_json(
                FIXTURES_DIR / "11_substitutions_tps62840_base.json",
                sanitize_obj(sub_fixture, secrets),
            )
        else:
            write_json(
                FIXTURES_DIR / "11_substitutions_tps62840_base_error.json",
                sanitize_obj(
                    {
                        "queried_identifier_type": "BASE_MPN",
                        "queried_identifier": "TPS62840",
                        "status_code": sub_base_resp.status_code,
                        "body": sub_base_resp.text[:2000],
                    },
                    secrets,
                ),
            )

        summary["requests"] = bc.log
        summary["total_requests_used"] = bc.count
        write_json(FIXTURES_DIR / "probe_summary.json", sanitize_obj(summary, secrets))
        print(f"Done. Total HTTP requests used: {bc.count}/{MAX_REQUESTS}")
        return 0
    finally:
        bc.close()


if __name__ == "__main__":
    sys.exit(main())
