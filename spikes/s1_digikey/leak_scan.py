"""Automated secret & PII leak scanner for spikes, fixtures, and MCP snippets.

Scans all files under `spikes/`, `tests/fixtures/`, and `docs/mcp/` against:
- regex patterns for bearer/JWT/UUID/email/auth-header patterns,
  common token prefixes, private key blocks, and local user home paths, and
- in local mode (default when `pass` and `~/.local/share/dev-pass` exist),
  the actual runtime dev-pass values WITHOUT printing them.

Run locally:
    uv run --python 3.12 python spikes/s1_digikey/leak_scan.py

Run in CI (pattern checks only, no dev-pass required):
    uv run --python 3.12 python spikes/s1_digikey/leak_scan.py --ci
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = [
    ROOT / "spikes",
    ROOT / "tests" / "fixtures",
    ROOT / "docs" / "mcp",
]
PASS_STORE_DIR = Path.home() / ".local" / "share" / "dev-pass"
PASS_TIMEOUT_SECONDS = 10.0
SECRET_PATHS: list[tuple[str, str, bool]] = [
    ("digikey_client_id", "projects/electronics-part-finder/digikey/client-id", True),
    ("digikey_client_secret", "projects/electronics-part-finder/digikey/client-secret", True),
    ("mouser_api_key", "projects/electronics-part-finder/mouser/api-key", False),
]

# Patterns that must never appear in saved spikes, fixtures, or MCP config snippets.
PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b")),
    ("bearer_literal", re.compile(r"(?i)\bbearer\s+(?!\[REDACTED)[A-Za-z0-9._~+/=-]{8,}")),
    (
        "uuid",
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
    ),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    (
        "auth_header_value",
        re.compile(
            r"(?i)authorization[\"']?\s*:\s*[\"']?"
            r"(?!Bearer \[REDACTED|f\"Bearer)[A-Za-z0-9._+/=-]{8,}"
        ),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "local_home_path",
        re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"),
    ),
]


def _is_truthy_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() not in ("", "0", "false", "no", "off")


def _sanitize_rel_path(rel_str: str, secrets: Sequence[tuple[str, str]]) -> str:
    sanitized = rel_str
    for _label, val in secrets:
        if len(val) >= 6:
            sanitized = re.sub(re.escape(val), "[REDACTED]", sanitized, flags=re.IGNORECASE)
    for _pat_name, pat in PATTERNS:
        sanitized = pat.sub("[REDACTED]", sanitized)
    return sanitized


def load_secrets(*, require_dev_pass: bool) -> list[tuple[str, str]]:
    if shutil.which("pass") is None:
        if require_dev_pass:
            raise RuntimeError("`pass` executable not found (--require-dev-pass set).")
        return []
    if not PASS_STORE_DIR.is_dir():
        if require_dev_pass:
            raise RuntimeError("dev-pass store directory not found (--require-dev-pass set).")
        return []

    env = dict(os.environ)
    env["PASSWORD_STORE_DIR"] = str(PASS_STORE_DIR)
    loaded: list[tuple[str, str]] = []
    for label, entry, required in SECRET_PATHS:
        try:
            proc = subprocess.run(
                ["pass", "show", entry],
                env=env,
                capture_output=True,
                timeout=PASS_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Timed out reading dev-pass entry: {entry}") from None
        except UnicodeDecodeError:
            raise RuntimeError(f"Invalid encoding reading dev-pass entry: {entry}") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                f"Failed to execute `pass` for entry {entry} ({exc.__class__.__name__})."
            ) from None

        if proc.returncode != 0:
            if required and require_dev_pass:
                raise RuntimeError(f"Failed to read required dev-pass entry: {entry}")
            continue

        try:
            stdout_text = (
                proc.stdout.decode("utf-8") if isinstance(proc.stdout, bytes) else str(proc.stdout)
            )
        except UnicodeDecodeError:
            raise RuntimeError(f"Invalid UTF-8 returned for dev-pass entry: {entry}") from None

        lines = stdout_text.splitlines()
        if lines and lines[0].strip():
            loaded.append((label, lines[0].strip()))
        elif required and require_dev_pass:
            raise RuntimeError(f"Blank first line in required dev-pass entry: {entry}")
    return loaded


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan spikes, test fixtures, and MCP config snippets for secrets and PII."
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Skip dev-pass exact-secret lookup and run regex pattern checks only.",
    )
    parser.add_argument(
        "--require-dev-pass",
        action="store_true",
        help="Fail if `pass` or ~/.local/share/dev-pass is unavailable (overrides $CI).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.ci and args.require_dev_pass:
        print("LEAK SCAN: FAIL (--ci and --require-dev-pass are mutually exclusive)")
        return 2

    ci_mode = args.ci or (_is_truthy_env(os.environ.get("CI")) and not args.require_dev_pass)
    if ci_mode:
        secrets: list[tuple[str, str]] = []
        mode_label = "ci-pattern-only"
    else:
        try:
            secrets = load_secrets(require_dev_pass=args.require_dev_pass)
        except RuntimeError as exc:
            print(f"LEAK SCAN: FAIL ({exc})")
            return 1
        mode_label = f"local ({len(secrets)} dev-pass entries loaded)"

    findings: list[str] = []
    files_scanned = 0

    for d in SCAN_DIRS:
        if not d.exists():
            continue
        try:
            entries = sorted(d.rglob("*"))
        except OSError as exc:
            findings.append(f"LEAK_SCAN_ERROR [dir_walk_failed] ({exc.__class__.__name__})")
            continue

        for path in entries:
            try:
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                rel = path.relative_to(ROOT)
            except (OSError, ValueError) as exc:
                findings.append(f"LEAK_SCAN_ERROR [stat_failed] ({exc.__class__.__name__})")
                continue

            safe_rel = _sanitize_rel_path(str(rel), secrets)
            files_scanned += 1
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                findings.append(
                    f"LEAK_SCAN_ERROR [read_failed] {safe_rel}: {exc.__class__.__name__}"
                )
                continue

            # Exact runtime secret substring checks (case-sensitive & lower)
            text_lower = text.lower()
            for label, val in secrets:
                if len(val) >= 6 and (val in text or val.lower() in text_lower):
                    findings.append(f"LEAK [{label}] exact match in {safe_rel}")

            # Regex pattern checks
            for line_no, line in enumerate(text.splitlines(), 1):
                for pat_name, pat in PATTERNS:
                    if pat.search(line):
                        findings.append(f"LEAK [{pat_name}] pattern match in {safe_rel}:{line_no}")

    print(f"Scanned {files_scanned} files across {len(SCAN_DIRS)} directories [mode={mode_label}].")
    if findings:
        for f in findings:
            print(f)
        print("LEAK SCAN: FAIL")
        return 1
    print("LEAK SCAN: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
