"""Unit tests for the epf CLI envelope, exit codes, and auto-JSON non-TTY behavior."""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest
from typer.testing import CliRunner

from epf import __version__
from epf.cli.main import app
from epf.cli.output import serialize_envelope, should_emit_json
from epf.core.models import CliEnvelope, EnvelopeMeta, ExitCode

runner = CliRunner()


def test_cli_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"epf {__version__}"


def test_config_init_and_doctor_json_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "cfg" / "config.toml"
    home_path = tmp_path / "home"
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.setenv("EPF_HOME", str(home_path))
    monkeypatch.chdir(tmp_path)

    init_res = runner.invoke(app, ["config", "init", "--json"])
    assert init_res.exit_code == 0
    init_payload = orjson.loads(init_res.output)
    assert init_payload["ok"] is True
    assert init_payload["meta"]["schema_version"] == "1"
    assert init_payload["data"]["schema_version"] == 1
    assert init_payload["data"]["migrations_applied"] == [1]
    assert cfg_path.is_file()
    assert (home_path / "kb.sqlite").is_file()

    # Non-TTY auto-JSON without explicit --json flag.
    doctor_res = runner.invoke(app, ["config", "doctor"])
    assert doctor_res.exit_code == 0
    doc_payload = orjson.loads(doctor_res.output)
    assert doc_payload["ok"] is True
    assert doc_payload["data"]["config_valid"] is True
    assert doc_payload["data"]["global_db_exists"] is True
    assert doc_payload["data"]["global_schema_version"] == 1
    assert doc_payload["data"]["project_db_exists"] is False


def test_config_doctor_malformed_toml_returns_exit_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_cfg = tmp_path / "config.toml"
    bad_cfg.write_text("broken = [1, 2", encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(bad_cfg))

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["config_valid"] is False


def test_should_emit_json_and_deterministic_serialization() -> None:
    assert should_emit_json(json_flag=True) is True
    assert should_emit_json(fmt="table") is False
    assert should_emit_json(fmt="json") is True

    env = CliEnvelope(ok=True, data={"b": 2, "a": 1}, meta=EnvelopeMeta(timing_ms=5))
    raw = serialize_envelope(env)
    assert raw.index('"a":1') < raw.index('"b":2')
