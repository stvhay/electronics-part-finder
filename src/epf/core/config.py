"""TOML configuration loader (~/.config/epf/config.toml) with EPF_* env overrides."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError

from epf.core.models import EpfModel


class ConfigError(RuntimeError):
    """Raised when configuration file or environment overrides are invalid."""


class SecretHookConfig(EpfModel):
    """Command hook definition for resolving a credential without plaintext storage."""

    command: str


class EpfConfig(EpfModel):
    """Typed user configuration for electronics-part-finder."""

    epf_home: Path | None = None
    default_limit: int = Field(default=20, ge=1, le=100)
    offer_ttl_seconds: int = Field(default=3600, ge=0)
    negative_cache_ttl_seconds: int = Field(default=86400, ge=0)
    taxonomy_cache_ttl_seconds: int = Field(default=604800, ge=0)
    secrets: dict[str, SecretHookConfig] = Field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)


DEFAULT_CONFIG_TOML = """\
# electronics-part-finder configuration
# Zero plaintext secrets are stored here; use EPF_* env vars or [secrets.*] command hooks.

default_limit = 20
offer_ttl_seconds = 3600
negative_cache_ttl_seconds = 86400
taxonomy_cache_ttl_seconds = 604800

# Example secret hook using dev-pass (uncomment and adjust path as needed):
# [secrets.digikey_client_id]
# command = (
#     "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass "
#     "pass show projects/electronics-part-finder/digikey/client-id"
# )
#
# [secrets.digikey_client_secret]
# command = (
#     "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass "
#     "pass show projects/electronics-part-finder/digikey/client-secret"
# )
#
# [secrets.mouser_api_key]
# command = (
#     "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass "
#     "pass show projects/electronics-part-finder/mouser/api-key"
# )
"""


def resolve_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve config path: $EPF_CONFIG -> $XDG_CONFIG_HOME/epf/config.toml -> default."""
    env = os.environ if environ is None else environ
    if env.get("EPF_CONFIG"):
        return Path(env["EPF_CONFIG"]).expanduser()
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]).expanduser() / "epf" / "config.toml"
    return Path.home() / ".config" / "epf" / "config.toml"


def _parse_int_env(name: str, raw: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid integer for {name}: {raw!r}") from exc


def load_config(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> EpfConfig:
    """Load TOML config (if present) and apply ``EPF_*`` environment variable overrides."""
    env = os.environ if environ is None else environ
    cfg_path = resolve_config_path(env) if path is None else path

    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            with cfg_path.open("rb") as handle:
                raw = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Malformed TOML in {cfg_path}: {exc}") from exc

    # Apply EPF_* environment variable overrides.
    if env.get("EPF_HOME"):
        raw["epf_home"] = str(Path(env["EPF_HOME"]).expanduser())
    if env.get("EPF_DEFAULT_LIMIT"):
        raw["default_limit"] = _parse_int_env("EPF_DEFAULT_LIMIT", env["EPF_DEFAULT_LIMIT"])
    if env.get("EPF_OFFER_TTL_SECONDS"):
        raw["offer_ttl_seconds"] = _parse_int_env(
            "EPF_OFFER_TTL_SECONDS", env["EPF_OFFER_TTL_SECONDS"]
        )
    if env.get("EPF_NEGATIVE_CACHE_TTL_SECONDS"):
        raw["negative_cache_ttl_seconds"] = _parse_int_env(
            "EPF_NEGATIVE_CACHE_TTL_SECONDS", env["EPF_NEGATIVE_CACHE_TTL_SECONDS"]
        )
    if env.get("EPF_TAXONOMY_CACHE_TTL_SECONDS"):
        raw["taxonomy_cache_ttl_seconds"] = _parse_int_env(
            "EPF_TAXONOMY_CACHE_TTL_SECONDS", env["EPF_TAXONOMY_CACHE_TTL_SECONDS"]
        )

    try:
        return EpfConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc


def write_default_config(path: Path | None = None, *, force: bool = False) -> Path:
    """Write the default commented config TOML without overwriting unless ``force=True``."""
    cfg_path = resolve_config_path() if path is None else path
    if cfg_path.exists() and not force:
        return cfg_path
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
    return cfg_path
