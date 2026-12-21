"""Minimal MCP server entrypoint placeholder (full implementation in M6)."""

from __future__ import annotations

import sys


def main() -> None:
    """Entry point for ``epf-mcp``."""
    print(
        "epf-mcp server is not yet implemented (scheduled for milestone M6). "
        "Use the `epf` CLI in the meantime.",
        file=sys.stderr,
    )
    raise SystemExit(2)


if __name__ == "__main__":
    main()
