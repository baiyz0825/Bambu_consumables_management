"""两阶段确认码（T4-3a）：HMAC 绑定 + TTL + 单次使用。

借鉴 unofficial-bambu-mcp 的两阶段确认设计：破坏性操作首调**不执行**，只返回
影响说明 + 确认码；客户端带着确认码二次调用，服务端校验通过后才真正下发。

安全模型：

- **绑定**：确认码用 ``HMAC-SHA256(app_secret_key, printer_id|action|params_digest|ts)``
  生成，绑定了打印机、动作与**关键参数摘要**——换一台打印机、换一个动作、
  偷换任意参数（如 AMS 槽位号、目标温度值）都会校验失败，保证
  「确认的内容 = 执行的内容」；
- **TTL**：确认码内嵌签发时间戳，超过 ``CONFIRM_TTL_S``（默认 120s）即失效，
  过期重新发起会拿到新码；
- **单次使用**：进程内记录已消费确认码的哈希（``sha256(token)``，不落库、不存
  原码），重放同一码直接拒绝；随过期时间滚动清理，内存占用有上界；
- **密钥**：复用 ``settings.app_secret_key``（与 LAN Access Code 加密同一密钥源），
  不新增配置面；确认码对客户端是不透明短字符串，不回传任何明文参数。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from typing import Any, Mapping

from app.core.lru import env_float

__all__ = [
    "DEFAULT_CONFIRM_TTL_S",
    "ConfirmTokenError",
    "consume_token",
    "default_ttl_s",
    "issue_confirm_token",
    "params_digest",
    "reset_used_tokens",
    "token_is_used",
    "verify_confirm_token",
]

#: 默认有效期（秒）：足够用户读完影响说明并点确认，又不给重放留窗口
DEFAULT_CONFIRM_TTL_S: float = 120.0

#: 已用码集合的容量上界（超过即强制清理过期项；正常流量远达不到）
_MAX_USED_TOKENS: int = 10000

#: 版本前缀：将来换签名算法时便于整体失效旧码
_TOKEN_PREFIX: str = "c1"


class ConfirmTokenError(Exception):
    """确认码校验失败（非法 / 过期 / 已使用 / 参数不匹配）。

    :param reason: 机器可读原因，便于测试与日志区分：

        - ``invalid``     格式不对或签名不通过（被篡改 / 密钥变更 / 伪造）；
        - ``expired``     超过 TTL；
        - ``used``        已被消费（重放）；
        - ``mismatch``    与当前请求的 printer/action/参数摘要不一致。
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


def default_ttl_s() -> float:
    """读取确认码有效期：环境变量 ``CONFIRM_TTL_S``，非法值回退默认 120s。"""
    raw = env_float("CONFIRM_TTL_S", DEFAULT_CONFIRM_TTL_S)
    # 非正数视为配置错误，回退默认值（不给「永久有效」留口子）
    return raw if raw > 0 else DEFAULT_CONFIRM_TTL_S


def params_digest(params: Mapping[str, Any]) -> str:
    """把关键参数序列化成稳定摘要（sha256 hex）。

    键排序 + 紧凑 JSON，保证同一组参数无论构造顺序如何摘要一致；
    数值类型保留原始形态（``10`` 与 ``10.0`` 视为不同请求——客户端
    发什么就确认什么，不做自由转换）。
    """
    canonical = json.dumps(
        dict(sorted(params.items())),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _mac(secret: str, printer_id: str, action: str, digest: str, issued_at: int) -> str:
    message = f"{printer_id}|{action}|{digest}|{issued_at}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()[:20]


def issue_confirm_token(
    printer_id: Any,
    action: str,
    params: Mapping[str, Any],
    *,
    ttl_s: float | None = None,
    secret: str | None = None,
    now: float | None = None,
) -> str:
    """签发一个确认码：``c1.<签发时间戳>.<HMAC 截断>``（对客户端不透明）。

    ``secret`` / ``now`` / ``ttl_s`` 仅测试注入用，生产路径一律省略
    （密钥取 ``settings.app_secret_key``，TTL 取 ``CONFIRM_TTL_S``）。
    """
    if secret is None:
        from app.core.config import settings  # 局部导入避免无谓的循环依赖

        secret = settings.app_secret_key
    ttl = float(ttl_s) if ttl_s is not None else default_ttl_s()
    issued_at = int(now if now is not None else time.time())
    digest = params_digest(params)
    mac = _mac(secret, str(printer_id), action, digest, issued_at)
    return f"{_TOKEN_PREFIX}.{issued_at}.{mac}"


def verify_confirm_token(
    token: str,
    printer_id: Any,
    action: str,
    params: Mapping[str, Any],
    *,
    ttl_s: float | None = None,
    secret: str | None = None,
    now: float | None = None,
) -> None:
    """校验确认码：格式 → 签名绑定 → TTL。失败抛 :class:`ConfirmTokenError`。

    **不含**「是否已使用」判断（重放检查独立做，见 :func:`token_is_used` /
    :func:`consume_token`），因为预检拒绝时不应烧掉确认码。
    """
    if secret is None:
        from app.core.config import settings

        secret = settings.app_secret_key
    ttl = float(ttl_s) if ttl_s is not None else default_ttl_s()
    current = float(now if now is not None else time.time())

    text = (token or "").strip()
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
        raise ConfirmTokenError("invalid", "确认码无效，请重新发起操作")
    try:
        issued_at = int(parts[1])
    except ValueError as exc:
        raise ConfirmTokenError("invalid", "确认码无效，请重新发起操作") from exc

    digest = params_digest(params)
    expected = _mac(secret, str(printer_id), action, digest, issued_at)
    if not hmac.compare_digest(parts[2], expected):
        # 签名对不上：可能是过期后参数被改、换了打印机/动作，也可能是伪造。
        # 用签发时间区分「过期篡改」与「 outright 不匹配」没有意义，统一按
        # mismatch 提示，让客户端重新发起（重新拿到与当前请求一致的码）。
        raise ConfirmTokenError("mismatch", "确认码与当前操作内容不一致，请重新发起操作")

    if issued_at <= 0 or current - issued_at > ttl:
        raise ConfirmTokenError("expired", "确认码已过期，请重新发起操作")


# ---------------------------------------------------------------------------
# 单次使用（进程内已用码集合 + 过期清理）
# ---------------------------------------------------------------------------

_used_lock = threading.Lock()
#: sha256(token) → 过期时刻（time.time() 口径）
_used_tokens: dict[str, float] = {}


def _token_fingerprint(token: str) -> str:
    """只存码的哈希，不在内存里保留可重放的原码。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _purge_expired(now: float, *, force: bool = False) -> None:
    """清理已过期/已退役的记录；容量超限时无条件清一次过期项。"""
    if force or len(_used_tokens) >= _MAX_USED_TOKENS:
        expired = [k for k, exp in _used_tokens.items() if exp <= now]
        for k in expired:
            _used_tokens.pop(k, None)


def token_is_used(token: str, *, now: float | None = None) -> bool:
    """该确认码是否已被成功消费过（重放检测）。"""
    current = float(now if now is not None else time.time())
    with _used_lock:
        _purge_expired(current)
        exp = _used_tokens.get(_token_fingerprint(token))
        return exp is not None and exp > current


def consume_token(token: str, *, ttl_s: float | None = None, now: float | None = None) -> None:
    """标记确认码已消费（仅在**执行成功后**调用）。

    记录的退役时刻 = 当前时间 + TTL：之后即使原 TTL 窗口内重放也会命中
    used 集合被拒绝；退役记录自身过期后被清理，内存不无限增长。
    """
    current = float(now if now is not None else time.time())
    ttl = float(ttl_s) if ttl_s is not None else default_ttl_s()
    with _used_lock:
        _purge_expired(current)
        _used_tokens[_token_fingerprint(token)] = current + ttl


def reset_used_tokens() -> None:
    """清空已用码集合（仅测试用）。"""
    with _used_lock:
        _used_tokens.clear()
