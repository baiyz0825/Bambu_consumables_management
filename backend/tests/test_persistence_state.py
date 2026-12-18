"""T7-5 进程内状态持久化与跨进程锁测试。

覆盖：

- ``CrossProcessLock``：非阻塞 / 超时失败不泄漏线程锁、锁名清洗、子进程互斥；
- 生产锁接入：``slicer.SLICER_LOCK``、``printer_file_lock``、Studio 预设写锁
  在真实子进程中保持互斥；
- 确认码重放集：写共享 SQLite 后跨进程可见、TTL 清理、仅存指纹、持久层
  不可用时 fail-closed；
- Studio app-write 基线：跨进程序列化、清空内存缓存后仍能检测外部改动、
  损坏状态文件容错与降级。
"""

from __future__ import annotations

import hashlib
import json
import os
import select
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core.file_lock import CrossProcessLock, lock_file_name, lock_path
from app.services import confirm_token as ct
from app.services import printer_files as pf
from app.services import slicer, studio_calibration, studio_sync

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{_BACKEND_DIR}{os.pathsep}{existing}" if existing else str(_BACKEND_DIR)
    )
    return env


def _run_child(code: str, *args: str, timeout: float = 10.0) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _spawn_child(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(),
    )


def _readline(proc: subprocess.Popen[str], timeout: float = 5.0) -> str:
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    assert ready, f"等待子进程输出超时（stderr={proc.stderr.read() if proc.stderr else ''}）"
    return proc.stdout.readline().strip()


def _finish_child(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _clear_app_write_memory_cache() -> None:
    with studio_sync._write_lock:
        studio_sync._app_known_mtime.clear()


# --------------------------------------------------------------------------- CrossProcessLock


class TestCrossProcessLock:
    def test_acquire_release_is_idempotent(self, tmp_path: Path) -> None:
        lock = CrossProcessLock("unit", path=tmp_path / "unit.lock")
        assert lock.held is False
        assert lock.acquire(blocking=False) is True
        assert lock.held is True
        assert lock.acquire(blocking=False) is False
        lock.release()
        lock.release()  # 幂等
        assert lock.held is False

    def test_timeout_failure_releases_thread_lock(self, tmp_path: Path) -> None:
        path = tmp_path / "shared.lock"
        holder = CrossProcessLock("shared", path=path)
        waiter = CrossProcessLock("shared", path=path)
        assert holder.acquire(blocking=False) is True
        try:
            started = time.monotonic()
            assert waiter.acquire(blocking=True, timeout=0.05) is False
            assert time.monotonic() - started >= 0.03
            assert waiter.held is False
        finally:
            holder.release()
        # 超时失败必须把已拿到的线程锁还回去，否则同一 waiter 永远拿不到锁
        assert waiter.acquire(blocking=False) is True
        waiter.release()

    def test_lock_name_sanitizes_paths_and_resolves_env(self, tmp_path: Path) -> None:
        name = lock_file_name("../../etc/passwd")
        assert name.endswith(".lock")
        assert "/" not in name
        assert ".." not in name
        assert lock_file_name("../../etc/passwd") != lock_file_name("etc_passwd")

        env_dir = tmp_path / "custom-locks"
        old = os.environ.get("APP_LOCK_DIR")
        os.environ["APP_LOCK_DIR"] = str(env_dir)
        try:
            assert lock_path("demo").parent == env_dir
        finally:
            if old is None:
                os.environ.pop("APP_LOCK_DIR", None)
            else:
                os.environ["APP_LOCK_DIR"] = old

    def test_cross_process_mutual_exclusion(self, tmp_path: Path) -> None:
        lock_name = "cross-process-test"
        holder_code = (
            "import sys\n"
            "from app.core.file_lock import CrossProcessLock\n"
            "lock = CrossProcessLock(sys.argv[1])\n"
            "assert lock.acquire(blocking=True, timeout=10)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.readline()\n"
            "lock.release()\n"
        )
        child = _spawn_child(holder_code, lock_name)
        try:
            assert _readline(child) == "locked"
            parent_lock = CrossProcessLock(lock_name)
            assert parent_lock.acquire(blocking=False) is False
            assert child.stdin is not None
            child.stdin.write("release\n")
            child.stdin.flush()
            assert parent_lock.acquire(blocking=True, timeout=5.0) is True
            parent_lock.release()
        finally:
            _finish_child(child)

    def test_slicer_global_lock_is_cross_process(self) -> None:
        holder_code = (
            "import sys\n"
            "from app.services.slicer import SLICER_LOCK\n"
            "assert SLICER_LOCK.acquire(blocking=True, timeout=10)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.readline()\n"
            "SLICER_LOCK.release()\n"
        )
        child = _spawn_child(holder_code)
        try:
            assert _readline(child) == "locked"
            assert slicer.SLICER_LOCK.acquire(blocking=False) is False
            assert child.stdin is not None
            child.stdin.write("release\n")
            child.stdin.flush()
            assert slicer.SLICER_LOCK.acquire(blocking=True, timeout=5.0) is True
            slicer.SLICER_LOCK.release()
        finally:
            _finish_child(child)

    def test_printer_file_lock_blocks_other_process(self) -> None:
        child_code = (
            "import sys\n"
            "from app.services.printer_files import printer_file_lock\n"
            "print('attempting', flush=True)\n"
            "with printer_file_lock('printer-cross'):\n"
            "    print('acquired', flush=True)\n"
        )
        child: subprocess.Popen[str] | None = None
        try:
            with pf.printer_file_lock("printer-cross"):
                child = _spawn_child(child_code)
                assert _readline(child) == "attempting"
                ready, _, _ = select.select([child.stdout], [], [], 0.5)
                assert ready == [], "子进程不应在锁被持有时进入临界区"
            assert _readline(child) == "acquired"
            out, err = child.communicate(timeout=5)
            assert child.returncode == 0, err
        finally:
            if child is not None:
                _finish_child(child)

    def test_studio_calibration_write_lock_is_cross_process(self, tmp_path: Path) -> None:
        preset = tmp_path / "BambuStudio" / "user" / "1001" / "filament" / "Demo.json"
        preset.parent.mkdir(parents=True)
        preset.write_text('{"name": "Demo"}\n', encoding="utf-8")

        child_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from app.services.studio_calibration import _write_lock_for\n"
            "print('attempting', flush=True)\n"
            "lock = _write_lock_for(Path(sys.argv[1]))\n"
            "assert lock.acquire(blocking=True, timeout=10)\n"
            "try:\n"
            "    print('acquired', flush=True)\n"
            "finally:\n"
            "    lock.release()\n"
        )
        lock = studio_calibration._write_lock_for(preset)
        assert lock.acquire(blocking=False) is True
        child = None
        try:
            child = _spawn_child(child_code, str(preset))
            assert _readline(child) == "attempting"
            ready, _, _ = select.select([child.stdout], [], [], 0.5)
            assert ready == [], "子进程不应在预设写锁被持有时进入临界区"
            lock.release()
            assert _readline(child) == "acquired"
            out, err = child.communicate(timeout=5)
            assert child.returncode == 0, err
        finally:
            lock.release()
            if child is not None:
                _finish_child(child)


# --------------------------------------------------------------------------- 确认码重放集


class TestConfirmTokenPersistence:
    def test_consumed_token_visible_in_other_process(self) -> None:
        token = ct.issue_confirm_token("p1", "delete_file", {"path": "cache/a.3mf"})
        ct.consume_token(token, ttl_s=60)
        check_code = (
            "import sys\n"
            "from app.services.confirm_token import token_is_used\n"
            "print('true' if token_is_used(sys.argv[1]) else 'false')\n"
        )
        assert _run_child(check_code, token) == "true"
        ct.reset_used_tokens()
        assert _run_child(check_code, token) == "false"

    def test_expired_records_are_purged(self) -> None:
        token = ct.issue_confirm_token("p1", "stop", {})
        ct.consume_token(token, ttl_s=10, now=1_000.0)
        assert ct.token_is_used(token, now=1_005.0) is True
        assert ct.token_is_used(token, now=1_011.0) is False
        with sqlite3.connect(str(ct.token_db_path())) as conn:
            count = conn.execute("SELECT COUNT(*) FROM used_confirm_tokens").fetchone()[0]
        assert count == 0

    def test_store_keeps_only_token_fingerprint(self) -> None:
        token = ct.issue_confirm_token("p1", "stop", {})
        ct.consume_token(token, ttl_s=60)
        with sqlite3.connect(str(ct.token_db_path())) as conn:
            rows = conn.execute(
                "SELECT fingerprint, expires_at FROM used_confirm_tokens"
            ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert token not in rows[0][0]

    def test_persistence_error_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        broken = tmp_path / "db_is_a_directory"
        broken.mkdir()
        monkeypatch.setenv("CONFIRM_TOKEN_DB", str(broken))
        with pytest.raises(ct.ConfirmTokenStoreError):
            ct.token_is_used("c1.1.deadbeef")
        with pytest.raises(ct.ConfirmTokenStoreError):
            ct.consume_token("c1.1.deadbeef")
        with pytest.raises(ct.ConfirmTokenStoreError):
            ct.reset_used_tokens()


# --------------------------------------------------------------------------- Studio 基线


class TestStudioAppWriteBaseline:
    def test_persisted_baseline_survives_memory_clear_and_detects_external_change(
        self, tmp_path: Path
    ) -> None:
        preset = tmp_path / "Demo.json"
        preset.write_text('{"name": "Demo"}\n', encoding="utf-8")
        recorded = studio_sync.record_app_write(preset)
        assert studio_sync.app_write_state_path().is_file()

        _clear_app_write_memory_cache()
        status = studio_sync.external_change_status(preset)
        assert status["last_app_known_mtime"] == pytest.approx(recorded)
        assert status["externally_modified"] is False

        future_ns = preset.stat().st_mtime_ns + 5_000_000_000
        os.utime(preset, ns=(future_ns, future_ns))
        status = studio_sync.external_change_status(preset)
        assert status["externally_modified"] is True
        assert status["last_app_known_mtime"] == pytest.approx(recorded)

    def test_baseline_is_visible_across_processes(self, tmp_path: Path) -> None:
        preset = tmp_path / "Cross.json"
        preset.write_text('{"name": "Cross"}\n', encoding="utf-8")
        recorded = studio_sync.record_app_write(preset)
        check_code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from app.services import studio_sync\n"
            "print(json.dumps(studio_sync.external_change_status(Path(sys.argv[1]))))\n"
        )
        first = json.loads(_run_child(check_code, str(preset)))
        assert first["last_app_known_mtime"] == pytest.approx(recorded)
        assert first["externally_modified"] is False

        future_ns = preset.stat().st_mtime_ns + 5_000_000_000
        os.utime(preset, ns=(future_ns, future_ns))
        second = json.loads(_run_child(check_code, str(preset)))
        assert second["externally_modified"] is True
        assert second["last_app_known_mtime"] == pytest.approx(recorded)

    def test_corrupt_state_file_is_ignored_and_rebuilt(self, tmp_path: Path) -> None:
        preset = tmp_path / "Corrupt.json"
        preset.write_text('{"name": "Corrupt"}\n', encoding="utf-8")
        state_path = studio_sync.app_write_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{broken", encoding="utf-8")

        _clear_app_write_memory_cache()
        status = studio_sync.external_change_status(preset)
        assert status["last_app_known_mtime"] is None
        assert status["externally_modified"] is False

        recorded = studio_sync.record_app_write(preset)
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert data[str(preset.resolve())] == pytest.approx(recorded)

    def test_persist_failure_falls_back_to_memory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        preset = tmp_path / "Fallback.json"
        preset.write_text('{"name": "Fallback"}\n', encoding="utf-8")

        def _fail_save(state: dict[str, float]) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(studio_sync, "_save_app_write_state", _fail_save)
        recorded = studio_sync.record_app_write(preset)
        status = studio_sync.external_change_status(preset)
        assert status["last_app_known_mtime"] == pytest.approx(recorded)
        assert status["externally_modified"] is False

    def test_reset_removes_persisted_state(self, tmp_path: Path) -> None:
        preset = tmp_path / "Reset.json"
        preset.write_text('{"name": "Reset"}\n', encoding="utf-8")
        studio_sync.record_app_write(preset)
        state_path = studio_sync.app_write_state_path()
        assert state_path.exists()
        studio_sync.reset_app_writes()
        assert not state_path.exists()
        assert studio_sync.external_change_status(preset)["last_app_known_mtime"] is None
