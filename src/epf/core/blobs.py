"""Content-addressed SHA-256 blob store with atomic writes and integrity verification."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 65536


class BlobError(RuntimeError):
    """Raised on invalid digest, missing blob, or integrity mismatch."""


@dataclass(frozen=True, slots=True)
class BlobRecord:
    """Metadata returned when storing a blob."""

    sha256: str
    size_bytes: int
    path: Path
    rel_path: str
    existed: bool


def validate_sha256(digest: str) -> str:
    """Validate and lowercase a 64-character hex SHA-256 digest."""
    norm = digest.strip().lower()
    if not _SHA256_RE.match(norm):
        raise BlobError(f"Invalid SHA-256 digest: {digest!r}")
    return norm


def _atomic_write_temp(shard_dir: Path, temp_path: Path, target_path: Path) -> bool:
    """Atomically move ``temp_path`` to ``target_path``; return True if target already existed."""
    shard_dir.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        temp_path.unlink(missing_ok=True)
        return True
    os.replace(temp_path, target_path)
    return False


class BlobStore:
    """Content-addressed store rooted at ``<root>/sha256/<aa>/<sha256>``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _rel_path(self, sha256: str) -> str:
        digest = validate_sha256(sha256)
        return f"sha256/{digest[:2]}/{digest}"

    def get_path(self, sha256: str) -> Path:
        """Return filesystem path for a validated SHA-256 digest."""
        return self.root / self._rel_path(sha256)

    def exists(self, sha256: str) -> bool:
        """Return True if the blob file exists on disk."""
        return self.get_path(sha256).is_file()

    def put_bytes(self, data: bytes) -> BlobRecord:
        """Atomically store raw bytes and deduplicate by SHA-256 digest."""
        digest = hashlib.sha256(data).hexdigest()
        rel = self._rel_path(digest)
        target = self.root / rel
        if target.is_file():
            return BlobRecord(
                sha256=digest,
                size_bytes=target.stat().st_size,
                path=target,
                rel_path=rel,
                existed=True,
            )

        shard_dir = target.parent
        shard_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(dir=shard_dir, prefix=".tmp-")
        tmp_path = Path(raw_tmp)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            existed = _atomic_write_temp(shard_dir, tmp_path, target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return BlobRecord(
            sha256=digest,
            size_bytes=len(data),
            path=target,
            rel_path=rel,
            existed=existed,
        )

    def put_file(self, source: Path) -> BlobRecord:
        """Stream a file into the content-addressed store with atomic rename."""
        if not source.is_file():
            raise BlobError(f"Source file does not exist: {source}")

        hasher = hashlib.sha256()
        total = 0
        self.root.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        tmp_path = Path(raw_tmp)
        try:
            with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    dst.write(chunk)
                    total += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())

            digest = hasher.hexdigest()
            rel = self._rel_path(digest)
            target = self.root / rel
            existed = _atomic_write_temp(target.parent, tmp_path, target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return BlobRecord(
            sha256=digest,
            size_bytes=total,
            path=target,
            rel_path=rel,
            existed=existed,
        )

    def read_bytes(self, sha256: str) -> bytes:
        """Read blob bytes and verify SHA-256 integrity."""
        digest = validate_sha256(sha256)
        path = self.get_path(digest)
        if not path.is_file():
            raise BlobError(f"Blob not found: {digest}")
        data = path.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if actual != digest:
            raise BlobError(f"Blob integrity mismatch for {digest}: got {actual}")
        return data

    def verify_blob(self, sha256: str) -> bool:
        """Return True iff the blob exists and its recomputed SHA-256 matches."""
        try:
            digest = validate_sha256(sha256)
        except BlobError:
            return False
        path = self.get_path(digest)
        if not path.is_file():
            return False
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest() == digest
