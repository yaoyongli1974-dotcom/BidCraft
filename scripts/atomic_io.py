"""v0.34.6：发布证据的原子写入与并发互斥。

所有最终文件都先在**同一文件系统**的临时文件中写满并 fsync，随后用
``os.replace`` 原子提交，再对目录 fsync。提交顺序由调用方控制，保证任何
中断点都不会留下“部分 PASS”的最终状态。

``file_lock`` 用 flock 串行化同一 RC 目录上的 finalize 进程；即使平台不支持
flock，校验器仍是 fail-closed，不会因缺少锁而放行。
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def fsync_dir(directory: Path) -> None:
    """对目录做 fsync，使 os.replace 的目录项变更持久化。"""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage_bytes(target: Path, data: bytes) -> Path:
    """在 ``target`` 同目录写临时文件并 fsync，返回临时文件路径（尚未提交）。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            staged.unlink()
        except OSError:
            pass
        raise
    return staged


def stage_text(target: Path, text: str, *, encoding: str = "utf-8") -> Path:
    return stage_bytes(target, text.encode(encoding))


def commit(staged: Path, target: Path) -> None:
    """原子提交临时文件到最终路径，并 fsync 目标目录。"""

    os.replace(staged, target)
    fsync_dir(target.parent)


def discard(staged: Path) -> None:
    try:
        staged.unlink()
    except OSError:
        pass


def atomic_write_bytes(target: Path, data: bytes) -> None:
    staged = stage_bytes(target, data)
    try:
        commit(staged, target)
    except BaseException:
        discard(staged)
        raise


def atomic_write_text(target: Path, text: str, *, encoding: str = "utf-8") -> None:
    atomic_write_bytes(target, text.encode(encoding))


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """对同一 RC 目录的 finalize 进程互斥；返回时释放锁。"""

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        yield
    finally:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        handle.close()
