"""桌面版入口：在獨立視窗中開啟控制台，不需要瀏覽器。關閉視窗時恢復真實定位。"""

import argparse
import asyncio
import ctypes
import logging
import os
import sys
import threading
import webbrowser
import winreg
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .server import DEFAULT_PORT, HOST, bind, create_app

TITLE = "pikmin_ios_vpn 虛擬定位"
WIRELESS_TITLE = "pikmin_ios_vpn 虛擬定位（無線版）"
SIMPLE_TITLE = "pikmin_ios_vpn 簡單版"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "pikmin_ios_vpn"
WEBVIEW2_CLIENT = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_DOWNLOAD = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
ERROR_ALREADY_EXISTS = 183
SHUTDOWN_TIMEOUT = 20

logger = logging.getLogger("pikmin_ios_vpn.desktop")


def message(text: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x40)


def setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(DATA_DIR / "pikmin_ios_vpn.log", maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # 視窗程式沒有主控台，補上輸出位置，避免函式庫 print 時出錯
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def already_running():
    """回傳 (是否已有另一個視窗, 需要保留到程式結束的 handle)。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\pikmin_ios_vpn")
    return ctypes.get_last_error() == ERROR_ALREADY_EXISTS, handle


def has_webview2() -> bool:
    for root, prefix in (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"),
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
        (winreg.HKEY_CURRENT_USER, "Software"),
    ):
        try:
            with winreg.OpenKey(root, prefix + "\\" + WEBVIEW2_CLIENT) as key:
                if winreg.QueryValueEx(key, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


class ServerThread(threading.Thread):
    def __init__(self, demo: bool, wireless: bool = False, simple: bool = False) -> None:
        super().__init__(name="server", daemon=True)
        self.socket = bind(DEFAULT_PORT)
        self.socket.listen()  # 視窗可以先連進來排隊，不必等伺服器就緒
        self.url = f"http://{HOST}:{self.socket.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(create_app(demo=demo, wireless=wireless, data_dir=DATA_DIR, simple=simple), log_config=None, log_level="warning", timeout_graceful_shutdown=3)
        )

    def run(self) -> None:
        try:
            asyncio.run(self.server.serve(sockets=[self.socket]))
        except Exception:
            logger.exception("伺服器異常結束")

    def stop(self) -> None:
        """結束伺服器；過程中會恢復 iPhone 的真實定位。"""
        self.server.should_exit = True
        self.join(SHUTDOWN_TIMEOUT)


def allow_location(window, origin: str) -> None:
    """讓控制台頁面可以讀取電腦位置（恢復真實定位時顯示在地圖上）；只放行自己的頁面。

    pywebview 不處理 WebView2 的權限要求，沒處理時定位會被拒絕。
    """
    attached = []

    def on_permission(_, args) -> None:
        from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState

        if args.PermissionKind == CoreWebView2PermissionKind.Geolocation and str(args.Uri).startswith(origin):
            args.State = CoreWebView2PermissionState.Allow

    def attach() -> None:
        core = window.native.webview.CoreWebView2
        if core is not None and not attached:
            core.PermissionRequested += on_permission
            attached.append(True)

    def on_loaded() -> None:
        try:
            from System import Action

            window.native.Invoke(Action(attach))  # WebView2 只能在視窗執行緒操作
        except Exception:
            logger.exception("無法設定定位權限，地圖將不會顯示真實位置")

    window.events.loaded += on_loaded


def selftest() -> int:
    """打包後檢查：連接 iPhone 時才會用到的元件是否都包進來了。結果寫到記錄檔。"""
    try:
        from pymobiledevice3.remote import tunnel_service
        from pymobiledevice3.remote.userspace_tunnel import UserspaceTun

        async def tunnel() -> None:
            tunnel_service.USE_USERSPACE_TUNNEL = True
            tun = tunnel_service.create_tun_device()
            assert isinstance(tun, UserspaceTun)
            tun.addr, tun.mtu = "fd00::1", 1280
            await tun.up()
            await tun.close()

        asyncio.run(tunnel())
        import webview.platforms.winforms  # noqa: F401
        from pymobiledevice3.remote.tunnel_service import serve_pairable_host  # noqa: F401
        from app import wireless  # noqa: F401
        from developer_disk_image.repo import DeveloperDiskImageRepository  # noqa: F401
    except BaseException:
        logger.exception("自我檢查失敗")
        return 1
    logger.info("自我檢查通過")
    return 0


def main(wireless: bool = False, simple: bool = False) -> int:
    """wireless=True 是無線版（pikmin_ios_vpn-Wireless.exe）；simple=True 是簡單版（pikmin_ios_vpn-Simple.exe）。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", help="以示範模式開啟")
    parser.add_argument("--wireless", action="store_true", help="以無線版開啟")
    parser.add_argument("--simple", action="store_true", help="以簡單版開啟")
    parser.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    setup_logging()
    args = parser.parse_args()
    simple = simple or args.simple
    wireless = (wireless or args.wireless) and not simple
    title = SIMPLE_TITLE if simple else WIRELESS_TITLE if wireless else TITLE
    # pymobiledevice3 在 Windows 上需要 selector 事件迴圈
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if args.selftest:
        return selftest()

    running, _mutex = already_running()
    if running:
        # 完整版和簡單版共用同一個鎖：兩個同時控制同一支 iPhone 會互相干擾
        message("pikmin_ios_vpn 已經開啟了（可能是完整版或簡單版），請切換到原本的視窗。")
        return 0
    if not has_webview2():
        message("這台電腦缺少 Microsoft Edge WebView2。\n\n按「確定」後會開啟微軟的下載連結，安裝完再重新開啟 pikmin_ios_vpn。")
        webbrowser.open(WEBVIEW2_DOWNLOAD)
        return 1

    server = None
    try:
        import webview

        server = ServerThread(args.demo, wireless, simple)
        server.start()
        size = dict(width=1100, height=900) if simple else dict(width=1280, height=820)
        window = webview.create_window(title, server.url, min_size=(640, 520), **size)
        allow_location(window, server.url + "/")
        # 保留資料夾才記得住收藏和上次的地圖位置
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(DATA_DIR / ("webview-simple" if simple else "webview")))
        return 0
    except Exception as e:
        logger.exception("無法開啟視窗")
        message(f"pikmin_ios_vpn 無法開啟：{e}\n\n詳細記錄：{DATA_DIR / 'pikmin_ios_vpn.log'}")
        return 1
    finally:
        if server is not None:
            server.stop()


if __name__ == "__main__":
    sys.exit(main())
