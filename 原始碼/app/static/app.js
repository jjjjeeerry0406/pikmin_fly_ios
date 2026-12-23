"use strict";
const $ = (id) => document.getElementById(id);
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); },
};

let state = null;          // 後端回報的最新狀態
let offline = null;        // 後端沒有回應時的錯誤
let connectError = null;   // 連線失敗的原因，保留到下次嘗試
let listError = null;
let lastUdid = null;
let tab = "pin";

// ---- API ----

async function api(path, body) {
  let response;
  try {
    response = await fetch("/api/" + path, body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw { code: "offline", message: "控制程式沒有回應，請確認它仍在執行。" };
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw { code: data.code || "invalid", message: data.message || "輸入的內容無效。" };
  return data;
}

let toastTimer;
function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4000);
}

/** 執行一個動作；失敗時顯示原因並回傳 false。 */
async function act(path, body = {}) {
  try { render(await api(path, body)); return true; } catch (e) { toast(e.message); return false; }
}

// ---- 地圖 ----

const view = store.get("view", { center: [25.0338, 121.5645], zoom: 14 });
const map = L.map("map", { keyboard: false, zoomControl: false }).setView(view.center, view.zoom);
L.control.zoom({ position: "topright", zoomInTitle: "放大", zoomOutTitle: "縮小" }).addTo(map);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);
L.Icon.Default.prototype.options.imagePath = "/static/vendor/images/";
map.on("moveend", () => {
  const c = map.getCenter().wrap();
  store.set("view", { center: [c.lat, c.lng], zoom: map.getZoom() });
});
map.on("click", (e) => {
  const p = e.latlng.wrap();
  if (tab === "route") { addStop([p.lat, p.lng]); return; }
  showTab("pin");
  select([p.lat, p.lng]);
});

const format = (p) => `${p[0].toFixed(6)}, ${p[1].toFixed(6)}`;
const meters = (m) => (m < 1000 ? `${Math.round(m)} 公尺` : `${(m / 1000).toFixed(2)} 公里`);

let target = null;
const targetMarker = L.marker([0, 0], { draggable: true, keyboard: false });
targetMarker.on("dragend", () => { const p = targetMarker.getLatLng().wrap(); select([p.lat, p.lng]); });

function select(point, pan = false) {
  target = point;
  targetMarker.setLatLng(point).addTo(map);
  $("coords").value = format(point);
  if (pan) map.setView(point, Math.max(map.getZoom(), 15));
}

function parseCoords(text) {
  const m = text.trim().match(/^\(?\s*(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)\s*\)?$/);
  if (!m) return null;
  const point = [Number(m[1]), Number(m[2])];
  return Math.abs(point[0]) <= 90 && Math.abs(point[1]) <= 180 ? point : null;
}

/** 讀取座標欄；格式不對時提示並回傳 null。 */
function readTarget() {
  const text = $("coords").value;
  if (target && text === format(target)) return target;  // 沒有手動修改，沿用原始精度
  const point = parseCoords(text);
  if (point) select(point, true); else toast("請先點選地圖，或輸入「緯度, 經度」，例如 25.0338, 121.5645");
  return point;
}

$("teleport").onclick = () => { const p = readTarget(); if (p) act("teleport", { lat: p[0], lon: p[1] }); };
$("coords").onkeydown = (e) => { if (e.key === "Enter") readTarget(); };
$("restore").onclick = async () => {
  if (!state?.device) toast("連線已中斷，正在重新連接 iPhone 後清除…");
  if (!(await act("clear"))) return;
  toast("已清除虛擬定位，手機回到真實位置");
  showRealPosition();
};

// iPhone 不會透過傳輸線回報 GPS。手機網頁回報過 GPS 時用手機的位置（state.real），
// 否則用電腦（Windows 定位服務）的位置代表真實位置。
let realPos = null;
function showRealPosition() {
  if (state?.phone?.enabled) { toast("已清除虛擬定位。在手機網頁按「偵測手機 GPS」可以顯示手機的真實位置"); }
  if (!navigator.geolocation) { toast("已恢復真實定位（無法取得電腦位置，地圖不顯示真實位置）"); return; }
  navigator.geolocation.getCurrentPosition((g) => {
    if (!state?.device || state.position || state.real) return;  // 等待期間已斷線、又設定了虛擬位置或手機已回報 GPS
    realPos = [g.coords.latitude, g.coords.longitude];
    map.setView(realPos, Math.max(map.getZoom(), 15));
    toast("已恢復真實定位，定位點已移到目前位置，手機可能需要幾秒更新");
    render(state);
  }, () => {
    toast("已恢復真實定位。無法取得電腦位置，請到 Windows「設定 → 隱私權與安全性 → 位置」開啟定位服務");
  }, { enableHighAccuracy: true, timeout: 15000, maximumAge: 60000 });
}

// ---- 搜尋 ----

$("search").onsubmit = async (e) => {
  e.preventDefault();
  const query = $("query").value.trim();
  if (!query) return;
  const point = parseCoords(query);
  if (point) { showTab("pin"); select(point, true); return; }
  const list = $("results");
  try {
    const url = new URL("https://nominatim.openstreetmap.org/search");
    url.search = new URLSearchParams({ q: query, format: "jsonv2", limit: 6, "accept-language": "zh-TW" });
    const response = await fetch(url);
    if (!response.ok) throw new Error();
    const places = await response.json();
    list.replaceChildren(...places.map((place) => {
      const button = document.createElement("button");
      button.textContent = place.display_name;
      button.onclick = () => {
        const p = [Number(place.lat), Number(place.lon)];
        list.hidden = true;
        if (tab === "route") { addStop(p); map.setView(p, 15); } else { showTab("pin"); select(p, true); }
      };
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

// ---- 分頁 ----

const tabs = [...document.querySelectorAll("[data-tab]")];
function showTab(name) {
  tab = name;
  for (const button of tabs) {
    const active = button.dataset.tab === name;
    button.setAttribute("aria-selected", active);
    $("pane-" + button.dataset.tab).hidden = !active;
  }
}
for (const button of tabs) button.onclick = () => showTab(button.dataset.tab);

// ---- 收藏 ----

const saved = store.get("saved", []);
function renderSaved() {
  store.set("saved", saved);
  $("saved-empty").hidden = saved.length > 0;
  $("saved").replaceChildren(...saved.map((item, i) => {
    const go = document.createElement("button");
    const detail = document.createElement("small");
    detail.textContent = format(item.point);
    go.append(item.name, detail);
    go.onclick = () => { showTab("pin"); select(item.point, true); };
    const remove = document.createElement("button");
    remove.textContent = "刪除";
    remove.setAttribute("aria-label", `刪除 ${item.name}`);
    remove.onclick = () => { saved.splice(i, 1); renderSaved(); };
    const li = document.createElement("li");
    li.append(go, remove);
    return li;
  }));
}
$("save").onclick = () => {
  const point = readTarget();
  if (!point) return;
  const dialog = $("save-dialog");
  dialog.returnValue = "";
  dialog.onclose = () => {
    const name = $("save-name").value.trim();
    if (dialog.returnValue !== "ok" || !name) return;
    saved.push({ name, point });
    renderSaved();
    toast("已加入收藏");
  };
  $("save-name").value = format(point);
  dialog.showModal();
  $("save-name").select();
};
$("save-cancel").onclick = () => $("save-dialog").close();

// ---- 路線 ----

let stops = [];
let path = [];       // 實際行走的座標
let pathToken = 0;   // 只採用最後一次規劃的結果
let planning = false;
const stopLayer = L.layerGroup().addTo(map);
const pathLine = L.polyline([], { color: "#c2410c", weight: 5, opacity: 0.8, interactive: false }).addTo(map);

const pathLength = (points) => points.slice(1).reduce((sum, p, i) => sum + map.distance(points[i], p), 0);

function addStop(point) { stops.push(point); planRoute(); }

async function planRoute() {
  const token = ++pathToken;
  const profile = $("profile").value;
  stopLayer.clearLayers();
  stops.forEach((p, i) => L.marker(p, {
    icon: L.divIcon({ className: "", html: `<div class="stop">${i + 1}</div>`, iconSize: [22, 22] }), interactive: false, keyboard: false,
  }).addTo(stopLayer));
  path = stops.slice();
  planning = profile !== "line" && stops.length > 1;
  renderRoute();
  if (!planning) return;
  try {
    const coords = stops.map((p) => `${p[1]},${p[0]}`).join(";");
    const response = await fetch(`https://routing.openstreetmap.de/routed-${profile}/route/v1/driving/${coords}?overview=full&geometries=geojson`);
    const data = await response.json();
    if (data.code !== "Ok") throw new Error();
    if (token !== pathToken) return;
    path = data.routes[0].geometry.coordinates.map(([lon, lat]) => [lat, lon]);
  } catch {
    if (token !== pathToken) return;
    $("profile").value = "line";
    toast("無法規劃道路路線，已改用直線");
  }
  planning = false;
  renderRoute();
}

function renderRoute() {
  pathLine.setLatLngs(path);
  $("route-info").textContent = planning ? "正在規劃道路路線…"
    : stops.length === 0 ? "在地圖上依序點選路線經過的地點。"
    : stops.length === 1 ? "再點一個地點就能形成路線。"
    : `${stops.length} 個地點，全長 ${meters(pathLength(path))}`;
  updateButtons();
}

$("profile").onchange = planRoute;
$("undo").onclick = () => { stops.pop(); planRoute(); };
$("clear-route").onclick = () => { stops = []; planRoute(); };
$("route-start").onclick = () => act("route", { points: path.map(([lat, lon]) => ({ lat, lon })), loop: $("loop").checked });
$("route-pause").onclick = () => act("route/pause", { paused: !state?.route?.paused });
$("route-stop").onclick = () => act("route/stop");

// ---- 速度 ----

let speedTimer;
let speedTouched = 0;
function showSpeed(kmh) {
  $("speed").value = kmh;
  $("speed-value").textContent = `${kmh} 公里/時`;
}
function setSpeed(kmh) {
  speedTouched = Date.now();
  showSpeed(kmh);
  clearTimeout(speedTimer);
  speedTimer = setTimeout(() => act("speed", { kmh }), 150);
}
$("speed").oninput = () => setSpeed(Number($("speed").value));
for (const button of document.querySelectorAll("[data-speed]")) button.onclick = () => setSpeed(Number(button.dataset.speed));

// ---- 搖桿 ----

const keys = new Set();
let wanted = null;      // 想要的方向（度），null 代表停止
let sent = null;
let sentAt = 0;
let sending = false;

/** 依序送出最新的方向，避免請求亂序造成放開後還在走。 */
async function pumpJoystick() {
  if (sending) return;
  sending = true;
  while (wanted !== sent || (wanted !== null && Date.now() - sentAt > 900)) {
    const value = wanted;
    const ok = await act("joystick", { bearing: value });
    sent = value;
    sentAt = Date.now();
    if (!ok) { wanted = sent = null; break; }
    await new Promise((resolve) => setTimeout(resolve, 80));
  }
  sending = false;
}
setInterval(() => { if (wanted !== null) pumpJoystick(); }, 300);

function steer(x, y) {
  const length = Math.hypot(x, y);
  const scale = 34 / Math.max(1, length);
  $("knob").style.transform = `translate(${x * scale}px, ${y * scale}px)`;
  wanted = length < 0.25 ? null : Math.round(Math.atan2(x, -y) * 180 / Math.PI + 360) % 360;
  pumpJoystick();
}

const stick = $("stick");
function drag(e) {
  const box = stick.getBoundingClientRect();
  steer((e.clientX - box.left) / box.width * 2 - 1, (e.clientY - box.top) / box.height * 2 - 1);
}
stick.onpointerdown = (e) => { stick.setPointerCapture(e.pointerId); drag(e); };
stick.onpointermove = (e) => { if (stick.hasPointerCapture(e.pointerId)) drag(e); };
stick.onlostpointercapture = () => steer(0, 0);

const directions = {
  KeyW: [0, -1], ArrowUp: [0, -1], KeyS: [0, 1], ArrowDown: [0, 1],
  KeyA: [-1, 0], ArrowLeft: [-1, 0], KeyD: [1, 0], ArrowRight: [1, 0],
};
function steerByKeys() {
  let x = 0, y = 0;
  for (const code of keys) { x += directions[code][0]; y += directions[code][1]; }
  steer(x, y);
}
addEventListener("keydown", (e) => {
  if (!directions[e.code] || e.ctrlKey || e.metaKey || e.altKey || e.target.closest?.("input, select, dialog")) return;
  e.preventDefault();
  if (!e.repeat) { keys.add(e.code); steerByKeys(); }
});
addEventListener("keyup", (e) => { if (keys.delete(e.code)) steerByKeys(); });
addEventListener("blur", () => { if (keys.size) { keys.clear(); steerByKeys(); } });

// ---- 裝置 ----

async function loadDevices() {
  if (state && !state.device && !state.connecting && !offline) {
    try { const devices = await api("devices"); listError = null; renderDevices(devices); }
    catch (e) { listError = e; renderDevices([]); }
    renderError();
  }
}
async function refreshDevices() {
  await loadDevices();
  setTimeout(refreshDevices, 3000);
}

let devicesKey = "";
function renderDevices(devices) {
  const key = JSON.stringify([devices, Boolean(state?.wireless)]);
  if (key === devicesKey) return;  // 沒變就不重畫，避免按鈕在點擊瞬間被換掉
  devicesKey = key;
  if (!devices.length) {
    const note = document.createElement("p");
    note.className = "note";
    note.textContent = state?.wireless
      ? "請用傳輸線接上 iPhone 並解鎖螢幕（需要 Apple Devices），或用下方的 Wi-Fi 配對。偵測到或配對完成後會顯示在這裡。"
      : "請用傳輸線接上 iPhone 並解鎖螢幕，偵測到後會顯示在這裡。";
    $("device-list").replaceChildren(note);
    return;
  }
  $("device-list").replaceChildren(...devices.map((d) => {
    const info = document.createElement("div");
    info.className = "grow";
    const name = document.createElement("strong");
    name.textContent = d.name;
    const detail = document.createElement("small");
    detail.textContent = [d.ios && `iOS ${d.ios}`, d.connection].filter(Boolean).join(" · ");
    info.append(name, detail);
    const button = document.createElement("button");
    button.className = "primary";
    button.textContent = "連線";
    button.onclick = () => connect(d.udid);
    const item = document.createElement("div");
    item.className = "device-item";
    item.append(info, button);
    return item;
  }));
}

async function connect(udid) {
  connectError = null;
  lastUdid = udid;
  render({ ...state, connecting: true, progress: "", error: null });
  try { render(await api("connect", { udid })); }
  catch (e) { connectError = e; await poll(); }
}
$("demo").onclick = async () => {
  connectError = listError = null;
  $("device-list").replaceChildren();
  devicesKey = "";
  if (await act("demo", { enabled: !state?.demo })) loadDevices();
};
$("disconnect").onclick = () => act("disconnect");

// ---- 手機網頁遙控 ----

async function phoneToggle(enabled) {
  try { renderPhone(await api("phone", { enabled })); } catch (e) { toast(e.message); }
}
$("phone-toggle").onclick = () => phoneToggle(!state?.phone?.enabled);

function renderPhone(info) {
  $("phone-toggle").textContent = info.enabled ? "關閉" : "開啟";
  $("phone-off").hidden = info.enabled;
  $("phone-panel").hidden = !info.enabled;
  const links = info.links || [];
  $("phone-links").replaceChildren(...links.map((link) => {
    const box = document.createElement("div");
    box.className = "phone-link";
    const title = document.createElement("strong");
    title.textContent = link.label;
    box.append(title);
    if (link.qr) {
      const qr = document.createElement("div");
      qr.className = "phone-qr";
      qr.innerHTML = link.qr;  // 後端產生的 SVG
      box.append(qr);
    }
    const url = document.createElement("span");
    url.className = "phone-url";
    url.textContent = link.url;
    box.append(url);
    return box;
  }));
  if (info.enabled && !links.length) $("phone-links").textContent = "找不到這台電腦的網路位址，請先連上 Wi-Fi。";
  $("phone-no-tailscale").hidden = !info.enabled || Boolean(info.tailscale);
}
let phoneShown = null;
let noticeShown = null;

// ---- 無線配對（無線版） ----

$("pair-start").onclick = () => act("pair/start");
$("pair-close").onclick = () => act("pair/cancel");
let pairState = "idle";

function renderPairing() {
  const p = state.pairing;
  $("pair-box").hidden = !state.wireless || Boolean(state.device) || state.connecting;
  if (!p) return;
  const active = p.state !== "idle";
  $("pair-start").hidden = active;
  $("pair-panel").hidden = !active;
  $("pair-name").textContent = p.name;
  $("pair-steps").hidden = !["waiting", "code"].includes(p.state);
  $("pair-code").hidden = p.state !== "code";
  $("pair-code").textContent = p.pin || "";
  $("pair-text").textContent = {
    waiting: "正在等待 iPhone 開始配對…若 Windows 詢問是否允許網路存取，請選「允許」。",
    code: "在 iPhone 上輸入這組代碼",
    done: `配對完成：${p.device}。裝置清單會出現 Wi-Fi 連線的 iPhone，按「連線」即可。之後在同一個 Wi-Fi 下不用再配對。`,
    error: p.message || "配對沒有完成，請再試一次。",
  }[p.state] || "";
  $("pair-close").textContent = ["done", "error"].includes(p.state) ? "關閉" : "取消";
  if (p.state === "done" && pairState !== "done") { devicesKey = ""; loadDevices(); }
  pairState = p.state;
}
$("reveal").onclick = async () => {
  try {
    await api("developer-mode/reveal", { udid: lastUdid });
    toast("選項已出現在手機的「設定 → 隱私權與安全性」最下方");
  } catch (e) { toast(e.message); }
};

function renderError() {
  const idle = state && !state.device && !state.connecting;
  const error = offline || (idle && (connectError || state.error || listError)) || null;
  $("error").hidden = !error;
  if (!error) return;
  $("error-text").textContent = error.message;
  $("driver-help").hidden = error.code !== "no_driver";
  $("devmode-help").hidden = error.code !== "developer_mode";
}

// ---- 狀態 ----

let followed = false;
let realShownAt = null;
const me = L.marker([0, 0], {
  icon: L.divIcon({ className: "", html: '<div class="me"></div>', iconSize: [20, 20] }), interactive: false, keyboard: false, zIndexOffset: 1000,
});
$("locate").onclick = () => { const p = state?.position || (state?.real && [state.real.lat, state.real.lon]) || realPos; if (p) map.setView(p, Math.max(map.getZoom(), 15)); };

function updateButtons() {
  const connected = Boolean(state?.device) && !offline;
  $("teleport").disabled = !connected;
  $("restore").disabled = offline || state?.connecting || !(connected || state?.reconnectable);
  $("route-start").disabled = !connected || planning || path.length < 2;
  $("undo").disabled = $("clear-route").disabled = !stops.length;
  $("stick-box").classList.toggle("off", !connected || !state.position);
}

function render(next) {
  state = next;
  const { device, route, position } = state;
  $("chip").textContent = state.connecting ? "連線中" : device ? (state.demo ? "示範模式" : "已連線") : "未連線";
  $("chip").classList.toggle("on", Boolean(device));
  $("device-list").hidden = Boolean(device) || state.connecting;
  $("device-connected").hidden = !device;
  $("demo").hidden = state.connecting || (Boolean(device) && !state.demo);
  $("demo").textContent = state.demo ? "離開示範模式，連接真的 iPhone" : "沒有 iPhone？先用示範模式試試";
  if (device) {
    connectError = null;
    $("device-name").textContent = device.name;
    $("device-detail").textContent = `iOS ${device.ios}`;
  }
  renderPairing();
  if (state.wireless) $("brand").textContent = "pikmin_ios_vpn 無線版";
  $("progress").hidden = !state.connecting;
  $("progress").textContent = state.progress || "正在連接 iPhone…";

  if (position || !device) realPos = null;
  const phoneReal = !position && state.real ? [state.real.lat, state.real.lon] : null;
  const shownReal = phoneReal || realPos;
  $("readout").hidden = !position && !shownReal;
  me.getElement()?.firstElementChild?.classList.toggle("real", !position && Boolean(shownReal));
  if (position) {
    $("readout-text").textContent = `虛擬位置 ${format(position)}`;
    me.setLatLng(position).addTo(map);
    // 移動中快走出畫面時自動跟上；第一次出現時也置中
    const moving = state.moving || (route && !route.paused);
    if (!followed || (moving && !map.getBounds().pad(-0.1).contains(position))) map.panTo(position);
    followed = true;
  } else if (shownReal) {
    const accuracy = state.real?.accuracy;
    $("readout-text").textContent = phoneReal
      ? (state.real.stuck
        ? `⚠ 手機仍回報最後的虛擬位置，虛擬定位可能沒有清除 ${format(phoneReal)}`
        : `真實位置（手機 GPS${accuracy ? `，誤差約 ${Math.round(accuracy)} 公尺` : ""}） ${format(phoneReal)}`)
      : `真實位置（依電腦定位，約略） ${format(realPos)}`;
    if (phoneReal && state.real.at !== realShownAt) {  // 手機剛回報新的 GPS：移過去一次
      realShownAt = state.real.at;
      map.setView(phoneReal, Math.max(map.getZoom(), 15));
    }
    me.setLatLng(shownReal).addTo(map);
    me.getElement()?.firstElementChild?.classList.add("real");
    followed = false;
  } else {
    me.remove();
    followed = false;
  }

  $("route-running").hidden = !route;
  $("route-start").hidden = Boolean(route);
  if (route) {
    $("route-progress").value = route.travelled / route.total;
    const left = route.returning ? route.travelled : route.total - route.travelled;
    const minutes = Math.ceil(left / (state.speed / 3.6) / 60);
    $("route-text").textContent = `${route.paused ? "已暫停" : route.returning ? "折返中" : "行走中"}，剩 ${meters(left)}，約 ${minutes} 分鐘`;
    $("route-pause").textContent = route.paused ? "繼續" : "暫停";
  }
  if (Date.now() - speedTouched > 1500) showSpeed(state.speed);
  renderError();
  updateButtons();
  if (state.notice && state.notice.id !== noticeShown) { noticeShown = state.notice.id; toast(state.notice.message); }
  const phoneOn = Boolean(state.phone?.enabled);
  if (phoneOn !== phoneShown) {  // 開關狀態改變時才重新取得網址和 QR Code
    phoneShown = phoneOn;
    if (phoneOn) api("phone").then(renderPhone).catch(() => {}); else renderPhone({ enabled: false, links: [] });
  }
}

async function poll() {
  try { const next = await api("status"); offline = null; render(next); }
  catch (e) { offline = e; renderError(); updateButtons(); }
}

renderSaved();
renderRoute();
(async function loop() { await poll(); setTimeout(loop, 500); })();
setTimeout(refreshDevices, 300);
