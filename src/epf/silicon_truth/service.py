"""Shared datasheet, spec, and pinmap service helpers for CLI and MCP parity (M6)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from epf.bom.models import contains_private_path
from epf.core.blobs import BlobStore, validate_sha256
from epf.core.config import expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import CanonicalPart, Scope, SpecClaim, VerificationStatus
from epf.silicon_truth.nda import load_merged_part
from epf.silicon_truth.pinmap_models import PinMap
from epf.silicon_truth.pinmap_store import get_pinmap, resolve_base_electrical_key
from epf.silicon_truth.specs import ALLOWED_SPEC_PUT_TIERS, SpecVerificationError

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EMBEDDED_SHA256_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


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


def is_digest_project_only(
    digest: str,
    *,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> bool:
    """Return True if ``digest`` exists in project-local storage and not in global storage."""
    if not is_sha256_hex(digest):
        return False
    norm = validate_sha256(digest)
    if global_blobs is not None and global_blobs.exists(norm):
        return False
    if project_blobs is not None and project_blobs.exists(norm):
        return True
    if project_db is not None:
        for table_name, col_name in (
            ("blobs", "sha256"),
            ("datasheet_documents", "sha256"),
            ("pinmaps", "source_doc_sha256"),
            ("pin_records", "source_doc_sha256"),
            ("power_sequencing", "source_doc_sha256"),
            ("parts", "primary_datasheet_sha256"),
            ("behavioral_curves", "source_blob_sha256"),
            ("simulation_models", "blob_sha256"),
            ("design_collateral", "blob_sha256"),
        ):
            has_table = (
                project_db.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                is not None
            )
            if has_table:
                row = project_db.connection.execute(
                    f"SELECT 1 FROM {table_name} WHERE LOWER({col_name}) = ? LIMIT 1",
                    (norm,),
                ).fetchone()
                if row is not None:
                    return True
    return False


def contains_project_only_digest(
    text: str,
    *,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> bool:
    """Return True if any 64-hex SHA-256 token inside ``text`` is project-only."""
    if not text:
        return False
    for match in _EMBEDDED_SHA256_RE.finditer(text):
        if is_digest_project_only(
            match.group(0),
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        ):
            return True
    return False


def _assert_no_nda_leak_in_object(
    obj: Any,
    *,
    label: str,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> None:
    """Iteratively inspect all dict keys and string values for private paths or NDA digests."""
    seen: set[int] = set()
    stack: list[Any] = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise ValueError(f"Cannot write global {label} containing a private/NDA path.")
            if contains_project_only_digest(
                node,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            ):
                raise ValueError(
                    f"Cannot write global {label} citing a project-local NDA datasheet blob."
                )
        elif isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for k, v in node.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            stack.extend(node)


def is_target_project_owned(
    target: str,
    *,
    project_db: Database | None,
    package_code: str | None = None,
) -> bool:
    """Return True if ``target`` matches a project-scoped/NDA part or project PinMap."""
    if project_db is None or not target.strip():
        return False
    proj_part = load_merged_part(target, global_db=None, project_db=project_db)
    if proj_part is not None and (proj_part.scope == Scope.PROJECT or proj_part.is_custom_nda):
        return True
    if package_code is not None:
        key = resolve_base_electrical_key(project_db, target)
        existing_pm = get_pinmap(project_db, key, package_code, scope=Scope.PROJECT)
        if existing_pm is not None:
            return True
    return False


def resolve_pinmap_put_scope(
    mpn: str,
    package: str,
    raw_payload: dict[str, Any],
    *,
    explicit_scope: Scope | None,
    project_db_path: Path,
    project_blobs_dir: Path,
    global_blobs_dir: Path,
) -> Scope:
    """Resolve and validate target scope for ``pinmap put`` before opening writable DBs."""
    payload_scope: Scope | None = None
    raw_scope = raw_payload.get("scope")
    if raw_scope is not None:
        if not isinstance(raw_scope, str) or not raw_scope.strip():
            raise ValueError(
                f"Invalid payload scope {raw_scope!r}; expected 'global' or 'project'."
            )
        try:
            payload_scope = Scope(raw_scope.strip().lower())
        except ValueError as exc:
            raise ValueError(
                f"Invalid payload scope {raw_scope!r}; expected 'global' or 'project'."
            ) from exc

    if explicit_scope is not None and payload_scope is not None and explicit_scope != payload_scope:
        raise ValueError(
            f"Conflicting scope: requested {explicit_scope.value!r} but payload specifies "
            f"{payload_scope.value!r}."
        )

    requested_scope = explicit_scope if explicit_scope is not None else payload_scope
    project_db: Database | None = None
    try:
        if project_db_path.is_file():
            project_db = Database(project_db_path, read_only=True)
        proj_blobs = BlobStore(project_blobs_dir) if project_blobs_dir.is_dir() else None
        glob_blobs = BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None

        raw_key = raw_payload.get("base_electrical_key")
        proj_owned = is_target_project_owned(mpn, project_db=project_db, package_code=package)
        if not proj_owned and raw_key is not None and str(raw_key).strip():
            proj_owned = is_target_project_owned(
                str(raw_key).strip(), project_db=project_db, package_code=package
            )

        if proj_owned:
            if requested_scope == Scope.GLOBAL:
                raise ValueError(
                    "Cannot write PinMap for project-scoped/NDA target to global scope; "
                    "use scope='project' or promote explicitly via "
                    "'epf part promote --confirm-public'."
                )
            return Scope.PROJECT

        eff_scope = requested_scope if requested_scope is not None else Scope.GLOBAL
        if eff_scope == Scope.GLOBAL:
            _assert_no_nda_leak_in_object(
                {"mpn": mpn, "package": package, "payload": raw_payload},
                label="PinMap",
                project_db=project_db,
                project_blobs=proj_blobs,
                global_blobs=glob_blobs,
            )
        return eff_scope
    finally:
        if project_db is not None:
            project_db.close()


def assert_global_pinmap_non_nda(
    pinmap: PinMap,
    *,
    project_db_path: Path,
    project_blobs_dir: Path,
    global_blobs_dir: Path,
) -> None:
    """Validate the complete resolved PinMap carries no private paths or project-only digests."""
    project_db: Database | None = None
    try:
        if project_db_path.is_file():
            project_db = Database(project_db_path, read_only=True)
        proj_blobs = BlobStore(project_blobs_dir) if project_blobs_dir.is_dir() else None
        glob_blobs = BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None
        _assert_no_nda_leak_in_object(
            pinmap.model_dump(mode="json"),
            label="PinMap",
            project_db=project_db,
            project_blobs=proj_blobs,
            global_blobs=glob_blobs,
        )
    finally:
        if project_db is not None:
            project_db.close()


def assert_global_object_non_nda(
    obj: Any,
    *,
    label: str,
    project_db_path: Path,
    project_blobs_dir: Path,
    global_blobs_dir: Path,
) -> None:
    """Validate any object (strings, rows, nested dicts) carries no private paths or NDA digests."""
    project_db: Database | None = None
    try:
        if project_db_path.is_file():
            project_db = Database(project_db_path, read_only=True)
        proj_blobs = BlobStore(project_blobs_dir) if project_blobs_dir.is_dir() else None
        glob_blobs = BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None
        _assert_no_nda_leak_in_object(
            obj,
            label=label,
            project_db=project_db,
            project_blobs=proj_blobs,
            global_blobs=glob_blobs,
        )
    finally:
        if project_db is not None:
            project_db.close()


def assert_global_text_non_nda(
    text: str,
    *,
    label: str,
    project_db_path: Path,
    project_blobs_dir: Path,
    global_blobs_dir: Path,
) -> None:
    """Validate raw imported text carries no private paths or project-only digests."""
    assert_global_object_non_nda(
        text,
        label=label,
        project_db_path=project_db_path,
        project_blobs_dir=project_blobs_dir,
        global_blobs_dir=global_blobs_dir,
    )


def validate_spec_put_claims(
    raw_items: list[Any],
    *,
    default_subject_key: str,
    default_scope: Scope,
) -> list[SpecClaim]:
    """Validate SpecClaim objects, enforcing target subject/scope and trust-tier ceiling."""
    claims: list[SpecClaim] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("Each entry in claims JSON must be an object.")
        payload = dict(item)
        if "subject_key" in payload and payload["subject_key"] is not None:
            supplied_subj = str(payload["subject_key"]).strip()
            if supplied_subj != default_subject_key:
                raise ValueError(
                    f"Claim subject_key {supplied_subj!r} does not match target "
                    f"{default_subject_key!r}."
                )
        payload["subject_key"] = default_subject_key

        if "scope" in payload and payload["scope"] is not None:
            raw_sc = str(payload["scope"]).strip().lower()
            try:
                supplied_scope = Scope(raw_sc)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid claim scope {payload['scope']!r}; expected 'global' or 'project'."
                ) from exc
            if supplied_scope != default_scope:
                raise SpecVerificationError(
                    "SCOPE_MISMATCH",
                    (
                        f"Claim scope {supplied_scope.value!r} does not match target scope "
                        f"{default_scope.value!r}."
                    ),
                    details={
                        "subject_key": default_subject_key,
                        "claim_scope": supplied_scope.value,
                        "target_scope": default_scope.value,
                    },
                )
        payload["scope"] = default_scope.value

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


def assert_global_claims_non_nda(
    claims: list[SpecClaim],
    *,
    target_is_project_owned: bool,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> None:
    """Reject writing project-owned targets, NDA blobs, or private paths into global scope."""
    if target_is_project_owned:
        raise ValueError(
            "Cannot write global SpecClaim for a project-scoped/NDA target; "
            "use scope='project' or promote explicitly via 'epf part promote --confirm-public'."
        )
    for claim in claims:
        _assert_no_nda_leak_in_object(
            claim.model_dump(mode="json"),
            label="SpecClaim",
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )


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
