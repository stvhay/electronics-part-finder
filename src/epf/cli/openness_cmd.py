"""Typer CLI subcommands for ``epf openness`` (M4)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated

import orjson
import typer
from pydantic import ValidationError

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.config import ConfigError, resolve_effective_epf_home
from epf.core.models import ConstraintVerdict, EnvelopeMeta, ExitCode, OpennessClass
from epf.openness.gate import check_openness
from epf.openness.indexers import sync_upstream_repos
from epf.openness.models import (
    OpennessCheckResult,
    OpennessOverride,
    OpennessRiskFlag,
    UpstreamRepoName,
    get_policy,
)
from epf.openness.store import OpennessStore, resolve_openness_db_path

openness_app = typer.Typer(
    name="openness",
    help="Sync upstream driver indexes and verify silicon openness policies.",
    no_args_is_help=True,
)

_DEFAULT_REPOS = ",".join(repo.value for repo in UpstreamRepoName)


def register_openness_commands(app: typer.Typer) -> None:
    """Attach the ``openness`` subcommand group to the root Typer application."""
    app.add_typer(openness_app, name="openness")


def _resolve_json_output(*, json_flag: bool, fmt: str | None, started: float, title: str) -> bool:
    try:
        return should_emit_json(json_flag=json_flag, fmt=fmt)
    except ValueError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_flag or not sys.stdout.isatty(),
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None


def _parse_repo_list(raw_repos: str) -> list[UpstreamRepoName]:
    repos: list[UpstreamRepoName] = []
    for token in raw_repos.split(","):
        cleaned = token.strip().lower()
        if not cleaned:
            continue
        repos.append(UpstreamRepoName(cleaned))
    if not repos:
        raise ValueError("At least one upstream repository must be specified.")
    return list(dict.fromkeys(repos))


@openness_app.command("sync")
def openness_sync(
    repos: Annotated[
        str,
        typer.Option(
            "--repos",
            help="Comma-separated upstream repos to sync and index.",
        ),
    ] = _DEFAULT_REPOS,
    cache_dir: Annotated[
        Path | None,
        typer.Option(
            "--cache-dir",
            help="Local directory holding shallow/sparse git checkouts.",
        ),
    ] = None,
    db_path: Annotated[
        Path | None,
        typer.Option(
            "--db",
            help="Override path to openness/upstream.sqlite.",
        ),
    ] = None,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Shallow/sparse sync upstream repos and compile ``upstream.sqlite``."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=fmt, started=started, title="epf openness sync"
    )
    try:
        selected = _parse_repo_list(repos)
    except ValueError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness sync",
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    try:
        target_cache = (
            cache_dir
            if cache_dir is not None
            else resolve_effective_epf_home() / "openness" / "repos"
        )
        target_db = db_path if db_path is not None else resolve_openness_db_path()
    except (ConfigError, RuntimeError) as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to resolve EPF home path"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness sync",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    try:
        with OpennessStore(target_db) as store:
            synced = sync_upstream_repos(selected, target_cache, store)
            status_data = store.status()
    except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Upstream sync failed: {exc}"
        emit_envelope(
            {"error": msg, "db_path": str(target_db)},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness sync",
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Openness database error: {exc}"
        emit_envelope(
            {"error": msg, "db_path": str(target_db)},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness sync",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "db_path": str(target_db),
            "cache_dir": str(target_cache),
            "synced_repos": {name: meta.model_dump(mode="json") for name, meta in synced.items()},
            "status": status_data,
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf openness sync",
    )


@openness_app.command("check")
def openness_check(
    identifiers: Annotated[
        list[str],
        typer.Argument(help="One or more MPNs, chip names, or compatible strings to evaluate."),
    ],
    policy: Annotated[
        str,
        typer.Option("--policy", help="Policy preset name (e.g., open-phone-strict)."),
    ] = "open-phone-strict",
    category: Annotated[
        str | None,
        typer.Option("--category", help="Optional component category (e.g., camera, display)."),
    ] = None,
    description: Annotated[
        str | None,
        typer.Option(
            "--description",
            help="Optional component description used to disambiguate camera/display roles.",
        ),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Treat UNKNOWN_OPENNESS as gate failure (exit code 3)."),
    ] = False,
    db_path: Annotated[
        Path | None,
        typer.Option("--db", help="Override path to openness/upstream.sqlite."),
    ] = None,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Evaluate one or more parts against the configured openness policy gate."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=fmt, started=started, title="epf openness check"
    )
    try:
        policy_obj = get_policy(policy)
    except ValueError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness check",
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    try:
        target_db = db_path if db_path is not None else resolve_openness_db_path()
    except ConfigError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc)
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness check",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    warnings: list[str] = []
    results_payload: list[dict[str, object]] = []
    gate_failed = False

    if not target_db.is_file():
        warnings.append(f"Openness index not found at {target_db}; run `epf openness sync`.")
        for ident in identifiers:
            res = OpennessCheckResult(
                identifier=ident.strip(),
                verdict=ConstraintVerdict.UNKNOWN_OPENNESS,
                openness_class=OpennessClass.UNKNOWN,
                policy=policy_obj.name,
                risk_flags=[OpennessRiskFlag.UNKNOWN_OPENNESS],
                warnings=[],
                driver_hits=[],
                whence_hits=[],
                override_used=None,
            )
            results_payload.append(res.model_dump(mode="json"))
            if strict:
                gate_failed = True
    else:
        try:
            with OpennessStore(target_db, read_only=True) as store:
                for ident in identifiers:
                    res = check_openness(
                        ident,
                        store=store,
                        category=category,
                        description=description,
                        policy=policy_obj,
                    )
                    results_payload.append(res.model_dump(mode="json"))
                    warnings.extend(res.warnings)
                    if res.verdict == ConstraintVerdict.FAIL or (
                        strict and res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
                    ):
                        gate_failed = True
        except sqlite3.DatabaseError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            msg = f"Openness database error: {exc}"
            emit_envelope(
                {"error": msg, "db_path": str(target_db)},
                ok=False,
                warnings=[msg],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title="epf openness check",
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    exit_code = ExitCode.GATE_FAIL if gate_failed else ExitCode.OK
    emit_envelope(
        {
            "policy": policy_obj.name,
            "strict": strict,
            "results": results_payload,
        },
        ok=not gate_failed,
        warnings=list(dict.fromkeys(warnings)),
        meta=EnvelopeMeta(cache_hit=target_db.is_file(), timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf openness check",
        rows=[
            (str(r["identifier"]), f"{r['verdict']} ({r['openness_class']})")
            for r in results_payload
        ],
        exit_code=exit_code,
    )


@openness_app.command("put")
def openness_put(
    identifier: Annotated[
        str,
        typer.Argument(help="Part identifier or compatible string for the override."),
    ],
    claim_json: Annotated[
        str,
        typer.Option(
            "--json",
            help="JSON string or path to a JSON file describing an OpennessOverride.",
        ),
    ],
    db_path: Annotated[
        Path | None,
        typer.Option("--db", help="Override path to openness/upstream.sqlite."),
    ] = None,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Insert or update a verified manual openness override."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=False, fmt=fmt, started=started, title="epf openness put"
    )
    raw_text = claim_json
    candidate_path = Path(claim_json)
    try:
        if candidate_path.is_file():
            raw_text = candidate_path.read_text(encoding="utf-8")
    except OSError:
        pass

    try:
        parsed = orjson.loads(raw_text)
        if not isinstance(parsed, dict):
            raise ValueError("Override payload must be a JSON object.")
        parsed.setdefault("identifier", identifier)
        if str(parsed["identifier"]).strip().lower() != identifier.strip().lower():
            raise ValueError(
                f"Override JSON identifier {parsed['identifier']!r} does not match "
                f"argument {identifier!r}."
            )
        override = OpennessOverride.model_validate(parsed)
    except (orjson.JSONDecodeError, ValidationError, ValueError) as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Invalid openness override payload: {exc}"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness put",
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    target_db = db_path if db_path is not None else resolve_openness_db_path()
    try:
        with OpennessStore(target_db) as store:
            saved = store.put_override(override)
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Openness database error: {exc}"
        emit_envelope(
            {"error": msg, "db_path": str(target_db)},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness put",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {"db_path": str(target_db), "override": saved.model_dump(mode="json")},
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf openness put",
    )


@openness_app.command("status")
def openness_status(
    db_path: Annotated[
        Path | None,
        typer.Option("--db", help="Override path to openness/upstream.sqlite."),
    ] = None,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Display sync metadata, entry counts, and SQLite size for ``upstream.sqlite``."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=fmt, started=started, title="epf openness status"
    )
    try:
        target_db = db_path if db_path is not None else resolve_openness_db_path()
    except ConfigError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc)
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness status",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    if not target_db.is_file():
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {
                "db_path": str(target_db),
                "db_exists": False,
                "db_size_bytes": 0,
                "total_driver_entries": 0,
                "total_whence_entries": 0,
                "total_overrides": 0,
                "repos": [],
            },
            ok=True,
            warnings=[f"Openness index not found at {target_db}; run `epf openness sync`."],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness status",
        )
        return

    try:
        with OpennessStore(target_db, read_only=True) as store:
            status_data = store.status()
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Openness database error: {exc}"
        emit_envelope(
            {"error": msg, "db_path": str(target_db)},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf openness status",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        status_data,
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf openness status",
    )
