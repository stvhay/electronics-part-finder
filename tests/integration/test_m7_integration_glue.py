"""Integration glue tests for wired M7a/M7b/M7c CLIs, providers, and import safety."""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from typer.testing import CliRunner

from epf.cli.main import app
from epf.core.config import EpfConfig
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    Scope,
    SourceTier,
)
from epf.sourcing import (
    ARROW_PROVIDER,
    FARNELL_PROVIDER,
    LIVE_PROVIDER_SOURCES,
    NEXAR_PROVIDER,
    VALID_SOURCES,
    ArrowAdapter,
    FarnellAdapter,
    MissingCredentialsError,
    NexarAdapter,
    PartCandidate,
    PartDetailsResult,
    PartNotFoundError,
    ProviderAdapter,
    SearchRequest,
    SearchResult,
)
from epf.sourcing.query import get_part_with_fallback, search_parts
from epf.sourcing.service import build_live_providers, close_providers

runner = CliRunner()

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TDK_CSV = _REPO_ROOT / "tests" / "fixtures" / "curves" / "tdk_c1005x5r1a106m_dc_bias.csv"


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "epf_home"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.toml"
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.setenv("EPF_HOME", str(data_dir))
    for var in (
        "EPF_DIGIKEY_CLIENT_ID",
        "EPF_DIGIKEY_CLIENT_SECRET",
        "EPF_MOUSER_API_KEY",
        "EPF_ARROW_API_LOGIN",
        "EPF_ARROW_API_KEY",
        "EPF_NEXAR_CLIENT_ID",
        "EPF_NEXAR_CLIENT_SECRET",
        "EPF_FARNELL_API_KEY",
        "EPF_LLM_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "0")
    return cfg_path, data_dir


def test_root_cli_exposes_all_m7_commands_and_flags() -> None:
    """Root epf entrypoint exposes curve, model, spec enrich, collateral, pack & table-backend."""
    for argv in (
        ["curve", "--help"],
        ["model", "--help"],
        ["spec", "enrich", "--help"],
        ["collateral", "--help"],
        ["pack", "--help"],
        ["datasheet", "slice", "--help"],
    ):
        res = runner.invoke(app, argv)
        assert res.exit_code == 0, f"{argv} failed: {res.stdout}"
        if argv == ["datasheet", "slice", "--help"]:
            assert "--table-backend" in res.stdout


def test_fresh_process_collateral_cmd_import_has_no_cycle() -> None:
    """Fresh Python process imports collateral_cmd, collateral, and bom.audit without cycles."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import epf.cli.collateral_cmd; import epf.silicon_truth.collateral; "
            "import epf.bom.audit",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"


def test_extended_sources_wired_and_lazy_deferred_on_tier0_hit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """VALID_SOURCES, build_live_providers, Nexar token cache, and Tier-0 lazy deferral work."""
    _cfg_path, epf_home = _isolate_env(monkeypatch, tmp_path)
    assert frozenset({"digikey", "mouser", "arrow", "nexar", "farnell"}) == LIVE_PROVIDER_SOURCES
    assert (
        frozenset(
            {"auto", "local", "jlcpcb", "lcsc", "digikey", "mouser", "arrow", "nexar", "farnell"}
        )
        == VALID_SOURCES
    )

    db_path = epf_home / "kb.sqlite"
    with Database(db_path) as db:
        db.migrate()
        cfg = EpfConfig(epf_home=epf_home)

        # Unconfigured auto skips all live providers cleanly.
        assert build_live_providers(db, cfg, epf_home, source="auto") == []

        # Explicitly requesting unconfigured extended providers raises MissingCredentialsError.
        for src in (ARROW_PROVIDER, NEXAR_PROVIDER, FARNELL_PROVIDER):
            with pytest.raises(MissingCredentialsError):
                build_live_providers(db, cfg, epf_home, source=src)

        # Configuring all 3 extended providers wires them in primary-first order.
        monkeypatch.setenv("EPF_ARROW_API_LOGIN", "login-demo")
        monkeypatch.setenv("EPF_ARROW_API_KEY", "key-demo")
        monkeypatch.setenv("EPF_NEXAR_CLIENT_ID", "cid-demo")
        monkeypatch.setenv("EPF_NEXAR_CLIENT_SECRET", "csec-demo")
        monkeypatch.setenv("EPF_FARNELL_API_KEY", "fnl-demo")

        auto_provs = build_live_providers(db, cfg, epf_home, source="auto")
        try:
            assert [p.provider_name for p in auto_provs] == ["arrow", "nexar", "farnell"]
            assert isinstance(auto_provs[0], ArrowAdapter)
            assert isinstance(auto_provs[1], NexarAdapter)
            assert isinstance(auto_provs[2], FarnellAdapter)
            assert auto_provs[1].token_cache_path == epf_home / ".nexar_token.json"
        finally:
            close_providers(auto_provs)

        farnell_first = build_live_providers(db, cfg, epf_home, source="farnell")
        try:
            assert [p.provider_name for p in farnell_first] == ["farnell", "arrow", "nexar"]
        finally:
            close_providers(farnell_first)

        # Tier-0 local hit under source="auto" must defer provider_factory completely.
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="texas_instruments",
                manufacturer_display="Texas Instruments",
                mpn_norm="TPS62840YBGR",
                mpn_display="TPS62840YBGR",
                base_electrical_key="texas_instruments:TPS62840YBGR",
                category="buck_converters",
                package_code="DSBGA-8",
                scope=Scope.GLOBAL,
            )
        )

        factory_calls = 0

        def _counting_factory() -> list[ProviderAdapter]:
            nonlocal factory_calls
            factory_calls += 1

            class _StubProvider:
                provider_name = "arrow"

                def search(self, request: SearchRequest) -> SearchResult:
                    return SearchResult(provider="arrow", candidates=[])

                def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
                    raise PartNotFoundError("arrow", mpn_or_sku)

                def get_pricing_stock(self, mpns_or_skus: list[str]) -> object:
                    raise AssertionError("unexpected pricing call")

                def get_substitutions(self, mpn_or_sku: str) -> object:
                    raise AssertionError("unexpected sub call")

                def rate_limit_status(self) -> object:
                    raise AssertionError("unexpected quota call")

                def close(self) -> None:
                    pass

            return [_StubProvider()]  # type: ignore[list-item]

        auto_resp = search_parts(
            db,
            query="TPS62840YBGR",
            source="auto",
            provider_factory=_counting_factory,
        )
        assert len(auto_resp.candidates) == 1
        assert factory_calls == 0

        # Explicit source="arrow" still triggers the live provider factory on search & get.
        _ = search_parts(
            db,
            query="TPS62840YBGR",
            source="arrow",
            provider_factory=_counting_factory,
        )
        assert factory_calls == 1

        _ = get_part_with_fallback(
            db,
            "TPS62840YBGR",
            source="arrow",
            provider_factory=_counting_factory,
        )
        assert factory_calls == 2
        assert isinstance(PartCandidate, type)


def test_root_cli_end_to_end_m7_smoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Smoke curve import (Option A), collateral add/list, pack export/verify & spec enrich."""
    _isolate_env(monkeypatch, tmp_path)

    r_init = runner.invoke(app, ["config", "init", "--json"])
    assert r_init.exit_code == 0, r_init.stdout
    assert json.loads(r_init.stdout)["data"]["schema_version"] == 4

    # 1. Curve import without --source-vendor stays datasheet_llm_unverified (Option A).
    r_curve_unv = runner.invoke(
        app,
        [
            "curve",
            "import",
            "tdk:C1005X5R1A106M050BC",
            "--type",
            "dc_bias_cap_vs_v",
            "--file",
            str(_TDK_CSV),
            "--package",
            "0402",
            "--json",
        ],
    )
    assert r_curve_unv.exit_code == 0, r_curve_unv.stdout
    unv_curve = json.loads(r_curve_unv.stdout)["data"]
    assert unv_curve["source_tier"] == SourceTier.DATASHEET_LLM_UNVERIFIED.value
    assert unv_curve["source_vendor"] is None

    # With explicit --source-vendor it promotes to manufacturer_structured.
    r_curve_ver = runner.invoke(
        app,
        [
            "curve",
            "import",
            "tdk:C1005X5R1A106M050BC",
            "--type",
            "dc_bias_cap_vs_v",
            "--file",
            str(_TDK_CSV),
            "--package",
            "0402",
            "--source-vendor",
            "tdk",
            "--json",
        ],
    )
    assert r_curve_ver.exit_code == 0, r_curve_ver.stdout
    ver_curve = json.loads(r_curve_ver.stdout)["data"]
    assert ver_curve["source_tier"] == SourceTier.MANUFACTURER_STRUCTURED.value
    assert ver_curve["source_vendor"] == "tdk"

    # 2. Collateral add / list through root app.
    r_col_add = runner.invoke(
        app,
        [
            "collateral",
            "add",
            "TI:TPS62840YBGR",
            "--type",
            "errata",
            "--doc-code",
            "SLVA-DEMO",
            "--title",
            "Startup timing advisory",
            "--severity",
            "critical",
            "--json",
        ],
    )
    assert r_col_add.exit_code == 0, r_col_add.stdout

    r_col_list = runner.invoke(
        app,
        ["collateral", "list", "TI:TPS62840YBGR", "--json"],
    )
    assert r_col_list.exit_code == 0, r_col_list.stdout
    assert json.loads(r_col_list.stdout)["data"]["count"] == 1

    # 3. Pack export / verify through root app.
    pack_path = tmp_path / "demo_pack.tar.gz"
    r_pack_exp = runner.invoke(
        app,
        ["pack", "export", "--out", str(pack_path), "--json"],
    )
    assert r_pack_exp.exit_code == 0, r_pack_exp.stdout
    assert pack_path.is_file()

    r_pack_ver = runner.invoke(
        app,
        ["pack", "verify", str(pack_path), "--json"],
    )
    assert r_pack_ver.exit_code == 0, r_pack_ver.stdout
    assert json.loads(r_pack_ver.stdout)["ok"] is True

    # Inspect exported pack.json: curve engineering metadata preserved, source_filename stripped.
    with tarfile.open(pack_path, "r:gz") as tf:
        pack_member = tf.extractfile("pack.json")
        assert pack_member is not None
        pack_payload = json.loads(pack_member.read().decode("utf-8"))
    exported_curves = pack_payload["behavioral_curves"]
    assert len(exported_curves) >= 1
    assert any(c["metadata_json"].get("csv_format") == "tdk" for c in exported_curves)
    assert all("source_filename" not in c["metadata_json"] for c in exported_curves)

    # Import exported pack into a fresh EPF_HOME.
    fresh_home = tmp_path / "fresh_epf_home"
    fresh_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EPF_HOME", str(fresh_home))
    r_fresh_init = runner.invoke(app, ["config", "init", "--json"])
    assert r_fresh_init.exit_code == 0, r_fresh_init.stdout
    r_pack_imp = runner.invoke(app, ["pack", "import", str(pack_path), "--json"])
    assert r_pack_imp.exit_code == 0, r_pack_imp.stdout
    assert json.loads(r_pack_imp.stdout)["data"]["imported"]["behavioral_curves"] >= 1

    # Restore original EPF_HOME for step 4.
    monkeypatch.setenv("EPF_HOME", str(tmp_path / "epf_home"))

    # 4. Datasheet fetch/index + spec enrich --dry-run (no API key required).
    with Database(tmp_path / "epf_home" / "kb.sqlite") as db:
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="demo_semi",
                manufacturer_display="Demo Semi",
                mpn_norm="DEMO-MOSFET",
                mpn_display="DEMO-MOSFET",
                base_electrical_key="demo_semi:DEMO-MOSFET",
                category="mosfets_bjts",
                package_code="SOT-23",
                scope=Scope.GLOBAL,
            )
        )
    pdf_path = tmp_path / "demo_ds.pdf"
    opener: Any = pymupdf.open
    doc = opener()
    page = doc.new_page()
    page.insert_text((72, 72), "DEMO-MOSFET RDS(on) = 0.045 Ohm at VGS = 1.8 V")
    doc.save(pdf_path)
    doc.close()

    r_fetch = runner.invoke(
        app, ["datasheet", "fetch", str(pdf_path), "--mpn", "DEMO-MOSFET", "--json"]
    )
    assert r_fetch.exit_code == 0, r_fetch.stdout
    r_idx = runner.invoke(app, ["datasheet", "index", "DEMO-MOSFET", "--json"])
    assert r_idx.exit_code == 0, r_idx.stdout

    r_enrich = runner.invoke(
        app,
        ["spec", "enrich", "DEMO-MOSFET", "--attr", "rds_on_ohm", "--dry-run", "--json"],
    )
    assert r_enrich.exit_code == 0, r_enrich.stdout
    enrich_data = json.loads(r_enrich.stdout)["data"]
    assert enrich_data["dry_run"] is True
    assert enrich_data["processed_count"] == 1
    assert enrich_data["tokens_used"] > 0


def test_fu026_part_alternates_help_lists_all_nine_sources() -> None:
    """`epf part alternates --help` lists all 9 supported sourcing values."""
    res = runner.invoke(app, ["part", "alternates", "--help"])
    assert res.exit_code == 0, res.stdout
    # Collapse Rich wrapping whitespace so line breaks don't split the help phrase.
    normalized = " ".join(res.stdout.split())
    for src in (
        "auto",
        "local",
        "jlcpcb",
        "lcsc",
        "digikey",
        "mouser",
        "arrow",
        "nexar",
        "farnell",
    ):
        assert src in normalized, f"missing source {src!r} in help: {normalized}"


def test_fu026_build_live_providers_closes_all_adapters_on_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MissingCredentialsError and RuntimeError close current and previously opened adapters."""
    from epf.sourcing import service as service_mod

    _cfg_path, epf_home = _isolate_env(monkeypatch, tmp_path)
    cfg = EpfConfig(epf_home=epf_home)

    provider_specs = [
        ("digikey", "DigiKeyAdapter", "_resolve_credentials"),
        ("mouser", "MouserAdapter", "_resolve_api_key"),
        ("arrow", "ArrowAdapter", "_resolve_credentials"),
        ("nexar", "NexarAdapter", "_resolve_credentials"),
        ("farnell", "FarnellAdapter", "_resolve_api_key"),
    ]

    with Database(epf_home / "kb.sqlite") as db:
        db.migrate()

        for fail_idx, (fail_name, _cls_name, _meth_name) in enumerate(provider_specs):
            for exc_kind in ("missing", "runtime"):
                events: list[str] = []

                def _make_fake(
                    name: str,
                    meth: str,
                    should_fail: bool,
                    kind: str,
                    event_log: list[str],
                ) -> type:
                    class _FakeAdapter:
                        provider_name = name

                        def __init__(self, *args: object, **kwargs: object) -> None:
                            event_log.append(f"init:{name}")

                        def _resolve(self) -> None:
                            if should_fail:
                                if kind == "missing":
                                    raise MissingCredentialsError(name, f"missing {name}")
                                raise RuntimeError(f"boom {name}")

                        def close(self) -> None:
                            event_log.append(f"close:{name}")

                    setattr(_FakeAdapter, meth, _FakeAdapter._resolve)
                    return _FakeAdapter

                for idx, (pname, cls_name, meth_name) in enumerate(provider_specs):
                    monkeypatch.setattr(
                        service_mod,
                        cls_name,
                        _make_fake(pname, meth_name, idx == fail_idx, exc_kind, events),
                    )

                if exc_kind == "missing":
                    # In auto mode, MissingCredentialsError closes ONLY the failing adapter
                    # and skips it while keeping the remaining healthy adapters open.
                    provs = build_live_providers(db, cfg, epf_home, source="auto")
                    try:
                        assert f"close:{fail_name}" in events
                        assert [p.provider_name for p in provs] == [
                            n for n, _c, _m in provider_specs if n != fail_name
                        ]
                    finally:
                        close_providers(provs)

                    # In explicit mode, MissingCredentialsError closes the failing adapter
                    # and propagates cleanly.
                    events.clear()
                    with pytest.raises(MissingCredentialsError):
                        build_live_providers(db, cfg, epf_home, source=fail_name)
                    assert events == [f"init:{fail_name}", f"close:{fail_name}"]
                else:
                    # Unexpected RuntimeError MUST close the failing adapter AND all
                    # previously constructed adapters (both auto and explicit modes).
                    with pytest.raises(RuntimeError, match=f"boom {fail_name}"):
                        build_live_providers(db, cfg, epf_home, source="auto")
                    expected_opened = [n for n, _c, _m in provider_specs[: fail_idx + 1]]
                    closed = [e.split(":", 1)[1] for e in events if e.startswith("close:")]
                    assert set(closed) == set(expected_opened)
                    assert len(closed) == len(expected_opened)

                    events.clear()
                    with pytest.raises(RuntimeError, match=f"boom {fail_name}"):
                        build_live_providers(db, cfg, epf_home, source=fail_name)
                    assert events == [f"init:{fail_name}", f"close:{fail_name}"]
