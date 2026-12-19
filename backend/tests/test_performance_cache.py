"""性能与缓存治理（T3-7）的测试。

覆盖三块：

1. ``app.core.lru.LRUCache``：容量淘汰（LRU 而非 FIFO）、命中刷新新鲜度、
   TTL 过期、容量 0 禁用、env 解析容错；
2. layers 端点（T3-7a）：有界缓存命中（解析函数只调用一次，monkeypatch
   计数断言）、``?from_layer=&to_layer=`` 分页切片（边界越界收敛、
   默认全量输出与旧结构逐键一致、from > to 收敛为空切片）；
3. geometry 端点（T3-7a）：短 TTL LRU 命中（同 key 解析一次）、
   不同 ``max_triangles`` 各自缓存、容量 0 禁用时每次都重新解析。

直接调用路由函数（沿用 ``test_artifact_geometry.py`` 的做法，不依赖
pytest-asyncio）；DB 用内存 SQLite（StaticPool），3MF 用 zipfile 程序化
构造，``_OUTPUT_DIR`` / 缓存实例均 monkeypatch 到测试私有的。
"""

from __future__ import annotations

import asyncio
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.routers import artifact_geometry as artifact_geometry_router
from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.artifact_geometry import DEFAULT_MAX_TRIANGLES, get_artifact_geometry
from app.api.routers.plate_merger import _build_layer_payload, _slice_layer_payload, get_artifact_layers
from app.core.lru import LRUCache, env_float, env_int
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact
from app.main import app

UTC = timezone.utc


# --------------------------------------------------------------------------- 工具
def _write_gcode_3mf(path: Path, gcode: str, *, name: str = "Metadata/plate_1.gcode") -> Path:
    """构造只含一份盘 G-code 的最小 3MF（层索引测试不需要其余元数据）。"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, gcode)
    return path


def _layer_gcode(layer_count: int) -> str:
    """构造 N 层的合成 G-code（带头部总量，供层耗时均摊）。"""
    lines = [
        "; HEADER_BLOCK_START",
        "; total estimated time: 1h 0m 0s",
        "; HEADER_BLOCK_END",
    ]
    for n in range(1, layer_count + 1):
        z = round(n * 0.2, 3)
        lines.append(";LAYER_CHANGE")
        lines.append(f";Z:{z}")
        lines.append(f"G1 X{10 + n} Y{10 + n}")
    return "\n".join(lines) + "\n"


def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


async def _seed_artifact(session: AsyncSession, *, file_name: str) -> UUID:
    artifact = MergedArtifact(
        file_name=file_name,
        file_path=str(Path(plate_merger_router._OUTPUT_DIR) / file_name),
        file_size=123,
        created_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    session.add(artifact)
    await session.commit()
    return artifact.id


def _run(coro):
    return asyncio.run(coro)


def _layers_scenario(file_name: str, **kwargs) -> dict:
    """在独立 engine 里登记产物并请求层索引（kwargs 透传给路由函数）。

    直接调用路由函数时 FastAPI 不会解析 ``Query`` 默认值，
    因此 ``from_layer`` / ``to_layer`` 总是显式传值。
    """
    kwargs.setdefault("from_layer", None)
    kwargs.setdefault("to_layer", None)

    async def scenario() -> dict:
        engine = _make_engine()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                artifact_id = await _seed_artifact(session, file_name=file_name)
                return await get_artifact_layers(artifact_id, db=session, **kwargs)
        finally:
            await engine.dispose()

    return _run(scenario())


def _geometry_scenario(file_name: str, *, max_triangles: int = DEFAULT_MAX_TRIANGLES) -> dict:
    """在独立 engine 里登记产物并请求几何（固定 max_triangles 便于缓存命中）。"""

    async def scenario() -> dict:
        engine = _make_engine()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                artifact_id = await _seed_artifact(session, file_name=file_name)
                return await get_artifact_geometry(artifact_id, max_triangles=max_triangles, db=session)
        finally:
            await engine.dispose()

    return _run(scenario())


# --------------------------------------------------------------------------- LRUCache 单元
class TestLRUCache:
    def test_capacity_evicts_least_recently_used(self) -> None:
        cache = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.put("c", 3)  # 超容量 → 最旧的 a 被淘汰

        assert cache.get("a") is None
        assert cache.get("b") == 2
        assert cache.get("c") == 3
        assert len(cache) == 2

    def test_get_refreshes_recency(self) -> None:
        """命中把条目移到最新端：淘汰的是「最久未用」而不是「最先写入」。"""
        cache = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        assert cache.get("a") == 1  # a 变最新
        cache.put("c", 3)  # 淘汰 b（不是 a）

        assert cache.get("a") == 1
        assert cache.get("b") is None
        assert cache.get("c") == 3

    def test_ttl_expiry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cache = LRUCache(2, ttl_s=60.0)
        fake_now = [1000.0]
        monkeypatch.setattr("app.core.lru.time.monotonic", lambda: fake_now[0])

        cache.put("k", "v")
        assert cache.get("k") == "v"  # 未过期

        fake_now[0] += 61.0
        assert cache.get("k") is None  # 过 TTL → miss 且条目被清除
        assert len(cache) == 0

        # 过期后重新写入可用
        cache.put("k", "v2")
        assert cache.get("k") == "v2"

    def test_zero_capacity_disables(self) -> None:
        cache = LRUCache(0)
        cache.put("a", 1)
        assert cache.get("a") is None
        assert len(cache) == 0

    def test_overwrite_refreshes_value(self) -> None:
        cache = LRUCache(1)
        cache.put("a", 1)
        cache.put("a", 2)
        assert cache.get("a") == 2
        assert len(cache) == 1

    def test_clear(self) -> None:
        cache = LRUCache(4)
        cache.put("a", 1)
        cache.clear()
        assert len(cache) == 0
        assert cache.get("a") is None


class TestEnvParsing:
    def test_unset_and_invalid_fall_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TEST_ENV_INT", raising=False)
        assert env_int("TEST_ENV_INT", 32) == 32
        monkeypatch.setenv("TEST_ENV_INT", "16")
        assert env_int("TEST_ENV_INT", 32) == 16
        monkeypatch.setenv("TEST_ENV_INT", "abc")
        assert env_int("TEST_ENV_INT", 32) == 32
        monkeypatch.setenv("TEST_ENV_INT", "  ")
        assert env_int("TEST_ENV_INT", 32) == 32

        monkeypatch.delenv("TEST_ENV_FLOAT", raising=False)
        assert env_float("TEST_ENV_FLOAT", 60.0) == 60.0
        monkeypatch.setenv("TEST_ENV_FLOAT", "nope")
        assert env_float("TEST_ENV_FLOAT", 60.0) == 60.0


def test_gzip_middleware_registered() -> None:
    """响应体压缩必须挂在应用上（T3-7a）。"""
    from app.core.gzip import SSESafeGZipMiddleware

    assert any(m.cls is SSESafeGZipMiddleware for m in app.user_middleware)


# --------------------------------------------------------------------------- layers 端点
@pytest.fixture()
def layers_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """隔离的层索引环境：私有输出目录 + 私有缓存 + 解析计数。"""
    output_dir = tmp_path / "outputs"
    output_dir.mkdir(parents=True)
    monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

    cache = LRUCache(32)
    monkeypatch.setattr(plate_merger_router, "_LAYER_CACHE", cache)

    calls = {"count": 0}
    original = _build_layer_payload

    def counting(path: Path) -> dict:
        calls["count"] += 1
        return original(path)

    monkeypatch.setattr(plate_merger_router, "_build_layer_payload", counting)
    return output_dir, cache, calls


class TestLayerCache:
    def test_second_request_hits_cache(self, layers_env, tmp_path: Path) -> None:
        """两次请求同一产物：3MF 只解析一次（缓存命中，解析函数计数 = 1）。"""
        output_dir, cache, calls = layers_env
        _write_gcode_3mf(output_dir / "a.3mf", _layer_gcode(3))

        first = _layers_scenario("a.3mf")
        second = _layers_scenario("a.3mf")

        assert calls["count"] == 1
        assert second == first
        assert len(cache) == 1

    def test_lru_capacity_eviction(self, layers_env, tmp_path: Path) -> None:
        """容量淘汰：挤出旧产物后再次请求会重新解析（计数增加）。"""
        output_dir, _cache, calls = layers_env
        for name in ("a", "b", "c"):
            _write_gcode_3mf(output_dir / f"{name}.3mf", _layer_gcode(2))
        # 把测试私有缓存容量改成 2（模拟 LAYER_CACHE_SIZE=2 的部署）
        plate_merger_router._LAYER_CACHE = LRUCache(2)

        _layers_scenario("a.3mf")
        _layers_scenario("b.3mf")
        assert calls["count"] == 2
        _layers_scenario("c.3mf")  # a 被淘汰
        assert calls["count"] == 3
        _layers_scenario("a.3mf")  # a 需要 reparse
        assert calls["count"] == 4

    def test_disabled_cache_reparses_every_time(self, layers_env, tmp_path: Path) -> None:
        """LAYER_CACHE_SIZE=0 → 完全禁用：每次请求都解析。"""
        output_dir, _cache, calls = layers_env
        _write_gcode_3mf(output_dir / "a.3mf", _layer_gcode(2))
        plate_merger_router._LAYER_CACHE = LRUCache(0)

        _layers_scenario("a.3mf")
        _layers_scenario("a.3mf")
        assert calls["count"] == 2

    def test_parse_failure_not_cached(self, layers_env, tmp_path: Path) -> None:
        """解析失败（坏 3MF）不写缓存：修复文件后能正常解析。"""
        output_dir, cache, calls = layers_env
        (output_dir / "bad.3mf").write_bytes(b"not a zip file at all")

        async def scenario() -> dict:
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    artifact_id = await _seed_artifact(session, file_name="bad.3mf")
                    with pytest.raises(HTTPException) as exc_info:
                        await get_artifact_layers(artifact_id, db=session)
                    return exc_info.value.detail
            finally:
                await engine.dispose()

        assert "解析 G-code 失败" in _run(scenario())
        # 失败路径尝试过解析（计数 1），但不写缓存
        assert len(cache) == 0
        _write_gcode_3mf(output_dir / "bad.3mf", _layer_gcode(2))
        _layers_scenario("bad.3mf")
        assert calls["count"] == 2
        assert len(cache) == 1
        # 修复后的第二次请求命中缓存
        _layers_scenario("bad.3mf")
        assert calls["count"] == 2

    def test_same_name_overwrite_with_new_mtime_invalidates_cache(self, layers_env) -> None:
        """同名产物覆盖（大小相同、mtime_ns 变化）必须重新解析层索引。"""
        output_dir, _cache, calls = layers_env
        path = output_dir / "a.3mf"
        old_gcode = _layer_gcode(3)
        new_gcode = _layer_gcode(5)
        if len(old_gcode) < len(new_gcode):
            pad = len(new_gcode) - len(old_gcode) - 2
            old_gcode += ";" + " " * pad + "\n"
        assert len(old_gcode) == len(new_gcode)
        _write_gcode_3mf(path, old_gcode)

        first = _layers_scenario("a.3mf")
        old_stat = path.stat()
        _write_gcode_3mf(path, new_gcode)
        assert path.stat().st_size == old_stat.st_size
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))

        second = _layers_scenario("a.3mf")
        assert calls["count"] == 2
        assert first["count"] == 3
        assert second["count"] == 5

    def test_same_name_overwrite_with_new_size_invalidates_cache(self, layers_env) -> None:
        """mtime 被还原但文件大小变化时，也必须按 size 失效缓存。"""
        output_dir, _cache, calls = layers_env
        path = output_dir / "b.3mf"
        _write_gcode_3mf(path, _layer_gcode(3))
        first = _layers_scenario("b.3mf")
        old_stat = path.stat()

        _write_gcode_3mf(path, _layer_gcode(4))
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        assert path.stat().st_size != old_stat.st_size

        second = _layers_scenario("b.3mf")
        assert calls["count"] == 2
        assert first["count"] == 3
        assert second["count"] == 4


class TestLayerSlicing:
    """``?from_layer=&to_layer=`` 分页切片（闭区间，1-based）。"""

    LAYERS = 5

    @pytest.fixture()
    def prepared(self, layers_env, tmp_path: Path):
        output_dir, _cache, _calls = layers_env
        _write_gcode_3mf(output_dir / "s.3mf", _layer_gcode(self.LAYERS))
        return _layers_scenario("s.3mf")  # 全量基线

    def test_default_returns_full_payload_unchanged(self, prepared) -> None:
        """缺省参数 → 与旧结构逐键一致（向后兼容）。"""
        full = prepared
        assert full["count"] == self.LAYERS
        assert len(full["layers"]) == self.LAYERS
        assert len(full["layer_meta"]) == self.LAYERS
        # 全量路径不应引入切片字段
        assert "total_count" not in full
        assert "from_layer" not in full

    def test_mid_range_slice(self, prepared) -> None:
        full = prepared
        sliced = _layers_scenario("s.3mf", from_layer=2, to_layer=4)

        assert sliced["count"] == 3
        assert sliced["total_count"] == self.LAYERS
        assert sliced["from_layer"] == 2
        assert sliced["to_layer"] == 4
        assert sliced["layers"] == full["layers"][1:4]
        assert sliced["layer_meta"] == full["layer_meta"][1:4]
        # bbox 按切片重算
        rows = sliced["layers"]
        assert sliced["bbox"] == [
            min(r[1] for r in rows),
            max(r[2] for r in rows),
            min(r[3] for r in rows),
            max(r[4] for r in rows),
        ]

    def test_out_of_bounds_clamps(self, prepared) -> None:
        full = prepared
        # from 越界 → 空切片；to 越界 → 钳制到末层
        beyond = _layers_scenario("s.3mf", from_layer=99, to_layer=120)
        assert beyond["count"] == 0
        assert beyond["layers"] == []
        assert beyond["layer_meta"] == []
        assert beyond["bbox"] is None

        tail = _layers_scenario("s.3mf", from_layer=4, to_layer=999)
        assert tail["count"] == 2
        assert tail["layers"] == full["layers"][3:]

        head = _layers_scenario("s.3mf", from_layer=1, to_layer=999)
        assert head["count"] == self.LAYERS
        assert head["layers"] == full["layers"]

    def test_from_greater_than_to_yields_empty(self, prepared) -> None:
        sliced = _layers_scenario("s.3mf", from_layer=4, to_layer=2)
        assert sliced["count"] == 0
        assert sliced["layers"] == []

    def test_slice_only_endpoint_uses_cached_full_payload(self, layers_env, tmp_path: Path) -> None:
        """缓存里始终存全量：切片请求共享一次解析（计数 = 1）。"""
        output_dir, _cache, calls = layers_env
        _write_gcode_3mf(output_dir / "s.3mf", _layer_gcode(4))

        _layers_scenario("s.3mf", from_layer=2, to_layer=3)
        _layers_scenario("s.3mf", from_layer=1, to_layer=2)
        _layers_scenario("s.3mf")
        assert calls["count"] == 1

    def test_slice_helper_empty_input(self) -> None:
        """层数为 0 的 payload 切片也不崩。"""
        empty = {"layers": [], "layer_meta": [], "layer_actions": [], "count": 0, "bbox": None,
                 "schema_version": 2, "out_of_bounds": 0, "plate_index": None, "plate_count": 0,
                 "plate_start_layers": [], "plate_changes": []}
        sliced = _slice_layer_payload(empty, 1, 10)
        assert sliced["count"] == 0
        assert sliced["total_count"] == 0


# --------------------------------------------------------------------------- geometry 端点
@pytest.fixture()
def geometry_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """隔离的几何环境：私有输出目录 + 私有 TTL 缓存 + 解析计数。"""
    from tests.test_artifact_geometry import geometry_fixture_members, write_3mf

    output_dir = tmp_path / "outputs"
    output_dir.mkdir(parents=True)
    monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
    write_3mf(output_dir / "g.3mf", geometry_fixture_members())

    cache = LRUCache(2, ttl_s=60.0)
    monkeypatch.setattr(artifact_geometry_router, "_GEOMETRY_CACHE", cache)

    calls = {"count": 0}
    original = artifact_geometry_router._build_geometry_payload

    def counting(path: Path, max_triangles: int) -> dict:
        calls["count"] += 1
        return original(path, max_triangles)

    monkeypatch.setattr(artifact_geometry_router, "_build_geometry_payload", counting)
    return cache, calls


class TestGeometryCache:
    def test_same_request_hits_cache(self, geometry_env) -> None:
        """同 artifact + 同 max_triangles 的第二次请求不再解析 3MF。"""
        _cache, calls = geometry_env
        first = _geometry_scenario("g.3mf")
        second = _geometry_scenario("g.3mf")

        assert calls["count"] == 1
        # artifact_id 每个独立 engine 各生成一个，比对真实 payload 部分
        strip = lambda d: {k: v for k, v in d.items() if k != "artifact_id"}
        assert strip(second) == strip(first)

    def test_different_max_triangles_are_separate_entries(self, geometry_env) -> None:
        """截断预算不同 = 不同 payload，各自缓存（互不串味）。"""
        cache, calls = geometry_env
        _geometry_scenario("g.3mf", max_triangles=2)
        _geometry_scenario("g.3mf", max_triangles=4)
        _geometry_scenario("g.3mf", max_triangles=2)  # 命中第一个条目

        assert calls["count"] == 2
        assert len(cache) == 2

    def test_capacity_zero_disables(self, geometry_env, monkeypatch: pytest.MonkeyPatch) -> None:
        """GEOMETRY_CACHE_SIZE=0 → 每次都重新解析（T3-2 的无缓存行为）。"""
        cache, calls = geometry_env
        monkeypatch.setattr(artifact_geometry_router, "_GEOMETRY_CACHE", LRUCache(0))

        _geometry_scenario("g.3mf")
        _geometry_scenario("g.3mf")
        assert calls["count"] == 2
        assert len(cache) == 0

    def test_lru_evicts_within_capacity(self, geometry_env, monkeypatch: pytest.MonkeyPatch) -> None:
        """容量 1：第二个不同 key 挤掉第一个，再次请求重新解析。"""
        _fixture_cache, calls = geometry_env
        cache = LRUCache(1, ttl_s=60.0)
        monkeypatch.setattr(artifact_geometry_router, "_GEOMETRY_CACHE", cache)

        _geometry_scenario("g.3mf", max_triangles=2)
        _geometry_scenario("g.3mf", max_triangles=4)
        assert len(cache) == 1
        _geometry_scenario("g.3mf", max_triangles=2)
        assert calls["count"] == 3

    def test_corrupt_file_not_cached(self, geometry_env, tmp_path: Path) -> None:
        """解析失败不进缓存（坏文件修复后立即生效）。"""
        cache, calls = geometry_env

        async def scenario() -> dict:
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    artifact_id = await _seed_artifact(session, file_name="g.3mf")
                    with pytest.raises(HTTPException):
                        await get_artifact_geometry(artifact_id, max_triangles=DEFAULT_MAX_TRIANGLES, db=session)
            finally:
                await engine.dispose()

        # 覆盖为坏文件（mtime 变化 → 新 key，且解析抛异常不写缓存）
        (tmp_path / "outputs" / "g.3mf").write_bytes(b"not a zip file at all")
        _run(scenario())
        assert calls["count"] == 1
        assert len(cache) == 0
