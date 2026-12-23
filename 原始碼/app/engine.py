"""移動引擎：瞬移、搖桿行走、路線行走。位置由後端計算，關掉分頁路線仍會繼續。"""

import asyncio
import json
import logging
import math
import time
from contextlib import suppress
from pathlib import Path
from typing import Optional

from .device import DeviceError, translate

logger = logging.getLogger("pikmin_ios_vpn.engine")

EARTH_RADIUS = 6371008.8
TICK = 0.5
# 搖桿超過這個時間沒有收到更新就自動停下（例如瀏覽器當掉）
JOYSTICK_TIMEOUT = 3.0
# 手機回報的 GPS 和最後的虛擬位置差距小於這個值，就當作虛擬定位沒有清掉
STUCK_METERS = 15.0
# 關閉程式時強制清除虛擬定位最多等這麼久（含重新連線）
RELEASE_TIMEOUT = 15.0


def distance(a, b) -> float:
    """兩點間的大圓距離（公尺）。"""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat, dlon = lat2 - lat1, math.radians(b[1] - a[1])
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS * math.asin(min(1.0, math.sqrt(h)))


def wrap_lon(lon: float) -> float:
    return (lon + 180) % 360 - 180


def move(point, bearing: float, meters: float):
    """從 point 朝 bearing（度，北為 0、順時針）移動 meters 公尺。"""
    lat, lon, brg, d = math.radians(point[0]), math.radians(point[1]), math.radians(bearing), meters / EARTH_RADIUS
    lat2 = math.asin(math.sin(lat) * math.cos(d) + math.cos(lat) * math.sin(d) * math.cos(brg))
    lon2 = lon + math.atan2(math.sin(brg) * math.sin(d) * math.cos(lat), math.cos(d) - math.sin(lat) * math.sin(lat2))
    return math.degrees(lat2), wrap_lon(math.degrees(lon2))


def interpolate(a, b, fraction: float):
    dlon = wrap_lon(b[1] - a[1])  # 跨越 180 度經線時走短的那邊
    return a[0] + (b[0] - a[0]) * fraction, wrap_lon(a[1] + dlon * fraction)


class Route:
    def __init__(self, points, loop: bool, circle: bool = False) -> None:
        """loop：走到終點後原路折返、一直來回。circle：走到最後一點後接回起點，同方向一直繞圈。"""
        self.points = [tuple(p) for p in points]
        self.circle = circle and len(self.points) >= 2
        if self.circle and distance(self.points[0], self.points[-1]) > 1:
            self.points.append(self.points[0])
        self.loop = loop and not self.circle
        self.cumulative = [0.0]
        for a, b in zip(self.points, self.points[1:]):
            self.cumulative.append(self.cumulative[-1] + distance(a, b))
        self.total = self.cumulative[-1]
        self.travelled = 0.0
        self.direction = 1

    def advance(self, meters: float) -> bool:
        """前進指定距離；抵達終點（且不循環）時回傳 True。"""
        if self.circle:
            self.travelled = (self.travelled + meters) % self.total
            return False
        if self.loop:
            # 往返行走：把位置攤平在 0..2*total 的週期上
            phase = self.travelled if self.direction == 1 else 2 * self.total - self.travelled
            phase = (phase + meters) % (2 * self.total)
            self.direction = 1 if phase < self.total else -1
            self.travelled = phase if self.direction == 1 else 2 * self.total - phase
            return False
        self.travelled = min(self.total, self.travelled + meters)
        return self.travelled >= self.total

    @property
    def position(self):
        for i in range(1, len(self.points)):
            if self.travelled <= self.cumulative[i]:
                length = self.cumulative[i] - self.cumulative[i - 1]
                fraction = (self.travelled - self.cumulative[i - 1]) / length if length else 0.0
                return interpolate(self.points[i - 1], self.points[i], fraction)
        return self.points[-1]


class Engine:
    def __init__(self, device, marker: Optional[Path] = None) -> None:
        """marker：記錄「手機上還有虛擬定位」的檔案。程式被強制結束時，下次開啟靠它自動清除。"""
        self.device = device
        self.info: Optional[dict] = None
        self.connecting = False
        self.progress = ""
        self.error: Optional[dict] = None
        self.position = None
        self.speed = 5.0  # km/h
        self.route: Optional[Route] = None
        self.paused = False
        self._bearing: Optional[float] = None
        self._bearing_at = 0.0
        self._lock_instance: Optional[asyncio.Lock] = None
        self._ticker: Optional[asyncio.Task] = None
        self.last_udid: Optional[str] = None  # 斷線後「清除虛擬定位」會自動重新連這台
        self.real: Optional[dict] = None  # 手機網頁回報的 GPS 真實位置
        self.last_virtual = None  # 最後一次送給手機的虛擬位置，用來判斷清除是否真的生效
        self.dirty = False  # 送過虛擬位置、還沒確定清除（斷線後 position 會歸零，但手機可能還在虛擬位置）
        self.notice: Optional[dict] = None  # 要提示使用者的事（例如自動清除了上次留下的虛擬定位）
        self._notice_id = 0
        self.marker = marker
        self.pending_clear: Optional[str] = self._read_marker()

    @property
    def _lock(self) -> asyncio.Lock:
        # Python 3.9 的 Lock 在建立時就綁定事件迴圈，所以等伺服器的迴圈跑起來後才建立
        if self._lock_instance is None:
            self._lock_instance = asyncio.Lock()
        return self._lock_instance

    # ---- 連線 ----

    async def connect(self, udid: str, auto_clear: bool = True) -> None:
        """auto_clear：這支 iPhone 上次沒有正常清除虛擬定位時，連上後自動清除。"""
        if self.connecting:
            raise DeviceError("busy", "正在連線中，請稍候。")
        self.connecting = True
        self.error = None
        try:
            async with self._lock:
                await self._stop_ticker()
                self._reset()
                self.info = await self.device.connect(udid, self._set_progress)
                self.last_udid = udid
                if auto_clear and self.pending_clear == udid:
                    self._set_progress("正在清除上次留下的虛擬定位…")
                    await self.device.clear_location()
                    self.pending_clear = None
                    self._mark_clean()
                    logger.info("已自動清除上次沒有正常清除的虛擬定位")
                    self._notify("上次 pikmin_ios_vpn 沒有正常關閉，已自動清除手機上的虛擬定位。")
                self._ticker = asyncio.create_task(self._run())
        finally:
            self.connecting = False
            self.progress = ""

    async def release(self) -> None:
        """關閉程式、按「中斷連線」或切換裝置時呼叫：手機可能還在虛擬位置就先強制清除，再中斷連線。"""
        if self.dirty or self.position is not None:
            try:
                await asyncio.wait_for(self.clear(), RELEASE_TIMEOUT)
            except Exception as e:
                logger.warning("中斷前清除虛擬定位失敗：%r", e)
        await self.disconnect()

    async def disconnect(self) -> None:
        async with self._lock:
            await self._stop_ticker()
            self._reset()
            self.error = None
            await self.device.disconnect()

    async def use_device(self, device) -> None:
        """切換真實裝置與示範裝置；切換前先中斷目前的連線。"""
        if self.connecting:
            raise DeviceError("busy", "正在連線中，請稍候。")
        await self.release()
        self.device = device
        self.last_udid = None

    def _set_progress(self, text: str) -> None:
        self.progress = text

    def _reset(self) -> None:
        self.info = None
        self.position = None
        self._stop_motion()

    def _stop_motion(self) -> None:
        self.route = None
        self.paused = False
        self._bearing = None

    async def _stop_ticker(self) -> None:
        ticker, self._ticker = self._ticker, None
        if ticker is not None and ticker is not asyncio.current_task():
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)

    # ---- 操作 ----

    def _require_connected(self) -> None:
        if self.info is None:
            raise DeviceError("disconnected", "請先連接 iPhone。")

    async def teleport(self, lat: float, lon: float) -> None:
        async with self._lock:
            self._require_connected()
            self._stop_motion()
            await self._send((lat, lon))

    async def clear(self) -> None:
        """清除虛擬定位，讓手機回到真實位置。

        連線已經斷掉（例如拔過傳輸線）時，先自動重新連上次的 iPhone 再清除。
        """
        if self.info is None and self.last_udid and not self.connecting:
            logger.info("清除虛擬定位：連線已中斷，先重新連線")
            await self.connect(self.last_udid, auto_clear=False)
        async with self._lock:
            self._require_connected()
            self._stop_motion()
            try:
                await self.device.clear_location()
            except DeviceError as e:
                logger.warning("清除虛擬定位失敗：%s", e.message)
                await self._lost(e)
                raise
            self.position = None
            if self.pending_clear == self.last_udid:
                self.pending_clear = None
            self._mark_clean()
            logger.info("已清除虛擬定位")

    # ---- 防呆：記住「手機上還有虛擬定位」----

    def _read_marker(self) -> Optional[str]:
        if self.marker is None:
            return None
        try:
            return json.loads(self.marker.read_text(encoding="utf-8")).get("udid")
        except FileNotFoundError:
            return None
        except Exception:
            logger.warning("無法讀取虛擬定位記號", exc_info=True)
            return None

    def _mark_dirty(self) -> None:
        if self.dirty:
            return
        self.dirty = True
        if self.marker is not None and not self.device.demo and self.last_udid:
            with suppress(OSError):
                self.marker.parent.mkdir(parents=True, exist_ok=True)
                self.marker.write_text(json.dumps({"udid": self.last_udid, "at": time.time()}), encoding="utf-8")

    def _mark_clean(self) -> None:
        self.dirty = False
        if self.marker is not None and self.pending_clear is None:
            with suppress(OSError):
                self.marker.unlink()

    def _notify(self, message: str) -> None:
        self._notice_id += 1
        self.notice = {"id": self._notice_id, "message": message}

    def set_real(self, lat: float, lon: float, accuracy: Optional[float]) -> None:
        """記下手機自己用 GPS 測到的位置（由手機網頁回報）。"""
        # 清除後手機回報的位置幾乎等於最後的虛擬位置：手機其實還停在虛擬定位（見 GeoPort issue #199）
        stuck = self.last_virtual is not None and distance(self.last_virtual, (lat, lon)) < STUCK_METERS
        if stuck:
            logger.warning("清除後手機回報的位置仍是虛擬位置，虛擬定位可能沒有真的清除")
        self.real = {"lat": lat, "lon": lon, "accuracy": accuracy, "at": time.time(), "stuck": stuck}

    async def joystick(self, bearing: Optional[float]) -> None:
        async with self._lock:
            self._require_connected()
            if bearing is None:
                self._bearing = None
                return
            if self.position is None:
                raise DeviceError("no_position", "請先在地圖上選一個位置並瞬移，再使用搖桿。")
            self.route = None
            self.paused = False
            self._bearing = bearing
            self._bearing_at = time.monotonic()

    async def start_route(self, points, loop: bool, circle: bool = False) -> None:
        async with self._lock:
            self._require_connected()
            route = Route(points, loop, circle)
            if route.total < 1:
                raise DeviceError("bad_route", "路線太短，請至少選兩個不同的地點。")
            self._stop_motion()
            await self._send(route.points[0])
            self.route = route

    async def pause_route(self, paused: bool) -> None:
        async with self._lock:
            if self.route is None:
                raise DeviceError("no_route", "目前沒有進行中的路線。")
            self.paused = paused

    async def stop_route(self) -> None:
        async with self._lock:
            self.route = None
            self.paused = False

    # ---- 內部 ----

    async def _send(self, point) -> None:
        try:
            await self.device.set_location(*point)
        except Exception as e:
            error = translate(e)
            await self._lost(error)
            raise error from e
        self.position = point
        self.last_virtual = point
        self._mark_dirty()
        self.real = None

    async def _lost(self, error: DeviceError) -> None:
        """與 iPhone 的連線已不可用：收拾乾淨並把原因留給介面顯示。"""
        logger.warning("連線中斷：%s", error.message)
        self._reset()
        self.error = {"code": error.code, "message": error.message}
        await self._stop_ticker()
        await self.device.disconnect()

    async def _run(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(TICK)
            async with self._lock:
                now = time.monotonic()
                elapsed, last = now - last, now
                if not self.device.alive:
                    await self._lost(DeviceError("disconnected", "iPhone 已中斷連線，請檢查傳輸線後重新連線。"))
                    return
                try:
                    await self._step(elapsed, now)
                except DeviceError:
                    return  # _send 已經處理好狀態

    async def _step(self, elapsed: float, now: float) -> None:
        # 電腦睡眠醒來時 elapsed 會很大，限制住避免位置暴衝
        meters = self.speed / 3.6 * min(elapsed, 2.0)
        if self.route is not None:
            if self.paused:
                return
            finished = self.route.advance(meters)
            await self._send(self.route.position)
            if finished:
                self.route = None
        elif self._bearing is not None:
            if now - self._bearing_at > JOYSTICK_TIMEOUT:
                self._bearing = None
                return
            await self._send(move(self.position, self._bearing, meters))

    def status(self) -> dict:
        route = self.route
        return {
            "demo": self.device.demo,
            "connecting": self.connecting,
            "progress": self.progress,
            "device": self.info,
            "position": self.position,
            "speed": self.speed,
            "moving": self._bearing is not None,
            "route": route
            and {
                "total": route.total,
                "travelled": route.travelled,
                "loop": route.loop,
                "circle": route.circle,
                "returning": route.direction == -1,
                "paused": self.paused,
            },
            "error": self.error,
            "real": self.real,
            "reconnectable": self.info is None and self.last_udid is not None,
            "notice": self.notice,
        }
