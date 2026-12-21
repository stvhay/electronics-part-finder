"""Unit tests for TOML config loader and redacted secret resolver (mocked hooks only)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from epf.core.config import ConfigError, load_config, write_default_config
from epf.core.secrets import SecretResolutionError, SecretValue, resolve_secret


def test_config_defaults_and_env_overrides(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
default_limit = 35
offer_ttl_seconds = 1800

[secrets.digikey_client_id]
command = "echo placeholder"
""",
        encoding="utf-8",
    )
    cfg = load_config(
        cfg_path,
        environ={
            "EPF_HOME": str(tmp_path / "data"),
            "EPF_DEFAULT_LIMIT": "50",
        },
    )
    assert cfg.default_limit == 50
    assert cfg.offer_ttl_seconds == 1800
    assert cfg.epf_home == tmp_path / "data"
    assert cfg.secrets["digikey_client_id"].command == "echo placeholder"


def test_config_rejects_malformed_toml_and_bad_env(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("default_limit = [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="Malformed TOML"):
        load_config(bad, environ={})

    with pytest.raises(ConfigError, match="Invalid integer"):
        load_config(tmp_path / "missing.toml", environ={"EPF_DEFAULT_LIMIT": "abc"})


def test_write_default_config_respects_force(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    written = write_default_config(cfg_path)
    assert written == cfg_path
    assert cfg_path.is_file()
    cfg_path.write_text("default_limit = 10\n", encoding="utf-8")
    write_default_config(cfg_path, force=False)
    assert "default_limit = 10" in cfg_path.read_text(encoding="utf-8")
    write_default_config(cfg_path, force=True)
    assert "default_limit = 20" in cfg_path.read_text(encoding="utf-8")


def test_secret_value_always_redacts() -> None:
    secret = SecretValue("super-sensitive-token-value")
    assert str(secret) == "***"
    assert repr(secret) == "SecretValue(***)"
    assert "super-sensitive" not in str(secret)
    assert "super-sensitive" not in repr(secret)
    assert secret.reveal() == "super-sensitive-token-value"


def test_resolve_secret_env_precedence_and_mocked_command(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="mock-hook-secret\nnotes: ignored\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Env var takes precedence; command hook is not executed.
    env_sec = resolve_secret(
        "digikey_client_id",
        command="mock-pass show test",
        environ={"EPF_DIGIKEY_CLIENT_ID": "from-env-value"},
    )
    assert env_sec is not None
    assert env_sec.reveal() == "from-env-value"
    assert called is False

    # Missing env var falls back to command hook, reading line 1 only.
    hook_sec = resolve_secret(
        "digikey_client_id",
        command="mock-pass show test",
        environ={},
    )
    assert called is True
    assert hook_sec is not None
    assert hook_sec.reveal() == "mock-hook-secret"


def test_resolve_secret_error_never_leaks_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=1,
            stdout="leaked-stdout-secret",
            stderr="leaked-stderr-secret",
        )

    monkeypatch.setattr(subprocess, "run", failing_run)
    with pytest.raises(SecretResolutionError) as exc_info:
        resolve_secret("mouser_api_key", command="mock-fail", environ={})
    msg = str(exc_info.value)
    assert "leaked-stdout-secret" not in msg
    assert "leaked-stderr-secret" not in msg
    assert "status 1" in msg
