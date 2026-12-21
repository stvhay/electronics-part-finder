"""Shared read-only environment/doctor status helper (CLI and MCP parity)."""

from __future__ import annotations

import os
import platform
import sqlite3
from pathlib import Path
from typing import Any

from epf import __version__
from epf.core.config import ConfigError, expand_user_path, load_config, resolve_config_path
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import ExitCode


def build_doctor_report(
    *,
    cfg_path: Path | None = None,
    project_root: Path | None = None,
) -> tuple[dict[str, Any], list[str], bool, ExitCode]:
    """Inspect config, SQLite spine, and secret-source presence without invoking hooks.

    Returns ``(data, warnings, ok, exit_code)``.
    """
    try:
        resolved_cfg_path = expand_user_path(
            cfg_path if cfg_path is not None else resolve_config_path()
        )
    except ConfigError as exc:
        msg = str(exc)
        return ({"config_valid": False, "error": msg}, [msg], False, ExitCode.CONFIG_ERROR)

    warnings: list[str] = []
    try:
        cfg = load_config(resolved_cfg_path)
    except ConfigError as exc:
        msg = str(exc)
        return (
            {"config_path": str(resolved_cfg_path), "config_valid": False, "error": msg},
            [msg],
            False,
            ExitCode.CONFIG_ERROR,
        )

    try:
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
        eff_root = expand_user_path(project_root).resolve() if project_root is not None else None
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return (
            {"config_path": str(resolved_cfg_path), "config_valid": False, "error": msg},
            [msg],
            False,
            ExitCode.CONFIG_ERROR,
        )

    global_db_path = epf_home / "kb.sqlite"
    global_db_exists = global_db_path.is_file()
    global_schema_version = 0
    if global_db_exists:
        try:
            with Database(global_db_path, read_only=True) as db:
                global_schema_version = db.schema_version()
        except sqlite3.DatabaseError as exc:
            msg = f"Database error reading {global_db_path}: {exc}"
            return (
                {
                    "config_path": str(resolved_cfg_path),
                    "config_valid": True,
                    "epf_home": str(epf_home),
                    "global_db_path": str(global_db_path),
                    "global_db_exists": True,
                    "global_db_valid": False,
                    "error": msg,
                },
                [msg],
                False,
                ExitCode.CONFIG_ERROR,
            )
    else:
        warnings.append("Global KB not initialized; run `epf config init`.")

    project_db_path = resolve_project_db_path(eff_root)
    project_db_exists = project_db_path.is_file()

    # Check only env-var presence or hook existence; never invoke secret commands or print values.
    configured_env_vars = sorted(
        key for key, val in os.environ.items() if key.startswith("EPF_") and val.strip()
    )
    secret_hooks = sorted(cfg.secrets.keys())

    data: dict[str, Any] = {
        "version": __version__,
        "python_version": platform.python_version(),
        "config_path": str(resolved_cfg_path),
        "config_exists": resolved_cfg_path.is_file(),
        "config_valid": True,
        "epf_home": str(epf_home),
        "global_db_path": str(global_db_path),
        "global_db_exists": global_db_exists,
        "global_schema_version": global_schema_version,
        "project_db_path": str(project_db_path),
        "project_db_exists": project_db_exists,
        "configured_secret_hooks": secret_hooks,
        "epf_env_vars_present": configured_env_vars,
        "default_limit": cfg.default_limit,
    }
    return (data, warnings, True, ExitCode.OK)
