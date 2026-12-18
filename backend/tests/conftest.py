"""backend 测试的全局隔离夹具（T7-5）。

确认码重放集、跨进程锁目录、Studio 应用侧 mtime 基线默认都落在
``./data/`` 下；测试若共用真实目录会互相污染，也会在仓库里留下数据文件。
这里统一用每个测试独立的 ``tmp_path`` 覆盖三个环境变量，业务代码每次调用
都会重新解析 env，因此无需重建模块级锁对象。
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_persistent_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CONFIRM_TOKEN_DB", str(state_dir / "confirm_tokens.db"))
    monkeypatch.setenv("APP_LOCK_DIR", str(state_dir / "locks"))
    monkeypatch.setenv("STUDIO_APP_WRITE_STATE", str(state_dir / "studio_app_writes.json"))
