"""Typer CLI command group for ``epf mcp serve`` (M6)."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Annotated, Literal

import typer

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.models import EnvelopeMeta, ExitCode
from epf.mcp.budget import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    MAX_MAX_PAYLOAD_BYTES,
    MIN_MAX_PAYLOAD_BYTES,
)
from epf.mcp.server import McpProfile, run_mcp_server

mcp_app = typer.Typer(
    name="mcp",
    help="Run the epf-mcp server over stdio or Streamable HTTP.",
    no_args_is_help=True,
)


def _fail(msg: str, *, started: float, json_out: bool, title: str) -> None:
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {"error": msg},
        ok=False,
        warnings=[msg],
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        exit_code=ExitCode.USAGE_ERROR,
    )


@mcp_app.command("serve")
def mcp_serve_command(
    profile: Annotated[
        str,
        typer.Option("--profile", help="Tool profile: full, sourcing, or silicon."),
    ] = McpProfile.FULL.value,
    transport: Annotated[
        str,
        typer.Option("--transport", help="Transport: stdio or http (Streamable HTTP)."),
    ] = "stdio",
    host: Annotated[
        str,
        typer.Option("--host", help="Bind host for --transport http."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="Bind port for --transport http (1-65535)."),
    ] = 8765,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Default hardware project root for .epf/ overlay."),
    ] = None,
    max_payload_bytes: Annotated[
        int,
        typer.Option(
            "--max-payload-bytes",
            help=(
                f"Maximum serialized MCP response size "
                f"({MIN_MAX_PAYLOAD_BYTES}-{MAX_MAX_PAYLOAD_BYTES})."
            ),
        ),
    ] = DEFAULT_MAX_PAYLOAD_BYTES,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit validation errors as structured JSON."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format for errors: json or table."),
    ] = None,
) -> None:
    """Start the ``epf-mcp`` server over stdio or local Streamable HTTP."""
    started = time.perf_counter()
    title = "epf mcp serve"
    try:
        json_out = should_emit_json(json_flag=json_flag, fmt=fmt)
    except ValueError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_flag or not sys.stdout.isatty(),
            title=title,
        )
        return

    try:
        parsed_profile = McpProfile(profile.strip().lower())
    except ValueError:
        valid = ", ".join(p.value for p in McpProfile)
        _fail(
            f"Invalid --profile {profile!r}; expected one of: {valid}.",
            started=started,
            json_out=json_out,
            title=title,
        )
        return

    transport_norm = transport.strip().lower()
    if transport_norm not in ("stdio", "http"):
        _fail(
            f"Invalid --transport {transport!r}; expected 'stdio' or 'http'.",
            started=started,
            json_out=json_out,
            title=title,
        )
        return

    if not (1 <= port <= 65535):
        _fail(
            f"Invalid --port {port}; must be between 1 and 65535.",
            started=started,
            json_out=json_out,
            title=title,
        )
        return

    if not (MIN_MAX_PAYLOAD_BYTES <= max_payload_bytes <= MAX_MAX_PAYLOAD_BYTES):
        _fail(
            f"Invalid --max-payload-bytes {max_payload_bytes}; must be between "
            f"{MIN_MAX_PAYLOAD_BYTES} and {MAX_MAX_PAYLOAD_BYTES}.",
            started=started,
            json_out=json_out,
            title=title,
        )
        return

    eff_transport: Literal["stdio", "http"] = "stdio" if transport_norm == "stdio" else "http"
    run_mcp_server(
        profile=parsed_profile,
        transport=eff_transport,
        host=host,
        port=port,
        project_root=project_root,
        max_payload_bytes=max_payload_bytes,
    )


def register_mcp_commands(app: typer.Typer) -> None:
    """Register ``epf mcp`` subcommands onto the root Typer app."""
    app.add_typer(mcp_app, name="mcp")
