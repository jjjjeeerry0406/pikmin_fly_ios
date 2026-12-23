"use strict";
// 手機遙控頁：由電腦上的 pikmin_ios_vpn 提供，透過電腦改這支 iPhone 的位置。
const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// ---- 通行碼：QR Code 網址的 # 後面；存起來後從網址拿掉 ----

const TOKEN_KEY = "pikmin_ios_vpn-token";
const fromLink = new URLSearchParams(location.hash.slice(1)).get("t");
if (fromLink) {
  localStorage.setItem(TOKEN_KEY, fromLink);
  history.replaceState(null, "", location.pathname);
}
const token = localStorage.getItem(TOKEN_KEY);

function lock(message) {
  $("locked-text").textContent = message;
  $("locked").hidden = false;
}

// ---- API ----

async function api(path, body) {
  let response;
  try {
    response = await fetch("/api/" + path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "Content-Type": "application/json", "X-Pikmin-Ios-Vpn-Token": token || "" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw { code: "offline", message: "連不到電腦上的 pikmin_ios_vpn，請確認電腦開著、和手機在同一個網路。" };
  }
  const data = await response.json().catch(() => ({}));
  if (response.status === 403) {
    lock("通行碼已失效（電腦上的手機遙控被關閉或重新開啟過）。請重新掃描電腦上的 QR Code。");
  }
  if (!response.ok) throw { code: data.code || "invalid", message: data.message || "操作失敗。" };
  return data;
}

let toastTimer;
function toast(message, ms = 4500) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, ms);
}

let busy = false;
async function run(task) {
  if (busy) return;
  busy = true;
  updateButtons();
  try { await task(); } catch (e) { toast(e.message || "操作失敗"); } finally { busy = false; updateButtons(); }
}

// ---- 地圖 ----

const map = L.map("map", { zoomControl: false }).setView([25.0338, 121.5645], 14);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);
L.Icon.Default.prototype.options.imagePath = "/static/vendor/images/";

const format = (p) => `${p[0].toFixed(6)}, ${p[1].toFixed(6)}`;
let target = null;
const targetMarker = L.marker([0, 0], { draggable: true });
targetMarker.on("dragend", () => { const p = targetMarker.getLatLng().wrap(); select([p.lat, p.lng]); });
map.on("click", (e) => { const p = e.latlng.wrap(); select([p.lat, p.lng]); });

function select(point, pan = false) {
  target = point;
  targetMarker.setLatLng(point).addTo(map);
  if (pan) map.setView(point, Math.max(map.getZoom(), 16));
  updateButtons();
}

const me = L.marker([0, 0], {
  icon: L.divIcon({ className: "", html: '<div class="me"></div>', iconSize: [20, 20] }), interactive: false, zIndexOffset: 1000,
});

// ---- 搜尋 ----

function parseCoords(text) {
  const m = text.trim().match(/^\(?\s*(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)\s*\)?$/);
  if (!m) return null;
  const point = [Number(m[1]), Number(m[2])];
  return Math.abs(point[0]) <= 90 && Math.abs(point[1]) <= 180 ? point : null;
}

$("search").onsubmit = async (e) => {
  e.preventDefault();
  $("query").blur();
  const query = $("query").value.trim();
  if (!query) return;
  const point = parseCoords(query);
  if (point) { select(point, true); return; }
  const list = $("results");
  try {
    const url = new URL("https://nominatim.openstreetmap.org/search");
    url.search = new URLSearchParams({ q: query, format: "jsonv2", limit: 6, "accept-language": "zh-TW" });
    const response = await fetch(url);
    if (!response.ok) throw new Error();
    const places = await response.json();
    list.replaceChildren(...places.map((place) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = place.display_name;
      button.onclick = () => { list.hidden = true; select([Number(place.lat), Number(place.lon)], true); };
      const li = document.createElement("li");
      li.append(button);
      return li;
    }));
    list.hidden = !places.length;
    if (!places.length) toast("找不到這個地點，試試其他關鍵字");
  } catch {
    toast("搜尋服務暫時無法使用，請檢查網路後再試");
  }
};
$("query").oninput = () => { if (!$("query").value) $("results").hidden = true; };

// ---- 操作 ----

$("teleport").onclick = () => run(async () => {
  render(await api("teleport", { lat: target[0], lon: target[1] }));
  toast("已移動，手機上的 App 可能需要幾秒更新");
});

async function clearSimulation() {
  if (!state?.device) toast("電腦和 iPhone 的連線已中斷，正在重新連線後清除…", 15000);
  render(await api("clear", {}));
}

$("clear").onclick = () => run(async () => {
  await clearSimulation();
  toast("已清除虛擬定位，手機回到真實位置");
});

/** 兩點距離（公尺）。 */
function distance(a, b) {
  const rad = Math.PI / 180, dLat = (b[0] - a[0]) * rad, dLon = (b[1] - a[1]) * rad;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * 6371008.8 * Math.asin(Math.sqrt(h));
}

/**
 * 持續讀取 GPS，取精確度最好的一筆；夠準或時間到就停。
 * avoid 是剛清除的虛擬位置：手機恢復前回報的還是它，離開它 15 公尺以上的位置才算真實位置。
 */
function readGps(timeoutMs, avoid) {
  return new Promise((resolve, reject) => {
    let best = null, latest = null;
    const finish = () => {
      navigator.geolocation.clearWatch(watch); clearTimeout(timer);
      if (best || latest) resolve(best || latest); else reject(failure);  // 都還在虛擬位置：交給電腦判斷為「卡住」
    };
    let failure = { message: "讀不到 GPS，請到空曠處再試一次。" };
    const watch = navigator.geolocation.watchPosition((g) => {
      latest = g;
      if (avoid && distance(avoid, [g.coords.latitude, g.coords.longitude]) < 15) return;
      if (!best || g.coords.accuracy < best.coords.accuracy) best = g;
      if (g.coords.accuracy <= 25) finish();
    }, (err) => {
      failure = {
        message: err.code === 1
          ? "Safari 沒有取用位置的權限。請到 iPhone「設定 → 隱私權與安全性 → 定位服務 → Safari 網站」改成「使用 App 期間」，再重新整理這個網頁。"
          : "讀不到 GPS，請到空曠處再試一次。",
      };
      if (err.code === 1) finish();
    }, { enableHighAccuracy: true, maximumAge: 0, timeout: timeoutMs });
    const timer = setTimeout(finish, timeoutMs);
  });
}

$("gps").onclick = () => run(async () => {
  if (!window.isSecureContext || !navigator.geolocation) {
    throw { message: "這個連線不能讀取 GPS。請用電腦上 QR Code 的 https:// 網址開啟。" };
  }
  const virtual = state?.position || lastVirtual;
  if (state?.position || state?.reconnectable) {
    // 虛擬定位還在時，手機回報的會是假的位置，所以先清除
    await clearSimulation();
  }
  if (virtual) {
    toast("已清除虛擬定位，正在讀取手機 GPS…", 90000);
  } else {
    toast("正在讀取手機 GPS…", 20000);
  }
  const g = await readGps(virtual ? 90000 : 15000, virtual);
  lastVirtual = null;
  const point = [g.coords.latitude, g.coords.longitude];
  render(await api("real-position", { lat: point[0], lon: point[1], accuracy: g.coords.accuracy }));
  map.setView(point, Math.max(map.getZoom(), 16));
  if (state.real?.stuck) {
    toast("手機回報的位置還是最後的虛擬位置，虛擬定位可能沒有真的清除。請再按一次「清除虛擬定位」；仍然一樣的話，把 iPhone 的定位服務關掉再打開，或重新開機。", 15000);
  } else {
    toast(`已取得手機 GPS，誤差約 ${Math.round(g.coords.accuracy)} 公尺`);
  }
});

// ---- 狀態 ----

let state = null;
let offline = false;
let lastVirtual = null;  // 最近一次看到的虛擬位置；清除後手機會先繼續回報它一陣子
let centered = false;

function updateButtons() {
  const ready = Boolean(state?.device) && !state.connecting && !offline;
  $("teleport").disabled = busy || !ready || !target;
  $("clear").disabled = busy || offline || !state || state.connecting || !(state.device || state.reconnectable);
  $("gps").disabled = busy || offline || !state || state.connecting;
}

function render(next) {
  state = next;
  const { device, position, real } = state;
  if (position) lastVirtual = position;
  $("chip").textContent = state.connecting ? "電腦連線中" : device ? `已連線：${device.name}` : "電腦沒有連著 iPhone";
  $("chip").classList.toggle("on", Boolean(device));
  const realPoint = !position && real ? [real.lat, real.lon] : null;
  const shown = position || realPoint;
  $("readout").hidden = !shown;
  if (position) {
    $("readout").textContent = `虛擬位置 ${format(position)}`;
  } else if (realPoint) {
    $("readout").textContent = real.stuck
      ? "⚠ 手機仍回報最後的虛擬位置，虛擬定位可能沒有清除"
      : `真實位置（手機 GPS，誤差約 ${Math.round(real.accuracy || 0)} 公尺）`;
  }
  if (shown) {
    me.setLatLng(shown).addTo(map);
    me.getElement()?.firstElementChild?.classList.toggle("real", !position);
    if (!centered) { map.setView(shown, 16); centered = true; }
  } else {
    me.remove();
  }
  updateButtons();
}

async function poll() {
  try { render(await api("status")); offline = false; }
  catch (e) { if (!offline) toast(e.message); offline = true; updateButtons(); }
}

if (!token) {
  lock("請用電腦上 pikmin_ios_vpn「用手機網頁操控」的 QR Code 開啟這個網頁。");
} else {
  updateButtons();
  (async function loop() { await poll(); if ($("locked").hidden) setTimeout(loop, 1000); })();
}
