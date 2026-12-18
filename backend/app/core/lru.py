"""进程内有界缓存（T3-7 性能与缓存治理）。

API 层给大 payload（层索引约 0.5MB / 份，几何可达数 MB）做进程内缓存，
必须满足两个约束：

1. **有界**：容量超限按 LRU 淘汰，内存占用有确定上界（容量可由环境变量配）；
2. **可选 TTL**：几何缓存用短 TTL 兜底「同名产物文件被重新合盘覆盖」的窗口。

实现为 ``OrderedDict`` + ``threading.Lock``：端点的解析都在
``asyncio.to_thread`` 里执行，缓存的读写可能来自多个线程，必须加锁。
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from typing import Any


def env_int(name: str, default: int) -> int:
    """读整型环境变量；空串 / 非法值回退默认值。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    """读浮点环境变量；空串 / 非法值回退默认值。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


class LRUCache:
    """线程安全的有界 LRU 缓存，可选条目 TTL。

    - ``capacity <= 0`` 表示禁用：get 恒 miss、put 不写入（用于环境变量关闭缓存）；
    - ``ttl_s`` 为 ``None`` 表示条目永不过期（层索引产物不可变，无需 TTL）；
    - 命中会把条目移到最新端，淘汰总是发生在最旧端。
    """

    def __init__(self, capacity: int, ttl_s: float | None = None) -> None:
        self._capacity = int(capacity)
        self._ttl_s = ttl_s
        self._lock = threading.Lock()
        #: key → (写入时刻, value)；写入时刻用于 TTL，越旧越先淘汰
        self._data: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()

    def get(self, key: str) -> Any | None:
        """命中返回值并刷新新鲜度；未命中 / 已过期 / 已禁用返回 ``None``。"""
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            stored_at, value = entry
            if self._ttl_s is not None and (time.monotonic() - stored_at) >= self._ttl_s:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def put(self, key: str, value: Any) -> None:
        """写入（或刷新）一个条目；超容量时从最旧端淘汰。"""
        if self._capacity <= 0:
            return  # 缓存被配置为关闭：不驻留任何条目
        with self._lock:
            self._data[key] = (time.monotonic(), value)
            self._data.move_to_end(key)
            while len(self._data) > self._capacity:
                self._data.popitem(last=False)

    def clear(self) -> None:
        """清空全部条目（测试 / 运维兜底用）。"""
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
