"""打印机 FTPS 文件访问与作业文件获取（T4-2）的测试。

覆盖三层：

- **服务层**（``app.services.printer_files``）：路径白名单放行/拒绝（含
  ``..``、绝对路径、Windows 盘符）、MLSD/NLST 列表解析、下载与大小上限、
  异常映射中文错误（连接失败/认证失败/超时/路径不存在）、上下文管理器
  关闭、凭据不进任何错误消息、serial/IP 日志脱敏；
- **API 层**（``/printers/{id}/files*``）：列表 200/404/502、下载流式头
  与 413、删除两阶段（首调 require_confirm、带码执行、码重用拒绝、
  path 绑定不匹配拒绝、FTPS 失败不烧码）；
- **作业文件联动**（``POST /plate-merger/artifacts/from-printer``）：
  自动取 cache/ 最新 3mf 登记成功、指定路径、损坏 3mf 422、cache 无
  3mf 404、超限 413。

FTPS 用假客户端（monkeypatch ``printer_files._new_ftp_tls``）模拟：不碰
真实打印机与网络。3MF fixture 复用 ``tests.test_source_3mf_artifacts`` 的
合成 3MF。不依赖 pytest-asyncio：协程用 ``asyncio.run`` 驱动。
"""

from __future__ import annotations

import asyncio
import ftplib
import glob
import io
import socket
import ssl
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.api.routers import plate_merger as plate_merger_router
from app.api.routers import printer_files as pf_router
from app.core.config import settings
from app.core.crypto import encrypt_str
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact
from app.db.models.printer import Printer
from app.services import confirm_token as ct
from app.services import printer_files as pf
from tests.test_source_3mf_artifacts import source_3mf_members

#: 测试用 LAN Access Code（绝不希望它出现在任何错误消息里）
ACCESS_CODE = "12345678"


# ---------------------------------------------------------------------------
# 假 FTPS 客户端：行为模拟拓竹打印机（MLSD / NLST / SIZE / RETR / DELE）
# ---------------------------------------------------------------------------


class FakeFTPS:
    """假 implicit FTPS 客户端。"""

    def __init__(self, context: Any = None, timeout: Any = None) -> None:
        self.context = context
        self.timeout = timeout
        self.host: str | None = None
        self.port: int | None = None
        self.connected = False
        self.logged_in = False
        self.protected = False
        self.closed = False
        self._code: str | None = None
        # 可注入的失败点
        self.connect_error: Exception | None = None
        self.login_error: Exception | None = None
        self.download_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.no_mlsd = False
        self.mlsd_error: Exception | None = None
        # 目录清单：path → [(name, size, mtime YYYYMMDDHHMMSS, type)]
        self.listing: dict[str, list[tuple[str, int, str, str]]] = {}
        # 文件内容：name → bytes
        self.files: dict[str, bytes] = {}
        self.deleted: list[str] = []

    # -- 连接 ---------------------------------------------------------------

    def connect(self, host: str, port: int = 990, timeout: Any = None) -> str:
        self.host, self.port = host, port
        if self.connect_error:
            raise self.connect_error
        self.connected = True
        return "220 fake"

    def login(self, user: str, passwd: str, secure: bool = False) -> str:
        assert user == "bblp"
        if self.login_error:
            raise self.login_error
        self._code = passwd
        self.logged_in = True
        return "230 logged in"

    def prot_p(self) -> str:
        self.protected = True
        return "200 protection level set to Private"

    def quit(self) -> str:
        self.closed = True
        return "221 bye"

    def close(self) -> None:
        self.closed = True

    # -- 目录 ---------------------------------------------------------------

    def mlsd(self, path: str = ".") -> Any:
        if self.mlsd_error:
            raise self.mlsd_error
        if self.no_mlsd:
            raise ftplib.error_perm("501 MLSD not implemented")
        for name, size, mtime, kind in self.listing.get(path, []):
            yield name, {"size": str(size), "modify": mtime, "type": kind}

    def nlst(self, path: str = ".") -> list[str]:
        return [name for name, _size, _mtime, _kind in self.listing.get(path, [])]

    def _key(self, name: str) -> str:
        """按注册名或路径尾段匹配文件键（服务器只认相对名）。"""
        if name in self.files:
            return name
        tail = name.rsplit("/", 1)[-1]
        return tail if tail in self.files else name

    def size(self, name: str) -> int:
        if self._key(name) not in self.files:
            raise ftplib.error_perm("550 File not found")
        return len(self.files[self._key(name)])

    def mdtm(self, name: str) -> str:
        for fname, _size, mtime, _kind in self.listing.get("cache", []):
            if fname == self._key(name):
                return f"213 {mtime}"
        raise ftplib.error_perm("550 File not found")

    # -- 传输 ---------------------------------------------------------------

    def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> None:
        name = self._key(cmd.split(" ", 1)[1])
        if self.download_error:
            raise self.download_error
        data = self.files.get(name)
        if data is None:
            raise ftplib.error_perm(f"550 {name}: no such file")
        for i in range(0, len(data), blocksize):
            callback(data[i : i + blocksize])

    def delete(self, name: str) -> str:
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(name)
        return "250 deleted"


def make_fake_factory() -> tuple[list[FakeFTPS], Any]:
    """返回 (实例收集列表, monkeypatch 用的工厂)；工厂在 connect/login 时抛错。"""
    created: list[FakeFTPS] = []

    def factory(context: Any, timeout: Any) -> FakeFTPS:
        fake = FakeFTPS(context=context, timeout=timeout)
        created.append(fake)
        return fake

    return created, factory


class _PrinterStub:
    """Printer ORM 的最小替身（ip/serial/lan_access_code_enc）。"""

    def __init__(self, printer_id: UUID, *, code: str | None = ACCESS_CODE, bad_code: bool = False):
        self.id = printer_id
        self.ip = "192.168.1.50"
        self.serial = "SERIAL-T42"
        self.lan_access_code_enc = "not-a-fernet-token" if bad_code else encrypt_str(
            settings.app_secret_key, code or ""
        )


def make_service_printer() -> _PrinterStub:
    return _PrinterStub(uuid4())


# ---------------------------------------------------------------------------
# 装置：确认码状态复位
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_used_tokens() -> None:
    ct.reset_used_tokens()
    yield
    ct.reset_used_tokens()


# ---------------------------------------------------------------------------
# 路径白名单
# ---------------------------------------------------------------------------


class TestPathWhitelist:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("cache", "cache"),
            ("cache/", "cache"),
            ("cache/job.gcode", "cache/job.gcode"),
            ("./cache/job.gcode", "cache/job.gcode"),
            ("model/挂件.3mf", "model/挂件.3mf"),
            ("timelapse/a.mp4", "timelapse/a.mp4"),
            # 绝对路径但落在白名单内：白名单挡的不是「以 / 开头」而是逃出白名单
            ("/cache/x", "cache/x"),
        ],
    )
    def test_allowed(self, raw: str, expected: str) -> None:
        assert pf.normalize_rel_path(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "..",
            "../cache/x",
            "cache/../model",
            "cache/../../etc",
            "/etc/passwd",
            "C:/Windows/x",
            "C:\\cache\\x",
            "foo/bar.gcode",
            "cache\\..\\etc",
        ],
    )
    def test_rejected(self, raw: str) -> None:
        with pytest.raises(pf.PrinterFilesError) as excinfo:
            pf.normalize_rel_path(raw)
        assert excinfo.value.reason == "path"

    def test_message_chinese_without_credentials(self) -> None:
        with pytest.raises(pf.PrinterFilesError) as excinfo:
            pf.normalize_rel_path("cache/../x")
        assert "白名单" in excinfo.value.message or ".." in excinfo.value.message
        assert ACCESS_CODE not in excinfo.value.message


# ---------------------------------------------------------------------------
# 日志脱敏与时间解析（纯函数）
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_mask_serial(self) -> None:
        assert pf._mask_serial("SERIAL-T42") == "SERI****42"
        assert pf._mask_serial("SHORT") == "SH****"

    def test_mask_ip(self) -> None:
        assert pf._mask_ip("192.168.1.50") == "192.168.*.*"
        assert pf._mask_ip("host") == "*.*.*.*"

    def test_parse_mlsd_time(self) -> None:
        ts = pf._parse_mlsd_time("20260101010101")
        assert ts is not None
        assert time.strftime("%Y%m%d%H%M%S", time.gmtime(ts)) == "20260101010101"
        assert pf._parse_mlsd_time("") is None
        assert pf._parse_mlsd_time("garbage") is None

    def test_parse_mdtm_response(self) -> None:
        assert pf._parse_mdtm_response("213 20260101010101") is not None
        assert pf._parse_mdtm_response("550 nope") is None
        assert pf._parse_mdtm_response("213 garbage") is None

    def test_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FTPS_TIMEOUT_S", "3.5")
        assert pf.ftps_timeout_s() == pytest.approx(3.5)
        monkeypatch.setenv("FTPS_TIMEOUT_S", "-1")
        assert pf.ftps_timeout_s() == pf.DEFAULT_FTPS_TIMEOUT_S
        monkeypatch.setenv("FILE_DOWNLOAD_MAX_MB", "1")
        assert pf.download_max_bytes() == 1024 * 1024
        monkeypatch.setenv("FTPS_ALLOW_INSECURE_TLS", "false")
        assert pf.ftps_allow_insecure_tls() is False
        monkeypatch.setenv("FTPS_ALLOW_INSECURE_TLS", "1")
        assert pf.ftps_allow_insecure_tls() is True

    def test_stat_file_uses_size_and_mdtm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.files["job.3mf"] = b"hello"
        fake.listing["cache"] = [("job.3mf", 5, "20260102030405", "file")]
        monkeypatch.setattr(pf, "_new_ftp_tls", lambda context, timeout: fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            stat = client.stat_file("cache/job.3mf")

        assert stat["path"] == "cache/job.3mf"
        assert stat["size"] == 5
        assert stat["mtime"] is not None

    def test_stat_file_falls_back_to_listing_when_mdtm_unsupported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeFTPS()
        fake.files["job.3mf"] = b"hello"
        fake.listing["cache"] = [("job.3mf", 5, "20260102030405", "file")]

        def _no_mdtm(name: str) -> str:
            raise ftplib.error_perm("500 MDTM not implemented")

        fake.mdtm = _no_mdtm  # type: ignore[method-assign]
        monkeypatch.setattr(pf, "_new_ftp_tls", lambda context, timeout: fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            stat = client.stat_file("cache/job.3mf")

        assert stat["size"] == 5
        assert stat["mtime"] is not None


# ---------------------------------------------------------------------------
# implicit FTPS：连接后必须保留地址族供被动数据连接使用
# ---------------------------------------------------------------------------


class TestImplicitFTPSConnect:
    def test_connect_sets_af_for_passive_data_commands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class RawSocket:
            family = socket.AF_INET

            def close(self) -> None:
                pass

        class WrappedSocket:
            def __init__(self, family: int) -> None:
                self.family = family

            def makefile(self, *args: Any, **kwargs: Any) -> io.StringIO:
                return io.StringIO("220 fake\r\n")

            def getpeername(self) -> tuple[str, int]:
                return ("192.168.1.50", 990)

            def close(self) -> None:
                pass

        class FakeContext:
            def wrap_socket(self, sock: RawSocket) -> WrappedSocket:
                return WrappedSocket(sock.family)

        monkeypatch.setattr(
            pf.socket, "create_connection", lambda *args, **kwargs: RawSocket()
        )
        ftp = pf._ImplicitFTPS(context=FakeContext(), timeout=2.0)  # type: ignore[arg-type]
        ftp.getresp = lambda: "220 fake"  # type: ignore[method-assign]

        assert ftp.connect("192.168.1.50", 990, timeout=2.0) == "220 fake"
        assert ftp.af == socket.AF_INET
        ftp.sendcmd = (  # type: ignore[method-assign]
            lambda _cmd: "227 Entering Passive Mode (192,168,1,50,4,1)"
        )
        assert ftp.makepasv() == ("192.168.1.50", 1025)


# ---------------------------------------------------------------------------
# 服务层（假客户端注入）
# ---------------------------------------------------------------------------


class TestServiceLayer:
    def _patch(self, monkeypatch: pytest.MonkeyPatch, fake: FakeFTPS) -> FakeFTPS:
        """注入假客户端工厂：每次 connect 都返回同一个 fake（断言直接用 fake）。"""
        monkeypatch.setattr(pf, "_new_ftp_tls", lambda context, timeout: fake)
        return fake

    def test_list_dir_mlsd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.listing["cache"] = [
            ("job1.gcode", 1234, "20260101010101", "file"),
            ("job2.3mf", 4567, "20260102030405", "file"),
            ("sub", 0, "20260101010101", "dir"),
        ]
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            entries = client.list_dir("cache")

        names = {e["name"] for e in entries}
        assert names == {"job1.gcode", "job2.3mf", "sub"}
        by_name = {e["name"]: e for e in entries}
        assert by_name["job1.gcode"]["size"] == 1234
        assert by_name["job1.gcode"]["mtime"] is not None
        assert by_name["sub"]["type"] == "dir"
        # 连接方式：implicit TLS 990 + bblp 登录 + prot_p
        assert fake.port == 990 and fake.protected and fake.logged_in

    def test_list_dir_fallback_nlst(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.no_mlsd = True
        fake.listing["cache"] = [("a.gcode", 10, "20260101010101", "file")]
        fake.files["a.gcode"] = b"x" * 10
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            entries = client.list_dir("cache")

        assert [e["name"] for e in entries] == ["a.gcode"]
        assert entries[0]["size"] == 10
        assert entries[0]["mtime"] is not None

    def test_list_dir_fallback_on_502_uses_full_remote_size_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeFTPS()
        fake.mlsd_error = ftplib.error_perm("502 Command not implemented")
        fake.listing["cache"] = [
            ("job.3mf", 5, "20260102030405", "file"),
            ("job.gcode", 9, "20260102030406", "file"),
        ]
        fake.files["job.3mf"] = b"x" * 5
        fake.files["job.gcode"] = b"x" * 9
        calls: list[str] = []
        original_size = fake.size
        original_mdtm = fake.mdtm

        def recording_size(name: str) -> int:
            calls.append(name)
            return original_size(name)

        def recording_mdtm(name: str) -> str:
            calls.append(name)
            return original_mdtm(name)

        fake.size = recording_size  # type: ignore[method-assign]
        fake.mdtm = recording_mdtm  # type: ignore[method-assign]
        self._patch(monkeypatch, fake)

        with pf.PrinterFilesClient(make_service_printer()) as client:
            entries = client.list_dir("cache")

        assert [e["name"] for e in entries] == ["job.3mf", "job.gcode"]
        assert [e["size"] for e in entries] == [5, 9]
        assert "cache/job.3mf" in calls
        assert "cache/job.gcode" in calls

    def test_list_dir_nlst_missing_path_maps_to_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeFTPS()
        fake.no_mlsd = True

        def missing(_path: str = ".") -> list[str]:
            raise ftplib.error_perm("550 No such directory")

        fake.nlst = missing  # type: ignore[method-assign]
        self._patch(monkeypatch, fake)

        with pf.PrinterFilesClient(make_service_printer()) as client:
            with pytest.raises(pf.PrinterFilesError) as excinfo:
                client.list_dir("model")
        assert excinfo.value.reason == "not_found"

    def test_download_bytes_and_dest(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        fake = FakeFTPS()
        fake.listing["cache"] = [("job.3mf", 4, "20260101010101", "file")]
        fake.files["job.3mf"] = b"abc" + bytes(range(256))  # > blocksize 切块
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        dest = tmp_path / "out.bin"
        with pf.PrinterFilesClient(printer) as client:
            data = client.download("cache/job.3mf")
            with dest.open("wb") as handle:
                streamed = client.download("cache/job.3mf", dest=handle)

        assert data == b"abc" + bytes(range(256))
        assert streamed == data
        assert dest.read_bytes() == data

    def test_download_size_precheck(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.files["cache/big.gcode"] = b"x" * 300
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            with pytest.raises(pf.PrinterFilesError) as excinfo:
                client.download("cache/big.gcode", max_bytes=200)
        assert excinfo.value.reason == "size"

    def test_download_size_mid_transfer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SIZE 不可用时在接收过程中计数拦断。"""
        fake = FakeFTPS()

        def broken_size(name: str) -> int:
            raise ftplib.error_perm("550 not supported")

        fake.size = broken_size  # type: ignore[method-assign]
        fake.files["cache/big.gcode"] = b"y" * 500
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            with pytest.raises(pf.PrinterFilesError) as excinfo:
                client.download("cache/big.gcode", max_bytes=200)
        assert excinfo.value.reason == "size"

    def test_delete_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pf.PrinterFilesClient(printer) as client:
            client.delete("cache/old.gcode")

        assert fake.deleted == ["cache/old.gcode"]

    # -- 异常映射 -----------------------------------------------------------

    def test_connect_timeout_maps_to_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.connect_error = socket.timeout("timed out")
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pytest.raises(pf.PrinterFilesError) as excinfo:
            with pf.PrinterFilesClient(printer) as client:
                client.list_dir("cache")
        assert excinfo.value.reason == "timeout"

    def test_connect_refused_maps_to_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.connect_error = ConnectionRefusedError()
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pytest.raises(pf.PrinterFilesError) as excinfo:
            with pf.PrinterFilesClient(printer) as client:
                client.list_dir("cache")
        assert excinfo.value.reason == "connect"
        assert "连接失败" in excinfo.value.message

    def test_auth_failure_maps_to_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.login_error = ftplib.error_perm("530 Login incorrect")
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pytest.raises(pf.PrinterFilesError) as excinfo:
            with pf.PrinterFilesClient(printer) as client:
                client.list_dir("cache")
        assert excinfo.value.reason == "auth"
        # 凭据绝不进错误消息
        assert ACCESS_CODE not in str(excinfo.value)
        assert ACCESS_CODE not in excinfo.value.message

    def test_missing_path_maps_to_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.mlsd_error = ftplib.error_perm("550 No such directory")
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pytest.raises(pf.PrinterFilesError) as excinfo:
            with pf.PrinterFilesClient(printer) as client:
                client.list_dir("cache")
        assert excinfo.value.reason == "not_found"
        assert "不存在" in excinfo.value.message

    def test_context_closes_on_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeFTPS()
        fake.connect_error = ConnectionRefusedError()
        self._patch(monkeypatch, fake)
        printer = make_service_printer()

        with pytest.raises(pf.PrinterFilesError):
            with pf.PrinterFilesClient(printer):
                pass
        # connect 失败时 _ftp 未赋值，但工厂实例应尝试被关闭（不泄漏）

    def test_close_without_connect_raises_error(self) -> None:
        printer = make_service_printer()
        client = pf.PrinterFilesClient(printer)
        with pytest.raises(pf.PrinterFilesError) as excinfo:
            client.list_dir("cache")
        assert excinfo.value.reason == "connect"

    def test_bad_access_code_maps_to_credentials(self) -> None:
        printer = _PrinterStub(uuid4(), bad_code=True)
        # 解密发生在构造时：坏密文直接抛 credentials 错误（不回显密文）
        with pytest.raises(pf.PrinterFilesError) as excinfo:
            pf.PrinterFilesClient(printer)
        assert excinfo.value.reason == "credentials"
        assert "解密" in excinfo.value.message

    def test_tls_context_insecure_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[ssl.SSLContext] = []

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            created.append(context)
            return FakeFTPS()

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        printer = make_service_printer()
        with pf.PrinterFilesClient(printer):
            pass
        # 默认（FTPS_ALLOW_INSECURE_TLS 未设置）应跳过证书校验（自签证书）
        assert created and created[0].verify_mode == ssl.CERT_NONE

    def test_tls_context_strict_when_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[ssl.SSLContext] = []

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            created.append(context)
            return FakeFTPS()

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        monkeypatch.setenv("FTPS_ALLOW_INSECURE_TLS", "false")
        printer = make_service_printer()
        with pf.PrinterFilesClient(printer):
            pass
        assert created and created[0].verify_mode == ssl.CERT_REQUIRED


# ---------------------------------------------------------------------------
# API 层：列表 / 下载 / 删除（两阶段）
# ---------------------------------------------------------------------------


def _make_engine() -> Any:
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _seed_printer(engine: Any, *, serial: str = "SERIAL-T42") -> str:
    async def _run() -> str:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with maker() as session:
            printer = Printer(
                ip="192.168.1.50",
                serial=serial,
                alias="T4-2 测试机",
                model="A1",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
                status="online",
                link_used="lan",
            )
            session.add(printer)
            await session.commit()
            return str(printer.id)

    return asyncio.run(_run())


def _make_client(engine: Any) -> TestClient:
    app = FastAPI()
    app.include_router(pf_router.router)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_db() -> Any:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


class TestApiListFiles:
    def test_list_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        created, factory = make_fake_factory()
        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files?prefix=cache")

        assert resp.status_code == 200
        body = resp.json()
        assert body["prefix"] == "cache"
        assert body["count"] == 0
        # 全链路：连接 + 登录 + prot_p
        assert created and created[0].port == 990 and created[0].protected
        assert created[0].closed  # 用完关闭连接
        # 响应里没有凭据
        assert ACCESS_CODE not in resp.text

    def test_list_404_unknown_printer(self) -> None:
        engine = _make_engine()
        _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{uuid4()}/files")

        assert resp.status_code == 404

    def test_list_400_bad_prefix(self) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files", params={"prefix": "../x"})

        assert resp.status_code == 400
        assert "白名单" in resp.json()["detail"] or ".." in resp.json()["detail"]

    def test_list_502_connect_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        created: list[FakeFTPS] = []

        def broken_factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            fake.connect_error = ConnectionRefusedError()
            created.append(fake)
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", broken_factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files")

        assert resp.status_code == 502
        assert "连接失败" in resp.json()["detail"]
        assert ACCESS_CODE not in resp.text


class TestApiDownload:
    def test_download_200_streaming_headers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        created, _ = make_fake_factory()

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            fake.listing["cache"] = [("挂件.gcode", 5, "20260101010101", "file")]
            fake.files["挂件.gcode"] = b"hello"
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files/content", params={"path": "cache/挂件.gcode"})

        assert resp.status_code == 200
        assert resp.content == b"hello"
        disposition = resp.headers["content-disposition"]
        assert "attachment" in disposition
        # UTF-8 版文件名（中文）可解码回原名
        import urllib.parse

        assert "filename*=UTF-8''" in disposition
        encoded = disposition.split("filename*=UTF-8''", 1)[1]
        assert urllib.parse.unquote(encoded) == "挂件.gcode"
        # 临时文件在响应完成后被清理
        leftovers = glob.glob(str(Path(tempfile.gettempdir()) / "printer-file-*"))
        assert leftovers == []
        # 响应不含凭据
        assert ACCESS_CODE not in resp.text

    def test_download_413_over_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        monkeypatch.setenv("FILE_DOWNLOAD_MAX_MB", "1")

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            fake.files["cache/big.gcode"] = b"x" * (2 * 1024 * 1024)
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files/content", params={"path": "cache/big.gcode"})

        assert resp.status_code == 413
        assert "上限" in resp.json()["detail"]

    def test_download_404_unknown_printer(self) -> None:
        engine = _make_engine()
        _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{uuid4()}/files/content", params={"path": "cache/x.gcode"})

        assert resp.status_code == 404

    def test_download_400_bad_path(self) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files/content", params={"path": "foo/bar.gcode"})

        assert resp.status_code == 400

    def test_download_404_missing_remote(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            return FakeFTPS(context=context, timeout=timeout)

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files/content", params={"path": "cache/nope.gcode"})

        assert resp.status_code == 404
        assert "不存在" in resp.json()["detail"]

    def test_download_502_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            fake.connect_error = socket.timeout("timed out")
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)

        resp = client.get(f"/printers/{printer_id}/files/content", params={"path": "cache/x.gcode"})

        assert resp.status_code == 502
        assert "超时" in resp.json()["detail"]


class TestApiDeleteTwoPhase:
    def _setup_ok_printer(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, list[FakeFTPS]]:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        created: list[FakeFTPS] = []

        def factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            created.append(fake)
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", factory)
        client = _make_client(engine)
        return client, printer_id, created

    def test_first_call_requires_confirm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, printer_id, created = self._setup_ok_printer(monkeypatch)

        resp = client.delete(f"/printers/{printer_id}/files", params={"path": "cache/old.gcode"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["require_confirm"] is True
        assert body["action"] == "delete_file"
        assert body["path"] == "cache/old.gcode"
        assert "不可恢复" in body["impact"]
        assert body["confirm_token"].startswith("c1.")
        # 首调不执行删除
        assert created == []
        assert ACCESS_CODE not in resp.text

    def test_confirmed_delete_executes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, printer_id, created = self._setup_ok_printer(monkeypatch)

        first = client.delete(f"/printers/{printer_id}/files", params={"path": "cache/old.gcode"})
        token = first.json()["confirm_token"]

        resp = client.delete(
            f"/printers/{printer_id}/files", params={"path": "cache/old.gcode", "confirm_token": token}
        )

        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert created and created[0].deleted == ["cache/old.gcode"]
        # 确认码被消费
        assert ct.token_is_used(token) is True

    def test_token_reuse_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, printer_id, _ = self._setup_ok_printer(monkeypatch)

        first = client.delete(f"/printers/{printer_id}/files", params={"path": "cache/a.gcode"})
        token = first.json()["confirm_token"]
        client.delete(
            f"/printers/{printer_id}/files", params={"path": "cache/a.gcode", "confirm_token": token}
        )

        resp = client.delete(
            f"/printers/{printer_id}/files", params={"path": "cache/a.gcode", "confirm_token": token}
        )

        assert resp.status_code == 400
        assert "重放" in resp.json()["detail"] or "已被使用" in resp.json()["detail"]

    def test_token_path_mismatch_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, printer_id, created = self._setup_ok_printer(monkeypatch)

        first = client.delete(f"/printers/{printer_id}/files", params={"path": "cache/a.gcode"})
        token = first.json()["confirm_token"]

        resp = client.delete(
            f"/printers/{printer_id}/files", params={"path": "cache/b.gcode", "confirm_token": token}
        )

        assert resp.status_code == 400
        # 不该删错文件
        assert created == []

    def test_bad_path_rejected_before_confirm(self) -> None:
        engine = _make_engine()
        printer_id = _seed_printer(engine)
        client = _make_client(engine)

        resp = client.delete(f"/printers/{printer_id}/files", params={"path": "../etc/x"})

        assert resp.status_code == 400

    def test_delete_404_unknown_printer(self) -> None:
        engine = _make_engine()
        _seed_printer(engine)
        client = _make_client(engine)

        resp = client.delete(f"/printers/{uuid4()}/files", params={"path": "cache/x.gcode"})

        assert resp.status_code == 404

    def test_delete_ftps_failure_does_not_burn_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, printer_id, created = self._setup_ok_printer(monkeypatch)

        first = client.delete(f"/printers/{printer_id}/files", params={"path": "cache/x.gcode"})
        token = first.json()["confirm_token"]

        # 第二次执行时连接失败
        def failing_factory(context: Any, timeout: Any) -> FakeFTPS:
            fake = FakeFTPS(context=context, timeout=timeout)
            fake.delete_error = ftplib.error_perm("550 no such file")
            created.append(fake)
            return fake

        monkeypatch.setattr(pf, "_new_ftp_tls", failing_factory)
        resp = client.delete(
            f"/printers/{printer_id}/files", params={"path": "cache/x.gcode", "confirm_token": token}
        )

        assert resp.status_code == 404  # 550 → not_found
        # 预检/执行失败不烧码：token 仍可用于重试
        assert ct.token_is_used(token) is False


# ---------------------------------------------------------------------------
# T4-2c：POST /plate-merger/artifacts/from-printer
# ---------------------------------------------------------------------------


def _zip_3mf_bytes(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _prepare_pm_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(plate_merger_router, "_UPLOAD_DIR", upload_dir)
    return upload_dir


def _fake_factory_for(
    files: dict[str, bytes], listing: list[tuple[str, int, str, str]] | None = None
) -> Any:
    def factory(context: Any, timeout: Any) -> FakeFTPS:
        fake = FakeFTPS(context=context, timeout=timeout)
        if listing is not None:
            fake.listing["cache"] = listing
        for name, data in files.items():
            fake.files[name] = data
        return fake

    return factory


def _stateful_ftp(state: dict[str, Any]) -> Any:
    """可跨多次连接共享文件/清单状态，并统计 RETR 次数的假客户端工厂。"""

    class CountingFake(FakeFTPS):
        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> None:
            state["downloads"] = int(state.get("downloads", 0)) + 1
            super().retrbinary(cmd, callback, blocksize)

    def factory(context: Any, timeout: Any) -> FakeFTPS:
        fake = CountingFake(context=context, timeout=timeout)
        fake.files = dict(state["files"])
        fake.listing = {"cache": list(state.get("listing") or [])}
        return fake

    return factory


def _run_with_db(scenario: Any) -> Any:
    async def runner() -> Any:
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                return await scenario(session)
        finally:
            await engine.dispose()

    return asyncio.run(runner())


class TestFromPrinter:
    def test_auto_pick_latest_3mf_registers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        old_data = _zip_3mf_bytes(source_3mf_members(layer_count=2))
        new_data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        monkeypatch.setattr(
            pf,
            "_new_ftp_tls",
            _fake_factory_for(
                {"cache/old.3mf": old_data, "cache/新作业.3mf": new_data},
                listing=[
                    ("old.3mf", len(old_data), "20260101010101", "file"),
                    ("新作业.3mf", len(new_data), "20260102030405", "file"),
                    ("notes.txt", 10, "20260103040506", "file"),
                ],
            ),
        )

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            return await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id), db=session
            )

        result = _run_with_db(scenario)

        # 自动选了 mtime 最新的 新作业.3mf
        assert result["printer_path"] == "cache/新作业.3mf"
        assert result["kind"] == "source_3mf"
        assert result["layer_count"] == 3
        assert result["file_name"].endswith("_.3mf") or result["file_name"].endswith(".3mf")
        stored = upload_dir / result["file_name"]
        assert stored.is_file()
        assert stored.read_bytes() == new_data
        assert ACCESS_CODE not in str(result)

    def test_explicit_path_registers(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members())
        monkeypatch.setattr(pf, "_new_ftp_tls", _fake_factory_for({"cache/specific.3mf": data}))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            return await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/specific.3mf"),
                db=session,
            )

        result = _run_with_db(scenario)
        assert result["printer_path"] == "cache/specific.3mf"
        assert result["layer_count"] == 3
        assert (upload_dir / result["file_name"]).read_bytes() == data

    def test_repeated_same_printer_path_reuses_without_redownload(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        state: dict[str, Any] = {
            "files": {"job.3mf": data},
            "listing": [("job.3mf", len(data), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            first = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            second = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            artifacts = (await session.execute(select(MergedArtifact))).scalars().all()
            return {"first": first, "second": second, "count": len(artifacts)}

        result = _run_with_db(scenario)
        assert result["first"]["reused"] is False
        assert result["second"]["reused"] is True
        assert result["second"]["id"] == result["first"]["id"]
        assert result["second"]["file_name"] == result["first"]["file_name"]
        assert result["second"]["layer_count"] == 3
        assert result["count"] == 1
        assert state["downloads"] == 1
        assert (upload_dir / result["first"]["file_name"]).read_bytes() == data

    def test_changed_content_overwrites_same_artifact(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        data1 = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        data2 = _zip_3mf_bytes(source_3mf_members(layer_count=2))
        state: dict[str, Any] = {
            "files": {"job.3mf": data1},
            "listing": [("job.3mf", len(data1), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            first = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            state["files"]["job.3mf"] = data2
            state["listing"] = [("job.3mf", len(data2), "20260102000000", "file")]
            second = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            artifacts = (await session.execute(select(MergedArtifact))).scalars().all()
            return {"first": first, "second": second, "count": len(artifacts)}

        result = _run_with_db(scenario)
        assert result["first"]["reused"] is False
        assert result["second"]["reused"] is False
        assert result["second"]["id"] == result["first"]["id"]
        assert result["second"]["layer_count"] == 2
        assert result["count"] == 1
        assert state["downloads"] == 2
        assert (upload_dir / result["second"]["file_name"]).read_bytes() == data2
        assert result["second"]["md5"] != result["first"]["md5"]

    def test_same_size_new_mtime_redownloads(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        state: dict[str, Any] = {
            "files": {"job.3mf": data},
            "listing": [("job.3mf", len(data), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            first = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            state["listing"] = [("job.3mf", len(data), "20260102000000", "file")]
            second = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            return {"first": first, "second": second}

        result = _run_with_db(scenario)
        assert result["first"]["reused"] is False
        assert result["second"]["reused"] is False
        assert result["second"]["id"] == result["first"]["id"]
        assert state["downloads"] == 2

    def test_missing_local_file_forces_redownload(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        state: dict[str, Any] = {
            "files": {"job.3mf": data},
            "listing": [("job.3mf", len(data), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            first = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            (upload_dir / first["file_name"]).unlink()
            second = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            return {"first": first, "second": second}

        result = _run_with_db(scenario)
        assert result["second"]["reused"] is False
        assert result["second"]["id"] == result["first"]["id"]
        assert state["downloads"] == 2
        assert (upload_dir / result["second"]["file_name"]).read_bytes() == data

    def test_corrupt_replacement_keeps_previous_artifact_and_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        state: dict[str, Any] = {
            "files": {"job.3mf": data},
            "listing": [("job.3mf", len(data), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            first = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=printer.id, path="cache/job.3mf"),
                db=session,
            )
            state["files"]["job.3mf"] = b"not a zip"
            state["listing"] = [("job.3mf", 9, "20260102000000", "file")]
            status = None
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(
                        printer_id=printer.id, path="cache/job.3mf"
                    ),
                    db=session,
                )
            except HTTPException as exc:
                status = exc.status_code
            artifact = (
                await session.execute(select(MergedArtifact))
            ).scalars().one()
            return {
                "first": first,
                "status": status,
                "md5": artifact.md5,
                "options": artifact.options_json,
            }

        result = _run_with_db(scenario)
        assert result["status"] == 422
        assert state["downloads"] == 2
        assert result["md5"] == result["first"]["md5"]
        assert result["options"]["layer_count"] == 3
        files = [p for p in upload_dir.iterdir() if p.is_file()]
        assert len(files) == 1
        assert files[0].name == result["first"]["file_name"]
        assert files[0].read_bytes() == data

    def test_different_printers_same_path_do_not_collide(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)
        data = _zip_3mf_bytes(source_3mf_members(layer_count=3))
        state: dict[str, Any] = {
            "files": {"job.3mf": data},
            "listing": [("job.3mf", len(data), "20260101010101", "file")],
            "downloads": 0,
        }
        monkeypatch.setattr(pf, "_new_ftp_tls", _stateful_ftp(state))

        async def scenario(session: AsyncSession) -> dict:
            p1 = Printer(
                ip="192.168.1.50",
                serial="SERIAL-1",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            p2 = Printer(
                ip="192.168.1.51",
                serial="SERIAL-2",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add_all([p1, p2])
            await session.commit()
            r1 = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=p1.id, path="cache/job.3mf"),
                db=session,
            )
            r2 = await plate_merger_router.register_from_printer(
                plate_merger_router.FromPrinterIn(printer_id=p2.id, path="cache/job.3mf"),
                db=session,
            )
            count = len((await session.execute(select(MergedArtifact))).scalars().all())
            return {"r1": r1, "r2": r2, "count": count}

        result = _run_with_db(scenario)
        assert result["r1"]["reused"] is False
        assert result["r2"]["reused"] is False
        assert result["r1"]["file_name"] != result["r2"]["file_name"]
        assert result["count"] == 2
        assert state["downloads"] == 2

    def test_corrupt_3mf_422_and_no_residue(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir = _prepare_pm_dirs(monkeypatch, tmp_path)
        monkeypatch.setattr(pf, "_new_ftp_tls", _fake_factory_for({"cache/broken.3mf": b"not a zip"}))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(
                        printer_id=printer.id, path="cache/broken.3mf"
                    ),
                    db=session,
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 422
        assert "解析失败" in result["detail"]
        # 失败不留残留文件
        assert list(upload_dir.iterdir()) == []

    def test_no_3mf_in_cache_404(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)
        monkeypatch.setattr(pf, "_new_ftp_tls", _fake_factory_for({}, listing=[]))

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(printer_id=printer.id), db=session
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 404
        assert "没有 .3mf" in result["detail"]

    def test_size_limit_413(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)
        monkeypatch.setenv("FILE_DOWNLOAD_MAX_MB", "1")
        monkeypatch.setattr(
            pf, "_new_ftp_tls", _fake_factory_for({"cache/huge.3mf": b"x" * (2 * 1024 * 1024)})
        )

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(
                        printer_id=printer.id, path="cache/huge.3mf"
                    ),
                    db=session,
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 413
        assert "上限" in result["detail"]

    def test_unknown_printer_404(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(printer_id=uuid4(), path="cache/a.3mf"),
                    db=session,
                )
            except HTTPException as exc:
                return {"status": exc.status_code}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 404

    def test_non_3mf_path_rejected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_pm_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-T42",
                lan_access_code_enc=encrypt_str(settings.app_secret_key, ACCESS_CODE),
            )
            session.add(printer)
            await session.commit()
            try:
                await plate_merger_router.register_from_printer(
                    plate_merger_router.FromPrinterIn(
                        printer_id=printer.id, path="cache/job.gcode"
                    ),
                    db=session,
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 400
        assert ".3mf" in result["detail"]
