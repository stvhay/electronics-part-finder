"""Unit tests for the epf CLI envelope, exit codes, and auto-JSON non-TTY behavior."""

from __future__ import annotations

import sqlite3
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
    assert init_payload["data"]["schema_version"] == 4
    assert init_payload["data"]["migrations_applied"] == [1, 2, 3, 4]
    assert cfg_path.is_file()
    assert (home_path / "kb.sqlite").is_file()

    # Non-TTY auto-JSON without explicit --json flag.
    doctor_res = runner.invoke(app, ["config", "doctor"])
    assert doctor_res.exit_code == 0
    doc_payload = orjson.loads(doctor_res.output)
    assert doc_payload["ok"] is True
    assert doc_payload["data"]["config_valid"] is True
    assert doc_payload["data"]["global_db_exists"] is True
    assert doc_payload["data"]["global_schema_version"] == 4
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


def test_invalid_format_exits_2() -> None:
    res = runner.invoke(app, ["config", "doctor", "--format", "nonsense"])
    assert res.exit_code == int(ExitCode.USAGE_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False


def test_config_doctor_hides_secret_marker_in_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "SUPER_SYNTHETIC_SECRET_MARKER_42"
    bad_cfg = tmp_path / "config.toml"
    bad_cfg.write_text(
        f"""
[secrets.mouser_api_key]
command = "echo ok"
bad_key = "{marker}"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("EPF_CONFIG", str(bad_cfg))

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    assert marker not in res.output
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["config_valid"] is False


def test_config_init_honors_toml_epf_home_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_home = tmp_path / "from_toml"
    env_home = tmp_path / "from_env"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'epf_home = "{toml_home}"\n', encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)
    monkeypatch.chdir(tmp_path)

    res_toml = runner.invoke(app, ["config", "init", "--json"])
    assert res_toml.exit_code == 0
    payload_toml = orjson.loads(res_toml.output)
    assert payload_toml["data"]["epf_home"] == str(toml_home)
    assert payload_toml["data"]["global_db_path"] == str(toml_home / "kb.sqlite")
    assert (toml_home / "kb.sqlite").is_file()

    # EPF_HOME env var overrides config.toml's epf_home.
    monkeypatch.setenv("EPF_HOME", str(env_home))
    res_env = runner.invoke(app, ["config", "init", "--json"])
    assert res_env.exit_code == 0
    payload_env = orjson.loads(res_env.output)
    assert payload_env["data"]["epf_home"] == str(env_home)
    assert (env_home / "kb.sqlite").is_file()


def test_config_init_rejects_malformed_existing_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_cfg = tmp_path / "config.toml"
    bad_cfg.write_text("epf_home = [unclosed", encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(bad_cfg))

    res = runner.invoke(app, ["config", "init", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["config_valid"] is False


def test_config_doctor_readonly_preserves_delete_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_path = tmp_path / "home"
    home_path.mkdir()
    db_path = home_path / "kb.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = DELETE;")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)"
    )
    conn.execute("INSERT INTO schema_migrations VALUES (1, 'init', '2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'epf_home = "{home_path}"\n', encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == 0
    payload = orjson.loads(res.output)
    assert payload["ok"] is True
    assert payload["data"]["global_schema_version"] == 1

    # Verify journal mode stayed DELETE (never mutated to WAL).
    check_conn = sqlite3.connect(str(db_path))
    mode = check_conn.execute("PRAGMA journal_mode;").fetchone()[0]
    check_conn.close()
    assert str(mode).lower() == "delete"


def test_config_doctor_corrupt_db_returns_exit_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_path = tmp_path / "home"
    home_path.mkdir()
    db_path = home_path / "kb.sqlite"
    db_path.write_bytes(b"this is not a valid sqlite database file at all")

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'epf_home = "{home_path}"\n', encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["global_db_valid"] is False


def test_config_doctor_redacts_unexpected_secret_key_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "SYNTHETIC_R2_0327"
    bad_cfg = tmp_path / "config.toml"
    bad_cfg.write_text(
        f'[secrets.demo]\ncommand="ok"\n"{marker}"=true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("EPF_CONFIG", str(bad_cfg))

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    assert marker not in res.output
    assert marker not in (res.stderr if hasattr(res, "stderr") and res.stderr else "")
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["config_valid"] is False
    assert marker not in payload["data"]["error"]
    assert all(marker not in w for w in payload["warnings"])


@pytest.mark.parametrize(
    "content",
    [
        b'[secrets.demo]\ncommand="\xff"\n',
        f"default_limit = {'9' * 5000}\n".encode(),
    ],
)
def test_config_init_and_doctor_handle_invalid_utf8_and_oversized_int(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
) -> None:
    bad_cfg = tmp_path / "config.toml"
    bad_cfg.write_bytes(content)
    monkeypatch.setenv("EPF_CONFIG", str(bad_cfg))

    for subcmd in ("init", "doctor"):
        res = runner.invoke(app, ["config", subcmd, "--json"])
        assert res.exit_code == int(ExitCode.CONFIG_ERROR)
        payload = orjson.loads(res.output)
        assert payload["ok"] is False
        assert payload["data"]["config_valid"] is False
        assert "999999" not in payload["data"]["error"]


def test_config_doctor_bad_schema_migrations_version_exits_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_path = tmp_path / "home"
    home_path.mkdir()
    db_path = home_path / "kb.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE schema_migrations (version TEXT)")
    conn.execute("INSERT INTO schema_migrations VALUES ('bad')")
    conn.commit()
    conn.close()

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'epf_home = "{home_path}"\n', encoding="utf-8")
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)

    res = runner.invoke(app, ["config", "doctor", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["global_db_valid"] is False
    assert "Corrupt schema_migrations version" in payload["data"]["error"]


def test_config_init_and_doctor_expand_tilde_epf_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('epf_home = "~/epf-test"\n', encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)
    monkeypatch.chdir(workdir)

    init_res = runner.invoke(app, ["config", "init", "--json"])
    assert init_res.exit_code == 0
    init_payload = orjson.loads(init_res.output)
    expected_home = fake_home / "epf-test"
    assert init_payload["data"]["epf_home"] == str(expected_home)
    assert (expected_home / "kb.sqlite").is_file()
    assert not (workdir / "~").exists()

    doc_res = runner.invoke(app, ["config", "doctor", "--json"])
    assert doc_res.exit_code == 0
    doc_payload = orjson.loads(doc_res.output)
    assert doc_payload["data"]["epf_home"] == str(expected_home)
    assert doc_payload["data"]["global_db_exists"] is True


def test_config_init_and_doctor_reject_unknown_home_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('epf_home = "~epf-nonexistent-r3/dir"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.delenv("EPF_HOME", raising=False)

    for subcmd in ("init", "doctor"):
        res = runner.invoke(app, ["config", subcmd, "--json"])
        assert res.exit_code == int(ExitCode.CONFIG_ERROR)
        payload = orjson.loads(res.output)
        assert payload["ok"] is False
        assert payload["data"]["config_valid"] is False
        assert "home directory" in payload["data"]["error"].lower()


def test_config_init_wraps_write_oserror_in_json_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Point EPF_CONFIG inside a regular file so parent mkdir/write raises OSError.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    cfg_path = blocker / "config.toml"
    monkeypatch.setenv("EPF_CONFIG", str(cfg_path))
    monkeypatch.setenv("EPF_HOME", str(tmp_path / "home"))

    res = runner.invoke(app, ["config", "init", "--json"])
    assert res.exit_code == int(ExitCode.CONFIG_ERROR)
    payload = orjson.loads(res.output)
    assert payload["ok"] is False
    assert payload["data"]["config_valid"] is False
    assert "failed to write configuration file" in payload["data"]["error"].lower()
