"""Unit tests for TOML config loader and redacted secret resolver (mocked hooks only)."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from epf.core.config import DEFAULT_CONFIG_TOML, ConfigError, load_config, write_default_config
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


def test_default_config_uncommented_examples_parse_as_valid_toml() -> None:
    uncommented_lines: list[str] = []
    for line in DEFAULT_CONFIG_TOML.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("# [secrets.") or stripped.startswith("# command ="):
            uncommented_lines.append(stripped[2:])
        else:
            uncommented_lines.append(line)
    parsed = tomllib.loads("\n".join(uncommented_lines))
    assert "digikey_client_id" in parsed["secrets"]
    assert "digikey_client_secret" in parsed["secrets"]
    assert "mouser_api_key" in parsed["secrets"]


def test_config_validation_error_hides_secret_marker(tmp_path: Path) -> None:
    marker = "SYNTH_SECRET_MARKER_XYZ_987"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[secrets.digikey_client_id]
command = "echo ok"
extra_field = "{marker}"
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path, environ={})
    assert marker not in str(exc_info.value)


def test_resolve_secret_timeout_has_no_chained_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = "CMD_SECRET_MARKER_TIMEOUT_123"

    def timeout_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd=f"echo {marker}",
            timeout=1.0,
            output=marker,
            stderr=marker,
        )

    monkeypatch.setattr(subprocess, "run", timeout_run)
    with pytest.raises(SecretResolutionError) as exc_info:
        resolve_secret("digikey_client_id", command=f"echo {marker}", environ={}, timeout_s=1.0)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert marker not in str(exc_info.value)


def test_config_redacts_unexpected_secret_keys_and_hook_names(tmp_path: Path) -> None:
    key_marker = "SYNTHETIC_R2_0327"
    hook_marker = "SYNTHETIC_HOOK_0327"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[secrets.demo]
command = "ok"
"{key_marker}" = true

[secrets.{hook_marker}]
command = 123
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(cfg_path, environ={})
    msg = str(exc_info.value)
    assert key_marker not in msg
    assert hook_marker not in msg
    assert "demo" not in msg
    assert "secrets.<redacted>" in msg


def test_config_catches_invalid_utf8_and_oversized_int(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "bad_utf8.toml"
    bad_utf8.write_bytes(b'[secrets.demo]\ncommand="\xff"\n')
    with pytest.raises(ConfigError, match="UTF-8") as utf8_exc:
        load_config(bad_utf8, environ={})
    assert utf8_exc.value.__cause__ is None
    assert "demo" not in str(utf8_exc.value)

    huge_digits = "9" * 5000
    bad_int = tmp_path / "bad_int.toml"
    bad_int.write_text(f"default_limit = {huge_digits}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML value") as int_exc:
        load_config(bad_int, environ={})
    assert int_exc.value.__cause__ is None
    assert "999999" not in str(int_exc.value)


def test_config_expands_tilde_in_epf_home_and_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "config.toml"
    cfg_file.write_text('epf_home = "~/epf-test"\n', encoding="utf-8")

    cfg = load_config(Path("~/cfg/config.toml"), environ={})
    assert cfg.epf_home == tmp_path / "epf-test"

    cfg_env = load_config(cfg_file, environ={"EPF_HOME": "~/epf-env-test"})
    assert cfg_env.epf_home == tmp_path / "epf-env-test"
