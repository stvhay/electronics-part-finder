"""Unit tests for content-addressed SHA-256 BlobStore."""

from __future__ import annotations

from pathlib import Path

import pytest

from epf.core.blobs import BlobError, BlobStore


def test_blob_put_bytes_dedup_and_verify(tmp_blobs: BlobStore) -> None:
    payload = b"%PDF-1.7 sample datasheet bytes"
    r1 = tmp_blobs.put_bytes(payload)
    assert r1.existed is False
    assert r1.size_bytes == len(payload)
    assert r1.rel_path == f"sha256/{r1.sha256[:2]}/{r1.sha256}"
    assert tmp_blobs.exists(r1.sha256) is True
    assert tmp_blobs.verify_blob(r1.sha256) is True
    assert tmp_blobs.read_bytes(r1.sha256) == payload

    # Deduplication
    r2 = tmp_blobs.put_bytes(payload)
    assert r2.existed is True
    assert r2.sha256 == r1.sha256


def test_blob_put_file_and_corruption_detection(tmp_blobs: BlobStore, tmp_path: Path) -> None:
    src = tmp_path / "sample.bin"
    src.write_bytes(b"electronics-part-finder-blob-test")
    rec = tmp_blobs.put_file(src)
    assert rec.existed is False
    assert tmp_blobs.verify_blob(rec.sha256) is True

    # Corrupt file on disk and confirm detection.
    rec.path.write_bytes(b"CORRUPTED")
    assert tmp_blobs.verify_blob(rec.sha256) is False
    with pytest.raises(BlobError, match="integrity mismatch"):
        tmp_blobs.read_bytes(rec.sha256)


def test_blob_rejects_invalid_digest(tmp_blobs: BlobStore) -> None:
    with pytest.raises(BlobError, match="Invalid SHA-256"):
        tmp_blobs.get_path("../../etc/passwd")
    assert tmp_blobs.verify_blob("not-a-digest") is False
