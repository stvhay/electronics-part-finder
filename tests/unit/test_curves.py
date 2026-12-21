"""Unit tests for Layer-C behavioral curves, CSV importers, sim models, estimator, and CLI."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
import typer
from pydantic import ValidationError
from typer.testing import CliRunner

from epf.cli.curve_cmd import register_curve_commands
from epf.core.blobs import BlobStore
from epf.core.categories import check_physics_invariants
from epf.core.db import Database
from epf.core.models import CanonicalPart, LifecycleStatus, Scope, SourceTier
from epf.silicon_truth.curves import (
    BehavioralCurve,
    CurveCsvFormat,
    CurveError,
    CurvePoint,
    CurveType,
    InterpolationMode,
    SimulationModelType,
    estimate_mlcc_dc_bias,
    evaluate_curve,
    get_curve,
    import_curve_csv,
    link_simulation_model,
    list_curves,
    list_simulation_models,
    parse_curve_csv_text,
    upsert_curve,
)
from epf.silicon_truth.service import is_digest_project_only

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "curves"


def _make_db(tmp_path: Path, name: str = "kb.sqlite") -> Database:
    db = Database(tmp_path / name)
    db.migrate()
    return db


def _make_cli_app() -> typer.Typer:
    app = typer.Typer(name="epf", add_completion=False)
    register_curve_commands(app)
    return app


# ---------------------------------------------------------------------------
# Interpolation & model validation
# ---------------------------------------------------------------------------


def test_linear_interpolation_sorted_unsorted_duplicate_and_extrapolation() -> None:
    # Unsorted points with duplicate x=2.0 (y=6.0 and y=6.4 -> averaged to 6.2).
    curve = BehavioralCurve(
        base_electrical_key="murata:TESTCAP",
        package_code="0402",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="F",
        points=[
            CurvePoint(x=4.0, y=3.0e-6),
            CurvePoint(x=0.0, y=10.0e-6),
            CurvePoint(x=2.0, y=6.0e-6),
            CurvePoint(x=2.0, y=6.4e-6),
        ],
    )
    assert [p.x for p in curve.points] == [0.0, 2.0, 4.0]
    assert curve.points[1].y == pytest.approx(6.2e-6)
    assert curve.domain_min == 0.0
    assert curve.domain_max == 4.0

    # Exact knot hit
    exact = evaluate_curve(curve, 2.0)
    assert exact.value == pytest.approx(6.2e-6)
    assert exact.extrapolated is False
    assert exact.interpolation_mode == InterpolationMode.LINEAR
    assert exact.unit == "F"
    assert exact.curve_id == curve.curve_id

    # Midpoint interpolation between (2.0, 6.2e-6) and (4.0, 3.0e-6) -> 4.6e-6
    mid = evaluate_curve(curve, 3.0)
    assert mid.value == pytest.approx(4.6e-6)
    assert mid.extrapolated is False

    # Out-of-domain below min & above max set extrapolated=True
    low_ext = evaluate_curve(curve, -0.5)
    assert low_ext.extrapolated is True
    assert low_ext.domain_min == 0.0
    assert low_ext.domain_max == 4.0

    high_ext = evaluate_curve(curve, 5.0)
    assert high_ext.extrapolated is True
    assert high_ext.domain_min == 0.0
    assert high_ext.domain_max == 4.0


def test_log_x_interpolation_psrr_vs_freq() -> None:
    curve = BehavioralCurve(
        base_electrical_key="ti:TLV755P",
        curve_type=CurveType.PSRR_VS_FREQ,
        x_key="freq_hz",
        x_unit="Hz",
        y_key="psrr_db",
        y_unit="dB",
        points=[
            CurvePoint(x=100.0, y=80.0),
            CurvePoint(x=10000.0, y=60.0),
            CurvePoint(x=1000000.0, y=30.0),
        ],
    )
    # Log-decade midpoint between 100 Hz (80 dB) and 10,000 Hz (60 dB) is 1,000 Hz -> 70 dB!
    res = evaluate_curve(curve, 1000.0)
    assert res.interpolation_mode == InterpolationMode.LOG_X
    assert res.extrapolated is False
    assert res.value == pytest.approx(70.0)

    # Reject freq <= 0 on evaluation
    with pytest.raises(CurveError, match="x_value > 0"):
        evaluate_curve(curve, 0.0)
    with pytest.raises(CurveError, match="x_value > 0"):
        evaluate_curve(curve, -10.0)

    # Reject freq <= 0 in curve points
    with pytest.raises(ValidationError):
        BehavioralCurve(
            base_electrical_key="ti:TLV755P",
            curve_type=CurveType.PSRR_VS_FREQ,
            x_key="freq_hz",
            x_unit="Hz",
            y_key="psrr_db",
            y_unit="dB",
            points=[CurvePoint(x=0.0, y=80.0), CurvePoint(x=1000.0, y=60.0)],
        )


def test_curve_validation_rejects_non_finite_and_too_few_points() -> None:
    with pytest.raises(ValidationError):
        CurvePoint(x=math.nan, y=1.0)
    with pytest.raises(ValidationError):
        CurvePoint(x=1.0, y=math.inf)
    with pytest.raises(ValidationError):
        CurvePoint(x=True, y=1.0)

    # Fewer than 2 points
    with pytest.raises(ValidationError):
        BehavioralCurve(
            base_electrical_key="murata:ONEPT",
            curve_type=CurveType.CUSTOM,
            x_key="x",
            y_key="y",
            points=[CurvePoint(x=1.0, y=2.0)],
        )

    # Two points with identical x collapse to 1 distinct x -> rejected
    with pytest.raises(ValidationError):
        BehavioralCurve(
            base_electrical_key="murata:DUPONLY",
            curve_type=CurveType.CUSTOM,
            x_key="x",
            y_key="y",
            points=[CurvePoint(x=1.0, y=2.0), CurvePoint(x=1.0, y=3.0)],
        )


# ---------------------------------------------------------------------------
# Vendor CSV Importers & Generic SI CSV
# ---------------------------------------------------------------------------


def test_import_murata_tdk_kemet_and_generic_csvs(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    # 1. Murata SimSurfing (auto-detected layout, explicit source_vendor provenance)
    murata = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="murata",
    )
    assert murata.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert murata.source_vendor == "murata"
    assert murata.metadata_json.get("csv_format") == "murata"
    assert murata.x_unit == "V"
    assert murata.y_unit == "F"
    assert murata.source_blob_sha256 is not None
    assert tmp_blobs.verify_blob(murata.source_blob_sha256)
    assert murata.conditions_json.get("temp_c") == pytest.approx(25.0)
    assert murata.conditions_json.get("freq_hz") == pytest.approx(1000.0)
    ev_m = evaluate_curve(murata, 3.8)
    assert ev_m.extrapolated is False
    # Linear between (3.5V, 3.65uF) and (4.0V, 3.25uF): 3.65 - 0.6*(0.40) = 3.41 uF
    assert ev_m.value == pytest.approx(3.41e-6)

    # 2. Murata % Change-only CSV (reconstructed from Nominal Capacitance header)
    murata_pct = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME05",
        FIXTURES_DIR / "murata_percent_only_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.MURATA,
        package_code="0402",
        source_vendor="murata",
    )
    assert murata_pct.metadata_json.get("derived_from_pct_change") is True
    assert evaluate_curve(murata_pct, 3.0).value == pytest.approx(4.0e-6)

    # 3. TDK CCV two-row header (V, uF)
    tdk = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M050BC",
        FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="tdk",
    )
    assert tdk.source_vendor == "tdk"
    assert tdk.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert tdk.metadata_json.get("csv_format") == "tdk"
    assert tdk.y_unit == "F"
    ev_t = evaluate_curve(tdk, 3.8)
    # Between (3.5, 5.75uF) and (4.0, 5.20uF): 5.75 - 0.6*(0.55) = 5.42 uF
    assert ev_t.value == pytest.approx(5.42e-6)

    # 4. KEMET K-Sim (Voltage (V), Capacitance (uF))
    kemet = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "kemet:C0402C106M9PACTU",
        FIXTURES_DIR / "kemet_c0402c106m9pactu_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="kemet",
    )
    assert kemet.source_vendor == "kemet"
    assert kemet.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert kemet.metadata_json.get("csv_format") == "kemet"
    ev_k = evaluate_curve(kemet, 3.8)
    # Between (3.5, 4.05uF) and (4.0, 3.60uF): 4.05 - 0.6*(0.45) = 3.78 uF
    assert ev_k.value == pytest.approx(3.78e-6)

    # 5. Generic SI CSV for inductor L vs I and PSRR vs freq
    ind = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "coilcraft:XEL4020-222",
        FIXTURES_DIR / "generic_inductor_l_vs_i.csv",
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
    )
    assert ind.x_unit == "A"
    assert ind.y_unit == "H"
    assert evaluate_curve(ind, 2.0).value == pytest.approx(1.76e-6)

    psrr = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "ti:TPS7A2018",
        FIXTURES_DIR / "generic_psrr_vs_freq.csv",
        curve_type=CurveType.PSRR_VS_FREQ,
        csv_format=CurveCsvFormat.AUTO,
    )
    assert psrr.x_unit == "Hz"
    assert psrr.y_unit == "dB"
    assert evaluate_curve(psrr, 1000.0).value == pytest.approx(70.0)


def test_parse_percent_change_without_nominal_cap_raises() -> None:
    csv_text = "DC Bias [V],Capacitance Change [%]\n0,0\n3,-50\n"
    with pytest.raises(CurveError, match="nominal_cap_f"):
        parse_curve_csv_text(
            csv_text,
            base_electrical_key="murata:MISSINGNOM",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.MURATA,
        )


# ---------------------------------------------------------------------------
# Simulation Model Linking & NDA Project Isolation
# ---------------------------------------------------------------------------


def test_link_spice_and_s2p_models_and_dedup(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    spice = link_simulation_model(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        SimulationModelType.SPICE,
        FIXTURES_DIR / "sample_mlcc.lib",
        package_code="0402",
        source_url="https://example.invalid/models/sample_mlcc.lib",
    )
    assert spice.model_type == SimulationModelType.SPICE
    assert spice.filename == "sample_mlcc.lib"
    assert tmp_blobs.verify_blob(spice.blob_sha256)

    # Re-linking the exact same file deduplicates on UNIQUE constraint (same model_id)
    spice_dup = link_simulation_model(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        SimulationModelType.SPICE,
        FIXTURES_DIR / "sample_mlcc.lib",
        package_code="0402",
    )
    assert spice_dup.model_id == spice.model_id
    assert spice_dup.blob_sha256 == spice.blob_sha256

    s2p = link_simulation_model(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        SimulationModelType.S2P,
        FIXTURES_DIR / "sample_mlcc.s2p",
        package_code="0402",
    )
    assert s2p.model_type == SimulationModelType.S2P
    assert tmp_blobs.verify_blob(s2p.blob_sha256)

    listed = list_simulation_models(tmp_db, "murata:GRM155R60J106ME15")
    assert len(listed) == 2
    assert {m.model_type for m in listed} == {
        SimulationModelType.SPICE,
        SimulationModelType.S2P,
    }


def test_nda_isolation_and_project_over_global_overlay(tmp_path: Path) -> None:
    global_blobs = BlobStore(tmp_path / "global_blobs")
    project_blobs = BlobStore(tmp_path / "project_blobs")

    with (
        _make_db(tmp_path, "global.sqlite") as global_db,
        _make_db(tmp_path, "project.sqlite") as project_db,
    ):
        # Register a project-scoped NDA part
        project_db.upsert_part(
            CanonicalPart(
                manufacturer_norm="acme_nda",
                manufacturer_display="Acme NDA",
                mpn_norm="NDA-PMIC-9000",
                mpn_display="NDA-PMIC-9000",
                base_electrical_key="acme_nda:NDA-PMIC-9000",
                category="power_ics",
                is_custom_nda=True,
                scope=Scope.PROJECT,
                lifecycle_status=LifecycleStatus.ACTIVE,
            )
        )

        # Global write for project-owned NDA part MUST be rejected!
        with pytest.raises(CurveError, match="Refusing to write global"):
            import_curve_csv(
                global_db,
                global_blobs,
                "acme_nda:NDA-PMIC-9000",
                FIXTURES_DIR / "generic_psrr_vs_freq.csv",
                curve_type=CurveType.PSRR_VS_FREQ,
                scope=Scope.GLOBAL,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            )

        with pytest.raises(CurveError, match="Refusing to write global"):
            link_simulation_model(
                global_db,
                global_blobs,
                "acme_nda:NDA-PMIC-9000",
                SimulationModelType.SPICE,
                FIXTURES_DIR / "sample_mlcc.lib",
                scope=Scope.GLOBAL,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            )

        # Project-scoped write succeeds and never touches global DB or global BlobStore.
        proj_curve = import_curve_csv(
            project_db,
            project_blobs,
            "acme_nda:NDA-PMIC-9000",
            FIXTURES_DIR / "generic_psrr_vs_freq.csv",
            curve_type=CurveType.PSRR_VS_FREQ,
            scope=Scope.PROJECT,
        )
        proj_model = link_simulation_model(
            project_db,
            project_blobs,
            "acme_nda:NDA-PMIC-9000",
            SimulationModelType.SPICE,
            FIXTURES_DIR / "sample_mlcc.lib",
            scope=Scope.PROJECT,
        )
        assert proj_curve.source_blob_sha256 is not None
        assert project_blobs.exists(proj_curve.source_blob_sha256)
        assert not global_blobs.exists(proj_curve.source_blob_sha256)
        assert not global_blobs.exists(proj_model.blob_sha256)
        assert is_digest_project_only(
            proj_curve.source_blob_sha256,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        assert is_digest_project_only(
            proj_model.blob_sha256,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        assert list_curves(global_db, "acme_nda:NDA-PMIC-9000") == []
        assert list_simulation_models(global_db, "acme_nda:NDA-PMIC-9000") == []

        # Project-over-global overlay precedence for a shared public key
        shared_key = "murata:SHARED_CAP"
        g_curve = upsert_curve(
            global_db,
            BehavioralCurve(
                scope=Scope.GLOBAL,
                base_electrical_key=shared_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=3e-6)],
            ),
        )
        p_curve = upsert_curve(
            project_db,
            BehavioralCurve(
                scope=Scope.PROJECT,
                base_electrical_key=shared_key,
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=6e-6)],
            ),
        )
        merged = list_curves(global_db, shared_key, project_db=project_db)
        assert len(merged) == 1
        assert merged[0].curve_id == p_curve.curve_id
        assert merged[0].scope == Scope.PROJECT
        assert get_curve(global_db, g_curve.curve_id, project_db=project_db) is not None


# ---------------------------------------------------------------------------
# Analytical MLCC DC-Bias Estimator Physics Bounds
# ---------------------------------------------------------------------------


def test_mlcc_analytical_estimator_physics_and_ordering() -> None:
    # Zero bias -> derating_ratio == 1.0
    zero = estimate_mlcc_dc_bias(10e-6, 6.3, 0.0, "X5R", "0402")
    assert zero.derating_ratio == pytest.approx(1.0)
    assert zero.estimated_eff_cap_f == pytest.approx(10e-6)
    assert zero.source_tier == SourceTier.ANALYTICAL_ESTIMATE

    # C0G / NP0 near-flat under bias
    c0g = estimate_mlcc_dc_bias(100e-9, 16.0, 12.0, "C0G", "0402", tolerance_pct=5.0)
    assert c0g.derating_ratio >= 0.95
    assert c0g.low_f <= c0g.estimated_eff_cap_f <= c0g.high_f <= 100e-9 * 1.05

    # Dielectric ordering at identical nominal/voltage/package/bias: C0G > X7R > X6S > X5R
    e_c0g = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "C0G", "0402")
    e_x7r = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X7R", "0402")
    e_x6s = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X6S", "0402")
    e_x5r = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X5R", "0402")
    assert e_c0g.derating_ratio > e_x7r.derating_ratio > e_x6s.derating_ratio > e_x5r.derating_ratio

    # Package ordering at identical nominal/voltage/dielectric/bias: 1206 > 0805 > 0402 > 0201
    p_1206 = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X5R", "1206")
    p_0805 = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X5R", "0805")
    p_0402 = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X5R", "0402")
    p_0201 = estimate_mlcc_dc_bias(10e-6, 6.3, 3.8, "X5R", "0201")
    assert (
        p_1206.derating_ratio
        > p_0805.derating_ratio
        > p_0402.derating_ratio
        > p_0201.derating_ratio
    )

    # Physics sanity invariant check (<= nominal * (1 + tol))
    for est in (zero, c0g, e_c0g, e_x7r, e_x6s, e_x5r, p_1206, p_0805, p_0402, p_0201):
        tol = float(est.assumptions["tolerance_pct"])
        upper = est.nominal_cap_f * (1.0 + tol / 100.0)
        assert 0.0 < est.low_f <= est.estimated_eff_cap_f <= est.high_f <= upper * (1.0 + 1e-12)
        assert (
            check_physics_invariants(
                {
                    "dc_bias_cap_f": est.estimated_eff_cap_f,
                    "nominal_cap_f": est.nominal_cap_f,
                    "tolerance_pct": tol,
                }
            )
            == []
        )

    # Invalid inputs rejected
    with pytest.raises(CurveError):
        estimate_mlcc_dc_bias(0.0, 6.3, 3.8, "X5R", "0402")
    with pytest.raises(CurveError):
        estimate_mlcc_dc_bias(10e-6, -6.3, 3.8, "X5R", "0402")
    with pytest.raises(CurveError):
        estimate_mlcc_dc_bias(10e-6, 6.3, -1.0, "X5R", "0402")


# ---------------------------------------------------------------------------
# Typer CLI Tests (`epf curve ...` and `epf model ...`)
# ---------------------------------------------------------------------------


def test_curve_and_model_cli_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "config.toml"))

    app = _make_cli_app()
    runner = CliRunner()

    # 1. curve import (Murata CSV with explicit --source-vendor)
    imp = runner.invoke(
        app,
        [
            "curve",
            "import",
            "murata:GRM155R60J106ME15",
            "--file",
            str(FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv"),
            "--format",
            "auto",
            "--type",
            "dc_bias_cap_vs_v",
            "--package",
            "0402",
            "--source-vendor",
            "murata",
            "--json",
        ],
    )
    assert imp.exit_code == 0, imp.output
    imp_env = json.loads(imp.output)
    assert imp_env["ok"] is True
    curve_id = imp_env["data"]["curve_id"]
    assert imp_env["data"]["source_vendor"] == "murata"
    assert imp_env["data"]["source_tier"] == "manufacturer_structured"
    assert imp_env["data"]["point_count"] == 11

    # 2. curve list
    lst = runner.invoke(
        app,
        ["curve", "list", "murata:GRM155R60J106ME15", "--json"],
    )
    assert lst.exit_code == 0, lst.output
    lst_env = json.loads(lst.output)
    assert lst_env["data"]["count"] == 1
    assert lst_env["data"]["curves"][0]["curve_id"] == curve_id

    # 3. curve get
    got = runner.invoke(app, ["curve", "get", curve_id, "--json"])
    assert got.exit_code == 0, got.output
    got_env = json.loads(got.output)
    assert got_env["data"]["curve_id"] == curve_id
    assert len(got_env["data"]["points"]) == 11

    # 4. curve eval (in-domain @ 3.8V) — requires matching --package when curve is package-specific
    ev_no_pkg = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "murata:GRM155R60J106ME15",
            "--type",
            "dc_bias_cap_vs_v",
            "--at",
            "3.8V",
            "--json",
        ],
    )
    assert ev_no_pkg.exit_code == 2

    ev = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "murata:GRM155R60J106ME15",
            "--type",
            "dc_bias_cap_vs_v",
            "--package",
            "0402",
            "--at",
            "3.8V",
            "--json",
        ],
    )
    assert ev.exit_code == 0, ev.output
    ev_env = json.loads(ev.output)
    assert ev_env["data"]["extrapolated"] is False
    assert ev_env["data"]["value"] == pytest.approx(3.41e-6)
    assert ev_env["warnings"] == []

    # 5. curve eval (out-of-domain @ 10V -> extrapolated=True + warning)
    ev_ext = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "murata:GRM155R60J106ME15",
            "--type",
            "dc_bias_cap_vs_v",
            "--package",
            "0402",
            "--at",
            "10V",
            "--json",
        ],
    )
    assert ev_ext.exit_code == 0, ev_ext.output
    ext_env = json.loads(ev_ext.output)
    assert ext_env["data"]["extrapolated"] is True
    assert any("EXTRAPOLATED_OUT_OF_DOMAIN" in w for w in ext_env["warnings"])

    # 6. model link (SPICE + S2P) and model list
    lnk = runner.invoke(
        app,
        [
            "model",
            "link",
            "murata:GRM155R60J106ME15",
            "--type",
            "spice",
            "--file",
            str(FIXTURES_DIR / "sample_mlcc.lib"),
            "--package",
            "0402",
            "--json",
        ],
    )
    assert lnk.exit_code == 0, lnk.output
    lnk_env = json.loads(lnk.output)
    assert lnk_env["ok"] is True
    assert lnk_env["data"]["model_type"] == "spice"
    assert lnk_env["data"]["filename"] == "sample_mlcc.lib"

    mlst = runner.invoke(
        app,
        ["model", "list", "murata:GRM155R60J106ME15", "--json"],
    )
    assert mlst.exit_code == 0, mlst.output
    mlst_env = json.loads(mlst.output)
    assert mlst_env["data"]["count"] == 1
    assert mlst_env["data"]["models"][0]["blob_sha256"] == lnk_env["data"]["blob_sha256"]

    # 7. Missing curve get returns exit code 2
    miss = runner.invoke(app, ["curve", "get", "nonexistent-id", "--json"])
    assert miss.exit_code == 2


# ---------------------------------------------------------------------------
# P1-1 Closure Tests: Pre-Write NDA Digest Guard & All-Model-Type Inspection
# ---------------------------------------------------------------------------


def test_p1_1_project_only_blob_reimport_blocked_before_global_write(tmp_path: Path) -> None:
    """Project-first CSV & SPICE reimports against a different public target must fail cleanly."""
    src_csv = tmp_path / "nda_curve_orig.csv"
    src_csv.write_text("Freq [Hz],PSRR [dB]\n100,82.0\n10000,62.0\n", encoding="utf-8")
    renamed_csv = tmp_path / "public_renamed.csv"
    renamed_csv.write_bytes(src_csv.read_bytes())

    src_spice = tmp_path / "nda_model_orig.lib"
    src_spice.write_text(".SUBCKT NDA_SECRET 1 2\nR1 1 2 10\n.ENDS\n", encoding="utf-8")
    renamed_spice = tmp_path / "public_renamed.lib"
    renamed_spice.write_bytes(src_spice.read_bytes())

    # Test both fresh global store and existing global store (with unrelated blob).
    for case in ("fresh_global", "existing_global"):
        case_dir = tmp_path / case
        project_blobs = BlobStore(case_dir / "project_blobs")
        global_blobs = BlobStore(case_dir / "global_blobs")

        with (
            _make_db(case_dir, "global.sqlite") as global_db,
            _make_db(case_dir, "project.sqlite") as project_db,
        ):
            if case == "existing_global":
                unrelated = global_blobs.put_bytes(b"unrelated public blob")
                global_db.register_blob(
                    sha256=unrelated.sha256,
                    size_bytes=unrelated.size_bytes,
                    rel_path=unrelated.rel_path,
                    media_type="text/plain",
                    source_url=None,
                    scope=Scope.GLOBAL,
                )

            initial_blob_rows = int(
                global_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
            )

            proj_curve = import_curve_csv(
                project_db,
                project_blobs,
                "acme_nda:SECRET-LDO",
                src_csv,
                curve_type=CurveType.PSRR_VS_FREQ,
                scope=Scope.PROJECT,
            )
            proj_model = link_simulation_model(
                project_db,
                project_blobs,
                "acme_nda:SECRET-LDO",
                SimulationModelType.SPICE,
                src_spice,
                scope=Scope.PROJECT,
            )
            assert proj_curve.source_blob_sha256 is not None
            csv_sha = proj_curve.source_blob_sha256
            spice_sha = proj_model.blob_sha256

            # 1. Both DB + blob project evidence
            for ev_label, p_db, p_blobs in (
                ("both", project_db, project_blobs),
                ("db_only", project_db, None),
                ("blob_only", None, project_blobs),
            ):
                with pytest.raises(CurveError, match="project-local/NDA"):
                    import_curve_csv(
                        global_db,
                        global_blobs,
                        "ti:PUBLIC_LDO",
                        renamed_csv,
                        curve_type=CurveType.PSRR_VS_FREQ,
                        scope=Scope.GLOBAL,
                        project_db=p_db,
                        project_blobs=p_blobs,
                    )
                with pytest.raises(CurveError, match="project-local/NDA"):
                    link_simulation_model(
                        global_db,
                        global_blobs,
                        "ti:PUBLIC_LDO",
                        SimulationModelType.SPICE,
                        renamed_spice,
                        scope=Scope.GLOBAL,
                        project_db=p_db,
                        project_blobs=p_blobs,
                    )
                assert not global_blobs.exists(csv_sha), f"{case}/{ev_label}: CSV leaked"
                assert not global_blobs.exists(spice_sha), f"{case}/{ev_label}: SPICE leaked"
                assert list_curves(global_db, "ti:PUBLIC_LDO") == []
                assert list_simulation_models(global_db, "ti:PUBLIC_LDO") == []
                assert (
                    int(global_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
                    == initial_blob_rows
                )


def test_p1_1_all_model_types_including_other_scan_nda_and_allow_global_dups(
    tmp_path: Path,
) -> None:
    """Private paths & project-only digests are rejected across ALL model types incl. 'other'."""
    project_blobs = BlobStore(tmp_path / "project_blobs")
    global_blobs = BlobStore(tmp_path / "global_blobs")

    with (
        _make_db(tmp_path, "global.sqlite") as global_db,
        _make_db(tmp_path, "project.sqlite") as project_db,
    ):
        proj_blob = project_blobs.put_bytes(b"secret project-only binary payload")

        # 1. Embedded private path rejected across EVERY SimulationModelType (incl. binary 'other')
        for mtype in SimulationModelType:
            f = tmp_path / f"leaky_{mtype.value}.dat"
            if mtype in (
                SimulationModelType.S2P,
                SimulationModelType.S4P,
                SimulationModelType.TOUCHSTONE,
            ):
                f.write_text(
                    "! /Users/alice/.epf/nda/secret.s2p\n# GHZ S RI R 50\n0.1 0 0 0 0 0 0 0 0\n",
                    encoding="utf-8",
                )
            elif mtype == SimulationModelType.OTHER:
                # Arbitrary binary bytes containing an embedded private path
                f.write_bytes(b"\x89BIN\x00\xff\xfe/Users/alice/secret/nda_model.bin\x00\xab")
            else:
                f.write_text("* source: /Users/alice/.epf/nda/model.lib\n", encoding="utf-8")

            with pytest.raises(CurveError, match="private/NDA path"):
                link_simulation_model(
                    global_db,
                    global_blobs,
                    "ti:PUBLIC_PART",
                    mtype,
                    f,
                    scope=Scope.GLOBAL,
                    project_db=project_db,
                    project_blobs=project_blobs,
                    global_blobs=global_blobs,
                )

        # 2. Embedded 64-hex project-only digest inside binary 'other' model is rejected
        other_digest = tmp_path / "other_with_digest.bin"
        other_digest.write_bytes(
            b"\x00\xff\xfe" + proj_blob.sha256.encode("ascii") + b"\x00\x01\x02"
        )
        with pytest.raises(CurveError, match="project-local NDA blob"):
            link_simulation_model(
                global_db,
                global_blobs,
                "ti:PUBLIC_PART",
                SimulationModelType.OTHER,
                other_digest,
                scope=Scope.GLOBAL,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            )

        # Zero global blobs or models written across all rejections above
        assert list_simulation_models(global_db, "ti:PUBLIC_PART") == []
        assert int(global_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0

        # 3. Clean binary 'other' file succeeds gracefully without UnicodeDecodeError
        clean_bin = tmp_path / "clean_model.bin"
        clean_bin.write_bytes(b"\x89BIN\r\n\x1a\n\x00\xff\xfe\x01\x02\x03clean-public-model")
        rec1 = link_simulation_model(
            global_db,
            global_blobs,
            "ti:PUBLIC_PART",
            SimulationModelType.OTHER,
            clean_bin,
            scope=Scope.GLOBAL,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        assert global_blobs.verify_blob(rec1.blob_sha256)

        # 4. Legitimate pre-existing global duplicate still succeeds even if also in project_blobs
        project_blobs.put_bytes(clean_bin.read_bytes())
        rec2 = link_simulation_model(
            global_db,
            global_blobs,
            "ti:PUBLIC_PART_2",
            SimulationModelType.OTHER,
            clean_bin,
            scope=Scope.GLOBAL,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        assert rec2.blob_sha256 == rec1.blob_sha256

        # Legitimate pre-existing global CSV duplicate also succeeds
        pub_csv = tmp_path / "pub.csv"
        pub_csv.write_text("Freq [Hz],PSRR [dB]\n100,80\n1000,70\n", encoding="utf-8")
        c1 = import_curve_csv(
            global_db,
            global_blobs,
            "ti:PUBLIC_A",
            pub_csv,
            curve_type=CurveType.PSRR_VS_FREQ,
            scope=Scope.GLOBAL,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        project_blobs.put_bytes(pub_csv.read_bytes())
        c2 = import_curve_csv(
            global_db,
            global_blobs,
            "ti:PUBLIC_B",
            pub_csv,
            curve_type=CurveType.PSRR_VS_FREQ,
            scope=Scope.GLOBAL,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )
        assert c2.source_blob_sha256 == c1.source_blob_sha256


# ---------------------------------------------------------------------------
# P1-2 Closure Tests: Strict CSV Grammar, Blank Lines, Non-Finite/Malformed Rows
# ---------------------------------------------------------------------------


def test_p1_2_blank_line_after_murata_header_and_standalone_unit_rows() -> None:
    """Blank line after Murata header preserves uF units; standalone V,uF unit row works."""
    murata_with_blank = (
        "# Murata SimSurfing Synthetic DC Bias Export\n"
        "Part Number,GRM155R60J106ME15D\n"
        "Nominal Capacitance,10 uF\n"
        "Temperature,25 C\n"
        "Frequency,1 kHz\n"
        "DC Bias [V],Capacitance [uF],Capacitance Change [%]\n"
        "\n"
        "0.0,10.00,0.0\n"
        "3.5,3.65,-63.5\n"
        "4.0,3.25,-67.5\n"
    )
    curve = parse_curve_csv_text(
        murata_with_blank,
        base_electrical_key="murata:GRM155R60J106ME15",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
    )
    assert curve.y_unit == "F"
    ev = evaluate_curve(curve, 3.8)
    # 3.41 uF (3.41e-6 F), NEVER 3.41 F!
    assert ev.value == pytest.approx(3.41e-6)

    # Standalone V,uF unit row (no text column header) + blank line before samples
    standalone = "V,uF\n\n0.0,10.00\n3.5,3.65\n4.0,3.25\n"
    c_standalone = parse_curve_csv_text(
        standalone,
        base_electrical_key="murata:STANDALONE",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
    )
    assert c_standalone.x_unit == "V"
    assert c_standalone.y_unit == "F"
    assert evaluate_curve(c_standalone, 3.8).value == pytest.approx(3.41e-6)

    # Headerless canonical SI + inline units + unsorted + duplicate x preserved
    headerless_si = "4.0,3.25e-6\n0.0,10.0e-6\n3.5,3.55e-6\n3.5,3.75e-6\n"
    c_si = parse_curve_csv_text(
        headerless_si,
        base_electrical_key="murata:HEADERLESS",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
    )
    assert evaluate_curve(c_si, 3.8).value == pytest.approx(3.41e-6)

    inline_units = "# inline units comment\n0 V,10 uF\n3.5 V,3.65 uF\n4.0 V,3.25 uF\n"
    c_inline = parse_curve_csv_text(
        inline_units,
        base_electrical_key="murata:INLINE",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
    )
    assert evaluate_curve(c_inline, 3.8).value == pytest.approx(3.41e-6)


@pytest.mark.parametrize(
    ("name", "bad_csv"),
    [
        ("nan_first", "DC Bias [V],Capacitance [uF]\n0.0,NaN\n3.5,3.65\n4.0,3.25\n"),
        ("nan_interior", "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.5,NaN\n4.0,3.25\n"),
        ("inf_last", "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.5,3.65\n4.0,-Inf\n"),
        ("malformed_first", "DC Bias [V],Capacitance [uF]\nbad,row\n3.5,3.65\n4.0,3.25\n"),
        ("malformed_interior", "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.5,N/A\n4.0,3.25\n"),
        ("malformed_last", "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.5,3.65\n4.0,\n"),
        ("headerless_nan_first", "0.0,NaN\n3.5,3.65e-6\n4.0,3.25e-6\n"),
        ("unknown_header_bracket_unit", "DC Bias [V],Capacitance [bogus]\n0.0,10.0\n4.0,3.25\n"),
        ("unknown_header_paren_unit", "Voltage (V),Capacitance (frogs)\n0.0,10.0\n4.0,3.25\n"),
        ("unknown_unit_row", "DC Bias,Capacitance\nV,bogus\n0.0,10.0\n4.0,3.25\n"),
        ("unknown_standalone_unit_row", "V,bogus\n0.0,10.0\n4.0,3.25\n"),
        (
            "multi_table_blank_with_header",
            "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,3.41\n\n"
            "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,5.42\n",
        ),
        (
            "multi_table_blank_no_header",
            "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,3.41\n\n0.0,10.0\n3.8,5.42\n",
        ),
        (
            "multi_table_adjacent_header",
            "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,3.41\n"
            "DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,5.42\n",
        ),
    ],
)
def test_p1_2_invalid_csv_rejected_with_zero_writes(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    bad_csv: str,
) -> None:
    """Non-finite, malformed, unknown-unit, and multi-table CSVs raise ValueError/CurveError."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(bad_csv, encoding="utf-8")

    with pytest.raises(ValueError):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            "murata:BADCSV",
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    assert list_curves(tmp_db, "murata:BADCSV") == []
    assert int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0


# ---------------------------------------------------------------------------
# P1-3 Closure Tests: Canonical Axis Contract, ppm <-> pct, % Change Dimension
# ---------------------------------------------------------------------------


def test_p1_3_canonical_axes_ppm_to_pct_and_pct_change_dimension() -> None:
    """Enforce canonical axes, ppm<->pct normalization, bare efficiency, and % Change ratio dim."""
    # 1. Efficiency [ppm] normalized to canonical pct (1 pct == 10_000 ppm)
    eff_ppm = parse_curve_csv_text(
        "Iout [A],Efficiency [ppm]\n0,750000\n1,800000\n",
        base_electrical_key="ti:BUCK_PPM",
        curve_type=CurveType.EFFICIENCY_VS_IOUT,
    )
    assert eff_ppm.x_key == "i_out_a"
    assert eff_ppm.x_unit == "A"
    assert eff_ppm.y_key == "efficiency_pct"
    assert eff_ppm.y_unit == "pct"
    assert evaluate_curve(eff_ppm, 0.0).value == pytest.approx(75.0)
    assert evaluate_curve(eff_ppm, 1.0).value == pytest.approx(80.0)

    # 2. Bare efficiency data (header without unit & headerless) works cleanly
    eff_bare = parse_curve_csv_text(
        "Iout [A],Efficiency\n0,88.0\n1,94.0\n",
        base_electrical_key="ti:BUCK_BARE",
        curve_type=CurveType.EFFICIENCY_VS_IOUT,
    )
    assert eff_bare.y_unit == "pct"
    assert evaluate_curve(eff_bare, 1.0).value == pytest.approx(94.0)

    eff_headerless = parse_curve_csv_text(
        "0,88.0\n1,94.0\n",
        base_electrical_key="ti:BUCK_HDRLESS",
        curve_type=CurveType.EFFICIENCY_VS_IOUT,
    )
    assert eff_headerless.y_unit == "pct"
    assert evaluate_curve(eff_headerless, 1.0).value == pytest.approx(94.0)

    # 3. Non-canonical units & mismatched axis keys rejected on BehavioralCurve construction
    with pytest.raises(ValidationError, match="canonical y_unit"):
        BehavioralCurve(
            base_electrical_key="murata:BAD_UNIT",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="uF",
            points=[CurvePoint(x=0.0, y=10.0), CurvePoint(x=4.0, y=3.0)],
        )
    with pytest.raises(ValidationError, match="canonical x_key"):
        BehavioralCurve(
            base_electrical_key="murata:BAD_XKEY",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="voltage_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=4.0, y=3e-6)],
        )
    with pytest.raises(ValidationError, match="canonical y_unit"):
        BehavioralCurve(
            base_electrical_key="ti:BAD_EFF_UNIT",
            curve_type=CurveType.EFFICIENCY_VS_IOUT,
            x_key="i_out_a",
            x_unit="A",
            y_key="efficiency_pct",
            y_unit="ppm",
            points=[CurvePoint(x=0.0, y=750000.0), CurvePoint(x=1.0, y=800000.0)],
        )

    # Bypassed via model_construct -> evaluate_curve STILL rejects non-canonical units!
    bypassed = BehavioralCurve.model_construct(
        curve_id="bypass-1",
        scope=Scope.GLOBAL,
        base_electrical_key="murata:BYPASS",
        package_code="0402",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="uF",
        conditions_json={},
        points=[CurvePoint(x=0.0, y=10.0), CurvePoint(x=4.0, y=5.0)],
        source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        source_vendor="murata",
        source_blob_sha256=None,
        metadata_json={},
    )
    with pytest.raises(CurveError, match="canonical y_unit"):
        evaluate_curve(bypassed, 2.0)

    # Custom curves remain unrestricted
    custom = BehavioralCurve(
        base_electrical_key="acme:CUSTOM",
        curve_type=CurveType.CUSTOM,
        x_key="temp_c",
        x_unit="C",
        y_key="drift_ppm",
        y_unit="ppm",
        points=[CurvePoint(x=25.0, y=0.0), CurvePoint(x=85.0, y=120.0)],
    )
    assert evaluate_curve(custom, 55.0).value == pytest.approx(60.0)

    # 4. Dimensional values in % Change column rejected (both cell & header)
    with pytest.raises(CurveError, match="% Change"):
        parse_curve_csv_text(
            "Nominal Capacitance,10 uF\nDC Bias [V],Capacitance Change [%]\n0,0\n3,5 uF\n",
            base_electrical_key="murata:DIM_PCT",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )
    with pytest.raises(CurveError, match="% Change"):
        parse_curve_csv_text(
            "Nominal Capacitance,10 uF\nDC Bias [V],Capacitance Change [uF]\n0,0\n3,-50\n",
            base_electrical_key="murata:DIM_PCT_HDR",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )


# ---------------------------------------------------------------------------
# P1-4 Closure Tests: Vendor Preamble Identity Validation
# ---------------------------------------------------------------------------


def test_p1_4_vendor_csv_identity_matching_and_rejection(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Matching MPN, packaging variants, & aliases pass; wrong vendor/MPN rejected."""
    # Packaging-suffix variant (GRM155R60J106ME15D in CSV vs GRM155R60J106ME15J target) passes
    ok_variant = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15J",
        FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="murata",
    )
    assert ok_variant.source_vendor == "murata"
    assert ok_variant.source_tier == SourceTier.MANUFACTURER_STRUCTURED

    # Known DB alias passes
    tmp_db.connection.execute(
        """
        INSERT INTO mpn_aliases (
            alias_id, alias_manufacturer_norm, alias_mpn_norm,
            canonical_base_electrical_key, reason, confidence, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "alias-1",
            "tdk",
            "C1005X5R1A106M050BC",
            "tdk:C1005X5R1A106M_ALIAS",
            "test-alias",
            1.0,
            "2026-01-01T00:00:00+00:00",
        ),
    )
    tmp_db.connection.commit()
    ok_alias = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M_ALIAS",
        FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="tdk",
    )
    assert ok_alias.source_vendor == "tdk"
    assert ok_alias.source_tier == SourceTier.MANUFACTURER_STRUCTURED

    blobs_before = int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])

    # Importing TDK fixture against Murata MPN MUST fail before writing any blob/curve
    with pytest.raises(CurveError, match="does not match target"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            "murata:GRM155R60J106ME15",
            FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    # Importing Murata ME05D fixture against Murata ME15 target (different thickness!) MUST fail
    with pytest.raises(CurveError, match="does not match target"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            "murata:GRM155R60J106ME15",
            FIXTURES_DIR / "murata_percent_only_dc_bias.csv",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    assert (
        int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == blobs_before
    )
    assert list_curves(tmp_db, "murata:GRM155R60J106ME15") == []


# ---------------------------------------------------------------------------
# P1-5 Closure Tests: Generic CSV Trust Tier vs Vendor / Explicit Provenance
# ---------------------------------------------------------------------------


def test_p1_5_generic_csv_trust_tier_and_explicit_provenance(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unidentified generic CSVs get DATASHEET_LLM_UNVERIFIED; explicit vendor gets STRUCTURED."""
    # Unidentified generic CSV (both explicit GENERIC and AUTO without vendor header)
    gen_ind = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "coilcraft:XEL4020-222",
        FIXTURES_DIR / "generic_inductor_l_vs_i.csv",
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
    )
    assert gen_ind.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert gen_ind.source_vendor is None

    # Generic Voltage/Capacitance CSV without vendor name must NOT auto-promote to KEMET!
    plain_cap = tmp_path / "plain_cap.csv"
    plain_cap.write_text("Voltage (V),Capacitance (uF)\n0.0,10.0\n3.8,6.0\n", encoding="utf-8")
    gen_cap = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GENERIC_CAP",
        plain_cap,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
    )
    assert gen_cap.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert gen_cap.source_vendor is None

    # Generic CSV with explicit verified vendor provenance gets MANUFACTURER_STRUCTURED
    prov_ind = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "coilcraft:XEL4020-222",
        FIXTURES_DIR / "generic_inductor_l_vs_i.csv",
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
        source_vendor="coilcraft",
    )
    assert prov_ind.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert prov_ind.source_vendor == "coilcraft"

    # CLI --source-vendor works end-to-end
    monkeypatch.setenv("EPF_HOME", str(tmp_path / "cli_home"))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "cli_cfg.toml"))
    app = _make_cli_app()
    runner = CliRunner()
    res_plain = runner.invoke(
        app,
        [
            "curve",
            "import",
            "coilcraft:XEL4020-222",
            "--file",
            str(FIXTURES_DIR / "generic_inductor_l_vs_i.csv"),
            "--type",
            "inductor_l_vs_i",
            "--format",
            "generic",
            "--json",
        ],
    )
    assert res_plain.exit_code == 0, res_plain.output
    assert json.loads(res_plain.output)["data"]["source_tier"] == "datasheet_llm_unverified"

    res_prov = runner.invoke(
        app,
        [
            "curve",
            "import",
            "coilcraft:XEL4020-222",
            "--file",
            str(FIXTURES_DIR / "generic_inductor_l_vs_i.csv"),
            "--type",
            "inductor_l_vs_i",
            "--format",
            "generic",
            "--source-vendor",
            "coilcraft",
            "--json",
        ],
    )
    assert res_prov.exit_code == 0, res_prov.output
    assert json.loads(res_prov.output)["data"]["source_tier"] == "manufacturer_structured"
    assert json.loads(res_prov.output)["data"]["source_vendor"] == "coilcraft"


# ---------------------------------------------------------------------------
# R2 Closure Tests: P1-2 (Strict Width/Units), P1-4 (All Identity Decls), P1-5 (Export Provenance)
# ---------------------------------------------------------------------------

_TDK_HEADER = (
    "TDK Corporation CCV Synthetic Export\n"
    "Part Name,C1005X5R1A106M050BC\n"
    "Temperature,25 C\n"
    "DC Bias,Capacitance\n"
    "V,uF\n"
)


@pytest.mark.parametrize(
    ("name", "bad_csv", "target_key", "expected_row"),
    [
        # Trailing/leading empty cells and single-numeric rows in headerless tables
        ("headerless_trailing_empty_first", "3.8,\n0,10e-6\n5,6e-6\n", "murata:TEST", 1),
        ("headerless_trailing_empty_interior", "0,10e-6\n3.8,\n5,6e-6\n", "murata:TEST", 2),
        ("headerless_trailing_empty_last", "0,10e-6\n5,6e-6\n3.8,\n", "murata:TEST", 3),
        ("headerless_leading_empty_first", ",10e-6\n0,10e-6\n5,6e-6\n", "murata:TEST", 1),
        ("headerless_single_numeric_first", "3.8\n0,10e-6\n5,6e-6\n", "murata:TEST", 1),
        # Standalone unit-row extra-column variants (first / interior / last / trailing comma)
        ("standalone_extra_col_first", "V,uF\n0,10,99\n3.8,3.41\n5,3\n", "murata:TEST", 2),
        ("standalone_extra_col_interior", "V,uF\n0,10\n3.8,10,3.41\n5,3\n", "murata:TEST", 3),
        ("standalone_extra_col_last", "V,uF\n0,10\n3.8,3.41\n5,3,99\n", "murata:TEST", 4),
        ("standalone_trailing_comma", "V,uF\n0,10,\n3.8,3.41\n5,3\n", "murata:TEST", 2),
        # Headerless extra-column variants (first / interior / last)
        ("headerless_extra_col_first", "0,10e-6,99\n3.8,3.41e-6\n5,3e-6\n", "murata:TEST", 1),
        (
            "headerless_extra_col_interior",
            "0,10e-6\n3.8,10e-6,3.41e-6\n5,3e-6\n",
            "murata:TEST",
            2,
        ),
        ("headerless_extra_col_last", "0,10e-6\n3.8,3.41e-6\n5,3e-6,99\n", "murata:TEST", 3),
        # TDK export extra-column variants (first / interior / last)
        (
            "tdk_extra_col_first",
            _TDK_HEADER + "0,10,99\n3.8,5.42\n5,3\n",
            "tdk:C1005X5R1A106M050BC",
            6,
        ),
        (
            "tdk_extra_col_interior",
            _TDK_HEADER + "0,10\n3.8,10,5.42\n5,3\n",
            "tdk:C1005X5R1A106M050BC",
            7,
        ),
        (
            "tdk_extra_col_last",
            _TDK_HEADER + "0,10\n3.8,5.42\n5,3,99\n",
            "tdk:C1005X5R1A106M050BC",
            8,
        ),
        # Unknown unit tokens that previously bypassed _looks_like_partial_unit_row via "x"
        ("unknown_unit_v_ufx", "V,uFx\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("unknown_unit_ufx_v", "uFx,V\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("unknown_unit_v_uf_bad", "V,uF_bad\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("unknown_unit_v_uf_x", "V,uF_x\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("incomplete_unit_row_trailing_empty", "V,\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("incomplete_unit_row_leading_empty", ",uF\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        ("unknown_both_vx_ufx", "Vx,uFx\n0,10\n3.8,3.41\n", "murata:TEST", 1),
        (
            "after_header_unknown_unit_ufx",
            "DC Bias,Capacitance\nV,uFx\n0,10\n3.8,3.41\n",
            "murata:TEST",
            2,
        ),
        (
            "after_header_unit_width_mismatch",
            "DC Bias,Capacitance\nV,uF,%\n0,10\n3.8,3.41\n",
            "murata:TEST",
            2,
        ),
    ],
)
def test_r2_p1_2_malformed_width_and_unknown_units_rejected_cleanly(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    bad_csv: str,
    target_key: str,
    expected_row: int,
) -> None:
    """R2 P1-2: malformed widths, trailing empty cells, and unknown units raise CurveError."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(bad_csv, encoding="utf-8")

    with pytest.raises(CurveError, match=rf"row {expected_row}\b"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            target_key,
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    assert list_curves(tmp_db, target_key) == []
    assert int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0
    assert list(tmp_blobs.root.rglob("*")) == [] or all(
        p.is_dir() for p in tmp_blobs.root.rglob("*")
    )


def test_r2_p1_2_excel_padded_title_still_parses_cleanly() -> None:
    """Excel-padded non-numeric title/header rows remain accepted while sample width is strict."""
    padded_tdk = (
        "TDK Corporation CCV Synthetic Export,,\n"
        "Part Name,C1005X5R1A106M050BC,\n"
        "Temperature,25 C,\n"
        "DC Bias,Capacitance,\n"
        "V,uF,\n"
        "0.0,10.00\n"
        "3.5,5.75\n"
        "4.0,5.20\n"
    )
    curve = parse_curve_csv_text(
        padded_tdk,
        base_electrical_key="tdk:C1005X5R1A106M050BC",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="tdk",
    )
    assert curve.metadata_json.get("csv_format") == "tdk"
    assert curve.source_vendor == "tdk"
    assert curve.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert evaluate_curve(curve, 3.8).value == pytest.approx(5.42e-6)


@pytest.mark.parametrize(
    ("name", "csv_text", "target_key"),
    [
        # TDK fixture + injected Murata identity AFTER Part Name (exact R2 P1-4 repro)
        (
            "tdk_injected_murata_after_part_name",
            (
                "TDK Corporation CCV Synthetic Export\n"
                "Part Name,C1005X5R1A106M050BC\n"
                "Manufacturer,Murata\n"
                "MPN,GRM155R60J106ME15D\n"
                "Temperature,25 C\n"
                "DC Bias,Capacitance\n"
                "V,uF\n"
                "0.0,10.00\n"
                "3.5,5.75\n"
                "4.0,5.20\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
        # TDK fixture + injected Murata identity BEFORE Part Name
        (
            "tdk_injected_murata_before_part_name",
            (
                "TDK Corporation CCV Synthetic Export\n"
                "Manufacturer,Murata\n"
                "MPN,GRM155R60J106ME15D\n"
                "Part Name,C1005X5R1A106M050BC\n"
                "Temperature,25 C\n"
                "DC Bias,Capacitance\n"
                "V,uF\n"
                "0.0,10.00\n"
                "3.5,5.75\n"
                "4.0,5.20\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
        # Same conflict targeting TDK must also fail
        (
            "tdk_injected_murata_against_tdk_target",
            (
                "TDK Corporation CCV Synthetic Export\n"
                "Part Name,C1005X5R1A106M050BC\n"
                "Manufacturer,Murata\n"
                "MPN,GRM155R60J106ME15D\n"
                "DC Bias,Capacitance\n"
                "V,uF\n"
                "0.0,10.00\n"
                "4.0,5.20\n"
            ),
            "tdk:C1005X5R1A106M050BC",
        ),
        # Mixed labels (Part Name + MPN) with no vendor banner, both orders
        (
            "mixed_part_name_then_mpn",
            (
                "Part Name,C1005X5R1A106M050BC\n"
                "MPN,GRM155R60J106ME15D\n"
                "Voltage (V),Capacitance (uF)\n"
                "0.0,10.0\n"
                "3.8,5.42\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
        (
            "mixed_mpn_then_part_name",
            (
                "MPN,GRM155R60J106ME15D\n"
                "Part Name,C1005X5R1A106M050BC\n"
                "Voltage (V),Capacitance (uF)\n"
                "0.0,10.0\n"
                "3.8,5.42\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
        # Banner + conflicting Manufacturer (both orders)
        (
            "banner_then_conflicting_manufacturer",
            (
                "TDK Corporation CCV Synthetic Export\n"
                "Manufacturer,Murata\n"
                "Voltage (V),Capacitance (uF)\n"
                "0.0,10.0\n"
                "3.8,5.42\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
        (
            "conflicting_manufacturer_then_banner",
            (
                "Manufacturer,Murata\n"
                "TDK Corporation CCV Synthetic Export\n"
                "Voltage (V),Capacitance (uF)\n"
                "0.0,10.0\n"
                "3.8,5.42\n"
            ),
            "murata:GRM155R60J106ME15",
        ),
    ],
)
def test_r2_p1_4_conflicting_identity_declarations_rejected(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    csv_text: str,
    target_key: str,
) -> None:
    """R2 P1-4: conflicting manufacturer or MPN declarations raise CurveError with zero writes."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(csv_text, encoding="utf-8")

    with pytest.raises(CurveError, match=r"row \d+"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            target_key,
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    assert list_curves(tmp_db, target_key) == []
    assert int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0
    assert list(tmp_blobs.root.rglob("*")) == [] or all(
        p.is_dir() for p in tmp_blobs.root.rglob("*")
    )


def test_r2_p1_4_equivalent_repeated_declarations_variants_and_aliases_still_pass(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Equivalent repeated MPN/manufacturer declarations, packaging variants, & aliases pass."""
    # Repeated equivalent manufacturer & MPN
    rep_tdk = tmp_path / "rep_tdk.csv"
    rep_tdk.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Manufacturer,TDK Corporation\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "MPN,C1005X5R1A106M050BC\n"
            "DC Bias,Capacitance\n"
            "V,uF\n"
            "0.0,10.0\n"
            "3.8,5.42\n"
        ),
        encoding="utf-8",
    )
    c_rep = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M050BC",
        rep_tdk,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="tdk",
    )
    assert c_rep.metadata_json.get("csv_manufacturer") == "tdk"
    assert c_rep.metadata_json.get("csv_part_number") == "C1005X5R1A106M050BC"
    assert c_rep.source_vendor == "tdk"
    assert c_rep.source_tier == SourceTier.MANUFACTURER_STRUCTURED

    # Repeated packaging variants (Murata D vs J suffix)
    rep_murata = tmp_path / "rep_murata.csv"
    rep_murata.write_text(
        (
            "# Murata SimSurfing Synthetic DC Bias Export\n"
            "Manufacturer,Murata Electronics\n"
            "Part Number,GRM155R60J106ME15D\n"
            "MPN,GRM155R60J106ME15J\n"
            "DC Bias [V],Capacitance [uF]\n"
            "0.0,10.0\n"
            "3.8,3.41\n"
        ),
        encoding="utf-8",
    )
    c_var = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        rep_murata,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="murata",
    )
    assert c_var.metadata_json.get("csv_manufacturer") == "murata"
    assert c_var.metadata_json.get("csv_part_number") == "GRM155R60J106ME15D"
    assert c_var.source_vendor == "murata"
    assert c_var.source_tier == SourceTier.MANUFACTURER_STRUCTURED


@pytest.mark.parametrize(
    ("name", "csv_text", "csv_format"),
    [
        (
            "trailing_comment_tdk",
            "Voltage (V),Capacitance (uF)\n0,10\n3.8,6\n# compare against TDK later\n",
            CurveCsvFormat.AUTO,
        ),
        (
            "preamble_comment_tdk",
            "# compare against TDK later\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
            CurveCsvFormat.AUTO,
        ),
        (
            "preamble_comment_murata",
            "# note: see Murata later\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
            CurveCsvFormat.AUTO,
        ),
        (
            "preamble_comment_kemet",
            "# compare with KEMET\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
            CurveCsvFormat.AUTO,
        ),
        (
            "trailing_banner_after_samples",
            "Voltage (V),Capacitance (uF)\n0,10\n3.8,6\n# Murata SimSurfing Synthetic Export\n",
            CurveCsvFormat.AUTO,
        ),
        (
            "explicit_format_without_banner_or_vendor",
            "DC Bias [V],Capacitance [uF]\n0,10\n3.8,6\n",
            CurveCsvFormat.MURATA,
        ),
    ],
)
def test_r2_p1_5_incidental_vendor_mentions_do_not_grant_manufacturer_trust(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    csv_text: str,
    csv_format: CurveCsvFormat,
) -> None:
    """R2 P1-5: incidental vendor mentions never promote generic CSVs to MANUFACTURER_STRUCTURED."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(csv_text, encoding="utf-8")

    curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "acme:GENERIC_MLCC",
        csv_file,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=csv_format,
    )
    assert curve.source_vendor is None
    assert curve.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED


def test_r4_p1_5_option_a_shipped_fixtures_require_explicit_source_vendor(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Option A: all 4 shipped vendor fixtures parse layout/values, but need source_vendor."""
    fixtures = [
        (
            "murata_grm155r60j106me15_dc_bias.csv",
            "murata:GRM155R60J106ME15",
            CurveCsvFormat.MURATA,
            "murata",
            3.8,
            3.41e-6,
        ),
        (
            "murata_percent_only_dc_bias.csv",
            "murata:GRM155R60J106ME05",
            CurveCsvFormat.MURATA,
            "murata",
            3.0,
            4.0e-6,
        ),
        (
            "tdk_c1005x5r1a106m_dc_bias.csv",
            "tdk:C1005X5R1A106M050BC",
            CurveCsvFormat.TDK,
            "tdk",
            3.8,
            5.42e-6,
        ),
        (
            "kemet_c0402c106m9pactu_dc_bias.csv",
            "kemet:C0402C106M9PACTU",
            CurveCsvFormat.KEMET,
            "kemet",
            3.8,
            3.78e-6,
        ),
    ]
    for filename, key, expected_fmt, expected_vendor, eval_v, expected_cap_f in fixtures:
        # 1. Without source_vendor (both AUTO and explicit vendor csv_format) -> UNVERIFIED
        for req_fmt in (CurveCsvFormat.AUTO, expected_fmt):
            unverified = import_curve_csv(
                tmp_db,
                tmp_blobs,
                key,
                FIXTURES_DIR / filename,
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                csv_format=req_fmt,
            )
            assert unverified.metadata_json.get("csv_format") == expected_fmt.value, filename
            assert evaluate_curve(unverified, eval_v).value == pytest.approx(expected_cap_f)
            assert unverified.source_vendor is None, f"{filename} ({req_fmt.value})"
            assert unverified.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED, (
                f"{filename} ({req_fmt.value})"
            )

        # 2. With explicit source_vendor -> MANUFACTURER_STRUCTURED
        verified = import_curve_csv(
            tmp_db,
            tmp_blobs,
            key,
            FIXTURES_DIR / filename,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            source_vendor=expected_vendor,
        )
        assert verified.metadata_json.get("csv_format") == expected_fmt.value, filename
        assert evaluate_curve(verified, eval_v).value == pytest.approx(expected_cap_f)
        assert verified.source_vendor == expected_vendor, filename
        assert verified.source_tier == SourceTier.MANUFACTURER_STRUCTURED, filename


# ---------------------------------------------------------------------------
# R3 Closure Tests: P1-2 (Incomplete Separate Unit Rows) & P1-5 (Export Banner Grammar)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "bad_csv", "target_key", "expected_row"),
    [
        (
            "tdk_post_header_missing_x_unit",
            (
                "TDK Corporation CCV Synthetic Export\n"
                "Part Name,C1005X5R1A106M050BC\n"
                "Temperature,25 C\n"
                "DC Bias,Capacitance\n"
                ",uF\n"
                "0,10\n"
                "3800,3.41\n"
                "5000,3\n"
            ),
            "tdk:C1005X5R1A106M050BC",
            5,
        ),
        (
            "post_header_missing_y_unit",
            "DC Bias,Capacitance\nV,\n0,10\n3.8,3.41\n5,3\n",
            "murata:TEST",
            2,
        ),
        (
            "post_header_3col_interior_missing_selected_y_unit",
            "DC Bias,Capacitance,Change\nV,,%\n0,10,0\n3.8,3.41,-65.9\n5,3,-70\n",
            "murata:TEST",
            2,
        ),
        (
            "post_header_3col_leading_missing_selected_x_unit",
            "DC Bias,Capacitance,Change\n,uF,%\n0,10,0\n3.8,3.41,-65.9\n5,3,-70\n",
            "murata:TEST",
            2,
        ),
        (
            "standalone_3col_interior_missing_unit",
            "V,,%\n0,10,0\n3.8,3.41,-65.9\n5,3,-70\n",
            "murata:TEST",
            1,
        ),
        (
            "standalone_3col_leading_missing_unit",
            ",V,uF\n0,0,10\n1,3.8,3.41\n",
            "murata:TEST",
            1,
        ),
    ],
)
def test_r3_p1_2_incomplete_unit_rows_rejected_with_zero_writes(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    bad_csv: str,
    target_key: str,
    expected_row: int,
) -> None:
    """R3 P1-2: post-header and standalone unit rows omitting axis units raise CurveError."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(bad_csv, encoding="utf-8")

    with pytest.raises(CurveError, match=rf"row {expected_row}\b"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            target_key,
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    assert list_curves(tmp_db, target_key) == []
    assert int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0
    assert list(tmp_blobs.root.rglob("*")) == [] or all(
        p.is_dir() for p in tmp_blobs.root.rglob("*")
    )


def test_r3_p1_2_pick_columns_requires_non_empty_units_when_unit_row_present() -> None:
    """Defense-in-depth: _pick_columns never defaults to SI if unit_info omits x or y unit."""
    from epf.silicon_truth.curves import _pick_columns

    with pytest.raises(CurveError, match=r"row 5\b"):
        _pick_columns(
            (4, ["DC Bias", "Capacitance"]),
            (5, ["", "uF"]),
            fmt=CurveCsvFormat.TDK,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )

    with pytest.raises(CurveError, match=r"row 2\b"):
        _pick_columns(
            (1, ["DC Bias", "Capacitance", "Change"]),
            (2, ["V", "", "%"]),
            fmt=CurveCsvFormat.GENERIC,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
        )


def test_r3_p1_2_fully_specified_mv_uf_unit_row_evaluates_accurately(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Positive control: complete mV,uF unit row evaluates 3.41 uF at 3.8 V."""
    csv_file = tmp_path / "tdk_mv_uf.csv"
    csv_file.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "Temperature,25 C\n"
            "DC Bias,Capacitance\n"
            "mV,uF\n"
            "0,10\n"
            "3800,3.41\n"
            "5000,3\n"
        ),
        encoding="utf-8",
    )
    curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M050BC",
        csv_file,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
    )
    assert curve.x_unit == "V"
    assert curve.y_unit == "F"
    assert evaluate_curve(curve, 3.8).value == pytest.approx(3.41e-6)


@pytest.mark.parametrize(
    ("name", "banner_line"),
    [
        ("tdk_seat_unavailable_bench_repro", "TDK SEAT unavailable - using bench data"),
        ("tdk_corp_datasheet_compare", "# TDK Corporation datasheet to compare later"),
        ("tdk_comparison_ccv_pending", "# TDK comparison with CCV pending"),
        ("commented_tdk_ccv_export", "# TDK Corporation CCV Synthetic Export"),
        ("murata_simsurfing_compare_later", "# Murata SimSurfing data to compare later"),
        ("kemet_ksim_compare_later", "# KEMET K-Sim export to compare later"),
    ],
)
def test_r3_p1_5_vendor_prefixed_incidental_comments_never_manufacture_trust(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
    name: str,
    banner_line: str,
) -> None:
    """R3/R4 P1-5: incidental vendor notes & SEAT bench repro stay unverified (vendor=None)."""
    csv_file = tmp_path / f"{name}.csv"
    csv_file.write_text(
        f"{banner_line}\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
        encoding="utf-8",
    )
    curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "acme:GENERIC_MLCC",
        csv_file,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
    )
    assert curve.metadata_json.get("csv_format") == "generic"
    assert evaluate_curve(curve, 3.8).value == pytest.approx(6.0e-6)
    assert curve.source_vendor is None
    assert curve.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED


@pytest.mark.parametrize(
    "placeholder_vendor",
    ["", "   ", "auto", "AUTO", "generic", "Generic", "unknown", "UNKNOWN", "none", "None"],
)
def test_r4_p1_5_option_a_placeholder_source_vendor_stays_unverified(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placeholder_vendor: str,
) -> None:
    """Option A: placeholder source_vendor values never grant MANUFACTURER_STRUCTURED."""
    # Even on a genuine vendor export fixture, placeholder source_vendor stays UNVERIFIED
    curve_tdk = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M050BC",
        FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        source_vendor=placeholder_vendor,
    )
    assert curve_tdk.metadata_json.get("csv_format") == "tdk"
    assert curve_tdk.source_vendor is None
    assert curve_tdk.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED

    # And via CLI `--source-vendor`
    monkeypatch.setenv("EPF_HOME", str(tmp_path / "epf_home"))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "cfg.toml"))
    app = _make_cli_app()
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "curve",
            "import",
            "tdk:C1005X5R1A106M050BC",
            "--file",
            str(FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv"),
            "--type",
            "dc_bias_cap_vs_v",
            "--format",
            "auto",
            "--source-vendor",
            placeholder_vendor,
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)["data"]
    assert data["source_vendor"] is None
    assert data["source_tier"] == "datasheet_llm_unverified"


def test_r4_p1_5_option_a_cli_vendor_fixture_without_and_with_source_vendor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option A CLI: vendor fixture without --source-vendor is unverified; with it is structured."""
    monkeypatch.setenv("EPF_HOME", str(tmp_path / "epf_home"))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "cfg.toml"))
    app = _make_cli_app()
    runner = CliRunner()

    res_unverified = runner.invoke(
        app,
        [
            "curve",
            "import",
            "tdk:C1005X5R1A106M050BC",
            "--file",
            str(FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv"),
            "--type",
            "dc_bias_cap_vs_v",
            "--format",
            "auto",
            "--json",
        ],
    )
    assert res_unverified.exit_code == 0, res_unverified.output
    unv_data = json.loads(res_unverified.output)["data"]
    assert unv_data["source_vendor"] is None
    assert unv_data["source_tier"] == "datasheet_llm_unverified"

    res_verified = runner.invoke(
        app,
        [
            "curve",
            "import",
            "tdk:C1005X5R1A106M050BC",
            "--file",
            str(FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv"),
            "--type",
            "dc_bias_cap_vs_v",
            "--format",
            "auto",
            "--source-vendor",
            "tdk",
            "--json",
        ],
    )
    assert res_verified.exit_code == 0, res_verified.output
    ver_data = json.loads(res_verified.output)["data"]
    assert ver_data["source_vendor"] == "tdk"
    assert ver_data["source_tier"] == "manufacturer_structured"


# ---------------------------------------------------------------------------
# FU-021 Tests: upsert_curve validation, legacy rows, alias preamble, CLI scope
# ---------------------------------------------------------------------------


def test_fu021_upsert_curve_validates_before_sql_and_legacy_rows_handled_gracefully(
    tmp_path: Path,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """upsert_curve rejects mutated non-canonical axes pre-SQL; legacy rows don't crash list."""
    valid = BehavioralCurve(
        base_electrical_key="murata:FU021_CAP",
        package_code="0402",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="F",
        points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=4.0, y=3.5e-6)],
    )

    # 1. Mutated model_copy rejected before inserting into SQLite.
    mutated_new = valid.model_copy(update={"y_unit": "uF"})
    with pytest.raises((CurveError, ValidationError), match="canonical y_unit"):
        upsert_curve(tmp_db, mutated_new)
    assert list_curves(tmp_db, "murata:FU021_CAP") == []
    curve_count = int(
        tmp_db.connection.execute("SELECT COUNT(*) FROM behavioral_curves").fetchone()[0]
    )
    assert curve_count == 0

    # 2. Persist valid curve, then attempt invalid update -> existing SQLite row stays intact.
    persisted = upsert_curve(tmp_db, valid)
    mutated_update = persisted.model_copy(update={"y_unit": "uF"})
    with pytest.raises((CurveError, ValidationError), match="canonical y_unit"):
        upsert_curve(tmp_db, mutated_update)
    reloaded = get_curve(tmp_db, persisted.curve_id)
    assert reloaded is not None
    assert reloaded.y_unit == "F"

    # 3. Insert a legacy invalid row directly into SQLite (bypassing upsert_curve).
    tmp_db.connection.execute(
        """
        INSERT INTO behavioral_curves (
            curve_id, scope, base_electrical_key, package_code, curve_type,
            x_key, x_unit, y_key, y_unit, conditions_json, points_json,
            source_tier, source_vendor, source_blob_sha256, metadata_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "legacy-bad-curve-1",
            Scope.GLOBAL.value,
            "murata:FU021_CAP",
            "0402",
            CurveType.DC_BIAS_CAP_VS_V.value,
            "vdc_v",
            "V",
            "capacitance_eff_f",
            "uF",  # Legacy invalid non-SI y_unit
            "{}",
            json.dumps([{"x": 0.0, "y": 10.0}, {"x": 4.0, "y": 3.5}]),
            SourceTier.MANUFACTURER_STRUCTURED.value,
            "murata",
            None,
            "{}",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    tmp_db.connection.commit()

    # list_curves skips legacy invalid row and returns unrelated valid curve cleanly.
    listed = list_curves(tmp_db, "murata:FU021_CAP")
    assert [c.curve_id for c in listed] == [persisted.curve_id]

    # get_curve on legacy invalid ID raises a clear typed CurveError.
    with pytest.raises(CurveError, match="legacy-bad-curve-1"):
        get_curve(tmp_db, "legacy-bad-curve-1")

    # CLI `epf curve get` surfaces CurveError cleanly as Usage Error (exit code 2).
    epf_home = tmp_path / "cli_legacy_home"
    epf_home.mkdir()
    with _make_db(epf_home, "kb.sqlite") as cli_db:
        cli_db.connection.execute(
            """
            INSERT INTO behavioral_curves (
                curve_id, scope, base_electrical_key, package_code, curve_type,
                x_key, x_unit, y_key, y_unit, conditions_json, points_json,
                source_tier, source_vendor, source_blob_sha256, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-bad-cli",
                Scope.GLOBAL.value,
                "murata:FU021_CAP",
                "0402",
                CurveType.DC_BIAS_CAP_VS_V.value,
                "vdc_v",
                "V",
                "capacitance_eff_f",
                "uF",
                "{}",
                json.dumps([{"x": 0.0, "y": 10.0}, {"x": 4.0, "y": 3.5}]),
                SourceTier.MANUFACTURER_STRUCTURED.value,
                "murata",
                None,
                "{}",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        cli_db.connection.commit()

    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "cfg.toml"))
    runner = CliRunner()
    res = runner.invoke(_make_cli_app(), ["curve", "get", "legacy-bad-cli", "--json"])
    assert res.exit_code == 2
    assert json.loads(res.output)["ok"] is False


def test_fu021_preamble_repeated_mpn_alias_equivalence_passes_and_conflicts_reject(
    tmp_path: Path,
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Repeated preamble MPNs resolving to same canonical target via mpn_aliases pass."""
    tmp_db.connection.execute(
        """
        INSERT INTO mpn_aliases (
            alias_id, alias_manufacturer_norm, alias_mpn_norm,
            canonical_base_electrical_key, reason, confidence, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "alias-fu021",
            "tdk",
            "C1005X5R1A106M050BC",
            "tdk:C1005X5R1A106M_ALIAS",
            "vendor-alias",
            1.0,
            "2026-01-01T00:00:00+00:00",
        ),
    )
    tmp_db.connection.commit()

    # Forward order: Part Name (alias) + MPN (canonical target)
    csv_fwd = tmp_path / "alias_fwd.csv"
    csv_fwd.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "MPN,C1005X5R1A106M_ALIAS\n"
            "DC Bias,Capacitance\n"
            "V,uF\n"
            "0.0,10.0\n"
            "3.8,5.42\n"
        ),
        encoding="utf-8",
    )
    c_fwd = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M_ALIAS",
        csv_fwd,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="tdk",
    )
    assert evaluate_curve(c_fwd, 3.8).value == pytest.approx(5.42e-6)

    # Reverse order: MPN (canonical target) + Part Name (alias)
    csv_rev = tmp_path / "alias_rev.csv"
    csv_rev.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "MPN,C1005X5R1A106M_ALIAS\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "DC Bias,Capacitance\n"
            "V,uF\n"
            "0.0,10.0\n"
            "3.8,5.42\n"
        ),
        encoding="utf-8",
    )
    c_rev = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "tdk:C1005X5R1A106M_ALIAS",
        csv_rev,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        source_vendor="tdk",
    )
    assert evaluate_curve(c_rev, 3.8).value == pytest.approx(5.42e-6)

    # Genuinely conflicting MPNs still reject with zero writes
    blobs_before = int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0])
    csv_bad = tmp_path / "alias_conflict.csv"
    csv_bad.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "MPN,C1005X5R1A106M_UNRELATED\n"
            "DC Bias,Capacitance\n"
            "V,uF\n"
            "0.0,10.0\n"
            "3.8,5.42\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(CurveError, match="Conflicting CSV preamble part declarations"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            "tdk:C1005X5R1A106M_ALIAS",
            csv_bad,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            source_vendor="tdk",
        )
    assert (
        int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == blobs_before
    )


def test_fu021_cli_scope_project_resolves_global_mpn_without_leaking_global_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--scope project resolves globally known MPNs while returning ONLY project artifacts."""
    epf_home = tmp_path / "epf_home"
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "config.toml"))

    global_blobs = BlobStore(epf_home / "blobs")
    with _make_db(epf_home, "kb.sqlite") as gdb:
        # Seed two globally known public parts (neither exists in project local.sqlite).
        gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="GRM155R60J106ME15D",
                mpn_display="GRM155R60J106ME15D",
                base_electrical_key="murata:GRM155R60J106ME15",
                category="capacitors",
                package_code="0402",
                scope=Scope.GLOBAL,
                lifecycle_status=LifecycleStatus.ACTIVE,
            )
        )
        gdb.upsert_part(
            CanonicalPart(
                manufacturer_norm="tdk",
                manufacturer_display="TDK",
                mpn_norm="C1005X5R1A106M050BC",
                mpn_display="C1005X5R1A106M050BC",
                base_electrical_key="tdk:C1005X5R1A106M050BC",
                category="capacitors",
                package_code="0402",
                scope=Scope.GLOBAL,
                lifecycle_status=LifecycleStatus.ACTIVE,
            )
        )
        # Global curve (3.41 uF @ 3.8 V) & global SPICE model for Murata part
        import_curve_csv(
            gdb,
            global_blobs,
            "murata:GRM155R60J106ME15",
            FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            package_code="0402",
            source_vendor="murata",
            scope=Scope.GLOBAL,
        )
        link_simulation_model(
            gdb,
            global_blobs,
            "murata:GRM155R60J106ME15",
            SimulationModelType.SPICE,
            FIXTURES_DIR / "sample_mlcc.lib",
            package_code="0402",
            scope=Scope.GLOBAL,
        )
        # Global-only curve & model for TDK part (NO project artifacts)
        import_curve_csv(
            gdb,
            global_blobs,
            "tdk:C1005X5R1A106M050BC",
            FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            package_code="0402",
            source_vendor="tdk",
            scope=Scope.GLOBAL,
        )
        link_simulation_model(
            gdb,
            global_blobs,
            "tdk:C1005X5R1A106M050BC",
            SimulationModelType.SPICE,
            FIXTURES_DIR / "sample_mlcc.lib",
            package_code="0402",
            scope=Scope.GLOBAL,
        )

    app = _make_cli_app()
    runner = CliRunner()

    # Import a project-scoped curve (distinct 6.20 uF @ 3.8 V) & S2P model using global MPN
    proj_csv = tmp_path / "proj_bench.csv"
    proj_csv.write_text("DC Bias [V],Capacitance [uF]\n0.0,10.0\n3.8,6.20\n5.0,5.0\n")
    r_imp = runner.invoke(
        app,
        [
            "curve",
            "import",
            "GRM155R60J106ME15D",
            "--file",
            str(proj_csv),
            "--type",
            "dc_bias_cap_vs_v",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_imp.exit_code == 0, r_imp.output
    proj_curve_id = json.loads(r_imp.output)["data"]["curve_id"]

    r_mod = runner.invoke(
        app,
        [
            "model",
            "link",
            "GRM155R60J106ME15D",
            "--type",
            "s2p",
            "--file",
            str(FIXTURES_DIR / "sample_mlcc.s2p"),
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_mod.exit_code == 0, r_mod.output
    proj_model_id = json.loads(r_mod.output)["data"]["model_id"]

    # 1. curve list --scope project finds the project curve (NOT the global curve)
    r_clist = runner.invoke(
        app,
        [
            "curve",
            "list",
            "GRM155R60J106ME15D",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_clist.exit_code == 0, r_clist.output
    clist_data = json.loads(r_clist.output)["data"]
    assert clist_data["base_electrical_key"] == "murata:GRM155R60J106ME15"
    assert clist_data["count"] == 1
    assert clist_data["curves"][0]["curve_id"] == proj_curve_id
    assert clist_data["curves"][0]["scope"] == "project"

    # 2. model list --scope project finds ONLY the project S2P model (NOT the global SPICE)
    r_mlist = runner.invoke(
        app,
        [
            "model",
            "list",
            "GRM155R60J106ME15D",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_mlist.exit_code == 0, r_mlist.output
    mlist_data = json.loads(r_mlist.output)["data"]
    assert mlist_data["base_electrical_key"] == "murata:GRM155R60J106ME15"
    assert mlist_data["count"] == 1
    assert mlist_data["models"][0]["model_id"] == proj_model_id
    assert mlist_data["models"][0]["scope"] == "project"

    # 3. curve eval --scope project evaluates the project curve (6.20 uF, not global 3.41 uF)
    r_ceval = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "GRM155R60J106ME15D",
            "--type",
            "dc_bias_cap_vs_v",
            "--at",
            "3.8V",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_ceval.exit_code == 0, r_ceval.output
    ceval_data = json.loads(r_ceval.output)["data"]
    assert ceval_data["scope"] == "project"
    assert ceval_data["curve_id"] == proj_curve_id
    assert ceval_data["value"] == pytest.approx(6.20e-6)

    # 4. Global-only TDK part has ZERO project artifacts -> --scope project never leaks global
    r_tdk_c = runner.invoke(
        app,
        [
            "curve",
            "list",
            "C1005X5R1A106M050BC",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_tdk_c.exit_code == 0, r_tdk_c.output
    assert json.loads(r_tdk_c.output)["data"]["count"] == 0

    r_tdk_m = runner.invoke(
        app,
        [
            "model",
            "list",
            "C1005X5R1A106M050BC",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_tdk_m.exit_code == 0, r_tdk_m.output
    assert json.loads(r_tdk_m.output)["data"]["count"] == 0

    r_tdk_eval = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "C1005X5R1A106M050BC",
            "--type",
            "dc_bias_cap_vs_v",
            "--at",
            "3.8V",
            "--scope",
            "project",
            "--project-root",
            str(proj_root),
            "--json",
        ],
    )
    assert r_tdk_eval.exit_code == 2


# ---------------------------------------------------------------------------
# Verify-BL-A R1 Closure Tests: P1-3 (Malformed Legacy Digest BlobError Guard)
# ---------------------------------------------------------------------------


def test_p1_3_malformed_legacy_source_blob_sha256_isolated_in_model_store_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P1-3: source_blob_sha256='bad' wraps into ValidationError/CurveError and skips cleanly."""
    import logging
    import sqlite3

    from pydantic import ValidationError

    # 1. BehavioralCurve validator converts BlobError to ValueError -> Pydantic ValidationError
    with pytest.raises(ValidationError, match="Invalid SHA-256"):
        BehavioralCurve(
            base_electrical_key="murata:BAD_SHA_TEST",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=5e-6)],
            source_blob_sha256="bad",
        )

    epf_home = tmp_path / "epf_home"
    monkeypatch.setenv("EPF_HOME", str(epf_home))
    monkeypatch.setenv("EPF_CONFIG", str(tmp_path / "no_cfg.toml"))

    db_path = epf_home / "kb.sqlite"
    with Database(db_path) as db:
        db.migrate()
        valid = upsert_curve(
            db,
            BehavioralCurve(
                base_electrical_key="murata:BAD_SHA_TEST",
                package_code="0402",
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                x_key="vdc_v",
                x_unit="V",
                y_key="capacitance_eff_f",
                y_unit="F",
                points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=5e-6)],
            ),
        )
        # Insert a legacy malformed row with source_blob_sha256='bad'
        bad_id = "curve-legacy-bad-sha"
        db.connection.execute(
            """
            INSERT INTO behavioral_curves (
                curve_id, scope, base_electrical_key, package_code, curve_type,
                x_key, x_unit, y_key, y_unit, conditions_json, points_json,
                source_tier, source_vendor, source_blob_sha256, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bad_id,
                "global",
                "murata:BAD_SHA_TEST",
                "0402",
                "dc_bias_cap_vs_v",
                "vdc_v",
                "V",
                "capacitance_eff_f",
                "F",
                "{}",
                '[{"x": 0.0, "y": 1e-5}, {"x": 5.0, "y": 4e-6}]',
                "manufacturer_structured",
                "murata",
                "bad",
                "{}",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        db.connection.commit()

        # 2. list_curves skips malformed row with warning & preserves valid sibling
        with caplog.at_level(logging.WARNING, logger="epf.silicon_truth.curves"):
            listed = list_curves(db, "murata:BAD_SHA_TEST")
        assert [c.curve_id for c in listed] == [valid.curve_id]
        assert any(bad_id in rec.message for rec in caplog.records)

        # 3. get_curve raises typed CurveError (NOT raw BlobError)
        with pytest.raises(CurveError, match="invalid"):
            get_curve(db, bad_id)

        # 4. Genuine sqlite3.Error still propagates (never swallowed)
        db.close()
        with pytest.raises(sqlite3.Error):
            list_curves(db, "murata:BAD_SHA_TEST")

    # 5. CLI `epf curve get` returns JSON envelope with ExitCode.USAGE_ERROR (exit 2)
    #    and `epf curve eval` evaluates valid sibling cleanly despite bad legacy row.
    app = _make_cli_app()
    runner = CliRunner()
    res_get = runner.invoke(app, ["curve", "get", bad_id, "--json"])
    assert res_get.exit_code == 2, res_get.output
    get_payload = json.loads(res_get.output)
    assert get_payload["ok"] is False
    assert bad_id in get_payload["data"]["error"]

    res_eval = runner.invoke(
        app,
        [
            "curve",
            "eval",
            "murata:BAD_SHA_TEST",
            "--type",
            "dc_bias_cap_vs_v",
            "--package",
            "0402",
            "--at",
            "2.5V",
            "--json",
        ],
    )
    assert res_eval.exit_code == 0, res_eval.output
    eval_payload = json.loads(res_eval.output)
    assert eval_payload["ok"] is True
    assert eval_payload["data"]["curve_id"] == valid.curve_id
    assert eval_payload["data"]["value"] == pytest.approx(7.5e-6)
