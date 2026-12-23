"use strict";
// 簡單版：插上傳輸線自動連線。單點移動、走路路線（可來回或繞圈）、清除虛擬定位；沒有網路時改用內建離線地圖。
const $ = (id) => document.getElementById(id);

// ---- API ----

async function api(path, body) {
  let response;
  try {
    response = await fetch("/api/" + path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw { code: "no_server", message: "pikmin_ios_vpn 沒有回應，請關閉後重新開啟。" };
  }
  const data = await response.json().catch(() => ({}));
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
  try { await task(); } catch (e) { toast(e.message || "操作失敗", 8000); } finally { busy = false; updateButtons(); }
}

// ---- 地圖（記住上次看的位置）----

const VIEW_KEY = "pikmin_ios_vpn-simple-view";
const saved = JSON.parse(localStorage.getItem(VIEW_KEY) || "null");
const map = L.map("map").setView(saved ? saved.center : [25.0338, 121.5645], saved ? saved.zoom : 14);
L.Icon.Default.prototype.options.imagePath = "/static/vendor/images/";
map.on("moveend", () => {
  const c = map.getCenter().wrap();
  localStorage.setItem(VIEW_KEY, JSON.stringify({ center: [c.lat, c.lng], zoom: map.getZoom() }));
});

const onlineTiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);
let offlineTiles = null;  // 離線時用的圖層群組（全世界底圖 + 各地區的街道圖）
const MAP_ATTRIBUTION = '離線地圖 &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> · Protomaps';
const REGION_NAMES = { taiwan: "台灣" };

const format = (p) => `${p[0].toFixed(6)}, ${p[1].toFixed(6)}`;
function focus(point) {
  map.setView(point, Math.max(map.getZoom(), 16));
}

// ---- 網路：沒有網路時改用內建離線地圖 ----

let internet = true;
let tileErrors = 0;

/** world-* 是全世界底圖（可能切成好幾塊），其他地區放大到底圖沒有細節時才疊上街道圖。 */
const isWorld = (m) => m.name === "world" || m.name.startsWith("world-");
const regionOf = (m) => m.name.split("-")[0];

function buildOfflineMaps() {
  const maps = state?.offline_maps || [];
  if (!window.protomapsL || !maps.length) return null;
  const world = maps.filter(isWorld);
  const baseZoom = world.length ? Math.max(...world.map((m) => m.maxzoom)) : -1;
  const group = L.layerGroup();
  for (const m of maps) {
    group.addLayer(protomapsL.leafletLayer({
      url: `/offline/${m.name}.pmtiles`, flavor: "light", lang: "zh-Hant", maxDataZoom: m.maxzoom,
      attribution: MAP_ATTRIBUTION, bounds: m.bounds,
      zIndex: isWorld(m) ? 1 : 2, minZoom: isWorld(m) ? 0 : baseZoom + 1,
    }));
  }
  return group;
}

function offlineCoverage() {
  const maps = [...(state?.offline_maps || [])].sort((a, b) => isWorld(b) - isWorld(a));  // 全世界寫在前面
  const parts = maps.map((m) => isWorld(m) ? "全世界（國家、城市、主要道路）" : `${REGION_NAMES[regionOf(m)] || regionOf(m)}（街道）`);
  return [...new Set(parts)].join("、");
}

function useOfflineMap(on) {
  if (on && !offlineTiles) offlineTiles = buildOfflineMaps();
  if (on && offlineTiles) {
    onlineTiles.remove();
    if (!map.hasLayer(offlineTiles)) offlineTiles.addTo(map);
  } else {
    if (offlineTiles) offlineTiles.remove();
    if (!map.hasLayer(onlineTiles)) onlineTiles.addTo(map);
  }
}

function showNet() {
  const banner = $("net");
  banner.hidden = internet;
  if (internet) return;
  banner.textContent = offlineTiles
    ? `目前沒有網路：已改用內建離線地圖，範圍是${offlineCoverage()}。地名搜尋暫時不能用，請直接在地圖上點選，或輸入「緯度, 經度」。`
    : "目前沒有網路：地圖無法顯示（找不到離線地圖檔）。仍可在灰色區域點選，或輸入「緯度, 經度」來移動。";
}

function setInternet(on) {
  if (on === internet) return;
  internet = on;
  tileErrors = 0;
  useOfflineMap(!on);
  showNet();
  toast(on ? "網路已恢復，改回線上地圖" : "沒有網路，改用離線地圖", 5000);
}

// 判斷有沒有網路時要連的網址：線上地圖，以及 pikmin_ios_vpn 的 GitHub 頁面。任何一個打不開或
// 5 秒內沒有回應，就當作沒有網路、改用離線地圖。只送 HEAD，不下載網頁內容。
const NET_CHECKS = [
  "https://tile.openstreetmap.org/0/0/0.png",
  "https://github.com/jjjjeeerry0406/pikmin_fly_ios",
];
const PROBE_TIMEOUT = 5000;
const PROBE_ONLINE_EVERY = 60000;   // 有網路時，每分鐘確認一次
const PROBE_OFFLINE_EVERY = 30000;  // 沒網路時，每 30 秒看網路回來了沒

async function reachable(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT);
  try {
    await fetch(url, { method: "HEAD", mode: "no-cors", cache: "no-store", signal: controller.signal });
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

let probing = null;
/** 連得到線上地圖和 GitHub 才算有網路，否則改用離線地圖。 */
function probe() {
  if (!navigator.onLine) { setInternet(false); return Promise.resolve(); }
  probing ??= Promise.all(NET_CHECKS.map(reachable))
    .then((results) => setInternet(results.every(Boolean)))
    .finally(() => { probing = null; });
  return probing;
}

onlineTiles.on("tileerror", () => { if (++tileErrors >= 3) probe(); });
onlineTiles.on("tileload", () => { tileErrors = 0; });
window.addEventListener("offline", () => setInternet(false));
window.addEventListener("online", probe);
(function scheduleProbe() {
  setTimeout(() => probe().finally(scheduleProbe), internet ? PROBE_ONLINE_EVERY : PROBE_OFFLINE_EVERY);
})();

// ---- 手機的位置 ----
// 藍點 = 送給手機的虛擬位置；綠點 = 真實位置（傳輸線不會回報手機 GPS，用電腦的 Windows 定位估計）

const me = L.marker([0, 0], {
  icon: L.divIcon({ className: "", html: '<div class="me"></div>', iconSize: [20, 20] }), interactive: false, keyboard: false, zIndexOffset: 1000,
});
const realMarker = L.marker([0, 0], {
  icon: L.divIcon({ className: "", html: '<div class="me real"></div>', iconSize: [20, 20] }), interactive: false, keyboard: false, zIndexOffset: 900,
});
const realCircle = L.circle([0, 0], { radius: 0, color: "#15803d", weight: 1, fillOpacity: 0.08, interactive: false });
let realPos = null;
let realAccuracy = null;
let locating = false;

/** 讀取電腦的位置當作手機真實位置的估計，顯示綠點並移動地圖。 */
function locateReal(pan = true) {
  if (locating) return;
  if (!navigator.geolocation) { toast("無法取得電腦位置，地圖不會顯示真實位置"); return; }
  locating = true;
  navigator.geolocation.getCurrentPosition((g) => {
    locating = false;
    if (state?.position) return;  // 這段時間已經移動到虛擬位置
    realPos = [g.coords.latitude, g.coords.longitude];
    realAccuracy = g.coords.accuracy;
    showPhone();
    if (pan) focus(realPos);
  }, () => {
    locating = false;
    const why = internet ? "可到 Windows「設定 → 隱私權與安全性 → 位置」開啟定位服務。" : "沒有網路時 Windows 通常無法定位。";
    toast("讀不到電腦的位置，地圖不會顯示手機的大約位置。" + why, 9000);
  }, { enableHighAccuracy: false, timeout: 15000, maximumAge: 60000 });
}

function showPhone() {
  const connected = Boolean(state?.device);
  if (connected && state.position) {
    me.setLatLng(state.position).addTo(map);
    realMarker.remove(); realCircle.remove();
  } else if (connected && realPos) {
    me.remove();
    realMarker.setLatLng(realPos).addTo(map);
    realCircle.setLatLng(realPos).setRadius(Math.min(realAccuracy || 0, 5000)).addTo(map);
  } else {
    me.remove(); realMarker.remove(); realCircle.remove();
  }
  $("locate").hidden = !connected || !(state.position || realPos);
}

$("locate").onclick = () => {
  if (state?.position) focus(state.position);
  else if (realPos) focus(realPos);
};

// ---- 模式：單點移動 / 走路路線 ----

let mode = "pin";
for (const tab of document.querySelectorAll(".tab")) {
  tab.onclick = () => setMode(tab.dataset.mode);
}

function setMode(next) {
  mode = next;
  for (const tab of document.querySelectorAll(".tab")) {
    const on = tab.dataset.mode === mode;
    tab.classList.toggle("on", on);
    tab.setAttribute("aria-selected", String(on));
  }
  $("pin-panel").hidden = mode !== "pin";
  $("route-panel").hidden = mode !== "route";
  if (mode === "pin") {
    routeLayer.remove();
    if (target) targetMarker.addTo(map);
  } else {
    targetMarker.remove();
    routeLayer.addTo(map);
  }
  $("readout").hidden = mode !== "pin" || !target;
  map.invalidateSize();
  updateButtons();
}

// ---- 單點 ----

let target = null;
const targetMarker = L.marker([0, 0], { draggable: true });
targetMarker.on("dragend", () => { const p = targetMarker.getLatLng().wrap(); select([p.lat, p.lng]); });

function select(point, pan = false) {
  target = point;
  targetMarker.setLatLng(point).addTo(map);
  if (pan) focus(point);
  $("readout").textContent = `選取的位置：${format(point)}`;
  $("readout").hidden = false;
  updateButtons();
}

map.on("click", (e) => {
  const p = e.latlng.wrap();
  if (mode === "pin") select([p.lat, p.lng]); else addStop([p.lat, p.lng]);
});

// ---- 路線 ----

let stops = [];
const routeLayer = L.layerGroup();
const routeLine = L.polyline([], { color: "#1668dc", weight: 4, opacity: 0.8 }).addTo(routeLayer);
const closingLine = L.polyline([], { color: "#1668dc", weight: 3, opacity: 0.7, dashArray: "8 8" }).addTo(routeLayer);
let stopMarkers = [];

function loopMode() {
  return document.querySelector('input[name="loop"]:checked').value;
}

/** 兩點距離（公尺）。 */
function distance(a, b) {
  const rad = Math.PI / 180, dLat = (b[0] - a[0]) * rad, dLon = (b[1] - a[1]) * rad;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * 6371008.8 * Math.asin(Math.sqrt(h));
}

function routeLength() {
  let total = 0;
  for (let i = 1; i < stops.length; i++) total += distance(stops[i - 1], stops[i]);
  if (loopMode() === "circle" && stops.length > 2) total += distance(stops[stops.length - 1], stops[0]);
  return total;
}

const meters = (m) => (m >= 1000 ? `${(m / 1000).toFixed(2)} 公里` : `${Math.round(m)} 公尺`);
function duration(seconds) {
  const min = Math.round(seconds / 60);
  return min < 60 ? `${Math.max(1, min)} 分鐘` : `${Math.floor(min / 60)} 小時 ${min % 60} 分鐘`;
}

function drawRoute() {
  for (const m of stopMarkers) m.remove();
  stopMarkers = stops.map((p, i) => {
    const marker = L.marker(p, {
      draggable: true,
      icon: L.divIcon({ className: "", html: `<div class="stop">${i + 1}</div>`, iconSize: [26, 26] }),
    }).addTo(routeLayer);
    marker.on("dragend", () => { const q = marker.getLatLng().wrap(); stops[i] = [q.lat, q.lng]; drawRoute(); });
    return marker;
  });
  routeLine.setLatLngs(stops);
  closingLine.setLatLngs(loopMode() === "circle" && stops.length > 2 ? [stops[stops.length - 1], stops[0]] : []);
  showRouteInfo();
  updateButtons();
}

function addStop(point, pan = false) {
  if (state?.route) { toast("走路中不能改路線，請先按「停止」"); return; }
  stops.push(point);
  drawRoute();
  if (pan) map.setView(point, Math.max(map.getZoom(), 15));
}

function showRouteInfo() {
  const info = $("route-info");
  const r = state?.route;
  if (r) {
    const kind = r.circle ? "繞圈中" : r.loop ? (r.returning ? "來回中（往回走）" : "來回中") : "走路中";
    info.textContent = `${r.paused ? "已暫停" : kind}：${meters(r.travelled)} / ${meters(r.total)}，速度每小時 ${state.speed} 公里。`;
    return;
  }
  if (stops.length < 2) {
    info.textContent = stops.length
      ? "再點一個地點（至少兩個）。可以拖曳數字調整位置。"
      : "在地圖上依序點選要經過的地點（至少兩個）。";
    return;
  }
  const kmh = Number($("walk-speed").value);
  const total = routeLength();
  const round = loopMode() === "circle" ? "，繞一圈" : loopMode() === "back" ? "，單程" : "";
  info.textContent = `${stops.length} 個地點，全長 ${meters(total)}${round}約 ${duration(total / (kmh / 3.6))}。`;
}

for (const input of document.querySelectorAll('input[name="loop"]')) input.onchange = drawRoute;

$("walk-speed").onchange = () => run(async () => {
  render(await api("speed", { kmh: Number($("walk-speed").value) }));
  showRouteInfo();
});

$("walk").onclick = () => run(async () => {
  const kmh = Number($("walk-speed").value);
  render(await api("speed", { kmh }));
  const how = loopMode();
  render(await api("route", {
    points: stops.map(([lat, lon]) => ({ lat, lon })), loop: how === "back", circle: how === "circle",
  }));
  realPos = null;
  showPhone();
  focus(state.position);
  toast("開始走路，起點會直接跳過去");
});

$("pause").onclick = () => run(async () => {
  render(await api("route/pause", { paused: !state.route.paused }));
});

$("stop").onclick = () => run(async () => {
  hadRoute = false;  // 自己按停止，不是走到終點
  render(await api("route/stop", {}));
  toast("已停止，手機停在目前的位置");
});

$("undo").onclick = () => { stops.pop(); drawRoute(); };
$("reset").onclick = () => { stops = []; drawRoute(); };

// ---- 搜尋 ----

function parseCoords(text) {
  const m = text.trim().match(/^\(?\s*(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)\s*\)?$/);
  if (!m) return null;
  const point = [Number(m[1]), Number(m[2])];
  return Math.abs(point[0]) <= 90 && Math.abs(point[1]) <= 180 ? point : null;
}

function choose(point) {
  if (mode === "pin") select(point, true); else addStop(point, true);
}

$("search").onsubmit = async (e) => {
  e.preventDefault();
  const query = $("query").value.trim();
  if (!query) return;
  const point = parseCoords(query);
  if (point) { $("results").hidden = true; choose(point); return; }
  if (!internet) { toast("沒有網路，地名搜尋不能用。請輸入「緯度, 經度」，例如 25.0338, 121.5645", 8000); return; }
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
      button.onclick = () => { list.hidden = true; choose([Number(place.lat), Number(place.lon)]); };
      const li = document.createElement("li");
      li.append(button);
      return li;
    }));
    list.hidden = !places.length;
    if (!places.length) toast("找不到這個地點，試試其他關鍵字");
  } catch {
    probe();
    toast("搜尋服務暫時無法使用，請檢查網路後再試；也可以輸入「緯度, 經度」");
  }
};
$("query").oninput = () => { if (!$("query").value) $("results").hidden = true; };

// ---- 單點操作 ----

$("teleport").onclick = () => run(async () => {
  render(await api("teleport", { lat: target[0], lon: target[1] }));
  realPos = null;
  showPhone();
  focus(state.position);
  toast("已移動，手機上的 App 可能需要幾秒更新");
});

async function clearSimulation() {
  render(await api("clear", {}));
  toast("已清除虛擬定位，手機回到真實位置");
  locateReal();
}
$("clear").onclick = () => run(clearSimulation);
$("clear-route").onclick = () => run(clearSimulation);

$("reveal").onclick = () => run(async () => {
  await api("developer-mode/reveal", { udid: state?.auto?.error?.udid });
  toast("選項已出現在手機的「設定 → 隱私權與安全性」最下方", 8000);
});

// ---- 狀態 ----

let state = null;
let noServer = false;
let noticeShown = 0;
let wasConnected = false;
let hadRoute = false;
let offlineChecked = false;

function updateButtons() {
  const connected = Boolean(state?.device) && !noServer;
  const walking = Boolean(state?.route);
  $("teleport").disabled = busy || !connected || !target;
  for (const id of ["clear", "clear-route"]) $(id).disabled = busy || noServer || !(connected || state?.reconnectable);
  $("reveal").disabled = busy || !state?.auto?.error?.udid;
  $("walk").disabled = busy || !connected || walking || stops.length < 2;
  $("pause").disabled = busy || !walking;
  $("pause").textContent = state?.route?.paused ? "繼續" : "暫停";
  $("stop").disabled = busy || !walking;
  $("undo").disabled = walking || !stops.length;
  $("reset").disabled = walking || !stops.length;
  for (const input of document.querySelectorAll('input[name="loop"]')) input.disabled = walking;
}

function showStatus(chip, kind, text, help = "steps") {
  $("chip").textContent = chip;
  $("chip").className = "chip " + kind;
  $("status-text").textContent = text;
  $("status").classList.toggle("on", kind === "on");
  for (const id of ["steps", "driver-help", "devmode-help"]) $(id).hidden = id !== help;
}

function render(next) {
  state = next;
  const error = state.auto?.error;
  if (noServer) {
    showStatus("沒有回應", "bad", "pikmin_ios_vpn 沒有回應，請關閉後重新開啟。", null);
  } else if (state.device) {
    const d = state.device;
    const where = state.route
      ? `手機正在走路，目前在 ${format(state.position)}（地圖藍點）`
      : state.position
        ? `手機目前在虛擬位置 ${format(state.position)}（地圖藍點）`
        : realPos ? "手機目前是真實位置（地圖綠點，依電腦位置估計，約略）" : "手機目前是真實位置";
    showStatus("已連接", "on", `已連接 ${d.name}（iOS ${d.ios}）。${where}`, null);
  } else if (state.connecting) {
    showStatus("連線中", "wait", state.progress || "正在連接 iPhone…", null);
  } else if (error) {
    const help = { no_driver: "driver-help", developer_mode: "devmode-help" }[error.code] || "steps";
    showStatus("需要處理", "warn", error.message, help);
  } else {
    showStatus("等待 iPhone", "wait", "還沒找到 iPhone，請用傳輸線接上並解鎖。");
  }

  if (!offlineChecked) {
    // 第一次拿到狀態才知道有沒有離線地圖檔，這時才檢查網路
    offlineChecked = true;
    probe().then(showNet);
  }

  const connected = Boolean(state.device) && !noServer;
  if (connected && !wasConnected) {
    // 剛偵測到手機：在地圖上標出手機位置並移過去
    if (state.position) focus(state.position); else locateReal();
  }
  wasConnected = connected;

  if (state.route && state.position) {
    map.panInside(state.position, { padding: [60, 60] });  // 走路時讓藍點保持在畫面裡
  }
  if (hadRoute && !state.route && state.device) toast("已走到終點");
  hadRoute = Boolean(state.route);
  if (state.speed && !state.route) {
    const option = [...$("walk-speed").options].find((o) => Number(o.value) === state.speed);
    if (option && !option.selected && document.activeElement !== $("walk-speed")) option.selected = true;
  }

  showPhone();
  showRouteInfo();
  if (state.notice && state.notice.id !== noticeShown) {
    noticeShown = state.notice.id;
    toast(state.notice.message, 8000);
  }
  updateButtons();
}

async function poll() {
  try {
    const next = await api("status");
    noServer = false;
    if (!busy) render(next); else state = next;
  } catch {
    noServer = true;
    if (state) render(state);
  }
  setTimeout(poll, 1000);
}
poll();
