"""與 iPhone 溝通的底層：列出裝置、連線、設定 / 清除虛擬位置。"""

import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from typing import Callable, Optional

from packaging.version import Version
from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionFailedToUsbmuxdError,
    DeveloperDiskImageNotFoundError,
    DeveloperModeIsNotEnabledError,
    NoDeviceConnectedError,
    DeviceNotFoundError,
    NotPairedError,
    PairingDialogResponsePendingError,
    PasscodeRequiredError,
    PasswordRequiredError,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel, UserspaceTunnelUnavailableError
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.cryptexd import fetch_cryptex_ddi
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import auto_mount, fetch_personalized_ddi, uses_cryptex_image
from pymobiledevice3.services.simulate_location import DtSimulateLocation

logger = logging.getLogger("pikmin_ios_vpn.device")

PAIR_TIMEOUT = 60
COMMAND_TIMEOUT = 10
CLOSE_TIMEOUT = 5

Progress = Callable[[str], None]


class DeviceError(Exception):
    """可以直接顯示給使用者看的錯誤。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def translate(exc: BaseException) -> DeviceError:
    """把 pymobiledevice3 的例外轉成看得懂的說明。"""
    if isinstance(exc, DeviceError):
        return exc
    if isinstance(exc, ConnectionFailedToUsbmuxdError):
        return DeviceError("no_driver", "找不到 Apple 裝置驅動程式。請安裝「Apple Devices」或 iTunes，並確認它正在執行。")
    if isinstance(exc, (NoDeviceConnectedError, DeviceNotFoundError)):
        return DeviceError("no_device", "找不到這台 iPhone，請確認傳輸線已接好並解鎖螢幕。")
    if isinstance(exc, UserDeniedPairingError):
        return DeviceError("not_trusted", "iPhone 上選了「不信任」。請重新插拔傳輸線，再選「信任」。")
    if isinstance(exc, (PairingDialogResponsePendingError, NotPairedError)):
        return DeviceError("not_trusted", "請解鎖 iPhone，在「要信任這部電腦嗎？」選「信任」，然後再連線一次。")
    if isinstance(exc, (PasswordRequiredError, PasscodeRequiredError)):
        return DeviceError("locked", "iPhone 已鎖定，請先解鎖螢幕再試一次。")
    if isinstance(exc, DeveloperModeIsNotEnabledError):
        return DeviceError("developer_mode", "iPhone 尚未開啟開發者模式。")
    if isinstance(exc, DeveloperDiskImageNotFoundError):
        return DeviceError("no_image", "找不到適用於這個 iOS 版本的開發者映像檔。")
    if isinstance(exc, UserspaceTunnelUnavailableError):
        return DeviceError(
            "tunnel", "無法建立連線通道。iOS 17.0–17.3 需要 iPhone 與電腦在同一個 Wi-Fi，建議更新到 iOS 17.4 以上。"
        )
    if isinstance(exc, asyncio.TimeoutError):
        return DeviceError("timeout", "iPhone 沒有回應，請解鎖螢幕並重新插拔傳輸線後再試。")
    detail = str(exc).strip() or type(exc).__name__
    return DeviceError("unknown", f"操作失敗：{detail}")


class RealDevice:
    """透過 USB（或 usbmux 看得到的 Wi-Fi）控制一台真的 iPhone。"""

    demo = False

    def __init__(self) -> None:
        self._info_cache: dict = {}
        self._stack: Optional[AsyncExitStack] = None
        self._tunnel: Optional[UserspaceRsdTunnel] = None
        self._location = None
        self._udid: Optional[str] = None

    # ---- 裝置清單 ----

    async def list_devices(self) -> list:
        try:
            mux_devices = await usbmux.list_devices()
        except Exception as e:
            raise translate(e) from e

        by_serial: dict = {}
        for device in mux_devices:
            # 同一台同時以 USB 和 Wi-Fi 出現時，保留 USB
            if device.serial not in by_serial or device.is_usb:
                by_serial[device.serial] = device
        self._info_cache = {k: v for k, v in self._info_cache.items() if k in by_serial}

        infos = await asyncio.gather(*(self._basic_info(serial) for serial in by_serial))
        return [
            {"udid": serial, "connection": "USB" if device.is_usb else "Wi-Fi", **info}
            for (serial, device), info in zip(by_serial.items(), infos)
        ]

    async def _basic_info(self, serial: str) -> dict:
        if serial in self._info_cache:
            return self._info_cache[serial]
        info = {"name": "iPhone", "ios": None, "model": None}
        try:
            lockdown = await asyncio.wait_for(create_using_usbmux(serial=serial, autopair=False), COMMAND_TIMEOUT)
            try:
                values = lockdown.short_info
            finally:
                await lockdown.close()
            info = {
                "name": values.get("DeviceName") or "iPhone",
                "ios": values.get("ProductVersion"),
                "model": values.get("ProductType"),
            }
            if values.get("DeviceName") and values.get("ProductVersion"):
                self._info_cache[serial] = info
        except Exception as e:
            logger.debug("無法讀取 %s 的資訊：%r", serial, e)
        return info

    # ---- 連線 ----

    async def connect(self, udid: str, progress: Progress) -> dict:
        await self.disconnect()
        stack = AsyncExitStack()
        try:
            progress("正在連接 iPhone，若手機跳出提示請選「信任」…")
            lockdown = await create_using_usbmux(serial=udid, pair_timeout=PAIR_TIMEOUT)
            stack.push_async_callback(lockdown.close)
            version = Version(lockdown.product_version)
            info = {
                "udid": udid,
                "name": lockdown.short_info.get("DeviceName") or "iPhone",
                "ios": lockdown.product_version,
                "model": lockdown.product_type,
            }

            if version.major >= 16 and not await lockdown.get_developer_mode_status():
                raise DeviceError("developer_mode", "iPhone 尚未開啟開發者模式。")

            if version.major >= 17:
                self._location = await self._open_modern(stack, udid, progress)
            else:
                progress("正在準備開發者映像檔（第一次需要下載）…")
                await self._mount(lockdown)
                self._location = DtSimulateLocation(lockdown)
        except BaseException as e:
            self._tunnel = None
            self._location = None
            with suppress(Exception):
                await asyncio.wait_for(stack.aclose(), CLOSE_TIMEOUT)
            if isinstance(e, Exception):
                logger.warning("連線失敗", exc_info=True)
                raise translate(e) from e
            raise
        self._stack = stack
        self._udid = udid
        return info

    async def _open_modern(
        self, stack: AsyncExitStack, udid: str, progress: Progress, tunnel: Optional[UserspaceRsdTunnel] = None
    ) -> LocationSimulation:
        """iOS 17+：在程式內建立通道（不需要系統管理員），再開啟 DVT 定位服務。

        tunnel 預設走 USB；無線版會傳入經由 Wi-Fi 建立的通道。
        """
        progress("正在建立安全通道…")
        tunnel = tunnel or UserspaceRsdTunnel(serial=udid)
        stack.push_async_callback(tunnel.aclose)
        rsd = await tunnel.aopen()

        progress("正在準備開發者映像檔（第一次需要下載，可能要幾分鐘）…")
        if await self._mount(rsd):
            # 通道的服務清單是建立當下的快照，掛載後要重開才看得到新服務
            progress("正在重新整理服務…")
            await tunnel.aclose()
            rsd = await tunnel.aopen()

        progress("正在開啟定位服務…")
        dvt = await stack.enter_async_context(DvtProvider(rsd))
        location = await stack.enter_async_context(LocationSimulation(dvt))
        self._tunnel = tunnel
        return location

    @staticmethod
    async def _mount(provider) -> bool:
        """掛載開發者映像檔；原本就掛好了則回傳 False。"""
        if Version(provider.product_version).major >= 17:
            # 函式庫的下載是同步的，先在執行緒裡抓好，避免卡住整個介面。
            # 這裡失敗沒關係：auto_mount 會再試一次並回報真正的錯誤。
            fetch = fetch_cryptex_ddi if uses_cryptex_image(provider) else fetch_personalized_ddi
            with suppress(Exception):
                await asyncio.get_running_loop().run_in_executor(None, fetch)
        try:
            await auto_mount(provider)
        except AlreadyMountedError:
            return False
        return True

    @property
    def alive(self) -> bool:
        """iOS 17+ 拔線時通道會自行關閉；舊版則要等下一次指令才會發現。"""
        return self._location is not None and (self._tunnel is None or self._tunnel.rsd is not None)

    async def disconnect(self) -> None:
        location, stack, modern = self._location, self._stack, self._tunnel is not None
        self._location = self._stack = self._tunnel = None
        # iOS 17 以上不送停止指令：實測 iOS 27 收到後會卡在最後的虛擬位置，
        # 直接切斷連線手機反而會自己恢復真實定位（約一分鐘）。
        if location is not None and not modern:
            with suppress(Exception):
                await asyncio.wait_for(location.clear(), CLOSE_TIMEOUT)
        if stack is not None:
            with suppress(Exception):
                await asyncio.wait_for(stack.aclose(), CLOSE_TIMEOUT)

    # ---- 定位 ----

    async def set_location(self, lat: float, lon: float) -> None:
        await self._command(lambda location: location.set(lat, lon))

    async def clear_location(self) -> None:
        """讓手機回到真實定位。

        iOS 16 以下：送停止模擬指令。
        iOS 17 以上：停止指令會讓手機卡在最後的虛擬位置（iOS 27 實測，GeoPort issue #199 同樣狀況），
        所以改成切斷定位連線再重新連上；手機會像拔線一樣，約一分鐘內自己恢復。
        """
        if self._tunnel is None:
            await self._command(lambda location: location.clear())
            return
        if not self.alive:
            raise DeviceError("disconnected", "iPhone 已中斷連線。")
        udid = self._udid
        logger.info("清除虛擬定位：切斷定位連線後重新連線（iOS 17 以上）")
        await self.disconnect()
        await self.connect(udid, lambda _text: None)

    async def _command(self, call) -> None:
        if not self.alive:
            raise DeviceError("disconnected", "iPhone 已中斷連線。")
        try:
            await asyncio.wait_for(call(self._location), COMMAND_TIMEOUT)
        except Exception as e:
            logger.warning("定位指令失敗", exc_info=True)
            raise translate(e) from e

    # ---- 開發者模式 ----

    async def reveal_developer_mode(self, udid: str) -> None:
        """讓「開發者模式」選項出現在 iPhone 設定裡（實際開啟仍由使用者在手機上操作）。"""
        try:
            lockdown = await create_using_usbmux(serial=udid, pair_timeout=PAIR_TIMEOUT)
            try:
                await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
            finally:
                await lockdown.close()
        except Exception as e:
            raise translate(e) from e


class DemoDevice:
    """沒有 iPhone 時用來試用介面的假裝置，不會影響任何手機。"""

    demo = True

    def __init__(self) -> None:
        self.alive = False
        self.location: Optional[tuple] = None
        self.history: list = []
        self.wireless_paired = False  # 無線版的示範配對完成後，清單多一台 Wi-Fi 裝置

    async def list_devices(self) -> list:
        devices = [{"udid": "DEMO", "connection": "示範", "name": "示範 iPhone", "ios": "26.0", "model": "iPhone17,1"}]
        if self.wireless_paired:
            devices.append(
                {"udid": "wifi:DEMO", "connection": "Wi-Fi（無線配對）", "name": "示範 iPhone", "ios": "27.0", "model": "iPhone17,1"}
            )
        return devices

    async def connect(self, udid: str, progress: Progress) -> dict:
        progress("正在連接示範裝置…")
        await asyncio.sleep(0.2)
        self.alive = True
        ios = "27.0" if udid.startswith("wifi:") else "26.0"
        return {"udid": udid, "name": "示範 iPhone", "ios": ios, "model": "iPhone17,1"}

    async def disconnect(self) -> None:
        self.alive = False
        self.location = None

    async def set_location(self, lat: float, lon: float) -> None:
        if not self.alive:
            raise DeviceError("disconnected", "iPhone 已中斷連線。")
        self.location = (lat, lon)
        self.history.append(self.location)

    async def clear_location(self) -> None:
        self.location = None

    async def reveal_developer_mode(self, udid: str) -> None:
        pass
