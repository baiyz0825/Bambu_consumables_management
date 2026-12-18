"""T4-3 控制安全升级（两阶段确认码 + 预检）的测试。

覆盖：

- 两阶段流程：首调只返回 ``require_confirm`` + 确认码 + 中文影响说明（不执行），
  带码二次调用才真正下发；执行成功后确认码被消费（重放 400）；
- 确认码安全属性：参数不匹配拒绝（换打印机参数 / 换动作 / 改参数）、
  过期 400、重放 400、篡改 400；
- 红线 1 保留：打印中（RUNNING）带码执行运动类命令 → 409，且**预检拒绝
  不烧码**（状态解除后同一码可执行成功）；
- 预检拒绝路径：resume 忙碌 409、stop 终态 422、AMS 非法槽位 422、
  冷挤出 409、打印中校准 409；
- 红线 2/3 保留：白名单外 / 超温 G-code 首调即 400；
- 非破坏性动作直通：pause / speed / led / 低危 G-code（M106 等）不经两阶段；
- 审计日志：``audit.control`` 记录 action/结果，且**不出现 access code**。

DB 用内存 SQLite（StaticPool），MQTT ``publish_command`` 被 monkeypatch 成
本地记录器，不碰真实打印机与 ``data/consumables.db``。
不依赖 pytest-asyncio：各测试用 ``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.core.config import settings
from app.core.crypto import encrypt_str
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.services import confirm_token as ct
from app.services.bambu_protocol import PublishResult
import app.api.routers.controls as controls

UTC = timezone.utc

#: 与 data_json「扁平形态」一致的最小状态样例（controls._state_of 可读）
FLAT_DATA: dict[str, Any] = {
    "gcode_state": "IDLE",
    "nozzle_temper": 25.0,
    "bed_temper": 24.0,
    "nozzle_target_temper": 0.0,
}


# ---------------------------------------------------------------------------
# 装置：内存库 + 覆盖 get_db + 假 MQTT 发布器
# ---------------------------------------------------------------------------


def _make_engine() -> Any:
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _make_app(engine: Any) -> TestClient:
    app = FastAPI()
    app.include_router(controls.router)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_db() -> Any:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _seed_printer(engine: Any) -> str:
    """建表并放一台打印机（access code 用当前 app_secret_key 加密），返回 id。"""

    async def _run() -> str:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with maker() as session:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T4",
                alias="测试机",
                model="P1S",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, "12345678"),
                status="online",
                link_used="lan",
            )
            session.add(printer)
            await session.commit()
            return str(printer.id)

    return asyncio.run(_run())


_event_seq = 0


def _seed_state(engine: Any, printer_id: str, data: dict[str, Any]) -> None:
    """补一条最新的归一化事件（状态锁 / 预检读这里）。"""
    global _event_seq
    _event_seq += 1

    async def _run() -> None:
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with maker() as session:
            session.add(
                NormalizedEvent(
                    event_id=f"evt-t4-{_event_seq}",
                    printer_id=UUID(str(printer_id)),
                    type="PrintProgress",
                    occurred_at=datetime.now(UTC) + timedelta(seconds=_event_seq),
                    data_json=data,
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()

    asyncio.run(_run())


def _fake_publish(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """把 controls.publish_command 换成本地记录器，返回发布记录列表。"""
    calls: list[dict[str, Any]] = []

    def _publish(target: Any, payload: dict[str, Any], *, timeout: float | None = None) -> PublishResult:
        block = payload.get("print") or payload.get("system") or {}
        calls.append({"command": block.get("command"), "payload": payload})
        return PublishResult(
            topic=f"device/{target.serial}/request",
            command=str(block.get("command")),
            sequence_id=str(block.get("sequence_id")),
            elapsed_ms=1,
        )

    monkeypatch.setattr(controls, "publish_command", _publish)
    return calls


# ---------------------------------------------------------------------------
# 确认码纯逻辑（confirm_token 模块）
# ---------------------------------------------------------------------------


class TestConfirmToken:
    def test_roundtrip_and_binding(self) -> None:
        token = ct.issue_confirm_token("p1", "ams_change", {"target": 2})
        ct.verify_confirm_token(token, "p1", "ams_change", {"target": 2})
        # 换参数 / 换动作 / 换打印机都算不匹配
        for args in [
            ("p1", "ams_change", {"target": 3}),
            ("p1", "ams_control", {"target": 2}),
            ("p2", "ams_change", {"target": 2}),
        ]:
            with pytest.raises(ct.ConfirmTokenError) as ei:
                ct.verify_confirm_token(token, *args)
            assert ei.value.reason == "mismatch"

    def test_digest_stable_and_sensitive(self) -> None:
        assert ct.params_digest({"a": 1, "b": "x"}) == ct.params_digest({"b": "x", "a": 1})
        assert ct.params_digest({"target": 2}) != ct.params_digest({"target": 3})

    def test_expired_and_invalid(self) -> None:
        old = ct.issue_confirm_token("p1", "stop", {}, now=1_000_000)
        with pytest.raises(ct.ConfirmTokenError) as ei:
            ct.verify_confirm_token(old, "p1", "stop", {})
        assert ei.value.reason == "expired"
        with pytest.raises(ct.ConfirmTokenError) as ei2:
            ct.verify_confirm_token("c1.123.deadbeef", "p1", "stop", {})
        assert ei2.value.reason in ("invalid", "mismatch")
        with pytest.raises(ct.ConfirmTokenError):
            ct.verify_confirm_token("not-a-token", "p1", "stop", {})

    def test_replay_rejected_and_purged(self) -> None:
        ct.reset_used_tokens()
        token = ct.issue_confirm_token("p1", "stop", {})
        assert not ct.token_is_used(token)
        ct.consume_token(token)
        assert ct.token_is_used(token)
        # 退役记录过期后被清理，不会无限累积
        import time as _time

        assert not ct.token_is_used(token, now=_time.time() + ct.default_ttl_s() * 10)
        ct.reset_used_tokens()

    def test_ttl_env_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONFIRM_TTL_S", "abc")
        assert ct.default_ttl_s() == ct.DEFAULT_CONFIRM_TTL_S
        monkeypatch.setenv("CONFIRM_TTL_S", "-5")
        assert ct.default_ttl_s() == ct.DEFAULT_CONFIRM_TTL_S
        monkeypatch.setenv("CONFIRM_TTL_S", "30")
        assert ct.default_ttl_s() == 30.0


# ---------------------------------------------------------------------------
# API 两阶段流程
# ---------------------------------------------------------------------------


class TestTwoPhaseFlow:
    def _setup(self, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Any, str, Any]:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        client = _make_app(engine)
        calls = _fake_publish(monkeypatch)
        return client, calls, printer_id, engine

    def test_first_call_does_not_execute_second_call_executes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, printer_id, _ = self._setup(monkeypatch)

        r1 = client.post(f"/printers/{printer_id}/stop")
        assert r1.status_code == 200, r1.text
        body = r1.json()
        assert body["require_confirm"] is True
        assert body["confirm_token"]
        assert body["action"] == "stop"
        assert body["would_command"] == "print.stop"
        assert "不可恢复" in body["impact"]
        assert calls == []  # 首调绝不执行

        r2 = client.post(f"/printers/{printer_id}/stop", json={"confirm_token": body["confirm_token"]})
        assert r2.status_code == 200, r2.text
        done = r2.json()
        assert done["accepted"] is True
        assert "hint" in done  # T4-3c：成功响应附加 hint
        assert len(calls) == 1 and calls[0]["command"] == "stop"

        # 重放同一码 → 400
        r3 = client.post(f"/printers/{printer_id}/stop", json={"confirm_token": body["confirm_token"]})
        assert r3.status_code == 400
        assert "已被使用" in r3.json()["detail"]
        assert len(calls) == 1

    def test_param_mismatch_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, printer_id, _ = self._setup(monkeypatch)

        r1 = client.post(f"/printers/{printer_id}/ams/change", json={"target": 0})
        assert r1.status_code == 200 and r1.json()["require_confirm"] is True
        token = r1.json()["confirm_token"]

        # 同动作换槽位 → 不匹配
        r2 = client.post(f"/printers/{printer_id}/ams/change", json={"target": 1, "confirm_token": token})
        assert r2.status_code == 400
        assert "不一致" in r2.json()["detail"]
        assert calls == []

        # 跨动作使用 → 不匹配
        r3 = client.post(f"/printers/{printer_id}/stop", json={"confirm_token": token})
        assert r3.status_code == 400

    def test_expired_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, printer_id, _ = self._setup(monkeypatch)
        monkeypatch.setattr(ct, "default_ttl_s", lambda: 0.0)

        r1 = client.post(f"/printers/{printer_id}/resume")
        token = r1.json()["confirm_token"]
        r2 = client.post(f"/printers/{printer_id}/resume", json={"confirm_token": token})
        assert r2.status_code == 400
        assert "过期" in r2.json()["detail"]
        assert calls == []

    def test_extrude_two_phase_with_cold_nozzle_preflight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, printer_id, engine = self._setup(monkeypatch)
        _seed_state(engine, printer_id, {**FLAT_DATA, "gcode_state": "IDLE", "nozzle_temper": 25.0})

        r1 = client.post(f"/printers/{printer_id}/extrude", json={"distance": 10})
        assert r1.status_code == 200 and r1.json()["require_confirm"] is True
        token = r1.json()["confirm_token"]

        # 冷喷嘴（25℃）→ 预检 409，且不烧码
        r2 = client.post(f"/printers/{printer_id}/extrude", json={"distance": 10, "confirm_token": token})
        assert r2.status_code == 409
        assert "未加热" in r2.json()["detail"]
        assert calls == []

        # 加热后同一码可执行（新事件更晚，成为 latest）
        _seed_state(engine, printer_id, {**FLAT_DATA, "gcode_state": "IDLE", "nozzle_temper": 220.0})
        r3 = client.post(f"/printers/{printer_id}/extrude", json={"distance": 10, "confirm_token": token})
        assert r3.status_code == 200 and r3.json()["accepted"] is True
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# 红线保留与预检拒绝路径
# ---------------------------------------------------------------------------


class TestRedLinesAndPreflight:
    def _setup(self, monkeypatch: pytest.MonkeyPatch, state_data: dict[str, Any] | None = None) -> tuple[TestClient, Any, str, Any]:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        if state_data is not None:
            _seed_state(engine, printer_id, state_data)
        client = _make_app(engine)
        calls = _fake_publish(monkeypatch)
        return client, calls, printer_id, engine

    def test_motion_409_preserved_and_token_not_burned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, printer_id, engine = self._setup(
            monkeypatch, {**FLAT_DATA, "gcode_state": "RUNNING"}
        )
        r1 = client.post(f"/printers/{printer_id}/move", json={"axis": "X", "distance": 10})
        assert r1.status_code == 200 and r1.json()["require_confirm"] is True
        token = r1.json()["confirm_token"]

        r2 = client.post(f"/printers/{printer_id}/move", json={"axis": "X", "distance": 10, "confirm_token": token})
        assert r2.status_code == 409
        assert "打印中禁止运动控制" in r2.json()["detail"]
        assert calls == []

        # 状态解除后同一码执行成功（预检拒绝不消费确认码）
        _seed_state(engine, printer_id, {**FLAT_DATA, "gcode_state": "IDLE"})
        r3 = client.post(f"/printers/{printer_id}/move", json={"axis": "X", "distance": 10, "confirm_token": token})
        assert r3.status_code == 200 and r3.json()["accepted"] is True
        assert len(calls) == 1

    def test_preflight_rejections(self, monkeypatch: pytest.MonkeyPatch) -> None:
        running = {**FLAT_DATA, "gcode_state": "RUNNING", "nozzle_temper": 220.0}
        idle = {**FLAT_DATA, "gcode_state": "IDLE"}

        # resume：打印中 409
        client, calls, pid, _ = self._setup(monkeypatch, running)
        t = client.post(f"/printers/{pid}/resume").json()["confirm_token"]
        r = client.post(f"/printers/{pid}/resume", json={"confirm_token": t})
        assert r.status_code == 409 and "正在进行中" in r.json()["detail"]

        # stop：空闲 422
        client, calls, pid, _ = self._setup(monkeypatch, idle)
        t = client.post(f"/printers/{pid}/stop").json()["confirm_token"]
        r = client.post(f"/printers/{pid}/stop", json={"confirm_token": t})
        assert r.status_code == 422 and "无需停止" in r.json()["detail"]

        # ams_change：非法槽位 422
        client, calls, pid, _ = self._setup(monkeypatch, idle)
        t = client.post(f"/printers/{pid}/ams/change", json={"target": 5}).json()["confirm_token"]
        r = client.post(f"/printers/{pid}/ams/change", json={"target": 5, "confirm_token": t})
        assert r.status_code == 422 and "槽位" in r.json()["detail"]

        # calibrate：打印中 409
        client, calls, pid, _ = self._setup(monkeypatch, running)
        t = client.post(f"/printers/{pid}/calibrate", json={"bitmask": 1}).json()["confirm_token"]
        r = client.post(f"/printers/{pid}/calibrate", json={"bitmask": 1, "confirm_token": t})
        assert r.status_code == 409 and "打印中禁止校准" in r.json()["detail"]

        assert calls == []

    def test_gcode_redlines_preserved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, pid, _ = self._setup(monkeypatch)
        # 白名单外 / 超温：首调即 400（红线 2/3 不受两阶段影响）
        r = client.post(f"/printers/{pid}/gcode", json={"line": "M500"})
        assert r.status_code == 400 and "白名单" in r.json()["detail"]
        r = client.post(f"/printers/{pid}/gcode", json={"line": "M104 S320"})
        assert r.status_code == 400 and "温度" in r.json()["detail"]
        assert calls == []

    def test_gcode_motion_two_phase_and_409(self, monkeypatch: pytest.MonkeyPatch) -> None:
        running = {**FLAT_DATA, "gcode_state": "RUNNING"}
        client, calls, pid, engine = self._setup(monkeypatch, running)
        r1 = client.post(f"/printers/{pid}/gcode", json={"line": "G28"})
        assert r1.status_code == 200 and r1.json()["require_confirm"] is True
        token = r1.json()["confirm_token"]
        r2 = client.post(f"/printers/{pid}/gcode", json={"line": "G28", "confirm_token": token})
        assert r2.status_code == 409 and "打印中禁止运动控制" in r2.json()["detail"]
        assert calls == []

    def test_gcode_temp_two_phase_then_execute(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, pid, _ = self._setup(monkeypatch)
        r1 = client.post(f"/printers/{pid}/gcode", json={"line": "M104 S200"})
        assert r1.status_code == 200 and r1.json()["require_confirm"] is True
        token = r1.json()["confirm_token"]
        r2 = client.post(f"/printers/{pid}/gcode", json={"line": "M104 S200", "confirm_token": token})
        assert r2.status_code == 200 and r2.json()["accepted"] is True
        assert len(calls) == 1
        # 改温度值 → 确认码不匹配（确认的内容 = 执行的内容）
        r3 = client.post(f"/printers/{pid}/gcode", json={"line": "M104 S250", "confirm_token": token})
        assert r3.status_code == 400 and "不一致" in r3.json()["detail"]

    def test_non_destructive_passthrough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, calls, pid, _ = self._setup(monkeypatch)
        for path, body in [
            ("/pause", None),
            ("/speed", {"level": 2}),
            ("/led", {"node": "chamber_light", "mode": "on"}),
            ("/gcode", {"line": "M106 S255"}),
            ("/option", {"bitmask": 1}),
        ]:
            r = client.post(f"/printers/{pid}{path}", json=body)
            assert r.status_code == 200, (path, r.text)
            payload = r.json()
            assert payload.get("accepted") is True, (path, payload)
            assert "require_confirm" not in payload, path
        assert len(calls) == 5

    def test_audit_log_has_no_access_code(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        client, calls, pid, _ = self._setup(monkeypatch)
        with caplog.at_level(logging.INFO, logger="audit.control"):
            r1 = client.post(f"/printers/{pid}/stop")
            token = r1.json()["confirm_token"]
            client.post(f"/printers/{pid}/stop", json={"confirm_token": token})
            client.post(f"/printers/{pid}/ams/change", json={"target": 5, "confirm_token": "fake"})

        text = caplog.text
        assert "12345678" not in text  # access code 绝不入日志
        assert "action=stop" in text
        assert "result=accepted" in text
        assert "result=token_rejected" in text
