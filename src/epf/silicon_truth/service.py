"""Shared datasheet, spec, and pinmap service helpers for CLI and MCP parity (M6)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from epf.core.blobs import BlobStore, validate_sha256
from epf.core.config import expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import CanonicalPart, Scope, SpecClaim, VerificationStatus
from epf.silicon_truth.nda import load_merged_part
from epf.silicon_truth.specs import ALLOWED_SPEC_PUT_TIERS, SpecVerificationError

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def is_sha256_hex(value: str) -> bool:
    return bool(_SHA256_RE.match(value.strip()))


def resolve_global_store_paths() -> tuple[Path, Path]:
    cfg = load_config()
    epf_home = expand_user_path(cfg.epf_home if cfg.epf_home is not None else resolve_epf_home())
    return (epf_home / "kb.sqlite", epf_home / "blobs")


def resolve_project_store_paths(project_root: Path | None = None) -> tuple[Path, Path]:
    root = (
        expand_user_path(project_root).resolve()
        if project_root is not None
        else Path.cwd().resolve()
    )
    proj_db_path = resolve_project_db_path(root)
    return (proj_db_path, proj_db_path.parent / "blobs")


def resolve_doc_target(
    target: str,
    *,
    global_db: Database | None,
    global_blobs: BlobStore | None,
    project_db: Database | None,
    project_blobs: BlobStore | None,
) -> tuple[str, Database, BlobStore, CanonicalPart | None]:
    """Resolve a target SHA-256 or MPN to ``(sha256, owning_db, owning_blobs, part)``."""
    raw = target.strip()
    if is_sha256_hex(raw):
        digest = validate_sha256(raw)
        if project_db is not None and project_blobs is not None:
            has_proj_doc = (
                project_db.connection.execute(
                    "SELECT 1 FROM datasheet_documents WHERE sha256 = ?", (digest,)
                ).fetchone()
                is not None
            )
            if has_proj_doc or project_blobs.exists(digest):
                return (digest, project_db, project_blobs, None)
        if global_db is not None and global_blobs is not None:
            return (digest, global_db, global_blobs, None)
        raise ValueError(f"Datasheet {digest} not found in any existing database.")

    part = load_merged_part(raw, global_db=global_db, project_db=project_db)
    if part is None:
        raise ValueError(f"Unknown part or SHA-256 digest: {target!r}")
    if not part.primary_datasheet_sha256:
        raise ValueError(
            f"Part {part.mpn_display!r} has no stored datasheet SHA-256; run `epf datasheet fetch`."
        )
    if part.scope == Scope.PROJECT and project_db is not None and project_blobs is not None:
        return (part.primary_datasheet_sha256, project_db, project_blobs, part)
    if global_db is not None and global_blobs is not None:
        return (part.primary_datasheet_sha256, global_db, global_blobs, part)
    raise ValueError(f"Global database does not exist for part {part.mpn_display!r}.")


def resolve_subject_key(
    target: str,
    *,
    global_db: Database | None,
    project_db: Database | None,
) -> tuple[str, CanonicalPart | None]:
    part = load_merged_part(target, global_db=global_db, project_db=project_db)
    if part is not None:
        return (part.base_electrical_key, part)
    return (target.strip(), None)


def validate_spec_put_claims(
    raw_items: list[Any],
    *,
    default_subject_key: str,
    default_scope: Scope,
) -> list[SpecClaim]:
    """Validate SpecClaim objects and enforce caller trust-tier ceiling."""
    claims: list[SpecClaim] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("Each entry in claims JSON must be an object.")
        payload = dict(item)
        payload.setdefault("subject_key", default_subject_key)
        payload.setdefault("scope", default_scope.value)
        try:
            claim = SpecClaim.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"Invalid SpecClaim schema: {exc}") from exc
        if claim.source_tier not in ALLOWED_SPEC_PUT_TIERS:
            raise SpecVerificationError(
                "DISALLOWED_SOURCE_TIER",
                (
                    f"spec put only accepts source_tier in "
                    f"{sorted(t.value for t in ALLOWED_SPEC_PUT_TIERS)}; "
                    f"got {claim.source_tier.value!r}."
                ),
                details={
                    "subject_key": claim.subject_key,
                    "attr_key": claim.attr_key,
                    "source_tier": claim.source_tier.value,
                    "allowed_tiers": sorted(t.value for t in ALLOWED_SPEC_PUT_TIERS),
                },
            )
        claims.append(
            claim.model_copy(update={"verification_status": VerificationStatus.UNVERIFIED})
        )
    return claims


def parse_claims_json_bytes(
    raw_bytes: bytes,
    *,
    default_subject_key: str,
    default_scope: Scope,
) -> list[SpecClaim]:
    """Parse JSON bytes (object or list) into validated caller ``SpecClaim`` instances."""
    try:
        parsed = orjson.loads(raw_bytes)
    except orjson.JSONDecodeError as exc:
        raise ValueError(f"Malformed claims JSON: {exc}") from exc
    if isinstance(parsed, dict):
        raw_items: list[Any] = [parsed]
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        raise ValueError("Claims JSON must be a claim object or a list of claim objects.")
    return validate_spec_put_claims(
        raw_items,
        default_subject_key=default_subject_key,
        default_scope=default_scope,
    )
