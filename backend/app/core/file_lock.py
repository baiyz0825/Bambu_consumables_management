"""跨进程排他文件锁（T7-5）。

背景：切片全局互斥、FTPS 同打印机串行、Studio 预设写回等锁原先都是
``threading.Lock``，仅在单进程内生效；uvicorn 多 worker 或多实例部署时
会失效。本模块用 ``fcntl.flock`` 提供跨进程排他锁，并叠加进程内
``threading.Lock``，同时解决同进程多线程互斥（不依赖平台对同进程多 fd
的 flock 行为差异）。

约定：

- 锁文件目录：``APP_LOCK_DIR``（默认 ``./data/locks``），按需创建；
- 名称 → 文件名：清洗非法字符 + ``sha256`` 截断后缀，避免路径穿越与碰撞；
- ``acquire(blocking=False)`` 立即返回 ``bool``；``blocking=True`` 时可给
  ``timeout``（超时返回 ``False``，不抛异常）；``release`` 幂等；
- 支持上下文管理器（阻塞获取）。

只依赖 macOS / Linux 提供的 ``fcntl``（本项目部署环境均为 POSIX）。
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import re
import threading
import time
from pathlib import Path

__all__ = [
    "APP_LOCK_DIR_ENV",
    "DEFAULT_LOCK_DIR",
    "CrossProcessLock",
    "lock_dir",
    "lock_file_name",
    "lock_path",
]

#: 锁目录环境变量
APP_LOCK_DIR_ENV = "APP_LOCK_DIR"
#: 默认锁目录（相对工作目录，与 data/ 其它产物同级）
DEFAULT_LOCK_DIR = Path("./data/locks")
#: 带超时等待时的轮询间隔（秒）
POLL_INTERVAL_S = 0.02


def lock_dir() -> Path:
    """锁目录：``APP_LOCK_DIR`` → 默认 ``./data/locks``（每次调用解析 env）。"""
    explicit = os.environ.get(APP_LOCK_DIR_ENV, "").strip()
    return Path(explicit).expanduser() if explicit else DEFAULT_LOCK_DIR


def lock_file_name(name: str) -> str:
    """锁名 → 安全文件名：保留可读前缀，附加 12 位 hash 防碰撞 / 穿越。"""
    raw = str(name or "lock").strip()
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._")[:80] or "lock"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{safe}_{digest}.lock"


def lock_path(name: str) -> Path:
    """锁名 → 锁文件绝对/相对路径（基于当前 env 解析）。"""
    return lock_dir() / lock_file_name(name)


class CrossProcessLock:
    """进程内线程锁 + 跨进程 ``flock`` 的组合排他锁。

    ``name`` 模式在每次 ``acquire`` 解析锁文件路径（测试通过环境变量切目录
    时无需重建锁对象）；也可以传固定 ``path``（测试直接指定临时文件）。
    """

    def __init__(self, name: str, *, path: Path | str | None = None) -> None:
        self.name = str(name)
        self._fixed_path = Path(path) if path is not None else None
        self._thread_lock = threading.Lock()
        self._thread_held = False
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        """当前解析到的锁文件路径。"""
        return self._fixed_path if self._fixed_path is not None else lock_path(self.name)

    @property
    def held(self) -> bool:
        """当前对象是否持有锁（进程内视角）。"""
        return self._fd is not None

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """获取锁；返回是否成功。

        - ``blocking=False``：立即尝试，占用时返回 ``False``；
        - ``blocking=True`` & ``timeout=None``：阻塞直到拿到；
        - ``blocking=True`` & ``timeout``：最多等待 ``timeout`` 秒，超时返回 ``False``。
        """
        deadline: float | None = None
        if blocking and timeout is not None:
            deadline = time.monotonic() + max(0.0, float(timeout))
            remaining = max(0.0, deadline - time.monotonic())
            if not self._thread_lock.acquire(timeout=remaining):
                return False
        elif not self._thread_lock.acquire(blocking=blocking):
            return False
        self._thread_held = True

        if not blocking:
            deadline = time.monotonic()
        try:
            acquired = self._acquire_flock(deadline=deadline)
        except BaseException:
            self._release_thread_lock()
            raise
        if not acquired:
            self._release_thread_lock()
        return acquired

    def _acquire_flock(self, *, deadline: float | None) -> bool:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if deadline is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        if time.monotonic() >= deadline:
                            os.close(fd)
                            return False
                        time.sleep(min(POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        """释放锁（幂等）：先解锁关闭 fd，再释放线程锁。"""
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._release_thread_lock()

    def _release_thread_lock(self) -> None:
        if self._thread_held:
            self._thread_held = False
            self._thread_lock.release()

    def __enter__(self) -> "CrossProcessLock":
        if not self.acquire(blocking=True):
            raise RuntimeError(f"无法获取跨进程锁：{self.path}")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
