"""Unit tests for Tier-3 pluggable batch LLM/VLM enricher, lazy Docling backend, and CLI."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.datasheet_cmd import register_datasheet_commands
from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    Scope,
    SourceTier,
    VerificationStatus,
)
from epf.silicon_truth import enricher as enricher_mod
from epf.silicon_truth import pdf_indexer
from epf.silicon_truth.docling_backend import (
    DOCLING_INSTALL_HINT,
    DoclingNotAvailableError,
    extract_tables_with_docling,
    extract_tables_with_docling_pages,
)
from epf.silicon_truth.enricher import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    EnrichBudget,
    EnricherConfigError,
    EnricherProvider,
    EnrichRequestItem,
    NdaRemoteSendError,
    _build_provider_request,
    _extract_provider_text_and_usage,
    is_loopback_host,
    redact_endpoint_url,
    run_enrich_batch,
    validate_endpoint_url,
)
from epf.silicon_truth.pdf_indexer import (
    extract_page_tables,
    fetch_datasheet,
    index_datasheet,
    render_pages_png_bytes,
    slice_datasheet,
)
from epf.silicon_truth.specs import SpecService


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _make_mosfet_pdf(path: Path, page_text: str | None = None) -> Path:
    doc = _new_pdf()
    p1 = doc.new_page(width=595, height=842)
    text = page_text or (
        "Electrical Characteristics\n"
        "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max\n"
        "VGS(th) = 0.75 V typical\n"
    )
    p1.insert_text((50, 72), text, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def _openai_response(
    claims: list[dict[str, Any]], *, prompt_tokens: int = 120, comp_tokens: int = 80
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(claims)}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens},
        },
    )


def _anthropic_response(
    claims: list[dict[str, Any]], *, input_tokens: int = 100, output_tokens: int = 60
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [{"type": "text", "text": json.dumps(claims)}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    )


def _gemini_response(
    claims: list[dict[str, Any]], *, prompt_tokens: int = 90, cand_tokens: int = 50
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(claims)}]}}],
            "usageMetadata": {
                "promptTokenCount": prompt_tokens,
                "candidatesTokenCount": cand_tokens,
            },
        },
    )


def _sample_verified_and_unverified_claims() -> list[dict[str, Any]]:
    return [
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.018, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8, "id_a": 1.0},
            "page_num": 1,
            "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
            "confidence": 0.9,
        },
        {
            "attr_key": "i_d_cont_a",
            "value_type": "scalar",
            "value_json": {"value": 4.2, "unit": "A"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": None,
            "confidence": 0.5,
        },
    ]


@pytest.mark.parametrize(
    ("provider", "expected_auth_header", "expected_path_fragment"),
    [
        (EnricherProvider.OPENROUTER, "authorization", "/api/v1/chat/completions"),
        (EnricherProvider.OPENAI, "authorization", "/v1/chat/completions"),
        (EnricherProvider.ANTHROPIC, "x-api-key", "/v1/messages"),
        (EnricherProvider.GEMINI, "x-goog-api-key", ":generateContent"),
        (EnricherProvider.LOCAL, None, "/v1/chat/completions"),
    ],
)
def test_enricher_providers_verify_quotes_and_tag_trust(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    provider: EnricherProvider,
    expected_auth_header: str | None,
    expected_path_fragment: str,
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / f"{provider.value}.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:SI2302")

    seen_requests: list[httpx.Request] = []
    fake_secret = "sk-super-secret-value-12345"
    claims = _sample_verified_and_unverified_claims()

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if provider == EnricherProvider.ANTHROPIC:
            return _anthropic_response(claims)
        if provider == EnricherProvider.GEMINI:
            return _gemini_response(claims)
        return _openai_response(claims)

    env = {} if provider == EnricherProvider.LOCAL else {"EPF_LLM_API_KEY": fake_secret}
    report = run_enrich_batch(
        [
            EnrichRequestItem(
                target="SI2302",
                subject_key="vishay:SI2302",
                attr_keys=["rds_on_ohm", "i_d_cont_a"],
                doc_sha256=sha,
                page_nums=[1],
                category_id="mosfets_bjts",
                page_png_b64={1: "iVBORw0KGgo="},
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=provider,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=50_000,
            estimated_input_cost_per_1m=1.0,
            estimated_output_cost_per_1m=2.0,
        ),
        environ=env,
        transport=httpx.MockTransport(handler),
    )

    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert expected_path_fragment in str(req.url)
    if expected_auth_header is not None:
        assert expected_auth_header in req.headers
        assert fake_secret in req.headers[expected_auth_header]
    # Secret must never appear in URL or serialized report.
    assert fake_secret not in str(req.url)
    assert fake_secret not in report.model_dump_json()

    assert report.halted is False
    assert report.processed_count == 1
    assert report.tokens_used > 0
    res = report.results[0]
    assert res.status == "enriched"
    assert res.claims_extracted == 2
    assert res.verified_count == 1
    assert res.unverified_count == 1

    groups = SpecService.get_specs("vishay:SI2302", global_db=tmp_db)
    by_attr = {g.attr_key: g.effective_claim for g in groups}
    assert by_attr["rds_on_ohm"] is not None
    assert by_attr["rds_on_ohm"].source_tier == SourceTier.DATASHEET_VERIFIED
    assert by_attr["rds_on_ohm"].verification_status == VerificationStatus.CROSS_CHECKED
    assert by_attr["i_d_cont_a"] is not None
    assert by_attr["i_d_cont_a"].source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert by_attr["i_d_cont_a"].verification_status == VerificationStatus.UNVERIFIED


def test_enricher_cost_cap_halt_preserves_partial_progress(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "cost.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:PART1")

    call_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        # Actual usage pushes cost to $0.06 ($0.05 in + $0.01 out), exceeding max_cost_usd=$0.05.
        return _openai_response(
            [_sample_verified_and_unverified_claims()[0]],
            prompt_tokens=50_000,
            comp_tokens=5_000,
        )

    items = [
        EnrichRequestItem(
            target="PART1",
            subject_key="vishay:PART1",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
        EnrichRequestItem(
            target="PART2",
            subject_key="vishay:PART2",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
    ]
    report = run_enrich_batch(
        items,
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(
            max_cost_usd=0.05,
            max_tokens=500_000,
            estimated_input_cost_per_1m=1.0,
            estimated_output_cost_per_1m=2.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-test"},
        transport=httpx.MockTransport(handler),
    )

    assert call_count == 1
    assert report.halted is True
    assert report.halted_reason == "COST_CAP_EXCEEDED"
    assert report.processed_count == 1
    assert report.skipped_count == 1
    assert report.results[0].status == "enriched"
    assert report.results[0].verified_count == 1
    assert report.results[1].status == "skipped"
    # Partial progress persisted cleanly into SQLite.
    assert SpecService.get_specs("vishay:PART1", global_db=tmp_db)
    assert SpecService.get_specs("vishay:PART2", global_db=tmp_db) == []


def test_enricher_token_cap_precheck_and_postcheck(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "tok.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:TOK1")

    call_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return _openai_response(
            [_sample_verified_and_unverified_claims()[0]],
            prompt_tokens=800,
            comp_tokens=300,
        )

    item = EnrichRequestItem(
        target="TOK1",
        subject_key="vishay:TOK1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )

    # Pre-call token cap halt: zero HTTP calls.
    pre_report = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(max_cost_usd=10.0, max_tokens=10),
        environ={"EPF_LLM_API_KEY": "sk-test"},
        transport=httpx.MockTransport(handler),
    )
    assert call_count == 0
    assert pre_report.halted is True
    assert pre_report.halted_reason == "TOKEN_CAP_EXCEEDED"
    assert pre_report.processed_count == 0
    assert pre_report.skipped_count == 1

    # Post-call actual token cap halt: item 1 saved, item 2 skipped.
    post_report = run_enrich_batch(
        [item, item.model_copy(update={"target": "TOK2", "subject_key": "vishay:TOK2"})],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(max_cost_usd=10.0, max_tokens=900),
        environ={"EPF_LLM_API_KEY": "sk-test"},
        transport=httpx.MockTransport(handler),
    )
    assert call_count == 1
    assert post_report.halted is True
    assert post_report.halted_reason == "TOKEN_CAP_EXCEEDED"
    assert post_report.processed_count == 1
    assert post_report.skipped_count == 1


def test_enricher_nda_remote_guard_loopback_and_url_validation(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "nda.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db, scope=Scope.PROJECT)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="nda:SECRET_IC", scope=Scope.PROJECT)

    nda_item = EnrichRequestItem(
        target="SECRET_IC",
        subject_key="nda:SECRET_IC",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
        scope=Scope.PROJECT,
        is_custom_nda=True,
    )

    # Loopback check strictly allows only 127.0.0.1, localhost, ::1.
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("[::1]") is True
    assert is_loopback_host("api.openai.com") is False
    assert is_loopback_host("127.0.0.1.evil.example") is False

    # URL validation rejects non-http/https schemes and embedded credentials.
    with pytest.raises(EnricherConfigError, match="scheme"):
        validate_endpoint_url("file:///etc/passwd")
    with pytest.raises(EnricherConfigError, match="credentials"):
        validate_endpoint_url("https://user:pass@api.openai.com/v1/chat/completions")

    # 1. Remote endpoint refuses NDA part without allow_remote_nda=True.
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _openai_response([_sample_verified_and_unverified_claims()[0]])

    with pytest.raises(NdaRemoteSendError):
        run_enrich_batch(
            [nda_item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=EnricherProvider.OPENAI,
            environ={"EPF_LLM_API_KEY": "sk-test"},
            transport=httpx.MockTransport(handler),
        )
    assert calls == 0

    # Even --provider local pointed at a non-loopback host is refused without opt-in.
    with pytest.raises(NdaRemoteSendError):
        run_enrich_batch(
            [nda_item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=EnricherProvider.LOCAL,
            endpoint="https://remote-vllm.example.com/v1/chat/completions",
            transport=httpx.MockTransport(handler),
        )
    assert calls == 0

    # 2. Loopback local endpoints (127.0.0.1, localhost, ::1) are allowed without allow_remote_nda.
    for url in (
        "http://127.0.0.1:11434/v1/chat/completions",
        "http://localhost:8000/v1/chat/completions",
        "http://[::1]:8000/v1/chat/completions",
    ):
        local_rep = run_enrich_batch(
            [nda_item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=EnricherProvider.LOCAL,
            endpoint=url,
            transport=httpx.MockTransport(handler),
        )
        assert local_rep.processed_count == 1
    assert calls == 3

    # 3. Remote endpoint succeeds when allow_remote_nda=True is explicit.
    opt_in_rep = run_enrich_batch(
        [nda_item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        allow_remote_nda=True,
        environ={"EPF_LLM_API_KEY": "sk-test"},
        transport=httpx.MockTransport(handler),
    )
    assert opt_in_rep.processed_count == 1
    assert calls == 4


def test_enricher_dry_run_makes_no_http_or_db_writes(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "dry.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:DRY1")

    def boom(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("HTTP must not be called during dry_run=True")

    report = run_enrich_batch(
        [
            EnrichRequestItem(
                target="DRY1",
                subject_key="vishay:DRY1",
                attr_keys=["rds_on_ohm"],
                doc_sha256=sha,
                page_nums=[1],
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENROUTER,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=50_000,
            estimated_input_cost_per_1m=0.5,
            estimated_output_cost_per_1m=1.5,
        ),
        dry_run=True,
        environ={},  # Missing key is allowed in dry-run estimation mode.
        transport=httpx.MockTransport(boom),
    )

    assert report.dry_run is True
    assert report.processed_count == 1
    assert report.tokens_used > 0
    assert report.cost_usd > 0
    assert report.results[0].status == "dry_run"
    assert SpecService.get_specs("vishay:DRY1", global_db=tmp_db) == []


def test_enricher_missing_key_raises_config_error(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "nokey.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    with pytest.raises(EnricherConfigError, match="EPF_LLM_API_KEY"):
        run_enrich_batch(
            [
                EnrichRequestItem(
                    target="NOKEY",
                    subject_key="vishay:NOKEY",
                    doc_sha256=sha,
                )
            ],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=EnricherProvider.OPENAI,
            environ={},
        )


def test_docling_lazy_missing_and_mocked_extraction(
    tmp_path: Path,
    tmp_blobs: BlobStore,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "tables.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)
    pdf_bytes = tmp_blobs.read_bytes(sha)

    # 1. When docling is absent, explicit docling call raises DoclingNotAvailableError with hint.
    real_import = __import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "docling.document_converter" or name.startswith("docling"):
            raise ModuleNotFoundError("No module named 'docling'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _blocked_import)
    with pytest.raises(DoclingNotAvailableError, match=DOCLING_INSTALL_HINT):
        extract_tables_with_docling(pdf_bytes, sha, 1)

    with pytest.raises(DoclingNotAvailableError, match=DOCLING_INSTALL_HINT):
        extract_page_tables(tmp_blobs, tmp_db, sha, [1], table_backend="docling")

    # Auto mode must NOT raise when docling is absent.
    monkeypatch.setattr(pdf_indexer, "is_docling_available", lambda: False)
    auto_tables = extract_page_tables(tmp_blobs, tmp_db, sha, [1], table_backend="auto")
    assert isinstance(auto_tables, list)

    # 2. Mock docling module via sys.modules and verify extraction + auto fallback.
    monkeypatch.undo()

    class _FakeCell:
        def __init__(self, text: str) -> None:
            self.text = text

    class _FakeData:
        def __init__(self, grid: list[list[str]]) -> None:
            self.grid = [[_FakeCell(c) for c in row] for row in grid]

    class _FakeBBox:
        def __init__(self) -> None:
            self.l = 10.0
            self.t = 20.0
            self.r = 500.0
            self.b = 180.0

    class _FakeProv:
        def __init__(self, page_no: int) -> None:
            self.page_no = page_no
            self.bbox = _FakeBBox()

    class _FakeTable:
        def __init__(self, page_no: int, grid: list[list[str]]) -> None:
            self.prov = [_FakeProv(page_no)]
            self.data = _FakeData(grid)

    class _FakeDoc:
        def __init__(self) -> None:
            self.tables = [
                _FakeTable(
                    1,
                    [
                        ["Parameter", "Conditions", "Max"],
                        ["RDS(on)", "VGS = 1.8 V", "18 mohm"],
                        ["VGS(th)", "ID = 250 uA", "1.0 V"],
                    ],
                ),
                _FakeTable(2, [["Ignored", "Page2"]]),
            ]

    class _FakeResult:
        document = _FakeDoc()

    class _FakeConverter:
        def convert(self, _path: str) -> _FakeResult:
            return _FakeResult()

    fake_pkg = types.ModuleType("docling")
    fake_mod = types.ModuleType("docling.document_converter")
    fake_mod.DocumentConverter = _FakeConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_mod)

    extracted = extract_page_tables(
        tmp_blobs, tmp_db, sha, [1], force_refresh=True, table_backend="docling"
    )
    assert len(extracted) == 1
    assert extracted[0].extractor == "docling"
    assert extracted[0].headers == ["Parameter", "Conditions", "Max"]
    assert extracted[0].rows[0] == ["RDS(on)", "VGS = 1.8 V", "18 mohm"]
    assert extracted[0].bbox == [10.0, 20.0, 500.0, 180.0]

    # Auto mode picks up docling when pdfplumber & pymupdf return empty tables.
    monkeypatch.setattr(pdf_indexer, "_extract_tables_pdfplumber", lambda _b, _p: [])
    monkeypatch.setattr(pdf_indexer, "_extract_tables_pymupdf", lambda _b, _p: [])
    monkeypatch.setattr(pdf_indexer, "is_docling_available", lambda: True)
    sliced = slice_datasheet(tmp_db, tmp_blobs, sha, [1], render_png=False, table_backend="auto")
    assert len(sliced.pages[0].tables) == 1
    assert sliced.pages[0].tables[0].extractor == "docling"


def test_cli_spec_enrich_and_slice_table_backend_docling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epf_home = tmp_path / "epf_home"
    project_root = tmp_path / "proj"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.delenv("EPF_LLM_API_KEY", raising=False)

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    pdf_path = _make_mosfet_pdf(tmp_path / "cli_enrich.pdf")

    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="vishay",
                manufacturer_display="Vishay",
                mpn_norm="SI2302E",
                mpn_display="SI2302E",
                base_electrical_key="vishay:SI2302E",
                category="mosfets_bjts",
            )
        )

    assert (
        runner.invoke(
            test_app, ["datasheet", "fetch", str(pdf_path), "--mpn", "SI2302E", "--json"]
        ).exit_code
        == 0
    )
    assert runner.invoke(test_app, ["datasheet", "index", "SI2302E", "--json"]).exit_code == 0

    # 1. Missing --auto-enrich and --dry-run returns exit 2 with usage hint.
    r_opt = runner.invoke(test_app, ["spec", "enrich", "SI2302E", "--json"])
    assert r_opt.exit_code == 2
    assert json.loads(r_opt.stdout)["data"]["code"] == "AUTO_ENRICH_REQUIRED"

    # 2. --dry-run returns exit 0 with token/cost estimate without API key.
    r_dry = runner.invoke(
        test_app,
        ["spec", "enrich", "SI2302E", "--attr", "rds_on_ohm", "--dry-run", "--json"],
    )
    assert r_dry.exit_code == 0, r_dry.stdout
    dry_data = json.loads(r_dry.stdout)["data"]
    assert dry_data["dry_run"] is True
    assert dry_data["processed_count"] == 1
    assert dry_data["tokens_used"] > 0

    # 3. Missing API key with --auto-enrich on remote provider returns exit 4.
    r_nokey = runner.invoke(
        test_app,
        ["spec", "enrich", "SI2302E", "--auto-enrich", "--provider", "openai", "--json"],
    )
    assert r_nokey.exit_code == 4
    assert json.loads(r_nokey.stdout)["data"]["code"] == "ENRICHER_CONFIG_ERROR"

    # 4. NDA project part sent to remote provider without --allow-remote-nda returns exit 3.
    r_add = runner.invoke(
        test_app,
        [
            "part",
            "add-custom",
            "--manufacturer",
            "Acme",
            "--mpn",
            "NDA_PART_1",
            "--datasheet",
            str(pdf_path),
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_add.exit_code == 0, r_add.stdout

    r_nda_block = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "NDA_PART_1",
            "--auto-enrich",
            "--provider",
            "openai",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_nda_block.exit_code == 3
    assert json.loads(r_nda_block.stdout)["data"]["code"] == "NDA_REMOTE_SEND_BLOCKED"

    # 5. --table-backend docling when uninstalled returns exit 4 with uv sync hint.
    real_import = __import__

    def _no_docling(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "docling.document_converter" or name.startswith("docling"):
            raise ModuleNotFoundError("No module named 'docling'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _no_docling)
    r_docling = runner.invoke(
        test_app,
        [
            "datasheet",
            "slice",
            "SI2302E",
            "--pages",
            "1",
            "--no-png",
            "--table-backend",
            "docling",
            "--json",
        ],
    )
    assert r_docling.exit_code == 4
    payload = json.loads(r_docling.stdout)
    assert payload["data"]["code"] == "DOCLING_NOT_AVAILABLE"
    assert DOCLING_INSTALL_HINT in payload["data"]["error"]


def _make_multipage_pdf(path: Path, page_count: int = 3) -> Path:
    doc = _new_pdf()
    for i in range(1, page_count + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 72), f"Page {i} content\nNo ruled table here", fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def test_p1_1_docling_auto_failure_fallback_and_single_conversion(
    tmp_path: Path,
    tmp_blobs: BlobStore,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = _make_multipage_pdf(tmp_path / "three_pages.pdf", page_count=3)
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha)

    # Provide a single-row (fragmented) pdfplumber fallback table so auto triggers Docling
    # while still having fallback data to retain when Docling crashes.
    fallback_grid = [
        ([["Param", "Val"]], [10.0, 20.0, 200.0, 40.0]),
    ]
    monkeypatch.setattr(pdf_indexer, "_extract_tables_pdfplumber", lambda _b, _p: fallback_grid)
    monkeypatch.setattr(pdf_indexer, "_extract_tables_pymupdf", lambda _b, _p: [])

    avail_calls = 0

    def _count_avail() -> bool:
        nonlocal avail_calls
        avail_calls += 1
        return True

    convert_calls = 0

    class _CrashingConverter:
        def convert(self, _path: str) -> Any:
            nonlocal convert_calls
            convert_calls += 1
            raise RuntimeError("docling boom")

    fake_pkg = types.ModuleType("docling")
    fake_mod = types.ModuleType("docling.document_converter")
    fake_mod.DocumentConverter = _CrashingConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_mod)
    monkeypatch.setattr(pdf_indexer, "is_docling_available", _count_avail)

    # (a) auto mode catches RuntimeError, retains fallback tables, and records warning.
    warns: list[str] = []
    tables = extract_page_tables(
        tmp_blobs,
        tmp_db,
        sha,
        [1, 2, 3],
        force_refresh=True,
        table_backend="auto",
        warnings_out=warns,
    )
    assert len(tables) == 3
    assert all(t.extractor == "pdfplumber" for t in tables)
    assert len(warns) == 1
    assert "docling boom" in warns[0]
    assert avail_calls == 1
    assert convert_calls == 1

    # Also verify slice_datasheet surfaces the warning in DatasheetSlice.warnings.
    sliced = slice_datasheet(
        tmp_db, tmp_blobs, sha, [1, 2, 3], render_png=False, table_backend="auto"
    )
    # Cached fallback tables returned without re-invoking Docling.
    assert len(sliced.pages) == 3

    # (b) auto mode with Docling missing succeeds cleanly.
    monkeypatch.setattr(pdf_indexer, "is_docling_available", lambda: False)
    missing_tables = extract_page_tables(
        tmp_blobs, tmp_db, sha, [1, 2, 3], force_refresh=True, table_backend="auto"
    )
    assert len(missing_tables) == 3
    assert all(t.extractor == "pdfplumber" for t in missing_tables)

    # (c) explicit docling backend propagates RuntimeError.
    with pytest.raises(RuntimeError, match="docling boom"):
        extract_page_tables(
            tmp_blobs, tmp_db, sha, [1], force_refresh=True, table_backend="docling"
        )

    # (d) 3-page auto slice invokes Docling converter and is_docling_available at most once.
    avail_calls = 0
    convert_calls = 0

    class _CountingCell:
        def __init__(self, text: str) -> None:
            self.text = text

    class _CountingData:
        def __init__(self, grid: list[list[str]]) -> None:
            self.grid = [[_CountingCell(c) for c in row] for row in grid]

    class _CountingProv:
        def __init__(self, page_no: int) -> None:
            self.page_no = page_no
            self.bbox = None

    class _CountingTable:
        def __init__(self, page_no: int, label: str) -> None:
            self.prov = [_CountingProv(page_no)]
            self.data = _CountingData([["Parameter", "Value"], [label, "10"], ["Extra", "20"]])

    class _CountingDoc:
        def __init__(self) -> None:
            self.tables = [_CountingTable(1, "A"), _CountingTable(2, "B"), _CountingTable(3, "C")]

    class _CountingResult:
        document = _CountingDoc()

    class _CountingConverter:
        def convert(self, _path: str) -> _CountingResult:
            nonlocal convert_calls
            convert_calls += 1
            return _CountingResult()

    fake_mod.DocumentConverter = _CountingConverter  # type: ignore[attr-defined]
    monkeypatch.setattr(pdf_indexer, "is_docling_available", _count_avail)

    # Clear cached tables via force_refresh first, then slice with a fresh DB check.
    extracted = extract_page_tables(
        tmp_blobs, tmp_db, sha, [1, 2, 3], force_refresh=True, table_backend="auto"
    )
    assert avail_calls == 1
    assert convert_calls == 1
    assert [t.page_num for t in extracted] == [1, 2, 3]
    assert all(t.extractor == "docling" for t in extracted)

    # Verify slice_datasheet surfaces warning on uncached failure too.
    fake_mod.DocumentConverter = _CrashingConverter  # type: ignore[attr-defined]
    tmp_db.connection.execute("DELETE FROM datasheet_tables WHERE doc_sha256 = ?", (sha,))
    sliced_warn = slice_datasheet(
        tmp_db, tmp_blobs, sha, [1, 2, 3], render_png=False, table_backend="auto"
    )
    assert any("docling boom" in w for w in sliced_warn.warnings)


@pytest.mark.parametrize(
    "bad_body",
    [
        {
            "choices": [{"message": {"content": "[]"}}],
            "usage": {"prompt_tokens": "n/a", "completion_tokens": 10},
        },
        {
            "choices": [{"message": "oops"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
        {
            "choices": [{"message": {"content": "[]"}}],
            "usage": [1],
        },
    ],
)
def test_p1_2_malformed_provider_json_does_not_abort_batch(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    bad_body: dict[str, Any],
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "malformed.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:M1")

    call_idx = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _openai_response([_sample_verified_and_unverified_claims()[0]])
        return httpx.Response(200, json=bad_body)

    items = [
        EnrichRequestItem(
            target="M1",
            subject_key="vishay:M1",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
        EnrichRequestItem(
            target="M2",
            subject_key="vishay:M2",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
    ]
    report = run_enrich_batch(
        items,
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-secret-xyz"},
        transport=httpx.MockTransport(handler),
    )

    assert [r.status for r in report.results] == ["enriched", "error"]
    assert report.processed_count == 1
    assert report.tokens_used > 0
    assert report.results[1].error is not None
    assert "sk-secret-xyz" not in report.model_dump_json()

    # Direct extraction helper safely coerces malformed containers/tokens without raising.
    text, in_tok, out_tok = _extract_provider_text_and_usage(EnricherProvider.OPENAI, bad_body)
    assert isinstance(text, str)
    assert isinstance(in_tok, int) and in_tok >= 0
    assert isinstance(out_tok, int) and out_tok >= 0


def test_p1_2_invalid_url_backslash_tab_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_url in (
        "http://127.0.0.1:80\\evil.com/",
        "http://127.0.0.1\t:80/v1/chat/completions",
    ):
        with pytest.raises(EnricherConfigError):
            validate_endpoint_url(bad_url)

    epf_home = tmp_path / "epf_home_url"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    pdf_path = _make_mosfet_pdf(tmp_path / "url.pdf")
    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="vishay",
                manufacturer_display="Vishay",
                mpn_norm="URLPART",
                mpn_display="URLPART",
                base_electrical_key="vishay:URLPART",
                category="mosfets_bjts",
            )
        )
    assert (
        runner.invoke(
            test_app, ["datasheet", "fetch", str(pdf_path), "--mpn", "URLPART", "--json"]
        ).exit_code
        == 0
    )
    assert runner.invoke(test_app, ["datasheet", "index", "URLPART", "--json"]).exit_code == 0

    r_bad = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "URLPART",
            "--auto-enrich",
            "--provider",
            "local",
            "--endpoint",
            "http://127.0.0.1:80\\evil.com/",
            "--json",
        ],
    )
    assert r_bad.exit_code == 4
    assert json.loads(r_bad.stdout)["data"]["code"] == "ENRICHER_CONFIG_ERROR"


def test_p1_3_gemini_thinking_tokens_openrouter_cost_and_output_cap(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "billing.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:BILL1")

    # 1. Gemini thoughtsTokenCount=20000 triggers TOKEN_CAP_EXCEEDED.
    def gemini_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "[]"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": 50,
                    "thoughtsTokenCount": 20_000,
                },
            },
        )

    item = EnrichRequestItem(
        target="BILL1",
        subject_key="vishay:BILL1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )
    gem_report = run_enrich_batch(
        [item, item.model_copy(update={"target": "BILL2", "subject_key": "vishay:BILL2"})],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.GEMINI,
        budget=EnrichBudget(max_cost_usd=10.0, max_tokens=5_000),
        environ={"EPF_LLM_API_KEY": "sk-gem"},
        transport=httpx.MockTransport(gemini_handler),
    )
    assert gem_report.output_tokens == 20_050
    assert gem_report.tokens_used == 20_150
    assert gem_report.halted is True
    assert gem_report.halted_reason == "TOKEN_CAP_EXCEEDED"
    assert gem_report.skipped_count == 1

    # 2. OpenRouter usage.cost is honored directly.
    def openrouter_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "[]"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.042},
            },
        )

    or_report = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENROUTER,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=50_000,
            estimated_input_cost_per_1m=100.0,
            estimated_output_cost_per_1m=100.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-or"},
        transport=httpx.MockTransport(openrouter_handler),
    )
    assert or_report.cost_usd == pytest.approx(0.042)

    # 3. Every provider request body includes max-output field capped to remaining budget.
    provider_field_checks: tuple[tuple[EnricherProvider, Any], ...] = (
        (EnricherProvider.OPENAI, lambda p: p["max_tokens"]),
        (EnricherProvider.OPENROUTER, lambda p: p["max_tokens"]),
        (EnricherProvider.LOCAL, lambda p: p["max_tokens"]),
        (EnricherProvider.ANTHROPIC, lambda p: p["max_tokens"]),
        (EnricherProvider.GEMINI, lambda p: p["generationConfig"]["maxOutputTokens"]),
    )
    for prov, field_check in provider_field_checks:
        captured: list[dict[str, Any]] = []

        def cap_handler(
            req: httpx.Request,
            _p: EnricherProvider = prov,
            _cap: list[dict[str, Any]] = captured,
        ) -> httpx.Response:
            _cap.append(json.loads(req.content.decode("utf-8")))
            if _p == EnricherProvider.ANTHROPIC:
                return _anthropic_response([], input_tokens=50, output_tokens=20)
            if _p == EnricherProvider.GEMINI:
                return _gemini_response([], prompt_tokens=50, cand_tokens=20)
            return _openai_response([], prompt_tokens=50, comp_tokens=20)

        rep = run_enrich_batch(
            [item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=prov,
            budget=EnrichBudget(max_cost_usd=10.0, max_tokens=1_000),
            environ={} if prov == EnricherProvider.LOCAL else {"EPF_LLM_API_KEY": "sk-cap"},
            transport=httpx.MockTransport(cap_handler),
        )
        assert len(captured) == 1
        sent_cap = field_check(captured[0])
        assert isinstance(sent_cap, int)
        est_in = rep.results[0].estimated_input_tokens
        assert 1 <= sent_cap <= 1_000 - est_in

    # 4. Custom --model without explicit rates exits 2 on CLI.
    epf_home = tmp_path / "epf_home_rates"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="vishay",
                manufacturer_display="Vishay",
                mpn_norm="RATEPART",
                mpn_display="RATEPART",
                base_electrical_key="vishay:RATEPART",
                category="mosfets_bjts",
            )
        )
    assert (
        runner.invoke(
            test_app, ["datasheet", "fetch", str(pdf_path), "--mpn", "RATEPART", "--json"]
        ).exit_code
        == 0
    )
    assert runner.invoke(test_app, ["datasheet", "index", "RATEPART", "--json"]).exit_code == 0

    r_missing_rates = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "RATEPART",
            "--dry-run",
            "--provider",
            "openai",
            "--model",
            "gpt-4o-custom",
            "--json",
        ],
    )
    assert r_missing_rates.exit_code == 2
    assert json.loads(r_missing_rates.stdout)["data"]["code"] == "CUSTOM_MODEL_RATES_REQUIRED"

    r_with_rates = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "RATEPART",
            "--dry-run",
            "--provider",
            "openai",
            "--model",
            "gpt-4o-custom",
            "--input-cost-per-1m",
            "2.5",
            "--output-cost-per-1m",
            "10.0",
            "--json",
        ],
    )
    assert r_with_rates.exit_code == 0, r_with_rates.stdout


def test_p1_4_physics_invariant_drops_entire_pair_keeps_unrelated_siblings(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    page_text = (
        "Electrical Characteristics\n"
        "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max\n"
        "Operating temperature -40 C to +150 C\n"
    )
    pdf_path = _make_mosfet_pdf(tmp_path / "phys.pdf", page_text=page_text)
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:PHYS1")

    bad_pair_claims = [
        {
            "attr_key": "temp_min_c",
            "value_type": "scalar",
            "value_json": {"value": 150.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "temp_max_c",
            "value_type": "scalar",
            "value_json": {"value": -40.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.018, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8, "id_a": 1.0},
            "page_num": 1,
            "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
            "confidence": 0.9,
        },
    ]

    item = EnrichRequestItem(
        target="PHYS1",
        subject_key="vishay:PHYS1",
        attr_keys=["temp_min_c", "temp_max_c", "rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
        category_id="mosfets_bjts",
    )
    rep_bad = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-phys"},
        transport=httpx.MockTransport(lambda _req: _openai_response(bad_pair_claims)),
    )
    assert rep_bad.results[0].status == "enriched"
    groups = SpecService.get_specs("vishay:PHYS1", global_db=tmp_db)
    stored_attrs = {g.attr_key for g in groups}
    assert stored_attrs == {"rds_on_ohm"}
    assert any("temp_min_c" in w for w in rep_bad.results[0].warnings)
    assert any("temp_max_c" in w for w in rep_bad.results[0].warnings)

    # Subsequent valid quoted pair (-40, 150) succeeds cleanly.
    good_pair_claims = [
        {
            "attr_key": "temp_min_c",
            "value_type": "scalar",
            "value_json": {"value": -40.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "temp_max_c",
            "value_type": "scalar",
            "value_json": {"value": 150.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
    ]
    rep_good = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-phys"},
        transport=httpx.MockTransport(lambda _req: _openai_response(good_pair_claims)),
    )
    assert rep_good.results[0].status == "enriched"
    stored_after = {g.attr_key for g in SpecService.get_specs("vishay:PHYS1", global_db=tmp_db)}
    assert stored_after == {"rds_on_ohm", "temp_min_c", "temp_max_c"}

    # Single bad physics claim warns and is rejected (not stored).
    single_bad_item = EnrichRequestItem(
        target="PHYS2",
        subject_key="vishay:PHYS2",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )
    single_bad_claim = [
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": -1.0, "unit": "ohm"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
            "confidence": 0.9,
        }
    ]
    rep_single = run_enrich_batch(
        [single_bad_item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-phys"},
        transport=httpx.MockTransport(lambda _req: _openai_response(single_bad_claim)),
    )
    assert SpecService.get_specs("vishay:PHYS2", global_db=tmp_db) == []
    assert any("rds_on_ohm" in w for w in rep_single.results[0].warnings)

    # require_verified=True still raises into status="error".
    rep_strict = run_enrich_batch(
        [single_bad_item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        require_verified=True,
        environ={"EPF_LLM_API_KEY": "sk-phys"},
        transport=httpx.MockTransport(lambda _req: _openai_response(single_bad_claim)),
    )
    assert rep_strict.results[0].status == "error"
    assert rep_strict.results[0].error is not None
    assert "PHYSICS_INVARIANT_VIOLATION" in rep_strict.results[0].error


def test_bonus_project_db_scope_blocks_remote_send_even_with_default_item(
    tmp_path: Path,
) -> None:
    proj_dir = tmp_path / "proj" / ".epf"
    proj_dir.mkdir(parents=True)
    proj_blobs = BlobStore(proj_dir / "blobs")
    pdf_path = _make_mosfet_pdf(tmp_path / "proj_nda.pdf")
    with Database(proj_dir / "local.sqlite") as proj_db:
        proj_db.migrate()
        sha, _, _ = fetch_datasheet(pdf_path, proj_blobs, db=proj_db, scope=Scope.PROJECT)
        index_datasheet(proj_db, proj_blobs, sha, subject_key="nda:IMPLICIT", scope=Scope.PROJECT)

        called = False

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return _openai_response([])

        # Default EnrichRequestItem has scope=GLOBAL and is_custom_nda=False,
        # yet the project DB path must still trigger NdaRemoteSendError.
        with pytest.raises(NdaRemoteSendError):
            run_enrich_batch(
                [
                    EnrichRequestItem(
                        target="IMPLICIT",
                        subject_key="nda:IMPLICIT",
                        doc_sha256=sha,
                        page_nums=[1],
                    )
                ],
                db=proj_db,
                blobs=proj_blobs,
                provider=EnricherProvider.OPENAI,
                environ={"EPF_LLM_API_KEY": "sk-test"},
                transport=httpx.MockTransport(handler),
            )
        assert called is False


def test_r2_n1_output_token_cap_clamped_all_providers(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    pdf_path = _make_mosfet_pdf(tmp_path / "r2_n1_cap.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:CAP1")

    item = EnrichRequestItem(
        target="CAP1",
        subject_key="vishay:CAP1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )

    provider_field_checks: tuple[tuple[EnricherProvider, Any], ...] = (
        (EnricherProvider.OPENAI, lambda p: p["max_tokens"]),
        (EnricherProvider.OPENROUTER, lambda p: p["max_tokens"]),
        (EnricherProvider.LOCAL, lambda p: p["max_tokens"]),
        (EnricherProvider.ANTHROPIC, lambda p: p["max_tokens"]),
        (EnricherProvider.GEMINI, lambda p: p["generationConfig"]["maxOutputTokens"]),
    )

    assert DEFAULT_MAX_OUTPUT_TOKENS == 4096

    for prov, field_check in provider_field_checks:
        env = {} if prov == EnricherProvider.LOCAL else {"EPF_LLM_API_KEY": "sk-r2-cap"}

        # 1. Default budget (max_tokens=100_000): ALL 5 providers clamp to <= 4096.
        captured_default: list[dict[str, Any]] = []

        def default_handler(
            req: httpx.Request,
            _p: EnricherProvider = prov,
            _cap: list[dict[str, Any]] = captured_default,
        ) -> httpx.Response:
            _cap.append(json.loads(req.content.decode("utf-8")))
            if _p == EnricherProvider.ANTHROPIC:
                return _anthropic_response([], input_tokens=50, output_tokens=20)
            if _p == EnricherProvider.GEMINI:
                return _gemini_response([], prompt_tokens=50, cand_tokens=20)
            return _openai_response([], prompt_tokens=50, comp_tokens=20)

        rep_default = run_enrich_batch(
            [item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=prov,
            budget=EnrichBudget(),
            environ=env,
            transport=httpx.MockTransport(default_handler),
        )
        assert rep_default.processed_count == 1
        assert len(captured_default) == 1
        sent_default = field_check(captured_default[0])
        assert isinstance(sent_default, int)
        assert 1 <= sent_default <= DEFAULT_MAX_OUTPUT_TOKENS
        assert sent_default == DEFAULT_MAX_OUTPUT_TOKENS

        # 2. Tight remaining budget (max_tokens=500): ALL 5 providers send <= remaining_tokens.
        captured_tight: list[dict[str, Any]] = []

        def tight_handler(
            req: httpx.Request,
            _p: EnricherProvider = prov,
            _cap: list[dict[str, Any]] = captured_tight,
        ) -> httpx.Response:
            _cap.append(json.loads(req.content.decode("utf-8")))
            if _p == EnricherProvider.ANTHROPIC:
                return _anthropic_response([], input_tokens=50, output_tokens=20)
            if _p == EnricherProvider.GEMINI:
                return _gemini_response([], prompt_tokens=50, cand_tokens=20)
            return _openai_response([], prompt_tokens=50, comp_tokens=20)

        rep_tight = run_enrich_batch(
            [item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=prov,
            budget=EnrichBudget(max_cost_usd=10.0, max_tokens=500),
            environ=env,
            transport=httpx.MockTransport(tight_handler),
        )
        assert rep_tight.processed_count == 1
        assert len(captured_tight) == 1
        est_in = rep_tight.results[0].estimated_input_tokens
        remaining_tokens = 500 - est_in
        sent_tight = field_check(captured_tight[0])
        assert isinstance(sent_tight, int)
        assert 1 <= sent_tight <= remaining_tokens
        assert sent_tight < DEFAULT_MAX_OUTPUT_TOKENS

        # 3. Custom per-call cap overrides DEFAULT_MAX_OUTPUT_TOKENS across all providers.
        captured_custom: list[dict[str, Any]] = []

        def custom_handler(
            req: httpx.Request,
            _p: EnricherProvider = prov,
            _cap: list[dict[str, Any]] = captured_custom,
        ) -> httpx.Response:
            _cap.append(json.loads(req.content.decode("utf-8")))
            if _p == EnricherProvider.ANTHROPIC:
                return _anthropic_response([], input_tokens=50, output_tokens=20)
            if _p == EnricherProvider.GEMINI:
                return _gemini_response([], prompt_tokens=50, cand_tokens=20)
            return _openai_response([], prompt_tokens=50, comp_tokens=20)

        rep_custom = run_enrich_batch(
            [item],
            db=tmp_db,
            blobs=tmp_blobs,
            provider=prov,
            budget=EnrichBudget(max_tokens=100_000, max_output_tokens_per_call=1024),
            environ=env,
            transport=httpx.MockTransport(custom_handler),
        )
        assert rep_custom.processed_count == 1
        assert field_check(captured_custom[0]) == 1024


def test_r2_n2_mixed_non_physics_and_physics_violation_drops_pair_atomically(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    page_text = (
        "Electrical Characteristics\n"
        "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max\n"
        "VGS(th) = 0.75 V typical\n"
        "Operating temperature -40 C to +150 C\n"
    )
    pdf_path = _make_mosfet_pdf(tmp_path / "r2_n2_mixed.pdf", page_text=page_text)
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:MIXED1")

    mixed_claims = [
        {
            "attr_key": "temp_min_c",
            "value_type": "scalar",
            "value_json": {"value": 150.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "temp_max_c",
            "value_type": "scalar",
            "value_json": {"value": -40.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "vgs_th_v",
            "value_type": "scalar",
            "value_json": {"value": 0.75, "unit": "furlong"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "VGS(th) = 0.75 V typical",
            "confidence": 0.9,
        },
        {
            "attr_key": "rds_on_ohm",
            "value_type": "scalar",
            "value_json": {"value": 0.018, "unit": "ohm"},
            "conditions_json": {"vgs_v": 1.8, "id_a": 1.0},
            "page_num": 1,
            "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
            "confidence": 0.9,
        },
    ]

    item = EnrichRequestItem(
        target="MIXED1",
        subject_key="vishay:MIXED1",
        attr_keys=["temp_min_c", "temp_max_c", "vgs_th_v", "rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
        category_id="mosfets_bjts",
    )

    rep_mixed = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-r2-mixed"},
        transport=httpx.MockTransport(lambda _req: _openai_response(mixed_claims)),
    )
    assert rep_mixed.results[0].status == "enriched"
    stored_attrs = {g.attr_key for g in SpecService.get_specs("vishay:MIXED1", global_db=tmp_db)}
    # ONLY rds_on_ohm persisted; zero temp_* claims and no invalid-unit vgs_th_v persisted.
    assert stored_attrs == {"rds_on_ohm"}
    warns = rep_mixed.results[0].warnings
    assert any("vgs_th_v" in w and "INVALID_UNIT" in w for w in warns)
    assert any("temp_min_c" in w and "PHYSICS_INVARIANT_VIOLATION" in w for w in warns)
    assert any("temp_max_c" in w and "PHYSICS_INVARIANT_VIOLATION" in w for w in warns)
    assert "sk-r2-mixed" not in rep_mixed.model_dump_json()

    # Subsequent valid (-40, 150) pair is accepted cleanly because no inverted temp_min_c lingered.
    good_pair = [
        {
            "attr_key": "temp_min_c",
            "value_type": "scalar",
            "value_json": {"value": -40.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
        {
            "attr_key": "temp_max_c",
            "value_type": "scalar",
            "value_json": {"value": 150.0, "unit": "C"},
            "conditions_json": {},
            "page_num": 1,
            "verbatim_quote": "Operating temperature -40 C to +150 C",
            "confidence": 0.9,
        },
    ]
    rep_valid = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-r2-mixed"},
        transport=httpx.MockTransport(lambda _req: _openai_response(good_pair)),
    )
    assert rep_valid.results[0].status == "enriched"
    stored_after = {g.attr_key for g in SpecService.get_specs("vishay:MIXED1", global_db=tmp_db)}
    assert stored_after == {"rds_on_ohm", "temp_min_c", "temp_max_c"}

    # require_verified=True still raises into status="error" without persisting anything.
    strict_item = EnrichRequestItem(
        target="MIXED_STRICT",
        subject_key="vishay:MIXED_STRICT",
        attr_keys=["temp_min_c", "temp_max_c", "vgs_th_v", "rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
        category_id="mosfets_bjts",
    )
    rep_strict = run_enrich_batch(
        [strict_item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        require_verified=True,
        environ={"EPF_LLM_API_KEY": "sk-r2-mixed"},
        transport=httpx.MockTransport(lambda _req: _openai_response(mixed_claims)),
    )
    assert rep_strict.results[0].status == "error"
    assert rep_strict.results[0].error is not None
    assert "INVALID_UNIT" in rep_strict.results[0].error
    assert SpecService.get_specs("vishay:MIXED_STRICT", global_db=tmp_db) == []

    # Single bad non-physics claim with require_verified=False warns and persists nothing.
    single_unit_item = EnrichRequestItem(
        target="MIXED_SINGLE",
        subject_key="vishay:MIXED_SINGLE",
        attr_keys=["vgs_th_v"],
        doc_sha256=sha,
        page_nums=[1],
    )
    rep_single_unit = run_enrich_batch(
        [single_unit_item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-r2-mixed"},
        transport=httpx.MockTransport(lambda _req: _openai_response([mixed_claims[2]])),
    )
    assert rep_single_unit.results[0].status == "enriched"
    assert SpecService.get_specs("vishay:MIXED_SINGLE", global_db=tmp_db) == []
    assert any("vgs_th_v" in w and "INVALID_UNIT" in w for w in rep_single_unit.results[0].warnings)


def test_fu022_shape_err_charges_estimated_tokens_and_cost(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """FU-022: Malformed HTTP 200 (shape_err) charges est_in/est_out & est cost (0.0 for local)."""
    pdf_path = _make_mosfet_pdf(tmp_path / "shape_bill.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:SHAPE1")

    item = EnrichRequestItem(
        target="SHAPE1",
        subject_key="vishay:SHAPE1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )
    bad_shape_resp = {"choices": [{"message": "not-an-object"}], "usage": {"prompt_tokens": 1}}

    # Remote provider bills est_in + worst-case authorized max_output_tokens on bad 2xx.
    rep_remote = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=50_000,
            estimated_input_cost_per_1m=2.0,
            estimated_output_cost_per_1m=8.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-shape"},
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_shape_resp)),
    )
    res_remote = rep_remote.results[0]
    assert res_remote.status == "error"
    assert res_remote.input_tokens == res_remote.estimated_input_tokens
    assert res_remote.output_tokens == DEFAULT_MAX_OUTPUT_TOKENS
    assert res_remote.input_tokens > 0 and res_remote.output_tokens > 0
    expected_cost = (res_remote.estimated_input_tokens / 1_000_000.0) * 2.0 + (
        DEFAULT_MAX_OUTPUT_TOKENS / 1_000_000.0
    ) * 8.0
    assert res_remote.cost_usd == pytest.approx(expected_cost)
    assert rep_remote.tokens_used == res_remote.input_tokens + res_remote.output_tokens
    assert rep_remote.cost_usd == pytest.approx(expected_cost)

    # Local provider still bills worst-case output tokens, but USD cost is strictly 0.0.
    rep_local = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.LOCAL,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=50_000,
            estimated_input_cost_per_1m=2.0,
            estimated_output_cost_per_1m=8.0,
        ),
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_shape_resp)),
    )
    res_local = rep_local.results[0]
    assert res_local.status == "error"
    assert res_local.input_tokens == res_local.estimated_input_tokens
    assert res_local.output_tokens == DEFAULT_MAX_OUTPUT_TOKENS
    assert res_local.cost_usd == 0.0
    assert rep_local.cost_usd == 0.0

    # Tight cap where max_output_tokens < est_out never over-charges past budget or cap.
    rep_tight = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(
            max_cost_usd=1.0,
            max_tokens=500,
            max_output_tokens_per_call=100,
            estimated_input_cost_per_1m=2.0,
            estimated_output_cost_per_1m=8.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-shape"},
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_shape_resp)),
    )
    res_tight = rep_tight.results[0]
    assert res_tight.status == "error"
    assert res_tight.input_tokens + res_tight.output_tokens <= 500
    assert res_tight.output_tokens == 100
    assert res_tight.output_tokens == res_tight.estimated_output_tokens


def test_fu028_openai_max_completion_tokens_for_reasoning_and_gpt5_models() -> None:
    from epf.silicon_truth.enricher import _build_provider_request

    for model in ("o1", "o1-mini", "o3", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini"):
        _url, _hdr, payload = _build_provider_request(
            provider=EnricherProvider.OPENAI,
            model=model,
            url="https://api.openai.com/v1/chat/completions",
            system_prompt="sys",
            user_prompt="usr",
            page_png_b64={},
            secret=None,
            max_output_tokens=512,
        )
        assert payload["max_completion_tokens"] == 512
        assert "max_tokens" not in payload

    for prov, model in (
        (EnricherProvider.OPENAI, "gpt-4o-mini"),
        (EnricherProvider.OPENROUTER, "openai/o3-mini"),
        (EnricherProvider.LOCAL, "gpt-5"),
    ):
        _url, _hdr, payload = _build_provider_request(
            provider=prov,
            model=model,
            url="http://127.0.0.1:11434/v1/chat/completions",
            system_prompt="sys",
            user_prompt="usr",
            page_png_b64={},
            secret=None,
            max_output_tokens=512,
        )
        assert payload["max_tokens"] == 512
        assert "max_completion_tokens" not in payload


def test_fu022_cost_derived_output_cap_and_defensive_builder_clamp(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """FU-022: Derive max_output_tokens from USD cost cap; halt pre-call if unaffordable."""
    pdf_path = _make_mosfet_pdf(tmp_path / "cost_cap.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:CC1")

    item = EnrichRequestItem(
        target="CC1",
        subject_key="vishay:CC1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )

    # 1. Cost budget allows est_in + ~485 output tokens (far below 4096 and remaining_tokens).
    captured: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return _openai_response([], prompt_tokens=100, comp_tokens=50)

    rep = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(
            max_cost_usd=0.005,
            max_tokens=100_000,
            max_output_tokens_per_call=4096,
            estimated_input_cost_per_1m=1.0,
            estimated_output_cost_per_1m=10.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-cc"},
        transport=httpx.MockTransport(handler),
    )
    assert rep.halted is False
    assert len(captured) == 1
    est_in = rep.results[0].estimated_input_tokens
    expected_cap = int(((0.005 - (est_in / 1_000_000.0) * 1.0) * 1_000_000.0) / 10.0)
    assert captured[0]["max_tokens"] == expected_cap
    assert 256 <= captured[0]["max_tokens"] < DEFAULT_MAX_OUTPUT_TOKENS

    # 2. Remaining cost budget covers est_in ONLY (cannot cover minimal 1 output token) ->
    # halts pre-call with COST_CAP_EXCEEDED and zero HTTP calls.
    calls = 0

    def should_not_run(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _openai_response([])

    exact_in_only_usd = (est_in / 1_000_000.0) * 1.0
    rep_halt = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        budget=EnrichBudget(
            max_cost_usd=exact_in_only_usd,
            max_tokens=100_000,
            max_output_tokens_per_call=1,
            estimated_input_cost_per_1m=1.0,
            estimated_output_cost_per_1m=10.0,
        ),
        environ={"EPF_LLM_API_KEY": "sk-cc"},
        transport=httpx.MockTransport(should_not_run),
    )
    assert calls == 0
    assert rep_halt.halted is True
    assert rep_halt.halted_reason == "COST_CAP_EXCEEDED"
    assert rep_halt.skipped_count == 1

    # 3. Defensive clamp inside _build_provider_request caps explicit huge max_output_tokens.
    _u, _h, p_default = _build_provider_request(
        provider=EnricherProvider.OPENAI,
        model="gpt-4o-mini",
        url="https://api.openai.com/v1/chat/completions",
        system_prompt="sys",
        user_prompt="usr",
        page_png_b64={},
        secret=None,
        max_output_tokens=999_999,
    )
    assert p_default["max_tokens"] == DEFAULT_MAX_OUTPUT_TOKENS

    _u2, _h2, p_custom = _build_provider_request(
        provider=EnricherProvider.GEMINI,
        model="gemini-2.5-flash",
        url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        system_prompt="sys",
        user_prompt="usr",
        page_png_b64={},
        secret=None,
        max_output_tokens=999_999,
        max_output_tokens_per_call=768,
    )
    assert p_custom["generationConfig"]["maxOutputTokens"] == 768


def test_fu022_persist_unexpected_exception_isolated_and_fatal_never_swallowed(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FU-022: Non-SpecVerificationError persistence errors stay per-target & scrubbed."""
    pdf_path = _make_mosfet_pdf(tmp_path / "persist_err.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:PE1")

    items = [
        EnrichRequestItem(
            target="PE1",
            subject_key="vishay:PE1",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
        EnrichRequestItem(
            target="PE2",
            subject_key="vishay:PE2",
            attr_keys=["rds_on_ohm"],
            doc_sha256=sha,
            page_nums=[1],
        ),
    ]
    real_persist = enricher_mod._persist_verified_claims
    calls = 0

    def _flaky_persist(claims: Any, item: EnrichRequestItem, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if item.target == "PE1":
            raise RuntimeError("sqlite locked with sk-persist-secret and ?api_key=leakval")
        return real_persist(claims, item, **kwargs)

    monkeypatch.setattr(enricher_mod, "_persist_verified_claims", _flaky_persist)
    rep = run_enrich_batch(
        items,
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        environ={"EPF_LLM_API_KEY": "sk-persist-secret"},
        transport=httpx.MockTransport(
            lambda _req: _openai_response([_sample_verified_and_unverified_claims()[0]])
        ),
    )
    assert calls == 2
    assert [r.status for r in rep.results] == ["error", "enriched"]
    assert rep.results[0].error is not None
    assert "RuntimeError" in rep.results[0].error
    assert "sk-persist-secret" not in rep.model_dump_json()
    assert "leakval" not in rep.model_dump_json()
    assert SpecService.get_specs("vishay:PE2", global_db=tmp_db)

    # Fatal/guard exceptions must NEVER be swallowed.
    for fatal_exc in (
        KeyboardInterrupt(),
        NdaRemoteSendError("nda guard"),
        EnricherConfigError("bad cfg"),
    ):

        def _raise_fatal(
            _claims: Any, _item: EnrichRequestItem, _exc: BaseException = fatal_exc, **_kw: Any
        ) -> Any:
            raise _exc

        monkeypatch.setattr(enricher_mod, "_persist_verified_claims", _raise_fatal)
        with pytest.raises(type(fatal_exc)):
            run_enrich_batch(
                [items[0]],
                db=tmp_db,
                blobs=tmp_blobs,
                provider=EnricherProvider.OPENAI,
                environ={"EPF_LLM_API_KEY": "sk-persist-secret"},
                transport=httpx.MockTransport(
                    lambda _req: _openai_response([_sample_verified_and_unverified_claims()[0]])
                ),
            )


def test_fu022_endpoint_query_param_redaction_in_reports_errors_and_warnings(
    tmp_path: Path, tmp_db: Database, tmp_blobs: BlobStore
) -> None:
    """FU-022: Redact secret-like query params on endpoints in reports, errors, and warnings."""
    sensitive_url = (
        "https://proxy.example.test/v1/chat/completions"
        "?key=val1&api_key=val2&apikey=val3&token=val4"
        "&access_token=val5&client_secret=val6&version=2025"
    )
    redacted = redact_endpoint_url(sensitive_url)
    for leaked in ("val1", "val2", "val3", "val4", "val5", "val6"):
        assert leaked not in redacted
    assert "version=2025" in redacted
    assert "REDACTED" in redacted

    pdf_path = _make_mosfet_pdf(tmp_path / "redact.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:RED1")
    item = EnrichRequestItem(
        target="RED1",
        subject_key="vishay:RED1",
        attr_keys=["rds_on_ohm"],
        doc_sha256=sha,
        page_nums=[1],
    )

    def _error_handler(request: httpx.Request) -> httpx.Response:
        # Return 401 so httpx.HTTPStatusError embeds the full request URL.
        return httpx.Response(401, request=request, text="unauthorized")

    rep = run_enrich_batch(
        [item],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=EnricherProvider.OPENAI,
        endpoint=sensitive_url,
        environ={"EPF_LLM_API_KEY": "sk-header-secret"},
        transport=httpx.MockTransport(_error_handler),
    )
    dumped = rep.model_dump_json()
    for leaked in ("val1", "val2", "val3", "val4", "val5", "val6", "sk-header-secret"):
        assert leaked not in dumped
    assert "version=2025" in rep.endpoint
    assert "REDACTED" in rep.endpoint
    assert rep.results[0].status == "error"
    assert rep.results[0].error is not None and "REDACTED" in rep.results[0].error
    assert any("REDACTED" in w for w in rep.warnings)


@pytest.mark.parametrize("provider", list(EnricherProvider))
def test_fu022_png_multimodal_payloads_all_five_providers(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    provider: EnricherProvider,
) -> None:
    """FU-022: Rendered PNG bytes attach in the native VLM schema for all 5 providers."""
    pdf_path = _make_mosfet_pdf(tmp_path / f"vlm_{provider.value}.pdf")
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    index_datasheet(tmp_db, tmp_blobs, sha, subject_key="vishay:VLM1")

    png_bytes = render_pages_png_bytes(tmp_blobs, sha, [1], dpi=100)[1]
    png_b64 = base64.b64encode(png_bytes).decode("ascii")

    captured_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(req.content.decode("utf-8")))
        if provider == EnricherProvider.ANTHROPIC:
            return _anthropic_response([])
        if provider == EnricherProvider.GEMINI:
            return _gemini_response([])
        return _openai_response([])

    rep = run_enrich_batch(
        [
            EnrichRequestItem(
                target="VLM1",
                subject_key="vishay:VLM1",
                attr_keys=["rds_on_ohm"],
                doc_sha256=sha,
                page_nums=[1],
                page_png_b64={1: png_b64},
            )
        ],
        db=tmp_db,
        blobs=tmp_blobs,
        provider=provider,
        environ={} if provider == EnricherProvider.LOCAL else {"EPF_LLM_API_KEY": "sk-vlm"},
        transport=httpx.MockTransport(handler),
    )
    assert rep.processed_count == 1
    assert len(captured_payloads) == 1
    payload = captured_payloads[0]

    if provider in (EnricherProvider.OPENAI, EnricherProvider.OPENROUTER, EnricherProvider.LOCAL):
        user_content = payload["messages"][1]["content"]
        assert isinstance(user_content, list)
        img_parts = [p for p in user_content if p.get("type") == "image_url"]
        assert len(img_parts) == 1
        url_val = img_parts[0]["image_url"]["url"]
        assert url_val.startswith("data:image/png;base64,")
        decoded = base64.b64decode(url_val.split(",", 1)[1])
        assert decoded.startswith(b"\x89PNG\r\n\x1a\n")
    elif provider == EnricherProvider.ANTHROPIC:
        user_content = payload["messages"][0]["content"]
        img_parts = [p for p in user_content if p.get("type") == "image"]
        assert len(img_parts) == 1
        src = img_parts[0]["source"]
        assert src["type"] == "base64"
        assert src["media_type"] == "image/png"
        assert base64.b64decode(src["data"]).startswith(b"\x89PNG\r\n\x1a\n")
    else:
        parts = payload["contents"][0]["parts"]
        img_parts = [p for p in parts if "inline_data" in p]
        assert len(img_parts) == 1
        inline = img_parts[0]["inline_data"]
        assert inline["mime_type"] == "image/png"
        assert base64.b64decode(inline["data"]).startswith(b"\x89PNG\r\n\x1a\n")


def test_fu022_cli_options_include_png_max_output_tokens_help_and_mixed_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FU-022 CLI: --max-output-tokens, --include-png/--dpi, --endpoint help, mixed-scope."""
    epf_home = tmp_path / "epf_home_mixed"
    project_root = tmp_path / "proj_mixed"
    project_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.delenv("EPF_LLM_API_KEY", raising=False)

    test_app = typer.Typer()
    part_app = typer.Typer()
    test_app.add_typer(part_app, name="part")
    register_datasheet_commands(test_app, part_app)
    runner = CliRunner()

    # 1. --endpoint help clarifies localhost. trailing-dot rejection, and loopback rejects it.
    assert is_loopback_host("localhost.") is False
    r_help = runner.invoke(test_app, ["spec", "enrich", "--help"])
    assert r_help.exit_code == 0
    assert "localhost." in r_help.stdout

    # Seed one GLOBAL part and one PROJECT/NDA part.
    global_pdf = _make_mosfet_pdf(
        tmp_path / "global_part.pdf",
        page_text="Electrical Characteristics\nRDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max\n",
    )
    project_pdf = _make_mosfet_pdf(
        tmp_path / "project_part.pdf",
        page_text="Confidential NDA Spec\nRDS(on) VGS = 1.8 V, ID = 1.0 A: 12 mohm max\n",
    )

    with Database(epf_home / "kb.sqlite") as gdb:
        gdb.migrate()
        gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="vishay",
                manufacturer_display="Vishay",
                mpn_norm="GLOB_MOS",
                mpn_display="GLOB_MOS",
                base_electrical_key="vishay:GLOB_MOS",
                category="mosfets_bjts",
            )
        )
    assert (
        runner.invoke(
            test_app, ["datasheet", "fetch", str(global_pdf), "--mpn", "GLOB_MOS", "--json"]
        ).exit_code
        == 0
    )
    assert runner.invoke(test_app, ["datasheet", "index", "GLOB_MOS", "--json"]).exit_code == 0

    r_add_nda = runner.invoke(
        test_app,
        [
            "part",
            "add-custom",
            "--manufacturer",
            "SecretCo",
            "--mpn",
            "PROJ_NDA",
            "--datasheet",
            str(project_pdf),
            "--scope",
            "project",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_add_nda.exit_code == 0, r_add_nda.stdout

    # 2. Mixed-scope remote run WITHOUT --allow-remote-nda MUST fail NDA check across ALL items
    # BEFORE any HTTP call or DB write!
    called_remote = False
    orig_run_batch = enricher_mod.run_enrich_batch

    def _spy_remote(*args: Any, **kwargs: Any) -> Any:
        nonlocal called_remote
        called_remote = True
        return orig_run_batch(*args, **kwargs)

    monkeypatch.setattr("epf.cli.datasheet_cmd.run_enrich_batch", _spy_remote)
    r_mixed_blocked = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "GLOB_MOS",
            "PROJ_NDA",
            "--auto-enrich",
            "--provider",
            "openai",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_mixed_blocked.exit_code == 3
    assert json.loads(r_mixed_blocked.stdout)["data"]["code"] == "NDA_REMOTE_SEND_BLOCKED"
    assert called_remote is False

    # 3. --dry-run --include-png --dpi 120 --max-output-tokens 512: key-free, zero writes,
    # and image tokens reflected in estimate.
    monkeypatch.setattr("epf.cli.datasheet_cmd.run_enrich_batch", orig_run_batch)
    r_dry_no_png = runner.invoke(
        test_app,
        ["spec", "enrich", "GLOB_MOS", "--dry-run", "--max-output-tokens", "512", "--json"],
    )
    r_dry_png = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "GLOB_MOS",
            "--dry-run",
            "--include-png",
            "--dpi",
            "120",
            "--max-output-tokens",
            "512",
            "--json",
        ],
    )
    assert r_dry_no_png.exit_code == 0, r_dry_no_png.stdout
    assert r_dry_png.exit_code == 0, r_dry_png.stdout
    no_png_data = json.loads(r_dry_no_png.stdout)["data"]
    png_data = json.loads(r_dry_png.stdout)["data"]
    assert png_data["input_tokens"] - no_png_data["input_tokens"] >= 850

    # 4. Mixed-scope batch via loopback local provider with --include-png --dpi 120
    # --max-output-tokens 600 dispatches global -> kb.sqlite and project -> .epf/local.sqlite.
    captured_reqs: list[dict[str, Any]] = []

    def _mock_local_transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_reqs.append(body)
        user_msg = body["messages"][1]["content"]
        text_part = user_msg[0]["text"] if isinstance(user_msg, list) else user_msg
        if "PROJ_NDA" in text_part:
            return _openai_response(
                [
                    {
                        "attr_key": "rds_on_ohm",
                        "value_type": "scalar",
                        "value_json": {"value": 0.012, "unit": "ohm"},
                        "conditions_json": {"vgs_v": 1.8, "id_a": 1.0},
                        "page_num": 1,
                        "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 12 mohm max",
                        "confidence": 0.9,
                    }
                ]
            )
        return _openai_response(
            [
                {
                    "attr_key": "rds_on_ohm",
                    "value_type": "scalar",
                    "value_json": {"value": 0.018, "unit": "ohm"},
                    "conditions_json": {"vgs_v": 1.8, "id_a": 1.0},
                    "page_num": 1,
                    "verbatim_quote": "RDS(on) VGS = 1.8 V, ID = 1.0 A: 18 mohm max",
                    "confidence": 0.9,
                }
            ]
        )

    def _wrapped_run_batch(*args: Any, **kwargs: Any) -> Any:
        kwargs["transport"] = httpx.MockTransport(_mock_local_transport)
        return orig_run_batch(*args, **kwargs)

    monkeypatch.setattr("epf.cli.datasheet_cmd.run_enrich_batch", _wrapped_run_batch)
    r_mixed_ok = runner.invoke(
        test_app,
        [
            "spec",
            "enrich",
            "GLOB_MOS",
            "PROJ_NDA",
            "--auto-enrich",
            "--provider",
            "local",
            "--include-png",
            "--dpi",
            "120",
            "--max-output-tokens",
            "600",
            "--project-root",
            str(project_root),
            "--json",
        ],
    )
    assert r_mixed_ok.exit_code == 0, r_mixed_ok.stdout
    mixed_data = json.loads(r_mixed_ok.stdout)["data"]
    assert mixed_data["processed_count"] == 2
    assert [r["scope"] for r in mixed_data["results"]] == ["global", "project"]
    assert all(r["verified_count"] == 1 for r in mixed_data["results"])
    assert len(captured_reqs) == 2
    for req_body in captured_reqs:
        assert req_body["max_tokens"] == 600
        parts = req_body["messages"][1]["content"]
        assert isinstance(parts, list)
        assert any(
            p.get("type") == "image_url"
            and p["image_url"]["url"].startswith("data:image/png;base64,")
            for p in parts
        )

    # Verify strict DB isolation: global claim in kb.sqlite, project claim in local.sqlite.
    with (
        Database(epf_home / "kb.sqlite", read_only=True) as gdb,
        Database(project_root / ".epf" / "local.sqlite", read_only=True) as pdb,
    ):
        g_glob = SpecService.get_specs("vishay:GLOB_MOS", global_db=gdb)
        g_proj_in_glob = SpecService.get_specs("secretco:PROJ_NDA", global_db=gdb)
        p_proj = SpecService.get_specs("secretco:PROJ_NDA", global_db=None, project_db=pdb)
        p_glob_in_proj = SpecService.get_specs("vishay:GLOB_MOS", global_db=None, project_db=pdb)
        assert len(g_glob) == 1
        assert g_glob[0].effective_claim is not None
        assert g_glob[0].effective_claim.value_json["value"] == pytest.approx(0.018)
        assert g_proj_in_glob == []
        assert len(p_proj) == 1
        assert p_proj[0].effective_claim is not None
        assert p_proj[0].effective_claim.value_json["value"] == pytest.approx(0.012)
        assert p_glob_in_proj == []


def test_fu023_docling_provless_guard_and_private_0700_tempdir(
    tmp_path: Path,
    tmp_blobs: BlobStore,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FU-023: Prov-less Docling tables do not duplicate across pages; tempdir is 0700."""
    pdf_path = _make_multipage_pdf(tmp_path / "provless.pdf", page_count=3)
    sha, _, _ = fetch_datasheet(pdf_path, tmp_blobs, db=tmp_db)
    pdf_bytes = tmp_blobs.read_bytes(sha)

    observed_dirs: list[tuple[Path, int, int]] = []

    class _Cell:
        def __init__(self, text: str) -> None:
            self.text = text

    class _Data:
        def __init__(self, grid: list[list[str]]) -> None:
            self.grid = [[_Cell(c) for c in row] for row in grid]

    class _Prov:
        def __init__(self, page_no: int) -> None:
            self.page_no = page_no
            self.bbox = None

    class _Table:
        def __init__(self, prov: list[Any], grid: list[list[str]]) -> None:
            self.prov = prov
            self.data = _Data(grid)

    class _Doc:
        def __init__(self) -> None:
            self.tables = [
                _Table([], [["Unattributed", "Value"], ["Row1", "1"]]),
                _Table([_Prov(2)], [["Attributed", "Value"], ["Row2", "2"]]),
            ]

    class _Result:
        document = _Doc()

    class _InspectingConverter:
        def convert(self, path: str) -> _Result:
            p = Path(path)
            dir_mode = stat.S_IMODE(os.stat(p.parent).st_mode)
            file_mode = stat.S_IMODE(os.stat(p).st_mode)
            observed_dirs.append((p.parent, dir_mode, file_mode))
            return _Result()

    fake_pkg = types.ModuleType("docling")
    fake_mod = types.ModuleType("docling.document_converter")
    fake_mod.DocumentConverter = _InspectingConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_mod)

    # 1. Multi-page request [1, 2, 3]: prov-less table is NOT duplicated; skipped with warning.
    warns: list[str] = []
    by_page = extract_tables_with_docling_pages(
        pdf_bytes, sha, [1, 2, 3], total_pages=3, warnings_out=warns
    )
    assert by_page[1] == []
    assert len(by_page[2]) == 1
    assert by_page[2][0].headers == ["Attributed", "Value"]
    assert by_page[3] == []
    assert len(warns) == 1
    assert "provenance" in warns[0].lower()

    # Temp dir had 0700 permissions, file had 0600, and directory was cleaned up on exit.
    assert len(observed_dirs) == 1
    tmpdir_path, dir_mode, file_mode = observed_dirs[0]
    assert dir_mode == 0o700
    assert file_mode == 0o600
    assert not tmpdir_path.exists()

    # 2. Single-page PDF (total_pages=1, request [1]): prov-less table assigns cleanly to page 1.
    warns_single: list[str] = []
    single_by_page = extract_tables_with_docling_pages(
        pdf_bytes, sha, [1], total_pages=1, warnings_out=warns_single
    )
    assert len(single_by_page[1]) == 1
    assert single_by_page[1][0].headers == ["Unattributed", "Value"]
    assert warns_single == []
