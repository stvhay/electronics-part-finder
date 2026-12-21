"""Unit tests for spikes/s1_digikey/leak_scan.py hardening (M6b review P1-3)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LEAK_SCAN_PATH = REPO_ROOT / "spikes" / "s1_digikey" / "leak_scan.py"


def _load_leak_scan() -> ModuleType:
    spec = importlib.util.spec_from_file_location("epf_leak_scan_module", LEAK_SCAN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_leak_scan_redacts_secret_in_filename_and_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod: Any = _load_leak_scan()
    sentinel = "SUPER_SECRET_SENTINEL_987654"
    scan_dir = tmp_path / "spikes"
    scan_dir.mkdir()
    secret_file = scan_dir / f"dump_{sentinel}.txt"
    secret_file.write_text(f"token={sentinel}\n", encoding="utf-8")

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_DIRS", [scan_dir])
    monkeypatch.setattr(mod, "load_secrets", lambda *, require_dev_pass: [("fake_key", sentinel)])
    monkeypatch.delenv("CI", raising=False)

    rc = mod.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert sentinel not in captured.out
    assert sentinel not in captured.err
    assert sentinel.lower() not in captured.out.lower()
    assert "[REDACTED]" in captured.out
    assert "LEAK [fake_key]" in captured.out


@pytest.mark.parametrize(
    "exc",
    [
        OSError("exec failed"),
        subprocess.TimeoutExpired(cmd=["pass", "show", "x"], timeout=10.0),
        UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte"),
    ],
)
def test_leak_scan_handles_subprocess_operational_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: BaseException,
) -> None:
    mod: Any = _load_leak_scan()
    store_dir = tmp_path / "dev-pass-secret-dir"
    store_dir.mkdir()
    scan_dir = tmp_path / "spikes"
    scan_dir.mkdir()

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_DIRS", [scan_dir])
    monkeypatch.setattr(mod, "PASS_STORE_DIR", store_dir)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/pass")
    monkeypatch.setattr(mod.subprocess, "run", _boom)
    monkeypatch.delenv("CI", raising=False)

    rc = mod.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert str(store_dir) not in captured.out
    assert str(store_dir) not in captured.err
    assert "LEAK SCAN: FAIL" in captured.out


def test_leak_scan_handles_invalid_utf8_bytes_from_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod: Any = _load_leak_scan()
    store_dir = tmp_path / "dev-pass-secret-dir"
    store_dir.mkdir()
    scan_dir = tmp_path / "spikes"
    scan_dir.mkdir()

    def _bad_utf8(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args=["pass"], returncode=0, stdout=b"\xff\xfe")

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_DIRS", [scan_dir])
    monkeypatch.setattr(mod, "PASS_STORE_DIR", store_dir)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/pass")
    monkeypatch.setattr(mod.subprocess, "run", _bad_utf8)
    monkeypatch.delenv("CI", raising=False)

    rc = mod.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Invalid UTF-8" in captured.out
    assert str(store_dir) not in captured.out


def test_leak_scan_handles_file_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod: Any = _load_leak_scan()
    scan_dir = tmp_path / "spikes"
    scan_dir.mkdir()
    locked_file = scan_dir / "unreadable.json"
    locked_file.write_text("{}", encoding="utf-8")

    orig_read_text = Path.read_text

    def _deny(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == locked_file:
            raise PermissionError("Permission denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_DIRS", [scan_dir])
    monkeypatch.setattr(Path, "read_text", _deny)

    rc = mod.main(["--ci"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "LEAK_SCAN_ERROR [read_failed]" in captured.out
    assert "PermissionError" in captured.out
    assert "LEAK SCAN: FAIL" in captured.out


def test_leak_scan_modes_and_missing_pass_or_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod: Any = _load_leak_scan()
    scan_dir = tmp_path / "spikes"
    scan_dir.mkdir()
    (scan_dir / "clean.txt").write_text("hello world\n", encoding="utf-8")
    missing_store = tmp_path / "missing-dev-pass"

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_DIRS", [scan_dir])
    monkeypatch.setattr(mod, "PASS_STORE_DIR", missing_store)
    monkeypatch.delenv("CI", raising=False)

    # Mutually exclusive flags -> exit 2
    assert mod.main(["--ci", "--require-dev-pass"]) == 2
    capsys.readouterr()

    # --ci mode passes without pass or store
    assert mod.main(["--ci"]) == 0
    assert "mode=ci-pattern-only" in capsys.readouterr().out

    # Missing `pass` executable: default passes, --require-dev-pass fails without abs path
    monkeypatch.setattr(mod.shutil, "which", lambda _name: None)
    assert mod.main([]) == 0
    assert "0 dev-pass entries loaded" in capsys.readouterr().out
    assert mod.main(["--require-dev-pass"]) == 1
    out = capsys.readouterr().out
    assert str(missing_store) not in out
    assert "LEAK SCAN: FAIL" in out

    # Missing store dir: default passes, --require-dev-pass fails without abs path
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/pass")
    assert mod.main([]) == 0
    capsys.readouterr()
    assert mod.main(["--require-dev-pass"]) == 1
    out = capsys.readouterr().out
    assert str(missing_store) not in out
    assert "LEAK SCAN: FAIL" in out
