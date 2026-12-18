"""拓竹打印机 MQTT 数据采集器。

职责：
- 从数据库加载打印机列表，为每台打印机启动独立 MQTT watcher 线程
- 订阅 ``device/{serial}/report`` 主题，解析打印状态/进度/AMS 托盘/切片用量
- 原始报文与规范化事件写入数据库（幂等去重）
- 按配置选择 SQLite / PostgreSQL 方言的 insert 语句

单机部署时与 backend 共享同一 SQLite 数据库（WAL + busy_timeout 并发安全）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import ssl
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import orjson
import paho.mqtt.client as mqtt
from sqlalchemy import select, update

from collector.core.config import settings

# 跨方言 insert：PG 与 SQLite 均支持 on_conflict_do_nothing
if settings.database_url.startswith("sqlite"):
    from sqlalchemy.dialects.sqlite import insert
else:
    from sqlalchemy.dialects.postgresql import insert

from collector.cloud_mqtt import CloudMqtt, load_cloud_mqtt, tcp_open
from collector.core.crypto import decrypt_str
from collector.gcode_estimator import GcodeEstimateManager
from collector.db.models.normalized_event import NormalizedEvent
from collector.db.models.printer import Printer
from collector.db.models.raw_event import RawEvent
from collector.db.session import async_session_factory
from collector.state_merger import PrinterStateMerger


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("collector")

_GCODE_ESTIMATOR = GcodeEstimateManager()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _event_id_for_payload(printer_id: uuid.UUID, payload_hash: str) -> str:
    raw = f"{printer_id}:{payload_hash}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class IngestItem:
    printer_id: uuid.UUID
    topic: str
    payload_bytes: bytes
    received_at: datetime
    # —— 全量+增量状态合并（state_merger）——
    # merged_payload: 合并后的完整快照；None 表示未经过合并（解析失败 / 无 print 字段），
    #                 此时 ingest_loop 回退为对原始 payload 归一化（旧行为）。
    # is_full_snapshot: 本次报文是否为全量快照（msg == 0 或缺省）。
    # merge_applied: False = 增量被 sequence_id 去重丢弃，只写 raw_events、不写 normalized_events。
    merged_payload: dict | None = None
    is_full_snapshot: bool = False
    merge_applied: bool = True


class PrinterWatcher:
    """一台打印机一个连接。局域网通就走局域网，否则走同一序列号的云端通路。"""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        ingest_q: "asyncio.Queue[IngestItem]",
        printer: Printer,
        lan_code_plain: str,
        cloud: CloudMqtt | None,
    ) -> None:
        self.loop = loop
        self.ingest_q = ingest_q
        self.printer = printer
        self.lan_code_plain = lan_code_plain
        self.cloud = cloud
        self.topic_report = f"device/{printer.serial}/report"
        self.topic_request = f"device/{printer.serial}/request"
        self._client: mqtt.Client | None = None
        self._stop = threading.Event()
        self._lan_backoff_until = 0.0
        self._mode = "lan"
        # 每台打印机一份合并状态：全量快照 + 增量深合并，归一化基于合并快照
        self._merger = PrinterStateMerger()

    def stop(self) -> None:
        self._stop.set()
        client = self._client
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                logger.debug("mqtt disconnect failed serial=%s", self.printer.serial)

    def _pick_mode(self) -> str:
        ip = (self.printer.ip or "").strip()
        lan_ready = bool(ip and self.lan_code_plain) and time.time() >= self._lan_backoff_until and tcp_open(ip, 8883)
        if lan_ready:
            return "lan"
        if self.cloud is not None:
            return "cloud"
        return "lan"

    def _mark_link(self, link: str) -> None:
        printer_id = self.printer.id

        async def _go() -> None:
            try:
                async with async_session_factory() as session:
                    await session.execute(update(Printer).where(Printer.id == printer_id).values(link_used=link))
                    await session.commit()
            except Exception:
                logger.debug("failed to store link_used serial=%s", self.printer.serial)

        asyncio.run_coroutine_threadsafe(_go(), self.loop)

    def _build_client(self, mode: str) -> tuple[mqtt.Client, str]:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect
        if mode == "cloud" and self.cloud is not None:
            client.username_pw_set(self.cloud.username, self.cloud.token)
            client.tls_set(tls_version=ssl.PROTOCOL_TLS)
            return client, self.cloud.host
        client.username_pw_set("bblp", self.lan_code_plain)
        if settings.allow_insecure_mqtt_tls:
            client.tls_set(tls_version=ssl.PROTOCOL_TLS, cert_reqs=ssl.CERT_NONE)
            client.tls_insecure_set(True)
        else:
            client.tls_set(tls_version=ssl.PROTOCOL_TLS)
        return client, (self.printer.ip or "").strip()

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        ok = getattr(reason_code, "is_failure", None)
        failed = bool(ok) if ok is not None else str(reason_code) not in {"0", "Success"}
        logger.info("mqtt connected serial=%s mode=%s reason=%s", self.printer.serial, self._mode, reason_code)
        if failed:
            if self._mode == "lan":
                self._lan_backoff_until = time.time() + 60
            client.disconnect()
            return
        client.subscribe(self.topic_report)
        client.publish(
            self.topic_request,
            orjson.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}),
        )
        # 连接 / 重连成功：清空合并状态，等 pushall 全量快照重建（避免旧会话的
        # 增量 sequence_id 跟踪把新的全量后的增量误判为重复）
        self._merger.reset()
        self._mark_link("lan" if self._mode == "lan" else "cloud")

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: Any = None,
        reason_code: Any = None,
        properties: Any = None,
    ) -> None:
        # Callback API v2: (client, userdata, disconnect_flags, reason_code, properties)
        logger.warning("mqtt disconnected serial=%s reason=%s", self.printer.serial, reason_code)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        # callback 在 paho 线程内执行：用 loop.call_soon_threadsafe 安全入队。
        # 同一 client 的回调串行执行，merger 状态无需加锁。
        merged_payload: dict | None = None
        is_full_snapshot = False
        merge_applied = True
        try:
            payload = orjson.loads(msg.payload)
            if isinstance(payload, dict):
                result = self._merger.merge(payload)
                merged_payload = result.snapshot
                is_full_snapshot = result.is_full
                merge_applied = result.applied
        except Exception:
            # 解析失败：按原流程入队，由 ingest_loop 记 raw_events（normalized 忽略）
            logger.debug("failed to parse mqtt payload serial=%s", self.printer.serial)

        item = IngestItem(
            printer_id=self.printer.id,
            topic=msg.topic,
            payload_bytes=bytes(msg.payload),
            received_at=_utcnow(),
            merged_payload=merged_payload,
            is_full_snapshot=is_full_snapshot,
            merge_applied=merge_applied,
        )

        def _put_nowait() -> None:
            try:
                self.ingest_q.put_nowait(item)
            except asyncio.QueueFull:
                logger.warning("ingest queue full, dropping message serial=%s", self.printer.serial)

        self.loop.call_soon_threadsafe(_put_nowait)

    def start_in_thread(self) -> threading.Thread:
        t = threading.Thread(target=self._run, name=f"mqtt-{self.printer.serial}", daemon=True)
        t.start()
        return t

    def _run(self) -> None:
        while not self._stop.is_set():
            self._mode = self._pick_mode()
            if self._mode == "lan" and not (self.printer.ip or "").strip():
                self._mark_link("unknown")
                if self._stop.wait(5):
                    return
                continue
            try:
                client, host = self._build_client(self._mode)
                self._client = client
                logger.info("mqtt connecting serial=%s mode=%s host=%s", self.printer.serial, self._mode, host)
                client.connect(host, 8883, keepalive=60)
                client.loop_forever(retry_first_connection=False)
            except Exception:
                logger.exception("mqtt loop crashed serial=%s mode=%s, retrying in 5s", self.printer.serial, self._mode)
                if self._mode == "lan":
                    self._lan_backoff_until = time.time() + 15
            if self._stop.wait(5):
                return


def _normalize_color_hex(v: object) -> str | None:
    """
    Normalize Bambu color field to '#RRGGBB' when possible.
    Accepts: 'FFFFFF', '#FFFFFF', 'FFFFFFFF' (take last 6), etc.
    """
    if not isinstance(v, str):
        return None
    s0 = v.strip()
    if not s0:
        return None
    raw = s0[1:].strip() if s0.startswith("#") else s0
    hx = raw.upper()
    if not hx:
        return None
    if not all(c in "0123456789ABCDEF" for c in hx):
        return None
    if len(hx) == 8:
        # Bambu tray_color often looks like RRGGBBAA (alpha last), e.g. '8E9089FF'.
        # Some other sources use AARRGGBB. Use simple heuristics to support both.
        if hx.endswith(("FF", "00")):
            return f"#{hx[:6]}"
        if hx.startswith(("FF", "00")):
            return f"#{hx[-6:]}"
        # ambiguous: keep previous behavior
        return f"#{hx[-6:]}"
    if len(hx) == 6:
        return f"#{hx}"
    return None


def _to_int(v: object) -> int | None:
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        vv = v.strip()
        if vv.isdigit():
            try:
                return int(vv)
            except Exception:
                return None
    return None


def _to_float(v: object) -> float | None:
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if fv == fv else None  # NaN guard
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return fv if fv == fv else None
        except Exception:
            return None
    return None


def _normalize_filament_items(print_obj: dict) -> list[dict]:
    """
    Best-effort extraction for slice estimated / runtime filament usage.
    Field names vary between firmwares; we keep a normalized subset + raw for debugging.
    """
    raw_items = print_obj.get("filament")
    if not isinstance(raw_items, list):
        return []

    out: list[dict] = []
    for idx, it in enumerate(raw_items):
        if not isinstance(it, dict):
            continue

        tray_id = (
            _to_int(it.get("tray_id"))
            or _to_int(it.get("tray"))
            or _to_int(it.get("trayId"))
            or _to_int(it.get("ams_tray"))
        )

        material = it.get("type") or it.get("tray_type") or it.get("material")
        material_s = material if isinstance(material, str) and material.strip() else None
        color_hex = _normalize_color_hex(it.get("color") or it.get("tray_color") or it.get("colour"))

        used_len = _to_float(it.get("used") or it.get("used_len") or it.get("used_mm") or it.get("length_used"))
        total_len = _to_float(it.get("total") or it.get("total_len") or it.get("total_mm") or it.get("length_total"))

        used_g = _to_float(
            it.get("used_g")
            or it.get("used_grams")
            or it.get("grams_used")
            or it.get("weight_used")
            or it.get("used_weight")
        )
        total_g = _to_float(
            it.get("total_g")
            or it.get("total_grams")
            or it.get("grams_total")
            or it.get("weight_total")
            or it.get("total_weight")
        )

        gcode = it.get("gcode") or it.get("extruder") or it.get("tool")
        gcode_s = str(gcode).strip() if gcode is not None and str(gcode).strip() else None

        out.append(
            {
                "idx": idx,
                "tray_id": tray_id,
                "type": material_s,
                "color_hex": color_hex,
                "gcode": gcode_s,
                "used_mm": used_len,
                "total_mm": total_len,
                "used_g": used_g,
                "total_g": total_g,
                "raw": it,
            }
        )

    return out


def _hms_to_ecode(attr: object, code: object) -> str | None:
    """把 MQTT 里的 ``{attr, code}`` 整数拼成 8 位 ecode（attr 在前，各 4 位 hex）。

    例：``attr=1795(0x0703)`` + ``code=32786(0x8012)`` → ``"07038012"``，
    该字符串即 Bambu Studio 的 ``hms_*.json`` 码表主键。
    """
    a = _to_int(attr)
    c = _to_int(code)
    if a is None or c is None:
        return None
    return f"{a & 0xFFFF:04X}{c & 0xFFFF:04X}"


def _normalize_hms(print_obj: dict) -> list[dict]:
    """归一化 HMS 故障列表，附带 ecode 与模块号。"""
    raw = print_obj.get("hms")
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ecode = _hms_to_ecode(item.get("attr"), item.get("code"))
        if ecode is None:
            continue
        out.append(
            {
                "attr": _to_int(item.get("attr")),
                "code": _to_int(item.get("code")),
                "ecode": ecode,
                # 前两位为模块号（07=AMS、05=主板、03=运动控制…），用于 3D 故障部件定位
                "module": ecode[:2],
                "action": _to_int(item.get("action")),
                "timestamp": _to_int(item.get("timestamp")),
            }
        )

    # 排序保证签名稳定：固件上报顺序可能抖动
    out.sort(key=lambda x: x["ecode"])
    return out


def _normalize_lights(print_obj: dict) -> dict[str, str]:
    """把 ``lights_report`` 列表压成 ``{node: mode}``。"""
    raw = print_obj.get("lights_report")
    if not isinstance(raw, list):
        return {}

    lights: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        node = item.get("node")
        mode = item.get("mode")
        if isinstance(node, str) and isinstance(mode, str):
            lights[node] = mode
    return lights


def _hms_signature(normalized_data: dict) -> str | None:
    """故障集合的稳定签名；无故障时返回 ``None``（便于区分「清空」）。"""
    hms = normalized_data.get("hms")
    if not isinstance(hms, list) or not hms:
        return None
    return _sha256_hex(orjson.dumps([h["ecode"] for h in hms], option=orjson.OPT_SORT_KEYS))


def _normalize_event_from_payload(payload: dict) -> dict | None:
    # 只关心 print 字段（按 docs/局域网读取方法.md 的描述）
    p = payload.get("print")
    if not isinstance(p, dict):
        return None

    gcode_state = p.get("gcode_state")
    progress = p.get("mc_percent") or p.get("progress") or p.get("mc_print_percent")
    try:
        progress_int = int(progress) if progress is not None else None
    except Exception:
        progress_int = None

    ams = p.get("ams") if isinstance(p.get("ams"), dict) else None
    tray_now_raw = ams.get("tray_now") if isinstance(ams, dict) else None

    trays: list[dict] = []
    if isinstance(ams, dict):
        # Some firmwares report trays directly under `ams.tray`
        if isinstance(ams.get("tray"), list):
            trays.extend([t for t in ams["tray"] if isinstance(t, dict)])
        # More commonly: `ams.ams` is a list of AMS units, each has `tray` list
        if isinstance(ams.get("ams"), list):
            for unit in ams["ams"]:
                if isinstance(unit, dict) and isinstance(unit.get("tray"), list):
                    trays.extend([t for t in unit["tray"] if isinstance(t, dict)])

    tray_now = _to_int(tray_now_raw)

    tray_list = []
    for t in trays:
        # id/tray_now are often strings in payload
        tid = _to_int(t.get("id"))
        if tid is None:
            continue
        tray_list.append(
            {
                "id": tid,
                "type": t.get("tray_type") or t.get("type"),
                "color": t.get("tray_color") or t.get("color"),
                "remain": t.get("remain"),
                # Useful for future auto-mapping / debugging
                "tag_uid": t.get("tag_uid"),
                "tray_uuid": t.get("tray_uuid"),
                "tray_id_name": t.get("tray_id_name"),
            }
        )

    filament_items = _normalize_filament_items(p)

    # 换料过程：tray_tar=目标槽、tray_pre=上次使用的槽（数字孪生换料动画用）
    tray_tar = _to_int(ams.get("tray_tar")) if isinstance(ams, dict) else None
    tray_pre = _to_int(ams.get("tray_pre")) if isinstance(ams, dict) else None

    return {
        # —— 基础状态 ——
        "gcode_state": gcode_state,
        "progress": progress_int,
        "mc_remaining_time": p.get("mc_remaining_time"),
        "gcode_start_time": p.get("gcode_start_time"),
        "gcode_file": p.get("gcode_file"),
        "task_id": p.get("task_id") or p.get("job_id") or p.get("subtask_id"),
        "subtask_id": p.get("subtask_id"),
        "subtask_name": p.get("subtask_name"),
        # —— 温度（孪生：喷嘴/热床/腔体颜色渐变与数值标签）——
        "nozzle_temper": _to_float(p.get("nozzle_temper")),
        "nozzle_target_temper": _to_float(p.get("nozzle_target_temper")),
        "bed_temper": _to_float(p.get("bed_temper")),
        "bed_target_temper": _to_float(p.get("bed_target_temper")),
        "chamber_temper": _to_float(p.get("chamber_temper")),
        # —— 层 / 阶段（孪生：Z 轴高度与动作动画）——
        "layer_num": _to_int(p.get("layer_num")),
        "total_layer_num": _to_int(p.get("total_layer_num")),
        "mc_print_stage": _to_int(p.get("mc_print_stage")),
        "mc_print_sub_stage": _to_int(p.get("mc_print_sub_stage")),
        # —— 风扇 / 灯 / 速度（孪生：扇叶转速、腔灯发光、速度档）——
        "cooling_fan_speed": _to_int(p.get("cooling_fan_speed")),
        "big_fan1_speed": _to_int(p.get("big_fan1_speed")),
        "big_fan2_speed": _to_int(p.get("big_fan2_speed")),
        "heatbreak_fan_speed": _to_int(p.get("heatbreak_fan_speed")),
        "lights": _normalize_lights(p),
        "spd_lvl": _to_int(p.get("spd_lvl")),
        "spd_mag": _to_int(p.get("spd_mag")),
        # —— 故障（孪生：错误弹窗 + 部件红闪）——
        "hms": _normalize_hms(p),
        "print_error": _to_int(p.get("print_error")),
        "fail_reason": p.get("fail_reason") if isinstance(p.get("fail_reason"), str) else None,
        # —— 归零标志 ——
        "home_flag": _to_int(p.get("home_flag")),
        # —— AMS（保留原有结构，补充换料过程字段）——
        "tray_now": tray_now,
        "tray_pre": tray_pre,
        "tray_tar": tray_tar,
        "ams_trays": tray_list,
        "filament": filament_items,
    }


def _derive_event_type(
    gcode_state: str | None,
    last_state: str | None,
    hms_sig: str | None = None,
    last_hms_sig: str | None = None,
) -> str:
    """推导事件类型。

    HMS 故障优先于状态翻转：故障出现时 ``gcode_state`` 可能仍是 RUNNING，
    只靠状态机永远发现不了——而 HMS 才是数字孪生弹窗与部件定位的真正数据源。
    """
    if hms_sig != last_hms_sig:
        return "HmsError" if hms_sig else "HmsCleared"

    # MVP：用 gcode_state 变更推导生命周期
    if last_state != gcode_state:
        running_states = {"RUNNING"}
        ended_states = {"IDLE", "FINISH"}
        failed_states = {"FAILED", "STOPPED", "CANCELED"}

        # Start when entering RUNNING from non-running state
        if gcode_state in running_states and last_state not in running_states:
            return "PrintStarted"
        # End when leaving RUNNING to FINISH/IDLE
        if gcode_state in ended_states and last_state in running_states:
            return "PrintEnded"
        if gcode_state in failed_states:
            return "PrintFailed"
        return "StateChanged"
    return "PrintProgress"


def _ams_signature(normalized_data: dict) -> str:
    """
    Build a stable signature for AMS-related state to avoid over-aggressive de-duplication.

    We intentionally include fields that reflect *physical* tray changes even when progress
    does not move (e.g. user swaps filament, tray becomes empty/filled).
    """
    tray_now = normalized_data.get("tray_now")
    trays = normalized_data.get("ams_trays")
    items: list[dict] = []
    if isinstance(trays, list):
        for t in trays:
            if not isinstance(t, dict):
                continue
            tid = t.get("id")
            try:
                tid_i = int(tid)
            except Exception:
                continue
            items.append(
                {
                    "id": tid_i,
                    "type": t.get("type"),
                    "color": t.get("color"),
                    "remain": t.get("remain"),
                    "tag_uid": t.get("tag_uid"),
                    "tray_uuid": t.get("tray_uuid"),
                    "tray_id_name": t.get("tray_id_name"),
                }
            )
    items.sort(key=lambda x: x.get("id", 0))
    blob = {
        "tray_now": tray_now,
        "trays": items,
    }
    # orjson.dumps is stable with OPT_SORT_KEYS; then hash to a short comparable string.
    return _sha256_hex(orjson.dumps(blob, option=orjson.OPT_SORT_KEYS))


def _filament_signature(normalized_data: dict) -> str:
    """
    Signature for filament usage/estimate fields.
    Ensures we don't drop usage changes when progress is unchanged.
    """
    items = normalized_data.get("filament")
    if not isinstance(items, list):
        items = []
    normalized_items: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        normalized_items.append(
            {
                "idx": it.get("idx"),
                "tray_id": it.get("tray_id"),
                "type": it.get("type"),
                "color_hex": it.get("color_hex"),
                "gcode": it.get("gcode"),
                "used_mm": it.get("used_mm"),
                "total_mm": it.get("total_mm"),
                "used_g": it.get("used_g"),
                "total_g": it.get("total_g"),
            }
        )
    normalized_items.sort(key=lambda x: (x.get("idx") if isinstance(x.get("idx"), int) else 0))
    return _sha256_hex(orjson.dumps({"filament": normalized_items}, option=orjson.OPT_SORT_KEYS))


def _estimate_signature(normalized_data: dict) -> str:
    """
    Signature for gcode-derived estimate fields.
    We must include this in the dedupe rule; otherwise an estimate that arrives later
    (while progress stays the same) could be skipped and never persisted.
    """
    ge = normalized_data.get("gcode_estimate")
    if not isinstance(ge, dict):
        return _sha256_hex(orjson.dumps({"gcode_estimate": None}, option=orjson.OPT_SORT_KEYS))

    # Keep it small + stable.
    total_g = ge.get("total_g")
    try:
        total_g_v = round(float(total_g), 4) if total_g is not None else None
    except Exception:
        total_g_v = None

    blob = {
        "source": ge.get("source"),
        "confidence": ge.get("confidence"),
        "gcode_3mf_name": ge.get("gcode_3mf_name"),
        "member_gcode_path": ge.get("member_gcode_path"),
        "total_g": total_g_v,
        "per_filament_len": ge.get("per_filament_len"),
        "error": ge.get("error"),
    }
    return _sha256_hex(orjson.dumps({"gcode_estimate": blob}, option=orjson.OPT_SORT_KEYS))


def _make_job_key_from_normalized(printer_id: uuid.UUID, normalized_data: dict, occurred_at: datetime) -> str:
    task_id = normalized_data.get("task_id") or normalized_data.get("subtask_id")
    if isinstance(task_id, (int, float)) and task_id:
        return f"{printer_id}:{int(task_id)}"
    if isinstance(task_id, str) and task_id.strip() and task_id.strip() != "0":
        return f"{printer_id}:{task_id.strip()}"
    gcode_start_time = normalized_data.get("gcode_start_time")
    gcode_file = normalized_data.get("gcode_file") or ""
    if isinstance(gcode_start_time, (int, float)) and gcode_start_time > 0:
        return f"{printer_id}:{int(gcode_start_time)}:{gcode_file}"
    return f"{printer_id}:{int(occurred_at.timestamp())}:{gcode_file}"


def _maybe_inject_cached_gcode_estimate(normalized_data: dict, *, est_key: str) -> None:
    est = _GCODE_ESTIMATOR.get_cached(est_key)
    if est is None:
        return

    normalized_data["gcode_estimate"] = est.as_json()

    # Only override `filament` when MQTT doesn't provide it and we have per-filament totals.
    existing = normalized_data.get("filament")
    if (not isinstance(existing, list) or len(existing) == 0) and isinstance(est.per_filament, list) and est.per_filament:
        normalized_data["filament"] = est.per_filament
        # Strict mode: backend must NOT fallback to tray_now if tray_id can't be matched uniquely.
        normalized_data["filament_strict_no_fallback"] = True


def _selftest_ams_dedup() -> None:
    """
    Lightweight regression test for the dedupe rule:
    - progress unchanged + AMS changed => MUST NOT skip normalized_events write
    - progress unchanged + AMS unchanged => MAY skip
    """

    def _payload_with_trays(trays: list[dict]) -> dict:
        return {
            "print": {
                "gcode_state": "RUNNING",
                "mc_percent": 50,
                "gcode_file": "demo.gcode",
                "task_id": 123,
                "ams": {
                    "tray_now": "0",
                    "ams": [
                        {
                            "tray": trays,
                        }
                    ],
                },
            }
        }

    # No AMS field -> normalize to empty trays; signature should still be stable
    p_none = {"print": {"gcode_state": "RUNNING", "mc_percent": 50, "gcode_file": "demo.gcode", "task_id": 123}}
    n_none = _normalize_event_from_payload(p_none)
    assert isinstance(n_none, dict)
    assert n_none.get("progress") == 50
    assert n_none.get("tray_now") is None
    assert isinstance(n_none.get("ams_trays"), list) and len(n_none["ams_trays"]) == 0
    sig_none = _ams_signature(n_none)
    assert sig_none == _ams_signature(n_none)

    # 3 trays (0/1/2)
    p1 = _payload_with_trays(
        [
            {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFF", "remain": 90},
            {"id": "1", "tray_type": "PLA", "tray_color": "FF0000", "remain": 80},
            {"id": "2", "tray_type": "PLA", "tray_color": "00FF00", "remain": 70},
        ]
    )
    n1 = _normalize_event_from_payload(p1)
    assert isinstance(n1, dict)
    assert n1.get("progress") == 50
    assert isinstance(n1.get("ams_trays"), list) and len(n1["ams_trays"]) == 3
    assert any(t.get("id") == 2 for t in n1["ams_trays"])
    sig1 = _ams_signature(n1)
    assert isinstance(sig1, str) and len(sig1) > 0

    # 4th tray appears (id="3" string) while progress stays the same
    p2 = _payload_with_trays(
        [
            {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFF", "remain": 90},
            {"id": "1", "tray_type": "PLA", "tray_color": "FF0000", "remain": 80},
            {"id": "2", "tray_type": "PLA", "tray_color": "00FF00", "remain": 70},
            # remain can be 0~1 fraction in some firmwares; include to ensure signature captures it.
            {"id": "3", "tray_type": "PLA", "tray_color": "0000FF", "remain": 0.6},
        ]
    )
    n2 = _normalize_event_from_payload(p2)
    assert isinstance(n2, dict)
    assert n2.get("progress") == 50
    assert isinstance(n2.get("ams_trays"), list) and len(n2["ams_trays"]) == 4
    assert any(t.get("id") == 3 for t in n2["ams_trays"])
    sig2 = _ams_signature(n2)
    assert sig2 != sig1

    # Simulate dedupe decision with prior state (PrintProgress)
    last_state = "RUNNING"
    last_progress = 50
    last_sig = sig1
    event_type = _derive_event_type(n2.get("gcode_state"), last_state)
    assert event_type == "PrintProgress"

    should_skip_when_changed = event_type == "PrintProgress" and n2.get("progress") == last_progress and sig2 == last_sig
    assert should_skip_when_changed is False

    # Unchanged AMS + unchanged progress => skip is allowed
    should_skip_when_same = event_type == "PrintProgress" and n1.get("progress") == last_progress and _ams_signature(n1) == last_sig
    assert should_skip_when_same is True

    # Filament usage changes while progress stays the same => must NOT be treated as identical.
    p3 = _payload_with_trays(
        [
            {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFF", "remain": 90},
            {"id": "1", "tray_type": "PLA", "tray_color": "FF0000", "remain": 80},
            {"id": "2", "tray_type": "PLA", "tray_color": "00FF00", "remain": 70},
        ]
    )
    p3["print"]["filament"] = [{"tray_id": "0", "total_g": 12.3, "used_g": 0.1}]
    n3 = _normalize_event_from_payload(p3)
    assert isinstance(n3, dict)
    assert _filament_signature(n3) != _filament_signature(n1)


async def ingest_loop(ingest_q: "asyncio.Queue[IngestItem]") -> None:
    # (last_gcode_state, last_progress, last_ams_sig, last_fil_sig, last_est_sig, last_hms_sig)
    state_by_printer: dict[
        uuid.UUID, tuple[str | None, int | None, str | None, str | None, str | None, str | None]
    ] = {}
    # Small cache to avoid decrypting the LAN code for every message.
    # printer_id -> (loaded_at_ts, printer_ip, access_code_plain)
    printer_info_cache: dict[uuid.UUID, tuple[float, str, str]] = {}

    while True:
        item = await ingest_q.get()
        payload_hash = _sha256_hex(item.payload_bytes)

        try:
            payload = orjson.loads(item.payload_bytes)
        except Exception:
            # 无法解析则也存 raw_events（以字符串形式），但 normalized 忽略
            payload = {"_raw": item.payload_bytes.decode("utf-8", errors="replace")}

        # 归一化数据源：优先用 watcher 侧合并后的完整快照（增量报文字段不完整）；
        # 未经过合并（解析失败 / 无 print 字段）时回退为对原始 payload 归一化（旧行为）。
        if not item.merge_applied:
            # 增量被 sequence_id 去重丢弃：只写 raw_events，不产生重复无意义事件
            normalized_data = None
        elif item.merged_payload is not None:
            normalized_data = _normalize_event_from_payload(item.merged_payload)
        elif isinstance(payload, dict):
            normalized_data = _normalize_event_from_payload(payload)
        else:
            normalized_data = None
        if normalized_data is not None and item.merged_payload is not None:
            # 事件模型未新增列（schema 与 backend 对齐，加列需要迁移），标记写入 data_json：
            # 无 schema 变更、对旧消费者无害。
            normalized_data["is_full_snapshot"] = item.is_full_snapshot

        async with async_session_factory() as session:
            raw = RawEvent(
                printer_id=item.printer_id,
                topic=item.topic,
                payload_json=payload if isinstance(payload, dict) else {"_raw": str(payload)},
                payload_hash=payload_hash,
                received_at=item.received_at,
            )
            session.add(raw)
            await session.flush()

            # 更新 printer last_seen/status
            await session.execute(
                update(Printer)
                .where(Printer.id == item.printer_id)
                .values(last_seen=item.received_at, status="online")
            )

            if normalized_data is not None:
                gcode_state = normalized_data.get("gcode_state")
                progress_int = normalized_data.get("progress")

                # G-code estimate: schedule fetch during PREPARE/RUNNING; inject cached result when available.
                try:
                    if isinstance(gcode_state, str) and gcode_state in {"PREPARE", "RUNNING"}:
                        est_key = _make_job_key_from_normalized(item.printer_id, normalized_data, item.received_at)
                        _maybe_inject_cached_gcode_estimate(normalized_data, est_key=est_key)

                        if _GCODE_ESTIMATOR.get_cached(est_key) is None:
                            now = time.time()
                            cached = printer_info_cache.get(item.printer_id)
                            if not cached or (now - float(cached[0])) > 300.0:
                                pr = await session.get(Printer, item.printer_id)
                                if pr and pr.ip and pr.lan_access_code_enc:
                                    lan_code_plain = decrypt_str(settings.app_secret_key, pr.lan_access_code_enc)
                                    printer_info_cache[item.printer_id] = (now, str(pr.ip), str(lan_code_plain))
                                    cached = printer_info_cache[item.printer_id]

                            if cached:
                                _loaded_at, ip, lan_code_plain = cached
                                await _GCODE_ESTIMATOR.maybe_schedule(
                                    key=est_key,
                                    printer_ip=ip,
                                    access_code=lan_code_plain,
                                    subtask_name=normalized_data.get("subtask_name") if isinstance(normalized_data.get("subtask_name"), str) else None,
                                    gcode_file=normalized_data.get("gcode_file") if isinstance(normalized_data.get("gcode_file"), str) else None,
                                )
                except Exception:
                    # Never break ingestion due to estimator issues.
                    pass

                ams_sig = _ams_signature(normalized_data)
                fil_sig = _filament_signature(normalized_data)
                est_sig = _estimate_signature(normalized_data)
                hms_sig = _hms_signature(normalized_data)

                last_state, last_progress, last_ams_sig, last_fil_sig, last_est_sig, last_hms_sig = (
                    state_by_printer.get(item.printer_id, (None, None, None, None, None, None))
                )
                event_type = _derive_event_type(gcode_state, last_state, hms_sig, last_hms_sig)

                # 降噪：只有在 *进度不变* 且 *AMS 也不变* 时才跳过写入 normalized_events（raw_events 仍保留）。
                # 这样可以保证“换料/空槽变化（但进度不动）”也会生成新事件，驱动前端更新。
                if (
                    event_type == "PrintProgress"
                    and progress_int == last_progress
                    and ams_sig == last_ams_sig
                    and fil_sig == last_fil_sig
                    and est_sig == last_est_sig
                ):
                    await session.commit()
                    continue

                state_by_printer[item.printer_id] = (
                    gcode_state,
                    progress_int,
                    ams_sig,
                    fil_sig,
                    est_sig,
                    hms_sig,
                )

                ev = {
                    "event_id": _event_id_for_payload(item.printer_id, payload_hash),
                    "printer_id": item.printer_id,
                    "type": event_type,
                    "occurred_at": item.received_at,
                    "data_json": normalized_data,
                    "raw_event_id": raw.id,
                }
                stmt = insert(NormalizedEvent).values(**ev).on_conflict_do_nothing(index_elements=["event_id"])
                await session.execute(stmt)

            await session.commit()


async def main() -> None:
    ingest_q: asyncio.Queue[IngestItem] = asyncio.Queue(maxsize=2000)

    # SQLite 模式下先确保建表（幂等；PG 模式为 no-op，表由 alembic 创建）。
    # 失败不阻塞启动：backend 的 init_db 也会建表，任一成功即可。
    try:
        from collector.db.session import init_db

        await init_db()
    except Exception:
        logger.warning("init_db failed; assuming backend will create tables")

    # DB/迁移可能尚未就绪：允许重试
    try:
        async with async_session_factory() as session:
            printers = (await session.execute(select(Printer))).scalars().all()
        logger.info("printers loaded on startup: %d", len(printers))
        if not printers:
            # 新库的正常状态：watcher 循环会周期性重查，无需告警
            logger.info("no printers found in DB yet; collector will retry periodically")
    except Exception:
        logger.warning("db not ready yet; will retry loading printers")

    loop = asyncio.get_running_loop()
    watchers: dict[uuid.UUID, PrinterWatcher] = {}
    last_fp = ""

    async def _supervise() -> None:
        nonlocal last_fp, watchers
        while True:
            try:
                cloud = await load_cloud_mqtt()
                async with async_session_factory() as session:
                    printers_local = (await session.execute(select(Printer))).scalars().all()
            except Exception:
                logger.warning("db not ready yet; will retry loading printers")
                await asyncio.sleep(5)
                continue

            token_mark = cloud.fingerprint if cloud else ""
            fp = "|".join(
                f"{p.id}:{p.serial}:{p.ip}:{p.lan_access_code_enc}:{token_mark}" for p in printers_local
            )
            if fp != last_fp:
                for watcher in watchers.values():
                    watcher.stop()
                watchers = {}
                for p in printers_local:
                    try:
                        lan_code_plain = decrypt_str(settings.app_secret_key, p.lan_access_code_enc) if p.lan_access_code_enc else ""
                    except ValueError:
                        lan_code_plain = ""
                    watcher = PrinterWatcher(
                        loop=loop,
                        ingest_q=ingest_q,
                        printer=p,
                        lan_code_plain=lan_code_plain,
                        cloud=cloud,
                    )
                    watcher.start_in_thread()
                    watchers[p.id] = watcher
                last_fp = fp
                logger.info("watchers running: %d cloud=%s", len(watchers), bool(cloud))
            await asyncio.sleep(15)

    await asyncio.gather(_supervise(), ingest_loop(ingest_q))


if __name__ == "__main__":
    # Allow running a quick regression test without any DB/mqtt dependency:
    #   COLLECTOR_SELFTEST=1 python -m collector.main
    if (__import__("os").getenv("COLLECTOR_SELFTEST") or "").strip() in {"1", "true", "TRUE", "yes", "YES"}:
        _selftest_ams_dedup()
        print("collector selftest OK")
    else:
        asyncio.run(main())


