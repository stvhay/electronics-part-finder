"""Deterministic CliEnvelope JSON output (orjson) and Rich TTY table rendering."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

import orjson
from rich.console import Console
from rich.table import Table

from epf.core.models import CliEnvelope, EnvelopeMeta, ExitCode


def should_emit_json(*, json_flag: bool = False, fmt: str | None = None) -> bool:
    """Return True when JSON output should be emitted (auto-enabled on non-TTY stdout)."""
    if fmt is not None:
        normalized = fmt.strip().lower()
        if normalized == "json":
            return True
        if normalized == "table":
            return False
        raise ValueError(f"Invalid format {fmt!r}; expected 'json' or 'table'.")
    if json_flag:
        return True
    return not sys.stdout.isatty()


def serialize_envelope(envelope: CliEnvelope[Any]) -> str:
    """Serialize a CliEnvelope deterministically with orjson (sorted keys)."""
    payload = envelope.model_dump(mode="json")
    return orjson.dumps(payload, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def emit_envelope(
    data: Any,
    *,
    ok: bool = True,
    warnings: list[str] | None = None,
    meta: EnvelopeMeta | None = None,
    json_output: bool = True,
    title: str = "epf",
    rows: Sequence[tuple[str, str]] | None = None,
    exit_code: ExitCode = ExitCode.OK,
) -> None:
    """Render either a deterministic JSON envelope or a Rich human table."""
    envelope: CliEnvelope[Any] = CliEnvelope(
        ok=ok,
        data=data,
        warnings=warnings or [],
        meta=meta or EnvelopeMeta(),
    )
    if json_output:
        sys.stdout.write(serialize_envelope(envelope) + "\n")
    else:
        console = Console()
        table = Table(title=title, show_header=True, header_style="bold")
        table.add_column("Field")
        table.add_column("Value")
        display_rows = rows if rows is not None else _flatten_rows(data)
        for key, value in display_rows:
            table.add_row(key, value)
        console.print(table)
        for warning in envelope.warnings:
            console.print(f"[yellow]warning:[/yellow] {warning}")

    if exit_code != ExitCode.OK:
        raise SystemExit(int(exit_code))


def _flatten_rows(data: Any) -> list[tuple[str, str]]:
    if isinstance(data, dict):
        return [(str(k), _format_cell(v)) for k, v in data.items()]
    return [("result", _format_cell(data))]


def _format_cell(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return orjson.dumps(value, option=orjson.OPT_SORT_KEYS).decode("utf-8")
    return str(value)
