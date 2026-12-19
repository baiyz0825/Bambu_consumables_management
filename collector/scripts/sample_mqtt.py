"""T0-2 真机遥测采样脚本：连接拓竹 LAN MQTT，订阅 report 并发 pushall，落盘 JSONL。

用法（在 collector/ 目录下）：
  python scripts/sample_mqtt.py                          # 用配置中的第一台打印机，采 60 秒
  python scripts/sample_mqtt.py --duration 120 --out samples/mqtt_sample.jsonl
  python scripts/sample_mqtt.py --printer <serial 或别名>  # 指定打印机
  python scripts/sample_mqtt.py --host <IP> --serial <SERIAL> --access-code <code>
                                                          # 跳过数据库，直连指定打印机

配置来源（优先级：CLI 参数 > 数据库 printers 表）：
- 数据库默认与 collector 共享（settings.database_url，可用 --db 覆盖）；
- LAN access code 在库里为 Fernet 加密（lan_access_code_enc），用 settings.app_secret_key 解密；
- access code 不会被打印到任何输出；serial 与 IP 在控制台摘要中脱敏。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

# 允许 `python scripts/sample_mqtt.py` 直接运行：把 collector/ 加入 sys.path 以导入 collector 包
_HERE = Path(__file__).resolve()
_COLLECTOR_ROOT = _HERE.parent.parent
if str(_COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_COLLECTOR_ROOT))

from collector.core.config import settings  # noqa: E402
from collector.core.crypto import decrypt_str  # noqa: E402


def _utc_ts() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _mask_serial(serial: str) -> str:
    s = serial or "?"
    if len(s) <= 6:
        return s[:2] + "****"
    return s[:4] + "****" + s[-2:]


def _mask_ip(ip: str) -> str:
    parts = (ip or "?").split(".")
    if len(parts) == 4:
        return ".".join(parts[:2] + ["*", "*"])
    return "*.*.*.*"


def _to_int(v: Any) -> int | None:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str):
        try:
            return int(float(v.strip()))
        except Exception:
            return None
    return None


async def _load_printers_from_db(db_url: str) -> list[dict[str, str]]:
    """从 printers 表读取打印机配置（含解密后的 LAN code，仅在内存中流转）。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.ext.asyncio import AsyncSession

    from collector.db.models.printer import Printer

    engine = create_async_engine(db_url)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    out: list[dict[str, str]] = []
    async with factory() as session:
        rows = (await session.execute(select(Printer))).scalars().all()
        for p in rows:
            code = ""
            if p.lan_access_code_enc:
                try:
                    code = decrypt_str(settings.app_secret_key, p.lan_access_code_enc)
                except ValueError:
                    code = ""
            out.append(
                {
                    "serial": p.serial or "",
                    "ip": (p.ip or "").strip(),
                    "alias": p.alias or "",
                    "model": p.model or "",
                    "access_code": code,
                }
            )
    await engine.dispose()
    return out


class Sampler:
    def __init__(self, *, host: str, serial: str, access_code: str, out_path: Path, duration: float) -> None:
        self.host = host
        self.serial = serial
        self.access_code = access_code
        self.out_path = out_path
        self.duration = duration
        self.topic_report = f"device/{serial}/report"
        self.topic_request = f"device/{serial}/request"
        self.connected = threading.Event()
        self.connect_fail: str = ""
        self.count = 0
        self.f = out_path.open("a", encoding="utf-8", buffering=1)

    # ---- paho callbacks (Callback API v2) ----
    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        ok_check = getattr(reason_code, "is_failure", None)
        failed = bool(ok_check) if ok_check is not None else str(reason_code) not in {"0", "Success"}
        if failed:
            self.connect_fail = f"MQTT 认证/连接被拒: reason={reason_code}"
            print(f"[{_utc_ts()}] connect FAILED: {self.connect_fail}")
            client.disconnect()
            return
        print(f"[{_utc_ts()}] connected: {_mask_ip(self.host)}:8883 serial={_mask_serial(self.serial)} reason={reason_code}")
        client.subscribe(self.topic_report, qos=0)
        # 请求全量快照（与 collector/main.py 保持一致的 pushall 形态）
        client.publish(
            self.topic_request,
            json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}),
        )
        print(f"[{_utc_ts()}] subscribed {self.topic_report} + pushall sent -> {self.topic_request}")
        self.connected.set()

    def _on_connect_fail(self, client: mqtt.Client, userdata: Any) -> None:
        self.connect_fail = "TCP/TLS 连接失败（打印机不在线或 IP 不可达）"
        print(f"[{_utc_ts()}] connect FAILED: {self.connect_fail}")

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: Any = None,
        reason_code: Any = None,
        properties: Any = None,
    ) -> None:
        if not self.connected.is_set() or self.connect_fail:
            return  # 连接失败路径不刷屏
        print(f"[{_utc_ts()}] disconnected: reason={reason_code}")

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except Exception:
            payload = {"_raw": msg.payload.decode("utf-8", errors="replace")}
        self.count += 1
        self.f.write(json.dumps({"ts": _utc_ts(), "topic": msg.topic, "payload": payload}, ensure_ascii=False) + "\n")

    # ---- 主流程 ----
    def run(self) -> dict[str, Any]:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.username_pw_set("bblp", self.access_code)
        if settings.allow_insecure_mqtt_tls:
            client.tls_set(tls_version=ssl.PROTOCOL_TLS, cert_reqs=ssl.CERT_NONE)
            client.tls_insecure_set(True)
        else:
            client.tls_set(tls_version=ssl.PROTOCOL_TLS)

        print(f"[{_utc_ts()}] connecting {_mask_ip(self.host)}:8883 (TLS, user=bblp, code=***) ...")
        try:
            client.connect(self.host, 8883, keepalive=60)
        except Exception as e:
            self.connect_fail = f"connect() 异常: {type(e).__name__}: {e}"
            print(f"[{_utc_ts()}] connect FAILED: {self.connect_fail}")
            self.f.close()
            return {"ok": False, "error": self.connect_fail, "count": 0}
        client.loop_start()

        deadline = time.time() + self.duration
        while time.time() < deadline and self.connect_fail == "":
            time.sleep(0.2)
        try:
            client.disconnect()
            client.loop_stop()
        except Exception:
            pass
        self.f.close()

        if self.connect_fail:
            return {"ok": False, "error": self.connect_fail, "count": self.count}
        return {"ok": True, "count": self.count}


def _summarize(out_path: Path, serial_masked: str) -> dict[str, Any]:
    """从 JSONL 统计关键字段（摘要只含脱敏后的 serial/IP）。"""
    stats: dict[str, Any] = {
        "total": 0,
        "msg0": 0,
        "msg1": 0,
        "gcode_state": {},
        "layer": set(),
        "total_layer": set(),
        "mc_print_stage": set(),
        "stg_cur": set(),
        "mc_print_sub_stage": set(),
        "nozzle": set(),
        "nozzle_target": set(),
        "bed": set(),
        "bed_target": set(),
        "tray_now": set(),
        "tray_tar": set(),
        "tray_pre": set(),
        "lights": set(),
        "hms_count": 0,
        "ams_units": 0,
        "ams_trays": 0,
        "printer_model": set(),
        "home_flag": set(),
        "cooling_fan": set(),
        "heatbreak_fan": set(),
    }

    def _add(key: str, v: Any) -> None:
        if v is not None:
            stats[key].add(str(v))

    with out_path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            p = rec.get("payload")
            if not isinstance(p, dict):
                continue
            pr = p.get("print") if isinstance(p.get("print"), dict) else None
            stats["total"] += 1
            msgv = _to_int(pr.get("msg")) if pr is not None else None
            if msgv is None:
                msgv = _to_int(p.get("msg"))
            if msgv == 0:
                stats["msg0"] += 1
            elif msgv == 1:
                stats["msg1"] += 1
            if pr is None:
                continue
            gs = pr.get("gcode_state")
            if gs is not None:
                stats["gcode_state"][str(gs)] = stats["gcode_state"].get(str(gs), 0) + 1
            _add("layer", pr.get("layer_num"))
            _add("total_layer", pr.get("total_layer_num"))
            _add("mc_print_stage", pr.get("mc_print_stage"))
            _add("stg_cur", pr.get("stg_cur"))
            _add("mc_print_sub_stage", pr.get("mc_print_sub_stage"))
            _add("nozzle", pr.get("nozzle_temper"))
            _add("nozzle_target", pr.get("nozzle_target_temper"))
            _add("bed", pr.get("bed_temper"))
            _add("bed_target", pr.get("bed_target_temper"))
            _add("home_flag", pr.get("home_flag"))
            _add("cooling_fan", pr.get("cooling_fan_speed"))
            _add("heatbreak_fan", pr.get("heatbreak_fan_speed"))
            pd = pr.get("printer") if isinstance(pr.get("printer"), dict) else {}
            if pd.get("model"):
                stats["printer_model"].add(str(pd.get("model")))
            ams = pr.get("ams") if isinstance(pr.get("ams"), dict) else {}
            for k, key in (("tray_now", "tray_now"), ("tray_tar", "tray_tar"), ("tray_pre", "tray_pre")):
                _add(key, ams.get(k))
            lights = pr.get("lights_report")
            if isinstance(lights, list):
                for it in lights:
                    if isinstance(it, dict):
                        stats["lights"].add(f"{it.get('node')}={it.get('mode')}")
            hms = pr.get("hms")
            if isinstance(hms, list) and hms:
                stats["hms_count"] += len(hms)
            if isinstance(ams.get("ams"), list):
                stats["ams_units"] = max(stats["ams_units"], len(ams["ams"]))
                n_trays = sum(len(u.get("tray") or []) for u in ams["ams"] if isinstance(u, dict))
                stats["ams_trays"] = max(stats["ams_trays"], n_trays)

    # set -> sorted list 便于打印
    for k in ("layer", "total_layer", "mc_print_stage", "stg_cur", "mc_print_sub_stage", "nozzle", "nozzle_target",
              "bed", "bed_target", "tray_now", "tray_tar", "tray_pre", "lights", "home_flag", "cooling_fan",
              "heatbreak_fan", "printer_model"):
        stats[k] = sorted(stats[k])
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="拓竹 LAN MQTT 遥测采样（T0-2）")
    ap.add_argument("--duration", type=float, default=60.0, help="采样时长秒（默认 60）")
    ap.add_argument("--out", default="collector/samples/mqtt_sample.jsonl", help="JSONL 输出路径")
    ap.add_argument("--printer", default="", help="serial 或别名；默认取配置中的第一台")
    ap.add_argument("--db", default="", help="SQLite/PG 连接串；默认用 collector 配置（相对 CWD）")
    ap.add_argument("--host", default="", help="跳过数据库直连：打印机 IP")
    ap.add_argument("--serial", default="", help="跳过数据库直连：serial")
    ap.add_argument("--access-code", default="", help="跳过数据库直连：LAN access code（不会被打印）")
    args = ap.parse_args()

    host = args.host.strip()
    serial = args.serial.strip()
    access_code = args.access_code

    if not (host and serial and access_code):
        db_url = args.db.strip() or settings.database_url
        try:
            printers = asyncio.run(_load_printers_from_db(db_url))
        except Exception as e:
            print(f"[{_utc_ts()}] 读取打印机配置失败: {type(e).__name__}: {e}")
            return 1
        if not printers:
            print(f"[{_utc_ts()}] 配置（{db_url}）中没有任何打印机，无法确定采样目标。可用 --host/--serial/--access-code 直连。")
            return 1
        picked = None
        want = args.printer.strip()
        if want:
            for p in printers:
                if want in (p["serial"], p["alias"]):
                    picked = p
                    break
            if picked is None:
                print(f"[{_utc_ts()}] 未找到 serial/别名匹配「{want}」的打印机；已有: {[_mask_serial(p['serial']) for p in printers]}")
                return 1
        else:
            picked = printers[0]
        host = host or picked["ip"]
        serial = serial or picked["serial"]
        access_code = access_code or picked["access_code"]
        if picked["model"]:
            print(f"[{_utc_ts()}] 机型(来自配置): {picked['model']}")

    if not host or not serial or not access_code:
        print(f"[{_utc_ts()}] 配置不完整：缺少 IP / serial / LAN access code（IP={_mask_ip(host)}, serial={_mask_serial(serial)}）")
        return 1

    out_path = Path(args.out)
    os.makedirs(out_path.parent, exist_ok=True)

    sampler = Sampler(host=host, serial=serial, access_code=access_code, out_path=out_path, duration=args.duration)
    result = sampler.run()

    if not result["ok"]:
        print(f"[{_utc_ts()}] 采样失败: {result['error']}（共收到 {result['count']} 条）")
        return 1

    stats = _summarize(out_path, _mask_serial(serial))
    print()
    print("===== 采样摘要（serial/IP 已脱敏） =====")
    print(f"serial={_mask_serial(serial)}  ip={_mask_ip(host)}  时长={args.duration}s  输出={out_path}")
    print(f"收到条数: {stats['total']}  (msg==0 全量: {stats['msg0']}  msg==1 增量: {stats['msg1']})")
    print(f"gcode_state 分布: {stats['gcode_state'] or '（无）'}")
    print(f"layer_num: {stats['layer'] or '—'}  total_layer_num: {stats['total_layer'] or '—'}")
    print(f"mc_print_stage: {stats['mc_print_stage'] or '—'}  mc_print_sub_stage: {stats['mc_print_sub_stage'] or '—'}  stg_cur: {stats['stg_cur'] or '—'}")
    print(f"home_flag: {stats['home_flag'] or '—'}")
    print(f"nozzle_temper: {stats['nozzle'] or '—'} (target {stats['nozzle_target'] or '—'})")
    print(f"bed_temper: {stats['bed'] or '—'} (target {stats['bed_target'] or '—'})")
    print(f"cooling_fan_speed: {stats['cooling_fan'] or '—'}  heatbreak_fan_speed: {stats['heatbreak_fan'] or '—'}")
    print(f"tray_now: {stats['tray_now'] or '—'}  tray_tar: {stats['tray_tar'] or '—'}  tray_pre: {stats['tray_pre'] or '—'}")
    print(f"lights_report: {stats['lights'] or '—'}")
    print(f"hms 条目数: {stats['hms_count']}")
    print(f"AMS 单元数: {stats['ams_units']}  托盘数(峰值): {stats['ams_trays']}")
    print(f"printer.model: {stats['printer_model'] or '—'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
