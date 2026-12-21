"""TOML configuration loader (~/.config/epf/config.toml) with EPF_* env overrides."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field, ValidationError, field_validator

from epf.core.models import EpfModel


class ConfigError(RuntimeError):
    """Raised when configuration file or environment overrides are invalid."""


def expand_user_path(raw: str | Path) -> Path:
    """Expand ``~`` / ``~user`` safely, raising ``ConfigError`` on unknown usernames."""
    try:
        return Path(raw).expanduser()
    except RuntimeError:
        raise ConfigError("Unable to expand home directory path in configuration") from None


class SecretHookConfig(EpfModel):
    """Command hook definition for resolving a credential without plaintext storage."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    command: str


class EpfConfig(EpfModel):
    """Typed user configuration for electronics-part-finder."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    epf_home: Path | None = None
    default_limit: int = Field(default=20, ge=1, le=100)
    offer_ttl_seconds: int = Field(default=3600, ge=0)
    negative_cache_ttl_seconds: int = Field(default=86400, ge=0)
    taxonomy_cache_ttl_seconds: int = Field(default=604800, ge=0)
    secrets: dict[str, SecretHookConfig] = Field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("epf_home", mode="after")
    @classmethod
    def _expand_epf_home(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        try:
            return value.expanduser()
        except RuntimeError:
            raise ValueError("Unable to expand home directory path") from None


_SECRET_HOOK_FIELDS: frozenset[str] = frozenset(SecretHookConfig.model_fields)


DEFAULT_CONFIG_TOML = (
    "# electronics-part-finder configuration\n"
    "# Zero plaintext secrets are stored here; use EPF_* env vars or [secrets.*] command hooks.\n"
    "\n"
    "default_limit = 20\n"
    "offer_ttl_seconds = 3600\n"
    "negative_cache_ttl_seconds = 86400\n"
    "taxonomy_cache_ttl_seconds = 604800\n"
    "\n"
    "# Example secret hook using dev-pass (uncomment and adjust path as needed):\n"
    "# [secrets.digikey_client_id]\n"
    '# command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass '
    'pass show projects/electronics-part-finder/digikey/client-id"\n'
    "#\n"
    "# [secrets.digikey_client_secret]\n"
    '# command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass '
    'pass show projects/electronics-part-finder/digikey/client-secret"\n'
    "#\n"
    "# [secrets.mouser_api_key]\n"
    '# command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass '
    'pass show projects/electronics-part-finder/mouser/api-key"\n'
)


def resolve_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve config path: $EPF_CONFIG -> $XDG_CONFIG_HOME/epf/config.toml -> default."""
    env = os.environ if environ is None else environ
    if env.get("EPF_CONFIG"):
        return expand_user_path(env["EPF_CONFIG"])
    if env.get("XDG_CONFIG_HOME"):
        return expand_user_path(env["XDG_CONFIG_HOME"]) / "epf" / "config.toml"
    return Path.home() / ".config" / "epf" / "config.toml"


def resolve_effective_epf_home(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve effective ``epf_home`` honoring ``EPF_HOME``, TOML config, and XDG defaults."""
    env = os.environ if environ is None else environ
    if env.get("EPF_HOME"):
        return expand_user_path(env["EPF_HOME"])
    if environ is None or env.get("EPF_CONFIG") or env.get("XDG_CONFIG_HOME"):
        cfg = load_config(environ=env)
        if cfg.epf_home is not None:
            return expand_user_path(cfg.epf_home)
    if env.get("XDG_DATA_HOME"):
        return expand_user_path(env["XDG_DATA_HOME"]) / "epf"
    return Path.home() / ".local" / "share" / "epf"


def _parse_int_env(name: str, raw: str) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        raise ConfigError(f"Invalid integer for {name}") from None


def _sanitize_error_loc(loc: tuple[Any, ...]) -> str:
    if not loc:
        return "<root>"
    segments = [str(segment) for segment in loc]
    if segments[0] == "secrets":
        sanitized = ["secrets"]
        for idx, segment in enumerate(segments[1:], start=1):
            if idx == 1:
                sanitized.append("<redacted>")
            elif idx == 2 and segment in _SECRET_HOOK_FIELDS:
                sanitized.append(segment)
            else:
                sanitized.append("<redacted>")
        return ".".join(sanitized)
    return ".".join(segments)


def _sanitize_validation_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without echoing raw input values or secret keys."""
    parts: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = _sanitize_error_loc(tuple(err.get("loc", ())))
        err_type = str(err.get("type", "validation_error"))
        msg = str(err.get("msg", err_type))
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts) if parts else "Invalid configuration schema"


def load_config(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> EpfConfig:
    """Load TOML config (if present) and apply ``EPF_*`` environment variable overrides."""
    env = os.environ if environ is None else environ
    cfg_path = expand_user_path(resolve_config_path(env) if path is None else path)

    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            with cfg_path.open("rb") as handle:
                raw = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            lineno = getattr(exc, "lineno", None)
            colno = getattr(exc, "colno", None)
            loc = f" (line {lineno}, column {colno})" if lineno is not None else ""
            raise ConfigError(f"Malformed TOML in {cfg_path}{loc}") from None
        except UnicodeDecodeError:
            raise ConfigError(f"Invalid UTF-8 encoding in {cfg_path}") from None
        except ValueError:
            raise ConfigError(f"Invalid TOML value in {cfg_path}") from None
        except OSError:
            raise ConfigError(f"Failed to read configuration file {cfg_path}") from None

    # Apply EPF_* environment variable overrides.
    if env.get("EPF_HOME"):
        raw["epf_home"] = str(expand_user_path(env["EPF_HOME"]))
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
        raise ConfigError(f"Invalid configuration: {_sanitize_validation_error(exc)}") from None


def write_default_config(path: Path | None = None, *, force: bool = False) -> Path:
    """Write the default commented config TOML without overwriting unless ``force=True``."""
    cfg_path = expand_user_path(resolve_config_path() if path is None else path)
    if cfg_path.exists() and not force:
        return cfg_path
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
    return cfg_path
