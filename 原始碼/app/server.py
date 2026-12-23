"""本機網頁伺服器：提供介面與控制 API，只接受這台電腦的連線（手機遙控另見 phone.py）。"""

import argparse
import asyncio
import logging
import re
import socket
import struct
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .device import DemoDevice, DeviceError, RealDevice
from .engine import Engine
from .phone import REMOTE_FLAG, PhoneAccess
from .wireless import Pairing, WirelessDevice

STATIC = Path(__file__).parent / "static"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
RECOVER_TRIES = 30
RECOVER_INTERVAL = 2.0
AUTO_INTERVAL = 2.5
SIMPLE_PATHS = {
    "/", "/api/status", "/api/developer-mode/reveal", "/api/teleport", "/api/clear",
    "/api/route", "/api/route/pause", "/api/route/stop", "/api/speed", "/offline/{name}.pmtiles",
}
# 簡單版的路線只用走路的速度（km/h）
WALK_SPEEDS = (3.0, 5.0, 6.5)
MAP_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")

logger = logging.getLogger("pikmin_ios_vpn.server")


def read_map_header(path: Path) -> Optional[dict]:
    """讀 PMTiles v3 檔頭：範圍與縮放層級。不是 PMTiles v3 就回傳 None。"""
    try:
        with open(path, "rb") as f:
            header = f.read(127)
    except OSError:
        return None
    if len(header) < 127 or header[:7] != b"PMTiles" or header[7] != 3:
        return None
    min_zoom, max_zoom = header[100], header[101]
    west, south, east, north = (v / 1e7 for v in struct.unpack_from("<4i", header, 102))
    return {"minzoom": min_zoom, "maxzoom": max_zoom, "bounds": [[south, west], [north, east]]}


def offline_maps() -> dict:
    """內建的離線地圖檔（maps\\*.pmtiles）：打包版放在 exe 旁邊，原始碼版放在專案資料夾。

    回傳 {名稱: {"path", "minzoom", "maxzoom", "bounds"}}；同名時打包版旁邊的優先。
    """
    roots = [Path(sys.executable).parent] if getattr(sys, "frozen", False) else []
    roots.append(Path(__file__).resolve().parent.parent)
    found: dict = {}
    for root in roots:
        folder = root / "maps"
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.pmtiles")):
            name = path.stem.lower()
            if name in found or not MAP_NAME.match(name):
                continue
            header = read_map_header(path)
            if header is not None:
                found[name] = {"path": path, **header}
    return found


def wired(device: dict) -> bool:
    """簡單版只用傳輸線：略過 Wi-Fi 連線的 iPhone。"""
    return not str(device.get("connection", "")).startswith("Wi-Fi") and not device["udid"].startswith("wifi:")


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)


class DeviceRef(BaseModel):
    udid: str = Field(min_length=1, max_length=100)


class Joystick(BaseModel):
    bearing: Optional[float] = Field(default=None, ge=0, le=360, allow_inf_nan=False)


class Speed(BaseModel):
    kmh: float = Field(gt=0, le=1000, allow_inf_nan=False)


class RouteRequest(BaseModel):
    points: List[Point] = Field(min_length=2, max_length=50000)
    loop: bool = False
    circle: bool = False


class Pause(BaseModel):
    paused: bool


class Demo(BaseModel):
    enabled: bool


class Toggle(BaseModel):
    enabled: bool


class RealPosition(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lon: float = Field(ge=-180, le=180, allow_inf_nan=False)
    accuracy: Optional[float] = Field(default=None, ge=0, le=100000, allow_inf_nan=False)


def create_app(
    device=None,
    demo: bool = False,
    wireless: bool = False,
    data_dir: Optional[Path] = None,
    simple: bool = False,
) -> FastAPI:
    """device 只在測試時指定；平常依 demo 決定一開始使用示範裝置或真的 iPhone。

    wireless=True 是無線版：可以用 Wi-Fi 配對並連線 iOS 27 以上的 iPhone。
    data_dir 存放手機遙控用的憑證；沒指定時放在暫存資料夾。
    simple=True 是簡單版：只用傳輸線，插上 iPhone 就自動連線，介面只有瞬移和清除。
    """
    wireless = wireless and not simple
    real = WirelessDevice if wireless else RealDevice
    marker = data_dir / "active-simulation.json" if data_dir is not None else None
    engine = Engine(device or (DemoDevice() if demo else real()), marker=marker)
    pairing = Pairing() if wireless else None

    async def recover() -> None:
        """上次程式沒有正常關閉、手機可能還在虛擬位置：看到那支 iPhone 就自動連線並清除。"""
        udid = engine.pending_clear
        logger.info("上次沒有正常清除虛擬定位，等待 iPhone 出現以自動清除")
        for _ in range(RECOVER_TRIES):
            if engine.pending_clear != udid or engine.info is not None:
                return
            if not engine.connecting:
                try:
                    devices = await engine.device.list_devices()
                    if any(d["udid"] == udid for d in devices):
                        await engine.connect(udid)
                        return
                except Exception as e:
                    logger.info("自動清除：還無法連線（%r）", e)
            await asyncio.sleep(RECOVER_INTERVAL)

    auto = {"waiting": True, "error": None}

    async def auto_connect() -> None:
        """簡單版：一直找有線連接的 iPhone，找到就自動連線；拔線後重新插上也會自動連回來。"""
        while True:
            if engine.info is None and not engine.connecting:
                udid = None
                try:
                    devices = [d for d in await engine.device.list_devices() if wired(d)]
                    auto["waiting"] = not devices
                    if not devices:
                        auto["error"] = None
                    else:
                        udid = devices[0]["udid"]
                        await engine.connect(udid)
                        auto["error"] = None
                        if engine.dirty:
                            # 上次拔線時手機還在虛擬位置：連回來先清乾淨，避免停在舊的虛擬位置
                            await engine.clear()
                except DeviceError as e:
                    auto["error"] = {"code": e.code, "message": e.message, "udid": udid}
                except Exception as e:
                    logger.warning("自動連線失敗", exc_info=True)
                    auto["error"] = {"code": "unknown", "message": f"連線失敗：{e}", "udid": None}
            await asyncio.sleep(AUTO_INTERVAL)

    @asynccontextmanager
    async def lifespan(_app):
        if simple:
            recovering = asyncio.create_task(auto_connect())  # 自動連線也會處理上次沒清除的虛擬定位
        else:
            recovering = asyncio.create_task(recover()) if engine.pending_clear else None
        yield
        if recovering is not None:
            recovering.cancel()
            await asyncio.gather(recovering, return_exceptions=True)
        await phone.stop()
        if pairing is not None:
            await pairing.cancel()
        await engine.release()  # 結束程式前強制清除虛擬定位

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    phone = PhoneAccess(app, folder=data_dir)
    app.state.phone = phone

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # 擋掉其他網站透過瀏覽器偷偷呼叫本機 API（CSRF / DNS rebinding）
        # 手機遙控的請求已經在 phone.Gate 檢查過通行碼和可用的功能
        remote = request.scope.get(REMOTE_FLAG, False)
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        local_ok = host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost") and (not origin or origin == f"http://{host}")
        if not remote and not local_ok:
            return JSONResponse({"code": "forbidden", "message": "只允許從本機介面操作。"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(DeviceError)
    async def device_error(_request, exc: DeviceError):
        return JSONResponse({"code": exc.code, "message": exc.message}, status_code=409)

    maps = offline_maps() if simple else {}
    if maps:
        logger.info("離線地圖：%s", "、".join(f"{n}（最大縮放 {m['maxzoom']}）" for n, m in maps.items()))

    @app.get("/offline/{name}.pmtiles")
    async def offline_tiles(name: str):
        # 地圖程式用 Range 請求只讀需要的片段，FileResponse 會處理；只提供 maps 資料夾裡找到的檔案
        info = maps.get(name)
        if info is None:
            return JSONResponse({"code": "no_offline_map", "message": "沒有這個離線地圖檔。"}, status_code=404)
        return FileResponse(info["path"], media_type="application/octet-stream")

    @app.get("/")
    async def index():
        return FileResponse(STATIC / ("simple.html" if simple else "index.html"))

    if not simple:

        @app.get("/m")
        async def mobile():
            return FileResponse(STATIC / "mobile.html")

    def current() -> dict:
        result = engine.status()
        if simple:
            result["simple"] = True
            result["auto"] = dict(auto)
            result["offline_maps"] = [{"name": n, **{k: v for k, v in m.items() if k != "path"}} for n, m in maps.items()]
            return result
        if pairing is not None:
            result["wireless"] = True
            result["pairing"] = pairing.status()
        result["phone"] = {"enabled": phone.enabled}
        return result

    @app.get("/api/status")
    async def status():
        return current()

    @app.get("/api/devices")
    async def devices():
        return await engine.device.list_devices()

    @app.post("/api/demo")
    async def set_demo(body: Demo):
        if body.enabled != engine.device.demo:
            if pairing is not None:
                await pairing.cancel()
            await engine.use_device(DemoDevice() if body.enabled else real())
        return current()

    @app.post("/api/connect")
    async def connect(body: DeviceRef):
        await engine.connect(body.udid)
        return current()

    @app.post("/api/disconnect")
    async def disconnect():
        await engine.release()
        return current()

    @app.post("/api/developer-mode/reveal")
    async def reveal(body: DeviceRef):
        await engine.device.reveal_developer_mode(body.udid)
        return {"ok": True}

    if pairing is not None:

        @app.post("/api/pair/start")
        async def pair_start():
            await pairing.start(engine.device)
            return current()

        @app.post("/api/pair/cancel")
        async def pair_cancel():
            await pairing.cancel()
            return current()

    @app.get("/api/phone")
    async def phone_status():
        return phone.status()

    @app.post("/api/phone")
    async def phone_toggle(body: Toggle):
        if body.enabled:
            try:
                await phone.start()
            except Exception as e:
                logging.getLogger("pikmin_ios_vpn.phone").warning("無法開啟手機遙控", exc_info=True)
                raise DeviceError("phone_failed", f"無法開啟手機遙控：{e}") from e
        else:
            await phone.stop()
        return phone.status()

    @app.post("/api/real-position")
    async def real_position(body: RealPosition):
        engine.set_real(body.lat, body.lon, body.accuracy)
        return current()

    @app.post("/api/teleport")
    async def teleport(body: Point):
        await engine.teleport(body.lat, body.lon)
        return current()

    @app.post("/api/clear")
    async def clear():
        await engine.clear()
        return current()

    @app.post("/api/joystick")
    async def joystick(body: Joystick):
        await engine.joystick(body.bearing)
        return current()

    @app.post("/api/speed")
    async def speed(body: Speed):
        if simple and body.kmh > max(WALK_SPEEDS):
            raise DeviceError("too_fast", "簡單版只能用走路的速度移動。")
        engine.speed = body.kmh
        return current()

    @app.post("/api/route")
    async def route(body: RouteRequest):
        await engine.start_route([(p.lat, p.lon) for p in body.points], body.loop, body.circle)
        return current()

    @app.post("/api/route/pause")
    async def pause(body: Pause):
        await engine.pause_route(body.paused)
        return current()

    @app.post("/api/route/stop")
    async def stop():
        await engine.stop_route()
        return current()

    if simple:
        # 簡單版只留下瞬移和清除需要的 API，其他功能（示範、搖桿、路線、手機遙控…）直接拿掉
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) in SIMPLE_PATHS]
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def bind(port: int) -> socket.socket:
    """指定的埠被占用時改用系統分配的空埠。"""
    sock = socket.socket()
    try:
        sock.bind((HOST, port))
    except OSError:
        sock.bind((HOST, 0))
    return sock


def main() -> None:
    parser = argparse.ArgumentParser(description="iPhone 虛擬定位控制台")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="不要自動開啟瀏覽器")
    parser.add_argument("--demo", action="store_true", help="使用假裝置試用介面，不需要 iPhone")
    parser.add_argument("--wireless", action="store_true", help="無線版：可用 Wi-Fi 配對 iOS 27 以上的 iPhone")
    parser.add_argument("--simple", action="store_true", help="簡單版：插上傳輸線自動連線，只能瞬移和清除")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if sys.platform == "win32":
        # pymobiledevice3 在 Windows 上需要 selector 事件迴圈
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    sock = bind(args.port)
    url = f"http://{HOST}:{sock.getsockname()[1]}"
    print(f"\n  pikmin_ios_vpn 控制台：{url}\n  按 Ctrl+C 結束（會自動恢復 iPhone 的真實定位）\n", flush=True)
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, (url,)).start()

    app = create_app(demo=args.demo, wireless=args.wireless, simple=args.simple)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=3))
    try:
        asyncio.run(server.serve(sockets=[sock]))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
