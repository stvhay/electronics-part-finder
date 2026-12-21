"""MCP server wrapping the EPF shared service layer (M6, SPEC §13.2).

Uses the official Python ``mcp`` 2.x SDK (``MCPServer``) with three selectable
profiles (``full``, ``sourcing``, ``silicon``) and ``stdio`` or Streamable HTTP
transport.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from epf import __version__
from epf.mcp.budget import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    MAX_MAX_PAYLOAD_BYTES,
    MIN_MAX_PAYLOAD_BYTES,
)
from epf.mcp.handlers import (
    handle_bom_evaluate,
    handle_datasheet_locate,
    handle_datasheet_slice,
    handle_openness_check,
    handle_part_alternates,
    handle_part_get,
    handle_parts_compare,
    handle_parts_search,
    handle_pinmap_get,
    handle_pinmap_put,
    handle_spec_conflicts,
    handle_spec_put,
    handle_symbol_verify,
    handle_system_status,
)


class McpProfile(StrEnum):
    """Selectable MCP tool-surface profiles to keep agent context lean."""

    FULL = "full"
    SOURCING = "sourcing"
    SILICON = "silicon"


ALL_TOOLS: tuple[str, ...] = (
    "parts_search",
    "part_get",
    "parts_compare",
    "part_alternates",
    "datasheet_locate",
    "datasheet_slice",
    "spec_put",
    "spec_conflicts",
    "pinmap_get",
    "pinmap_put",
    "symbol_verify",
    "openness_check",
    "bom_evaluate",
    "system_status",
)

PROFILE_TOOLS: dict[McpProfile, tuple[str, ...]] = {
    McpProfile.FULL: ALL_TOOLS,
    McpProfile.SOURCING: (
        "parts_search",
        "part_get",
        "parts_compare",
        "part_alternates",
        "openness_check",
        "bom_evaluate",
        "system_status",
    ),
    McpProfile.SILICON: (
        "part_get",
        "datasheet_locate",
        "datasheet_slice",
        "spec_put",
        "spec_conflicts",
        "pinmap_get",
        "pinmap_put",
        "symbol_verify",
        "openness_check",
        "system_status",
    ),
}

_RO_LOCAL = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_RO_NET = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_WRITE_LOCAL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_WRITE_NET = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

_SERVER_INSTRUCTIONS = (
    "Local-first electronics part intelligence, datasheet truth, PinMap/symbol verification, "
    "silicon openness gating, and BOM evaluation. Every tool returns a structured JSON envelope "
    "{ok, data, warnings, meta} with bounded payload size and zero raw distributor dumps."
)


def create_mcp_server(
    *,
    profile: McpProfile = McpProfile.FULL,
    project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> MCPServer:
    """Build an ``MCPServer`` registering only tools enabled for ``profile``."""
    if not (MIN_MAX_PAYLOAD_BYTES <= max_payload_bytes <= MAX_MAX_PAYLOAD_BYTES):
        raise ValueError(
            f"max_payload_bytes must be between {MIN_MAX_PAYLOAD_BYTES} and "
            f"{MAX_MAX_PAYLOAD_BYTES}, got {max_payload_bytes}."
        )

    enabled = set(PROFILE_TOOLS[profile])
    default_project_root = project_root
    server = MCPServer(
        name="electronics-part-finder",
        version=__version__,
        instructions=_SERVER_INSTRUCTIONS,
        log_level="WARNING",
    )

    if "parts_search" in enabled:

        @server.tool(
            name="parts_search",
            description=(
                "Search components across local KB, offline JLCPCB mirror, and configured "
                "providers with three-valued SI filtering and openness gating."
            ),
            annotations=_RO_NET,
            structured_output=True,
        )
        def parts_search(
            query: str = "",
            category: str | None = None,
            where: list[str] | None = None,
            strict: bool = False,
            include_unknown: bool = False,
            include_failed: bool = False,
            min_trust: str | None = None,
            openness: str | None = None,
            source: str = "auto",
            in_stock: bool = False,
            pcba_basic: bool = False,
            sort: str | None = None,
            limit: int = 20,
            fields: list[str] | None = None,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_parts_search(
                query=query,
                category=category,
                where=where,
                strict=strict,
                include_unknown=include_unknown,
                include_failed=include_failed,
                min_trust=min_trust,
                openness=openness,
                source=source,
                in_stock=in_stock,
                pcba_basic=pcba_basic,
                sort=sort,
                limit=limit,
                fields=fields,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "part_get" in enabled:

        @server.tool(
            name="part_get",
            description=(
                "Inspect a canonical part, its commercial offers, active SpecClaims, and "
                "conflicts without raw distributor JSON."
            ),
            annotations=_RO_NET,
            structured_output=True,
        )
        def part_get(
            mpn: str,
            source: str = "auto",
            fields: list[str] | None = None,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_part_get(
                mpn=mpn,
                source=source,
                fields=fields,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "parts_compare" in enabled:

        @server.tool(
            name="parts_compare",
            description=(
                "Compare two or more MPNs side-by-side across specs, offers, conflicts, and "
                "optional SI constraints."
            ),
            annotations=_RO_NET,
            structured_output=True,
        )
        def parts_compare(
            mpns: list[str],
            where: list[str] | None = None,
            min_trust: str | None = None,
            source: str = "auto",
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_parts_compare(
                mpns=mpns,
                where=where,
                min_trust=min_trust,
                source=source,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "part_alternates" in enabled:

        @server.tool(
            name="part_alternates",
            description=(
                "Rank PinMap-compatible, constraint-checked alternate parts for an MPN or "
                "BOM line. Offline read-only by default."
            ),
            annotations=_RO_NET,
            structured_output=True,
        )
        def part_alternates(
            mpn: str,
            bom_path: str | None = None,
            bom_line: str | None = None,
            constraints_path: str | None = None,
            where: list[str] | None = None,
            openness: str | None = None,
            min_trust: str | None = None,
            source: str = "auto",
            limit: int = 10,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_part_alternates(
                mpn=mpn,
                bom_path=bom_path,
                bom_line=bom_line,
                constraints_path=constraints_path,
                where=where,
                openness=openness,
                min_trust=min_trust,
                source=source,
                limit=limit,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "datasheet_locate" in enabled:

        @server.tool(
            name="datasheet_locate",
            description=(
                "Search indexed datasheet pages via FTS5. Optionally fetch and index first "
                "only when url or fetch_if_missing=true is supplied."
            ),
            annotations=_WRITE_NET,
            structured_output=True,
        )
        def datasheet_locate(
            target: str,
            query: str,
            limit: int = 5,
            url: str | None = None,
            fetch_if_missing: bool = False,
            scope: str | None = None,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_datasheet_locate(
                target=target,
                query=query,
                limit=limit,
                url=url,
                fetch_if_missing=fetch_if_missing,
                scope=scope,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "datasheet_slice" in enabled:

        @server.tool(
            name="datasheet_slice",
            description=(
                "Extract text, tables, and on-disk PNG render paths (never base64) for up to "
                "10 selected datasheet pages."
            ),
            annotations=_WRITE_LOCAL,
            structured_output=True,
        )
        def datasheet_slice(
            target: str,
            pages: str,
            dpi: int = 200,
            tables: bool = True,
            render_png: bool = True,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_datasheet_slice(
                target=target,
                pages=pages,
                dpi=dpi,
                tables=tables,
                render_png=render_png,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "spec_put" in enabled:

        @server.tool(
            name="spec_put",
            description=(
                "Validate, physics-check, verbatim-quote-verify, and store SpecClaims under "
                "strict caller trust ceilings."
            ),
            annotations=_WRITE_LOCAL,
            structured_output=True,
        )
        def spec_put(
            target: str,
            claims: list[dict[str, Any]],
            require_verified: bool = False,
            category: str | None = None,
            scope: str | None = None,
            strict: bool = False,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_spec_put(
                target=target,
                claims=claims,
                require_verified=require_verified,
                category=category,
                scope=scope,
                strict=strict,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "spec_conflicts" in enabled:

        @server.tool(
            name="spec_conflicts",
            description=(
                "List active conflicted SpecClaim groups across global and project-local "
                "scopes (read-only)."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def spec_conflicts(
            target: str | None = None,
            strict: bool = False,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_spec_conflicts(
                target=target,
                strict=strict,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "pinmap_get" in enabled:

        @server.tool(
            name="pinmap_get",
            description=(
                "Retrieve a stored PinMap and PowerSequencing record by (MPN, package) with "
                "optional pin paging (read-only)."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def pinmap_get(
            mpn: str,
            package: str,
            scope: str | None = None,
            include_pins: bool = True,
            pin_limit: int = 200,
            pin_offset: int = 0,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_pinmap_get(
                mpn=mpn,
                package=package,
                scope=scope,
                include_pins=include_pins,
                pin_limit=pin_limit,
                pin_offset=pin_offset,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "pinmap_put" in enabled:

        @server.tool(
            name="pinmap_put",
            description=(
                "Write or merge a PinMap/PowerSequencing record with quote verification and "
                "caller trust-tier ceiling enforcement."
            ),
            annotations=_WRITE_LOCAL,
            structured_output=True,
        )
        def pinmap_put(
            mpn: str,
            package: str,
            pinmap: dict[str, Any],
            scope: str | None = None,
            merge: bool = False,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_pinmap_put(
                mpn=mpn,
                package=package,
                pinmap=pinmap,
                scope=scope,
                merge=merge,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "symbol_verify" in enabled:

        @server.tool(
            name="symbol_verify",
            description=(
                "Verify a KiCad .kicad_sym file or epf.symbol.v1 JSON (path or inline dict) "
                "against PinMap ground truth (read-only)."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def symbol_verify(
            mpn: str,
            package: str,
            symbol_path: str | None = None,
            symbol_data: dict[str, Any] | None = None,
            min_trust: str = "datasheet_verified",
            strict: bool = False,
            ack_errata: list[str] | None = None,
            symbol_name: str | None = None,
            scope: str | None = None,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_symbol_verify(
                mpn=mpn,
                package=package,
                symbol_path=symbol_path,
                symbol_data=symbol_data,
                min_trust=min_trust,
                strict=strict,
                ack_errata=ack_errata,
                symbol_name=symbol_name,
                scope=scope,
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "openness_check" in enabled:

        @server.tool(
            name="openness_check",
            description=(
                "Evaluate MPNs or compatible strings against mainline driver and WHENCE "
                "firmware openness policies (read-only)."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def openness_check(
            identifiers: list[str],
            policy: str = "open-phone-strict",
            category: str | None = None,
            strict: bool = False,
            db_path: str | None = None,
        ) -> dict[str, Any]:
            return handle_openness_check(
                identifiers=identifiers,
                policy=policy,
                category=category,
                strict=strict,
                db_path=db_path,
                max_payload_bytes=max_payload_bytes,
            )

    if "bom_evaluate" in enabled:

        @server.tool(
            name="bom_evaluate",
            description=(
                "Run read-only packaging-aware BOM pricing ladders plus constraint, bus, "
                "PinMap, ECAD, and openness risk auditing."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def bom_evaluate(
            bom_path: str = "bom.yaml",
            constraints_path: str | None = None,
            build_quantities: list[int] | None = None,
            pcba_profile: str = "none",
            openness_policy: str | None = None,
            strict: bool = False,
            include_pricing: bool = True,
            include_audit: bool = True,
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_bom_evaluate(
                bom_path=bom_path,
                constraints_path=constraints_path,
                project_root=project_root,
                build_quantities=build_quantities,
                pcba_profile=pcba_profile,
                openness_policy=openness_policy,
                strict=strict,
                include_pricing=include_pricing,
                include_audit=include_audit,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    if "system_status" in enabled:

        @server.tool(
            name="system_status",
            description=(
                "Inspect config health, API quota budgets, offline JLCPCB catalog status, and "
                "openness index status (read-only; never invokes secret hooks)."
            ),
            annotations=_RO_LOCAL,
            structured_output=True,
        )
        def system_status(
            project_root: str | None = None,
        ) -> dict[str, Any]:
            return handle_system_status(
                project_root=project_root,
                default_project_root=default_project_root,
                max_payload_bytes=max_payload_bytes,
            )

    return server


def run_mcp_server(
    *,
    profile: McpProfile = McpProfile.FULL,
    transport: Literal["stdio", "http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> None:
    """Instantiate and run the EPF MCP server on ``stdio`` or Streamable HTTP."""
    if not (1 <= port <= 65535):
        raise ValueError(f"port must be between 1 and 65535, got {port}.")
    server = create_mcp_server(
        profile=profile,
        project_root=project_root,
        max_payload_bytes=max_payload_bytes,
    )
    if transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport="streamable-http", host=host, port=port)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="epf-mcp",
        description="Run the electronics-part-finder MCP server.",
    )
    parser.add_argument(
        "--profile",
        choices=[p.value for p in McpProfile],
        default=McpProfile.FULL.value,
        help="Tool profile to expose (default: full).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Transport protocol: stdio (default) or http (Streamable HTTP).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for --transport http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port for --transport http (default: 8765).",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Default hardware project root containing .epf/ local overlay.",
    )
    parser.add_argument(
        "--max-payload-bytes",
        type=int,
        default=DEFAULT_MAX_PAYLOAD_BYTES,
        help=f"Maximum serialized response size in bytes (default: {DEFAULT_MAX_PAYLOAD_BYTES}).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"epf-mcp {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``epf-mcp``."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error(f"--port must be between 1 and 65535, got {args.port}")
    if not (MIN_MAX_PAYLOAD_BYTES <= args.max_payload_bytes <= MAX_MAX_PAYLOAD_BYTES):
        parser.error(
            f"--max-payload-bytes must be between {MIN_MAX_PAYLOAD_BYTES} and "
            f"{MAX_MAX_PAYLOAD_BYTES}, got {args.max_payload_bytes}"
        )
    transport: Literal["stdio", "http"] = "stdio" if args.transport == "stdio" else "http"
    run_mcp_server(
        profile=McpProfile(args.profile),
        transport=transport,
        host=args.host,
        port=args.port,
        project_root=args.project_root,
        max_payload_bytes=args.max_payload_bytes,
    )


if __name__ == "__main__":
    main()
