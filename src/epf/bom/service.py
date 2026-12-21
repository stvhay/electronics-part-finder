"""Shared read-only BOM & alternates service helpers for CLI and MCP parity (M6)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from epf.bom.alternates import find_alternates
from epf.bom.audit import _resolve_line_artifacts, matching_constraint_rules
from epf.bom.models import (
    AlternatesReport,
    BomLine,
    BomSchemaError,
    ConstraintsDocument,
    load_bom_yaml,
    load_constraints_yaml,
)
from epf.core.config import ConfigError, EpfConfig, expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import EnvelopeMeta, ExitCode, SourceTier
from epf.openness.models import get_policy
from epf.sourcing.base import MissingCredentialsError, ProviderAdapter
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.service import build_live_providers, close_providers


@dataclass
class BomServiceResult:
    """Structured result returned by shared BOM/alternates service helpers."""

    data: dict[str, Any]
    ok: bool = True
    warnings: list[str] = field(default_factory=list)
    meta: EnvelopeMeta = field(default_factory=EnvelopeMeta)
    exit_code: ExitCode = ExitCode.OK
    alternates_report: AlternatesReport | None = None


def resolve_bom_runtime_paths(
    *,
    project_root: Path | None = None,
) -> tuple[EpfConfig, Path, Path, Path, Path, Path]:
    """Load config and resolve ``(cfg, epf_home, global_db, project_db, jlcpcb, openness)``."""
    cfg = load_config()
    epf_home = expand_user_path(cfg.epf_home if cfg.epf_home is not None else resolve_epf_home())
    eff_root = (
        expand_user_path(project_root).resolve()
        if project_root is not None
        else Path.cwd().resolve()
    )
    global_db_path = epf_home / "kb.sqlite"
    project_db_path = resolve_project_db_path(eff_root)
    jlcpcb_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    openness_path = epf_home / "openness" / "upstream.sqlite"
    return cfg, epf_home, global_db_path, project_db_path, jlcpcb_path, openness_path


@contextmanager
def open_readonly_bom_sources(
    global_db_path: Path,
    project_db_path: Path,
    jlcpcb_path: Path,
    openness_path: Path,
) -> Iterator[tuple[Database | None, Database | None, JlcpcbCatalog | None, Path | None]]:
    """Open existing KB/project DBs strictly read-only without creating files or directories."""
    global_db: Database | None = None
    project_db: Database | None = None
    jlcpcb_cat: JlcpcbCatalog | None = None
    try:
        if global_db_path.is_file():
            global_db = Database(global_db_path, read_only=True)
        if project_db_path.is_file():
            project_db = Database(project_db_path, read_only=True)
        jlcpcb_cat = JlcpcbCatalog(jlcpcb_path) if jlcpcb_path.is_file() else None
        openness_db = openness_path if openness_path.is_file() else None
        yield global_db, project_db, jlcpcb_cat, openness_db
    finally:
        if jlcpcb_cat is not None:
            jlcpcb_cat.close()
        if project_db is not None:
            project_db.close()
        if global_db is not None:
            global_db.close()


def load_optional_constraints(
    constraints_path: Path | None,
    *,
    explicit: bool,
) -> tuple[ConstraintsDocument | None, Path | None]:
    if constraints_path is None:
        return None, None
    if constraints_path.is_file():
        return load_constraints_yaml(constraints_path), constraints_path
    if explicit:
        raise BomSchemaError(f"Constraints file not found: {constraints_path}")
    return None, None


def resolve_effective_alternate_constraints(
    *,
    matched_line: BomLine | None,
    constraints_doc: ConstraintsDocument | None,
    where: Sequence[str] | None,
    openness: str | None,
    min_trust_tier: SourceTier | None,
    eff_global_db: Database | None,
    eff_project_db: Database | None,
    eff_jlcpcb_cat: JlcpcbCatalog | None,
) -> tuple[list[str], str | None, SourceTier | None]:
    rule_where: list[str] = []
    rule_openness: str | None = None
    trust_candidates: list[SourceTier] = []
    if constraints_doc is not None:
        if constraints_doc.min_trust is not None:
            trust_candidates.append(constraints_doc.min_trust)
        if matched_line is not None:
            part_cat: str | None = None
            if matched_line.category is None:
                resolved_part, _o, _c, _found = _resolve_line_artifacts(
                    matched_line,
                    global_db=eff_global_db,
                    project_db=eff_project_db,
                    jlcpcb_catalog=eff_jlcpcb_cat,
                )
                part_cat = resolved_part.category
            matched_rules = matching_constraint_rules(
                matched_line, constraints_doc, part_category=part_cat
            )
        else:
            matched_rules = [
                r
                for r in constraints_doc.rules
                if not r.refdes and r.group is None and r.category is None
            ]
        for rule in matched_rules:
            rule_where.extend(rule.where)
            if rule_openness is None and rule.openness_policy is not None:
                rule_openness = rule.openness_policy
            if rule.min_trust is not None:
                trust_candidates.append(rule.min_trust)
    combined_where = list(dict.fromkeys([*rule_where, *(where or [])]))
    eff_open = (
        openness
        if openness is not None
        else (
            rule_openness
            or (constraints_doc.openness_policy if constraints_doc is not None else None)
        )
    )
    eff_trust = (
        min_trust_tier
        if min_trust_tier is not None
        else (min(trust_candidates, key=lambda t: t.rank) if trust_candidates else None)
    )
    return combined_where, eff_open, eff_trust


def run_part_alternates_service(
    mpn: str,
    *,
    bom_line: str | None = None,
    bom_path: Path | None = None,
    constraints_path: Path | None = None,
    where: Sequence[str] | None = None,
    openness: str | None = None,
    min_trust: str | None = None,
    source: str = "auto",
    limit: int = 10,
    project_root: Path | None = None,
) -> BomServiceResult:
    """Shared PinMap-compatible, constraint-checked alternate ranking workflow."""
    src_norm = source.strip().lower()
    if src_norm not in ("auto", "local", "jlcpcb", "lcsc", "digikey", "mouser"):
        msg = (
            f"Invalid --source {source!r}; expected auto, local, jlcpcb, lcsc, digikey, or mouser."
        )
        return BomServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )
    if not (1 <= limit <= 100):
        msg = f"Invalid --limit {limit}; must be between 1 and 100."
        return BomServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        min_trust_tier: SourceTier | None = None
        if min_trust is not None:
            try:
                min_trust_tier = SourceTier(min_trust.strip().lower())
            except ValueError:
                valid = ", ".join(t.value for t in SourceTier)
                raise ValueError(
                    f"Invalid --min-trust {min_trust!r}; expected one of: {valid}."
                ) from None
        if openness is not None:
            get_policy(openness)

        matched_line: BomLine | None = None
        constraints_doc: ConstraintsDocument | None = None
        if bom_line is not None:
            target_bom = bom_path if bom_path is not None else Path("bom.yaml")
            bom_doc = load_bom_yaml(target_bom)
            target_ref = bom_line.strip().upper()
            for line in bom_doc.lines:
                if (
                    target_ref in {r.upper() for r in line.refdes}
                    or line.line_id.upper() == target_ref
                ):
                    matched_line = line
                    break
            if matched_line is None:
                raise BomSchemaError(f"BOM line {bom_line!r} not found in {target_bom}.")

            eff_c = (
                constraints_path
                if constraints_path is not None
                else (target_bom.parent / "constraints.yaml")
            )
            constraints_doc, _ = load_optional_constraints(
                eff_c, explicit=constraints_path is not None
            )
        elif constraints_path is not None:
            constraints_doc, _ = load_optional_constraints(constraints_path, explicit=True)
    except (BomSchemaError, ValueError) as exc:
        msg = str(exc)
        return BomServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        cfg, epf_home, global_db_path, project_db_path, jlcpcb_path, openness_path = (
            resolve_bom_runtime_paths(project_root=project_root)
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return BomServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    try:
        if src_norm in ("digikey", "mouser"):
            with Database(global_db_path) as global_db:
                global_db.migrate()
                project_db: Database | None = None
                jlcpcb_cat: JlcpcbCatalog | None = None
                providers: list[ProviderAdapter] = []
                try:
                    if project_db_path.is_file():
                        project_db = Database(project_db_path, read_only=True)
                    jlcpcb_cat = JlcpcbCatalog(jlcpcb_path) if jlcpcb_path.is_file() else None
                    eff_where, eff_openness, eff_min_trust = (
                        resolve_effective_alternate_constraints(
                            matched_line=matched_line,
                            constraints_doc=constraints_doc,
                            where=where,
                            openness=openness,
                            min_trust_tier=min_trust_tier,
                            eff_global_db=global_db,
                            eff_project_db=project_db,
                            eff_jlcpcb_cat=jlcpcb_cat,
                        )
                    )
                    providers = build_live_providers(global_db, cfg, epf_home, source=src_norm)
                    report = find_alternates(
                        mpn,
                        global_db=global_db,
                        project_db=project_db,
                        jlcpcb_catalog=jlcpcb_cat,
                        providers=providers,
                        bom_line=matched_line,
                        where=eff_where,
                        openness_policy=eff_openness,
                        openness_db_path=openness_path if openness_path.is_file() else None,
                        min_trust=eff_min_trust,
                        limit=limit,
                    )
                finally:
                    close_providers(providers)
                    if jlcpcb_cat is not None:
                        jlcpcb_cat.close()
                    if project_db is not None:
                        project_db.close()
        else:
            # Offline auto/local/jlcpcb modes stay strictly read-only with 0 secret hooks.
            with open_readonly_bom_sources(
                global_db_path, project_db_path, jlcpcb_path, openness_path
            ) as (ro_global_db, ro_project_db, ro_jlcpcb_cat, openness_db):
                eff_gdb = None if src_norm in ("jlcpcb", "lcsc") else ro_global_db
                eff_pdb = None if src_norm in ("jlcpcb", "lcsc") else ro_project_db
                eff_jlc = None if src_norm == "local" else ro_jlcpcb_cat
                eff_where, eff_openness, eff_min_trust = resolve_effective_alternate_constraints(
                    matched_line=matched_line,
                    constraints_doc=constraints_doc,
                    where=where,
                    openness=openness,
                    min_trust_tier=min_trust_tier,
                    eff_global_db=eff_gdb,
                    eff_project_db=eff_pdb,
                    eff_jlcpcb_cat=eff_jlc,
                )
                report = find_alternates(
                    mpn,
                    global_db=eff_gdb,
                    project_db=eff_pdb,
                    jlcpcb_catalog=eff_jlc,
                    providers=None,
                    bom_line=matched_line,
                    where=eff_where,
                    openness_policy=eff_openness,
                    openness_db_path=openness_db,
                    min_trust=eff_min_trust,
                    limit=limit,
                )
    except MissingCredentialsError as exc:
        return BomServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.CONFIG_ERROR
        )
    except (sqlite3.DatabaseError, ValueError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        return BomServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=code
        )

    return BomServiceResult(
        data=report.model_dump(mode="json"),
        ok=True,
        warnings=report.warnings,
        meta=EnvelopeMeta(
            cache_hit=(src_norm not in ("digikey", "mouser")),
            degraded=report.degraded,
        ),
        exit_code=ExitCode.OK,
        alternates_report=report,
    )
