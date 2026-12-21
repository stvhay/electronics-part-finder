"""Tier-3 pluggable batch LLM/VLM spec enricher with NDA guard, budget caps, and quote checks."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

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
    SpecPutItemResult,
    SpecPutResult,
    SpecService,
    SpecVerificationError,
)

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_TOKENS_PER_IMAGE = 850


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


class EnrichBudget(EpfModel):
    """Hard token and USD cost budget caps for a Tier-3 enrichment batch."""

    max_cost_usd: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)
    max_tokens: int = Field(default=100_000, ge=0)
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


def validate_endpoint_url(endpoint: str) -> tuple[str, str]:
    """Validate HTTP(S) endpoint URL, rejecting non-HTTP(S) schemes and embedded credentials."""
    raw = endpoint.strip()
    if not raw:
        raise EnricherConfigError("LLM endpoint URL must not be empty.")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise EnricherConfigError(f"Invalid LLM endpoint URL: {exc}") from None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise EnricherConfigError(
            f"Unsupported LLM endpoint scheme {parsed.scheme!r}; only http and https are allowed."
        )
    if parsed.username is not None or parsed.password is not None:
        raise EnricherConfigError(
            "Embedded credentials in LLM endpoint URL are forbidden; use EPF_LLM_API_KEY."
        )
    hostname = parsed.hostname
    if not hostname:
        raise EnricherConfigError("LLM endpoint URL must include a hostname.")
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
) -> None:
    """Block sending project-scoped/NDA items to non-loopback endpoints unless opted in."""
    if allow_remote_nda:
        return
    if is_loopback_host(host):
        return
    protected = [item.target for item in items if item.scope == Scope.PROJECT or item.is_custom_nda]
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


def _scrub_secret(text: str, secret: SecretValue | None) -> str:
    if secret is None:
        return text
    raw = secret.reveal()
    if raw and raw in text:
        return text.replace(raw, "***")
    return text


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


def _build_provider_request(
    *,
    provider: EnricherProvider,
    model: str,
    url: str,
    system_prompt: str,
    user_prompt: str,
    page_png_b64: dict[int, str],
    secret: SecretValue | None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    sorted_imgs = [b64 for _p, b64 in sorted(page_png_b64.items()) if b64]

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
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0,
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
            "max_tokens": 4096,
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
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": gemini_parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    return (url, headers, payload)


def _extract_provider_text_and_usage(
    provider: EnricherProvider,
    body: dict[str, Any],
) -> tuple[str, int, int]:
    """Extract raw assistant text and ``(input_tokens, output_tokens)`` from provider JSON."""
    if provider in (
        EnricherProvider.OPENROUTER,
        EnricherProvider.OPENAI,
        EnricherProvider.LOCAL,
    ):
        choices = body.get("choices") or []
        text = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            raw_content = msg.get("content", "")
            if isinstance(raw_content, str):
                text = raw_content
            elif isinstance(raw_content, list):
                text = "".join(
                    str(part.get("text", ""))
                    for part in raw_content
                    if isinstance(part, dict) and part.get("type") == "text"
                )
        usage = body.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens", 0) or 0)
        out_tok = int(usage.get("completion_tokens", 0) or 0)
        return (text, max(0, in_tok), max(0, out_tok))

    if provider == EnricherProvider.ANTHROPIC:
        content = body.get("content") or []
        text = "".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = body.get("usage") or {}
        in_tok = int(usage.get("input_tokens", 0) or 0)
        out_tok = int(usage.get("output_tokens", 0) or 0)
        return (text, max(0, in_tok), max(0, out_tok))

    # EnricherProvider.GEMINI
    candidates = body.get("candidates") or []
    text = ""
    if candidates and isinstance(candidates[0], dict):
        content_obj = candidates[0].get("content") or {}
        parts = content_obj.get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and "text" in p)
    usage_meta = body.get("usageMetadata") or {}
    in_tok = int(usage_meta.get("promptTokenCount", 0) or 0)
    out_tok = int(usage_meta.get("candidatesTokenCount", 0) or 0)
    return (text, max(0, in_tok), max(0, out_tok))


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


def _persist_verified_claims(
    claims: list[SpecClaim],
    item: EnrichRequestItem,
    *,
    db: Database,
    blobs: BlobStore,
    require_verified: bool,
) -> tuple[SpecPutResult, list[str]]:
    """Route EVERY candidate claim through ``SpecService.put_specs``."""
    if not claims:
        return (SpecPutResult(), [])

    try:
        res = SpecService.put_specs(
            claims,
            db=db,
            blobs=blobs,
            require_verified=require_verified,
            category_id=item.category_id,
            target_scope=item.scope,
        )
        return (res, list(res.warnings))
    except SpecVerificationError as exc:
        if require_verified or len(claims) == 1:
            raise
        # Isolate individual invalid claims so valid sibling claims still pass SpecService.
        combined_items: list[SpecPutItemResult] = []
        combined_warnings: list[str] = [f"Batch validation fallback: {exc.code}: {exc.message}"]
        combined_hints: list[str] = []
        any_conflict = False
        for single in claims:
            try:
                single_res = SpecService.put_specs(
                    [single],
                    db=db,
                    blobs=blobs,
                    require_verified=False,
                    category_id=item.category_id,
                    target_scope=item.scope,
                )
            except SpecVerificationError as item_exc:
                combined_warnings.append(
                    f"Rejected candidate claim {single.attr_key}: "
                    f"{item_exc.code}: {item_exc.message}"
                )
                continue
            combined_items.extend(single_res.items)
            combined_warnings.extend(single_res.warnings)
            combined_hints.extend(single_res.enrich_hints)
            if single_res.has_conflicts:
                any_conflict = True
        return (
            SpecPutResult(
                items=combined_items,
                warnings=combined_warnings,
                enrich_hints=combined_hints,
                has_conflicts=any_conflict,
            ),
            combined_warnings,
        )


def run_enrich_batch(
    items: Sequence[EnrichRequestItem],
    *,
    db: Database,
    blobs: BlobStore,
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
        endpoint=eff_url,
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
            page_texts = _load_item_page_texts(item, db)
            system_prompt, user_prompt = _build_prompts(item, page_texts)
            est_in, est_out = _estimate_tokens(system_prompt, user_prompt, item)
            est_total = est_in + est_out
            est_cost = _compute_cost_usd(est_in, est_out, eff_budget)

            if report.tokens_used + est_total > eff_budget.max_tokens:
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

            if report.cost_usd + est_cost > eff_budget.max_cost_usd + 1e-12:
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
            req_url, req_headers, req_payload = _build_provider_request(
                provider=provider,
                model=eff_model,
                url=eff_url,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                page_png_b64=item.page_png_b64,
                secret=secret,
            )

            try:
                response = http_client.post(req_url, headers=req_headers, json=req_payload)
                response.raise_for_status()
                body = response.json()
            except httpx.HTTPError as exc:
                safe_msg = _scrub_secret(str(exc), secret)
                report.results.append(
                    EnrichTargetResult(
                        target=item.target,
                        subject_key=item.subject_key,
                        scope=item.scope,
                        doc_sha256=item.doc_sha256,
                        status="error",
                        estimated_input_tokens=est_in,
                        estimated_output_tokens=est_out,
                        error=f"LLM HTTP request failed: {safe_msg}",
                    )
                )
                report.warnings.append(f"LLM HTTP error for {item.target}: {safe_msg}")
                continue
            except ValueError as exc:
                safe_msg = _scrub_secret(str(exc), secret)
                report.results.append(
                    EnrichTargetResult(
                        target=item.target,
                        subject_key=item.subject_key,
                        scope=item.scope,
                        doc_sha256=item.doc_sha256,
                        status="error",
                        estimated_input_tokens=est_in,
                        estimated_output_tokens=est_out,
                        error=f"Invalid JSON response from LLM: {safe_msg}",
                    )
                )
                continue

            if not isinstance(body, dict):
                report.results.append(
                    EnrichTargetResult(
                        target=item.target,
                        subject_key=item.subject_key,
                        scope=item.scope,
                        doc_sha256=item.doc_sha256,
                        status="error",
                        estimated_input_tokens=est_in,
                        estimated_output_tokens=est_out,
                        error="LLM response body was not a JSON object.",
                    )
                )
                continue

            raw_text, actual_in, actual_out = _extract_provider_text_and_usage(provider, body)
            if actual_in == 0 and actual_out == 0:
                actual_in, actual_out = est_in, est_out
            actual_cost = _compute_cost_usd(actual_in, actual_out, eff_budget)

            report.input_tokens += actual_in
            report.output_tokens += actual_out
            report.tokens_used += actual_in + actual_out
            report.cost_usd += actual_cost

            candidates, parse_warnings = _parse_candidate_claims(raw_text)
            spec_claims = [
                _candidate_to_spec_claim(c, item, provider=provider, model=eff_model)
                for c in candidates
            ]

            try:
                put_result, put_warnings = _persist_verified_claims(
                    spec_claims,
                    item,
                    db=db,
                    blobs=blobs,
                    require_verified=require_verified,
                )
            except SpecVerificationError as exc:
                all_warns = [*parse_warnings, f"{exc.code}: {exc.message}"]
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
                        error=f"{exc.code}: {exc.message}",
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
