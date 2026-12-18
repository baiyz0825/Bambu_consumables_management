"""打印机控制 API（暂停/恢复/停止、速度、灯光、G-code、运动、AMS、校准）。

分层说明：

- **协议层** 在 ``app.services.bambu_protocol``：只有载荷构造、MQTT 发布与
  安全校验，零数据库依赖；
- **本文件** 只做「取打印机 → 解密凭证 → 安全检查 → 发布 → 错误映射」，
  不重复实现任何协议细节。

错误码约定（为什么这么分）：

- ``404`` 打印机不存在；``400`` 凭证解不开 / G-code 未通过白名单或温度校验
  （都属于**请求方可以自己修正**的问题）；``400`` 还包括确认码非法 / 过期 /
  已使用 / 与当前请求参数不匹配（T4-3a 两阶段确认）；
- ``409`` 打印机正在打印，运动类命令被状态锁拒绝（冲突，不是参数错）；
  温度/状态类预检（如冷挤出保护、打印中校准）同样 409；
- ``422`` 预检发现「做了也没意义」：如已终态时停止/恢复、非法 AMS 槽位；
- ``502`` 打印机 MQTT 不可达 / 发布超时：服务端自身没错，错在**上游设备**，
  语义上就是 Bad Gateway；此时响应体仍是 ``{"accepted": false, "detail": ...}``，
  便于前端统一处理（不塞进 HTTPException 的 ``detail`` 里套一层）。

三条安全红线全部在这里落地（不只写注释）：红线 1 见
:func:`_ensure_motion_allowed_state`（对 /move /home /extrude 及高危运动
G-code 生效），红线 2/3 见 ``bambu_protocol.validate_gcode``（由
:func:`send_gcode` 端点调用）。

T4-3b 两阶段确认：破坏性动作（停止 / 续打 / AMS 换料与进退料 / 校准 /
运动类 / 高危 G-code）首调**不执行**，返回 ``require_confirm`` + HMAC 确认码 +
中文影响说明；带码二次调用先预检再执行，见 :func:`_confirm_gate` 与各
``_preflight_*``。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Final, Literal, Mapping
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.config import settings
from app.core.crypto import decrypt_str
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.services.bambu_protocol import (
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_MOVE_SPEED_MM_MIN,
    BambuCommands,
    BambuTarget,
    ControlError,
    InvalidCommandError,
    publish_command,
    validate_gcode,
)
from app.services.confirm_token import (
    ConfirmTokenError,
    consume_token,
    issue_confirm_token,
    token_is_used,
    verify_confirm_token,
)

logger = logging.getLogger(__name__)

#: 操作审计（T4-3c）：不落库、不加迁移，用标准 logging 输出结构化行。
#: 只记录 printer_id（脱敏前 8 位）/ action / 参数摘要 / 结果 / 时间（asctime），
#: **绝不打印 LAN access code**（它也从不进入本模块的任何参数）。
audit = logging.getLogger("audit.control")

router = APIRouter(prefix="/printers", tags=["controls"])

#: 打印中状态：处于这些状态时一律拒绝运动控制（撞件风险）。
#: ``PREPARE`` 也算「忙」——预热/调平阶段喷头随时会动。
MOTION_BLOCKING_STATES: Final[frozenset[str]] = frozenset({"RUNNING", "PREPARE"})

#: 「没有可恢复任务」的终态：处于这些状态时停止/恢复没有意义
_PRINT_DONE_STATES: Final[frozenset[str]] = frozenset({"IDLE", "FINISH", "FINISHED", "FAILED"})

#: G-code 白名单中的**运动类**高危指令（会立即带动机器运动）
_GCODE_MOTION_COMMANDS: Final[frozenset[str]] = frozenset({"G28", "G0", "G1"})

#: G-code 白名单中的**状态类**高危指令（重置坐标系/挤出模式，打印中执行会破坏任务）
_GCODE_STATE_COMMANDS: Final[frozenset[str]] = frozenset({"G90", "G91", "G92", "M82", "M83"})

#: G-code 白名单中的**温度类**高危指令（立即改变目标温度）
_GCODE_TEMP_COMMANDS: Final[frozenset[str]] = frozenset({"M104", "M140"})

#: G-code 白名单中的低危指令：直通执行，不走两阶段确认
_GCODE_PASSTHROUGH_COMMANDS: Final[frozenset[str]] = frozenset({"M106", "M107", "M117", "M220", "M221", "M900"})

#: 两阶段确认覆盖的破坏性动作键（T4-3b）。本项目后端当前**没有**删文件 /
#: 启动打印 / 跳过对象端点（controls 只有控制类端点），故清单为：
#: 停止打印、续打、AMS 换料、AMS 进退料确认、校准、轴移动、回零、挤出/回抽、
#: 高危 G-code（温度 / 运动 / 坐标状态类）。
CONFIRMABLE_ACTIONS: Final[frozenset[str]] = frozenset(
    {"stop", "resume", "ams_change", "ams_control", "calibrate", "move", "home", "extrude", "gcode"}
)

#: 挤出 / 回抽的喷嘴最低温度（℃）：低于此值视为「未加热」，固件冷挤出保护会拒绝
EXTRUDE_MIN_NOZZLE_TEMP_C: Final[float] = 150.0


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------


class SpeedIn(BaseModel):
    """速度档位。"""

    level: int = Field(ge=1, le=4, description="1=静音 2=标准 3=运动 4=狂暴")


class LedIn(BaseModel):
    """灯光控制。"""

    node: Literal["chamber_light", "work_light"] = Field(default="chamber_light", description="腔灯 / 工作灯")
    mode: Literal["on", "off", "flashing"] = Field(default="on", description="常亮 / 关闭 / 闪烁")


class ConfirmIn(BaseModel):
    """两阶段确认码载体（原本无请求体的破坏性端点用，如停止 / 恢复打印）。"""

    confirm_token: str | None = Field(default=None, max_length=200, description="二次调用携带的确认码")


def _confirm_field() -> Any:
    """共享的 ``confirm_token`` 字段定义（避免每个模型重复描述）。"""
    return Field(default=None, max_length=200, description="二次调用携带的确认码")


class GcodeIn(BaseModel):
    """单行 G-code（走后端白名单）。"""

    line: str = Field(min_length=1, max_length=200, description="单行指令，如 M104 S200")
    confirm_token: str | None = _confirm_field()


class MoveIn(BaseModel):
    """单轴相对移动。"""

    axis: Literal["X", "Y", "Z"] = Field(description="运动轴")
    distance: float = Field(description="相对位移（mm），正负表示方向")
    speed: float | None = Field(default=None, description="进给速度 mm/min，缺省 3000")
    confirm_token: str | None = _confirm_field()


class HomeIn(BaseModel):
    """回零。"""

    axes: str = Field(default="XYZ", pattern=r"^[XYZxyz]{1,3}$", description="需要回零的轴，缺省 XYZ")
    confirm_token: str | None = _confirm_field()


class ExtrudeIn(BaseModel):
    """挤出 / 回抽。"""

    distance: float = Field(description="正数进料、负数退料（mm）")
    confirm_token: str | None = _confirm_field()


class CalibrateIn(BaseModel):
    """校准位掩码。"""

    bitmask: int = Field(ge=1, le=15, description="1=调平 2=震动 4=流量 8=电机噪音，按位或")
    confirm_token: str | None = _confirm_field()


class AmsChangeIn(BaseModel):
    """AMS 换料。"""

    target: int = Field(ge=0, le=255, description="槽位号，0-3 为 AMS，254/255 为外挂料盘")
    confirm_token: str | None = _confirm_field()


class AmsControlIn(BaseModel):
    """AMS 进料/退料确认。"""

    action: Literal["resume", "done"] = Field(description="resume=继续 / done=完成")
    confirm_token: str | None = _confirm_field()


class OptionIn(BaseModel):
    """打印机选项位掩码（A1 专属，如提示音）。"""

    bitmask: int = Field(ge=0, le=255)


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


async def _load_printer(printer_id: UUID, db: AsyncSession) -> Printer:
    """按主键取打印机行，不存在则 404。"""
    printer = await db.get(Printer, printer_id)
    if printer is None:
        raise HTTPException(status_code=404, detail="打印机不存在，请先在设备列表中添加")
    return printer


def _resolve_access_code(printer: Printer) -> str:
    """解密 LAN Access Code。

    密文与当前 ``app_secret_key`` 不匹配时（换过密钥 / 手改过库）
    ``decrypt_str`` 会抛 ``ValueError``；这里转成 400 并提示重新录入，
    而不是抛 500 让人以为是服务端 bug。
    """
    try:
        return decrypt_str(settings.app_secret_key, printer.lan_access_code_enc)
    except ValueError as exc:
        logger.warning("打印机凭证解密失败 printer_id=%s serial=%s", printer.id, printer.serial)
        raise HTTPException(
            status_code=400,
            detail="LAN Access Code 解密失败，请在打印机屏幕上重新查看并录入",
        ) from exc


def _build_target(printer: Printer) -> BambuTarget:
    """组装协议层连接参数（端口 / 超时都用协议层的默认值）。"""
    return BambuTarget(
        host=printer.ip,
        serial=printer.serial,
        access_code=_resolve_access_code(printer),
    )


def _state_of(data: Any) -> str:
    """从事件 ``data_json`` 中取出 ``gcode_state``（大写）。

    兼容两种落库形态：扁平（``gcode_state`` 在顶层，与
    ``/printers/{id}/latest-report`` 的返回一致）与嵌套（``print.gcode_state``）。
    """
    if not isinstance(data, dict):
        return ""
    nested = data.get("print")
    raw = data.get("gcode_state") or (nested.get("gcode_state") if isinstance(nested, dict) else None)
    return str(raw or "").upper()


async def _latest_event(printer_id: UUID, db: AsyncSession) -> NormalizedEvent | None:
    """取该打印机最新一条归一化事件（状态锁与预检共用）。"""
    return (
        await db.execute(
            select(NormalizedEvent)
            .where(NormalizedEvent.printer_id == printer_id)
            .order_by(NormalizedEvent.occurred_at.desc(), NormalizedEvent.id.desc())
            .limit(1)
        )
    ).scalars().first()


def _ensure_motion_allowed_state(state: str) -> None:
    """**红线 1 的判定核心**：处于忙碌状态则 409。"""
    if state in MOTION_BLOCKING_STATES:
        raise HTTPException(
            status_code=409,
            detail=f"打印中禁止运动控制，避免撞件（当前状态：{state}）",
        )


async def _ensure_motion_allowed(printer_id: UUID, db: AsyncSession) -> None:
    """**红线 1：运动类状态锁。**

    读取该打印机最新一条 ``normalized_events``，若 ``data_json.gcode_state``
    为 ``RUNNING`` / ``PREPARE`` 则 409 拒绝。没有历史事件时放行（新装的机器
    还没有上报，不该被永久锁死），真正的安全性由固件兜底。
    """
    event = await _latest_event(printer_id, db)
    if event is None:
        return
    _ensure_motion_allowed_state(_state_of(event.data_json))


async def _send(
    target: BambuTarget,
    payload: dict[str, Any],
    *,
    action: str,
    timeout: float = DEFAULT_COMMAND_TIMEOUT_S,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any] | JSONResponse:
    """把载荷发到打印机，成功返回 ``accepted``，传输失败返回 502。

    paho 的连接/发布是阻塞调用，放到线程池执行，避免卡住事件循环。
    ``extra`` 会合并进成功响应（T4-3c 的 ``hint`` / ``warning`` 字段）。
    """
    try:
        result = await asyncio.to_thread(publish_command, target, payload, timeout=timeout)
    except ControlError as exc:
        logger.warning(
            "控制命令下发失败 printer=%s action=%s code=%s err=%s",
            target.serial,
            action,
            exc.code,
            exc,
        )
        return JSONResponse(
            status_code=502,
            content={"accepted": False, "detail": f"{action}失败：{exc}"},
        )

    body: dict[str, Any] = {
        "accepted": True,
        "detail": f"{action}命令已下发：{result.command}（{result.topic}，耗时 {result.elapsed_ms} ms）",
    }
    if extra:
        body.update(extra)
    return body


def _guard(call: Any) -> dict[str, Any]:
    """把协议层的参数校验异常转成 400（参数类错误不该冒到 502）。"""
    try:
        return call()
    except InvalidCommandError as exc:
        raise HTTPException(status_code=400, detail=f"命令参数不合法：{exc}") from exc


# ---------------------------------------------------------------------------
# 两阶段确认（T4-3a / T4-3b）：首调返回影响说明 + 确认码，带码二次调用才执行
# ---------------------------------------------------------------------------


def _pid(printer: Printer) -> str:
    """脱敏的打印机标识（审计日志用）：UUID 前 8 位。"""
    return str(printer.id)[:8]


def _params_summary(params: Mapping[str, Any]) -> str:
    """参数摘要（审计日志 / 确认码绑定口径一致）：紧凑 JSON，超长截断。"""
    try:
        text = json.dumps(dict(sorted(params.items())), ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:  # noqa: BLE001 - 摘要绝不影响主流程
        text = str(sorted(params.items()))
    return text if len(text) <= 160 else f"{text[:157]}..."


def _confirm_gate(
    printer: Printer,
    action_key: str,
    params: Mapping[str, Any],
    confirm_token: str | None,
    *,
    impact: str,
    would: Mapping[str, Any],
    hint: str | None = None,
) -> dict[str, Any] | None:
    """破坏性动作的两阶段闸门。

    - 首调（无确认码）：**不执行**，返回 ``require_confirm`` 响应体——
      含 HMAC 确认码（绑定 printer + action + 参数摘要 + TTL）、中文影响
      说明 ``impact``、执行内容预览 ``would_*`` 字段与提示 ``hint``；
    - 带码二次调用：校验绑定 / TTL / 重放，失败一律 400（中文原因）；
      校验通过返回 ``None``，调用方继续做**预检**后执行。确认码只有在
      执行成功后才消费（预检拒绝不烧码，用户排除状态后可用原码重试）。
    """
    if confirm_token is None or not confirm_token.strip():
        token = issue_confirm_token(printer.id, action_key, params)
        audit.info(
            "printer=%s action=%s params=%s result=require_confirm",
            _pid(printer),
            action_key,
            _params_summary(params),
        )
        body: dict[str, Any] = {
            "require_confirm": True,
            "confirm_token": token,
            "action": action_key,
            "impact": impact,
            **would,
        }
        if hint:
            body["hint"] = hint
        return body

    try:
        verify_confirm_token(confirm_token, printer.id, action_key, params)
        if token_is_used(confirm_token):
            raise ConfirmTokenError("used", "该确认码已被使用（重放），请重新发起操作")
    except ConfirmTokenError as exc:
        audit.info(
            "printer=%s action=%s params=%s result=token_rejected reason=%s",
            _pid(printer),
            action_key,
            _params_summary(params),
            exc.reason,
        )
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return None


def _finalize(
    printer: Printer,
    action_key: str,
    params: Mapping[str, Any],
    result: dict[str, Any] | JSONResponse,
    *,
    confirm_token: str | None = None,
    hint: str | None = None,
    warning: str | None = None,
) -> dict[str, Any] | JSONResponse:
    """执行收尾：消费确认码（仅成功时）、写审计、附加 hint / warning。"""
    if isinstance(result, JSONResponse):
        audit.info(
            "printer=%s action=%s params=%s result=transport_failed",
            _pid(printer),
            action_key,
            _params_summary(params),
        )
        return result

    if confirm_token:
        consume_token(confirm_token)
    extra: dict[str, Any] = {}
    if hint:
        extra["hint"] = hint
    if warning:
        extra["warning"] = warning
    result.update(extra)
    audit.info(
        "printer=%s action=%s params=%s result=accepted",
        _pid(printer),
        action_key,
        _params_summary(params),
    )
    return result


def _preflight_reject(printer: Printer, action_key: str, status: int, message: str) -> Any:
    """预检拒绝：写审计后抛 409 / 422（**不消费**确认码，可原地重试）。"""
    audit.info(
        "printer=%s action=%s result=preflight_rejected status=%s",
        _pid(printer),
        action_key,
        status,
    )
    raise HTTPException(status_code=status, detail=message)


def _no_report_warning(event: NormalizedEvent | None) -> str | None:
    """没有历史上报时给一个诚实的 warning：预检的状态判断是缺省放行的。"""
    return None if event is not None else "未获取到打印机状态上报，命令仍将下发（无效命令由固件自行忽略）"


def _calib_items(bitmask: int) -> str:
    labels = {1: "调平", 2: "震动补偿", 4: "流量", 8: "电机噪音"}
    parts = [label for bit, label in labels.items() if bitmask & bit]
    return " / ".join(parts) if parts else f"bitmask={bitmask}"


def _impact_for(action_key: str, params: Mapping[str, Any]) -> str:
    """中文影响说明（T4-3b）：首调 ``impact`` 字段，前端直接展示。"""
    if action_key == "stop":
        return "将立即中断当前打印任务且不可恢复：任务中止、已打印部分报废，平台上的成品可能被喷头刮蹭。"
    if action_key == "resume":
        return "将恢复已暂停的打印：喷头与热床会立即按原任务继续动作，请确认料丝供给正常。"
    if action_key == "ams_change":
        target = int(params.get("target", -1))
        slot = "外挂料盘" if target in (254, 255) else "AMS 四槽之一" if 0 <= target <= 3 else "未知槽位"
        return f"将把供料切换到槽位 {target}（{slot}）：打印机会自动退料并进新料，期间喷头会运动。"
    if action_key == "ams_control":
        action = str(params.get("action", ""))
        return (
            "将继续 AMS 进/退料流程：挤出机会继续转动送料。"
            if action == "resume"
            else "将确认结束当前 AMS 换料流程：以当前料丝状态为准。"
        )
    if action_key == "calibrate":
        mask = int(params.get("bitmask", 0))
        return f"将执行校准（{_calib_items(mask)}）：机器会自动大幅运动，请确保平台上没有成品。"
    if action_key == "move":
        return (
            f"将把 {params.get('axis')} 轴相对移动 {params.get('distance')}mm"
            f"（速度 {params.get('speed')}mm/min）：喷头会立即运动，请确认行程内无障碍。"
        )
    if action_key == "home":
        return f"将对 {params.get('axes')} 轴执行回零（G28）：各轴会向限位快速复位，请确认行程内无障碍。"
    if action_key == "extrude":
        distance = float(params.get("distance", 0))
        verb = "进料" if distance > 0 else "退料"
        return f"将{verb} {abs(distance)}mm：需喷嘴已加热，否则固件冷挤出保护会拒绝执行。"
    if action_key == "gcode":
        line = str(params.get("line", ""))
        code = line.split()[0].upper() if line.split() else "?"
        if code in _GCODE_MOTION_COMMANDS:
            detail = "会立即带动机器运动（打印中会被 409 状态锁拒绝）"
        elif code in _GCODE_TEMP_COMMANDS:
            detail = "会立即改变喷嘴/热床目标温度"
        else:
            detail = "会重置坐标系或挤出模式，打印中执行可能破坏当前任务"
        return f"将下发 G-code {code}：{detail}。"
    return "该操作属于破坏性操作，请确认后再执行。"


def _hint_for(action_key: str) -> str | None:
    """成功响应附加的 ``hint``（如有）。"""
    if action_key == "stop":
        return "停止后任务无法恢复；如需保留成品，请先暂停或等打印完成。"
    if action_key == "extrude":
        return "若打印机未执行，多为冷挤出保护：请先把喷嘴加热到 150 ℃ 以上再试。"
    if action_key == "calibrate":
        return "校准通常耗时数分钟，期间请勿断电。"
    if action_key == "move":
        return "运动命令打印中会被 409 状态锁拒绝。"
    return None


# ---------------------------------------------------------------------------
# 预检（T4-3b）：带码执行前做状态判断，拒绝返回 409 / 422 中文原因
# ---------------------------------------------------------------------------


def _preflight_stop(printer: Printer, event: NormalizedEvent | None) -> str | None:
    """停止前预检：已处于终态（空闲/完成/失败）时停止没有意义。"""
    state = _state_of(event.data_json if event is not None else None)
    if state in _PRINT_DONE_STATES:
        _preflight_reject(printer, "stop", 422, f"当前没有进行中的打印任务（状态：{state}），无需停止")
    return _no_report_warning(event)


def _preflight_resume(printer: Printer, event: NormalizedEvent | None) -> str | None:
    """恢复前预检：正在打印无需恢复；已终态没有可恢复的任务。"""
    state = _state_of(event.data_json if event is not None else None)
    if state in MOTION_BLOCKING_STATES:
        _preflight_reject(printer, "resume", 409, f"打印正在进行中，无需恢复（当前状态：{state}）")
    if state in _PRINT_DONE_STATES:
        _preflight_reject(printer, "resume", 422, f"没有可恢复的已暂停打印（当前状态：{state}）")
    return _no_report_warning(event)


def _preflight_calibrate(printer: Printer, event: NormalizedEvent | None) -> str | None:
    """校准前预检：校准会带动机器大幅运动，打印中一律拒绝。"""
    state = _state_of(event.data_json if event is not None else None)
    if state in MOTION_BLOCKING_STATES:
        _preflight_reject(printer, "calibrate", 409, f"打印中禁止校准，请等打印结束后再执行（当前状态：{state}）")
    return _no_report_warning(event)


def _preflight_ams_change(printer: Printer, target: int) -> None:
    """AMS 槽位合法性预检：只接受 0-3（AMS 四槽）与 254/255（外挂料盘）。"""
    if target not in (0, 1, 2, 3, 254, 255):
        _preflight_reject(
            printer,
            "ams_change",
            422,
            f"槽位 {target} 不是合法的可切换槽位（0-3 为 AMS 四槽，254/255 为外挂料盘）",
        )


def _preflight_extrude(printer: Printer, event: NormalizedEvent | None) -> str | None:
    """挤出 / 回抽预检：红线 1 状态锁 + 温度状态（喷嘴未加热会被冷挤出保护拒绝）。"""
    data = event.data_json if event is not None else None
    _ensure_motion_allowed_state(_state_of(data))
    raw = data.get("nozzle_temper") if isinstance(data, dict) else None
    try:
        nozzle = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        nozzle = None
    if nozzle is not None and nozzle < EXTRUDE_MIN_NOZZLE_TEMP_C:
        _preflight_reject(
            printer,
            "extrude",
            409,
            f"喷嘴未加热（当前 {nozzle:g} ℃），冷挤出保护会拒绝执行；请先把喷嘴加热到 {EXTRUDE_MIN_NOZZLE_TEMP_C:g} ℃ 以上",
        )
    return _no_report_warning(event)


def _preflight_motion(printer: Printer, event: NormalizedEvent | None) -> str | None:
    """轴移动 / 回零 / 高危运动 G-code 预检：红线 1 状态锁。"""
    _ensure_motion_allowed_state(_state_of(event.data_json if event is not None else None))
    return _no_report_warning(event)


# ---------------------------------------------------------------------------
# 打印流程控制
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/pause", response_model=None)
async def pause(printer_id: UUID, db: AsyncSession = Depends(get_db)) -> Any:
    """暂停打印：下发 ``print.pause``，已暂停时固件会忽略。

    非破坏性（随时可暂停、可恢复），**不走两阶段确认**，直接执行。
    """
    printer = await _load_printer(printer_id, db)
    return await _send(_build_target(printer), BambuCommands.pause(), action="暂停")


@router.post("/{printer_id}/resume", response_model=None)
async def resume(printer_id: UUID, body: ConfirmIn | None = None, db: AsyncSession = Depends(get_db)) -> Any:
    """恢复打印（续打，**破坏性**，两阶段确认）：下发 ``print.resume``。

    预检：打印中 409（无需恢复）；已终态 422（无可恢复任务）。
    """
    printer = await _load_printer(printer_id, db)
    token = body.confirm_token if body is not None else None
    params: dict[str, Any] = {}
    gate = _confirm_gate(
        printer, "resume", params, token,
        impact=_impact_for("resume", params),
        would={"would_command": "print.resume"},
    )
    if gate is not None:
        return gate
    event = await _latest_event(printer_id, db)
    warning = _preflight_resume(printer, event)
    return _finalize(
        printer, "resume", params,
        await _send(_build_target(printer), BambuCommands.resume(), action="恢复"),
        confirm_token=token, warning=warning,
    )


@router.post("/{printer_id}/stop", response_model=None)
async def stop(printer_id: UUID, body: ConfirmIn | None = None, db: AsyncSession = Depends(get_db)) -> Any:
    """停止打印（**破坏性**，两阶段确认）：下发 ``print.stop``，不可恢复。

    预检：已终态 422（当前没有进行中的任务）。
    """
    printer = await _load_printer(printer_id, db)
    token = body.confirm_token if body is not None else None
    params: dict[str, Any] = {}
    gate = _confirm_gate(
        printer, "stop", params, token,
        impact=_impact_for("stop", params),
        would={"would_command": "print.stop"},
        hint=_hint_for("stop"),
    )
    if gate is not None:
        return gate
    event = await _latest_event(printer_id, db)
    warning = _preflight_stop(printer, event)
    return _finalize(
        printer, "stop", params,
        await _send(_build_target(printer), BambuCommands.stop(), action="停止"),
        confirm_token=token, hint=_hint_for("stop"), warning=warning,
    )


@router.post("/{printer_id}/speed", response_model=None)
async def set_speed(printer_id: UUID, body: SpeedIn, db: AsyncSession = Depends(get_db)) -> Any:
    """设置打印速度档位：``print.print_speed``，``param`` 取 1-4（非破坏性，直通）。"""
    printer = await _load_printer(printer_id, db)
    payload = _guard(lambda: BambuCommands.set_speed(body.level))
    return await _send(_build_target(printer), payload, action=f"切换到 {body.level} 档速度")


# ---------------------------------------------------------------------------
# 灯光
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/led", response_model=None)
async def set_led(printer_id: UUID, body: LedIn, db: AsyncSession = Depends(get_db)) -> Any:
    """控制机身 LED：``system.ledctrl``（含闪烁节奏字段，固件要求字段齐全）。"""
    printer = await _load_printer(printer_id, db)
    payload = _guard(lambda: BambuCommands.set_led(body.node, body.mode))
    return await _send(_build_target(printer), payload, action=f"灯光 {body.node}={body.mode}")


# ---------------------------------------------------------------------------
# G-code 透传（红线 2 + 红线 3；高危子集另走两阶段确认）
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/gcode", response_model=None)
async def send_gcode(printer_id: UUID, body: GcodeIn, db: AsyncSession = Depends(get_db)) -> Any:
    """透传单行 G-code，**必须过白名单与温度上限**。

    分两档（T4-3b）：

    - 低危指令（``M106``/``M107`` 风扇、``M117`` 文本、``M220``/``M221`` 倍率、
      ``M900``）：白名单 + 温度校验通过后**直通执行**，不受两阶段影响；
    - 高危指令（``M104``/``M140`` 温度、``G28``/``G0``/``G1`` 运动、
      ``G90``/``G91``/``G92``/``M82``/``M83`` 坐标与挤出模式）：先走两阶段确认，
      带码后预检（运动类另受红线 1 状态锁）再执行。

    拒绝情形：不在白名单内 / 含换行 / 喷嘴 > 300 ℃ 或热床 > 120 ℃ → 400；
    确认码问题 → 400；运动类在打印中 → 409；不可达 → 502。
    """
    printer = await _load_printer(printer_id, db)

    # 红线 2 / 红线 3：白名单 + 温度上限（判定逻辑在协议层，便于单测复用）
    try:
        line = validate_gcode(body.line)
    except InvalidCommandError as exc:
        raise HTTPException(status_code=400, detail=f"G-code 被拒绝：{exc}") from exc

    tokens = line.split()
    code = tokens[0].upper() if tokens else ""

    if code in _GCODE_PASSTHROUGH_COMMANDS:
        # 低危：直通执行（风扇 / 文本 / 倍率等，误操作无破坏性后果）
        action = f"G-code {code}"
        return await _send(_build_target(printer), BambuCommands.send_gcode(line), action=action)

    # 高危子集：两阶段确认（确认码绑定原始指令行，改一个字符即不匹配）
    params: dict[str, Any] = {"line": line}
    gate = _confirm_gate(
        printer, "gcode", params, body.confirm_token,
        impact=_impact_for("gcode", params),
        would={"would_command": code, "would_line": line},
    )
    if gate is not None:
        return gate

    if code in _GCODE_MOTION_COMMANDS:
        event = await _latest_event(printer_id, db)
        warning = _preflight_motion(printer, event)
    else:
        warning = None

    return _finalize(
        printer, "gcode", params,
        await _send(
            _build_target(printer),
            BambuCommands.send_gcode(line),
            action=f"G-code {code}",
        ),
        confirm_token=body.confirm_token, warning=warning,
    )


# ---------------------------------------------------------------------------
# 运动控制（红线 1：打印中一律拒绝；破坏性，两阶段确认）
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/move", response_model=None)
async def move(printer_id: UUID, body: MoveIn, db: AsyncSession = Depends(get_db)) -> Any:
    """单轴相对移动（HA 轴移动模板，经 ``gcode_line`` 下发）。

    破坏性（T4-3b 两阶段确认，确认码绑定 axis/distance/speed）。
    拒绝情形：打印中 409（红线 1，带码预检时）；轴/距离/速度越界 400；
    确认码问题 400；打印机不可达 502。
    """
    printer = await _load_printer(printer_id, db)

    speed = body.speed if body.speed is not None else DEFAULT_MOVE_SPEED_MM_MIN
    params: dict[str, Any] = {"axis": body.axis, "distance": body.distance, "speed": speed}
    gate = _confirm_gate(
        printer, "move", params, body.confirm_token,
        impact=_impact_for("move", params),
        would={"would_axis": body.axis, "would_distance": body.distance, "would_speed": speed},
        hint=_hint_for("move"),
    )
    if gate is not None:
        return gate

    event = await _latest_event(printer_id, db)
    warning = _preflight_motion(printer, event)

    payload = _guard(lambda: BambuCommands.move(body.axis, body.distance, speed=speed))
    return _finalize(
        printer, "move", params,
        await _send(
            _build_target(printer),
            payload,
            action=f"移动 {body.axis}{body.distance:g}mm",
        ),
        confirm_token=body.confirm_token, hint=_hint_for("move"), warning=warning,
    )


@router.post("/{printer_id}/home", response_model=None)
async def home(
    printer_id: UUID,
    body: HomeIn | None = None,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """回零（``G28``）；全轴发 ``G28``，单/双轴发 ``G28 X Z`` 形式。

    ``body`` 可省略（等价于 ``{"axes": "XYZ"}``）。破坏性（两阶段确认）。
    拒绝情形：打印中 409（红线 1，带码预检时）；轴字母非法 400；确认码问题 400。
    """
    printer = await _load_printer(printer_id, db)

    axes = body.axes if body is not None else "XYZ"
    token = body.confirm_token if body is not None else None
    params: dict[str, Any] = {"axes": axes}
    gate = _confirm_gate(
        printer, "home", params, token,
        impact=_impact_for("home", params),
        would={"would_axes": axes.upper(), "would_command": "G28"},
    )
    if gate is not None:
        return gate

    event = await _latest_event(printer_id, db)
    warning = _preflight_motion(printer, event)

    payload = _guard(lambda: BambuCommands.home(axes))
    return _finalize(
        printer, "home", params,
        await _send(_build_target(printer), payload, action=f"回零 {axes.upper()}"),
        confirm_token=token, warning=warning,
    )


@router.post("/{printer_id}/extrude", response_model=None)
async def extrude(printer_id: UUID, body: ExtrudeIn, db: AsyncSession = Depends(get_db)) -> Any:
    """挤出 / 回抽（``M83 G0 E{d} F900``）。正数进料、负数退料。

    破坏性（两阶段确认，确认码绑定 distance）。预检（带码后）：红线 1
    状态锁 409；喷嘴未加热（< 150 ℃）409。长度越界 400。
    """
    printer = await _load_printer(printer_id, db)

    params: dict[str, Any] = {"distance": body.distance}
    gate = _confirm_gate(
        printer, "extrude", params, body.confirm_token,
        impact=_impact_for("extrude", params),
        would={"would_distance": body.distance},
        hint=_hint_for("extrude"),
    )
    if gate is not None:
        return gate

    event = await _latest_event(printer_id, db)
    warning = _preflight_extrude(printer, event)

    payload = _guard(lambda: BambuCommands.extrude(body.distance))
    return _finalize(
        printer, "extrude", params,
        await _send(_build_target(printer), payload, action=f"挤出 {body.distance:g}mm"),
        confirm_token=body.confirm_token, hint=_hint_for("extrude"), warning=warning,
    )


# ---------------------------------------------------------------------------
# 校准 / 打印机选项
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/calibrate", response_model=None)
async def calibrate(printer_id: UUID, body: CalibrateIn, db: AsyncSession = Depends(get_db)) -> Any:
    """执行校准（``print.calibration``，位掩码 1-15）。**破坏性**（两阶段确认）。

    T4-3b 起：原「不加状态锁」的设计在两阶段框架下升级为带码预检 409——
    首调只返回影响说明，真正执行前若处于 RUNNING / PREPARE 会以明确的
    409 中文原因拒绝（位掩码越界仍为 400）。
    """
    printer = await _load_printer(printer_id, db)

    params: dict[str, Any] = {"bitmask": body.bitmask}
    gate = _confirm_gate(
        printer, "calibrate", params, body.confirm_token,
        impact=_impact_for("calibrate", params),
        would={"would_bitmask": body.bitmask, "would_items": _calib_items(body.bitmask)},
        hint=_hint_for("calibrate"),
    )
    if gate is not None:
        return gate

    event = await _latest_event(printer_id, db)
    warning = _preflight_calibrate(printer, event)

    payload = _guard(lambda: BambuCommands.calibrate(body.bitmask))
    return _finalize(
        printer, "calibrate", params,
        await _send(_build_target(printer), payload, action=f"校准（bitmask={body.bitmask}）"),
        confirm_token=body.confirm_token, hint=_hint_for("calibrate"), warning=warning,
    )


@router.post("/{printer_id}/option", response_model=None)
async def set_option(printer_id: UUID, body: OptionIn, db: AsyncSession = Depends(get_db)) -> Any:
    """打印机选项位掩码（``print.print_option``，A1 系列专属，如提示音开关）。"""
    printer = await _load_printer(printer_id, db)
    payload = _guard(lambda: BambuCommands.print_option(body.bitmask))
    return await _send(_build_target(printer), payload, action=f"打印机选项（bitmask={body.bitmask}）")


# ---------------------------------------------------------------------------
# AMS
# ---------------------------------------------------------------------------


@router.post("/{printer_id}/ams/change", response_model=None)
async def ams_change(printer_id: UUID, body: AmsChangeIn, db: AsyncSession = Depends(get_db)) -> Any:
    """切换 / 加载 AMS 槽位（``print.ams_change_filament``）。**破坏性**（两阶段确认）。

    确认码绑定目标槽位号。预检（带码后）：槽位必须是 0-3 或 254/255，
    否则 422；位掩码式的越界（>255）仍由协议层在载荷构造时 400。
    """
    printer = await _load_printer(printer_id, db)

    params: dict[str, Any] = {"target": body.target}
    gate = _confirm_gate(
        printer, "ams_change", params, body.confirm_token,
        impact=_impact_for("ams_change", params),
        would={"would_target": body.target},
    )
    if gate is not None:
        return gate

    _preflight_ams_change(printer, body.target)

    payload = _guard(lambda: BambuCommands.ams_change(body.target))
    return _finalize(
        printer, "ams_change", params,
        await _send(_build_target(printer), payload, action=f"AMS 切换到 {body.target}"),
        confirm_token=body.confirm_token,
    )


@router.post("/{printer_id}/ams/control", response_model=None)
async def ams_control(printer_id: UUID, body: AmsControlIn, db: AsyncSession = Depends(get_db)) -> Any:
    """AMS 进料 / 退料确认（``print.ams_control``：``resume`` / ``done``）。

    **破坏性**（两阶段确认，确认码绑定 action）。
    """
    printer = await _load_printer(printer_id, db)

    params: dict[str, Any] = {"action": body.action}
    gate = _confirm_gate(
        printer, "ams_control", params, body.confirm_token,
        impact=_impact_for("ams_control", params),
        would={"would_param": body.action},
    )
    if gate is not None:
        return gate

    payload = _guard(lambda: BambuCommands.ams_control(body.action))
    return _finalize(
        printer, "ams_control", params,
        await _send(_build_target(printer), payload, action=f"AMS {body.action}"),
        confirm_token=body.confirm_token,
    )


def _manual_verification_steps() -> None:
    """手工验证步骤（占位函数，不参与运行，仅作可检索的文档）。

    1. 导入自检（不需要打印机 / 数据库）::

        python3 -c "from app.api.routers import controls; print(len(controls.router.routes))"

    2. 用 ``httpx.ASGITransport`` 直接打路由（无需真机，MQTT 一定会失败，
       正好验证 502 分支与错误体形态）::

        python3 - <<'PY'
        import asyncio, httpx
        from app.main import app
        async def main():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post("/printers/00000000-0000-0000-0000-000000000000/pause")
                print(r.status_code, r.text)   # 期望 404 + 中文提示
        asyncio.run(main())
        PY

    3. 真机联调（**必须先暂停打印**）::

        curl -X POST localhost:8000/printers/<uuid>/led \\
             -H 'content-type: application/json' -d '{"node":"chamber_light","mode":"on"}'

    4. 红线回归：
       a) 打印中调 ``/move`` 期望 409「打印中禁止运动控制，避免撞件」；
       b) ``/gcode`` 传 ``M500`` 期望 400「指令不在白名单内」；
       c) ``/gcode`` 传 ``M104 S320`` 期望 400「喷嘴目标温度 320 ℃ 超过安全上限 300 ℃」；
       d) 停掉打印机电源后调 ``/pause`` 期望 502 + ``{"accepted": false}``。
    """
