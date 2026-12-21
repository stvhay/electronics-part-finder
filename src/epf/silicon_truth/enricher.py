"""Tier-3 pluggable batch LLM/VLM spec enricher with NDA guard, budget caps, and quote checks."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import Field, ValidationError

from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    EpfModel,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.core.secrets import SecretResolutionError, SecretValue, resolve_secret
from epf.silicon_truth.specs import (
    SpecPutResult,
    SpecService,
    SpecVerificationError,
    infer_db_scope,
)

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_TOKENS_PER_IMAGE = 850
_SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "client_secret"}
)
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:key|api_key|apikey|token|access_token|client_secret)=)([^&#\s'\"<>]+)",
    re.IGNORECASE,
)


class NdaRemoteSendError(RuntimeError):
    """Raised when a project/NDA part would be transmitted to a non-loopback endpoint."""


class EnricherConfigError(RuntimeError):
    """Raised on invalid endpoint URL, missing credentials, or bad enricher configuration."""


class EnricherProvider(StrEnum):
    """Supported Tier-3 LLM/VLM API providers."""

    OPENROUTER = "openrouter"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    LOCAL = "local"


DEFAULT_MODELS: dict[EnricherProvider, str] = {
    EnricherProvider.OPENROUTER: "google/gemini-2.5-flash",
    EnricherProvider.GEMINI: "gemini-2.5-flash",
    EnricherProvider.ANTHROPIC: "claude-3-5-sonnet-latest",
    EnricherProvider.OPENAI: "gpt-4o-mini",
    EnricherProvider.LOCAL: "llama3.2",
}

DEFAULT_ENDPOINTS: dict[EnricherProvider, str] = {
    EnricherProvider.OPENROUTER: "https://openrouter.ai/api/v1/chat/completions",
    EnricherProvider.OPENAI: "https://api.openai.com/v1/chat/completions",
    EnricherProvider.ANTHROPIC: "https://api.anthropic.com/v1/messages",
    EnricherProvider.GEMINI: "https://generativelanguage.googleapis.com/v1beta/models",
    EnricherProvider.LOCAL: "http://127.0.0.1:11434/v1/chat/completions",
}

DEFAULT_RATES_PER_1M: dict[EnricherProvider, tuple[float, float]] = {
    EnricherProvider.OPENROUTER: (0.50, 1.50),
    EnricherProvider.GEMINI: (0.30, 1.00),
    EnricherProvider.ANTHROPIC: (3.00, 15.00),
    EnricherProvider.OPENAI: (0.15, 0.60),
    EnricherProvider.LOCAL: (0.0, 0.0),
}

DEFAULT_MAX_OUTPUT_TOKENS: int = 4096


class EnrichBudget(EpfModel):
    """Hard token and USD cost budget caps for a Tier-3 enrichment batch."""

    max_cost_usd: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)
    max_tokens: int = Field(default=100_000, ge=0)
    max_output_tokens_per_call: int = Field(default=DEFAULT_MAX_OUTPUT_TOKENS, ge=1)
    estimated_input_cost_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    estimated_output_cost_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class EnrichRequestItem(EpfModel):
    """Single part/datasheet target queued for Tier-3 enrichment."""

    target: str
    subject_key: str
    attr_keys: list[str] = Field(default_factory=list)
    doc_sha256: str | None = None
    page_nums: list[int] = Field(default_factory=list)
    scope: Scope = Scope.GLOBAL
    is_custom_nda: bool = False
    category_id: str | None = None
    page_texts: dict[int, str] = Field(default_factory=dict)
    page_png_b64: dict[int, str] = Field(default_factory=dict)


class EnrichCandidateClaim(EpfModel):
    """Structured claim emitted by a Tier-3 LLM/VLM before SpecService verification."""

    attr_key: str
    value_type: ValueType = ValueType.SCALAR
    value_json: dict[str, Any]
    conditions_json: dict[str, Any] = Field(default_factory=dict)
    page_num: int | None = Field(default=None, ge=1)
    verbatim_quote: str | None = None
    package_code: str | None = None
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)


class EnrichTargetResult(EpfModel):
    """Per-target outcome inside an ``EnrichBatchReport``."""

    target: str
    subject_key: str
    scope: Scope = Scope.GLOBAL
    doc_sha256: str | None = None
    status: Literal["enriched", "dry_run", "skipped", "error"]
    estimated_input_tokens: int = Field(default=0, ge=0)
    estimated_output_tokens: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    claims_extracted: int = Field(default=0, ge=0)
    verified_count: int = Field(default=0, ge=0)
    unverified_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    put_result: SpecPutResult | None = None


class EnrichBatchReport(EpfModel):
    """Aggregate report for a Tier-3 enrichment batch run."""

    provider: EnricherProvider
    model: str
    endpoint: str
    dry_run: bool = False
    tokens_used: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    halted: bool = False
    halted_reason: str | None = None
    processed_count: int = Field(default=0, ge=0)
    skipped_count: int = Field(default=0, ge=0)
    results: list[EnrichTargetResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def is_loopback_host(host: str) -> bool:
    """Return True strictly for loopback hostnames ``127.0.0.1``, ``localhost``, or ``::1``."""
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned in LOOPBACK_HOSTS


def redact_endpoint_url(url: str) -> str:
    """Redact secret-like query parameter values on an endpoint URL."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return _SENSITIVE_QUERY_RE.sub(r"\1REDACTED", url)
    if not parsed.query:
        return url
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    redacted_pairs: list[tuple[str, str]] = []
    changed = False
    for param_key, param_val in pairs:
        if param_key.strip().lower() in _SENSITIVE_QUERY_PARAMS:
            redacted_pairs.append((param_key, "REDACTED"))
            changed = True
        else:
            redacted_pairs.append((param_key, param_val))
    if not changed:
        return url
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(redacted_pairs), parsed.fragment)
    )


def validate_endpoint_url(endpoint: str) -> tuple[str, str]:
    """Validate HTTP(S) endpoint URL, rejecting non-HTTP(S) schemes and embedded credentials."""
    raw = endpoint.strip()
    if not raw:
        raise EnricherConfigError("LLM endpoint URL must not be empty.")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise EnricherConfigError(
            f"Invalid LLM endpoint URL: {_scrub_secret(str(exc), None)}"
        ) from None

    try:
        httpx_url = httpx.URL(raw)
    except httpx.InvalidURL as exc:
        raise EnricherConfigError(
            f"Invalid LLM endpoint URL: {_scrub_secret(str(exc), None)}"
        ) from None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise EnricherConfigError(
            f"Unsupported LLM endpoint scheme {parsed.scheme!r}; only http and https are allowed."
        )
    if httpx_url.scheme.lower() not in {"http", "https"}:
        raise EnricherConfigError(
            f"Unsupported LLM endpoint scheme {httpx_url.scheme!r}; "
            "only http and https are allowed."
        )
    if parsed.username is not None or parsed.password is not None:
        raise EnricherConfigError(
            "Embedded credentials in LLM endpoint URL are forbidden; use EPF_LLM_API_KEY."
        )
    if httpx_url.username or httpx_url.password:
        raise EnricherConfigError(
            "Embedded credentials in LLM endpoint URL are forbidden; use EPF_LLM_API_KEY."
        )
    hostname = parsed.hostname
    if not hostname:
        raise EnricherConfigError("LLM endpoint URL must include a hostname.")
    httpx_host = httpx_url.host.strip("[]").lower()
    if not httpx_host or httpx_host != hostname.lower():
        raise EnricherConfigError(
            "Invalid LLM endpoint URL: inconsistent hostname across URL parsers."
        )
    return (raw, hostname.lower())


def resolve_endpoint(
    provider: EnricherProvider,
    model: str,
    endpoint: str | None = None,
) -> tuple[str, str]:
    """Resolve and validate the target request URL and hostname for ``provider``."""
    if endpoint is not None and endpoint.strip():
        url, host = validate_endpoint_url(endpoint)
        return (url, host)
    base = DEFAULT_ENDPOINTS[provider]
    if provider == EnricherProvider.GEMINI:
        url = f"{base.rstrip('/')}/{model}:generateContent"
    else:
        url = base
    return validate_endpoint_url(url)


def assert_nda_endpoint_allowed(
    items: Sequence[EnrichRequestItem],
    *,
    provider: EnricherProvider,
    host: str,
    allow_remote_nda: bool,
    db: Database | None = None,
    stores_by_scope: Mapping[Scope, tuple[Database, BlobStore]] | None = None,
) -> None:
    """Block sending project-scoped/NDA items to non-loopback endpoints unless opted in."""
    if allow_remote_nda:
        return
    if is_loopback_host(host):
        return
    default_is_project_db = db is not None and infer_db_scope(db) == Scope.PROJECT
    protected: list[str] = []
    for item in items:
        item_db = (
            stores_by_scope[item.scope][0]
            if stores_by_scope is not None and item.scope in stores_by_scope
            else db
        )
        item_db_is_project = item_db is not None and infer_db_scope(item_db) == Scope.PROJECT
        if (
            (stores_by_scope is None and default_is_project_db)
            or item_db_is_project
            or item.scope == Scope.PROJECT
            or item.is_custom_nda
        ):
            protected.append(item.target)
    if protected:
        joined = ", ".join(protected)
        raise NdaRemoteSendError(
            f"Refusing to send project/NDA target(s) [{joined}] to non-loopback endpoint "
            f"host {host!r} (provider={provider.value!r}). Use --provider local with a loopback "
            "endpoint or pass --allow-remote-nda explicitly."
        )


def _resolve_api_key(
    provider: EnricherProvider,
    host: str,
    *,
    secret_command: str | None = None,
    environ: Mapping[str, str] | None = None,
    required: bool = True,
) -> SecretValue | None:
    try:
        secret = resolve_secret(
            "llm_api_key",
            env_var="EPF_LLM_API_KEY",
            command=secret_command,
            environ=environ,
        )
    except SecretResolutionError as exc:
        raise EnricherConfigError(str(exc)) from None

    if secret is not None and secret:
        return secret
    if provider == EnricherProvider.LOCAL and is_loopback_host(host):
        return None
    if not required:
        return None
    raise EnricherConfigError(
        "Missing LLM API key for remote Tier-3 enrichment. "
        "Set EPF_LLM_API_KEY or configure [secrets.llm_api_key]."
    )


def _scrub_secret(
    text: str,
    secret: SecretValue | None,
    *,
    endpoint_url: str | None = None,
) -> str:
    cleaned = text
    if endpoint_url:
        safe_url = redact_endpoint_url(endpoint_url)
        if safe_url != endpoint_url and endpoint_url in cleaned:
            cleaned = cleaned.replace(endpoint_url, safe_url)
    cleaned = _SENSITIVE_QUERY_RE.sub(r"\1REDACTED", cleaned)
    if secret is not None:
        raw = secret.reveal()
        if raw and raw in cleaned:
            cleaned = cleaned.replace(raw, "***")
    return cleaned


def _compute_cost_usd(input_tokens: int, output_tokens: int, budget: EnrichBudget) -> float:
    return (input_tokens / 1_000_000.0) * budget.estimated_input_cost_per_1m + (
        output_tokens / 1_000_000.0
    ) * budget.estimated_output_cost_per_1m


def _load_item_page_texts(item: EnrichRequestItem, db: Database) -> dict[int, str]:
    """Return supplied inline page texts or load indexed page texts from ``db``."""
    if item.page_texts:
        return dict(sorted(item.page_texts.items()))
    if not item.doc_sha256:
        return {}
    if item.page_nums:
        placeholders = ",".join("?" for _ in item.page_nums)
        rows = db.connection.execute(
            f"""
            SELECT page_num, raw_text FROM datasheet_pages
            WHERE doc_sha256 = ? AND page_num IN ({placeholders})
            ORDER BY page_num ASC
            """,
            [item.doc_sha256, *sorted(set(item.page_nums))],
        ).fetchall()
    else:
        rows = db.connection.execute(
            """
            SELECT page_num, raw_text FROM datasheet_pages
            WHERE doc_sha256 = ?
            ORDER BY page_num ASC
            LIMIT 5
            """,
            (item.doc_sha256,),
        ).fetchall()
    return {int(row["page_num"]): str(row["raw_text"]) for row in rows}


def _build_prompts(item: EnrichRequestItem, page_texts: dict[int, str]) -> tuple[str, str]:
    system_prompt = (
        "You are an electronics datasheet extraction assistant. "
        "Extract ONLY specifications explicitly supported by the provided pages. "
        "Return a JSON array of claim objects with keys: "
        "attr_key, value_type (scalar|range|enum|bool|list), value_json, "
        "conditions_json, page_num, verbatim_quote, package_code, confidence. "
        "Every datasheet claim MUST include the exact verbatim_quote copied from that page."
    )
    attrs_line = (
        f"Requested attr_keys: {', '.join(item.attr_keys)}"
        if item.attr_keys
        else "Extract key electrical, thermal, and package specifications."
    )
    sections = [
        f"Target subject_key: {item.subject_key}",
        attrs_line,
    ]
    if item.category_id:
        sections.append(f"Category: {item.category_id}")
    for pnum, text in sorted(page_texts.items()):
        sections.append(f"\n--- PAGE {pnum} ---\n{text}")
    return (system_prompt, "\n".join(sections))


def _estimate_tokens(
    system_prompt: str,
    user_prompt: str,
    item: EnrichRequestItem,
) -> tuple[int, int]:
    text_tokens = max(1, (len(system_prompt) + len(user_prompt) + 3) // 4)
    image_tokens = len(item.page_png_b64) * _TOKENS_PER_IMAGE
    est_in = text_tokens + image_tokens
    est_out = max(256, 128 * max(1, len(item.attr_keys) if item.attr_keys else 4))
    return (est_in, est_out)


def _coerce_token_count(value: Any) -> int:
    """Safely coerce provider token count to a non-negative int, returning 0 if malformed."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else 0
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return 0
        try:
            return max(0, int(stripped))
        except ValueError:
            return 0
    return 0


def _is_valid_token_field(value: Any) -> bool:
    """Return True if a provider token count field is absent/None or a valid integer."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False
        try:
            int(stripped)
        except ValueError:
            return False
        return True
    return False


def _extract_reported_cost_usd(provider: EnricherProvider, body: dict[str, Any]) -> float | None:
    """Return provider-reported non-negative finite USD cost (e.g. OpenRouter usage.cost)."""
    if provider == EnricherProvider.LOCAL:
        return None
    usage = body.get("usage")
    if not isinstance(usage, dict) or "cost" not in usage:
        return None
    raw_cost = usage.get("cost")
    if raw_cost is None or isinstance(raw_cost, bool):
        return None
    try:
        cost = float(raw_cost)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cost) or cost < 0.0:
        return None
    return cost


def _uses_max_completion_tokens(provider: EnricherProvider, model: str) -> bool:
    """Return True for OpenAI models expecting ``max_completion_tokens`` over ``max_tokens``."""
    if provider != EnricherProvider.OPENAI:
        return False
    base = model.strip().lower().rsplit("/", 1)[-1]
    return (
        base in ("o1", "o3", "gpt-5")
        or base.startswith("o1-")
        or base.startswith("o3-")
        or base.startswith("o4-")
        or base.startswith("gpt-5-")
    )


def _build_provider_request(
    *,
    provider: EnricherProvider,
    model: str,
    url: str,
    system_prompt: str,
    user_prompt: str,
    page_png_b64: dict[int, str],
    secret: SecretValue | None,
    max_output_tokens: int | None = None,
    max_output_tokens_per_call: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    sorted_imgs = [b64 for _p, b64 in sorted(page_png_b64.items()) if b64]
    upper_cap = max(1, max_output_tokens_per_call)
    capped_out = (
        min(max(1, max_output_tokens), upper_cap) if max_output_tokens is not None else upper_cap
    )

    if provider in (
        EnricherProvider.OPENROUTER,
        EnricherProvider.OPENAI,
        EnricherProvider.LOCAL,
    ):
        if secret is not None:
            headers["Authorization"] = f"Bearer {secret.reveal()}"
        if sorted_imgs:
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            for b64 in sorted_imgs:
                content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    }
                )
            user_content: str | list[dict[str, Any]] = content_parts
        else:
            user_content = user_prompt
        token_limit_key = (
            "max_completion_tokens"
            if _uses_max_completion_tokens(provider, model)
            else "max_tokens"
        )
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0,
            token_limit_key: capped_out,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        return (url, headers, payload)

    if provider == EnricherProvider.ANTHROPIC:
        if secret is not None:
            headers["x-api-key"] = secret.reveal()
        headers["anthropic-version"] = "2023-06-01"
        anth_parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for b64 in sorted_imgs:
            anth_parts.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": b64},
                }
            )
        payload = {
            "model": model,
            "max_tokens": capped_out,
            "temperature": 0,
            "system": system_prompt,
            "messages": [{"role": "user", "content": anth_parts}],
        }
        return (url, headers, payload)

    # EnricherProvider.GEMINI
    if secret is not None:
        headers["x-goog-api-key"] = secret.reveal()
    gemini_parts: list[dict[str, Any]] = [{"text": user_prompt}]
    for b64 in sorted_imgs:
        gemini_parts.append({"inline_data": {"mime_type": "image/png", "data": b64}})
    gen_config: dict[str, Any] = {
        "temperature": 0,
        "responseMimeType": "application/json",
        "maxOutputTokens": capped_out,
    }
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": gemini_parts}],
        "generationConfig": gen_config,
    }
    return (url, headers, payload)


def _validate_provider_response_shape(
    provider: EnricherProvider,
    body: dict[str, Any],
) -> str | None:
    """Return an error description if ``body`` has malformed container or token-count types."""
    if provider in (
        EnricherProvider.OPENROUTER,
        EnricherProvider.OPENAI,
        EnricherProvider.LOCAL,
    ):
        choices = body.get("choices")
        if choices is not None:
            if not isinstance(choices, list):
                return "Malformed provider response: 'choices' must be a list."
            if choices:
                first = choices[0]
                if not isinstance(first, dict):
                    return "Malformed provider response: 'choices[0]' must be an object."
                msg = first.get("message")
                if msg is not None and not isinstance(msg, dict):
                    return "Malformed provider response: 'choices[0].message' must be an object."
        usage = body.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                return "Malformed provider response: 'usage' must be an object."
            for key in ("prompt_tokens", "completion_tokens"):
                if key in usage and not _is_valid_token_field(usage[key]):
                    return f"Malformed provider response: 'usage.{key}' must be an integer."
        return None

    if provider == EnricherProvider.ANTHROPIC:
        content = body.get("content")
        if content is not None and not isinstance(content, list):
            return "Malformed provider response: 'content' must be a list."
        usage = body.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                return "Malformed provider response: 'usage' must be an object."
            for key in ("input_tokens", "output_tokens"):
                if key in usage and not _is_valid_token_field(usage[key]):
                    return f"Malformed provider response: 'usage.{key}' must be an integer."
        return None

    # EnricherProvider.GEMINI
    candidates = body.get("candidates")
    if candidates is not None:
        if not isinstance(candidates, list):
            return "Malformed provider response: 'candidates' must be a list."
        if candidates:
            first = candidates[0]
            if not isinstance(first, dict):
                return "Malformed provider response: 'candidates[0]' must be an object."
            content_obj = first.get("content")
            if content_obj is not None:
                if not isinstance(content_obj, dict):
                    return "Malformed provider response: 'candidates[0].content' must be an object."
                parts = content_obj.get("parts")
                if parts is not None and not isinstance(parts, list):
                    return (
                        "Malformed provider response: 'candidates[0].content.parts' must be a list."
                    )
    usage_meta = body.get("usageMetadata")
    if usage_meta is not None:
        if not isinstance(usage_meta, dict):
            return "Malformed provider response: 'usageMetadata' must be an object."
        for key in (
            "promptTokenCount",
            "candidatesTokenCount",
            "thoughtsTokenCount",
            "totalTokenCount",
        ):
            if key in usage_meta and not _is_valid_token_field(usage_meta[key]):
                return f"Malformed provider response: 'usageMetadata.{key}' must be an integer."
    return None


def _extract_provider_text_and_usage(
    provider: EnricherProvider,
    body: dict[str, Any],
) -> tuple[str, int, int]:
    """Extract raw assistant text and ``(input_tokens, output_tokens)`` from provider JSON."""
    if not isinstance(body, dict):
        return ("", 0, 0)

    if provider in (
        EnricherProvider.OPENROUTER,
        EnricherProvider.OPENAI,
        EnricherProvider.LOCAL,
    ):
        choices = body.get("choices")
        text = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message")
            if isinstance(msg, dict):
                raw_content = msg.get("content", "")
                if isinstance(raw_content, str):
                    text = raw_content
                elif isinstance(raw_content, list):
                    text = "".join(
                        str(part.get("text", ""))
                        for part in raw_content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
        usage = body.get("usage")
        if isinstance(usage, dict):
            in_tok = _coerce_token_count(usage.get("prompt_tokens"))
            out_tok = _coerce_token_count(usage.get("completion_tokens"))
        else:
            in_tok, out_tok = (0, 0)
        return (text, in_tok, out_tok)

    if provider == EnricherProvider.ANTHROPIC:
        content = body.get("content")
        text = ""
        if isinstance(content, list):
            text = "".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        usage = body.get("usage")
        if isinstance(usage, dict):
            in_tok = _coerce_token_count(usage.get("input_tokens"))
            out_tok = _coerce_token_count(usage.get("output_tokens"))
        else:
            in_tok, out_tok = (0, 0)
        return (text, in_tok, out_tok)

    # EnricherProvider.GEMINI
    candidates = body.get("candidates")
    text = ""
    if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
        content_obj = candidates[0].get("content")
        if isinstance(content_obj, dict):
            parts = content_obj.get("parts")
            if isinstance(parts, list):
                text = "".join(
                    str(p.get("text", "")) for p in parts if isinstance(p, dict) and "text" in p
                )
    usage_meta = body.get("usageMetadata")
    if isinstance(usage_meta, dict):
        in_tok = _coerce_token_count(usage_meta.get("promptTokenCount"))
        cand_tok = _coerce_token_count(usage_meta.get("candidatesTokenCount"))
        thoughts_tok = _coerce_token_count(usage_meta.get("thoughtsTokenCount"))
        total_tok = _coerce_token_count(usage_meta.get("totalTokenCount"))
        total_minus_in = max(0, total_tok - in_tok) if total_tok > in_tok else 0
        out_tok = max(cand_tok + thoughts_tok, total_minus_in)
    else:
        in_tok, out_tok = (0, 0)
    return (text, in_tok, out_tok)


def _parse_candidate_claims(raw_text: str) -> tuple[list[EnrichCandidateClaim], list[str]]:
    """Parse a JSON array (or ``{\"claims\": [...]}``) of candidate claims from model output."""
    text = raw_text.strip()
    if not text:
        return ([], ["Model returned empty response."])

    fence_match = _JSON_FENCE_RE.search(text)
    if fence_match is not None:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return ([], [f"Failed to parse model JSON claims: {exc}"])

    raw_list: list[Any]
    if isinstance(parsed, list):
        raw_list = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("claims"), list):
        raw_list = parsed["claims"]
    else:
        return ([], ["Model JSON payload must be a list of claims or {'claims': [...]}"])

    candidates: list[EnrichCandidateClaim] = []
    warnings: list[str] = []
    for idx, entry in enumerate(raw_list):
        if not isinstance(entry, dict):
            warnings.append(f"Skipping non-object claim entry at index {idx}.")
            continue
        try:
            candidates.append(EnrichCandidateClaim.model_validate(entry))
        except ValidationError as exc:
            warnings.append(
                f"Skipping invalid candidate claim at index {idx}: {exc.error_count()} error(s)."
            )
    return (candidates, warnings)


def _candidate_to_spec_claim(
    candidate: EnrichCandidateClaim,
    item: EnrichRequestItem,
    *,
    provider: EnricherProvider,
    model: str,
) -> SpecClaim:
    # Always start unverified; only SpecService.put_specs promotes on verified verbatim quote.
    return SpecClaim(
        scope=item.scope,
        subject_key=item.subject_key,
        package_code=candidate.package_code,
        attr_key=candidate.attr_key.strip().lower(),
        value_type=candidate.value_type,
        value_json=candidate.value_json,
        conditions_json=candidate.conditions_json,
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=SourceRef(
            source_doc_sha256=item.doc_sha256,
            page_num=candidate.page_num,
            provider=f"enricher:{provider.value}:{model}",
        ),
        verbatim_quote=candidate.verbatim_quote,
        extractor_id=f"tier3-{provider.value}:{model}",
        verification_status=VerificationStatus.UNVERIFIED,
        confidence=candidate.confidence,
    )


def _extract_physics_violation_attrs(exc: SpecVerificationError) -> set[str]:
    """Extract all offending attr_keys from a PHYSICS_INVARIANT_VIOLATION error."""
    raw_violations = exc.details.get("violations")
    if not isinstance(raw_violations, list):
        return set()
    offending: set[str] = set()
    for violation in raw_violations:
        if not isinstance(violation, dict):
            continue
        attrs = violation.get("attrs")
        if isinstance(attrs, (list, tuple, set)):
            for attr in attrs:
                if isinstance(attr, str) and attr.strip():
                    offending.add(attr.strip().lower())
    return offending


def _prevalidate_single_claim(
    claim: SpecClaim,
    *,
    expected_scope: Scope | None,
) -> SpecClaim:
    """Validate a single SpecClaim via SpecService's public pre-persistence check without DB I/O."""
    return SpecService.prevalidate_claim(claim, expected_scope=expected_scope)


def _persist_verified_claims(
    claims: list[SpecClaim],
    item: EnrichRequestItem,
    *,
    db: Database,
    blobs: BlobStore,
    require_verified: bool,
    secret: SecretValue | None = None,
) -> tuple[SpecPutResult, list[str]]:
    """Route EVERY candidate claim through ``SpecService.put_specs``."""
    if not claims:
        return (SpecPutResult(), [])

    remaining = list(claims)
    combined_warnings: list[str] = []
    max_rounds = len(claims) + 1

    for _round in range(max_rounds):
        if not remaining:
            return (SpecPutResult(warnings=combined_warnings), combined_warnings)
        try:
            res = SpecService.put_specs(
                remaining,
                db=db,
                blobs=blobs,
                require_verified=require_verified,
                category_id=item.category_id,
                target_scope=item.scope,
            )
            all_warnings = [*combined_warnings, *res.warnings]
            return (
                SpecPutResult(
                    items=res.items,
                    warnings=all_warnings,
                    enrich_hints=res.enrich_hints,
                    has_conflicts=res.has_conflicts,
                ),
                all_warnings,
            )
        except SpecVerificationError as exc:
            if require_verified:
                raise
            safe_exc_msg = _scrub_secret(exc.message, secret)
            if exc.code == "PHYSICS_INVARIANT_VIOLATION":
                offending_attrs = _extract_physics_violation_attrs(exc)
                if offending_attrs:
                    dropped = [c for c in remaining if c.attr_key in offending_attrs]
                    kept = [c for c in remaining if c.attr_key not in offending_attrs]
                    if dropped:
                        combined_warnings.append(
                            f"Physics invariant drop: {exc.code}: {safe_exc_msg}"
                        )
                        for bad in dropped:
                            combined_warnings.append(
                                f"Rejected candidate claim {bad.attr_key}: "
                                f"{exc.code}: {safe_exc_msg}"
                            )
                        remaining = kept
                        continue
                # Defensive: refuse to split a batch if violation attrs cannot be isolated.
                combined_warnings.append(
                    f"Rejected candidate batch due to {exc.code}: {safe_exc_msg}"
                )
                return (SpecPutResult(warnings=combined_warnings), combined_warnings)

            # Non-physics validation error: pre-validate each candidate claim individually
            # WITHOUT persisting to db, drop only individually invalid claims, and resubmit
            # all survivors together as ONE batch so physics invariants check the whole batch.
            kept_claims: list[SpecClaim] = []
            item_warnings: list[str] = []
            for single in remaining:
                try:
                    _prevalidate_single_claim(single, expected_scope=item.scope)
                except SpecVerificationError as item_exc:
                    safe_item_msg = _scrub_secret(item_exc.message, secret)
                    item_warnings.append(
                        f"Rejected candidate claim {single.attr_key}: "
                        f"{item_exc.code}: {safe_item_msg}"
                    )
                    continue
                kept_claims.append(single)

            if item_warnings:
                combined_warnings.append(f"Batch validation pre-filter: {exc.code}: {safe_exc_msg}")
                combined_warnings.extend(item_warnings)
                remaining = kept_claims
                continue

            # Defensive: never split a batch into unsafe one-by-one persistence.
            combined_warnings.append(f"Rejected candidate batch due to {exc.code}: {safe_exc_msg}")
            return (SpecPutResult(warnings=combined_warnings), combined_warnings)

    return (SpecPutResult(warnings=combined_warnings), combined_warnings)


def run_enrich_batch(
    items: Sequence[EnrichRequestItem],
    *,
    db: Database,
    blobs: BlobStore,
    stores_by_scope: Mapping[Scope, tuple[Database, BlobStore]] | None = None,
    provider: EnricherProvider = EnricherProvider.OPENROUTER,
    model: str | None = None,
    endpoint: str | None = None,
    budget: EnrichBudget | None = None,
    allow_remote_nda: bool = False,
    dry_run: bool = False,
    require_verified: bool = False,
    secret_command: str | None = None,
    environ: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 60.0,
) -> EnrichBatchReport:
    """Run a bounded Tier-3 LLM/VLM extraction batch with strict NDA & anti-hallucination guards."""
    eff_model = (model or DEFAULT_MODELS[provider]).strip()
    if not eff_model:
        raise EnricherConfigError("Model name must not be empty.")

    eff_url, host = resolve_endpoint(provider, eff_model, endpoint)
    assert_nda_endpoint_allowed(
        items,
        provider=provider,
        host=host,
        allow_remote_nda=allow_remote_nda,
        db=db,
        stores_by_scope=stores_by_scope,
    )

    eff_budget = budget if budget is not None else EnrichBudget()
    secret = _resolve_api_key(
        provider,
        host,
        secret_command=secret_command,
        environ=environ,
        required=not dry_run,
    )

    report = EnrichBatchReport(
        provider=provider,
        model=eff_model,
        endpoint=redact_endpoint_url(eff_url),
        dry_run=dry_run,
    )
    if not items:
        return report

    own_client = False
    http_client: httpx.Client | None = None
    if not dry_run:
        if client is not None:
            http_client = client
        else:
            http_client = httpx.Client(transport=transport, timeout=timeout_s)
            own_client = True

    try:
        for idx, item in enumerate(items):
            if stores_by_scope is not None:
                store_pair = stores_by_scope.get(item.scope)
                if store_pair is None:
                    raise EnricherConfigError(
                        f"No database/BlobStore configured for scope {item.scope.value!r} "
                        f"(target {item.target!r})."
                    )
                item_db, item_blobs = store_pair
            else:
                item_db, item_blobs = db, blobs

            page_texts = _load_item_page_texts(item, item_db)
            system_prompt, user_prompt = _build_prompts(item, page_texts)
            est_in, raw_est_out = _estimate_tokens(system_prompt, user_prompt, item)
            est_out = min(raw_est_out, eff_budget.max_output_tokens_per_call)
            est_total = est_in + est_out
            in_rate = (
                0.0
                if provider == EnricherProvider.LOCAL
                else eff_budget.estimated_input_cost_per_1m
            )
            out_rate = (
                0.0
                if provider == EnricherProvider.LOCAL
                else eff_budget.estimated_output_cost_per_1m
            )
            est_in_cost = (est_in / 1_000_000.0) * in_rate
            est_cost = est_in_cost + (est_out / 1_000_000.0) * out_rate
            remaining_tokens = eff_budget.max_tokens - report.tokens_used - est_in

            if report.tokens_used + est_total > eff_budget.max_tokens or remaining_tokens < 1:
                report.halted = True
                report.halted_reason = "TOKEN_CAP_EXCEEDED"
                report.warnings.append(
                    f"TOKEN_CAP_EXCEEDED before {item.target}: estimated "
                    f"{report.tokens_used + est_total} > max_tokens {eff_budget.max_tokens}."
                )
                for remaining in items[idx:]:
                    report.results.append(
                        EnrichTargetResult(
                            target=remaining.target,
                            subject_key=remaining.subject_key,
                            scope=remaining.scope,
                            doc_sha256=remaining.doc_sha256,
                            status="skipped",
                            warnings=["Skipped due to TOKEN_CAP_EXCEEDED."],
                        )
                    )
                    report.skipped_count += 1
                break

            cost_derived_max_out: int | None = None
            if out_rate > 0.0:
                remaining_cost_for_output = eff_budget.max_cost_usd - report.cost_usd - est_in_cost
                if remaining_cost_for_output <= 0.0:
                    cost_derived_max_out = 0
                else:
                    raw_affordable_out = (remaining_cost_for_output * 1_000_000.0) / out_rate
                    cost_derived_max_out = math.floor(raw_affordable_out * (1.0 + 1e-12))

            if report.cost_usd + est_cost > eff_budget.max_cost_usd + 1e-12 or (
                cost_derived_max_out is not None and cost_derived_max_out < 1
            ):
                report.halted = True
                report.halted_reason = "COST_CAP_EXCEEDED"
                report.warnings.append(
                    f"COST_CAP_EXCEEDED before {item.target}: estimated "
                    f"${report.cost_usd + est_cost:.6f} > "
                    f"max_cost_usd ${eff_budget.max_cost_usd:.6f}."
                )
                for remaining in items[idx:]:
                    report.results.append(
                        EnrichTargetResult(
                            target=remaining.target,
                            subject_key=remaining.subject_key,
                            scope=remaining.scope,
                            doc_sha256=remaining.doc_sha256,
                            status="skipped",
                            warnings=["Skipped due to COST_CAP_EXCEEDED."],
                        )
                    )
                    report.skipped_count += 1
                break

            if dry_run:
                report.input_tokens += est_in
                report.output_tokens += est_out
                report.tokens_used += est_total
                report.cost_usd += est_cost
                report.processed_count += 1
                report.results.append(
                    EnrichTargetResult(
                        target=item.target,
                        subject_key=item.subject_key,
                        scope=item.scope,
                        doc_sha256=item.doc_sha256,
                        status="dry_run",
                        estimated_input_tokens=est_in,
                        estimated_output_tokens=est_out,
                        cost_usd=est_cost,
                    )
                )
                continue

            assert http_client is not None
            max_output_tokens = min(remaining_tokens, eff_budget.max_output_tokens_per_call)
            if cost_derived_max_out is not None:
                max_output_tokens = min(max_output_tokens, cost_derived_max_out)

            req_url, req_headers, req_payload = _build_provider_request(
                provider=provider,
                model=eff_model,
                url=eff_url,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                page_png_b64=item.page_png_b64,
                secret=secret,
                max_output_tokens=max_output_tokens,
                max_output_tokens_per_call=eff_budget.max_output_tokens_per_call,
            )

            actual_in = 0
            actual_out = 0
            actual_cost = 0.0
            try:
                response = http_client.post(req_url, headers=req_headers, json=req_payload)
                response.raise_for_status()
                # HTTP 2xx received: conservatively attribute worst-case authorized output
                # tokens & cost if response decoding or shape validation subsequently fails.
                actual_in = est_in
                actual_out = max_output_tokens
                actual_cost = (
                    0.0
                    if provider == EnricherProvider.LOCAL
                    else _compute_cost_usd(actual_in, actual_out, eff_budget)
                )
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError("LLM response body was not a JSON object.")

                shape_err = _validate_provider_response_shape(provider, body)
                if shape_err is not None:
                    raise ValueError(shape_err)

                raw_text, parsed_in, parsed_out = _extract_provider_text_and_usage(provider, body)
                if parsed_in == 0 and parsed_out == 0:
                    actual_in, actual_out = est_in, est_out
                else:
                    actual_in, actual_out = parsed_in, parsed_out
                reported_cost = _extract_reported_cost_usd(provider, body)
                if provider == EnricherProvider.LOCAL:
                    actual_cost = 0.0
                elif reported_cost is not None:
                    actual_cost = reported_cost
                else:
                    actual_cost = _compute_cost_usd(actual_in, actual_out, eff_budget)
                candidates, parse_warnings = _parse_candidate_claims(raw_text)
                spec_claims = [
                    _candidate_to_spec_claim(c, item, provider=provider, model=eff_model)
                    for c in candidates
                ]
            except (NdaRemoteSendError, EnricherConfigError, KeyboardInterrupt):
                raise
            except Exception as exc:
                safe_msg = _scrub_secret(str(exc), secret, endpoint_url=eff_url)
                err_prefix = (
                    "LLM HTTP request failed"
                    if isinstance(exc, httpx.HTTPError)
                    else "LLM response handling failed"
                )
                report.results.append(
                    EnrichTargetResult(
                        target=item.target,
                        subject_key=item.subject_key,
                        scope=item.scope,
                        doc_sha256=item.doc_sha256,
                        status="error",
                        estimated_input_tokens=est_in,
                        estimated_output_tokens=est_out,
                        input_tokens=actual_in,
                        output_tokens=actual_out,
                        cost_usd=actual_cost,
                        error=f"{err_prefix}: {safe_msg}",
                    )
                )
                report.warnings.append(f"{err_prefix} for {item.target}: {safe_msg}")
                report.input_tokens += actual_in
                report.output_tokens += actual_out
                report.tokens_used += actual_in + actual_out
                report.cost_usd += actual_cost
            else:
                report.input_tokens += actual_in
                report.output_tokens += actual_out
                report.tokens_used += actual_in + actual_out
                report.cost_usd += actual_cost

                try:
                    put_result, put_warnings = _persist_verified_claims(
                        spec_claims,
                        item,
                        db=item_db,
                        blobs=item_blobs,
                        require_verified=require_verified,
                        secret=secret,
                    )
                except (NdaRemoteSendError, EnricherConfigError, KeyboardInterrupt):
                    raise
                except SpecVerificationError as exc:
                    safe_spec_msg = _scrub_secret(exc.message, secret, endpoint_url=eff_url)
                    all_warns = [*parse_warnings, f"{exc.code}: {safe_spec_msg}"]
                    report.processed_count += 1
                    report.results.append(
                        EnrichTargetResult(
                            target=item.target,
                            subject_key=item.subject_key,
                            scope=item.scope,
                            doc_sha256=item.doc_sha256,
                            status="error",
                            estimated_input_tokens=est_in,
                            estimated_output_tokens=est_out,
                            input_tokens=actual_in,
                            output_tokens=actual_out,
                            cost_usd=actual_cost,
                            claims_extracted=len(candidates),
                            warnings=all_warns,
                            error=f"{exc.code}: {safe_spec_msg}",
                        )
                    )
                    report.warnings.extend(all_warns)
                except Exception as exc:
                    safe_err_msg = _scrub_secret(str(exc), secret, endpoint_url=eff_url)
                    err_text = f"Claim persistence failed ({type(exc).__name__}): {safe_err_msg}"
                    all_warns = [*parse_warnings, err_text]
                    report.processed_count += 1
                    report.results.append(
                        EnrichTargetResult(
                            target=item.target,
                            subject_key=item.subject_key,
                            scope=item.scope,
                            doc_sha256=item.doc_sha256,
                            status="error",
                            estimated_input_tokens=est_in,
                            estimated_output_tokens=est_out,
                            input_tokens=actual_in,
                            output_tokens=actual_out,
                            cost_usd=actual_cost,
                            claims_extracted=len(candidates),
                            warnings=all_warns,
                            error=err_text,
                        )
                    )
                    report.warnings.extend(all_warns)
                else:
                    verified_count = sum(
                        1
                        for r in put_result.items
                        if r.promoted_to_verified
                        and r.claim.source_tier == SourceTier.DATASHEET_VERIFIED
                    )
                    unverified_count = len(put_result.items) - verified_count
                    all_warns = [*parse_warnings, *put_warnings]
                    report.processed_count += 1
                    report.results.append(
                        EnrichTargetResult(
                            target=item.target,
                            subject_key=item.subject_key,
                            scope=item.scope,
                            doc_sha256=item.doc_sha256,
                            status="enriched",
                            estimated_input_tokens=est_in,
                            estimated_output_tokens=est_out,
                            input_tokens=actual_in,
                            output_tokens=actual_out,
                            cost_usd=actual_cost,
                            claims_extracted=len(candidates),
                            verified_count=verified_count,
                            unverified_count=unverified_count,
                            warnings=all_warns,
                            put_result=put_result,
                        )
                    )
                    report.warnings.extend(all_warns)

            # Post-call actual budget enforcement: preserve current result, halt remaining items.
            if report.tokens_used > eff_budget.max_tokens:
                report.halted = True
                report.halted_reason = "TOKEN_CAP_EXCEEDED"
                report.warnings.append(
                    f"TOKEN_CAP_EXCEEDED after {item.target}: actual "
                    f"{report.tokens_used} > max_tokens {eff_budget.max_tokens}."
                )
                for remaining in items[idx + 1 :]:
                    report.results.append(
                        EnrichTargetResult(
                            target=remaining.target,
                            subject_key=remaining.subject_key,
                            scope=remaining.scope,
                            doc_sha256=remaining.doc_sha256,
                            status="skipped",
                            warnings=["Skipped due to TOKEN_CAP_EXCEEDED."],
                        )
                    )
                    report.skipped_count += 1
                break

            if report.cost_usd > eff_budget.max_cost_usd + 1e-12:
                report.halted = True
                report.halted_reason = "COST_CAP_EXCEEDED"
                report.warnings.append(
                    f"COST_CAP_EXCEEDED after {item.target}: actual "
                    f"${report.cost_usd:.6f} > max_cost_usd ${eff_budget.max_cost_usd:.6f}."
                )
                for remaining in items[idx + 1 :]:
                    report.results.append(
                        EnrichTargetResult(
                            target=remaining.target,
                            subject_key=remaining.subject_key,
                            scope=remaining.scope,
                            doc_sha256=remaining.doc_sha256,
                            status="skipped",
                            warnings=["Skipped due to COST_CAP_EXCEEDED."],
                        )
                    )
                    report.skipped_count += 1
                break
    finally:
        if own_client and http_client is not None:
            http_client.close()

    return report
