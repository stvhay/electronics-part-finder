"""Unit tests for typed SI constraint parser, 3-valued evaluation, ranking, and hooks."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)
from epf.sourcing.query import (
    ConstraintParseError,
    evaluate_part,
    parse_constraint,
    search_parts,
)


def _make_db(tmp_path: Path, name: str = "kb.sqlite") -> Database:
    db = Database(tmp_path / name)
    db.migrate()
    return db


def test_parse_constraint_si_units_and_conditions() -> None:
    c1 = parse_constraint("rds_on_ohm@vgs=1.8 <= 0.025")
    assert c1.attr_key == "rds_on_ohm"
    assert c1.conditions == {"vgs_v": 1.8}
    assert c1.operator == "<="
    assert c1.target_num == pytest.approx(0.025)

    c2 = parse_constraint("rds_on_ohm@vgs=1.8V,id=1A <= 25mohm")
    assert c2.conditions == {"id_a": 1.0, "vgs_v": 1.8}
    assert c2.target_num == pytest.approx(0.025)

    c3 = parse_constraint("max_height_m <= 0.65mm")
    assert c3.target_num == pytest.approx(0.00065)
    assert c3.target_dimension == "length"

    c4 = parse_constraint("capacitance_f >= 10uF")
    assert c4.target_num == pytest.approx(1e-5)
    assert c4.target_dimension == "capacitance"

    c5 = parse_constraint("lifecycle_status == active")
    assert c5.target_str == "active"

    c6 = parse_constraint("category == capacitors")
    assert c6.target_str == "capacitors"

    # Error cases: bad syntax, non-numeric ordering, unit dimension mismatch
    with pytest.raises(ConstraintParseError):
        parse_constraint("not a valid constraint")
    with pytest.raises(ConstraintParseError):
        parse_constraint("rds_on_ohm <= active")
    with pytest.raises(ConstraintParseError):
        parse_constraint("max_height_m <= 10uF")


def test_three_valued_evaluation_and_enrich_hints() -> None:
    mosfet = CanonicalPart(
        manufacturer_norm="onsemi",
        manufacturer_display="onsemi",
        mpn_norm="NVRGS042N04CLT1G",
        mpn_display="NVRGS042N04CLT1G",
        base_electrical_key="onsemi:NVRGS042N04CLT1G",
        category="mosfets_bjts",
        lifecycle_status=LifecycleStatus.ACTIVE,
        primary_datasheet_url="https://example.com/mosfet.pdf",
    )
    # Only has Rds(on) at Vgs=10V, NOT Vgs=1.8V
    claim_10v = SpecClaim(
        subject_key=mosfet.base_electrical_key,
        attr_key="rds_on_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.034, "unit": "ohm"},
        conditions_json={"id_a": 5.0, "vgs_v": 10.0},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="digikey"),
        extractor_id="digikey-v4",
    )

    c_1v8 = parse_constraint("rds_on_ohm@vgs=1.8 <= 0.025")
    ev_unknown = evaluate_part(mosfet, [claim_10v], [c_1v8])
    assert ev_unknown.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert ev_unknown.missing_attrs == ["rds_on_ohm@vgs_v=1.8"]
    assert any("epf datasheet locate NVRGS042N04CLT1G" in h for h in ev_unknown.enrich_hints)

    # Add verified 1.8V datasheet claim (18 mOhm <= 25 mOhm) -> PASS!
    claim_1v8 = SpecClaim(
        subject_key=mosfet.base_electrical_key,
        attr_key="rds_on_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.018, "unit": "ohm"},
        conditions_json={"id_a": 1.0, "vgs_v": 1.8},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        source_ref=SourceRef(source_doc_sha256="b" * 64, page_num=3),
        verbatim_quote="RDS(on) max 18 mOhm at VGS = 1.8 V",
        extractor_id="agent-tier2",
        verification_status=VerificationStatus.CROSS_CHECKED,
    )
    ev_pass = evaluate_part(
        mosfet,
        [claim_10v, claim_1v8],
        [c_1v8],
        min_trust=SourceTier.DATASHEET_VERIFIED,
    )
    assert ev_pass.verdict == ConstraintVerdict.PASS
    assert ev_pass.missing_attrs == []

    # Stricter threshold (<= 15 mOhm) -> FAIL!
    c_tight = parse_constraint("rds_on_ohm@vgs=1.8 <= 15mohm")
    ev_fail = evaluate_part(mosfet, [claim_10v, claim_1v8], [c_tight])
    assert ev_fail.verdict == ConstraintVerdict.FAIL


def test_min_trust_blocks_distributor_only_claims() -> None:
    cap = CanonicalPart(
        manufacturer_norm="murata",
        manufacturer_display="Murata",
        mpn_norm="GRM155R60J106ME15D",
        mpn_display="GRM155R60J106ME15D",
        base_electrical_key="murata:GRM155R60J106ME15",
        category="capacitors",
        max_height_m=0.00065,
    )
    dist_claim = SpecClaim(
        subject_key=cap.base_electrical_key,
        attr_key="max_height_m",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.00065, "unit": "m"},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="digikey"),
        extractor_id="digikey-v4",
    )
    c_height = parse_constraint("max_height_m <= 0.65mm")

    # Without min_trust -> PASS
    assert evaluate_part(cap, [dist_claim], [c_height]).verdict == ConstraintVerdict.PASS
    # With --min-trust datasheet_verified -> UNKNOWN_SPEC
    ev_trust = evaluate_part(cap, [dist_claim], [c_height], min_trust=SourceTier.DATASHEET_VERIFIED)
    assert ev_trust.verdict == ConstraintVerdict.UNKNOWN_SPEC


def test_ranking_strict_and_openness_hook(tmp_path: Path) -> None:
    with _make_db(tmp_path) as db:
        # Part A: PASS (0.60mm <= 0.65mm)
        p_pass = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="CAP_PASS",
                mpn_display="CAP_PASS",
                base_electrical_key="murata:CAP_PASS",
                category="capacitors",
                max_height_m=0.00060,
                openness_class_summary=OpennessClass.OPEN_NO_BLOB,
            )
        )
        # Part B: UNKNOWN_SPEC (no height)
        p_unk = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="CAP_UNK",
                mpn_display="CAP_UNK",
                base_electrical_key="murata:CAP_UNK",
                category="capacitors",
                max_height_m=None,
            )
        )
        # Part C: FAIL (0.80mm > 0.65mm)
        p_fail = db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="CAP_FAIL",
                mpn_display="CAP_FAIL",
                base_electrical_key="murata:CAP_FAIL",
                category="capacitors",
                max_height_m=0.00080,
            )
        )
        for p, stock, price in (
            (p_pass, 500, "0.05"),
            (p_unk, 1000, "0.03"),
            (p_fail, 200, "0.02"),
        ):
            db.upsert_offer(
                DistributorOffer(
                    provider="digikey",
                    distributor_sku=f"DK-{p.mpn_norm}",
                    part_id=p.part_id,
                    packaging_type=PackagingType.CT,
                    stock_qty=stock,
                    price_breaks=[PriceBreak(qty=1, unit_price=Decimal(price))],
                )
            )

        # Default discovery: PASS first, then UNKNOWN_SPEC, omitting FAIL
        res = search_parts(
            db,
            category="capacitors",
            where=["max_height_m <= 0.65mm"],
            source="local",
        )
        assert [c.part.mpn_norm for c in res.candidates] == ["CAP_PASS", "CAP_UNK"]
        assert [c.verdict for c in res.candidates] == [
            ConstraintVerdict.PASS,
            ConstraintVerdict.UNKNOWN_SPEC,
        ]
        assert res.passed_count == 1
        assert res.unknown_count == 1
        assert res.failed_count == 1

        # include_failed=True shows FAIL at the end
        res_all = search_parts(
            db,
            category="capacitors",
            where=["max_height_m <= 0.65mm"],
            include_failed=True,
            source="local",
        )
        assert [c.part.mpn_norm for c in res_all.candidates] == ["CAP_PASS", "CAP_UNK", "CAP_FAIL"]

        # strict=True returns PASS only
        res_strict = search_parts(
            db,
            category="capacitors",
            where=["max_height_m <= 0.65mm"],
            strict=True,
            source="local",
        )
        assert [c.part.mpn_norm for c in res_strict.candidates] == ["CAP_PASS"]

        # Openness hook integration
        def fake_openness_gate(part: CanonicalPart, policy: str) -> tuple[str, list[str]]:
            assert policy == "open-phone-strict"
            if part.mpn_norm == "CAP_PASS":
                return ("PASS", ["mainline_verified"])
            return ("FAIL", ["NDA_LOCKED_SILICON"])

        res_open = search_parts(
            db,
            category="capacitors",
            openness_policy="open-phone-strict",
            openness_checker=fake_openness_gate,
            source="local",
        )
        assert [c.part.mpn_norm for c in res_open.candidates] == ["CAP_PASS"]
        assert res_open.candidates[0].openness_verdict == ConstraintVerdict.PASS
        assert res_open.candidates[0].openness_reasons == ["mainline_verified"]


def test_project_db_overlay_merges_without_leaking_to_global(tmp_path: Path) -> None:
    with (
        _make_db(tmp_path, "global.sqlite") as global_db,
        _make_db(tmp_path, "project.sqlite") as project_db,
    ):
        project_db.upsert_part(
            CanonicalPart(
                manufacturer_norm="qualcomm",
                manufacturer_display="Qualcomm",
                mpn_norm="NDA_MODEM_X1",
                mpn_display="NDA_MODEM_X1",
                base_electrical_key="qualcomm:NDA_MODEM_X1",
                category="rf_frontend",
                is_custom_nda=True,
                scope=Scope.PROJECT,
            )
        )
        res = search_parts(global_db, project_db=project_db, query="NDA_MODEM_X1", source="local")
        assert len(res.candidates) == 1
        assert res.candidates[0].part.mpn_norm == "NDA_MODEM_X1"
        # Global DB remains completely untouched (NDA isolation invariant)
        assert global_db.find_part_by_mpn("qualcomm", "NDA_MODEM_X1") is None


def test_unresolved_spec_conflict_yields_unknown_spec_with_hint() -> None:
    esd = CanonicalPart(
        manufacturer_norm="ti",
        manufacturer_display="Texas Instruments",
        mpn_norm="TPD4E05U06DQAR",
        mpn_display="TPD4E05U06DQAR",
        base_electrical_key="texas_instruments:TPD4E05U06DQA",
        category="diodes_tvs",
    )
    c_dist = SpecClaim(
        subject_key=esd.base_electrical_key,
        attr_key="capacitance_j_f",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.3e-12, "unit": "F"},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="digikey"),
        extractor_id="digikey-v4",
        has_conflict=True,
    )
    c_ds = SpecClaim(
        subject_key=esd.base_electrical_key,
        attr_key="capacitance_j_f",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.65e-12, "unit": "F"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        source_ref=SourceRef(source_doc_sha256="d" * 64, page_num=5),
        verbatim_quote="Cj = 0.65 pF",
        extractor_id="agent-tier2",
        has_conflict=True,
    )
    ev = evaluate_part(esd, [c_dist, c_ds], [parse_constraint("capacitance_j_f <= 0.5pF")])
    assert ev.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert ev.has_conflict is True
    assert ev.constraint_results[0].has_conflict is True
    assert len(ev.constraint_results[0].conflicting_values) == 2
    assert any("epf spec conflicts TPD4E05U06DQAR" in h for h in ev.enrich_hints)


def test_fu021_search_parts_loads_curves_only_for_curve_capable_constraints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import epf.silicon_truth.curves as curves_mod

    calls: list[str] = []
    real_list_curves = curves_mod.list_curves

    def _spy_list_curves(*args: object, **kwargs: object) -> object:
        calls.append(str(args[1]))
        return real_list_curves(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(curves_mod, "list_curves", _spy_list_curves)

    with _make_db(tmp_path) as db:
        db.upsert_part(
            CanonicalPart(
                manufacturer_norm="murata",
                manufacturer_display="Murata",
                mpn_norm="GRM155R61A106ME44D",
                mpn_display="GRM155R61A106ME44D",
                base_electrical_key="murata:GRM155R61A106ME44",
                category="capacitors",
                package_code="0402",
                max_height_m=0.00055,
            )
        )

        # Non-curve constraint MUST NOT call list_curves
        _ = search_parts(
            db,
            category="capacitors",
            where=["max_height_m <= 0.65mm"],
            source="local",
        )
        assert calls == []

        # Curve-capable constraint MUST call list_curves
        _ = search_parts(
            db,
            category="capacitors",
            where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
            source="local",
        )
        assert calls == ["murata:GRM155R61A106ME44"]
