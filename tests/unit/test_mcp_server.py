"""Unit tests for M6 MCP server profiles, schemas, budget enforcement, CLI & configs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import orjson
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from starlette.testclient import TestClient
from typer.testing import CliRunner

from epf import __version__
from epf.cli.main import app as epf_app
from epf.core.models import ExitCode
from epf.mcp.budget import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    FORBIDDEN_RAW_KEYS,
    enforce_payload_budget,
)
from epf.mcp.server import (
    ALL_TOOLS,
    PROFILE_TOOLS,
    McpProfile,
    create_mcp_server,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()


def test_profile_tool_counts_and_exact_names() -> None:
    assert len(ALL_TOOLS) == 14
    assert len(PROFILE_TOOLS[McpProfile.FULL]) == 14
    assert len(PROFILE_TOOLS[McpProfile.SOURCING]) == 7
    assert len(PROFILE_TOOLS[McpProfile.SILICON]) == 10
    assert set(PROFILE_TOOLS[McpProfile.FULL]) == {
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
    }
    assert set(PROFILE_TOOLS[McpProfile.SOURCING]) == {
        "parts_search",
        "part_get",
        "parts_compare",
        "part_alternates",
        "openness_check",
        "bom_evaluate",
        "system_status",
    }
    assert set(PROFILE_TOOLS[McpProfile.SILICON]) == {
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
    }


@pytest.mark.parametrize(
    ("profile", "expected_count", "max_footprint_bytes"),
    [
        (McpProfile.FULL, 14, 28_000),
        (McpProfile.SOURCING, 7, 16_000),
        (McpProfile.SILICON, 10, 20_000),
    ],
)
def test_list_tools_schemas_annotations_and_context_budget(
    profile: McpProfile,
    expected_count: int,
    max_footprint_bytes: int,
) -> None:
    server = create_mcp_server(profile=profile)
    tools = asyncio.run(server.list_tools())
    assert len(tools) == expected_count
    assert {t.name for t in tools} == set(PROFILE_TOOLS[profile])

    write_tools = {"datasheet_locate", "datasheet_slice", "spec_put", "pinmap_put"}
    for tool in tools:
        assert tool.description is not None
        assert 0 < len(tool.description) <= 300, tool.name
        assert tool.input_schema.get("type") == "object", tool.name
        assert tool.output_schema is not None, tool.name
        assert tool.annotations is not None, tool.name
        expected_ro = tool.name not in write_tools
        assert tool.annotations.read_only_hint is expected_ro, tool.name
        assert tool.annotations.destructive_hint is False, tool.name
        props = tool.input_schema.get("properties", {})
        assert "project_root_override" not in props, tool.name
        if tool.name != "openness_check":
            assert "project_root" in props, tool.name

    dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
    footprint = len(orjson.dumps(dumped))
    assert footprint < max_footprint_bytes, f"{profile.value} footprint={footprint}"


def test_in_memory_mcp_client_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path)

    server = create_mcp_server(profile=McpProfile.SOURCING, project_root=tmp_path)

    async def _run() -> tuple[list[str], bool, dict[str, Any]]:
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            c_read, c_write = client_streams
            s_read, s_write = server_streams
            ll = server._lowlevel_server
            task = asyncio.create_task(ll.run(s_read, s_write, ll.create_initialization_options()))
            try:
                async with ClientSession(c_read, c_write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    res = await session.call_tool("system_status", {})
                    sc = res.structured_content
                    assert isinstance(sc, dict)
                    return ([t.name for t in listed.tools], bool(res.is_error), sc)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    tool_names, is_error, payload = asyncio.run(_run())
    assert len(tool_names) == 7
    assert is_error is False
    assert payload["ok"] is True
    assert set(payload["data"].keys()) == {"doctor", "quota", "catalog", "openness"}
    assert not (home / "kb.sqlite").exists()


def test_streamable_http_app_mounts_cleanly() -> None:
    server = create_mcp_server(profile=McpProfile.SOURCING)
    asgi_app = server.streamable_http_app()

    with TestClient(asgi_app, base_url="http://127.0.0.1:8765") as client:
        resp = client.get("/mcp")
    # Streamable HTTP rejects bare GET without session/Accept header (400/405/406) or starts SSE.
    # Anything other than 404/500 confirms /mcp is mounted cleanly with lifespan initialized.
    assert resp.status_code not in (404, 500)


def test_enforce_payload_budget_scrubs_raw_keys_and_truncates() -> None:
    oversized = {
        "ok": True,
        "data": {
            "raw_payload": {"giant": "x" * 5000},
            "nested": {
                "raw_json": "should be stripped",
                "ProductVariations": [{"id": 1}],
                "keep": "ok",
            },
            "results": [
                {
                    "mpn": f"PART-{i:03d}",
                    "text": "A" * 600,
                }
                for i in range(40)
            ],
        },
        "warnings": [],
        "meta": {"schema_version": "1", "timing_ms": 1},
    }
    bounded = enforce_payload_budget(oversized, max_bytes=4096)
    encoded = orjson.dumps(bounded, option=orjson.OPT_SORT_KEYS)
    assert len(encoded) <= 4096
    decoded = orjson.loads(encoded)
    assert decoded["ok"] is True
    assert decoded["data"]["truncated"] is True
    assert decoded["data"]["truncated_fields"]
    assert decoded["data"]["nested"] == {"keep": "ok"}
    assert any(w.startswith("PAYLOAD_TRUNCATED:") for w in decoded["warnings"])
    text = encoded.decode("utf-8")
    for key in FORBIDDEN_RAW_KEYS:
        assert f'"{key}"' not in text


def test_enforce_payload_budget_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        enforce_payload_budget(
            {"ok": True, "data": {}, "warnings": [], "meta": {}},
            max_bytes=128,
        )
    assert DEFAULT_MAX_PAYLOAD_BYTES == 65_536


def test_mcp_cli_and_entrypoint_validation() -> None:
    help_res = runner.invoke(epf_app, ["mcp", "serve", "--help"])
    assert help_res.exit_code == 0
    assert "--profile" in help_res.output
    assert "--transport" in help_res.output

    bad_profile = runner.invoke(epf_app, ["mcp", "serve", "--profile", "bogus", "--json"])
    assert bad_profile.exit_code == int(ExitCode.USAGE_ERROR)
    assert orjson.loads(bad_profile.output)["ok"] is False

    bad_transport = runner.invoke(epf_app, ["mcp", "serve", "--transport", "ftp", "--json"])
    assert bad_transport.exit_code == int(ExitCode.USAGE_ERROR)
    assert orjson.loads(bad_transport.output)["ok"] is False

    bad_port = runner.invoke(epf_app, ["mcp", "serve", "--port", "99999", "--json"])
    assert bad_port.exit_code == int(ExitCode.USAGE_ERROR)
    assert orjson.loads(bad_port.output)["ok"] is False

    bad_budget = runner.invoke(epf_app, ["mcp", "serve", "--max-payload-bytes", "100", "--json"])
    assert bad_budget.exit_code == int(ExitCode.USAGE_ERROR)
    assert orjson.loads(bad_budget.output)["ok"] is False

    proc_ver = subprocess.run(
        [sys.executable, "-m", "epf.mcp.server", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_ver.stdout.strip() == f"epf-mcp {__version__}"

    proc_help = subprocess.run(
        [sys.executable, "-m", "epf.mcp.server", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--profile" in proc_help.stdout
    assert "--max-payload-bytes" in proc_help.stdout


def test_mcp_client_config_snippets_parse_cleanly() -> None:
    mcp_docs = REPO_ROOT / "docs" / "mcp"
    t3_cfg = json.loads((mcp_docs / "t3-code.json").read_text(encoding="utf-8"))
    claude_cfg = json.loads((mcp_docs / "claude-desktop.json").read_text(encoding="utf-8"))
    codex_cfg = tomllib.loads((mcp_docs / "codex.toml").read_text(encoding="utf-8"))

    assert t3_cfg["mcpServers"]["electronics-part-finder"]["command"] == "epf-mcp"
    assert claude_cfg["mcpServers"]["electronics-part-finder"]["command"] == "epf-mcp"
    assert codex_cfg["mcp_servers"]["epf"]["command"] == "epf-mcp"
    assert "--profile" in t3_cfg["mcpServers"]["electronics-part-finder"]["args"]
    assert (mcp_docs / "README.md").is_file()

    for path in sorted(mcp_docs.iterdir()):
        raw = path.read_text(encoding="utf-8")
        assert "/Users/" not in raw, path.name
        assert "/home/" not in raw, path.name


def test_enforce_payload_budget_huge_metadata_dict_hard_cap() -> None:
    huge_meta = {
        f"meta_key_{i:04d}_{'k' * 20}": f"value_{i:04d}_" + ("V" * 200) for i in range(500)
    }
    envelope = {
        "ok": True,
        "data": {
            "pinmap": {
                "base_electrical_key": "acme:BIG",
                "metadata": huge_meta,
                "pins": [{"pin_number": str(i), "pin_name": f"P{i}"} for i in range(50)],
            }
        },
        "warnings": [],
        "meta": {"schema_version": "1", "timing_ms": 12},
    }
    for cap in (4096, 65_536):
        bounded = enforce_payload_budget(envelope, max_bytes=cap)
        raw = orjson.dumps(bounded, option=orjson.OPT_SORT_KEYS)
        assert len(raw) <= cap, f"cap={cap} got={len(raw)}"
        assert bounded["ok"] is True
        assert bounded["data"]["truncated"] is True


def test_symbol_verify_blank_min_trust_over_mcp_returns_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "epf_home"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("EPF_HOME", str(home))
    monkeypatch.setenv("EPF_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path)

    server = create_mcp_server(profile=McpProfile.SILICON, project_root=tmp_path)

    async def _run() -> tuple[bool, dict[str, Any] | None]:
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            c_read, c_write = client_streams
            s_read, s_write = server_streams
            ll = server._lowlevel_server
            task = asyncio.create_task(ll.run(s_read, s_write, ll.create_initialization_options()))
            try:
                async with ClientSession(c_read, c_write) as session:
                    await session.initialize()
                    res = await session.call_tool(
                        "symbol_verify",
                        {
                            "mpn": "ANY",
                            "package": "QFN-4",
                            "symbol_data": {"mpn": "ANY", "package": "QFN-4", "pins": []},
                            "min_trust": "",
                        },
                    )
                    sc = res.structured_content
                    return (bool(res.is_error), sc if isinstance(sc, dict) else None)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    is_error, payload = asyncio.run(_run())
    assert is_error is False
    assert payload is not None
    assert payload["ok"] is False
    assert "min_trust" in payload["data"]["error"]


def test_enforce_payload_budget_deep_nesting_returns_bounded_envelope() -> None:
    for depth in (253, 600):
        nested: dict[str, Any] = {"leaf": "ok"}
        for idx in range(depth):
            nested = {f"l{idx}": nested}
        envelope = {
            "ok": True,
            "data": nested,
            "warnings": [],
            "meta": {"schema_version": "1", "timing_ms": 1},
        }
        bounded = enforce_payload_budget(envelope, max_bytes=4096)
        raw = orjson.dumps(bounded, option=orjson.OPT_SORT_KEYS)
        assert len(raw) <= 4096
        assert bounded["ok"] is True
        assert bounded["data"]["truncated"] is True


def test_enforce_payload_budget_scrubs_inline_image_data_uris() -> None:
    envelope = {
        "ok": True,
        "data": {
            "pinmap": {
                "metadata": {"preview": "data:image/png;base64,AA=="},
                "note": "prefix data:image/svg+xml;base64,PHN2Zz4= suffix",
            }
        },
        "warnings": [],
        "meta": {"schema_version": "1"},
    }
    bounded = enforce_payload_budget(envelope, max_bytes=4096)
    encoded = orjson.dumps(bounded).decode("utf-8")
    assert "data:image/" not in encoded.lower()
    assert bounded["data"]["pinmap"]["metadata"]["preview"] == "[omitted: inline image data URI]"


def test_enforce_payload_budget_branching_cycle_and_data_uri_keys() -> None:
    import time

    cyc: dict[str, Any] = {}
    cyc["a"] = cyc
    cyc["b"] = cyc
    envelope = {
        "ok": True,
        "data": {"cycle": cyc},
        "warnings": [],
        "meta": {"schema_version": "1"},
    }
    t0 = time.monotonic()
    bounded = enforce_payload_budget(envelope, max_bytes=4096)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    raw = orjson.dumps(bounded, option=orjson.OPT_SORT_KEYS)
    assert len(raw) <= 4096
    assert "cyclic reference" in raw.decode("utf-8")

    key_env = {
        "ok": True,
        "data": {"metadata": {"DaTa:iMaGe/png;base64,AA==": "preview"}},
        "warnings": [],
        "meta": {"schema_version": "1"},
    }
    key_bounded = enforce_payload_budget(key_env, max_bytes=4096)
    assert "data:image/" not in orjson.dumps(key_bounded).decode("utf-8").lower()


def test_enforce_payload_budget_literal_placeholder_collision_and_strip_raw_keys_dag() -> None:
    from epf.mcp.budget import strip_raw_keys

    # Both key orders preserve both "preview" and "literal" without overwriting.
    for data_map in (
        {
            "DaTa:iMaGe/png;base64,AA==": "preview",
            "[omitted: inline image data URI]": "literal",
        },
        {
            "[omitted: inline image data URI]": "literal",
            "DaTa:iMaGe/png;base64,AA==": "preview",
        },
    ):
        bounded = enforce_payload_budget(
            {"ok": True, "data": {"metadata": data_map}, "warnings": [], "meta": {}},
            max_bytes=4096,
        )
        encoded = orjson.dumps(bounded).decode("utf-8")
        assert "data:image/" not in encoded.lower()
        meta = bounded["data"]["metadata"]
        assert meta["[omitted: inline image data URI]"] == "literal"
        assert set(meta.values()) == {"literal", "preview"}

    # Depth-15 shared binary DAG (2^16-1 = 65,535 paths) bounded by standalone strip_raw_keys.
    dag: Any = {"leaf": 1}
    for _ in range(15):
        dag = {"l": dag, "r": dag}
    scrubbed = strip_raw_keys(dag)
    assert "[truncated: node budget exceeded]" in orjson.dumps(scrubbed).decode("utf-8")
