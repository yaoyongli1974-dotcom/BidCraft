"""备份 ZIP 的安全解压（v0.34.2 Phase 2 / GAP-03）。

v0.34.1 的恢复演练直接调用 ``bundle.extractall()``，无法抵御 ZIP Slip、
绝对路径、符号链接、文件覆盖、重复路径、压缩炸弹与恶意 manifest。本模块在
**任何写入发生之前**完成成员路径、类型、数量、体积、压缩比、重复项、
manifest 引用与 SHA256 的全量校验，随后以 O_EXCL|O_NOFOLLOW 流式创建文件，
边写边核对字节数与摘要；任意异常都会清理目标目录，且不得继续数据库恢复。

Backup ZIP 格式保持不变（bidcraft.db/dump.sql + secret.key + 数据文件 +
manifest.json）。默认限额依据项目现有 ``settings.max_uncompressed_upload_bytes``
（512 MiB）与真实备份规模（数据库快照按 2 GiB 封顶）确定，见 RestoreLimits。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import unicodedata
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_CHUNK = 1024 * 1024  # 1 MiB 流式读写
_RESERVED_NAMES = {"manifest.json", "bidcraft.db", "dump.sql", "secret.key"}


class UnsafeBackupError(RuntimeError):
    """备份 ZIP 未通过安全校验；调用方必须终止恢复演练。"""


@dataclass(frozen=True)
class RestoreLimits:
    """显式资源上限，防止解压过程耗尽磁盘/内存/文件描述符。"""

    max_archive_bytes: int = 2 * 1024**3  # 2 GiB ZIP 文件本身
    max_members: int = 5_000  # 成员数量（真实备份通常 < 100）
    max_member_bytes: int = 512 * 1024**2  # 单文件 512 MiB（对齐上传上限）
    max_total_uncompressed_bytes: int = 2 * 1024**3  # 解压总量 2 GiB
    max_compression_ratio: int = 200  # 单成员解压/压缩比
    max_manifest_bytes: int = 5 * 1024**2  # manifest 5 MiB
    max_path_length: int = 512  # 成员路径总长度
    max_name_length: int = 255  # 单个路径段长度


DEFAULT_LIMITS = RestoreLimits()


def _safe_member_path(raw: str, limits: RestoreLimits) -> PurePosixPath:
    """返回规范化后的成员路径；任何可疑路径立即抛 UnsafeBackupError。"""

    if not isinstance(raw, str) or not raw:
        raise UnsafeBackupError("ZIP 成员路径为空")
    if "\x00" in raw:
        raise UnsafeBackupError("ZIP 成员路径包含 NUL")
    if "\\" in raw:
        raise UnsafeBackupError("ZIP 成员路径包含反斜杠（Windows 路径不受信任）")
    if len(raw) > limits.max_path_length:
        raise UnsafeBackupError("ZIP 成员路径过长")
    if raw.startswith("/"):
        raise UnsafeBackupError("ZIP 成员路径为 Unix 绝对路径")
    # Windows drive / UNC（即使分隔符被替换，也不接受 drive prefix）。
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith("//"):
        raise UnsafeBackupError("ZIP 成员路径为 Windows/UNC 绝对路径")
    parts = raw.split("/")
    for part in parts:
        if len(part) > limits.max_name_length:
            raise UnsafeBackupError("ZIP 成员文件名过长")
        if part in ("", ".", ".."):
            raise UnsafeBackupError(f"ZIP 成员路径包含非法段：{part!r}")
    path = PurePosixPath(*parts)
    # 规范化后再次校验：NFKC 不得改变段结构（避免 Unicode 冲突逃逸）。
    normalized = unicodedata.normalize("NFKC", str(path))
    if normalized != str(path):
        raise UnsafeBackupError("ZIP 成员路径的 Unicode 规范化不一致")
    return path


def _canonical(path: str | PurePosixPath) -> str:
    return unicodedata.normalize("NFKC", str(path)).casefold()


def _member_kind(info: zipfile.ZipInfo) -> str:
    """只信任 ZIP 的 Unix mode 判定文件类型；拒绝符号链接与特殊文件。"""

    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if file_type == stat.S_IFLNK:
        raise UnsafeBackupError(f"ZIP 成员为符号链接：{info.filename}")
    if file_type in (stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO, stat.S_IFSOCK):
        raise UnsafeBackupError(f"ZIP 成员为特殊文件：{info.filename}")
    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise UnsafeBackupError(f"ZIP 成员类型不受支持：{info.filename}")
    if file_type == stat.S_IFDIR or info.is_dir():
        return "dir"
    return "file"


def _validate_manifest_sha(value: object, field: str) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""  # 旧版备份允许空指纹；必要时由调用方决定拒绝
    if not _HEX64.match(text):
        raise UnsafeBackupError(f"manifest.{field} 不是合法 SHA256：{text[:32]}")
    return text


def _validate_manifest(manifest: object, members: dict[str, zipfile.ZipInfo],
                       limits: RestoreLimits) -> tuple[dict, dict[str, str]]:
    """重新验证 manifest 的每个路径与哈希；绝不信任 ZIP 成员校验结果。"""

    if not isinstance(manifest, dict):
        raise UnsafeBackupError("manifest.json 格式异常")
    if "db_file" not in manifest:
        raise UnsafeBackupError("manifest 缺少 db_file")
    db_file = str(manifest["db_file"] or "")
    _safe_member_path(db_file, limits)
    if db_file not in members or _member_kind(members[db_file]) != "file":
        raise UnsafeBackupError(f"manifest.db_file 指向的 ZIP 成员不存在：{db_file}")

    expected_hashes: dict[str, str] = {}
    for field, member in (("db_sha256", db_file), ("secret_key_sha256", "secret.key")):
        digest = _validate_manifest_sha(manifest.get(field, ""), field)
        if digest:
            expected_hashes[member] = digest
            if member not in members:
                raise UnsafeBackupError(f"manifest.{field} 声明的成员不存在：{member}")

    entries = manifest.get("data_files") or []
    if not isinstance(entries, list):
        raise UnsafeBackupError("manifest.data_files 格式异常")
    seen: set[str] = set()
    covered: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise UnsafeBackupError("manifest.data_files 条目格式异常")
        name = str(entry.get("path") or "")
        _safe_member_path(name, limits)
        key = _canonical(name)
        if key in seen:
            raise UnsafeBackupError(f"manifest.data_files 重复路径：{name}")
        seen.add(key)
        if name not in members or _member_kind(members[name]) != "file":
            raise UnsafeBackupError(f"manifest 引用 ZIP 外部文件：{name}")
        digest = _validate_manifest_sha(entry.get("sha256", ""), "data_files.sha256")
        if not digest:
            raise UnsafeBackupError(f"manifest.data_files 缺少 SHA256：{name}")
        expected_hashes[name] = digest
        if "bytes" in entry:
            try:
                declared = int(entry["bytes"])
            except (TypeError, ValueError):
                raise UnsafeBackupError(f"manifest.data_files.bytes 非法：{name}") from None
            if declared != members[name].file_size:
                raise UnsafeBackupError(f"manifest 声明大小与 ZIP 成员不一致：{name}")
        # 保留文件（如 secret.key）允许出现在 data_files 中：其 SHA256 同样被校验，
        # 只要引用的是真实成员即可；额外的未授权文件仍会被下方白名单检查拦截。
        covered.add(name)

    # 不允许额外文件绕过 manifest 校验（目录项除外）。
    for name, member in members.items():
        if _member_kind(member) == "dir":
            continue
        if name in _RESERVED_NAMES or name in covered:
            continue
        raise UnsafeBackupError(f"ZIP 中存在未授权文件：{name}")
    return manifest, expected_hashes


def _contained_path(root: Path, relative: PurePosixPath) -> Path:
    target = root.joinpath(*relative.parts)
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError:
        raise UnsafeBackupError(f"解压目标逃逸 Restore Home：{relative}") from None
    return target


def _iter_chunks(bundle: zipfile.ZipFile, member: str) -> Iterator[bytes]:
    with bundle.open(member) as stream:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                return
            yield chunk


def safe_extract_backup(
    archive: str | Path,
    destination: Path,
    limits: RestoreLimits = DEFAULT_LIMITS,
) -> dict:
    """安全解压备份 ZIP 到空目录，返回 {manifest, db_file, digests, members, bytes}。

    任何校验失败都清理 ``destination`` 并抛 :class:`UnsafeBackupError`；调用方
    不得在该异常后继续数据库恢复、迁移或 API smoke。
    """

    archive = Path(archive)
    destination = Path(destination)
    if not archive.is_file():
        raise UnsafeBackupError(f"备份文件不存在：{archive}")
    if archive.stat().st_size > limits.max_archive_bytes:
        raise UnsafeBackupError("ZIP 文件总大小超限")
    if destination.exists() and any(destination.iterdir()):
        raise UnsafeBackupError("恢复目标目录非空，拒绝覆盖已有文件")
    destination.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(archive) as bundle:
            infos = bundle.infolist()
            if len(infos) > limits.max_members:
                raise UnsafeBackupError("ZIP 成员数量超限")
            members: dict[str, zipfile.ZipInfo] = {}
            canonical: dict[str, str] = {}
            dirs: set[str] = set()
            files: set[str] = set()
            total = 0
            for info in infos:
                raw = info.filename
                path = _safe_member_path(raw, limits)
                kind = _member_kind(info)
                key = _canonical(path)
                if key in canonical:
                    raise UnsafeBackupError(f"ZIP 成员重复（含大小写/Unicode 冲突）：{raw}")
                canonical[key] = raw
                members[str(path)] = info
                if kind == "dir":
                    dirs.add(str(path))
                else:
                    files.add(str(path))
                size = int(info.file_size)
                if size < 0 or size > limits.max_member_bytes:
                    raise UnsafeBackupError(f"ZIP 成员解压大小超限：{raw}")
                total += size
                if total > limits.max_total_uncompressed_bytes:
                    raise UnsafeBackupError("ZIP 总解压容量超限")
                compressed = int(info.compress_size)
                if compressed > 0 and size // compressed > limits.max_compression_ratio:
                    raise UnsafeBackupError(f"ZIP 成员压缩比超限：{raw}")
                if str(path) == "manifest.json" and size > limits.max_manifest_bytes:
                    raise UnsafeBackupError("manifest.json 大小超限")

            # 文件/目录路径冲突：不允许同一路径既是文件又是目录，也不允许文件
            # 占用其他成员的上级目录（用于绕过目录创建检查）。
            for file_name in files:
                if file_name in dirs:
                    raise UnsafeBackupError(f"ZIP 文件与目录路径冲突：{file_name}")
                prefix = file_name + "/"
                if any(other.startswith(prefix) for other in files | dirs):
                    raise UnsafeBackupError(f"ZIP 文件被用作目录前缀：{file_name}")

            if "manifest.json" not in members:
                raise UnsafeBackupError("备份缺少 manifest.json")
            manifest_info = members["manifest.json"]
            if manifest_info.file_size > limits.max_manifest_bytes:
                raise UnsafeBackupError("manifest.json 大小超限")
            with bundle.open(manifest_info) as stream:
                raw_manifest = stream.read(limits.max_manifest_bytes + 1)
            if len(raw_manifest) > limits.max_manifest_bytes:
                raise UnsafeBackupError("manifest.json 大小超限")
            try:
                manifest = json.loads(raw_manifest.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise UnsafeBackupError("manifest.json 无法解析") from exc
            manifest, expected_hashes = _validate_manifest(manifest, members, limits)

            digests: dict[str, str] = {}
            written = 0
            for name, info in members.items():
                relative = _safe_member_path(name, limits)
                target = _contained_path(destination, relative)
                if _member_kind(info) == "dir":
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                # 逐级拒绝符号链接（含父目录），避免 TOCTOU 跟随链接写出 home。
                cursor = destination.resolve()
                for part in relative.parts[:-1]:
                    cursor = cursor / part
                    if cursor.is_symlink():
                        raise UnsafeBackupError(f"解压路径中存在符号链接：{cursor}")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, 0o600)
                digest = hashlib.sha256()
                count = 0
                try:
                    with os.fdopen(fd, "wb") as out:
                        for chunk in _iter_chunks(bundle, name):
                            count += len(chunk)
                            if count > info.file_size:
                                raise UnsafeBackupError(f"ZIP 成员实际写入超限：{name}")
                            written += len(chunk)
                            if written > limits.max_total_uncompressed_bytes:
                                raise UnsafeBackupError("解压总容量超限")
                            digest.update(chunk)
                            out.write(chunk)
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                if count != info.file_size:
                    raise UnsafeBackupError(f"ZIP 成员写入字节数不符：{name}")
                actual = digest.hexdigest()
                digests[name] = actual
                if name in expected_hashes and actual != expected_hashes[name]:
                    raise UnsafeBackupError(f"SHA256 不匹配：{name}")

            return {
                "manifest": manifest,
                "db_file": str(manifest["db_file"]),
                "digests": digests,
                "members": len(members),
                "bytes": written,
            }
    except UnsafeBackupError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        shutil.rmtree(destination, ignore_errors=True)
        raise UnsafeBackupError(f"解压失败：{type(exc).__name__}: {exc}") from exc
    except Exception:
        # 任何未预期异常也必须清理，且不得继续恢复流程。
        shutil.rmtree(destination, ignore_errors=True)
        raise
