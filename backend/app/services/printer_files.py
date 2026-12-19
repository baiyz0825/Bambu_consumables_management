"""打印机 FTPS 文件访问客户端（T4-2a）。

拓竹打印机在局域网 990 端口提供 **implicit TLS** 的 FTPS 服务（用户名
``bblp``，密码是 LAN Access Code，自签证书），A1 系列的当前作业文件存放在
``cache/`` 目录。参考实机验证结论（合盘下发 ``plate_merger/dispatch.py``
的 ``upload_package`` 与 unofficial-bambu-mcp ``sdcard.py``）实现列表 /
下载 / 删除三个只读或破坏性最小集操作。

TLS 会话处理（实机结论固化）：

1. **隐式 TLS**：连接建立后立刻把控制连接包进 TLS（不发送服务器不认识的
   ``AUTH TLS``），即 ``connect()`` 里 wrap + ``login(secure=False)``；
2. **数据连接也要 TLS**：``prot_p()`` 之后，``ftplib`` 会用构造时传入的
   ``SSLContext`` 包装每条数据连接——所以自签证书的处理（``CERT_NONE``）
   必须在 context 上做，而不是只包控制连接；
3. **自签证书**：默认跳过校验（env ``FTPS_ALLOW_INSECURE_TLS`` 默认 true，
   与 collector ``allow_insecure_mqtt_tls`` 风格一致），关闭时走标准校验。

安全边界：

- **路径白名单**：只允许 ``cache/`` / ``model/`` / ``timelapse/`` 前缀，
  拒绝 ``..`` 与绝对路径逃逸（见 :func:`normalize_rel_path`）；
- **凭据不出现在任何日志 / 异常消息 / 响应里**：LAN Access Code 只在
  ``login()`` 时使用，错误消息用固定中文文案；serial / IP 在日志里脱敏
  （沿用 ``collector/scripts/sample_mqtt.py`` 的 ``_mask_serial`` /
  ``_mask_ip``，这两个小函数直接复制进本模块）；
- **并发保护**：同一打印机同时最多 1 个文件操作（T7-5 起为跨进程
  文件锁，见 :func:`printer_file_lock`），多 worker 共享同一锁目录。
"""

from __future__ import annotations

import calendar
import ftplib
import logging
import os
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from typing import Any, BinaryIO, Callable, Iterator

from app.core.config import settings
from app.core.crypto import decrypt_str
from app.core.file_lock import CrossProcessLock
from app.core.lru import env_float, env_int

__all__ = [
    "ALLOWED_PREFIXES",
    "DEFAULT_DOWNLOAD_MAX_MB",
    "DEFAULT_FTPS_TIMEOUT_S",
    "FTP_PORT",
    "PrinterFilesClient",
    "PrinterFilesError",
    "download_max_bytes",
    "ftps_allow_insecure_tls",
    "ftps_timeout_s",
    "normalize_rel_path",
    "printer_file_lock",
]

logger = logging.getLogger(__name__)

#: 拓竹打印机 FTPS 固定端口（implicit TLS，不是 21）
FTP_PORT: int = 990

#: FTPS 用户名（实机结论：固定 bblp，密码是 LAN Access Code）
FTP_USER: str = "bblp"

#: 路径白名单：仅允许访问这些顶级目录（A1 的作业文件在 cache/）
ALLOWED_PREFIXES: tuple[str, ...] = ("cache", "model", "timelapse")

#: 默认连接/读超时（秒），env ``FTPS_TIMEOUT_S`` 可覆盖
DEFAULT_FTPS_TIMEOUT_S: float = 10.0

#: 下载大小上限默认值（MB），env ``FILE_DOWNLOAD_MAX_MB`` 可覆盖
DEFAULT_DOWNLOAD_MAX_MB: int = 200

#: 局域网自签证书：默认跳过校验（与 collector 的 allow_insecure_mqtt_tls 一致）
DEFAULT_ALLOW_INSECURE_TLS: bool = True


def ftps_allow_insecure_tls() -> bool:
    """读 env ``FTPS_ALLOW_INSECURE_TLS``（默认 true）；非法值回退默认。"""
    raw = os.environ.get("FTPS_ALLOW_INSECURE_TLS")
    if raw is None or not raw.strip():
        return DEFAULT_ALLOW_INSECURE_TLS
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def ftps_timeout_s() -> float:
    """读 env ``FTPS_TIMEOUT_S``（秒）；非正数回退默认。"""
    raw = env_float("FTPS_TIMEOUT_S", DEFAULT_FTPS_TIMEOUT_S)
    return raw if raw > 0 else DEFAULT_FTPS_TIMEOUT_S


def download_max_bytes() -> int:
    """下载大小上限（字节），env ``FILE_DOWNLOAD_MAX_MB``（MB）可覆盖。"""
    mb = env_int("FILE_DOWNLOAD_MAX_MB", DEFAULT_DOWNLOAD_MAX_MB)
    if mb <= 0:
        mb = DEFAULT_DOWNLOAD_MAX_MB
    return mb * 1024 * 1024


# ---------------------------------------------------------------------------
# 错误类型：统一转这里，reason 供 API 层映射 HTTP 状态码
# ---------------------------------------------------------------------------


class PrinterFilesError(Exception):
    """打印机文件操作失败。

    :param reason: 机器可读原因，供 API 层映射状态码：

        - ``path``       路径不合法（白名单外 / 含 ``..``）→ 400；
        - ``credentials`` 访问码解密失败（密钥不匹配）→ 502；
        - ``connect``    连接失败（不在线 / 网络不可达）→ 502；
        - ``auth``       认证失败（LAN 访问码不对）→ 502；
        - ``timeout``    连接或读写超时 → 502；
        - ``not_found``  路径在打印机上不存在 → 404；
        - ``size``       文件超过下载大小上限 → 413；
        - ``ftp``        其他 FTP 协议错误 → 502。

    ``message`` 是面向用户的中文文案，**绝不包含** LAN Access Code。
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# 路径白名单
# ---------------------------------------------------------------------------


def normalize_rel_path(raw: str) -> str:
    """把用户传入的路径归一化为「白名单内的相对路径」，不合法抛错。

    规则：反斜杠当路径分隔符处理；去空段/当前目录段；**任何 ``..`` 段直接
    拒绝**（不做语义折叠，攻击面最小）；首段必须在
    :data:`ALLOWED_PREFIXES` 白名单里（绝对路径 ``/etc/x`` 首段是 ``etc``、
    Windows 盘符 ``C:/x`` 首段是 ``C:``，都会被白名单挡下）。

    :raises PrinterFilesError: reason=``path``，中文文案。
    """
    text = (raw or "").strip().replace("\\", "/")
    if not text:
        raise PrinterFilesError("path", "路径不能为空")
    if "\x00" in text:
        raise PrinterFilesError("path", "路径包含非法字符")

    parts = [seg for seg in text.split("/") if seg and seg != "."]
    if not parts:
        raise PrinterFilesError("path", "路径不能为空")
    if any(seg == ".." for seg in parts):
        raise PrinterFilesError("path", "路径不允许包含 ..（禁止目录穿越）")
    if parts[0] not in ALLOWED_PREFIXES:
        joined = " / ".join(ALLOWED_PREFIXES)
        raise PrinterFilesError("path", f"路径不在白名单内：仅允许访问 {joined} 目录")

    return "/".join(parts)


# ---------------------------------------------------------------------------
# 日志脱敏（复制自 collector/scripts/sample_mqtt.py，保持口径一致）
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 同一打印机的跨进程互斥锁
# ---------------------------------------------------------------------------

_locks_guard = threading.Lock()
_printer_locks: dict[str, CrossProcessLock] = {}


@contextmanager
def printer_file_lock(printer_id: str) -> Iterator[None]:
    """同一打印机同时最多 1 个文件操作（跨进程排他锁，阻塞等待）。"""
    key = str(printer_id)
    with _locks_guard:
        lock = _printer_locks.get(key)
        if lock is None:
            lock = CrossProcessLock(f"printer_files:{key}")
            _printer_locks[key] = lock
    with lock:
        yield


# ---------------------------------------------------------------------------
# implicit FTPS（控制 + 数据连接全程 TLS）
# ---------------------------------------------------------------------------


class _ImplicitFTPS(ftplib.FTP_TLS):
    """隐式 TLS 的 ``FTP_TLS``：``connect()`` 建立即把控制连接包进 TLS。

    数据连接由父类 ``ntransfercmd`` 负责：``prot_p()`` 之后会用构造时传入的
    ``self.context`` 包装数据 socket（所以 CERT_NONE 必须在 context 上）。
    """

    def connect(self, host: str, port: int = FTP_PORT, timeout: float | None = None) -> str:  # type: ignore[override]
        """建立 TCP 连接并立即做 TLS 握手（implicit TLS，不协商 AUTH TLS）。"""
        self.host = host
        self.port = port
        if timeout is not None:
            self.timeout = timeout
        raw_sock = socket.create_connection((self.host, self.port), self.timeout)
        self.af = raw_sock.family
        self.sock = raw_sock
        # 自签证书：是否校验由调用方构造的 context 决定（默认 CERT_NONE）
        self.sock = self.context.wrap_socket(self.sock)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome


def _new_ftp_tls(context: ssl.SSLContext, timeout: float) -> ftplib.FTP_TLS:
    """创建 FTPS 客户端实例（模块级工厂：测试用 monkeypatch 替换为假客户端）。"""
    return _ImplicitFTPS(context=context, timeout=timeout)


def _build_tls_context() -> ssl.SSLContext:
    """按 env 开关构造 TLS context（自签证书默认跳过校验）。"""
    if ftps_allow_insecure_tls():
        # 与 plate_merger/dispatch.py 同款处理：跳过证书校验（自签证书）
        return ssl._create_unverified_context()
    return ssl.create_default_context()


def _parse_mlsd_time(value: str | None) -> float | None:
    """MLSD 的 modify 事实（YYYYMMDDHHMMSS，GMT）→ Unix 时间戳；解析不了返回 None。"""
    text = (value or "").strip()
    if len(text) != 14 or not text.isdigit():
        return None
    try:
        return float(calendar.timegm(time.strptime(text, "%Y%m%d%H%M%S")))
    except ValueError:
        return None


def _parse_mdtm_response(line: str) -> float | None:
    """``MDTM`` 应答行（``213 YYYYMMDDHHMMSS``）→ Unix 时间戳。"""
    text = (line or "").strip()
    if not text.startswith("213"):
        return None
    return _parse_mlsd_time(text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "")


def _classify_connect_exc(exc: Exception) -> PrinterFilesError:
    """连接/登录阶段的异常统一分类（中文文案，不回显凭据）。"""
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return PrinterFilesError("timeout", "FTPS 连接超时（打印机不在线或网络不通）")
    if isinstance(exc, ftplib.error_perm):
        text = str(exc)
        if text.startswith("530"):
            return PrinterFilesError("auth", "FTPS 认证失败：LAN 访问码不正确")
        return PrinterFilesError("ftp", f"FTPS 登录被拒绝：{text[:120]}")
    if isinstance(exc, socket.gaierror):
        return PrinterFilesError("connect", "FTPS 连接失败：主机名或地址无法解析")
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, BrokenPipeError)):
        return PrinterFilesError("connect", "FTPS 连接失败：打印机拒绝连接（可能不在线）")
    if isinstance(exc, (ssl.SSLError,)):
        return PrinterFilesError("connect", "FTPS 连接失败：TLS 握手失败（自签证书或协议不兼容）")
    if isinstance(exc, OSError):
        return PrinterFilesError("connect", f"FTPS 连接失败：{type(exc).__name__}")
    return PrinterFilesError("ftp", f"FTPS 操作失败：{type(exc).__name__}")


def _classify_transfer_exc(exc: Exception, path: str) -> PrinterFilesError:
    """传输/操作阶段的异常统一分类。"""
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return PrinterFilesError("timeout", "FTPS 读写超时")
    if isinstance(exc, ftplib.error_perm):
        text = str(exc)
        if text.startswith("550"):
            return PrinterFilesError("not_found", f"打印机上不存在该路径：{path}")
        if text.startswith("530"):
            return PrinterFilesError("auth", "FTPS 认证失败：LAN 访问码不正确")
        return PrinterFilesError("ftp", f"FTPS 操作失败：{text[:120]}")
    if isinstance(exc, ftplib.error_temp):
        return PrinterFilesError("ftp", f"FTPS 数据连接失败：{str(exc)[:120]}（425/426 多为数据连接 TLS 问题）")
    if isinstance(exc, OSError):
        return PrinterFilesError("connect", f"FTPS 连接中断：{type(exc).__name__}")
    return PrinterFilesError("ftp", f"FTPS 操作失败：{type(exc).__name__}")


class PrinterFilesClient:
    """打印机 FTPS 客户端（上下文管理器，退出保证连接关闭）。

    用法::

        with PrinterFilesClient(printer) as client:
            entries = client.list_dir("cache")
            data = client.download("cache/job.3mf", max_bytes=...)

    ``printer`` 是 ``Printer`` ORM 对象（``ip`` / ``serial`` /
    ``lan_access_code_enc``）；LAN Access Code 在构造时解密，只存在于
    内存，不进日志。
    """

    def __init__(self, printer: Any, *, timeout_s: float | None = None) -> None:
        self._host: str = printer.ip
        self._serial: str = printer.serial
        self._timeout = float(timeout_s) if timeout_s is not None else ftps_timeout_s()
        try:
            self._access_code: str = decrypt_str(settings.app_secret_key, printer.lan_access_code_enc)
        except Exception as exc:  # noqa: BLE001 - 解密失败不回显密文/凭据
            raise PrinterFilesError(
                "credentials", "打印机 LAN 访问码解密失败，请重新编辑打印机的访问码"
            ) from exc
        self._ftp: ftplib.FTP_TLS | None = None

    # -- 上下文管理 ---------------------------------------------------------

    def __enter__(self) -> "PrinterFilesClient":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """关闭连接（QUIT 失败也强制断 socket，保证不泄漏）。"""
        ftp, self._ftp = self._ftp, None
        if ftp is None:
            return
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            try:
                ftp.close()
            except Exception:  # noqa: BLE001
                pass

    # -- 连接 ---------------------------------------------------------------

    def connect(self) -> None:
        """建立 implicit TLS 连接并登录。失败统一抛 :class:`PrinterFilesError`。"""
        if self._ftp is not None:
            return
        context = _build_tls_context()
        try:
            ftp = _new_ftp_tls(context, self._timeout)
            ftp.connect(self._host, FTP_PORT)
            # secure=False：控制连接已在 connect() 里手工包装，避免发 AUTH TLS
            ftp.login(FTP_USER, self._access_code, secure=False)
            ftp.prot_p()
        except Exception as exc:  # noqa: BLE001 - 统一映射
            try:
                ftp.close()  # type: ignore[possibly-undefined]
            except Exception:  # noqa: BLE001
                pass
            raise _classify_connect_exc(exc) from exc
        self._ftp = ftp
        logger.info(
            "printer_files connected host=%s serial=%s",
            _mask_ip(self._host),
            _mask_serial(self._serial),
        )

    def _require_ftp(self) -> ftplib.FTP_TLS:
        if self._ftp is None:
            raise PrinterFilesError("connect", "FTPS 连接尚未建立（请用 with 语句使用客户端）")
        return self._ftp

    # -- 列表 ---------------------------------------------------------------

    def list_dir(self, path: str) -> list[dict[str, Any]]:
        """列目录，返回 ``[{"name", "size", "mtime", "type"}, ...]``。

        优先 MLSD（一次拿全 name/size/mtime）；服务器不支持（500/501/502/504）
        时退 NLST + SIZE + MDTM 逐条补齐。路径为白名单内相对路径（支持列目录
        本身，如 ``cache``）。
        """
        rel = normalize_rel_path(path)
        ftp = self._require_ftp()
        entries: list[dict[str, Any]] | None = None
        try:
            entries = self._list_mlsd(ftp, rel)
        except ftplib.error_perm as exc:
            text = str(exc)
            if text.startswith(("500", "501", "502", "504")):
                entries = None  # 服务器不支持 MLSD → 走 NLST 兜底
            else:
                raise _classify_transfer_exc(exc, rel) from exc
        except Exception as exc:  # noqa: BLE001 - 统一映射
            raise _classify_transfer_exc(exc, rel) from exc
        if entries is None:
            try:
                entries = self._list_nlst(ftp, rel)
            except PrinterFilesError:
                raise
            except ftplib.error_perm as exc:
                raise _classify_transfer_exc(exc, rel) from exc
            except Exception as exc:  # noqa: BLE001 - 统一映射
                raise _classify_transfer_exc(exc, rel) from exc
        return entries

    def _list_mlsd(self, ftp: ftplib.FTP_TLS, rel: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for name, facts in ftp.mlsd(rel or "."):
            if name in (".", ".."):
                continue
            try:
                size = int(facts.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            entries.append(
                {
                    "name": name,
                    "size": size,
                    "mtime": _parse_mlsd_time(facts.get("modify")),
                    "type": facts.get("type") or "file",
                }
            )
        return entries

    def _list_nlst(self, ftp: ftplib.FTP_TLS, rel: str) -> list[dict[str, Any]]:
        """NLST 兜底：逐条 SIZE / MDTM（取不到就给 0 / None，不失败）。"""
        target = rel or "."
        names = [n for n in ftp.nlst(target) if n and n != target and n not in (".", "..")]
        # 有些服务器 NLST 返回带目录前缀的路径，统一取最后一段
        stripped = []
        for name in names:
            tail = name.rsplit("/", 1)[-1].strip()
            if tail and tail != "." and tail != "..":
                stripped.append(tail)
        entries: list[dict[str, Any]] = []
        for name in stripped:
            remote = f"{rel.rstrip('/')}/{name}" if rel else name
            size = 0
            mtime: float | None = None
            try:
                size = int(ftp.size(remote) or 0)
            except Exception:  # noqa: BLE001 - 目录项 SIZE 常见 550，忽略
                size = 0
            try:
                mtime = _parse_mdtm_response(ftp.mdtm(remote))
            except Exception:  # noqa: BLE001
                mtime = None
            entries.append({"name": name, "size": size, "mtime": mtime, "type": "file"})
        return entries

    # -- 下载 ---------------------------------------------------------------

    def download(
        self,
        path: str,
        *,
        max_bytes: int | None = None,
        dest: BinaryIO | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """下载白名单内路径的文件。

        :param max_bytes: 大小上限（字节）。先用 ``SIZE`` 预检；SIZE 不可用时
            在接收过程中计数，超限立刻中断（``retrbinary`` 回调里抛错会终止
            传输）。
        :param dest: 给了就把数据流式写入该二进制句柄（API 下载大文件用），
            返回值仍为完整字节（不推荐大文件取返回值）；
        :param on_chunk: 每收一个块的回调（写临时文件用）。
        :returns: 文件完整字节。
        """
        rel = normalize_rel_path(path)
        limit = max_bytes if max_bytes is not None else download_max_bytes()
        ftp = self._require_ftp()

        # 1) SIZE 预检（取不到大小不拦，靠过程计数兜底）
        try:
            remote_size = ftp.size(rel)
        except Exception:  # noqa: BLE001 - SIZE 不支持/对目录报 550，都放行
            remote_size = None
        if remote_size is not None and int(remote_size) > limit:
            raise PrinterFilesError("size", f"文件大小 {int(remote_size)} 超过下载上限 {limit} 字节")

        chunks: list[bytes] = []
        received = 0

        def _recv(data: bytes) -> None:
            nonlocal received
            received += len(data)
            if received > limit:
                raise PrinterFilesError(
                    "size", f"文件超过下载上限 {limit} 字节（传输中检测到）"
                )
            chunks.append(data)
            if dest is not None:
                dest.write(data)
            if on_chunk is not None:
                on_chunk(data)

        try:
            ftp.retrbinary(f"RETR {rel}", _recv, blocksize=64 * 1024)
        except PrinterFilesError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射
            raise _classify_transfer_exc(exc, rel) from exc
        return b"".join(chunks)

    def size_of(self, path: str) -> int | None:
        """查询远程文件大小（``SIZE``）；不支持/不存在返回 ``None``。"""
        rel = normalize_rel_path(path)
        ftp = self._require_ftp()
        try:
            value = ftp.size(rel)
        except Exception:  # noqa: BLE001
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def stat_file(self, path: str) -> dict[str, Any]:
        """查询远程文件元数据（``SIZE`` + ``MDTM``，缺项回退目录列表）。

        返回 ``{"path", "size", "mtime"}``；服务器不支持某字段时对应值为
        ``None``，不抛异常，由调用方决定是否需要强制下载（T7-2 幂等判定用）。
        """
        rel = normalize_rel_path(path)
        ftp = self._require_ftp()
        size: int | None = None
        mtime: float | None = None
        try:
            size = int(ftp.size(rel))
        except Exception:  # noqa: BLE001 - SIZE 不支持/目标不存在，交由后续下载报错
            size = None
        try:
            mtime = _parse_mdtm_response(ftp.mdtm(rel))
        except Exception:  # noqa: BLE001 - MDTM 不支持时用 MLSD/NLST 兜底
            mtime = None
        if size is None or mtime is None:
            parent, _, name = rel.rpartition("/")
            try:
                entries = self.list_dir(parent)
            except PrinterFilesError:
                entries = []
            match = next((item for item in entries if item.get("name") == name), None)
            if isinstance(match, dict):
                if size is None and isinstance(match.get("size"), int):
                    size = int(match["size"])
                if mtime is None and isinstance(match.get("mtime"), (int, float)):
                    mtime = float(match["mtime"])
        return {"path": rel, "size": size, "mtime": mtime}

    # -- 删除 ---------------------------------------------------------------

    def delete(self, path: str) -> None:
        """删除白名单内路径的文件（调用方负责两阶段确认）。"""
        rel = normalize_rel_path(path)
        ftp = self._require_ftp()
        try:
            ftp.delete(rel)
        except Exception as exc:  # noqa: BLE001 - 统一映射
            raise _classify_transfer_exc(exc, rel) from exc
