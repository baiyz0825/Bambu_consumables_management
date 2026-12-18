"""Collector 端 MQTT 全量 + 增量状态合并器。

拓竹打印机 ``device/{serial}/report`` 的报文分两类（``command`` 均为 ``push_status``）：

- **全量快照** ``msg == 0``（或缺省）：包含几乎全部字段，客户端连接后发 pushall 即收到一份。
- **增量报文** ``msg == 1``：只携带发生变化的字段（可能只有 ``mc_percent``、温度，甚至只有
  一个 AMS 托盘的 ``remain``）。

在合并器出现之前，每条 payload 都被独立归一化，增量消息的字段不完整（温度/AMS 等在
normalized_events 里变成 ``None``）。本模块为**每台打印机**维护一份合并后的完整快照，
归一化统一基于合并快照进行。

合并规则（``merge_payload`` / ``PrinterStateMerger``）：

1. ``msg == 0`` 或缺省 → 全量替换：快照整体替换为新 payload，``sequence_id`` 跟踪重置，
   无论其值新旧一律接受（重连后的 pushall 靠这个机制恢复权威状态）。
2. ``msg == 1`` → 深合并：
   - 顶层标量字段直接覆盖；
   - ``ams.ams`` 列表按 ``id`` 合并 AMS 单元，单元内 ``tray`` 列表按 ``id`` 合并托盘，
     部分字段增量（例如只更新 ``remain``）保留旧值；
   - ``hms`` 等其它列表字段整体替换；
   - 未知 / 嵌套 dict 字段递归合并，未知字段一律保留。
3. ``sequence_id`` 兼容 str / int：重复（等于已见最大值）或更小的增量消息丢弃，
   并累加 ``dropped_count``；``sequence_id`` 缺失或不可解析时接受（无法判断新旧）。
4. ``reset()``：重连时清空合并状态，等 pushall 的全量快照重建。

状态字典形状（供 ``merge_payload`` 纯函数调用方使用）::

    {"snapshot": dict | None,   # 合并后的完整 payload；None 表示尚未见过任何报文
     "max_sequence_id": int | None,
     "dropped_count": int}      # 因重复/乱序被丢弃的增量条数
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

# 这些列表字段按条目 id 合并（AMS 单元 / 托盘）；其余列表字段（hms、lights_report、
# filament 等）一律整体替换。
_ID_LIST_KEYS = frozenset({"ams", "tray"})


def _to_int(v: object) -> int | None:
    """宽容的 int 解析：接受 int / 数字字符串（sequence_id、msg、托盘 id 常是字符串）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s and (s.isdigit() or (s[0] in "+-" and s[1:].isdigit())):
            try:
                return int(s)
            except Exception:
                return None
    return None


def new_state() -> dict:
    """创建一份空的合并状态。"""
    return {"snapshot": None, "max_sequence_id": None, "dropped_count": 0}


@dataclass(frozen=True)
class MergeResult:
    """``PrinterStateMerger.merge`` 的结果。

    applied   本次报文是否更新了合并快照（False = 被 sequence_id 去重丢弃，
              或报文不含 ``print`` 字段无法合并）
    is_full   本次报文是否为全量快照（msg == 0 或缺省）
    snapshot  合并后的完整 payload；仅当 applied=True 时非 None。
              报文不含 ``print`` 字段（如 info 应答）时为 None，调用方应只写 raw_events。
    dropped   是否因重复 / 乱序的 sequence_id 被丢弃
    """

    applied: bool
    is_full: bool
    snapshot: dict | None
    dropped: bool


def _merge_value(old: Any, new: Any, key: str) -> Any:
    """按合并规则融合单个字段：dict 递归、ams/tray 列表按 id、其余整体覆盖。"""
    if isinstance(new, dict) and isinstance(old, dict):
        return _merge_dict(old, new)
    if isinstance(new, list) and isinstance(old, list) and key in _ID_LIST_KEYS:
        return _merge_list_by_id(old, new)
    # 标量、未知类型、以及 hms 等列表：直接以新值覆盖
    return new


def _merge_dict(old: dict, new: dict) -> dict:
    """递归合并两个 dict；old 中 new 未提及的键一律保留（未知字段不丢失）。"""
    out = dict(old)
    for k, v in new.items():
        out[k] = _merge_value(out.get(k), v, k)
    return out


def _merge_list_by_id(old: list, new: list) -> list:
    """按条目 ``id`` 合并两个列表（AMS 单元 / 托盘）。

    - 新列表中带 id 的条目与旧条目递归合并（部分字段增量保留旧值）；
    - 新出现的 id 追加；
    - 旧列表中未被提及的条目保留在末尾（被移除的托盘/单元由下一次全量快照清理，
      增量报文不携带删除语义，保留可避免误删）。
    - 新条目缺 id 或 id 不可解析时放弃按 id 合并，整体替换（与 hms 等一致）。
    """
    new_keys = [_to_int(it.get("id")) if isinstance(it, dict) else None for it in new]
    if any(k is None for k in new_keys):
        return list(new)

    old_by_id: dict[int, dict] = {}
    old_order: list[int] = []
    for it in old:
        if isinstance(it, dict):
            k = _to_int(it.get("id"))
            if k is not None and k not in old_by_id:
                old_by_id[k] = it
                old_order.append(k)

    merged_by_id: dict[int, dict] = dict(old_by_id)
    for it, k in zip(new, new_keys):
        if k in merged_by_id:
            merged_by_id[k] = _merge_value(merged_by_id[k], it, "id")
        else:
            merged_by_id[k] = it

    out: list = []
    for k in dict.fromkeys(new_keys):  # 去重，保持新列表顺序
        if k in merged_by_id:
            out.append(merged_by_id[k])
    mentioned = set(new_keys)
    out.extend(merged_by_id[k] for k in old_order if k not in mentioned)
    return out


def _accept_full(payload: dict) -> dict:
    """全量快照：整体替换并重置 sequence_id 跟踪。"""
    p = payload.get("print")
    seq = _to_int(p.get("sequence_id")) if isinstance(p, dict) else None
    return {"snapshot": copy.deepcopy(payload), "max_sequence_id": seq, "dropped_count": 0}


def _apply_incremental(state: dict, payload: dict) -> tuple[dict, bool]:
    """增量合并。返回 (新 state, 是否被丢弃)。不修改传入 state。"""
    p = payload["print"]
    seq = _to_int(p.get("sequence_id"))
    max_seq = state.get("max_sequence_id")
    if seq is not None and max_seq is not None and seq <= max_seq:
        # 重复或乱序的旧增量：丢弃，只累计计数
        new_state = dict(state)
        new_state["dropped_count"] = state.get("dropped_count", 0) + 1
        return new_state, True

    base = state.get("snapshot")
    merged = _merge_dict(base, payload) if isinstance(base, dict) else copy.deepcopy(payload)
    new_state = {
        "snapshot": merged,
        "max_sequence_id": seq if seq is not None else max_seq,
        "dropped_count": state.get("dropped_count", 0),
    }
    return new_state, False


def _is_full_payload(payload: dict) -> bool:
    """``msg == 0`` 或缺省视为全量。兼容 ``print.msg`` 与顶层 ``msg`` 两种位置。"""
    p = payload.get("print")
    if not isinstance(p, dict):
        return False
    msg = p.get("msg")
    if msg is None:
        msg = payload.get("msg")
    # msg 缺省 → 全量；msg 无法解析为 0 → 按增量处理（保守，不做全量替换）
    return _to_int(msg) == 0 if msg is not None else True


def merge_payload(state: dict, payload: dict) -> tuple[dict, bool]:
    """把一条 MQTT payload 合并进 state，返回 (新 state, is_full)。

    - 全量（``msg == 0`` 或缺省）：替换快照并重置 sequence_id 跟踪；
    - 增量（``msg == 1``）：深合并；被 sequence_id 去重丢弃时快照不变，
      仅 ``dropped_count`` +1（调用方可据此判断该条被丢弃）；
    - 报文不含 ``print`` 字段（如 info 应答）：原样返回 state，不做合并。
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("print"), dict):
        return state, False
    if _is_full_payload(payload):
        return _accept_full(payload), True
    new_state, _dropped = _apply_incremental(state, payload)
    return new_state, False


class PrinterStateMerger:
    """每台打印机一个实例；watcher 连接 / 重连时 ``reset()``。"""

    def __init__(self) -> None:
        self._state = new_state()

    def reset(self) -> None:
        """重连时清空合并状态（随后到来的 pushall 全量快照会重建）。"""
        self._state = new_state()

    @property
    def state(self) -> dict:
        return self._state

    @property
    def dropped_count(self) -> int:
        return self._state["dropped_count"]

    def merge(self, payload: Any) -> MergeResult:
        """合并一条已解析的 payload，返回带判定信息的 MergeResult。"""
        if not isinstance(payload, dict) or not isinstance(payload.get("print"), dict):
            # info 应答等非状态报文：透传给 raw_events，不参与合并 / 归一化
            return MergeResult(applied=False, is_full=False, snapshot=None, dropped=False)
        if _is_full_payload(payload):
            self._state = _accept_full(payload)
            return MergeResult(
                applied=True, is_full=True, snapshot=self._state["snapshot"], dropped=False
            )
        new_state, dropped = _apply_incremental(self._state, payload)
        self._state = new_state
        if dropped:
            return MergeResult(applied=False, is_full=False, snapshot=None, dropped=True)
        return MergeResult(
            applied=True, is_full=False, snapshot=new_state["snapshot"], dropped=False
        )
