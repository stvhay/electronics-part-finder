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
    # 1. Murata SimSurfing (auto-detected)
    murata = import_curve_csv(
        tmp_db,
        tmp_blobs,
        "murata:GRM155R60J106ME15",
        FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
    )
    assert murata.source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert murata.source_vendor == "murata"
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
    )
    assert tdk.source_vendor == "tdk"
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
    )
    assert kemet.source_vendor == "kemet"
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

    # 1. curve import (Murata CSV)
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

    # 4. curve eval (in-domain @ 3.8V)
    ev = runner.invoke(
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
