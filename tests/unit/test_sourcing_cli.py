"""CLI tests for epf search, part get, part compare, and config quota."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import orjson
import pytest
import typer
from typer.testing import CliRunner

from epf.cli.sourcing_cmd import register_sourcing_commands
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    ExitCode,
    LifecycleStatus,
    PackagingType,
    PriceBreak,
    QuotaEntry,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.sourcing.quota import RateLimitBudgeter, next_utc_midnight

runner = CliRunner()


def _build_test_app() -> typer.Typer:
    root = typer.Typer(name="epf", no_args_is_help=True)
    cfg = typer.Typer(name="config", no_args_is_help=True)
    root.add_typer(cfg, name="config")
    register_sourcing_commands(root, cfg)
    return root


def _seed_kb(home_path: Path) -> None:
    db_path = home_path / "kb.sqlite"
    with Database(db_path) as db:
        db.migrate()
        p1 = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata Electronics",
                mpn_norm="GRM155R60J106ME15D",
                mpn_display="GRM155R60J106ME15D",
                base_electrical_key="murata:GRM155R60J106ME15",
                category="capacitors",
                lifecycle_status=LifecycleStatus.ACTIVE,
                package_code="0402_1005M",
                max_height_m=0.00065,
                primary_datasheet_url="https://example.com/grm15.pdf",
            )
        )
        db.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="490-GRM155R60J106ME15DCT-ND",
                part_id=p1.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=12000,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.09"))],
            )
        )
        db.insert_claim(
            SpecClaim(
                subject_key=p1.base_electrical_key,
                package_code=p1.package_code,
                attr_key="capacitance_f",
                value_type=ValueType.SCALAR,
                value_json={"value": 1e-5, "unit": "F"},
                source_tier=SourceTier.DISTRIBUTOR_API,
                source_ref=SourceRef(provider="digikey"),
                extractor_id="digikey-v4",
            )
        )
        db.insert_claim(
            SpecClaim(
                subject_key=p1.base_electrical_key,
                package_code=p1.package_code,
                attr_key="max_height_m",
                value_type=ValueType.SCALAR,
                value_json={"value": 0.00065, "unit": "m"},
                source_tier=SourceTier.DATASHEET_VERIFIED,
                source_ref=SourceRef(source_doc_sha256="c" * 64, page_num=1),
                verbatim_quote="T: 0.65mm max",
                extractor_id="agent-tier2",
            )
        )

        p2 = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata Electronics",
                mpn_norm="GRM155R60J106ME05D",
                mpn_display="GRM155R60J106ME05D",
                base_electrical_key="murata:GRM155R60J106ME05",
                category="capacitors",
                lifecycle_status=LifecycleStatus.ACTIVE,
                package_code="0402_1005M",
                max_height_m=0.00070,
            )
        )
        db.upsert_offer(
            DistributorOffer(
                provider="digikey",
                distributor_sku="490-GRM155R60J106ME05DCT-ND",
                part_id=p2.part_id,
                packaging_type=PackagingType.CT,
                stock_qty=6585072,
                price_breaks=[PriceBreak(qty=1, unit_price=Decimal("0.10"))],
            )
        )
        db.insert_claim(
            SpecClaim(
                subject_key=p2.base_electrical_key,
                package_code=p2.package_code,
                attr_key="capacitance_f",
                value_type=ValueType.SCALAR,
                value_json={"value": 1e-5, "unit": "F"},
                source_tier=SourceTier.DISTRIBUTOR_API,
                source_ref=SourceRef(provider="digikey"),
                extractor_id="digikey-v4",
            )
        )

        now = datetime.now(UTC)
        budgeter = RateLimitBudgeter(db)
        budgeter.set_quota(
            "digikey",
            QuotaEntry(remaining_day=842, limit_day=1000, reset_at=next_utc_midnight(now)),
        )


def test_cli_search_part_get_compare_and_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path)
    _seed_kb(home)

    app = _build_test_app()

    # 1. epf search with typed SI filter + --fields projection
    res = runner.invoke(
        app,
        [
            "search",
            "--category",
            "capacitors",
            "--where",
            "max_height_m <= 0.65mm",
            "--where",
            "capacitance_f >= 10uF",
            "--source",
            "local",
            "--fields",
            "mpn,verdict,stock_qty",
            "--json",
        ],
    )
    assert res.exit_code == int(ExitCode.OK)
    payload = orjson.loads(res.output)
    assert payload["ok"] is True
    assert payload["data"]["passed_count"] == 1
    assert payload["data"]["failed_count"] == 1
    assert payload["data"]["results"] == [
        {"mpn": "GRM155R60J106ME15D", "verdict": "PASS", "stock_qty": 12000}
    ]
    assert payload["meta"]["quota"]["digikey"]["remaining_day"] == 842

    # 2. epf part get (without --raw -> no raw_payload emitted)
    get_res = runner.invoke(
        app, ["part", "get", "GRM155R60J106ME15D", "--source", "local", "--json"]
    )
    assert get_res.exit_code == int(ExitCode.OK)
    get_payload = orjson.loads(get_res.output)
    assert get_payload["ok"] is True
    assert get_payload["data"]["part"]["mpn_norm"] == "GRM155R60J106ME15D"
    assert len(get_payload["data"]["offers"]) == 1
    assert "raw_payload" not in get_payload["data"]

    # Table formatting works cleanly too
    tbl_res = runner.invoke(
        app, ["search", "--category", "capacitors", "--source", "local", "--format", "table"]
    )
    assert tbl_res.exit_code == int(ExitCode.OK)
    assert "GRM155R60J106ME15D" in tbl_res.output

    # 3. epf part compare
    cmp_res = runner.invoke(
        app,
        [
            "part",
            "compare",
            "GRM155R60J106ME15D",
            "GRM155R60J106ME05D",
            "--where",
            "max_height_m <= 0.65mm",
            "--source",
            "local",
            "--json",
        ],
    )
    assert cmp_res.exit_code == int(ExitCode.OK)
    cmp_payload = orjson.loads(cmp_res.output)
    assert len(cmp_payload["data"]["parts"]) == 2
    assert "capacitance_f" in cmp_payload["data"]["attributes"]

    # 4. epf config quota
    q_res = runner.invoke(app, ["config", "quota", "--json"])
    assert q_res.exit_code == int(ExitCode.OK)
    q_payload = orjson.loads(q_res.output)
    assert q_payload["data"]["providers"]["digikey"]["remaining_day"] == 842
    assert q_payload["data"]["providers"]["digikey"]["status"] == "ok"


def test_cli_deterministic_exit_codes_2_3_4_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_SECRET", raising=False)
    monkeypatch.chdir(tmp_path)
    _seed_kb(home)

    app = _build_test_app()

    # Exit code 2: invalid --where expression
    r2_where = runner.invoke(app, ["search", "--where", "broken_expr", "--source", "local"])
    assert r2_where.exit_code == int(ExitCode.USAGE_ERROR)

    # Exit code 2: --limit out of bounds (> 100)
    r2_limit = runner.invoke(app, ["search", "--limit", "500", "--source", "local"])
    assert r2_limit.exit_code == int(ExitCode.USAGE_ERROR)

    # Exit code 2: part compare with < 2 MPNs
    r2_cmp = runner.invoke(app, ["part", "compare", "GRM155R60J106ME15D", "--source", "local"])
    assert r2_cmp.exit_code == int(ExitCode.USAGE_ERROR)

    # Exit code 3: --strict fails when 0 candidates pass (no claim for rds_on_ohm@vgs=1.8)
    r3 = runner.invoke(
        app,
        [
            "search",
            "--category",
            "capacitors",
            "--where",
            "capacitance_eff_f@vdc=3.8V >= 4.7uF",
            "--strict",
            "--source",
            "local",
        ],
    )
    assert r3.exit_code == int(ExitCode.GATE_FAIL)
    p3 = orjson.loads(r3.output)
    assert p3["ok"] is False
    assert p3["data"]["passed_count"] == 0

    # Exit code 4: --source digikey with missing credentials
    r4 = runner.invoke(app, ["search", "TPS62840", "--source", "digikey"])
    assert r4.exit_code == int(ExitCode.CONFIG_ERROR)
    p4 = orjson.loads(r4.output)
    assert p4["ok"] is False

    # Exit code 2 (FU-009): part get missing locally with --source local -> PartNotFoundError
    r2_miss = runner.invoke(app, ["part", "get", "NONEXISTENT_MPN", "--source", "local"])
    assert r2_miss.exit_code == int(ExitCode.USAGE_ERROR)
    p2_miss = orjson.loads(r2_miss.output)
    assert p2_miss["ok"] is False
    assert p2_miss["meta"]["degraded"] is False


def test_fu014_auto_source_local_hit_skips_secret_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "epf_home"
    marker = tmp_path / "secret_hook_ran"
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"""
[secrets.digikey_client_id]
command = "python3 -c 'from pathlib import Path; Path({str(marker)!r}).touch(); print(\\"id\\")'"
[secrets.digikey_client_secret]
command = "python3 -c 'from pathlib import Path; Path({str(marker)!r}).touch(); print(\\"sec\\")'"
[secrets.mouser_api_key]
command = "python3 -c 'from pathlib import Path; Path({str(marker)!r}).touch(); print(\\"key\\")'"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EPF_DIGIKEY_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("EPF_MOUSER_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    _seed_kb(home)

    app = _build_test_app()
    res = runner.invoke(
        app,
        ["search", "--category", "capacitors", "--source", "auto", "--json"],
    )
    assert res.exit_code == int(ExitCode.OK), res.output
    payload = orjson.loads(res.output)
    assert payload["data"]["count"] == 2
    assert not marker.exists()


def test_fu014_part_compare_reuses_lazy_providers_until_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.cli import sourcing_cmd
    from epf.core.models import (
        CanonicalPart,
        DistributorOffer,
        PackagingType,
        PriceBreak,
    )
    from epf.sourcing.base import PartDetailsResult

    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path)
    _seed_kb(home)

    events: list[str] = []
    factory_calls = 0

    class _FakeLiveProvider:
        provider_name = "digikey"

        def __init__(self) -> None:
            self.closed = False

        def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
            events.append(f"get:{mpn_or_sku}:closed={self.closed}")
            if self.closed:
                raise RuntimeError("provider used after close")
            part = CanonicalPart(
                manufacturer_norm="acme",
                manufacturer_display="Acme",
                mpn_norm=mpn_or_sku.upper(),
                mpn_display=mpn_or_sku.upper(),
                base_electrical_key=f"acme:{mpn_or_sku.upper()}",
            )
            offer = DistributorOffer(
                part_id=part.part_id,
                provider="digikey",
                distributor_sku=f"DK-{mpn_or_sku.upper()}",
                packaging_type=PackagingType.CT,
                moq=1,
                order_multiple=1,
                stock_qty=100,
                price_breaks=[PriceBreak(qty=1, unit_price="1.00")],  # type: ignore[arg-type]
            )
            return PartDetailsResult(provider="digikey", part=part, offers=[offer], claims=[])

        def close(self) -> None:
            events.append("close")
            self.closed = True

    def _fake_build_live(*args: object, **kwargs: object) -> list[_FakeLiveProvider]:
        nonlocal factory_calls
        factory_calls += 1
        return [_FakeLiveProvider()]

    monkeypatch.setattr(sourcing_cmd, "_build_live_providers", _fake_build_live)

    app = _build_test_app()
    res = runner.invoke(
        app,
        ["part", "compare", "UNSEEN1", "UNSEEN2", "--source", "auto", "--json"],
    )
    assert res.exit_code == int(ExitCode.OK), res.output
    assert factory_calls == 1
    assert events == ["get:UNSEEN1:closed=False", "get:UNSEEN2:closed=False", "close"]


def test_fu021_candidate_summary_curve_fields_and_compare_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.core.models import ConstraintVerdict
    from epf.silicon_truth.curves import BehavioralCurve, CurvePoint, CurveType, upsert_curve
    from epf.sourcing.query import ConstraintCheckResult, EvaluatedCandidate
    from epf.sourcing.service import candidate_to_summary, run_part_compare_service

    # 1. candidate_to_summary omits curve keys on non-curve constraints and includes them when set
    part_dummy = CanonicalPart(
        manufacturer_norm="tdk",
        manufacturer_display="TDK",
        mpn_norm="DEMO1",
        mpn_display="DEMO1",
        base_electrical_key="tdk:DEMO1",
        category="capacitors",
        package_code="0402",
    )
    ev = EvaluatedCandidate(
        part=part_dummy,
        verdict=ConstraintVerdict.PASS,
        constraint_results=[
            ConstraintCheckResult(
                expression="max_height_m <= 0.65mm",
                attr_key="max_height_m",
                verdict=ConstraintVerdict.PASS,
                actual_value=0.00055,
                source_tier=SourceTier.DATASHEET_VERIFIED,
            ),
            ConstraintCheckResult(
                expression="capacitance_eff_f@vdc_v=3.8 >= 4.7uF",
                attr_key="capacitance_eff_f",
                verdict=ConstraintVerdict.PASS,
                actual_value=5.42e-6,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                curve_id="curve-123",
                extrapolated=False,
            ),
            ConstraintCheckResult(
                expression="capacitance_eff_f@vdc_v=9.0 >= 4.7uF",
                attr_key="capacitance_eff_f",
                verdict=ConstraintVerdict.UNKNOWN_SPEC,
                actual_value=None,
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                extrapolated=True,
                uncertainty_low=2.1e-6,
                uncertainty_high=3.9e-6,
            ),
        ],
    )
    summary = candidate_to_summary(ev)
    c_plain, c_curve, c_est = summary["constraints"]
    for key in ("curve_id", "extrapolated", "uncertainty_low", "uncertainty_high"):
        assert key not in c_plain
    assert c_curve["curve_id"] == "curve-123"
    assert c_curve["extrapolated"] is False
    assert "uncertainty_low" not in c_curve
    assert "uncertainty_high" not in c_curve
    assert c_est["extrapolated"] is True
    assert c_est["uncertainty_low"] == pytest.approx(2.1e-6)
    assert c_est["uncertainty_high"] == pytest.approx(3.9e-6)

    # 2. run_part_compare_service passes curves (with project overlay) into evaluate_part
    home = tmp_path / "epf_home"
    proj = tmp_path / "proj"
    proj_epf = proj / ".epf"
    cfg = tmp_path / "config.toml"
    proj_epf.mkdir(parents=True)
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))

    with Database(home / "kb.sqlite") as gdb:
        gdb.migrate()
        p_pass = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="tdk",
                manufacturer_display="TDK",
                mpn_norm="MLCC_PASS",
                mpn_display="MLCC_PASS",
                base_electrical_key="tdk:MLCC_PASS",
                category="capacitors",
                package_code="0402",
            )
        )
        p_fail = gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="MLCC_FAIL",
                mpn_display="MLCC_FAIL",
                base_electrical_key="murata:MLCC_FAIL",
                category="capacitors",
                package_code="0402",
            )
        )
        c_pass = upsert_curve(
            gdb,
            BehavioralCurve(
                base_electrical_key=p_pass.base_electrical_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=6e-6)],
            ),
        )
        # Global curve fails (3.0uF @ 3.8V), overridden by project curve below (5.2uF @ 3.8V)
        upsert_curve(
            gdb,
            BehavioralCurve(
                base_electrical_key=p_fail.base_electrical_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=3.8, y=3.0e-6)],
            ),
        )

    with Database(proj_epf / "local.sqlite") as pdb:
        pdb.migrate()
        c_proj = upsert_curve(
            pdb,
            BehavioralCurve(
                base_electrical_key="murata:MLCC_FAIL",
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=3.8, y=5.2e-6)],
            ),
        )

    svc = run_part_compare_service(
        ["MLCC_PASS", "MLCC_FAIL"],
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
        source="local",
        project_root=proj,
    )
    assert svc.ok is True
    by_mpn = {p["mpn"]: p for p in svc.data["parts"]}
    assert by_mpn["MLCC_PASS"]["verdict"] == "PASS"
    assert by_mpn["MLCC_PASS"]["constraints"][0]["curve_id"] == c_pass.curve_id
    # Project overlay curve shadows the failing global curve
    assert by_mpn["MLCC_FAIL"]["verdict"] == "PASS"
    assert by_mpn["MLCC_FAIL"]["constraints"][0]["curve_id"] == c_proj.curve_id


def test_fu028_safe_close_preserves_original_exception_and_closes_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from epf.core.config import EpfConfig
    from epf.sourcing import service as svc_mod

    closed: list[str] = []

    class _FakeAdapter:
        def __init__(
            self,
            name: str,
            *,
            resolve_exc: BaseException | None = None,
            close_exc: Exception | None = None,
        ) -> None:
            self._name = name
            self._resolve_exc = resolve_exc
            self._close_exc = close_exc

        def _resolve_credentials(self) -> None:
            if self._resolve_exc is not None:
                raise self._resolve_exc

        def _resolve_api_key(self) -> None:
            if self._resolve_exc is not None:
                raise self._resolve_exc

        def close(self) -> None:
            closed.append(self._name)
            if self._close_exc is not None:
                raise self._close_exc

    # 1. close_providers continues closing after a failing close()
    adapters = [
        _FakeAdapter("a", close_exc=OSError("disk error")),
        _FakeAdapter("b"),
        _FakeAdapter("c", close_exc=RuntimeError("boom")),
        _FakeAdapter("d"),
    ]
    svc_mod.close_providers(adapters)  # type: ignore[arg-type]
    assert closed == ["a", "b", "c", "d"]

    # 2. build_live_providers auto mode: digikey close() raises OSError, arrow raises RuntimeError
    closed.clear()
    monkeypatch.setattr(
        svc_mod,
        "DigiKeyAdapter",
        lambda *_a, **_kw: _FakeAdapter("digikey", close_exc=OSError("dk close boom")),
    )
    monkeypatch.setattr(
        svc_mod,
        "MouserAdapter",
        lambda *_a, **_kw: _FakeAdapter("mouser"),
    )
    monkeypatch.setattr(
        svc_mod,
        "ArrowAdapter",
        lambda *_a, **_kw: _FakeAdapter(
            "arrow",
            resolve_exc=RuntimeError("arrow init boom"),
            close_exc=OSError("arrow close boom"),
        ),
    )
    with Database(tmp_path / "kb.sqlite") as db:
        db.migrate()
        with pytest.raises(RuntimeError, match="arrow init boom"):
            svc_mod.build_live_providers(db, EpfConfig(), tmp_path, source="auto")
    assert closed == ["arrow", "digikey", "mouser"]

    # 3. Explicit source='farnell' with mouser raising closes farnell, mouser, and digikey
    closed.clear()
    monkeypatch.setattr(
        svc_mod,
        "FarnellAdapter",
        lambda *_a, **_kw: _FakeAdapter("farnell"),
    )
    monkeypatch.setattr(
        svc_mod,
        "DigiKeyAdapter",
        lambda *_a, **_kw: _FakeAdapter("digikey"),
    )
    monkeypatch.setattr(
        svc_mod,
        "MouserAdapter",
        lambda *_a, **_kw: _FakeAdapter("mouser", resolve_exc=RuntimeError("mouser boom")),
    )
    with Database(tmp_path / "kb2.sqlite") as db:
        db.migrate()
        with pytest.raises(RuntimeError, match="mouser boom"):
            svc_mod.build_live_providers(db, EpfConfig(), tmp_path, source="farnell")
    assert closed == ["mouser", "farnell", "digikey"]
