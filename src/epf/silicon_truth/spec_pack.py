"""ToS-safe, NDA-safe portable engineering knowledge packs (epf.spec_pack.v1)."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import os
import sqlite3
import tarfile
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import orjson
from pydantic import Field, ValidationError

from epf.bom.models import contains_private_path
from epf.core.db import Database
from epf.core.models import EpfModel, Scope, SourceTier, SpecClaim, utc_now
from epf.core.units import normalize_mpn
from epf.openness.models import OpennessOverride
from epf.openness.store import OpennessStore
from epf.silicon_truth.collateral import DesignCollateral, add_collateral
from epf.silicon_truth.pinmap_models import PinMap
from epf.silicon_truth.pinmap_store import upsert_pinmap

SPEC_PACK_SCHEMA_VERSION: Literal["epf.spec_pack.v1"] = "epf.spec_pack.v1"
_MAX_MEMBER_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap against decompression bombs.

FORBIDDEN_COMMERCIAL_KEYS: frozenset[str] = frozenset(
    {
        "distributor_offers",
        "offers",
        "price_breaks",
        "stock_qty",
        "distributor_sku",
        "moq",
        "order_multiple",
        "reel_fee",
        "lead_time_weeks",
        "raw_payload",
        "raw_json",
        "raw_response",
        "ProductVariations",
        "my_pricing",
        "account_id",
    }
)
_FORBIDDEN_COMMERCIAL_KEYS_LOWER: frozenset[str] = frozenset(
    k.lower() for k in FORBIDDEN_COMMERCIAL_KEYS
)


class SpecPackError(ValueError):
    """Base error for spec-pack export, verify, and import failures."""


class ToSViolationError(SpecPackError):
    """Raised when forbidden distributor commercial data or distributor_api claims appear."""


class NdaPackExportError(SpecPackError):
    """Raised when project-scoped/NDA records or private filesystem paths appear."""


class PackIntegrityError(SpecPackError):
    """Raised when archive structure, manifest schema, or SHA-256 checksums fail verification."""


class SpecPackPayload(EpfModel):
    """Canonical durable owned engineering payload inside a spec pack."""

    schema_version: Literal["epf.spec_pack.v1"] = SPEC_PACK_SCHEMA_VERSION
    created_at: datetime = Field(default_factory=utc_now)
    mpn_filter: list[str] = Field(default_factory=list)
    claims: list[SpecClaim] = Field(default_factory=list)
    pinmaps: list[PinMap] = Field(default_factory=list)
    openness_overrides: list[OpennessOverride] = Field(default_factory=list)
    design_collateral: list[DesignCollateral] = Field(default_factory=list)
    behavioral_curves: list[dict[str, Any]] = Field(default_factory=list)


class SpecPackManifest(EpfModel):
    """Manifest describing a portable spec pack and SHA-256 checksums."""

    schema_version: Literal["epf.spec_pack.v1"] = SPEC_PACK_SCHEMA_VERSION
    created_at: datetime = Field(default_factory=utc_now)
    files: dict[str, str] = Field(default_factory=dict)
    payload_sha256: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)


class SpecPackExportReport(EpfModel):
    """Result summary returned by ``export_spec_pack``."""

    out_path: str
    format: str
    schema_version: str = SPEC_PACK_SCHEMA_VERSION
    sha256: str
    counts: dict[str, int]
    skipped_distributor_claims: int = 0
    skipped_distributor_curves: int = 0


class SpecPackVerifyReport(EpfModel):
    """Result summary returned by ``verify_spec_pack``."""

    ok: bool
    pack_path: str
    format: str
    schema_version: str
    sha256: str
    counts: dict[str, int]
    warnings: list[str] = Field(default_factory=list)


class SpecPackImportReport(EpfModel):
    """Result summary returned by ``import_spec_pack``."""

    pack_path: str
    format: str
    schema_version: str
    dry_run: bool
    sha256: str
    counts: dict[str, int]
    imported: dict[str, int]
    skipped: dict[str, int]
    warnings: list[str] = Field(default_factory=list)


def _canonical_json_bytes(obj: Any) -> bytes:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _counts_for_payload(payload: SpecPackPayload) -> dict[str, int]:
    return {
        "claims": len(payload.claims),
        "pinmaps": len(payload.pinmaps),
        "openness_overrides": len(payload.openness_overrides),
        "design_collateral": len(payload.design_collateral),
        "behavioral_curves": len(payload.behavioral_curves),
    }


def assert_pack_tos_and_nda_safe(data: Any, *, path: str = "$") -> None:
    """Recursively reject commercial ToS keys, distributor_api tiers, project scope, and paths."""
    seen: set[int] = set()
    stack: list[tuple[Any, str]] = [(data, path)]

    while stack:
        node, cur_path = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise NdaPackExportError(f"Private/local filesystem path rejected at {cur_path}.")
            continue
        if isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for key, value in node.items():
                key_str = str(key)
                key_low = key_str.strip().lower()
                child_path = f"{cur_path}.{key_str}"

                if (
                    key_str in FORBIDDEN_COMMERCIAL_KEYS
                    or key_low in _FORBIDDEN_COMMERCIAL_KEYS_LOWER
                ):
                    raise ToSViolationError(
                        f"Forbidden commercial ToS key {key_str!r} rejected at {child_path}."
                    )
                if (
                    key_low == "source_tier"
                    and isinstance(value, str)
                    and value.strip().lower() == SourceTier.DISTRIBUTOR_API.value
                ):
                    raise ToSViolationError(
                        f"Forbidden source_tier='distributor_api' rejected at {child_path}."
                    )
                if (
                    key_low == "scope"
                    and isinstance(value, str)
                    and value.strip().lower() == Scope.PROJECT.value
                ):
                    raise NdaPackExportError(f"Project/NDA-scoped record rejected at {child_path}.")
                if key_low == "is_custom_nda" and bool(value):
                    raise NdaPackExportError(
                        f"Custom NDA record (is_custom_nda=true) rejected at {child_path}."
                    )
                if contains_private_path(key_str):
                    raise NdaPackExportError(
                        f"Private/local filesystem path rejected in key at {child_path}."
                    )
                stack.append((value, child_path))
            continue
        if isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for idx, item in enumerate(node):
                stack.append((item, f"{cur_path}[{idx}]"))


def _resolve_pack_format(out_path: Path, pack_format: str | None) -> str:
    if pack_format is not None:
        norm = pack_format.strip().lower()
        if norm in ("json", "tar.gz", "tgz"):
            return "tar.gz" if norm == "tgz" else norm
        raise SpecPackError(
            f"Unsupported pack format {pack_format!r}; expected 'json' or 'tar.gz'."
        )
    name_low = out_path.name.lower()
    if name_low.endswith(".tar.gz") or name_low.endswith(".tgz"):
        return "tar.gz"
    return "json"


def _atomic_write_bytes(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-pack-")
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _resolve_allowed_keys(
    global_db: Database,
    mpn_filters: Sequence[str] | None,
    *,
    project_db: Database | None,
) -> tuple[set[str] | None, list[str]]:
    """Resolve MPN filters to canonical ``base_electrical_key`` set; reject NDA targets."""
    if not mpn_filters:
        return None, []

    cleaned = [m.strip() for m in mpn_filters if m.strip()]
    if not cleaned:
        return None, []

    allowed_keys: set[str] = set()
    for target in cleaned:
        norm = normalize_mpn(target)
        # Refuse if target matches a project/NDA part in either DB.
        for candidate_db in (project_db, global_db):
            if candidate_db is None or not _table_exists(candidate_db, "parts"):
                continue
            rows = candidate_db.connection.execute(
                """
                SELECT base_electrical_key, scope, is_custom_nda
                FROM parts
                WHERE base_electrical_key = ? OR mpn_norm = ? OR UPPER(mpn_display) = UPPER(?)
                """,
                (target, norm, target),
            ).fetchall()
            for row in rows:
                if str(row["scope"]).strip().lower() == Scope.PROJECT.value or bool(
                    row["is_custom_nda"]
                ):
                    raise NdaPackExportError(
                        f"Refusing to export project/NDA-scoped part {target!r}."
                    )
                if candidate_db is global_db:
                    allowed_keys.add(str(row["base_electrical_key"]))
        allowed_keys.add(target)

    return allowed_keys, sorted(dict.fromkeys(cleaned))


def _load_curves_rows(
    db: Database,
    allowed_keys: set[str] | None,
) -> tuple[list[dict[str, Any]], int]:
    if not _table_exists(db, "behavioral_curves"):
        return [], 0
    rows = db.connection.execute(
        "SELECT * FROM behavioral_curves "
        "ORDER BY base_electrical_key, package_code, curve_type, curve_id"
    ).fetchall()
    curves: list[dict[str, Any]] = []
    skipped_dist = 0
    for row in rows:
        base_key = str(row["base_electrical_key"])
        if allowed_keys is not None and base_key not in allowed_keys:
            continue
        if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
            raise NdaPackExportError(
                f"Refusing to export project/NDA-scoped behavioral curve {row['curve_id']!r}."
            )
        if str(row["source_tier"]).strip().lower() == SourceTier.DISTRIBUTOR_API.value:
            skipped_dist += 1
            continue
        curves.append(
            {
                "curve_id": str(row["curve_id"]),
                "scope": str(row["scope"]),
                "base_electrical_key": base_key,
                "package_code": str(row["package_code"] or ""),
                "curve_type": str(row["curve_type"]),
                "x_key": str(row["x_key"]),
                "x_unit": str(row["x_unit"] or ""),
                "y_key": str(row["y_key"]),
                "y_unit": str(row["y_unit"] or ""),
                "conditions_json": orjson.loads(row["conditions_json"]),
                "points_json": orjson.loads(row["points_json"]),
                "source_tier": str(row["source_tier"]),
                "source_vendor": row["source_vendor"],
                "source_blob_sha256": row["source_blob_sha256"],
                "metadata_json": orjson.loads(row["metadata_json"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
            }
        )
    return curves, skipped_dist


def export_spec_pack(
    global_db: Database,
    out_path: Path,
    *,
    pack_format: str | None = None,
    mpn_filters: Sequence[str] | None = None,
    openness_db_path: Path | None = None,
    project_db: Database | None = None,
) -> SpecPackExportReport:
    """Export durable, non-NDA, non-commercial owned engineering data to a spec pack."""
    fmt = _resolve_pack_format(out_path, pack_format)
    allowed_keys, normalized_filters = _resolve_allowed_keys(
        global_db, mpn_filters, project_db=project_db
    )

    # 1. SpecClaims (durable tiers only; block project scope).
    claims: list[SpecClaim] = []
    skipped_distributor_claims = 0
    if _table_exists(global_db, "spec_claims"):
        rows = global_db.connection.execute(
            "SELECT * FROM spec_claims WHERE superseded_by IS NULL "
            "ORDER BY subject_key, attr_key, claim_id"
        ).fetchall()
        for row in rows:
            subj = str(row["subject_key"])
            if allowed_keys is not None and subj not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped SpecClaim {row['claim_id']!r}."
                )
            claim = global_db._row_to_claim(row)
            if claim.source_tier == SourceTier.DISTRIBUTOR_API:
                skipped_distributor_claims += 1
                continue
            claims.append(claim)

    # 2. PinMaps + PowerSequencing.
    pinmaps: list[PinMap] = []
    if _table_exists(global_db, "pinmaps"):
        pm_rows = global_db.connection.execute(
            "SELECT * FROM pinmaps ORDER BY base_electrical_key, package_code"
        ).fetchall()
        from epf.silicon_truth.pinmap_store import _hydrate_pinmap

        for row in pm_rows:
            bkey = str(row["base_electrical_key"])
            if allowed_keys is not None and bkey not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped PinMap {row['pinmap_id']!r}."
                )
            pinmaps.append(_hydrate_pinmap(global_db.connection, row))

    # 3. DesignCollateral.
    collateral_items: list[DesignCollateral] = []
    if _table_exists(global_db, "design_collateral"):
        from epf.silicon_truth.collateral import _row_to_collateral

        c_rows = global_db.connection.execute(
            "SELECT * FROM design_collateral "
            "ORDER BY base_electrical_key, collateral_type, collateral_id"
        ).fetchall()
        for row in c_rows:
            bkey = str(row["base_electrical_key"])
            if allowed_keys is not None and bkey not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped collateral {row['collateral_id']!r}."
                )
            collateral_items.append(_row_to_collateral(row))

    # 4. BehavioralCurves (optional Migration v4 table).
    curves, skipped_distributor_curves = _load_curves_rows(global_db, allowed_keys)

    # 5. OpennessOverrides (optional if openness_db_path passed and exists).
    overrides: list[OpennessOverride] = []
    if openness_db_path is not None and openness_db_path.is_file():
        with OpennessStore(openness_db_path, read_only=True) as ostore:
            all_overrides = ostore.list_overrides()
            if allowed_keys is not None:
                allowed_low = {k.lower() for k in allowed_keys}
                allowed_norm = {normalize_mpn(k).lower() for k in allowed_keys}
                overrides = [
                    ov
                    for ov in all_overrides
                    if ov.identifier.lower() in allowed_low
                    or normalize_mpn(ov.identifier).lower() in allowed_norm
                ]
            else:
                overrides = all_overrides

    now = utc_now()
    payload = SpecPackPayload(
        schema_version=SPEC_PACK_SCHEMA_VERSION,
        created_at=now,
        mpn_filter=normalized_filters,
        claims=claims,
        pinmaps=pinmaps,
        openness_overrides=overrides,
        design_collateral=collateral_items,
        behavioral_curves=curves,
    )
    payload_dict = payload.model_dump(mode="json")
    assert_pack_tos_and_nda_safe(payload_dict)

    payload_bytes = _canonical_json_bytes(payload_dict)
    payload_sha = _sha256_hex(payload_bytes)
    counts = _counts_for_payload(payload)

    if fmt == "json":
        manifest = SpecPackManifest(
            schema_version=SPEC_PACK_SCHEMA_VERSION,
            created_at=now,
            payload_sha256=payload_sha,
            counts=counts,
        )
        wrapper = {
            "manifest": manifest.model_dump(mode="json"),
            "payload": payload_dict,
        }
        out_bytes = _canonical_json_bytes(wrapper)
    else:
        manifest = SpecPackManifest(
            schema_version=SPEC_PACK_SCHEMA_VERSION,
            created_at=now,
            files={"pack.json": payload_sha},
            payload_sha256=payload_sha,
            counts=counts,
        )
        manifest_bytes = _canonical_json_bytes(manifest.model_dump(mode="json"))
        buf = io.BytesIO()
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tf,
        ):
            for arc_name, data_bytes in (
                ("manifest.json", manifest_bytes),
                ("pack.json", payload_bytes),
            ):
                info = tarfile.TarInfo(name=arc_name)
                info.size = len(data_bytes)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info, io.BytesIO(data_bytes))
        out_bytes = buf.getvalue()

    _atomic_write_bytes(out_path, out_bytes)
    return SpecPackExportReport(
        out_path=str(out_path),
        format=fmt,
        schema_version=SPEC_PACK_SCHEMA_VERSION,
        sha256=_sha256_hex(out_bytes),
        counts=counts,
        skipped_distributor_claims=skipped_distributor_claims,
        skipped_distributor_curves=skipped_distributor_curves,
    )


def _validate_tar_member(member: tarfile.TarInfo) -> str:
    if member.issym() or member.islnk():
        raise PackIntegrityError(f"Tar archive contains forbidden link member: {member.name!r}")
    if not member.isfile():
        raise PackIntegrityError(
            f"Tar archive contains forbidden non-regular member: {member.name!r}"
        )
    raw_name = member.name
    if not raw_name or "\\" in raw_name or raw_name.startswith("/"):
        raise PackIntegrityError(f"Tar archive contains unsafe member path: {raw_name!r}")
    posix = PurePosixPath(raw_name)
    if posix.is_absolute() or ".." in posix.parts:
        raise PackIntegrityError(f"Tar archive contains path traversal member: {raw_name!r}")
    if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
        raise PackIntegrityError(
            f"Tar archive member {raw_name!r} exceeds allowed size ({member.size} bytes)."
        )
    return posix.as_posix()


def _read_and_verify_pack(
    pack_path: Path,
) -> tuple[str, str, SpecPackManifest, SpecPackPayload]:
    if not pack_path.is_file():
        raise PackIntegrityError(f"Spec pack file does not exist: {pack_path}")

    raw_file = pack_path.read_bytes()
    file_sha = _sha256_hex(raw_file)
    is_gzip = len(raw_file) >= 2 and raw_file[:2] == b"\x1f\x8b"
    is_tar_ext = pack_path.name.lower().endswith((".tar.gz", ".tgz"))

    if is_gzip or is_tar_ext:
        fmt = "tar.gz"
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_file), mode="r:gz") as tf:
                members_data: dict[str, bytes] = {}
                for member in tf.getmembers():
                    clean_name = _validate_tar_member(member)
                    if clean_name in members_data:
                        raise PackIntegrityError(
                            f"Tar archive contains duplicate member: {clean_name!r}"
                        )
                    if clean_name not in ("manifest.json", "pack.json"):
                        raise PackIntegrityError(
                            f"Tar archive contains unexpected member: {clean_name!r}"
                        )
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise PackIntegrityError(f"Unable to read tar member {clean_name!r}")
                    data = extracted.read(_MAX_MEMBER_BYTES + 1)
                    if len(data) > _MAX_MEMBER_BYTES:
                        raise PackIntegrityError(
                            f"Tar archive member {clean_name!r} exceeded size limit."
                        )
                    members_data[clean_name] = data
        except PackIntegrityError:
            raise
        except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError) as exc:
            raise PackIntegrityError(f"Invalid .tar.gz spec pack: {exc}") from exc

        if "manifest.json" not in members_data or "pack.json" not in members_data:
            raise PackIntegrityError(
                "Tar archive must contain both 'manifest.json' and 'pack.json'."
            )

        try:
            manifest_raw = orjson.loads(members_data["manifest.json"])
            manifest = SpecPackManifest.model_validate(manifest_raw)
        except (orjson.JSONDecodeError, ValidationError) as exc:
            raise PackIntegrityError(f"Invalid manifest.json in spec pack: {exc}") from exc

        expected_sha = manifest.files.get("pack.json")
        if not expected_sha:
            raise PackIntegrityError("manifest.json is missing checksum for 'pack.json'.")
        actual_sha = _sha256_hex(members_data["pack.json"])
        if not hmac.compare_digest(actual_sha.lower(), expected_sha.strip().lower()):
            raise PackIntegrityError(
                f"Checksum mismatch for pack.json: expected {expected_sha}, got {actual_sha}."
            )

        try:
            payload_raw = orjson.loads(members_data["pack.json"])
        except orjson.JSONDecodeError as exc:
            raise PackIntegrityError(f"Malformed pack.json: {exc}") from exc
    else:
        fmt = "json"
        try:
            wrapper = orjson.loads(raw_file)
        except orjson.JSONDecodeError as exc:
            raise PackIntegrityError(f"Malformed JSON spec pack: {exc}") from exc
        if not isinstance(wrapper, dict):
            raise PackIntegrityError("JSON spec pack must be an object with manifest and payload.")
        if "manifest" not in wrapper or "payload" not in wrapper:
            # Run ToS/NDA check first so raw forbidden commercial payloads surface clear errors.
            assert_pack_tos_and_nda_safe(wrapper)
            raise PackIntegrityError("JSON spec pack must contain 'manifest' and 'payload' keys.")

        try:
            manifest = SpecPackManifest.model_validate(wrapper["manifest"])
        except ValidationError as exc:
            raise PackIntegrityError(f"Invalid manifest in JSON spec pack: {exc}") from exc

        payload_raw = wrapper["payload"]
        expected_sha = manifest.payload_sha256 or manifest.files.get("pack.json")
        if not expected_sha:
            raise PackIntegrityError("JSON spec pack manifest is missing 'payload_sha256'.")
        actual_sha = _sha256_hex(_canonical_json_bytes(payload_raw))
        if not hmac.compare_digest(actual_sha.lower(), expected_sha.strip().lower()):
            raise PackIntegrityError(
                f"Checksum mismatch for JSON payload: expected {expected_sha}, got {actual_sha}."
            )

    if manifest.schema_version != SPEC_PACK_SCHEMA_VERSION:
        raise PackIntegrityError(
            f"Unsupported spec pack schema_version {manifest.schema_version!r}; "
            f"expected {SPEC_PACK_SCHEMA_VERSION!r}."
        )

    assert_pack_tos_and_nda_safe(payload_raw)
    try:
        payload = SpecPackPayload.model_validate(payload_raw)
    except ValidationError as exc:
        raise PackIntegrityError(f"Invalid spec pack payload schema: {exc}") from exc

    return fmt, file_sha, manifest, payload


def verify_spec_pack(pack_path: Path) -> SpecPackVerifyReport:
    """Verify checksums, archive safety, schema, ToS, and NDA guards on a spec pack."""
    fmt, file_sha, manifest, payload = _read_and_verify_pack(pack_path)
    actual_counts = _counts_for_payload(payload)
    warnings: list[str] = []
    if manifest.counts and manifest.counts != actual_counts:
        raise PackIntegrityError(
            f"Manifest counts {manifest.counts} do not match payload counts {actual_counts}."
        )
    return SpecPackVerifyReport(
        ok=True,
        pack_path=str(pack_path),
        format=fmt,
        schema_version=payload.schema_version,
        sha256=file_sha,
        counts=actual_counts,
        warnings=warnings,
    )


def _upsert_curve_row(db: Database, raw: dict[str, Any]) -> bool:
    """Insert or update a ``behavioral_curves`` row if the table exists."""
    if not _table_exists(db, "behavioral_curves"):
        return False
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        db.connection.execute(
            """
            INSERT INTO behavioral_curves (
                curve_id, scope, base_electrical_key, package_code, curve_type,
                x_key, x_unit, y_key, y_unit, conditions_json, points_json,
                source_tier, source_vendor, source_blob_sha256, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(curve_id) DO UPDATE SET
                scope = excluded.scope,
                base_electrical_key = excluded.base_electrical_key,
                package_code = excluded.package_code,
                curve_type = excluded.curve_type,
                x_key = excluded.x_key,
                x_unit = excluded.x_unit,
                y_key = excluded.y_key,
                y_unit = excluded.y_unit,
                conditions_json = excluded.conditions_json,
                points_json = excluded.points_json,
                source_tier = excluded.source_tier,
                source_vendor = excluded.source_vendor,
                source_blob_sha256 = excluded.source_blob_sha256,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            """,
            (
                str(raw["curve_id"]),
                str(raw.get("scope", Scope.GLOBAL.value)),
                str(raw["base_electrical_key"]),
                str(raw.get("package_code", "")),
                str(raw["curve_type"]),
                str(raw["x_key"]),
                str(raw.get("x_unit", "")),
                str(raw["y_key"]),
                str(raw.get("y_unit", "")),
                _canonical_json_bytes(raw.get("conditions_json", {})).decode("utf-8"),
                _canonical_json_bytes(raw.get("points_json", [])).decode("utf-8"),
                str(raw["source_tier"]),
                raw.get("source_vendor"),
                raw.get("source_blob_sha256"),
                _canonical_json_bytes(raw.get("metadata_json", {})).decode("utf-8"),
                str(raw.get("created_at") or utc_now().isoformat()),
                str(raw.get("updated_at") or utc_now().isoformat()),
            ),
        )
    except BaseException:
        if db.connection.in_transaction:
            db.connection.execute("ROLLBACK")
        raise
    else:
        db.connection.execute("COMMIT")
    return True


def import_spec_pack(
    pack_path: Path,
    global_db: Database,
    *,
    openness_db_path: Path | None = None,
    dry_run: bool = False,
) -> SpecPackImportReport:
    """Strictly verify and import a spec pack into ``global_db`` (and optional openness DB)."""
    fmt, file_sha, manifest, payload = _read_and_verify_pack(pack_path)
    counts = _counts_for_payload(payload)
    if manifest.counts and manifest.counts != counts:
        raise PackIntegrityError(
            f"Manifest counts {manifest.counts} do not match payload counts {counts}."
        )

    imported = {k: 0 for k in counts}
    skipped = {k: 0 for k in counts}
    warnings: list[str] = []

    if dry_run:
        return SpecPackImportReport(
            pack_path=str(pack_path),
            format=fmt,
            schema_version=payload.schema_version,
            dry_run=True,
            sha256=file_sha,
            counts=counts,
            imported=imported,
            skipped=skipped,
            warnings=warnings,
        )

    for claim in payload.claims:
        if global_db.get_claim(claim.claim_id) is not None:
            skipped["claims"] += 1
            continue
        global_db.insert_claim(claim)
        imported["claims"] += 1

    for pinmap in payload.pinmaps:
        upsert_pinmap(global_db, pinmap)
        imported["pinmaps"] += 1

    if payload.design_collateral:
        if _table_exists(global_db, "design_collateral"):
            for item in payload.design_collateral:
                add_collateral(global_db, item)
                imported["design_collateral"] += 1
        else:
            skipped["design_collateral"] += len(payload.design_collateral)
            warnings.append("Target database has no design_collateral table; migrate to schema v4.")

    if payload.behavioral_curves:
        if _table_exists(global_db, "behavioral_curves"):
            for raw_curve in payload.behavioral_curves:
                try:
                    if _upsert_curve_row(global_db, raw_curve):
                        imported["behavioral_curves"] += 1
                except (KeyError, sqlite3.DatabaseError) as exc:
                    raise PackIntegrityError(
                        f"Invalid behavioral_curve row in spec pack: {exc}"
                    ) from exc
        else:
            skipped["behavioral_curves"] += len(payload.behavioral_curves)
            warnings.append("Target database has no behavioral_curves table; migrate to schema v4.")

    if payload.openness_overrides:
        if openness_db_path is not None:
            with OpennessStore(openness_db_path) as ostore:
                for ov in payload.openness_overrides:
                    ostore.put_override(ov)
                    imported["openness_overrides"] += 1
        else:
            skipped["openness_overrides"] += len(payload.openness_overrides)
            warnings.append("No openness_db_path provided; skipped importing openness_overrides.")

    return SpecPackImportReport(
        pack_path=str(pack_path),
        format=fmt,
        schema_version=payload.schema_version,
        dry_run=False,
        sha256=file_sha,
        counts=counts,
        imported=imported,
        skipped=skipped,
        warnings=warnings,
    )


__all__ = [
    "FORBIDDEN_COMMERCIAL_KEYS",
    "SPEC_PACK_SCHEMA_VERSION",
    "NdaPackExportError",
    "PackIntegrityError",
    "SpecPackError",
    "SpecPackExportReport",
    "SpecPackImportReport",
    "SpecPackManifest",
    "SpecPackPayload",
    "SpecPackVerifyReport",
    "ToSViolationError",
    "assert_pack_tos_and_nda_safe",
    "export_spec_pack",
    "import_spec_pack",
    "verify_spec_pack",
]
