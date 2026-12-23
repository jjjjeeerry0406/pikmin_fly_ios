"""手機網頁遙控：讓同一個網路上的手機用瀏覽器打開控制頁。

平常 pikmin_ios_vpn 只接受這台電腦的連線。開啟遙控後，另外在所有網卡上開一個 HTTPS 埠：
- 用自簽憑證加密，手機的 Safari 也才允許頁面讀取 GPS（只有安全連線能用定位）
- 每次開啟產生新的通行碼，放在 QR Code 網址的 # 後面，不會出現在伺服器記錄裡
- 只開放控制頁和少數幾個 API：看狀態、移動、清除虛擬定位、回報手機 GPS
"""

import asyncio
import contextlib
import datetime
import ipaddress
import json
import logging
import secrets
import socket
import tempfile
from pathlib import Path
from typing import List, Optional

import segno
import uvicorn

logger = logging.getLogger("pikmin_ios_vpn.phone")

DEFAULT_PORT = 8766
START_TIMEOUT = 5
STOP_TIMEOUT = 5
TOKEN_HEADER = b"x-pikmin-ios-vpn-token"
PAGES = ("/m",)
APIS = {
    ("GET", "/api/status"),
    ("POST", "/api/teleport"),
    ("POST", "/api/clear"),
    ("POST", "/api/real-position"),
}
REMOTE_FLAG = "pikmin_ios_vpn.remote"


TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
SKIP_ADAPTERS = ("hyper-v", "vethernet", "virtualbox", "vmware", "wsl", "bluetooth", "wi-fi direct")


def is_tailscale(address: str, adapter: str = "") -> bool:
    return "tailscale" in adapter.lower() or ipaddress.ip_address(address) in TAILSCALE_NET


def interface_addresses() -> List[tuple]:
    """(位址, 網卡名稱)。用 ifaddr 列出所有網卡；沒有 ifaddr 時退回系統查詢。"""
    try:
        import ifaddr

        return [
            (ip.ip, adapter.nice_name)
            for adapter in ifaddr.get_adapters()
            for ip in adapter.ips
            if isinstance(ip.ip, str)
        ]
    except Exception:
        with contextlib.suppress(OSError):
            return [(info[4][0], "") for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    return []


def lan_addresses() -> List[str]:
    """手機可以連進來的 IPv4 位址：主要網卡排第一，Tailscale 排最後；略過虛擬機器等用不到的網卡。"""
    found = []
    with contextlib.suppress(OSError):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))  # 不會真的送出封包，只是讓系統選出預設網卡
            found.append(probe.getsockname()[0])
        finally:
            probe.close()
    names = {}
    for address, adapter in interface_addresses():
        if is_tailscale(address, adapter) or not any(word in adapter.lower() for word in SKIP_ADAPTERS):
            found.append(address)
            names.setdefault(address, adapter)
    result = []
    for address in found:
        ip = ipaddress.ip_address(address)
        if not (ip.is_loopback or ip.is_link_local or ip.is_unspecified) and address not in result:
            result.append(address)
    result.sort(key=lambda a: is_tailscale(a, names.get(a, "")))  # 穩定排序：一般網路在前
    return result


def tailscale_addresses() -> set:
    return {address for address, adapter in interface_addresses() if is_tailscale(address, adapter)}


def ensure_certificate(folder: Path):
    """回傳 (憑證, 私鑰) 路徑；第一次使用時產生自簽憑證。"""
    cert, key = folder / "phone-cert.pem", folder / "phone-key.pem"
    if cert.exists() and key.exists():
        return cert, key
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder.mkdir(parents=True, exist_ok=True)
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pikmin_ios_vpn")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("pikmin-ios-vpn.local")]), critical=False)
        .sign(private, hashes.SHA256())
    )
    key.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return cert, key


class _QuietServer(uvicorn.Server):
    """和主伺服器跑在同一個事件迴圈裡，不能再接管 Ctrl+C 等系統訊號。"""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


class Gate:
    """手機連進來的請求都先經過這裡：只放行控制頁和允許的 API，API 要帶通行碼。"""

    def __init__(self, app, access: "PhoneAccess") -> None:
        self.app = app
        self.access = access

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            # 主程式的啟動/結束流程不能在這裡再跑一次（結束時會中斷 iPhone），直接回報完成
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        if not self.allowed(scope):
            body = json.dumps({"code": "forbidden", "message": "通行碼不正確或手機遙控已關閉，請重新掃描 QR Code。"})
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"application/json; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": body.encode("utf-8")})
            return
        await self.app(dict(scope, **{REMOTE_FLAG: True}), receive, send)

    def allowed(self, scope) -> bool:
        token = self.access.token
        if token is None:
            return False
        method, path = scope["method"], scope["path"]
        if method == "GET" and (path in PAGES or path.startswith("/static/")):
            return True
        if (method, path) not in APIS:
            return False
        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin")
        if origin is not None and origin.decode("latin-1") != f"https://{host}":
            return False
        given = headers.get(TOKEN_HEADER, b"").decode("latin-1")
        return secrets.compare_digest(given, token)


class PhoneAccess:
    def __init__(self, app, folder: Optional[Path] = None, port: int = DEFAULT_PORT, host: str = "0.0.0.0") -> None:
        self.app = app
        self.host = host  # 測試時用 127.0.0.1，避免跳出防火牆詢問
        self.folder = folder or Path(tempfile.gettempdir()) / "pikmin_ios_vpn"
        self.port = port
        self.token: Optional[str] = None
        self.bound_port: Optional[int] = None
        self._server: Optional[uvicorn.Server] = None
        self._task: Optional[asyncio.Task] = None
        self._sock: Optional[socket.socket] = None
        self._lock_instance: Optional[asyncio.Lock] = None

    @property
    def _lock(self) -> asyncio.Lock:
        if self._lock_instance is None:
            self._lock_instance = asyncio.Lock()
        return self._lock_instance

    @property
    def enabled(self) -> bool:
        return self.token is not None

    def links(self) -> List[dict]:
        """每個可用位址一組網址和 QR Code：同一個網路用一般位址，不同網路用 Tailscale。"""
        if not self.enabled:
            return []
        tailscale = tailscale_addresses()
        links, lan_seen = [], False
        for address in lan_addresses():
            url = f"https://{address}:{self.bound_port}/m#t={self.token}"
            if address in tailscale:
                label = "手機在其他網路（行動網路、別的 Wi-Fi）：用 Tailscale"
            else:
                label = "手機和電腦在同一個 Wi-Fi" if not lan_seen else "同一個網路（其他網卡）"
                lan_seen = True
            links.append({"label": label, "url": url, "tailscale": address in tailscale})
        for link in links[:3]:
            link["qr"] = segno.make(link["url"], error="m").svg_inline(scale=4, border=2)
        return links

    def status(self) -> dict:
        links = self.links()
        return {
            "enabled": self.enabled,
            "links": links,
            "urls": [link["url"] for link in links],
            "tailscale": any(link["tailscale"] for link in links),
        }

    def _bind(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((self.host, self.port))
        except OSError:
            sock.bind((self.host, 0))
        return sock

    async def start(self) -> None:
        async with self._lock:
            if self.enabled:
                return
            cert, key = await asyncio.get_running_loop().run_in_executor(None, ensure_certificate, self.folder)
            sock = self._bind()
            config = uvicorn.Config(
                Gate(self.app, self),
                lifespan="off",  # 不可以再跑一次主程式的啟動/結束流程（結束時會中斷 iPhone）
                log_config=None,
                log_level="warning",
                ssl_certfile=str(cert),
                ssl_keyfile=str(key),
                timeout_graceful_shutdown=2,
            )
            server = _QuietServer(config)
            task = asyncio.create_task(server.serve(sockets=[sock]))
            for _ in range(START_TIMEOUT * 20):
                if server.started or task.done():
                    break
                await asyncio.sleep(0.05)
            if not server.started:
                server.should_exit = True
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(task, STOP_TIMEOUT)
                sock.close()
                raise RuntimeError("無法開啟手機遙控的連接埠")
            self._server, self._task, self._sock = server, task, sock
            self.bound_port = sock.getsockname()[1]
            self.token = secrets.token_urlsafe(18)
            logger.info("手機遙控已開啟，連接埠 %s", self.bound_port)

    async def stop(self) -> None:
        async with self._lock:
            server, task, sock = self._server, self._task, self._sock
            self._server = self._task = self._sock = None
            self.token = None
            self.bound_port = None
            if server is not None:
                server.should_exit = True
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(task, STOP_TIMEOUT)
            if sock is not None:
                sock.close()  # uvicorn 不會關掉外部傳入的 socket，不關的話埠會一直被占住
                logger.info("手機遙控已關閉")
