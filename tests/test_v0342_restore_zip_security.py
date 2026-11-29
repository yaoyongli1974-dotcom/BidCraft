"""v0.34.2 Phase 2 (GAP-03): backup ZIP safe extraction / attack injection."""

from __future__ import annotations

import hashlib
import json
import stat
import zipfile
from pathlib import Path

import pytest

from bidcraft.services.restore_zip import (
    RestoreLimits,
    UnsafeBackupError,
    safe_extract_backup,
)

pytestmark = pytest.mark.usefixtures("db")


def _manifest(db: bytes, secret: bytes, *, data_files=None) -> dict:
    return {
        "version": "0.34.2",
        "created_at": "2026-11-29T00:00:00+00:00",
        "db_backend": "sqlite",
        "db_file": "bidcraft.db",
        "db_bytes": len(db),
        "db_sha256": hashlib.sha256(db).hexdigest(),
        "secret_key_sha256": hashlib.sha256(secret).hexdigest(),
        "includes_secret_key": True,
        "data_files": data_files or [],
    }


def _write_bundle(
    path: Path,
    *,
    db: bytes = b"sqlite-db-image",
    secret: bytes = b"secret-key",
    manifest: dict | None = None,
    extras: list[tuple[str, bytes]] | None = None,
    members: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
) -> Path:
    payload = manifest if manifest is not None else _manifest(db, secret)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("bidcraft.db", db)
        bundle.writestr("secret.key", secret)
        for name, content in extras or []:
            bundle.writestr(name, content)
        for info, content in members or []:
            bundle.writestr(info, content)
        bundle.writestr("manifest.json", json.dumps(payload))
    return path


def _extract(tmp_path: Path, archive: Path, dest_name="home", limits=None):
    dest = tmp_path / dest_name
    with pytest.raises(UnsafeBackupError):
        safe_extract_backup(archive, dest, limits or RestoreLimits())
    assert not dest.exists(), "安全失败后恢复目录必须清理"
    return dest


def test_safe_extract_of_valid_backup(tmp_path):
    archive = _write_bundle(tmp_path / "ok.zip")
    dest = tmp_path / "home"
    report = safe_extract_backup(archive, dest)
    assert report["members"] == 3
    assert report["digests"]["bidcraft.db"] == hashlib.sha256(b"sqlite-db-image").hexdigest()
    assert (dest / "bidcraft.db").read_bytes() == b"sqlite-db-image"
    assert (dest / "manifest.json").is_file()


@pytest.mark.parametrize(
    "name",
    [
        "../outside.txt",
        "../../etc/passwd",
        "/absolute/path",
        "/etc/passwd",
        "a/../../outside",
        "C:/Windows/system32",
        "C:\\Windows\\system32",
        "\\\\server\\share",
        "./relative",
        "a//b",
        "\x00evil",
    ],
)
def test_path_traversal_is_rejected_without_writing_outside(tmp_path, name):
    outside = tmp_path.parent / f"outside-{abs(hash(name))}.txt"
    outside.write_text("original", encoding="utf-8")
    archive = _write_bundle(
        tmp_path / "evil.zip",
        extras=[(name, b"pwned")],
    )
    _extract(tmp_path, archive)
    assert outside.read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "outside.txt").exists()
    outside.unlink()


def test_symlink_member_is_rejected(tmp_path):
    target = tmp_path / "victim.txt"
    target.write_text("unchanged", encoding="utf-8")
    info = zipfile.ZipInfo("link-to-victim")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive = _write_bundle(tmp_path / "link.zip", members=[(info, str(target).encode())])
    _extract(tmp_path, archive)
    assert target.read_text(encoding="utf-8") == "unchanged"
    assert not (tmp_path / "link-to-victim").exists()


@pytest.mark.parametrize(
    "file_type", [stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO, stat.S_IFSOCK]
)
def test_special_file_members_are_rejected(tmp_path, file_type):
    info = zipfile.ZipInfo("special")
    info.external_attr = (file_type | 0o644) << 16
    archive = _write_bundle(tmp_path / "special.zip", members=[(info, b"x")])
    _extract(tmp_path, archive)


def test_duplicate_member_is_rejected(tmp_path):
    path = tmp_path / "dup.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("bidcraft.db", b"db1")
        bundle.writestr("bidcraft.db", b"db2")
        bundle.writestr("secret.key", b"key")
        bundle.writestr("manifest.json", json.dumps(_manifest(b"db1", b"key")))
    _extract(tmp_path, path)


def test_file_directory_conflict_is_rejected(tmp_path):
    archive = _write_bundle(tmp_path / "conflict.zip", extras=[("a", b"file"), ("a/b", b"child")])
    _extract(tmp_path, archive)


def test_casefold_conflict_is_rejected(tmp_path):
    archive = _write_bundle(
        tmp_path / "case.zip", extras=[("Secret.KEY", b"a"), ("secret.key2", b"b")]
    )
    # 大小写冲突：manifest 声明的 secret.key 与 Secret.KEY 同时存在。
    dest = tmp_path / "home"
    with pytest.raises(UnsafeBackupError):
        safe_extract_backup(archive, dest)
    assert not dest.exists()

    path = tmp_path / "case2.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("bidcraft.db", b"db")
        bundle.writestr("Secret.key", b"a")
        bundle.writestr("secret.key", b"b")
        bundle.writestr("manifest.json", json.dumps(_manifest(b"db", b"b")))
    _extract(tmp_path, path, dest_name="home2")


def test_unicode_normalization_conflict_is_rejected(tmp_path):
    nfc = "é"
    nfd = "e\u0301"
    path = tmp_path / "unicode.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("bidcraft.db", b"db")
        bundle.writestr("secret.key", b"key")
        bundle.writestr(nfc, b"one")
        bundle.writestr(nfd, b"two")
        bundle.writestr("manifest.json", json.dumps(_manifest(b"db", b"key")))
    _extract(tmp_path, path)


def test_manifest_path_attack_is_rejected(tmp_path):
    db, secret = b"db", b"key"
    manifest = _manifest(
        db,
        secret,
        data_files=[{"path": "../outside.txt", "sha256": hashlib.sha256(b"x").hexdigest()}],
    )
    archive = _write_bundle(tmp_path / "manifest-attack.zip", manifest=manifest)
    _extract(tmp_path, archive)


def test_manifest_path_not_in_zip_is_rejected(tmp_path):
    db, secret = b"db", b"key"
    manifest = _manifest(
        db, secret, data_files=[{"path": "missing.txt", "sha256": "0" * 64}]
    )
    archive = _write_bundle(tmp_path / "manifest-missing.zip", manifest=manifest)
    _extract(tmp_path, archive)


@pytest.mark.parametrize("digest", ["abc", "0" * 63, "g" * 64, 12345])
def test_manifest_invalid_sha256_is_rejected(tmp_path, digest):
    db, secret = b"db", b"key"
    manifest = _manifest(
        db, secret, data_files=[{"path": "secret.key", "sha256": digest}]
    )
    archive = _write_bundle(tmp_path / "bad-sha.zip", manifest=manifest)
    _extract(tmp_path, archive)


def test_manifest_wrong_sha256_is_rejected(tmp_path):
    db, secret = b"db", b"key"
    manifest = _manifest(
        db, secret, data_files=[{"path": "secret.key", "sha256": "0" * 64}]
    )
    archive = _write_bundle(tmp_path / "wrong-sha.zip", manifest=manifest)
    _extract(tmp_path, archive)


def test_manifest_duplicate_path_is_rejected(tmp_path):
    db, secret = b"db", b"key"
    digest = hashlib.sha256(b"x").hexdigest()
    manifest = _manifest(
        db,
        secret,
        data_files=[
            {"path": "x.txt", "sha256": digest},
            {"path": "x.txt", "sha256": digest},
        ],
    )
    archive = _write_bundle(
        tmp_path / "dup-manifest.zip", manifest=manifest, extras=[("x.txt", b"x")]
    )
    _extract(tmp_path, archive)


def test_unauthorized_extra_file_is_rejected(tmp_path):
    archive = _write_bundle(tmp_path / "extra.zip", extras=[("surprise.txt", b"payload")])
    _extract(tmp_path, archive)


def test_manifest_db_file_missing_is_rejected(tmp_path):
    db, secret = b"db", b"key"
    manifest = _manifest(db, secret)
    manifest["db_file"] = "gone.db"
    archive = _write_bundle(tmp_path / "no-db.zip", manifest=manifest)
    _extract(tmp_path, archive)


@pytest.mark.parametrize(
    "limits,label",
    [
        (RestoreLimits(max_archive_bytes=4), "archive_size"),
        (RestoreLimits(max_members=1), "member_count"),
        (RestoreLimits(max_member_bytes=1), "member_size"),
        (RestoreLimits(max_total_uncompressed_bytes=8), "total_size"),
        (RestoreLimits(max_manifest_bytes=4), "manifest_size"),
        (RestoreLimits(max_path_length=3), "path_length"),
        (RestoreLimits(max_compression_ratio=2), "compression_ratio"),
    ],
)
def test_resource_limits_are_enforced(tmp_path, limits, label):
    db = b"0" * 4096  # 高压缩比
    secret = b"key"
    archive = _write_bundle(tmp_path / f"limit-{label}.zip", db=db, secret=secret)
    _extract(tmp_path, archive, dest_name=f"home-{label}", limits=limits)


def test_corrupt_zip_is_rejected(tmp_path):
    path = tmp_path / "corrupt.zip"
    path.write_bytes(b"PK\x03\x04 not really a zip" * 10)
    _extract(tmp_path, path)


def test_nonempty_destination_is_rejected(tmp_path):
    archive = _write_bundle(tmp_path / "ok.zip")
    dest = tmp_path / "home"
    dest.mkdir()
    (dest / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(UnsafeBackupError):
        safe_extract_backup(archive, dest)
    assert (dest / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_restore_drill_rejects_malicious_zip_without_touching_source_db(tmp_path):
    from bidcraft.services.restore_drill import DrillError, run_restore_drill

    archive = _write_bundle(
        tmp_path / "evil.zip", extras=[("../../escaped.txt", b"pwned")]
    )
    with pytest.raises(DrillError, match="ZIP"):
        run_restore_drill(archive, check_api=False)
    assert not (tmp_path.parent / "escaped.txt").exists()
    assert (tmp_path / "evil.zip").is_file()


def test_pg_dump_compat_shim_strips_unsupported_set(tmp_path):
    """pg_dump 17 的 PG17-only SET 行不得让 PG16 服务恢复失败。"""

    from bidcraft.services.restore_drill import _compat_dump_for_server

    dump = tmp_path / "dump.sql"
    dump.write_text("SET transaction_timeout = 0;\nSELECT 1;\n", encoding="utf-8")
    compat = _compat_dump_for_server(dump)
    assert compat != dump
    content = compat.read_text(encoding="utf-8")
    assert "SET transaction_timeout" not in content
    assert "SELECT 1;" in content
    assert dump.read_text(encoding="utf-8").startswith("SET transaction_timeout")


def test_pg_dump_compat_shim_noop_when_not_needed(tmp_path):
    from bidcraft.services.restore_drill import _compat_dump_for_server

    dump = tmp_path / "dump.sql"
    dump.write_text("SELECT 1;\n", encoding="utf-8")
    assert _compat_dump_for_server(dump) == dump
