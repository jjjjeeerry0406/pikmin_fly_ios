"""無線版：iOS 27 起可以從 iPhone 端發起無線配對，之後經由 Wi-Fi 連線改定位，不需要傳輸線。

配對：電腦在區域網路上廣播「可配對的電腦」，使用者在 iPhone 的
「設定 → 開發者 → 已配對的 Mac」點選這台電腦並輸入畫面上的 6 位數代碼。
配對記錄存在這台電腦上，之後在同一個網路裡就能直接連線。
"""

import asyncio
import logging
import platform
from contextlib import AsyncExitStack, suppress
from typing import Optional

from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier
from pymobiledevice3.remote.tunnel_service import (
    PairableHostInfo,
    PairingError,
    get_remote_pairing_tunnel_services,
    serve_pairable_host,
)
from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel

from .device import CLOSE_TIMEOUT, DemoDevice, DeviceError, Progress, RealDevice, translate

logger = logging.getLogger("pikmin_ios_vpn.wireless")

PREFIX = "wifi:"
SEARCH_TIMEOUT = 5  # 在區域網路上尋找已配對 iPhone 的秒數
PAIR_WAIT = 300  # 等 iPhone 開始配對的上限
DEMO_PIN = "246810"
DEMO_DELAYS = (2, 4)  # 示範：等手機點選這台電腦、輸入代碼的秒數


def wireless_records() -> list:
    """這台電腦存著的無線配對記錄：(識別碼, 記錄內容)。"""
    with suppress(OSError):
        return [(identifier, record) for identifier, _, record in iter_remote_pair_records_by_identifier()]
    return []


class WirelessDevice(RealDevice):
    """USB 照舊可用；另外列出已無線配對的 iPhone，並經由 Wi-Fi 連線。"""

    async def list_devices(self) -> list:
        try:
            usb = await super().list_devices()
        except DeviceError as e:
            # 沒裝 Apple Devices 時不能用傳輸線，但無線配對不需要它
            if e.code != "no_driver":
                raise
            usb = []
        wifi = [
            {
                "udid": PREFIX + identifier,
                "connection": "Wi-Fi（無線配對）",
                "name": record.get("peer_name") or "iPhone",
                "ios": None,
                "model": record.get("peer_model"),
            }
            for identifier, record in wireless_records()
        ]
        return usb + wifi

    async def connect(self, udid: str, progress: Progress) -> dict:
        if not udid.startswith(PREFIX):
            return await super().connect(udid, progress)
        identifier = udid[len(PREFIX):]
        records = dict(wireless_records())
        if identifier not in records:
            raise DeviceError("not_paired", "找不到這台 iPhone 的配對記錄，請重新用 Wi-Fi 配對。")

        await self.disconnect()
        stack = AsyncExitStack()

        async def provider() -> TunnelProvider:
            services = await get_remote_pairing_tunnel_services(
                bonjour_timeout=SEARCH_TIMEOUT, udid=identifier, first_address_only=True
            )
            for extra in services[1:]:
                with suppress(Exception):
                    await extra.close()
            if not services:
                raise DeviceError(
                    "wifi_not_found",
                    "在這個網路上找不到這台 iPhone。請解鎖手機、確認手機和電腦連同一個 Wi-Fi，"
                    "並在 Windows 防火牆允許 pikmin_ios_vpn 使用網路，再試一次。",
                )
            return TunnelProvider(services[0])

        try:
            progress("正在用 Wi-Fi 尋找 iPhone，請保持手機解鎖…")
            tunnel = UserspaceRsdTunnel(provider_factory=provider)
            self._location = await self._open_modern(stack, identifier, progress, tunnel)
            rsd = tunnel.rsd
            info = {
                "udid": udid,
                "name": records[identifier].get("peer_name") or "iPhone",
                "ios": rsd.product_version if rsd else None,
                "model": getattr(rsd, "product_type", None) or records[identifier].get("peer_model"),
            }
        except BaseException as e:
            self._tunnel = None
            self._location = None
            with suppress(Exception):
                await asyncio.wait_for(stack.aclose(), CLOSE_TIMEOUT)
            if isinstance(e, Exception):
                logger.warning("Wi-Fi 連線失敗", exc_info=True)
                raise translate(e) from e
            raise
        self._stack = stack
        self._udid = udid
        return info

    async def reveal_developer_mode(self, udid: str) -> None:
        if udid.startswith(PREFIX):
            raise DeviceError(
                "developer_mode_wifi", "經由 Wi-Fi 無法讓這個選項出現，請用傳輸線連接一次後再按這個按鈕。"
            )
        await super().reveal_developer_mode(udid)


def host_name() -> str:
    """iPhone 配對畫面上顯示的電腦名稱。"""
    return f"pikmin_ios_vpn（{platform.node() or '這台電腦'}）"[:60]


class Pairing:
    """管理一次無線配對：等待 iPhone → 顯示代碼 → 完成或失敗。"""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._reset()

    def _reset(self) -> None:
        self.state = "idle"  # idle / waiting / code / done / error
        self.pin: Optional[str] = None
        self.device: Optional[str] = None
        self.message: Optional[str] = None
        self.name = host_name()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict:
        return {"state": self.state, "pin": self.pin, "name": self.name, "device": self.device, "message": self.message}

    async def start(self, device) -> None:
        if self.running:
            return
        self._reset()
        self.state = "waiting"
        flow = self._demo(device) if isinstance(device, DemoDevice) else self._real()
        self._task = asyncio.create_task(self._run(flow))

    async def cancel(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(BaseException):
                await task
        self._reset()

    async def _run(self, flow) -> None:
        try:
            await flow
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._fail(
                f"等了 {PAIR_WAIT // 60} 分鐘都沒有 iPhone 開始配對。請確認手機已開啟開發者模式、和電腦在同一個 Wi-Fi，"
                "並停留在「已配對的 Mac」畫面。若這台電腦之前已經配對過，手機不會再列出它，可以直接到裝置清單連線。"
            )
        except PairingError as e:
            logger.warning("無線配對失敗", exc_info=True)
            self._fail(f"配對沒有完成，可能是代碼輸入錯誤，請再試一次。（{e}）")
        except OSError as e:
            logger.warning("無法開始無線配對", exc_info=True)
            self._fail(f"無法在這台電腦開始配對：{e}。請確認已連上 Wi-Fi，且 Windows 防火牆允許 pikmin_ios_vpn 使用網路。")
        except Exception as e:
            logger.warning("無線配對失敗", exc_info=True)
            self._fail(translate(e).message)

    def _fail(self, message: str) -> None:
        self.state = "error"
        self.pin = None
        self.message = message

    def _show_pin(self, pin: str) -> None:
        self.pin = pin
        self.state = "code"

    async def _real(self) -> None:
        result = await serve_pairable_host(PairableHostInfo(name=self.name), pin_callback=self._show_pin, timeout=PAIR_WAIT)
        self.pin = None
        self.device = result.peer_device.name or "iPhone"
        self.state = "done"
        logger.info("無線配對完成：%s", result.record_path)

    async def _demo(self, device: DemoDevice) -> None:
        await asyncio.sleep(DEMO_DELAYS[0])  # 模擬使用者在手機上點選這台電腦
        self._show_pin(DEMO_PIN)
        await asyncio.sleep(DEMO_DELAYS[1])  # 模擬輸入代碼
        device.wireless_paired = True
        self.pin = None
        self.device = "示範 iPhone"
        self.state = "done"
