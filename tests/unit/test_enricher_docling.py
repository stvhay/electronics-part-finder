"""Unit tests for Tier-3 pluggable batch LLM/VLM enricher, lazy Docling backend, and CLI."""

from __future__ import annotations

import json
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
from epf.silicon_truth import pdf_indexer
from epf.silicon_truth.docling_backend import (
    DOCLING_INSTALL_HINT,
    DoclingNotAvailableError,
    extract_tables_with_docling,
)
from epf.silicon_truth.enricher import (
    EnrichBudget,
    EnricherConfigError,
    EnricherProvider,
    EnrichRequestItem,
    NdaRemoteSendError,
    is_loopback_host,
    run_enrich_batch,
    validate_endpoint_url,
)
from epf.silicon_truth.pdf_indexer import (
    extract_page_tables,
    fetch_datasheet,
    index_datasheet,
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
