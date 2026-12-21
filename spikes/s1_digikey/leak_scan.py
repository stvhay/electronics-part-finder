"""Automated secret & PII leak scanner for Spike S1 artifacts.

Compares all files under `spikes/s1_digikey/` and `tests/fixtures/spikes/digikey/`
against the actual runtime dev-pass values (WITHOUT printing them) and against
bearer/JWT/UUID/email/auth-header patterns.

Run:
    uv run --python 3.12 python spikes/s1_digikey/leak_scan.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = [
    ROOT / "spikes" / "s1_digikey",
    ROOT / "tests" / "fixtures" / "spikes" / "digikey",
]
PASS_STORE_DIR = Path.home() / ".local" / "share" / "dev-pass"
SECRET_PATHS = [
    ("digikey_client_id", "projects/electronics-part-finder/digikey/client-id"),
    ("digikey_client_secret", "projects/electronics-part-finder/digikey/client-secret"),
]

# Patterns that must never appear in saved outputs.
# Skip matching regex definition lines inside probe.py / leak_scan.py itself.
PATTERNS = [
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
        re.compile(r"(?i)authorization[\"']?\s*:\s*[\"']?(?!Bearer \[REDACTED|f\"Bearer)[A-Za-z0-9._+/=-]{8,}"),
    ),
]


def load_secrets() -> list[tuple[str, str]]:
    env = dict(os.environ)
    env["PASSWORD_STORE_DIR"] = str(PASS_STORE_DIR)
    loaded: list[tuple[str, str]] = []
    for label, entry in SECRET_PATHS:
        proc = subprocess.run(
            ["pass", "show", entry],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        lines = proc.stdout.splitlines()
        if lines and lines[0].strip():
            loaded.append((label, lines[0].strip()))
    return loaded


def main() -> int:
    secrets = load_secrets()
    findings: list[str] = []
    files_scanned = 0

    for d in SCAN_DIRS:
        if not d.exists():
            continue
        for path in sorted(d.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            files_scanned += 1
            rel = path.relative_to(ROOT)
            text = path.read_text(encoding="utf-8", errors="replace")

            # Exact runtime secret substring checks (case-sensitive & lower)
            text_lower = text.lower()
            for label, val in secrets:
                if len(val) >= 6 and (val in text or val.lower() in text_lower):
                    findings.append(f"LEAK [{label}] exact match in {rel}")

            # Regex pattern checks
            for line_no, line in enumerate(text.splitlines(), 1):
                for pat_name, pat in PATTERNS:
                    if pat.search(line):
                        findings.append(
                            f"LEAK [{pat_name}] pattern match in {rel}:{line_no}"
                        )

    print(f"Scanned {files_scanned} files across {len(SCAN_DIRS)} directories.")
    if findings:
        for f in findings:
            print(f)
        print("LEAK SCAN: FAIL")
        return 1
    print("LEAK SCAN: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
