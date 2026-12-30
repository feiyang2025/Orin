"use strict";

// sunnypilot Vision viewer. The server only ships data: /api/state for the HUD,
// /api/params for the settings catalog, /api/actions for button actions. Every
// pixel of the HUD and the settings panel is rendered here in the browser.
const CONFIG = {
  ICE_GATHER_TIMEOUT_MS: 4000,
  STATE_POLL_MS: 250,
  MODEL_POLL_MS: 50,
  ACTION_POLL_MS: 1000,
  BASE_RETRY_MS: 1000,
  MAX_RETRY_MS: 10000,
  OVERLAY_AFTER_FAILURES: 2,
  // A peer connection that has negotiated but never reaches "connected" is a
  // reachability problem (firewall, different network, NAT), not something a
  // retry fixes. Give the WebRTC path a bounded budget, then switch transport.
  CONNECT_TIMEOUT_MS: 5000,
  WEBRTC_GIVEUP_MS: 12000,
  // How long a connected peer may take to hand us its first decoded frame. A
  // viewer that joins between keyframes waits out the encoder GOP first, so this
  // has to stay well above that.
  FRAME_WATCH_MS: 500,
  FRAME_WAIT_MS: 8000,
  // Camera liveness while the MJPEG fallback is active. The server reports how
  // old its newest frame is; anything older than this means the picture on screen
  // is a leftover.
  HEALTH_POLL_MS: 1000,
  CAMERA_STALE_S: 1.5,
};

const els = {
  stage: document.getElementById("stage"),
  video: document.getElementById("video"),
  videoFallback: document.getElementById("videoFallback"),
  modelOverlay: document.getElementById("modelOverlay"),
  status: document.getElementById("status"),
  statusDot: document.getElementById("statusDot"),
  statusText: document.getElementById("statusText"),
  overlay: document.getElementById("overlay"),
  overlayText: document.getElementById("overlayText"),
  retry: document.getElementById("retry"),
  fullscreen: document.getElementById("fullscreen"),
  toolbar: document.querySelector(".toolbar"),
  settingsBtn: document.getElementById("settingsBtn"),
  settingsPanel: document.getElementById("settingsPanel"),
  settingsClose: document.getElementById("settingsClose"),
  settingsSearch: document.getElementById("settingsSearch"),
  settingsFilter: document.getElementById("settingsFilter"),
  settingsList: document.getElementById("settingsList"),
  settingsCount: document.getElementById("settingsCount"),
  settingsStatus: document.getElementById("settingsStatus"),
  languageSelect: document.getElementById("languageSelect"),
  skinSelect: document.getElementById("skinSelect"),
  actionDialog: document.getElementById("actionDialog"),
  actionDialogTitle: document.getElementById("actionDialogTitle"),
  actionDialogText: document.getElementById("actionDialogText"),
  actionDialogClose: document.getElementById("actionDialogClose"),
};

// ---------------------------------------------------------------------------
// Skins
//
// Both skins are drawn by hud.js on the canvas; the id lands on <html> as
// data-skin so the renderer and style.css agree on which one is live.
// Registering a skin here is all it takes to offer it in the settings panel.
// skin id -> label msgid.
const SKINS = {
  sunnypilot: "Standard",
  "sunnypilot-onroad": "Cockpit",
  "sunnypilot-minimal": "Minimal",
  "sunnypilot-glass": "Glass",
  "sunnypilot-arc": "极境·星弧",
};

function normalizeSkin(name) {
  return Object.prototype.hasOwnProperty.call(SKINS, name) ? name : "sunnypilot";
}

function applySkin(name) {
  const skin = normalizeSkin(name);
  document.documentElement.dataset.skin = skin;
  if (els.skinSelect && els.skinSelect.value !== skin) els.skinSelect.value = skin;
}

function populateSkinSelector() {
  if (!els.skinSelect) return;
  const current = normalizeSkin(document.documentElement.dataset.skin);
  els.skinSelect.textContent = "";
  for (const [id, label] of Object.entries(SKINS)) {
    const option = document.createElement("option");
    option.value = id;
    option.textContent = t(label);
    els.skinSelect.append(option);
  }
  els.skinSelect.value = current;
}

applySkin("sunnypilot");

// ---------------------------------------------------------------------------
// Internationalisation
//
// The server exposes the same .po catalogs the on-device UI uses. The page
// fetches them once and keeps a flat msgid -> msgstr map, so a string only has
// to be translated in one place.
const i18n = {
  language: "en",
  configured: "auto",
  languages: [],
  messages: {},
  fonts: {},
};

function t(message, params) {
  let text = Object.prototype.hasOwnProperty.call(i18n.messages, message) ? i18n.messages[message] : message;
  if (params) {
    text = text.replace(/\{(\w+)\}/g, (match, key) => (Object.prototype.hasOwnProperty.call(params, key) ? String(params[key]) : match));
  }
  return text;
}

// The canvas HUD (hud.js) asks for translations through this hook.
window.carrotTranslate = t;

// Canvas HUD / model overlay, created once the DOM is ready.
let onroadHud = null;

function applyFont() {
  let style = document.getElementById("languageFont");
  if (!style) {
    style = document.createElement("style");
    style.id = "languageFont";
    document.head.append(style);
  }
  const font = i18n.fonts[i18n.language];
  if (!font) {
    style.textContent = "";
    document.body.style.fontFamily = "";
    return;
  }
  const format = font.endsWith(".ttf") ? "truetype" : "opentype";
  style.textContent = '@font-face{font-family:"Carrot Lang";src:url("/fonts/' + font + '") format("' + format + '");font-display:swap;}';
  document.body.style.fontFamily = '-apple-system, BlinkMacSystemFont, "Segoe UI", "Carrot Lang", "Carrot CJK", Roboto, sans-serif';
}

function applyStaticTranslations() {
  document.documentElement.lang = i18n.language;
  document.title = t("sunnypilot Vision");
  applyFont();
  for (const node of document.querySelectorAll("[data-i18n]")) {
    node.textContent = t(node.dataset.i18n);
  }
  for (const node of document.querySelectorAll("[data-i18n-title]")) {
    const value = t(node.dataset.i18nTitle);
    node.title = value;
    node.setAttribute("aria-label", value);
  }
  for (const node of document.querySelectorAll("[data-i18n-placeholder]")) {
    node.placeholder = t(node.dataset.i18nPlaceholder);
  }
  if (els.statusText.dataset.i18nKey) {
    els.statusText.textContent = t(els.statusText.dataset.i18nKey);
  }
  if (currentOverlayKey) {
    els.overlayText.textContent = t(currentOverlayKey.key, currentOverlayKey.params);
  } else if (els.overlayText.dataset.i18nKey) {
    els.overlayText.textContent = t(els.overlayText.dataset.i18nKey);
  }
  if (els.actionDialog && !els.actionDialog.classList.contains("hidden") && els.actionDialog.dataset.titleKey) {
    els.actionDialogTitle.textContent = t(els.actionDialog.dataset.titleKey);
  }
  populateSkinSelector();
  if (panel.loaded) renderPanel();
}

function populateLanguageSelector() {
  if (!els.languageSelect) return;
  els.languageSelect.textContent = "";
  const auto = document.createElement("option");
  auto.value = "auto";
  auto.textContent = t("Auto");
  els.languageSelect.append(auto);
  for (const language of i18n.languages) {
    const option = document.createElement("option");
    option.value = language.code;
    option.textContent = language.name;
    els.languageSelect.append(option);
  }
  els.languageSelect.value = i18n.configured;
}

async function loadCatalog(language) {
  const query = language && language !== "auto" ? "?lang=" + encodeURIComponent(language) : "";
  const response = await fetch("/api/i18n" + query, { cache: "no-store" });
  if (!response.ok) throw new Error("i18n HTTP " + response.status);
  const data = await response.json();
  i18n.language = data.language || "en";
  i18n.languages = Array.isArray(data.languages) ? data.languages : [];
  i18n.messages = data.messages && typeof data.messages === "object" ? data.messages : {};
  i18n.fonts = data.fonts && typeof data.fonts === "object" ? data.fonts : {};
  applyStaticTranslations();
}

async function loadSettings() {
  try {
    const response = await fetch("/api/settings", { cache: "no-store" });
    if (!response.ok) return;
    const data = await response.json();
    if (data && typeof data.language === "string") i18n.configured = data.language;
    if (data && typeof data.skin === "string") applySkin(data.skin);
  } catch (_) {
    // Keep the defaults when the settings endpoint is unavailable.
  }
}

async function initI18n() {
  await loadSettings();
  try {
    await loadCatalog(i18n.configured);
  } catch (_) {
    // English fallback: static markup already contains the source strings.
  }
  populateLanguageSelector();
  populateSkinSelector();
}

if (els.skinSelect) {
  els.skinSelect.addEventListener("change", async () => {
    const value = normalizeSkin(els.skinSelect.value);
    applySkin(value);
    try {
      await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ skin: value }),
        cache: "no-store",
      });
    } catch (_) {
      // The choice still applies for this session.
    }
  });
}

if (els.languageSelect) {
  els.languageSelect.addEventListener("change", async () => {
    const value = els.languageSelect.value;
    i18n.configured = value;
    try {
      await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language: value }),
        cache: "no-store",
      });
    } catch (_) {
      // The choice still applies for this session.
    }
    try {
      await loadCatalog(value);
    } catch (_) {
      // Keep the previous catalog on failure.
    }
    populateLanguageSelector();
  });
}

let peer = null;
let generation = 0;
let reconnectTimer = 0;
let connectTimer = 0;
let frameTimer = 0;
let failures = 0;
let webrtcStartedAt = 0;
let currentOverlayKey = null;
let fallbackActive = false;
let fallbackRetryTimer = 0;

let _activeTransport = { tag: "", detail: "等待连接...", tone: "" };

function setActiveTransport(tag, detail, tone) {
  _activeTransport = { tag: tag || "", detail: detail || "", tone: tone || "" };
  const liveEl = document.getElementById("spStreamLiveState");
  if (liveEl) {
    liveEl.textContent = detail;
    liveEl.className = "sp-stream-live-line" + (tone ? " " + tone : "");
  }
  if (els.statusText && els.statusText.dataset.i18nKey === "live" && tag) {
    els.statusText.textContent = `${t("live")} · ${tag}`;
  }
}

function setStatus(key, tone) {
  els.statusText.dataset.i18nKey = key;
  els.statusText.textContent = (key === "live" && _activeTransport.tag)
    ? `${t(key)} · ${_activeTransport.tag}`
    : t(key);
  els.status.className = "status";
  els.statusDot.className = "dot";
  if (tone) {
    els.status.classList.add(tone === "error" ? "error" : tone);
    els.statusDot.classList.add(tone);
  }
}

function showOverlay(key, params) {
  currentOverlayKey = { key, params };
  els.overlayText.dataset.i18nKey = key;
  els.overlayText.textContent = t(key, params);
  els.overlay.classList.remove("hidden");
}

function hideOverlay() {
  currentOverlayKey = null;
  els.overlay.classList.add("hidden");
}

function clearConnectTimer() {
  if (connectTimer) {
    clearTimeout(connectTimer);
    connectTimer = 0;
  }
}

// A peer connection can reach "connected" and still show nothing: the encoder
// has not produced a keyframe yet, or the frames never reach us. The <video>
// element is the only thing that knows, since it has no size until the first
// decoded frame arrives, so watch that rather than trusting the peer state.
function stopFrameWatch() {
  if (frameTimer) {
    clearInterval(frameTimer);
    frameTimer = 0;
  }
}

function armFrameWatch(myGeneration) {
  stopFrameWatch();
  let waited = 0;
  frameTimer = setInterval(() => {
    if (generation !== myGeneration) {
      stopFrameWatch();
      return;
    }
    if (els.video.videoWidth > 0) {
      stopFrameWatch();
      return;
    }
    waited += CONFIG.FRAME_WATCH_MS;
    if (waited < CONFIG.FRAME_WAIT_MS) return;
    stopFrameWatch();
    scheduleReconnect("Stream carries no picture. Retrying…");
  }, CONFIG.FRAME_WATCH_MS);
}

function closePeer() {
  const old = peer;
  peer = null;
  clearConnectTimer();
  stopFrameWatch();
  if (!old) return;
  old.ontrack = null;
  old.onconnectionstatechange = null;
  old.oniceconnectionstatechange = null;
  try {
    old.close();
  } catch (_) {
    // already closed
  }
  els.video.srcObject = null;
}

function waitForIce(connection, timeoutMs) {
  if (connection.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    let timer = 0;
    const finish = () => {
      connection.removeEventListener("icegatheringstatechange", onChange);
      clearTimeout(timer);
      resolve();
    };
    const onChange = () => {
      if (connection.iceGatheringState === "complete") finish();
    };
    connection.addEventListener("icegatheringstatechange", onChange);
    timer = setTimeout(finish, timeoutMs);
  });
}

function scheduleReconnect(reasonKey, params) {
  if (fallbackActive) return;
  closePeer();
  clearConnectTimer();
  if (reconnectTimer) return;
  failures += 1;
  // Every attempt negotiated fine but never connected: the media address we were
  // handed is not reachable from here. Keep spending the whole budget on that is
  // just a black screen, so switch transport instead.
  if (failures > CONFIG.OVERLAY_AFTER_FAILURES || Date.now() - webrtcStartedAt > CONFIG.WEBRTC_GIVEUP_MS) {
    // WebRTC keeps failing; the MJPEG fallback needs no signaling at all.
    startFallback();
    return;
  }
  const delay = Math.min(CONFIG.MAX_RETRY_MS, CONFIG.BASE_RETRY_MS * Math.pow(1.7, failures - 1));
  setStatus("reconnecting", failures > 1 ? "warn" : "error");
  // Show what actually went wrong. "Reconnecting…" on its own hides the reason
  // (webrtcd down, codec rejected, ICE unreachable), and that is what the user
  // has to be able to tell apart.
  showOverlay(reasonKey || "Reconnecting…", params);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = 0;
    connect();
  }, delay);
}

// WebRTC needs both peers to gather ICE candidates. Some embedded browsers
// (e.g. the Electron-based Review pane) gather none at all, so the connection
// can never come up. Fall back to the HTTP MJPEG stream from camerad instead:
// same camera, no webrtcd/encoder needed.
//
// The server encodes the JPEG at whatever width this window actually draws the
// picture at, instead of the old fixed 960 px preview: a desktop pane and a
// high-DPI phone then get the resolution they are really showing. The server
// clamps the request to the camera frame.
function fallbackStreamSrc() {
  const dpr = window.devicePixelRatio || 1;
  const want = Math.round(Math.min(1928, Math.max(320, window.innerWidth * dpr * 1.25)));
  return `/video.mjpg?width=${want}&ts=${Date.now()}`;
}

function startFallback() {
  if (fallbackActive) return;
  fallbackActive = true;
  generation += 1;
  closePeer();
  stopFmp4Stream();
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = 0;
  }
  els.video.classList.add("hidden");
  els.videoFallback.classList.remove("hidden");
  // Only report live once a frame actually lands.  A camera that is not running
  // answers the stream request with 503 and leaves the <img> blank, and claiming
  // "live" at that point makes a dead pipeline look healthy.
  setStatus("connecting…", "warn");
  showOverlay("Waiting for the device stream…");
  cameraStalePolls = 0;
  els.videoFallback.src = fallbackStreamSrc();
}

els.videoFallback.addEventListener("load", () => {
  if (!fallbackActive || !els.videoFallback.naturalWidth) return;
  failures = 0;
  hideOverlay();
  const w = els.videoFallback.naturalWidth;
  const h = els.videoFallback.naturalHeight;
  const fallbackNote = (_streamCfg.mode === "h264" || _streamCfg.mode === "hevc")
    ? `▲ 已回退 MJPEG (${w}×${h})`
    : `● 当前播放：MJPEG (${w}×${h})`;
  setActiveTransport("MJPEG", fallbackNote, _streamCfg.mode === "mjpeg" ? "ok" : "warn");
  setStatus("live", "live");
});

function stopFallback() {
  if (!fallbackActive) return;
  fallbackActive = false;
  if (fallbackRetryTimer) {
    clearTimeout(fallbackRetryTimer);
    fallbackRetryTimer = 0;
  }
  els.videoFallback.removeAttribute("src");
  els.videoFallback.classList.add("hidden");
  els.video.classList.remove("hidden");
}

els.videoFallback.addEventListener("error", () => {
  // MJPEG was unavailable (camera still starting) or the stream dropped.
  // Retry quietly instead of surfacing a WebRTC reconnect overlay.
  if (!fallbackActive) return;
  fallbackActive = false;
  els.videoFallback.classList.add("hidden");
  els.video.classList.remove("hidden");
  setStatus("reconnecting", "warn");
  showOverlay(CAMERA_LOST_KEY);
  if (fallbackRetryTimer) clearTimeout(fallbackRetryTimer);
  fallbackRetryTimer = setTimeout(() => {
    fallbackRetryTimer = 0;
    startFallback();
  }, CONFIG.BASE_RETRY_MS);
});

// The message shown when the camera has stopped feeding the fallback stream.
const CAMERA_LOST_KEY = "Stream unavailable. Retrying…";
// Re-attach after this many stale health polls (see pollHealth).
const STALE_REATTACH_POLLS = 2;
let cameraStalePolls = 0;

// cameraAge is the server's age of the newest frame it forwarded, in seconds.
// Nothing in the browser says a multipart body stopped arriving, so the badge
// follows the server's answer instead of the pixels on screen.
function applyCameraStatus(cameraAge) {
  if (!fallbackActive || cameraAge === null || cameraAge === undefined) return;
  if (cameraAge <= CONFIG.CAMERA_STALE_S) {
    failures = 0;
    cameraStalePolls = 0;
    if (currentOverlayKey && currentOverlayKey.key === CAMERA_LOST_KEY) hideOverlay();
    setStatus("live", "live");
    return;
  }
  setStatus("reconnecting", "warn");
  if (!currentOverlayKey || currentOverlayKey.key !== CAMERA_LOST_KEY) showOverlay(CAMERA_LOST_KEY);
  // The body this <img> is reading is dead, so only a fresh request can pick up a
  // camera that came back: the browser reports nothing when the stream drops.
  cameraStalePolls += 1;
  if (cameraStalePolls >= STALE_REATTACH_POLLS && cameraStalePolls % STALE_REATTACH_POLLS === 0) {
    els.videoFallback.src = fallbackStreamSrc();
  }
}

let _streamCfg = { mode: "mjpeg", bitrateKbps: 3000, encoders: {} };
let _streamCfgLoaded = false;
let _fmp4Abort = null;
let _fmp4Url = null;
let _fmp4Watchdog = 0;

let visionSync = null;

function presentVisionModel(sync, time) {
  if (!onroadHud || !sync.latest) return;
  const target = sync.first + Math.round(time * sync.fps);
  let best = null;
  let gap = 3;
  const now = performance.now();
  for (const item of sync.models) {
    const d = Math.abs(item.data.frameId - target);
    if (now - item.at < 600 && d < gap) {
      gap = d;
      best = item.data;
    }
  }
  onroadHud.setModel(best || {ok: false, frame: sync.latest.frame});
}

function startVisionSync(headers) {
  const id = headers.get("X-Vision-First-Id");
  const fps = Number(headers.get("X-Vision-Fps"));
  if (!id || !Number.isSafeInteger(Number(id)) || fps !== 20) return;
  const sync = visionSync = {first: Number(id), fps, models: [], latest: null, time: null};
  const tick = (_, meta) => {
    if (visionSync !== sync) return;
    sync.time = meta.mediaTime;
    presentVisionModel(sync, sync.time);
    sync.callback = els.video.requestVideoFrameCallback(tick);
  };
  if (els.video.requestVideoFrameCallback) sync.callback = els.video.requestVideoFrameCallback(tick);
}

function receiveVisionModel(data) {
  const sync = visionSync;
  if (!sync || !data.ok || !Number.isSafeInteger(data.frameId)) {
    if (sync) { sync.models = []; sync.latest = null; }
    if (onroadHud) onroadHud.setModel(data);
    return;
  }
  if (sync.latest && sync.latest.cameraMode !== data.cameraMode) sync.models = [];
  sync.latest = data;
  if (!sync.models.some(item => item.data.frameId === data.frameId)) {
    sync.models.push({data, at: performance.now()});
    if (sync.models.length > 16) sync.models.shift();
  }
  presentVisionModel(sync, sync.time ?? els.video.currentTime);
}

function stopFmp4Stream() {
  if (visionSync && visionSync.callback != null) els.video.cancelVideoFrameCallback?.(visionSync.callback);
  visionSync = null;
  if (_fmp4Watchdog) {
    clearTimeout(_fmp4Watchdog);
    _fmp4Watchdog = 0;
  }
  if (_fmp4Abort) {
    try { _fmp4Abort.abort(); } catch (_) {}
    _fmp4Abort = null;
  }
  if (_fmp4Url) {
    try { URL.revokeObjectURL(_fmp4Url); } catch (_) {}
    _fmp4Url = null;
    try {
      els.video.pause();
      els.video.removeAttribute("src");
      els.video.load();
    } catch (_) {}
  }
}

async function loadStreamConfig() {
  try {
    const r = await fetch("/api/stream_config", { cache: "no-store" });
    if (r.ok) {
      const d = await r.json();
      if (d && d.ok) {
        _streamCfg = {
          mode: d.mode || "mjpeg",
          bitrateKbps: Number(d.bitrateKbps || 3000),
          encoders: d.encoders || {},
        };
      }
    }
  } catch (_) {}
  _streamCfgLoaded = true;
}

function _pickMseMime(codec) {
  if (typeof window.MediaSource === "undefined") return null;
  const list = codec === "hevc"
    ? ['video/mp4; codecs="hvc1.1.6.L120.90"', 'video/mp4; codecs="hev1.1.6.L120.90"']
    : ['video/mp4; codecs="avc1.42E01E"', 'video/mp4; codecs="avc1.640028"'];
  for (const m of list) {
    try { if (MediaSource.isTypeSupported(m)) return m; } catch (_) {}
  }
  return null;
}

async function startFmp4Stream(requestedCodec, bitrateKbps, myGeneration) {
  stopFmp4Stream();
  let codec = requestedCodec === "hevc" ? "hevc" : "h264";
  let mime = _pickMseMime(codec);
  if (!mime && codec === "hevc") {
    codec = "h264";
    mime = _pickMseMime("h264");
  }
  if (!mime) {
    setActiveTransport("MJPEG", "▲ 浏览器不支持 MSE fMP4，已自动回退 MJPEG", "warn");
    startFallback();
    return;
  }

  const label = codec === "hevc" ? "H.265" : "H.264";
  setActiveTransport(label, `正在连接 ${label} fMP4 (${(bitrateKbps / 1000).toFixed(1)} Mbps)...`, "");

  stopFallback();
  els.videoFallback.classList.add("hidden");
  els.video.classList.remove("hidden");

  const ms = new MediaSource();
  _fmp4Url = URL.createObjectURL(ms);
  els.video.srcObject = null;
  els.video.src = _fmp4Url;

  const abortCtrl = new AbortController();
  _fmp4Abort = abortCtrl;
  let serverEncoder = "";

  // Watchdog: if no video frame decodes within 6s, auto-fallback to MJPEG
  _fmp4Watchdog = setTimeout(() => {
    _fmp4Watchdog = 0;
    if (generation !== myGeneration) return;
    if (!els.video.videoWidth) {
      setActiveTransport("MJPEG", `▲ ${label} fMP4 6秒未出画，已自动回退 MJPEG`, "warn");
      stopFmp4Stream();
      startFallback();
    }
  }, 6000);

  const onFirstFrame = () => {
    if (generation !== myGeneration) return;
    if (_fmp4Watchdog) {
      clearTimeout(_fmp4Watchdog);
      _fmp4Watchdog = 0;
    }
    failures = 0;
    hideOverlay();
    const res = els.video.videoWidth ? `${els.video.videoWidth}×${els.video.videoHeight}` : "1080p";
    const encPart = serverEncoder ? ` · ${serverEncoder}` : "";
    setActiveTransport(label, `● 切换成功：${label} fMP4 · ${res}${encPart} · ${(bitrateKbps / 1000).toFixed(1)} Mbps`, "ok");
    setStatus("live", "live");
  };
  els.video.addEventListener("loadeddata", onFirstFrame, { once: true });

  ms.addEventListener("sourceopen", async () => {
    if (generation !== myGeneration) return;
    let sb;
    try {
      sb = ms.addSourceBuffer(mime);
      sb.mode = "segments";
    } catch (_) {
      stopFmp4Stream();
      startFallback();
      return;
    }

    const queue = [];
    let wakeReader = null;
    const notifyReader = () => {
      if (wakeReader) {
        const fn = wakeReader;
        wakeReader = null;
        fn();
      }
    };
    abortCtrl.signal.addEventListener("abort", notifyReader, { once: true });

    const pump = () => {
      if (generation !== myGeneration || sb.updating || !queue.length) return;
      try {
        sb.appendBuffer(queue.shift());
      } catch (err) {
        // QuotaExceededError or decode failure: fall back cleanly instead of corrupting boxes
        stopFmp4Stream();
        startFallback();
      }
    };

    sb.addEventListener("updateend", () => {
      if (generation !== myGeneration) return;
      try {
        if (els.video.videoWidth > 0 && _fmp4Watchdog) onFirstFrame();
        if (els.video.buffered && els.video.buffered.length) {
          const end = els.video.buffered.end(els.video.buffered.length - 1);
          const start = els.video.buffered.start(0);
          if (end - els.video.currentTime > 0.7) {
            els.video.currentTime = Math.max(start, end - 0.12);
          }
          if (!sb.updating && end - start > 6.0) {
            sb.remove(start, end - 3.0);
            return;
          }
        }
      } catch (_) {}
      if (queue.length < 4) notifyReader();
      pump();
    });

    try {
      const resp = await fetch(`/video.mp4?codec=${codec}&bitrate=${bitrateKbps}&t=${Date.now()}`, {
        signal: abortCtrl.signal,
        cache: "no-store",
      });
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
      if (abortCtrl.signal.aborted || _fmp4Abort !== abortCtrl) return;
      startVisionSync(resp.headers);
      serverEncoder = resp.headers.get("X-Stream-Encoder") || "";
      els.video.play().catch(() => {});
      const reader = resp.body.getReader();
      while (generation === myGeneration) {
        // Backpressure: wait for SourceBuffer to drain instead of dropping mid-box MP4 chunks
        if (queue.length >= 6) {
          await new Promise((res) => { wakeReader = res; });
          if (generation !== myGeneration) break;
        }
        const { done, value } = await reader.read();
        if (done) break;
        if (value && value.byteLength) {
          queue.push(value);
          pump();
        }
      }
      if (generation === myGeneration && !abortCtrl.signal.aborted) {
        stopFmp4Stream();
        startFallback();
      }
    } catch (_) {
      if (abortCtrl.signal.aborted || generation !== myGeneration) return;
      stopFmp4Stream();
      startFallback();
    }
  }, { once: true });
}

async function connect() {
  if (document.hidden) return;
  const myGeneration = ++generation;
  closePeer();
  stopFmp4Stream();
  hideOverlay();
  setStatus("connecting", "warn");
  if (!_streamCfgLoaded) await loadStreamConfig();
  if (generation !== myGeneration) return;

  if (_streamCfg.mode === "h264" || _streamCfg.mode === "hevc") {
    startFmp4Stream(_streamCfg.mode, _streamCfg.bitrateKbps, myGeneration);
    return;
  }
  if (_streamCfg.mode === "mjpeg") {
    startFallback();
    return;
  }

  if (failures === 0) {
    webrtcStartedAt = Date.now();
  }

  const connection = new RTCPeerConnection({ iceServers: [] });
  peer = connection;
  connection.addTransceiver("video", { direction: "recvonly" });

  let localCandidates = 0;
  connection.onicecandidate = (event) => {
    if (event.candidate) localCandidates += 1;
  };

  connection.ontrack = (event) => {
    if (generation !== myGeneration) return;
    const stream = (event.streams && event.streams[0]) || new MediaStream([event.track]);
    els.video.srcObject = stream;
    els.video.play().catch(() => {});
    stopFallback();
    clearConnectTimer();
    armFrameWatch(myGeneration);
    failures = 0;
    hideOverlay();
    setStatus("live", "live");
  };

  connection.onconnectionstatechange = () => {
    if (generation !== myGeneration) return;
    const state = connection.connectionState;
    if (state === "connected") {
      clearConnectTimer();
      setStatus("live", "live");
    } else if (state === "failed" || state === "disconnected") {
      scheduleReconnect("Connection lost ({state})", { state });
    }
  };

  try {
    const offer = await connection.createOffer();
    await connection.setLocalDescription(offer);
    await waitForIce(connection, CONFIG.ICE_GATHER_TIMEOUT_MS);
    if (generation !== myGeneration) return;

    // No host/srflx candidates means WebRTC can never connect (a few embedded
    // browsers disable candidate gathering entirely). Skip the doomed
    // signaling round-trip and serve the camera over HTTP instead.
    if (localCandidates === 0) {
      startFallback();
      return;
    }

    const response = await fetch("/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sdp: connection.localDescription.sdp, cameras: ["road"] }),
      cache: "no-store",
    });
    if (generation !== myGeneration) return;

    if (!response.ok) {
      let message = t("Stream request failed ({status})", { status: response.status });
      try {
        const payload = await response.json();
        message = payload.message || payload.error || message;
      } catch (_) {
        // non-JSON error body
      }
      throw new Error(message);
    }

    const answer = await response.json();
    if (!answer || !answer.sdp) throw new Error(t("The device returned an empty answer"));
    await connection.setRemoteDescription({ type: answer.type || "answer", sdp: answer.sdp });
    setStatus("waiting", "warn");
    // Signaling succeeded, so from here it is ICE and media. A peer that was
    // handed an address it cannot reach never reports anything at all, and some
    // browsers sit in "new" quietly forever, so time it out here.
    clearConnectTimer();
    connectTimer = setTimeout(() => {
      connectTimer = 0;
      if (generation !== myGeneration || connection.connectionState === "connected") return;
      scheduleReconnect("Connection timed out ({state})", { state: connection.connectionState });
    }, CONFIG.CONNECT_TIMEOUT_MS);
  } catch (error) {
    if (generation !== myGeneration) return;
    // Server errors are already human readable; pass them straight through.
    scheduleReconnect(error && error.message ? error.message : String(error));
  }
}

// ---------------------------------------------------------------------------
// HUD
//
// The HUD has no DOM: hud.js draws the device's own onroad widgets on the
// canvas, and the page only hands it the /api/state snapshot. Nothing here
// measures, formats or hides a value - that is all in the renderer, so the
// browser and the device agree on what a number looks like.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Model trajectory + HUD
//
// /api/model returns the projected modelV2 path, lane lines, road edges and
// lead points in normalized camera coordinates (0..1). /api/state carries the
// full HUD snapshot. Both go straight into the canvas renderer in hud.js,
// which reproduces the on-device raylib HUD.
// ---------------------------------------------------------------------------
async function pollModel() {
  try {
    const response = await fetch("/api/model", { cache: "no-store" });
    if (response.ok) {
      const modelData = await response.json();
      receiveVisionModel(modelData);
    }
  } catch (_) {
    // the video path reports connectivity problems; keep polling quietly
  }
  setTimeout(pollModel, CONFIG.MODEL_POLL_MS);
}

let _currentMapMode = -1;
let _lastNavPoll = 0;
let _arLaneMatch = null;
let _lastLaneMatchPoll = 0;
let _lastRoutePoll = 0;
let _lastHdPoll = 0;
let _amapZoom = 16;
const _amapTileCache = new Map();
let _lastMapLat = 39.9042;
let _lastMapLon = 116.4074;
// A missed optional map script must not prevent the video and HUD from starting.
const _mapHeading = typeof MapHeading === "function" ? new MapHeading() : {update: () => null};
let _lastMapBearing = null;
let _hasRealGps = false;
let _splitRoutePoly = [];
let _splitRouteDest = null;
let _splitRouteDistM = 0;
let _splitRouteDurS = 0;
let _splitRouteLights = 0;
let _splitRouteName = "";
let _splitHdRoads = [];
let _tilePaintQueued = false;
let _mapSpeed = 0;
let _mapAccuracy = null;
let _roadCells = new Map();
let _longRoads = [];
let _indexedRoads = null;
let _laneLines = [];
let _laneExpiry = 0;
let _routeLabels = [];

function _queueTilePaint() {
  if (_tilePaintQueued || _currentMapMode === 0) return;
  _tilePaintQueued = true;
  requestAnimationFrame(() => {
    _tilePaintQueued = false;
    if (_currentMapMode > 0) drawAmapCanvas();
  });
}

function _mapTile(z, tx, ty, priority) {
  const key = `${z}/${tx}/${ty}`;
  let entry = _amapTileCache.get(key);
  if (entry) {
    _amapTileCache.delete(key);
    if (!entry.retryAt || performance.now() < entry.retryAt) {
      _amapTileCache.set(key, entry);
      return entry;
    }
  }
  const img = new Image();
  img.referrerPolicy = "no-referrer";
  img.fetchPriority = priority;
  img.decoding = "async";
  const sub = ((tx + ty) & 3) + 1;
  entry = {img, loaded: false, failures: entry?.failures || 0};
  _amapTileCache.set(key, entry);
  if (_amapTileCache.size > 220) _amapTileCache.delete(_amapTileCache.keys().next().value);
  img.onload = () => {
    if (_amapTileCache.get(key) !== entry) return;
    entry.loaded = true;
    _queueTilePaint();
  };
  img.onerror = () => {
    if (_amapTileCache.get(key) !== entry) return;
    const wait = Math.min(60000, 1000 * 2 ** Math.min(6, entry.failures++));
    entry.retryAt = performance.now() + wait;
    if (entry.failures <= 3) setTimeout(() => {
      if (_amapTileCache.get(key) === entry) _queueTilePaint();
    }, wait + 20);
  };
  img.src = `https://webrd0${sub}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x=${tx}&y=${ty}&z=${z}`;
  return entry;
}

function _visibleTiles(w,h,anchorX,anchorY,cx,cy,rot,z,ahead) {
  const c = Math.cos(rot), s = Math.sin(rot), n = 2 ** z;
  // A tile must intersect both screen axes and the two rotated tile axes.
  const radius = 128 * (Math.abs(c) + Math.abs(s));
  const hw = w / 2, hh = (h + ahead) / 2;
  const mx = hw - anchorX, my = hh - ahead - anchorY;
  const wx = cx + c * mx + s * my, wy = cy - s * mx + c * my;
  const rx = Math.abs(c)*hw + Math.abs(s)*hh, ry = Math.abs(s)*hw + Math.abs(c)*hh;
  const tiles = [];
  for (let x = Math.max(0,Math.floor((wx-rx)/256)); x <= Math.min(n-1,Math.floor((wx+rx)/256)); x++) {
    for (let y = Math.max(0,Math.floor((wy-ry)/256)); y <= Math.min(n-1,Math.floor((wy+ry)/256)); y++) {
      const dx = x*256+128-cx, dy = y*256+128-cy;
      const sx = anchorX+c*dx-s*dy, sy = anchorY+s*dx+c*dy;
      if (sx+radius < 0 || sx-radius > w || sy+radius < -ahead || sy-radius > h) continue;
      const pre = sy+radius < 0;
      tiles.push({x, y, pre, dist: Math.hypot(dx,dy)});
    }
  }
  return tiles.sort((a,b) => Number(a.pre)-Number(b.pre) || a.dist-b.dist);
}

function _prepareRoad(id, gcjPts) {
  if (!Array.isArray(gcjPts) || gcjPts.length < 2 || gcjPts.length > 4096) return null;
  let minLat=90,maxLat=-90,minLon=180,maxLon=-180;
  for (const p of gcjPts) {
    if (!Array.isArray(p) || !Number.isFinite(p[0]) || !Number.isFinite(p[1]) ||
        Math.abs(p[0]) > 85 || Math.abs(p[1]) > 180) return null;
    minLat=Math.min(minLat,p[0]); maxLat=Math.max(maxLat,p[0]);
    minLon=Math.min(minLon,p[1]); maxLon=Math.max(maxLon,p[1]);
  }
  return {id, gcjPts, minLat, maxLat, minLon, maxLon};
}

function _indexRoads(roads) {
  _roadCells = new Map();
  _longRoads = [];
  _indexedRoads = roads;
  for (const road of roads) {
    const x0=Math.floor(road.minLon*500), x1=Math.floor(road.maxLon*500);
    const y0=Math.floor(road.minLat*500), y1=Math.floor(road.maxLat*500);
    if ((x1-x0+1)*(y1-y0+1) > 64) { _longRoads.push(road); continue; }
    for (let x=x0;x<=x1;x++) for(let y=y0;y<=y1;y++) {
      const k=x+":"+y;
      if (!_roadCells.has(k)) _roadCells.set(k,[]);
      _roadCells.get(k).push(road);
    }
  }
}

function _nearRoads(lat,lon) {
  if (_indexedRoads !== _splitHdRoads) return _splitHdRoads;
  const items = new Set(_longRoads);
  const x=Math.floor(lon*500), y=Math.floor(lat*500);
  for (let i=x-1;i<=x+1;i++) for(let j=y-1;j<=y+1;j++) {
    for (const road of _roadCells.get(i+":"+j) || []) items.add(road);
  }
  return items;
}

function _roadVisible(rd,cx,cy,z,r) {
  if (!Number.isFinite(rd.minLat)) return true;
  const [x0,y0]=_latLonToWorldPx(rd.maxLat,rd.minLon,z);
  const [x1,y1]=_latLonToWorldPx(rd.minLat,rd.maxLon,z);
  return x1>=cx-r && x0<=cx+r && y1>=cy-r && y0<=cy+r;
}

// Place only names supplied by this route, on the corresponding road geometry.
function _prepareRouteLabels(path) {
  const labels=[];
  let start=0;
  if (!Array.isArray(path?.steps)) return labels;
  for (const step of path.steps) {
    if (!Array.isArray(step?.endGcj)) continue;
    let end=start;
    while (end<path.polyline.length && (path.polyline[end][0]!==step.endGcj[0] ||
           path.polyline[end][1]!==step.endGcj[1])) end++;
    if (end===path.polyline.length) break;
    if (end>start && step.road && typeof step.road==="string") {
      labels.push({pt:path.polyline[Math.floor((start+end)/2)],text:step.road.slice(0,20)});
    }
    start=end+1;
  }
  return labels;
}

function _drawRouteLabels(ctx,w,h,ax,ay,cx,cy,z,rot) {
  const used=[];
  ctx.save();
  ctx.font="600 13px system-ui, sans-serif";
  ctx.textAlign="center";
  ctx.textBaseline="middle";
  ctx.lineWidth=3;
  ctx.strokeStyle="rgba(255,255,255,0.96)";
  ctx.fillStyle="#19364d";
  for (const {pt,text} of _routeLabels) {
    const [wx,wy]=_latLonToWorldPx(pt[0],pt[1],z);
    const dx=wx-cx, dy=wy-cy;
    const x=dx*Math.cos(rot)-dy*Math.sin(rot), y=dx*Math.sin(rot)+dy*Math.cos(rot)-14;
    if (ax+x<60 || ax+x>w-60 || ay+y<50 || ay+y>h-40 || Math.hypot(x,y)<52) continue;
    if (used.some(p=>p.text===text || (Math.abs(x-p.x)<155 && Math.abs(y-p.y)<34))) continue;
    ctx.save();
    ctx.translate(dx,dy);
    ctx.rotate(-rot);
    ctx.strokeText(text,0,-14,140);
    ctx.fillText(text,0,-14,140);
    ctx.restore();
    used.push({x,y,text});
    if (used.length>=4) break;
  }
  ctx.restore();
}


function _latLonToWorldPx(glat, glon, z) {
  const n = Math.pow(2, z);
  const latRad = glat * Math.PI / 180;
  return [
    ((glon + 180) / 360) * n * 256,
    (1 - Math.log(Math.tan(latRad) + 1 / Math.cos(latRad)) / Math.PI) / 2 * n * 256,
  ];
}

function drawOverviewMiniMap() {
  const cv = document.getElementById("mapOverviewCanvas");
  const progBar = document.getElementById("mapProgressBar");
  if (!cv) return;
  if (!_splitRoutePoly || _splitRoutePoly.length < 2) {
    cv.classList.add("hidden");
    if (progBar) progBar.classList.add("hidden");
    return;
  }
  cv.classList.add("hidden");
  if (progBar) progBar.classList.toggle("hidden", routeProgress == null || !_hasRealGps);
  const w = cv.width;
  const h = cv.height;
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, w, h);

  const [eglat, eglon] = wgs84ToGcj02(_lastMapLat, _lastMapLon);
  const first = _splitRoutePoly[0];
  const last = _splitRoutePoly[_splitRoutePoly.length - 1];
  const cosLat = Math.cos(((first[0] + last[0]) * 0.5) * Math.PI / 180);

  // Rotate overview so start -> destination always runs bottom -> top
  const rdx = (last[1] - first[1]) * cosLat;
  const rdy = (last[0] - first[0]);
  const rotAngle = Math.atan2(rdx, rdy); // clockwise from north; rotate CCW by -rotAngle so dest points up (+Y)
  const ca = Math.cos(rotAngle);
  const sa = Math.sin(rotAngle);
  const toRot = (la, lo) => {
    const x = (lo - first[1]) * cosLat;
    const y = (la - first[0]);
    return [x * ca - y * sa, x * sa + y * ca];
  };

  // Compute route progress along polyline (0..1)
  const pct = routeProgress ?? 0;
  const bestIdx = Math.round(pct * (_splitRoutePoly.length - 1));
  const pctInt = Math.round(pct * 100);

  // Update right-middle vertical progress bar
  const doneEl = document.getElementById("mapProgDone");
  const carEl = document.getElementById("mapProgCar");
  const pctEl = document.getElementById("mapProgPct");
  const remEl = document.getElementById("mapProgRemain");
  if (remEl) {
    if (_splitRouteTmcs.length) {
      let tSum = 0;
      for (const seg of _splitRouteTmcs) tSum += Number(seg.distance || 0);
      if (tSum > 0) {
        const stops = [];
        let acc = 0;
        for (const seg of _splitRouteTmcs) {
          const d = Number(seg.distance || 0);
          if (d <= 0) continue;
          const p1 = (acc * 100 / tSum).toFixed(1) + "%";
          acc += d;
          const p2 = (acc * 100 / tSum).toFixed(1) + "%";
          const st = String(seg.status || "");
          const col = st.includes("严重") ? "#991b1b"
                    : st.includes("拥堵") ? "#ef4444"
                    : st.includes("缓行") ? "#facc15"
                    : st.includes("畅通") ? "#22c55e"
                    : "#38bdf8";
          stops.push(`${col} ${p1}`, `${col} ${p2}`);
        }
        remEl.style.background = `linear-gradient(to top, ${stops.join(", ")})`;
      }
    } else {
      remEl.style.background = "linear-gradient(to top, #22c55e, #38bdf8)";
    }
  }
  if (doneEl) doneEl.style.height = pctInt + "%";
  if (carEl) carEl.style.bottom = pctInt + "%";
  if (pctEl) pctEl.textContent = pctInt + "%";

  const rotPoly = _splitRoutePoly.map((pt) => toRot(pt[0], pt[1]));
  const rotEgo = toRot(eglat, eglon);
  let minX = rotEgo[0], maxX = rotEgo[0], minY = rotEgo[1], maxY = rotEgo[1];
  for (const rp of rotPoly) {
    if (rp[0] < minX) minX = rp[0];
    if (rp[0] > maxX) maxX = rp[0];
    if (rp[1] < minY) minY = rp[1];
    if (rp[1] > maxY) maxY = rp[1];
  }
  const padX = 16;
  const padTop = 20;
  const padBot = 22;
  const spanX = Math.max(0.002, maxX - minX);
  const spanY = Math.max(0.002, maxY - minY);
  const scale = Math.min((w - padX * 2) / spanX, (h - padTop - padBot) / spanY);
  const offX = (w - spanX * scale) / 2;
  const offY = padBot + ((h - padTop - padBot) - spanY * scale) / 2;
  const projR = (rx, ry) => [offX + (rx - minX) * scale, h - (offY + (ry - minY) * scale)];

  // Subtle grid
  ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(w / 2, 18); ctx.lineTo(w / 2, h - 20);
  ctx.moveTo(6, h / 2); ctx.lineTo(w - 6, h / 2);
  ctx.stroke();

  // Driven portion (gray) + Remaining portion (white halo + bright blue)
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  if (bestIdx > 0) {
    ctx.beginPath();
    for (let i = 0; i <= bestIdx; i++) {
      const [x, y] = projR(rotPoly[i][0], rotPoly[i][1]);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "rgba(148, 163, 184, 0.55)";
    ctx.lineWidth = 3.5;
    ctx.stroke();
  }
  ctx.beginPath();
  for (let i = bestIdx; i < rotPoly.length; i++) {
    const [x, y] = projR(rotPoly[i][0], rotPoly[i][1]);
    if (i === bestIdx) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  ctx.strokeStyle = "rgba(255, 255, 255, 0.85)";
  ctx.lineWidth = 5;
  ctx.stroke();
  ctx.strokeStyle = "#0ea5e9";
  ctx.lineWidth = 3;
  ctx.stroke();

  // Destination red dot (top)
  const [dx, dy] = projR(rotPoly[rotPoly.length - 1][0], rotPoly[rotPoly.length - 1][1]);
  ctx.beginPath();
  ctx.arc(dx, dy, 4.5, 0, Math.PI * 2);
  ctx.fillStyle = "#ef4444";
  ctx.fill();
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 1.5;
  ctx.stroke();

  // Ego green dot (bottom -> moving up)
  const [ex, ey] = projR(rotEgo[0], rotEgo[1]);
  ctx.beginPath();
  ctx.arc(ex, ey, 5, 0, Math.PI * 2);
  ctx.fillStyle = "#22c55e";
  ctx.fill();
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.stroke();

  ctx.fillStyle = "rgba(226, 232, 240, 0.88)";
  ctx.font = "bold 10px sans-serif";
  ctx.fillText("全程概览", 8, 14);
  if (_splitRouteDistM > 0) {
    const km = (_splitRouteDistM / 1000).toFixed(1) + " km";
    const lg = _splitRouteLights > 0 ? ` · ${_splitRouteLights}灯` : "";
    ctx.fillStyle = "rgba(56, 189, 248, 0.95)";
    ctx.font = "bold 10px sans-serif";
    ctx.fillText("总程 " + km + lg, 6, h - 7);
  }
}

function wgs84ToGcj02(lat, lon) {
  if (lon < 72.004 || lon > 137.8347 || lat < 0.8293 || lat > 55.8271) return [lat, lon];
  const a = 6378245.0, ee = 0.00669342162296594323;
  const x = lon - 105.0, y = lat - 35.0;
  let dLat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
  dLat += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
  dLat += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0;
  dLat += (160.0 * Math.sin(y / 12.0 * Math.PI) + 320.0 * Math.sin(y * Math.PI / 30.0)) * 2.0 / 3.0;
  let dLon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
  dLon += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
  dLon += (20.0 * Math.sin(x * Math.PI) + 40.0 * Math.sin(x / 3.0 * Math.PI)) * 2.0 / 3.0;
  dLon += (150.0 * Math.sin(x / 12.0 * Math.PI) + 300.0 * Math.sin(x / 30.0 * Math.PI)) * 2.0 / 3.0;
  const radLat = lat / 180.0 * Math.PI;
  let magic = Math.sin(radLat);
  magic = 1 - ee * magic * magic;
  const sqrtMagic = Math.sqrt(magic);
  dLat = (dLat * 180.0) / ((a * (1 - ee)) / (magic * sqrtMagic) * Math.PI);
  dLon = (dLon * 180.0) / (a / sqrtMagic * Math.cos(radLat) * Math.PI);
  return [lat + dLat, lon + dLon];
}

let _splitRouteTmcs = [];
let _visionTl = { state: 0, conf: 0, ageS: null, fresh: false };
let _mapPanOffsetX = 0;
let _mapPanOffsetY = 0;
let _mapFreePan = false;
let _mapManualZoomUntil = 0;
let _matchedHdLane = null;

function _matchHdLane(glat, glon, bearingDeg) {
  if (!_splitHdRoads.length) return null;
  const mLat = 111320.0;
  const mLon = 111320.0 * Math.cos(glat * Math.PI / 180);
  const useHeading = Number.isFinite(bearingDeg);
  const candidates = [];

  for (const rd of _nearRoads(glat,glon)) {
    const pts = rd.gcjPts;
    if (!pts || pts.length < 2) continue;
    let bestD = Infinity;
    let bestProjLat = glat;
    let bestProjLon = glon;
    let bestSegDeg = 0;
    let bestLatOff = 0;

    for (let i = 0; i < pts.length - 1; i++) {
      const ax = (pts[i][1] - glon) * mLon;
      const ay = (pts[i][0] - glat) * mLat;
      const bx = (pts[i + 1][1] - glon) * mLon;
      const by = (pts[i + 1][0] - glat) * mLat;
      const vx = bx - ax;
      const vy = by - ay;
      const len2 = vx * vx + vy * vy;
      if (len2 < 0.25) continue;
      let t = -(ax * vx + ay * vy) / len2;
      if (t < 0) t = 0;
      else if (t > 1) t = 1;
      const px = ax + t * vx;
      const py = ay + t * vy;
      const d = Math.hypot(px, py);
      if (d < bestD) {
        bestD = d;
        bestProjLat = glat + py / mLat;
        bestProjLon = glon + px / mLon;
        bestSegDeg = (Math.atan2(vx, vy) * 180 / Math.PI + 360) % 360;
        const len = Math.sqrt(len2);
        // Signed lateral offset: + means lane is to the right of car along forward direction
        bestLatOff = (px * (vy / len) - py * (vx / len));
      }
    }

    if (bestD > 12.0) continue;
    if (useHeading) {
      let diff = Math.abs(((bestSegDeg - bearingDeg + 540) % 360) - 180);
      if (diff > 50) continue;
    } else if (bestD > 8.0) {
      continue;
    }
    candidates.push({
      id: rd.id,
      distM: bestD,
      latOff: bestLatOff,
      projLat: bestProjLat,
      projLon: bestProjLon,
      segDeg: bestSegDeg,
    });
  }

  if (!candidates.length) return null;
  // These are roads, not ordered lanes. Do not bias them using painted
  // lane counts or advance the position filter each time a tile loads.
  candidates.sort((a,b) => a.distM-b.distM);
  const chosen = candidates[0];
  if (chosen.distM > 10 || (_mapAccuracy != null && _mapAccuracy > 10)) return null;
  if (candidates.length > 1 && candidates[1].distM-chosen.distM < 1.5) return null;
  return {
    roadId: chosen.id,
    distM: chosen.distM,
    canSnap: useHeading && _mapSpeed >= 2 && _mapAccuracy > 0 &&
      _mapAccuracy <= 5 && chosen.distM <= Math.min(3,_mapAccuracy),
    snapLat: chosen.projLat,
    snapLon: chosen.projLon,
  };
}

let _mapHeadingUp = localStorage.getItem("spMapHeadingUp") !== "0";

(function initMapOrientBtn() {
  const btn = document.getElementById("mapOrientBtn");
  if (!btn) return;
  const sync = () => {
    btn.textContent = _mapHeadingUp ? "🧭 车头朝上" : "⬆ 正北朝上";
    btn.classList.toggle("north-up", !_mapHeadingUp);
  };
  sync();
  btn.addEventListener("click", () => {
    _mapHeadingUp = !_mapHeadingUp;
    localStorage.setItem("spMapHeadingUp", _mapHeadingUp ? "1" : "0");
    sync();
    drawAmapCanvas();
  });

  // Live ResizeObserver on #mapBody so phone/window resize & splitter drag always rescale overlays immediately
  const mb = document.getElementById("mapBody");
  if (mb && typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => { drawAmapCanvas(); }).observe(mb);
  }
  window.addEventListener("resize", () => { drawAmapCanvas(); });

  // Interactive Pan + Wheel Zoom + Mobile Pinch-to-Zoom on #mapCanvas
  const cv = document.getElementById("mapCanvas");
  const recBtn = document.getElementById("mapRecenterBtn");
  const syncRecenter = () => {
    if (recBtn) recBtn.classList.toggle("hidden", !_mapFreePan);
  };
  if (recBtn) {
    recBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      _mapFreePan = false;
      _mapPanOffsetX = 0;
      _mapPanOffsetY = 0;
      _mapManualZoomUntil = 0;
      syncRecenter();
      drawAmapCanvas();
    });
  }
  if (cv) {
    let dragActive = false;
    let lastX = 0, lastY = 0;
    let pinchDist = 0;
    let pinchZoomAccum = 0;

    const applyScreenDelta = (sdx, sdy) => {
      const rot = _mapHeadingUp ? -((_lastMapBearing || 0) * Math.PI / 180) : 0;
      const c = Math.cos(-rot);
      const s = Math.sin(-rot);
      _mapPanOffsetX -= (sdx * c - sdy * s);
      _mapPanOffsetY -= (sdx * s + sdy * c);
      _mapFreePan = true;
      syncRecenter();
      drawAmapCanvas();
    };

    const changeZoom = (delta) => {
      const nextZ = Math.max(12, Math.min(19, _amapZoom + delta));
      if (nextZ !== _amapZoom) {
        const factor = Math.pow(2, nextZ - _amapZoom);
        _mapPanOffsetX *= factor;
        _mapPanOffsetY *= factor;
        _amapZoom = nextZ;
        _mapManualZoomUntil = Date.now() + 15000;
        drawAmapCanvas();
      }
    };

    cv.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      dragActive = true;
      lastX = e.clientX;
      lastY = e.clientY;
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragActive) return;
      const dx = e.clientX - lastX;
      const dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      applyScreenDelta(dx, dy);
    });
    window.addEventListener("mouseup", () => { dragActive = false; });
    cv.addEventListener("wheel", (e) => {
      e.preventDefault();
      changeZoom(e.deltaY < 0 ? 1 : -1);
    }, { passive: false });

    cv.addEventListener("touchstart", (e) => {
      if (e.touches.length === 1) {
        dragActive = true;
        pinchDist = 0;
        lastX = e.touches[0].clientX;
        lastY = e.touches[0].clientY;
      } else if (e.touches.length === 2) {
        dragActive = false;
        pinchDist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        pinchZoomAccum = 0;
      }
    }, { passive: true });
    cv.addEventListener("touchmove", (e) => {
      if (e.touches.length === 1 && dragActive) {
        e.preventDefault();
        const dx = e.touches[0].clientX - lastX;
        const dy = e.touches[0].clientY - lastY;
        lastX = e.touches[0].clientX;
        lastY = e.touches[0].clientY;
        applyScreenDelta(dx, dy);
      } else if (e.touches.length === 2 && pinchDist > 0) {
        e.preventDefault();
        const cur = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        const ratio = cur / pinchDist;
        pinchDist = cur;
        pinchZoomAccum += Math.log2(ratio);
        if (pinchZoomAccum >= 0.45) {
          changeZoom(1);
          pinchZoomAccum = 0;
        } else if (pinchZoomAccum <= -0.45) {
          changeZoom(-1);
          pinchZoomAccum = 0;
        }
      }
    }, { passive: false });
    cv.addEventListener("touchend", () => {
      dragActive = false;
      pinchDist = 0;
    });
  }

  // Click bottom-left compact full-screen button to toggle Full-Screen Solo Map (2) <-> Split-Screen (1)
  const fullBtn = document.getElementById("mapFullBtn");
  if (fullBtn) {
    fullBtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const nextMode = _currentMapMode === 2 ? 1 : 2;
      _currentMapMode = nextMode;
      document.body.classList.toggle("map-mode-1", nextMode === 1);
      document.body.classList.toggle("map-mode-2", nextMode === 2);
      drawAmapCanvas();
      window.dispatchEvent(new Event("resize"));
      try {
        await fetch("/api/params", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: "MapDisplayMode", value: nextMode }),
        });
      } catch (_) {}
    });
  }
  const ov = document.getElementById("mapOverviewCanvas");
  if (ov) {
    ov.title = "点击切换全屏地图 / 分屏模式";
    ov.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const nextMode = _currentMapMode === 2 ? 1 : 2;
      _currentMapMode = nextMode;
      document.body.classList.toggle("map-mode-1", nextMode === 1);
      document.body.classList.toggle("map-mode-2", nextMode === 2);
      drawAmapCanvas();
      window.dispatchEvent(new Event("resize"));
      try {
        await fetch("/api/params", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: "MapDisplayMode", value: nextMode }),
        });
      } catch (_) {}
    });
  }
})();

function drawAmapCanvas() {
  const canvas = document.getElementById("mapCanvas");
  if (!canvas || _currentMapMode === 0) return;
  const w = canvas.clientWidth || 400;
  const h = canvas.clientHeight || 400;
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const uiScale = Math.max(0.45, Math.min(1.05, Math.min(w / 520, h / 640)));
  const mapBody = document.getElementById("mapBody");
  if (mapBody) mapBody.style.setProperty("--map-ui-scale", uiScale.toFixed(3));
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#0d131a";
  ctx.fillRect(0, 0, w, h);

  const [rawGlat, rawGlon] = wgs84ToGcj02(_lastMapLat, _lastMapLon);
  _matchedHdLane = _hasRealGps ? _matchHdLane(rawGlat, rawGlon, _lastMapBearing) : null;
  // A cached road is not a measured lane. A reliable fix takes precedence.
  const snap = _matchedHdLane && _matchedHdLane.canSnap;
  const glat = snap ? _matchedHdLane.snapLat : rawGlat;
  const glon = snap ? _matchedHdLane.snapLon : rawGlon;
  const z = _amapZoom;
  const n = Math.pow(2, z);
  const latRad = glat * Math.PI / 180;
  const carCx = ((glon + 180) / 360) * n * 256;
  const carCy = (1 - Math.log(Math.tan(latRad) + 1 / Math.cos(latRad)) / Math.PI) / 2 * n * 256;
  const cx = carCx + (_mapFreePan ? _mapPanOffsetX : 0);
  const cy = carCy + (_mapFreePan ? _mapPanOffsetY : 0);

  // In heading-up mode, place car lower (65% height) so more road ahead is visible,
  // and rotate the map layer by -bearing while keeping the car arrow pointing straight up.
  const anchorX = w / 2;
  const anchorY = _mapHeadingUp ? Math.round(h * 0.65) : Math.round(h / 2);
  const rotRad = _mapHeadingUp ? -((_lastMapBearing || 0) * Math.PI / 180) : 0;
  const coverR = _mapHeadingUp ? Math.hypot(w, h) * 0.72 : Math.max(w, h) * 0.55;

  ctx.save();
  ctx.translate(anchorX, anchorY);
  if (rotRad) ctx.rotate(rotRad);

  const ahead = _hasRealGps && _mapHeadingUp && !_mapFreePan && _mapSpeed >= 5 &&
    Number.isFinite(_lastMapBearing) && !navigator.connection?.saveData ? 96 : 0;
  for (const tile of _visibleTiles(w,h,anchorX,anchorY,cx,cy,rotRad,z,ahead)) {
    const entry = _mapTile(z,tile.x,tile.y,tile.pre ? "low" : tile.dist < 300 ? "high" : "auto");
    if (entry.loaded && !tile.pre) {
      ctx.drawImage(entry.img,Math.round(tile.x*256-cx),Math.round(tile.y*256-cy),256,256);
    }
  }

  // Cached roads and verified native linework are separate display layers.
  const liveLines = performance.now() < _laneExpiry && z >= 17 ? _laneLines : [];
  if (_splitHdRoads.length || liveLines.length) {
    ctx.save();
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    for (const rd of liveLines.length ? _splitHdRoads.concat(liveLines) : _splitHdRoads) {
      if (!rd.gcjPts || rd.gcjPts.length < 2 || !_roadVisible(rd,cx,cy,z,coverR+6)) continue;
      const isMatched = rd.id != null && _matchedHdLane && _matchedHdLane.roadId === rd.id;
      ctx.strokeStyle = isMatched ? "rgba(16, 185, 129, 0.95)" : "rgba(14, 165, 233, 0.72)";
      ctx.lineWidth = isMatched ? (z >= 17 ? 5.2 : 3.8) : (z >= 17 ? 3.2 : 2.2);
      if (rd.id == null) {
        ctx.strokeStyle = "rgba(14, 165, 233, 0.88)";
        ctx.lineWidth = 1.5;
      }
      ctx.beginPath();
      let started = false;
      for (const p of rd.gcjPts) {
        const [wx, wy] = _latLonToWorldPx(p[0], p[1], z);
        const sx = wx - cx;
        const sy = wy - cy;
        if (!started) { ctx.moveTo(sx, sy); started = true; }
        else ctx.lineTo(sx, sy);
      }
      ctx.stroke();
    }
    ctx.restore();
  }

  // Overlay active Amap navigation route polyline (bold blue + bright inner core)
  if (_splitRoutePoly.length >= 2) {
    ctx.save();
    ctx.beginPath();
    for (let i = 0; i < _splitRoutePoly.length; i++) {
      const [wx, wy] = _latLonToWorldPx(_splitRoutePoly[i][0], _splitRoutePoly[i][1], z);
      const sx = wx - cx;
      const sy = wy - cy;
      if (i === 0) ctx.moveTo(sx, sy);
      else ctx.lineTo(sx, sy);
    }
    ctx.strokeStyle = "#1d4ed8";
    ctx.lineWidth = z >= 17 ? 10 : 8;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.stroke();
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = z >= 17 ? 5.5 : 4.5;
    ctx.stroke();
    ctx.restore();
  }

  if (_mapHeadingUp && _routeLabels.length) _drawRouteLabels(ctx,w,h,anchorX,anchorY,cx,cy,z,rotRad);

  // Fused Map + Vision Traffic Light marker on upcoming route intersection
  let upcomingJunc = null;
  if (activeTarget && _hasRealGps) {
    const d = Math.hypot((activeTarget[0] - glat) * 111320,
                         (activeTarget[1] - glon) * 111320 * Math.cos(glat * Math.PI / 180));
    if (d >= 8 && d <= 320) upcomingJunc = { lat: activeTarget[0], lon: activeTarget[1], distM: Math.round(d) };
  }
  if (upcomingJunc) {
    const [jwx, jwy] = _latLonToWorldPx(upcomingJunc.lat, upcomingJunc.lon, z);
    const jsx = jwx - cx;
    const jsy = jwy - cy;
    ctx.save();
    ctx.translate(jsx, jsy);
    if (rotRad) ctx.rotate(-rotRad);
    const tlFresh = _visionTl && _visionTl.fresh;
    const tlState = tlFresh ? _visionTl.state : 0;
    const pillBg = tlState === 1 ? "rgba(220, 38, 38, 0.94)" : tlState === 2 ? "rgba(22, 163, 74, 0.94)" : "rgba(15, 23, 42, 0.88)";
    const pillBd = tlState === 1 ? "#fca5a5" : tlState === 2 ? "#86efac" : "rgba(148, 163, 184, 0.65)";
    const label = tlState === 1 ? `红灯 ${upcomingJunc.distM}m` : tlState === 2 ? `绿灯 ${upcomingJunc.distM}m` : `路口 ${upcomingJunc.distM}m`;
    ctx.font = "600 11px system-ui, -apple-system, sans-serif";
    const tw = Math.ceil(ctx.measureText(label).width);
    const pw = tw + 22;
    const ph = 22;
    ctx.beginPath();
    ctx.roundRect(-pw / 2, -ph - 6, pw, ph, 11);
    ctx.fillStyle = pillBg;
    ctx.fill();
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = pillBd;
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(-pw / 2 + 10, -ph / 2 - 6, 4, 0, Math.PI * 2);
    ctx.fillStyle = tlState === 1 ? "#ffffff" : tlState === 2 ? "#ffffff" : "#facc15";
    ctx.fill();
    ctx.fillStyle = "#ffffff";
    ctx.textBaseline = "middle";
    ctx.fillText(label, -pw / 2 + 17, -ph / 2 - 6);
    ctx.beginPath();
    ctx.arc(0, 0, 4.5, 0, Math.PI * 2);
    ctx.fillStyle = tlState === 1 ? "#ef4444" : tlState === 2 ? "#22c55e" : "#38bdf8";
    ctx.fill();
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.restore();
  }
  ctx.restore();

  ctx.save();
  if (_mapFreePan) {
    const dxCar = carCx - cx;
    const dyCar = carCy - cy;
    const cR = Math.cos(rotRad);
    const sR = Math.sin(rotRad);
    ctx.translate(anchorX + dxCar * cR - dyCar * sR, anchorY + dxCar * sR + dyCar * cR);
  } else {
    ctx.translate(anchorX, anchorY);
  }
  // Rotating N/E/S/W compass ring around ego car marker
  ctx.save();
  if (rotRad) ctx.rotate(rotRad);
  ctx.beginPath();
  ctx.arc(0, 0, 23, 0, Math.PI * 2);
  ctx.strokeStyle = "rgba(14, 165, 233, 0.35)";
  ctx.lineWidth = 1.5;
  ctx.stroke();
  ctx.font = "700 9.5px system-ui, -apple-system, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const compassDirs = [
    ["北", 0, -24, "#ef4444"],
    ["东", 24, 0, "#334155"],
    ["南", 0, 24, "#334155"],
    ["西", -24, 0, "#334155"],
  ];
  for (const [ch, dx, dy, col] of compassDirs) {
    ctx.save();
    ctx.translate(dx, dy);
    if (rotRad) ctx.rotate(-rotRad);
    ctx.lineWidth = 2.6;
    ctx.strokeStyle = "rgba(255, 255, 255, 0.92)";
    ctx.strokeText(ch, 0, 0);
    ctx.fillStyle = col;
    ctx.fillText(ch, 0, 0);
    ctx.restore();
  }
  ctx.restore();

  if (!_mapHeadingUp) ctx.rotate((_lastMapBearing || 0) * Math.PI / 180);
  ctx.beginPath();
  ctx.arc(0, 0, 14, 0, Math.PI * 2);
  ctx.fillStyle = _hasRealGps ? "rgba(69, 212, 131, 0.28)" : "rgba(240, 180, 41, 0.25)";
  ctx.fill();
  ctx.beginPath();
  ctx.moveTo(0, -11);
  ctx.lineTo(8, 9);
  ctx.lineTo(0, 5);
  ctx.lineTo(-8, 9);
  ctx.closePath();
  ctx.fillStyle = _hasRealGps ? "#22c55e" : "#f59e0b";
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.fill();
  ctx.stroke();
  ctx.restore();
  drawOverviewMiniMap();
}

function _compoundLaneSvg(dirs, activeDir) {
  const HI = "#ffffff";
  const DIM = "rgba(15, 23, 42, 0.52)";
  const hasS = dirs.includes("S");
  const hasL = dirs.includes("L");
  const hasR = dirs.includes("R");
  const hasU = dirs.includes("U");
  const cS = (activeDir === "S" || activeDir === "ALL") ? HI : DIM;
  const cL = (activeDir === "L" || activeDir === "ALL") ? HI : DIM;
  const cR = (activeDir === "R" || activeDir === "ALL") ? HI : DIM;
  const cU = (activeDir === "U" || activeDir === "ALL") ? HI : DIM;
  let parts = [];
  const drawBranch = (kind, col) => {
    if (kind === "S") {
      return `<path d="M16 26V6m0 0-4.5 4.8M16 6l4.5 4.8" stroke="${col}" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>`;
    }
    if (kind === "L") {
      return `<path d="M16 26V16a5 5 0 0 0-5-5H5.5m0 0 4-3.8M5.5 11l4 3.8" stroke="${col}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>`;
    }
    if (kind === "R") {
      return `<path d="M16 26V16a5 5 0 0 1 5-5h5.5m0 0-4-3.8M26.5 11l-4 3.8" stroke="${col}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>`;
    }
    if (kind === "V") return `<g transform="translate(32 0) scale(-1 1)">${drawBranch("U", col)}</g>`;
    if (kind === "U") {
      return `<path d="M21 26V12a5 5 0 0 0-10 0v7m0 0-3.5-3.5M11 19l3.5-3.5" stroke="${col}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>`;
    }
    return "";
  };
  const items = [];
  if (hasL) items.push(["L", cL]);
  if (hasR) items.push(["R", cR]);
  if (hasU) items.push(["U", cU]);
  if (dirs.includes("V")) items.push(["V", activeDir === "ALL" ? HI : DIM]);
  if (hasS) items.push(["S", cS]);
  items.sort((a, b) => (a[1] === HI ? 1 : 0) - (b[1] === HI ? 1 : 0));
  for (const [k, col] of items) parts.push(drawBranch(k, col));
  return `<svg viewBox="0 0 32 30" fill="none">${parts.join("")}</svg>`;
}

// Keep the HUD, turn card and actual lane markings on the same TBT definitions.
const TURN = {
  1: ["前方左转", "↰", "L"], 2: ["前方右转", "↱", "R"],
  3: ["向左前方", "↖", "L"], 4: ["向右前方", "↗", "R"],
  5: ["向左后方", "↙", "L"], 6: ["向右后方", "↘", "R"],
  7: ["前方掉头", "↶", "U"], 8: ["沿路直行", "↑", "S"],
  9: ["靠左行驶", "↖", "L"], 10: ["靠右行驶", "↗", "R"],
  11: ["三岔路走左侧", "↖", ""], 12: ["三岔路走中间", "居中", ""],
  13: ["三岔路走右侧", "↗", ""], 14: ["两直行靠左", "↖", ""],
  15: ["两直行靠右", "↗", ""], 16: ["三直行靠左", "↖", ""],
  17: ["三直行走中间", "居中", ""], 18: ["三直行靠右", "↗", ""],
  19: ["进入环岛", "入环", ""], 20: ["到达目的地", "⚑", ""],
  exitRing: ["驶出环岛", "出环", ""], // Web-only. Never alias a device guide code.
};

// BYD X2 maf_tbt.h LaneActionEnum. U/V are left/right U-turns. 13..15 are reserved.
const LANE_DIRS = ["S", "L", "LS", "R", "SR", "U", "LR", "LSR", "V", "SU",
                   "SV", "LU", "RV", "", "", "", "LSU", "RU", "LRU", "SRU", "LV"];

function renderLanes(el, nv) {
  const codes = Array.isArray(nv.laneActions) ? nv.laneActions : [];
  const hi = Array.isArray(nv.highlightLane) ? nv.highlightLane : [];
  const count = Number(nv.numberOfLanes);
  const visible = count > 0 && count === codes.length && codes.some(c => LANE_DIRS[c]);
  el.classList.toggle("hidden", !visible);
  if (!visible) { el.replaceChildren(); return; }
  const dir = TURN[nv.guideAction]?.[2] || "";
  el.innerHTML = codes.map((code, i) => {
    const dirs = LANE_DIRS[code];
    if (!dirs) return '<span class="map-lane-box">' + (code === 21 ? "公交" : "—") + '</span>';
    const on = hi.length === count && hi[i] === true && (!dir || dirs.includes(dir));
    return `<span class="map-lane-box${on ? " active" : ""}">${_compoundLaneSvg(dirs, on ? dir || "ALL" : "")}</span>`;
  }).join("");
}

let navSeq = 0;
let routeSeq = 0;
let expiryTimer = 0;
let routeTs = null;
let routeProgress = null;
let activeTarget = null;
let lastFixAt = -Infinity;

function clearGuidance() {
  clearTimeout(expiryTimer);
  if (onroadHud) onroadHud.setNavHint(null);
  if (onroadHud && typeof onroadHud.setNavBar === "function") onroadHud.setNavBar(null);
  activeTarget = null;
  routeProgress = null;
  _visionTl.fresh = false;
  for (const id of ["mapTurnCard", "mapSpeedLimit", "mapTurnLaneTag", "mapTlPill", "mapProgressBar"]) {
    document.getElementById(id)?.classList.add("hidden");
  }
  document.getElementById("mapTurnLanes")?.replaceChildren();
}

function setRoute(rt) {
  const p = rt?.paths?.[0];
  const valid = Array.isArray(p?.polyline) && p.polyline.length >= 2;
  const nextTs = valid ? rt.ts : null;
  if (routeTs !== nextTs) {
    ++navSeq;
    _lastNavPoll = 0;
    clearGuidance();
  }
  routeTs = nextTs;
  _splitRoutePoly = valid ? p.polyline : [];
  _routeLabels = valid ? _prepareRouteLabels(p) : [];
  _splitRouteTmcs = valid && Array.isArray(p.tmcs) ? p.tmcs : [];
  _splitRouteDest = valid ? rt.destGcj : null;
  _splitRouteDistM = valid ? Number(p.distanceM || 0) : 0;
  _splitRouteDurS = valid ? Number(p.durationS || 0) : 0;
  _splitRouteLights = valid ? Number(p.trafficLights || 0) : 0;
  _splitRouteName = valid ? rt.destName || "" : "";
  drawAmapCanvas();
}

function loseFix() {
  _mapHeading.update(null);
  _hasRealGps = false;
  _matchedHdLane = null;
  ++navSeq;
  clearGuidance();
}

function _turnSvg(action) {
  if (![1, 2, 7, 8, 19].includes(action)) {
    return TURN[action] ? `<svg viewBox="0 0 36 36"><text x="18" y="28" text-anchor="middle" font-size="${TURN[action][1].length > 1 ? 16 : 30}" fill="#22c55e">${TURN[action][1]}</text></svg>` : "";
  }
  const c = "#22c55e";
  if (action === 1) {
    return `<svg viewBox="0 0 36 36" fill="none"><path d="M23 30V15a5 5 0 0 0-5-5H9m0 0 5-5M9 10l5 5" stroke="${c}" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (action === 2) {
    return `<svg viewBox="0 0 36 36" fill="none"><path d="M13 30V15a5 5 0 0 1 5-5h9m0 0-5-5m5 5-5 5" stroke="${c}" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (action === 7) {
    return `<svg viewBox="0 0 36 36" fill="none"><path d="M24 30V14a6 6 0 0 0-12 0v9m0 0-4-4m4 4 4-4" stroke="${c}" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  if (action === 19) {
    return `<svg viewBox="0 0 36 36" fill="none"><circle cx="18" cy="18" r="7" stroke="${c}" stroke-width="3.4"/><path d="M18 31v-6m0-14V5m0 0-4 4m4-4 4 4" stroke="${c}" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
  return `<svg viewBox="0 0 36 36" fill="none"><path d="M18 30V7m0 0-6 6m6-6 6 6" stroke="${c}" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}

// Draggable vertical splitter for split-screen mode (mouse + touch)
(function initSplitter() {
  const sp = document.getElementById("splitter");
  if (!sp) return;
  const saved = Number(localStorage.getItem("spSplitLeft") || 55);
  if (Number.isFinite(saved) && saved >= 25 && saved <= 80) {
    document.documentElement.style.setProperty("--split-left", saved + "%");
  }
  let dragging = false;
  sp.addEventListener("pointerdown", (e) => {
    dragging = true;
    sp.classList.add("dragging");
    try { sp.setPointerCapture(e.pointerId); } catch (_) {}
    e.preventDefault();
  });
  sp.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const pct = Math.max(25, Math.min(80, (e.clientX / Math.max(1, window.innerWidth)) * 100));
    document.documentElement.style.setProperty("--split-left", pct.toFixed(1) + "%");
    localStorage.setItem("spSplitLeft", pct.toFixed(1));
    drawAmapCanvas();
    window.dispatchEvent(new Event("resize"));
  });
  const endDrag = () => {
    if (!dragging) return;
    dragging = false;
    sp.classList.remove("dragging");
    drawAmapCanvas();
    window.dispatchEvent(new Event("resize"));
  };
  sp.addEventListener("pointerup", endDrag);
  sp.addEventListener("pointercancel", endDrag);
})();

function updateMapPane(state) {
  const gps = state.gps;
  const validFix = gps && gps.hasFix && Number.isFinite(gps.lat) && Number.isFinite(gps.lon) &&
    Math.abs(gps.lat) <= 90 && Math.abs(gps.lon) <= 180 && (gps.lat !== 0 || gps.lon !== 0);
  _lastMapBearing = _mapHeading.update(validFix ? state : null);
  _mapSpeed = validFix && Number.isFinite(gps.speed) ? gps.speed : 0;
  _mapAccuracy = validFix && Number.isFinite(gps.hAcc) ? gps.hAcc : null;
  if (typeof updateSidebarTelemetry === "function") {
    try { updateSidebarTelemetry(state); } catch (_) {}
  }
  const pane = document.getElementById("mapPane");
  if (!pane) return;
  const mode = Number(state.mapDisplayMode || 0);
  if (mode !== _currentMapMode) {
    clearGuidance();
    ++navSeq;
    _lastNavPoll = 0;
    _currentMapMode = mode;
    document.body.classList.toggle("map-mode-1", mode === 1);
    document.body.classList.toggle("map-mode-2", mode === 2);
    pane.classList.toggle("hidden", mode === 0);
    window.dispatchEvent(new Event("resize"));
  }
  const camBadge = document.getElementById("mapCamBadge");
  if (camBadge) {
    const isWide = state.cameraMode === "wide";
    camBadge.textContent = isWide ? "镜头: 广角 120°" : "镜头: 远焦 30°";
    camBadge.classList.toggle("ok", true);
  }

  const gpsBadge = document.getElementById("mapGpsBadge");
  const rtkBadge = document.getElementById("mapRtkBadge");
  const coordsEl = document.getElementById("mapCoords");
  if (validFix) {
    _hasRealGps = true;
    lastFixAt = performance.now();
    _lastMapLat = gps.lat;
    _lastMapLon = gps.lon;
    if (gpsBadge) {
      gpsBadge.textContent = `GPS: ${gps.satellites ?? 0}颗`;
      gpsBadge.classList.add("ok");
    }
    if (rtkBadge) {
      const acc = gps.hAcc != null ? ` (${Number(gps.hAcc).toFixed(2)}m)` : "";
      rtkBadge.textContent = `RTK: ${gps.rtkState || "SINGLE"}${acc}`;
      rtkBadge.classList.toggle("ok", gps.rtkState === "RTK_FIXED" || gps.rtkState === "RTK_FLOAT");
    }
    if (coordsEl) {
      const hdop = gps.hdop != null ? ` | HDOP: ${Number(gps.hdop).toFixed(2)}` : "";
      coordsEl.textContent = `坐标: ${gps.lat.toFixed(6)}, ${gps.lon.toFixed(6)} | 海拔: ${Number(gps.alt || 0).toFixed(1)}m | 卫星: ${gps.satellites ?? 0}颗${hdop}`;
    }
  } else {
    if (_hasRealGps) loseFix();
    if (gpsBadge) {
      gpsBadge.textContent = gps ? `GPS: ${gps.satellites ?? 0}颗` : "GPS: 等待定位";
      gpsBadge.classList.remove("ok");
    }
    if (rtkBadge) {
      rtkBadge.textContent = gps ? `RTK: ${gps.rtkState || "NO_FIX"}` : "RTK: --";
      rtkBadge.classList.remove("ok");
    }
  }
  drawAmapCanvas();

  const now = Date.now();
  if (mode === 0) {
    pollNavigation(state, now);
    return;
  }
  // Poll BYD HD map roads every 30s
  if (now - _lastHdPoll > 30000) {
    _lastHdPoll = now;
    fetch("/api/gaode/hdmap", { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((hd) => {
        if (hd && Array.isArray(hd.roads)) {
          _splitHdRoads = hd.roads.map(rd => _prepareRoad(rd?.id,rd?.pts)).filter(Boolean);
          _indexRoads(_splitHdRoads);
          _laneExpiry = performance.now() + Math.min(300000, Math.max(0, Number(hd.laneTtlMs) || 0));
          _laneLines = Array.isArray(hd.laneLines)
            ? hd.laneLines.map(line => _prepareRoad(null,line)).filter(Boolean) : [];
          drawAmapCanvas();
        }
      })
      .catch(() => {});
  }
  // Poll active Amap route polyline every 3s
  if (now - _lastRoutePoll > 3000) {
    _lastRoutePoll = now;
    const seq = ++routeSeq;
    fetch("/api/gaode/route", { cache: "no-store" })
      .then(r => r.ok ? r.json() : null)
      .then(d => { if (seq === routeSeq && d) setRoute(d.route); })
      .catch(() => {});
  }
  pollNavigation(state, now);
}

function pollNavigation(state, now) {
  if (now - _lastLaneMatchPoll >= 500 && state?.gps?.hasFix) {
    _lastLaneMatchPoll = now;
    fetch("/api/gaode/lane_match", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        lat: state.gps.lat, lon: state.gps.lon,
        heading: Number.isFinite(state.gps.bearingDeg) ? state.gps.bearingDeg : null,
        rtkState: state.gps.rtkState || "SINGLE",
        rtkUsed: !!state.gps.rtkUsed,
      }),
    }).then(r => r.ok ? r.json() : null).then(m => { if (m) { _arLaneMatch = m; if (onroadHud && typeof onroadHud.setLaneMatch === "function") onroadHud.setLaneMatch(m); } }).catch(() => {});
  }
  if (now - _lastNavPoll < 500) return;
  _lastNavPoll = now;
  const seq = ++navSeq;
  const started = performance.now();
  fetch("/api/nav_status", { cache: "no-store" })
    .then(r => r.ok ? r.json() : null)
    .then(nav => {
      if (seq !== navSeq) return;
      _sbBridgeAlive = !!nav?.bridgeAlive;
      if (!nav) { clearGuidance(); return; }
      const nv = nav.nav?.exitRing ? { ...nav.nav, guideAction: "exitRing" } : nav.nav;
      const ttl = 2000 - 1000 * nv?.age - (performance.now() - started);
      const valid = _hasRealGps && performance.now() - lastFixAt < 1500 && nav.bridgeAlive &&
        nav.hdMapEnabled !== false && nv?.valid && nv.naviStatus === 1 &&
        Number.isFinite(nv.age) && nv.age >= 0 && ttl > 0 &&
        Number.isFinite(nv.distanceToNextGuidance) && nv.distanceToNextGuidance >= 0 &&
        !!TURN[nv.guideAction];
      if (!valid) clearGuidance();
      else {
        clearTimeout(expiryTimer);
        expiryTimer = setTimeout(clearGuidance, ttl);
        const ours = nv.routeTs != null && nv.routeTs === routeTs;
        activeTarget = ours && Array.isArray(nv.targetWgs) ? wgs84ToGcj02(...nv.targetWgs) : null;
        routeProgress = ours && _splitRouteDistM > 0
          ? Math.min(1, Math.max(0, 1 - nv.distanceToDestination / _splitRouteDistM)) : null;
        if (onroadHud) onroadHud.setNavHint({
          valid: true, guideAction: nv.guideAction, symbol: TURN[nv.guideAction][1],
          distM: nv.distanceToNextGuidance, expires: performance.now() + ttl,
          laneMatch: (_arLaneMatch && _arLaneMatch.matched) ? _arLaneMatch : null,
          targetWgs: Array.isArray(nv.targetWgs) ? nv.targetWgs : null,
        });
        if (onroadHud && typeof onroadHud.setNavBar === "function") {
          const _tInfo = TURN[nv.guideAction] || ["", "↑", "S"];
          onroadHud.setNavBar({
            valid: true,
            action: nv.guideAction,
            actionText: _tInfo[0],
            symbol: _tInfo[1],
            distM: nv.distanceToNextGuidance,
            destDistM: Number.isFinite(nv.distanceToDestination) ? nv.distanceToDestination : 0,
            progress: routeProgress,
            roadName: nv.nextRoadName || nv.roadName || "",
            destName: nav.destination?.name || "",
            lanes: Array.isArray(nv.laneActions) ? nv.laneActions : [],
            highlightLane: Array.isArray(nv.highlightLane) ? nv.highlightLane : [],
            tlStatus: Number(nv.trafficLightStatus || 0),
            tlDist: Number(nv.trafficLightDist || 0),
            tlCountdown: Number(nv.trafficLightCountdown || 0),
            expires: performance.now() + ttl,
          });
        }
      }
      // AR also runs when the video is full screen and the map is hidden.
      if (_currentMapMode === 0) return;
      if (nav.visionTl) _visionTl = nav.visionTl;
      const bBadge = document.getElementById("mapBridgeBadge");
      const detail = document.getElementById("mapNavDetail");
      const turnCard = document.getElementById("mapTurnCard");
      const turnIcon = document.getElementById("mapTurnIcon");
      const turnDist = document.getElementById("mapTurnDist");
      const turnAct = document.getElementById("mapTurnAct");
      const turnSub = document.getElementById("mapTurnSub");
      const turnLanes = document.getElementById("mapTurnLanes");
      const slEl = document.getElementById("mapSpeedLimit");
      if (bBadge) {
        const laneTag = (_arLaneMatch && _arLaneMatch.matched) ? ` · ${_arLaneMatch.laneLabel}` : (state.gps?.laneLocked ? " · 车道定位" : "");
        bBadge.textContent = (nav.bridgeAlive ? "地图桥: 在线" : "地图桥: 待机") + laneTag;
        bBadge.classList.toggle("ok", !!nav.bridgeAlive);
      }
      // Update Traffic Light capsule (slim auto-scaling pill: HD map + Vision TL)
      (() => {
        const tlPill = document.getElementById("mapTlPill");
        const tlNum = document.getElementById("mapTlNum");
        const mapBody = document.getElementById("mapBody");
        if (!tlPill) return;
        let tlState = 0; // 1=red, 2=green, 3=yellow
        let tlDist = 0;
        let tlCountdown = 0;
        if (valid && Number(nv.trafficLightStatus || 0) > 0) {
          tlState = Number(nv.trafficLightStatus);
          tlDist = Number(nv.trafficLightDist || 0);
          tlCountdown = Number(nv.trafficLightCountdown || 0);
        } else if (_visionTl && _visionTl.fresh && Number(_visionTl.state || 0) > 0) {
          tlState = Number(_visionTl.state);
        }
        tlPill.classList.remove("red", "yellow", "green");
        if (tlState === 1 || tlState === 2 || tlState === 3) {
          tlPill.classList.add(tlState === 1 ? "red" : (tlState === 2 ? "green" : "yellow"));
          tlPill.classList.remove("hidden");
          if (tlNum) {
            tlNum.textContent = tlCountdown > 0 ? `${Math.round(tlCountdown)}` : (tlDist > 0 ? `${Math.round(tlDist)}m` : "");
          }
          const paneW = mapBody ? mapBody.clientWidth : 480;
          const sc = Math.max(0.75, Math.min(1.0, paneW / 440));
          tlPill.style.transform = `translateX(-50%) scale(${sc.toFixed(2)})`;
          if (turnCard && mapBody && !turnCard.classList.contains("hidden")) {
            const tcR = turnCard.getBoundingClientRect();
            const mbR = mapBody.getBoundingClientRect();
            tlPill.style.top = `${Math.max(12, Math.round(tcR.bottom - mbR.top + 8))}px`;
          } else {
            tlPill.style.top = "12px";
          }
        } else {
          tlPill.classList.add("hidden");
        }
      })();

      if (valid) {
        const ours = nv.routeTs != null && nv.routeTs === routeTs;
        const distM = Number(nv.distanceToNextGuidance || 0);
        const spdKph = Number(state.vEgoKph || 0);
        // Dynamic zoom: Highway cruise (>70 km/h & >1km) -> 15, City cruise -> 16, Prep (<=350m) -> 17, Junction (<=150m) -> 18
        const targetZoom = distM > 0 && distM <= 150 ? 18
          : (distM > 0 && distM <= 350 ? 17
            : (spdKph > 70 && (distM === 0 || distM > 1000) ? 15 : 16));
        if (_amapZoom !== targetZoom && Date.now() > _mapManualZoomUntil && !_mapFreePan) {
          _amapZoom = targetZoom;
          drawAmapCanvas();
        }
        const act = TURN[nv.guideAction][0];
        const dNext = distM >= 1000
          ? `${(distM / 1000).toFixed(1)} km`
          : `${Math.round(distM)} m`;
        const destM = Number(nv.distanceToDestination || 0);
        const dDest = `${(destM / 1000).toFixed(1)} km`;
        const lim = nv.speedLimitValid ? ` · 限速 ${Math.round(nv.speedLimitKph)}` : "";
        // Compute live ETA from route durationS & remaining distance
        let remMinTxt = "";
        let etaRightTxt = "";
        if (destM > 0) {
          const remS = (ours && _splitRouteDistM > 0 && _splitRouteDurS > 0)
            ? Math.max(60, Math.round(_splitRouteDurS * Math.min(1.2, destM / _splitRouteDistM)))
            : Math.max(60, Math.round(destM / 9.0));
          const remMin = Math.max(1, Math.round(remS / 60));
          const arr = new Date(Date.now() + remS * 1000);
          const hh = String(arr.getHours()).padStart(2, "0");
          const mm = String(arr.getMinutes()).padStart(2, "0");
          remMinTxt = ` ${remMin}分`;
          etaRightTxt = `${hh}:${mm}到`;
        }
        // Update red-ring speed limit sign (fused: BYD HD map limit or OP vision/map speedLimitKph)
        const slVal = document.getElementById("mapSpeedLimitVal");
        const curLim = (nv.speedLimitValid && Number(nv.speedLimitKph) > 0)
          ? Math.round(Number(nv.speedLimitKph))
          : (Number(state.speedLimitKph || 0) > 0 ? Math.round(Number(state.speedLimitKph)) : 0);
        if (slEl && slVal) {
          if (curLim > 0) {
            slVal.textContent = String(curLim);
            slEl.classList.remove("hidden");
          } else {
            slEl.classList.add("hidden");
          }
        }
        const nextRoad = nv.guideAction === 20 ? "" : String(nv.nextRoad || "").trim();
        const actWithRoad = nextRoad ? `${act} 进${nextRoad}` : act;
        const turnEta = document.getElementById("mapTurnEta");
        const turnLaneTag = document.getElementById("mapTurnLaneTag");
        const tlCntTxt = ours && _splitRouteLights > 0 ? ` · 🚦${_splitRouteLights}` : "";
        if (turnCard) {
          turnCard.classList.remove("hidden");
          turnCard.classList.toggle("near", distM > 0 && distM <= 150);
          if (turnIcon) turnIcon.innerHTML = _turnSvg(nv.guideAction);
          if (turnDist) turnDist.textContent = dNext;
          if (turnAct) turnAct.textContent = actWithRoad;
          if (turnSub) turnSub.textContent = `${dDest}${remMinTxt}${tlCntTxt}`;
          if (turnEta) turnEta.textContent = etaRightTxt;
          if (turnLaneTag) {
            const lmOk = !!(_arLaneMatch && _arLaneMatch.matched);
            turnLaneTag.classList.toggle("hidden", !(lmOk || state.gps?.laneLocked));
            if (lmOk) turnLaneTag.textContent = `${_arLaneMatch.laneLabel} · ${_arLaneMatch.guidance?.actionHint || "高德车道"}`;
          }
          if (turnLanes) {
            if (_arLaneMatch && _arLaneMatch.matched && _arLaneMatch.guidance?.lanes?.length && !(nv.numberOfLanes > 0)) {
              turnLanes.innerHTML = _arLaneMatch.guidance.lanes.map(gl => {
                const isRec = !!gl.recommended;
                const cls = `map-turn-lane${isRec ? " rec" : ""}${gl.isEgo ? " ego" : ""}`;
                const arr = (gl.turnTxt || "").includes("左") ? "↰" : ((gl.turnTxt || "").includes("右") ? "↱" : "↑");
                return `<span class="${cls}" style="${gl.isEgo ? "box-shadow:0 0 0 2px #38bdf8 inset;" : ""}">${arr}</span>`;
              }).join("");
            } else {
              renderLanes(turnLanes, nv);
            }
          }
        }
        if (detail) {
          const etaStr = etaRightTxt ? ` · 约${remMinTxt} · ${etaRightTxt}` : "";
          detail.textContent = `${act} ${dNext} · 剩 ${dDest}${etaStr}${lim}`;
        }
      } else {
        if (_amapZoom !== 16) {
          _amapZoom = 16;
          drawAmapCanvas();
        }
        if (turnCard) turnCard.classList.add("hidden");
        if (slEl) slEl.classList.add("hidden");
        if (detail) {
          detail.textContent = nv
            ? (nav.bridgeAlive ? nv.naviStatusText || "巡航" : "地图桥待机")
            : (nav.bridgeAlive ? "地图桥在线" : "高德底图 · 地图桥待机");
        }
      }
    })
    .catch(() => { if (seq === navSeq) clearGuidance(); });
}

setInterval(() => {
  if (_hasRealGps && performance.now() - lastFixAt > 1500) loseFix();
}, 250);

async function pollState() {
  try {
    const response = await fetch("/api/state", { cache: "no-store" });
    if (response.ok) {
      const state = await response.json();
      if (onroadHud) onroadHud.setState(state);
      updateMapPane(state);
    }
  } catch (_) {
    // the video path reports connectivity problems; keep polling quietly
  }
  setTimeout(pollState, CONFIG.STATE_POLL_MS);
}

async function pollHealth() {
  if (fallbackActive) {
    try {
      const response = await fetch("/api/health", { cache: "no-store" });
      if (response.ok) {
        applyCameraStatus((await response.json()).cameraAge);
      }
    } catch (_) {
      // the state poll reports an unreachable server; keep polling quietly
    }
  }
  setTimeout(pollHealth, CONFIG.HEALTH_POLL_MS);
}

els.retry.addEventListener("click", () => {
  failures = 0;
  stopFallback();
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = 0;
  }
  connect();
});

els.fullscreen.addEventListener("click", () => {
  const target = document.documentElement;
  if (!document.fullscreenElement) {
    (target.requestFullscreen || target.webkitRequestFullscreen || (() => {})).call(target).catch(() => {});
  } else {
    (document.exitFullscreen || document.webkitExitFullscreen || (() => {})).call(document).catch(() => {});
  }
});

// On a phone the toolbar sits on top of the road picture. Hide it while idle
// and bring it back on a tap, then fade it out again so it never blocks the
// view for long. The settings panel and dialogs keep it awake while open.
const compactControls = window.matchMedia(
  "(pointer: coarse), (any-pointer: coarse), (max-width: 560px)"
);
const TOOLBAR_IDLE_MS = 4000;
let toolbarIdleTimer = 0;

function toolbarInUse() {
  return !els.settingsPanel.classList.contains("hidden")
    || Boolean(els.actionDialog && !els.actionDialog.classList.contains("hidden"))
    || Boolean(els.toolbar && els.toolbar.contains(document.activeElement));
}

function scheduleToolbarIdle() {
  if (toolbarIdleTimer) clearTimeout(toolbarIdleTimer);
  toolbarIdleTimer = 0;
  if (!els.toolbar || !compactControls.matches) return;
  toolbarIdleTimer = setTimeout(() => {
    toolbarIdleTimer = 0;
    if (!toolbarInUse()) els.toolbar.classList.add("is-idle");
  }, TOOLBAR_IDLE_MS);
}

function revealToolbar() {
  if (!els.toolbar) return;
  els.toolbar.classList.remove("is-idle");
  scheduleToolbarIdle();
}

function syncToolbarIdle() {
  if (!els.toolbar) return;
  if (compactControls.matches) {
    if (!toolbarInUse()) els.toolbar.classList.add("is-idle");
  } else {
    if (toolbarIdleTimer) clearTimeout(toolbarIdleTimer);
    toolbarIdleTimer = 0;
    els.toolbar.classList.remove("is-idle");
  }
}

if (els.toolbar) {
  document.addEventListener("pointerdown", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (target && els.toolbar.contains(target)) {
      revealToolbar();
      return;
    }
    if (target && target.closest(".settings-panel, .action-dialog")) return;
    revealToolbar();
  }, { passive: true });

  els.toolbar.addEventListener("pointerenter", revealToolbar);
  els.toolbar.addEventListener("focusin", revealToolbar);
  els.toolbar.addEventListener("focusout", scheduleToolbarIdle);
  if (compactControls.addEventListener) {
    compactControls.addEventListener("change", syncToolbarIdle);
  } else if (compactControls.addListener) {
    compactControls.addListener(syncToolbarIdle);
  }
  syncToolbarIdle();
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !peer && !fallbackActive && !_fmp4Abort) {
    failures = 0;
    connect();
  }
});

// ---------------------------------------------------------------------------
// Parameter panel
//
// The backend returns every text-editable Param together with a group id and
// the widget the on-device settings UI uses for it. Actions (camera
// calibration, reset, reboot, …) are separate rows served by /api/actions.
// ---------------------------------------------------------------------------
const panel = {
  loaded: false,
  loading: false,
  groups: [],
  items: [],
  actions: [],
  actionGroups: [],
  collapsed: new Set(),
  openGroups: new Set(["carrot_vision"]),
  query: "",
  filter: "all",
  actionTimer: 0,
  actionLayout: "",
  refreshTimer: 0,
};

function formatValue(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}

function isUnset(item) {
  const value = item.value;
  if (value === null || value === undefined || value === "") return true;
  return typeof value === "object" && value !== null && Object.keys(value).length === 0;
}

// Turn a raw Param key into something readable when the settings UI has no
// translation for it.
function humanizeKey(key) {
  return String(key)
    .replace(/_/g, " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .trim();
}

function paramLabel(item) {
  return item.label ? t(item.label) : humanizeKey(item.key);
}

function paramDescription(item) {
  if (!Array.isArray(item.description) || !item.description.length) return "";
  const text = item.description.map((fragment) => t(fragment)).join("");
  return text
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<\/(?:b|i|u|h4|p|div)>/gi, "")
    .replace(/<(?:b|i|u|h4|p|div)(?:\s[^>]*)?>/gi, "")
    .replace(/<[^>]*>/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
}

const PARAM_TYPE_LABELS = {
  bool: "Bool",
  int: "Int",
  float: "Float",
  string: "String",
  json: "JSON",
  time: "Time",
  action: "Action",
};

function isMetric() {
  const item = panel.items.find((candidate) => candidate.key === "IsMetric");
  return !!(item && item.value);
}

function unitLabel() {
  return isMetric() ? "km/h" : "mph";
}

function setPanelStatus(text, tone) {
  els.settingsStatus.textContent = text;
  els.settingsStatus.className = "settings-status" + (tone ? " " + tone : "");
}

function rowFor(key) {
  return els.settingsList.querySelector('.param-row[data-key="' + CSS.escape(key) + '"]');
}

function setFeedback(row, tone, text) {
  if (!row) return;
  const feedback = row.querySelector(".param-feedback");
  if (!feedback) return;
  feedback.textContent = text;
  feedback.className = "param-feedback" + (tone ? " " + tone : "");
  clearTimeout(feedback._timer);
  if (tone === "ok") {
    feedback._timer = setTimeout(() => {
      feedback.textContent = "";
      feedback.className = "param-feedback";
    }, 1500);
  }
}

// -- on-device option control (min/max/step/value_map/float scaling) --------
function optionStep(item) {
  return item.step_metric && isMetric() ? item.step_metric : (item.step || 1);
}

function optionUIValue(item) {
  if (item.map) {
    for (const key of Object.keys(item.map)) {
      if (Number(item.map[key]) === Number(item.value)) return Number(key);
    }
    return Number(item.min || 0);
  }
  if (item.scale) return Math.round(Number(item.value) * item.scale);
  return Math.round(Number(item.value));
}

function clamp(value, minimum, maximum) {
  return Math.min(maximum, Math.max(minimum, value));
}

function optionRawValue(item, uiValue) {
  if (item.map) return Number(item.map[uiValue]);
  if (item.scale) return uiValue / item.scale;
  return uiValue;
}

function formatDuration(seconds) {
  return seconds < 60 ? seconds + " s" : Math.floor(seconds / 60) + " m";
}

function optionLabel(item) {
  const ui = optionUIValue(item);
  switch (item.format) {
    case "brightness":
      return ui === 0 ? t("Auto (Default)") : ui === 1 ? t("Auto (Dark)") : ui === 2 ? t("Screen Off") : ((ui - 2) * 5) + " %";
    case "seconds": {
      const seconds = item.map ? Number(item.map[ui]) : ui;
      return formatDuration(seconds);
    }
    case "seconds_default":
      return ui === 0 ? t("Default") : formatDuration(ui);
    case "minutes_short":
      return Math.floor(ui / 60) + " m";
    case "offroad_time": {
      // value_map is index -> minutes; match device label ("Always On", "5m", "30h (Default)").
      const minutes = item.map ? Number(item.map[ui]) : ui;
      let label = minutes === 0 ? t("Always On") : minutes < 60 ? minutes + t("m") : Math.floor(minutes / 60) + t("h");
      if (minutes === 1800) label += " " + t("(Default)");
      return label;
    }
    case "lane_turn": {
      const mph = ui / 100;
      return isMetric() ? Math.round(mph * 1.609344) + " km/h" : Math.round(mph) + " mph";
    }
    case "seconds_2":
      return (ui / 100).toFixed(2) + "s";
    case "seconds_short":
      return ui + " s";
    case "camera_offset":
      return (ui / 100).toFixed(2) + " m";
    case "torque_accel":
      return (ui / 100) + " m/s^2";
    case "torque_friction":
      return String(ui / 100);
    case "speed_unit":
      return ui + " " + unitLabel();
    case "speed_kph":
      return isMetric() ? ui + " km/h" : Math.round(ui / 1.609344) + " mph";
    case "speed_offset": {
      const type = Number((panel.items.find((candidate) => candidate.key === "SpeedLimitOffsetType") || {}).value || 0);
      if (type === 2) return ui + "%";
      if (type === 1) return ui + " " + unitLabel();
      return String(ui);
    }
    case "auto_lane_change":
      return ui === -1 ? t("Off") : ui === 0 ? t("Nudge") : ui === 1 ? t("Nudgeless")
        : ui === 2 ? "0.5 s" : ui === 3 ? "1 s" : ui === 4 ? "2 s" : "3 s";
    default:
      return item.map ? String(item.map[ui]) : String(ui);
  }
}

async function stepOption(item, direction) {
  if (item._saving) return;
  const current = optionUIValue(item);
  const next = clamp(current + direction * optionStep(item), item.min, item.max);
  if (next === current) return;
  item._saving = true;
  try {
    await saveRow(item, optionRawValue(item, next));
  } finally {
    item._saving = false;
  }
}

// -- widget rendering -------------------------------------------------------
function applyItem(row, item) {
  if (!row) return;
  const dot = row.querySelector(".param-modified");
  if (dot) dot.className = "param-modified" + (item.modified ? " on" : "");
  const control = row.querySelector(".param-control");
  if (control && typeof control._refresh === "function") {
    control._refresh();
    return;
  }
  const input = row.querySelector(".param-input, .switch input");
  if (!input) return;
  if (input.type === "checkbox") {
    input.checked = switchIsOn(item);
    input.disabled = item.enabled === false;
  } else {
    input.value = formatValue(item.value);
    input.disabled = item.enabled === false;
  }
}

function updateItem(data) {
  if (!data || !data.key) return;
  const item = panel.items.find((candidate) => candidate.key === data.key);
  if (item) Object.assign(item, data);
}

async function postParam(payload) {
  const response = await fetch("/api/params", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    cache: "no-store",
  });
  let data = {};
  try {
    data = await response.json();
  } catch (_) {
    // non-JSON error body
  }
  if (!response.ok) throw new Error(data.error || t("request failed ({status})", { status: response.status }));
  if (payload && payload.key === "OPPathBand") {
    const v = String(data.value ?? payload.value ?? "0");
    localStorage.setItem("spOpPathBand", v);
    if (onroadHud && typeof onroadHud.setOpPathBand === "function") onroadHud.setOpPathBand(v);
  } else if (payload && payload.key === "ARArrowOverlay") {
    const on = Boolean(data.value ?? payload.value);
    localStorage.setItem("spArArrowOverlay", on ? "1" : "0");
    if (onroadHud && typeof onroadHud.setArArrowOverlay === "function") onroadHud.setArArrowOverlay(on);
  } else if (payload && payload.key === "OPBandOpacity") {
    const pct = Number(data.value ?? payload.value ?? 68);
    localStorage.setItem("spOpBandOpacity", String(pct));
    if (onroadHud && typeof onroadHud.setOpBandOpacity === "function") onroadHud.setOpBandOpacity(pct);
  } else if (payload && payload.key === "ARArrowOpacity") {
    const pct = Number(data.value ?? payload.value ?? 95);
    localStorage.setItem("spArArrowOpacity", String(pct));
    if (onroadHud && typeof onroadHud.setArArrowOpacity === "function") onroadHud.setArArrowOpacity(pct);
  }
  return data;
}

function scheduleCatalogRefresh() {
  clearTimeout(panel.refreshTimer);
  panel.refreshTimer = setTimeout(() => loadParams(true), 350);
}

async function saveRow(item, value) {
  const row = rowFor(item.key);
  setFeedback(row, "saving", t("saving…"));
  try {
    const data = await postParam({ key: item.key, value });
    updateItem(data);
    applyItem(row, item);
    setFeedback(row, "ok", t("saved"));
    scheduleCatalogRefresh();
  } catch (error) {
    applyItem(row, item);
    setFeedback(row, "error", error.message || t("save failed"));
  }
}

async function resetRow(item) {
  const row = rowFor(item.key);
  setFeedback(row, "saving", t("resetting…"));
  try {
    const data = await postParam({ key: item.key, reset: true });
    updateItem(data);
    applyItem(row, item);
    setFeedback(row, "ok", t("default"));
    scheduleCatalogRefresh();
  } catch (error) {
    applyItem(row, item);
    setFeedback(row, "error", error.message || t("reset failed"));
  }
}

// Some INT Params are presented as toggles on-device (1 = on, 2 = off).
function switchIsOn(item) {
  if (item.switch_on !== undefined) return Number(item.value) === Number(item.switch_on);
  return !!Number(item.value);
}

function switchPayload(item, checked) {
  if (item.switch_on !== undefined) return checked ? item.switch_on : item.switch_off;
  return checked;
}

function createSwitch(item) {
  const toggle = document.createElement("label");
  toggle.className = "switch";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = switchIsOn(item);
  const slider = document.createElement("span");
  slider.className = "slider";
  toggle.append(input, slider);
  input.addEventListener("change", () => saveRow(item, switchPayload(item, input.checked)));
  return { node: toggle, refresh: () => {
    input.checked = switchIsOn(item);
    input.disabled = item.enabled === false;
  } };
}

function createOption(item) {
  const box = document.createElement("div");
  box.className = "param-option";
  const minus = document.createElement("button");
  minus.type = "button";
  minus.className = "param-step";
  minus.textContent = "−";
  minus.setAttribute("aria-label", t("Decrease"));
  const value = document.createElement("span");
  value.className = "param-option-value";
  const plus = document.createElement("button");
  plus.type = "button";
  plus.className = "param-step";
  plus.textContent = "+";
  plus.setAttribute("aria-label", t("Increase"));

  const refresh = () => {
    const current = optionUIValue(item);
    value.textContent = optionLabel(item);
    box.classList.toggle("disabled", item.enabled === false);
    minus.disabled = item.enabled === false || current <= item.min;
    plus.disabled = item.enabled === false || current >= item.max;
  };
  minus.addEventListener("click", () => stepOption(item, -1));
  plus.addEventListener("click", () => stepOption(item, 1));
  box.append(minus, value, plus);
  refresh();
  return { node: box, refresh };
}

function createChoice(item) {
  const box = document.createElement("div");
  box.className = "param-choice";
  const buttons = [];
  (item.options || []).forEach((option, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "param-choice-button";
    button.textContent = t(option);
    button.addEventListener("click", () => saveRow(item, index));
    buttons.push(button);
    box.append(button);
  });
  const refresh = () => {
    const selected = Number(item.value);
    const disabledOptions = item.disabled_options || [];
    buttons.forEach((button, index) => {
      button.classList.toggle("selected", index === selected);
      button.disabled = item.enabled === false || disabledOptions.includes(index);
    });
    box.classList.toggle("disabled", item.enabled === false);
  };
  refresh();
  return { node: box, refresh };
}

function createSelect(item) {
  const options = item.options || [];
  // Custom compact popup picker (avoids huge OS native <select> dialog font on mobile)
  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "sp-picker-trigger";
  trigger.disabled = item.enabled === false;

  const textSpan = document.createElement("span");
  textSpan.className = "sp-picker-trigger-text";
  const arrowSpan = document.createElement("span");
  arrowSpan.textContent = "▾";
  trigger.append(textSpan, arrowSpan);

  function labelFor(val) {
    const found = options.find((o) => String(o.value) === String(val));
    return found ? t(found.label || found.value) : String(val || "未选择");
  }
  textSpan.textContent = labelFor(item.value ?? "");

  trigger.addEventListener("click", () => {
    if (trigger.disabled) return;
    const backdrop = document.createElement("div");
    backdrop.className = "sp-picker-backdrop";

    const sheet = document.createElement("div");
    sheet.className = "sp-picker-sheet";

    const header = document.createElement("div");
    header.className = "sp-picker-header";
    const hTitle = document.createElement("strong");
    hTitle.textContent = item.label ? t(item.label) : item.key;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "sp-picker-close";
    closeBtn.textContent = "✕";
    const close = () => backdrop.remove();
    closeBtn.addEventListener("click", close);
    backdrop.addEventListener("click", (e) => { if (e.target === backdrop) close(); });
    header.append(hTitle, closeBtn);

    const list = document.createElement("div");
    list.className = "sp-picker-list";

    let searchWrap = null;
    const countSpan = document.createElement("span");
    countSpan.className = "sp-picker-count";

    function renderOptions(query) {
      list.textContent = "";
      const kw = (query || "").trim().toLowerCase();
      let currentGroup = "";
      let shown = 0;
      for (const option of options) {
        const lbl = t(option.label || option.value);
        const grp = option.group || "";
        const valStr = String(option.value);
        if (kw) {
          const hay = `${lbl} ${valStr} ${grp}`.toLowerCase();
          if (!hay.includes(kw)) continue;
        }
        if (grp && grp !== currentGroup) {
          currentGroup = grp;
          const gEl = document.createElement("div");
          gEl.className = "sp-picker-group";
          gEl.textContent = t(grp);
          list.append(gEl);
        }
        const optBtn = document.createElement("button");
        optBtn.type = "button";
        optBtn.className = "sp-picker-opt" + (valStr === String(item.value ?? "") ? " selected" : "");
        optBtn.textContent = lbl;
        optBtn.addEventListener("click", () => {
          item.value = valStr;
          textSpan.textContent = labelFor(valStr);
          close();
          saveRow(item, valStr);
        });
        list.append(optBtn);
        shown += 1;
      }
      if (shown === 0) {
        const empty = document.createElement("div");
        empty.className = "sp-picker-group";
        empty.textContent = "没有匹配的选项";
        list.append(empty);
      }
      countSpan.textContent = `${shown}/${options.length}`;
    }

    if (options.length > 6) {
      searchWrap = document.createElement("div");
      searchWrap.className = "sp-picker-search-wrap";
      const sInput = document.createElement("input");
      sInput.type = "search";
      sInput.className = "sp-picker-search";
      sInput.placeholder = "输入字母或名称快速筛选...";
      sInput.autocomplete = "off";
      sInput.spellcheck = false;
      sInput.addEventListener("input", () => renderOptions(sInput.value));
      searchWrap.append(sInput, countSpan);
    }

    renderOptions("");

    sheet.append(header);
    if (searchWrap) sheet.append(searchWrap);
    sheet.append(list);
    backdrop.append(sheet);
    document.body.append(backdrop);
  });

  return { node: trigger, refresh: () => {
    textSpan.textContent = labelFor(item.value ?? "");
    trigger.disabled = item.enabled === false;
  } };
}

function createInfo(item) {
  const node = document.createElement("div");
  node.className = "param-info";
  const render = () => {
    node.textContent = "";
    if (isUnset(item)) {
      node.classList.add("empty");
      node.textContent = t("Not set");
      return;
    }
    node.classList.remove("empty");
    const value = item.value;
    if (item.key === "CarList" && value && typeof value === "object") {
      const names = Object.keys(value).sort();
      const count = document.createElement("div");
      count.className = "param-info-count";
      count.textContent = t("Supported vehicles: {count}", { count: names.length });
      const list = document.createElement("div");
      list.className = "param-info-list";
      for (const name of names) {
        const line = document.createElement("div");
        line.textContent = name;
        list.append(line);
      }
      node.append(count, list);
      return;
    }
    if (value && typeof value === "object") {
      if (typeof value.text === "string") {
        node.textContent = value.text;
        return;
      }
      // Pretty summary for LastOffroadStatusPacket instead of 150-line JSON wall
      if (value.pandaStates || value.deviceState || value.location) {
        const ps = Array.isArray(value.pandaStates) && value.pandaStates[0] ? value.pandaStates[0] : {};
        const ds = (value.deviceState && value.deviceState.deviceState) || value.deviceState || {};
        const loc = value.location || {};
        const parts = [];
        if (ps.pandaType) parts.push(`Panda: ${ps.pandaType} (${((ps.voltage || 0) / 1000).toFixed(1)}V)`);
        if (loc.satelliteCount != null) parts.push(`GPS: ${loc.satelliteCount}颗`);
        if (ds.freeSpacePercent != null) parts.push(`剩余空间 ${Math.round(ds.freeSpacePercent)}%`);
        if (ds.memoryUsagePercent != null) parts.push(`内存 ${Math.round(ds.memoryUsagePercent)}%`);
        node.textContent = parts.length ? parts.join(" · ") : "状态正常";
        return;
      }
      // Pretty summary for TripStats / DrivingStats
      if (value.all && typeof value.all === "object") {
        const a = value.all;
        const km = ((Number(a.distance_m) || 0) / 1000).toFixed(1);
        const mins = Math.round(Number(a.minutes) || 0);
        node.textContent = `累计 ${a.routes || 0} 次 · ${km} km · ${mins} 分钟`;
        return;
      }
    }
    const pre = document.createElement("pre");
    pre.textContent = formatValue(value);
    node.append(pre);
  };
  render();
  return { node, refresh: render };
}

function createInput(item) {
  if (item.key === "UptimeOffroad" || item.key === "UptimeOnroad") {
    const secs = Number(item.value);
    if (Number.isFinite(secs) && secs >= 0) {
      const totalMins = Math.round(secs / 60);
      const hrs = Math.floor(totalMins / 60);
      const mins = totalMins % 60;
      const box = document.createElement("div");
      box.className = "param-info";
      box.textContent = hrs > 0 ? `${hrs} 小时 ${mins} 分钟` : `${totalMins} 分钟`;
      return { node: box, refresh: () => {} };
    }
  }
  if (item.key === "LagdValueCache" && item.value !== null && item.value !== undefined && item.value !== "") {
    const n = Number(item.value);
    if (Number.isFinite(n)) {
      const box = document.createElement("div");
      box.className = "param-info";
      box.textContent = `${n.toFixed(3)} s`;
      return { node: box, refresh: () => {
        const cur = Number(item.value);
        box.textContent = Number.isFinite(cur) ? `${cur.toFixed(3)} s` : t("Not set");
      } };
    }
  }
  const isTripJson = typeof item.value === "string" && item.value.trim().startsWith('{"all":');
  if (isTripJson) {
    try {
      const parsed = JSON.parse(item.value);
      if (parsed && parsed.all) {
        const km = ((Number(parsed.all.distance_m) || 0) / 1000).toFixed(1);
        const mins = Math.round(Number(parsed.all.minutes) || 0);
        const box = document.createElement("div");
        box.className = "param-info";
        box.textContent = `累计 ${parsed.all.routes || 0} 次 · ${km} km · ${mins} 分钟`;
        return { node: box, refresh: () => {} };
      }
    } catch (_) {}
  }
  const isJson = item.widget === "json";
  const input = document.createElement(isJson ? "textarea" : "input");
  input.className = "param-input" + (isJson ? " json" : "");
  input.value = formatValue(item.value);
  input.spellcheck = false;
  input.disabled = item.enabled === false;
  if (isUnset(item)) input.placeholder = t("Not set");
  if (isJson) {
    input.rows = 2;
  } else {
    input.type = item.widget === "number" ? (item.type === "float" ? "number" : "number") : "text";
    if (item.type === "float") input.step = "any";
    input.autocomplete = "off";
  }
  input.addEventListener("change", () => {
    if (isJson && input.value.trim() === "") {
      resetRow(item);
      return;
    }
    saveRow(item, input.value);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !isJson) {
      event.preventDefault();
      input.blur();
    }
  });
  return { node: input, refresh: () => {
    input.value = formatValue(item.value);
    input.disabled = item.enabled === false;
  } };
}

function createControl(item) {
  const control = document.createElement("div");
  control.className = "param-control";

  let widget;
  if (item.widget === "switch") widget = createSwitch(item);
  else if (item.widget === "option") widget = createOption(item);
  else if (item.widget === "choice") widget = createChoice(item);
  else if (item.widget === "select") widget = createSelect(item);
  else if (item.widget === "info") widget = createInfo(item);
  else widget = createInput(item);
  control.append(widget.node);
  control._refresh = widget.refresh;

  if (item.widget !== "select" && item.widget !== "info") {
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "param-reset";
    reset.title = t("Reset to default");
    reset.textContent = "↺";
    reset.addEventListener("click", () => resetRow(item));
    control.append(reset);
  }

  return control;
}

function createRow(item) {
  const row = document.createElement("div");
  row.className = "param-row"
    + (item.type === "bool" || item.widget === "switch" ? " bool-row" : "")
    + (item.widget === "json" ? " json-row" : "")
    + (item.widget === "choice" || item.key === "CarList" ? " wide-row" : "");
  row.dataset.key = item.key;
  if (item.visible === false) row.classList.add("param-hidden");
  if (item.enabled === false) row.classList.add("param-disabled");

  const head = document.createElement("div");
  head.className = "param-head";

  const title = document.createElement("span");
  title.className = "param-label" + (item.label ? "" : " raw");
  title.textContent = paramLabel(item);
  title.title = item.key;

  const badge = document.createElement("span");
  badge.className = "param-badge " + item.type;
  badge.textContent = t(PARAM_TYPE_LABELS[item.type] || item.type);

  const modified = document.createElement("span");
  modified.className = "param-modified" + (item.modified ? " on" : "");
  modified.title = item.modified ? t("Modified") : t("Default");

  const unset = document.createElement("span");
  unset.className = "param-unset" + (isUnset(item) ? "" : " hidden");
  unset.textContent = t("Not set");

  const feedback = document.createElement("div");
  feedback.className = "param-feedback";

  const description = document.createElement("div");
  description.className = "param-description";
  const descriptionText = paramDescription(item);
  description.textContent = descriptionText;
  description.classList.toggle("hidden", !descriptionText);

  head.append(title, unset, badge, modified);
  row.append(head, description, createControl(item), feedback);
  return row;
}

function actionDescription(action) {
  return (action.description || []).map((fragment) => t(fragment)).join("").trim();
}

function createActionRow(action) {
  const row = document.createElement("div");
  row.className = "param-row action-row";
  row.dataset.action = action.id;

  const head = document.createElement("div");
  head.className = "param-head";

  const title = document.createElement("span");
  title.className = "param-label";
  title.textContent = t(action.title);

  const badge = document.createElement("span");
  badge.className = "param-badge action";
  badge.textContent = t("Action");

  const button = document.createElement("button");
  button.type = "button";
  button.className = "action-button";
  button.textContent = t(action.button);
  button.addEventListener("click", () => runAction(action));

  const status = document.createElement("div");
  status.className = "action-status";
  status.textContent = action.status || "";

  const extra = document.createElement("div");
  extra.className = "action-extra";

  const description = document.createElement("div");
  description.className = "param-description";
  const descriptionText = actionDescription(action);
  description.textContent = descriptionText;
  description.classList.toggle("hidden", !descriptionText);

  head.append(title, badge);
  row.append(head, description, button, status, extra);
  applyActionRow(row, action);
  return row;
}

function pendingKey(action) {
  const pending = action.pending;
  return pending ? pending.camera + ":" + pending.fl + ":" + pending.current : "";
}

function applyActionRow(row, action) {
  const button = row.querySelector(".action-button");
  if (button) {
    button.textContent = t(action.button);
    button.classList.toggle("running", !!action.running);
    button.disabled = action.id === "calib_fcam_run" && !!action.running;
  }
  const status = row.querySelector(".action-status");
  if (status) {
    status.textContent = action.status || "";
    status.classList.toggle("active", !!action.status);
  }
  const extra = row.querySelector(".action-extra");
  if (!extra) return;
  const key = pendingKey(action);
  if (extra.dataset.pendingKey === key) return;
  extra.dataset.pendingKey = key;
  extra.textContent = "";
  const pending = action.pending;
  if (!pending) return;

  const message = document.createElement("div");
  message.className = "action-pending-text";
  message.textContent = t("Update camera intrinsics? Extrinsic calibration will be reset.") +
    " " + t("{camera}: fl={fl} (current: {current})", {
      camera: pending.camera === "ecam" ? "ECAM" : "FCAM",
      fl: pending.fl,
      current: pending.current,
    });

  const update = document.createElement("button");
  update.type = "button";
  update.className = "action-button small";
  update.textContent = t("Update");
  update.addEventListener("click", () => postCalibrationDecision("calib_apply", pending.camera, row));

  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "action-button small ghost";
  cancel.textContent = t("Cancel");
  cancel.addEventListener("click", () => postCalibrationDecision("calib_dismiss", pending.camera, row));

  const actions = document.createElement("div");
  actions.className = "action-pending-buttons";
  actions.append(update, cancel);
  extra.append(message, actions);
}

async function postCalibrationDecision(id, camera, row) {
  try {
    await postAction(id, { camera });
  } catch (error) {
    const status = row.querySelector(".action-status");
    if (status) {
      status.textContent = error.message || t("request failed");
      status.classList.add("error");
    }
  }
}

function applyActionState() {
  for (const action of panel.actions) {
    const row = els.settingsList.querySelector('.action-row[data-action="' + CSS.escape(action.id) + '"]');
    if (row) applyActionRow(row, action);
  }
}

async function postAction(id, payload) {
  const response = await fetch("/api/action", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, payload: payload || {} }),
    cache: "no-store",
  });
  let data = {};
  try {
    data = await response.json();
  } catch (_) {
    // non-JSON error body
  }
  if (!response.ok) throw new Error(data.error || t("request failed ({status})", { status: response.status }));
  if (Array.isArray(data.actions)) {
    panel.actions = data.actions;
    panel.actionGroups = Array.isArray(data.action_groups) ? data.action_groups : panel.actionGroups;
    applyActionState();
  }
  return data;
}

async function runAction(action) {
  if (action.id === "reset_settings") {
    if (!window.confirm(t(action.confirm || "Reset all settings?"))) return;
    if (!window.confirm(t("The reset cannot be undone. You have been warned."))) return;
  } else if (action.confirm && !window.confirm(t(action.confirm))) {
    return;
  }

  const payload = action.id === "reset_settings" ? { confirm: "RESET" } : {};
  const row = els.settingsList.querySelector('.action-row[data-action="' + CSS.escape(action.id) + '"]');
  try {
    const data = await postAction(action.id, payload);
    if (data && data.dialog) showActionDialog(data.dialog.title, data.dialog.text);
  } catch (error) {
    if (row) {
      const status = row.querySelector(".action-status");
      if (status) {
        status.textContent = error.message || t("request failed");
        status.classList.add("error");
      }
    }
  }
}

function showActionDialog(title, text) {
  if (!els.actionDialog) return;
  els.actionDialog.dataset.titleKey = title || "";
  els.actionDialogTitle.textContent = t(title || "");
  els.actionDialogText.textContent = text || "";
  els.actionDialog.classList.remove("hidden");
}

function hideActionDialog() {
  if (els.actionDialog) els.actionDialog.classList.add("hidden");
}

if (els.actionDialogClose) els.actionDialogClose.addEventListener("click", hideActionDialog);
if (els.actionDialog) {
  els.actionDialog.addEventListener("click", (event) => {
    if (event.target === els.actionDialog) hideActionDialog();
  });
}

function matchesFilter(item) {
  if (item.visible === false) return false;
  if (panel.filter === "modified") {
    if (!item.modified) return false;
  } else if (panel.filter !== "all" && item.type !== panel.filter) {
    return false;
  }
  const query = panel.query.trim().toLowerCase();
  if (!query) return true;
  const haystack = [item.key, item.label ? t(item.label) : "", paramDescription(item)].join(" ").toLowerCase();
  return haystack.includes(query);
}

function actionMatches(action) {
  if (panel.filter !== "all") return false;
  const query = panel.query.trim().toLowerCase();
  if (!query) return true;
  return [t(action.title), actionDescription(action)].join(" ").toLowerCase().includes(query);
}

// =========================================================================
// Official Sunnypilot style Left Sidebar + 8-Tab Level-1 / Level-2 Settings
// =========================================================================
const SP_MENU_TREE = [
  {
    id: "display", icon: "🖥", label: "显示与界面", showQuick: true,
    subtabs: [
      { id: "ui", label: "界面与提示", groups: ["device"], actionGroups: [], pinKeys: ["OpenpilotEnabledToggle", "OffroadMode"], extraKeys: ["DevUIInfo", "LeadDepartAlert", "RocketFuel", "StandstillTimer", "CarrotVisionEnabled"], excludeKeys: ["LanguageSetting", "DisableDriverCameraIR", "OnroadScreenOffBrightnessMigrated", "OnroadScreenOffTimer", "OnroadScreenOffTimerMigrated", "AlwaysOnDMLock"] },
      { id: "stream", label: "直播与串流", groups: ["carrot_vision"], excludeKeys: ["CarrotVisionEnabled", "IsLiveStreaming", "LivestreamEncoderBitrate", "LivestreamRequestKeyframe"] },
    ],
  },
  {
    id: "driving", icon: "🚗", label: "驾驶辅助",
    subtabs: [
      { id: "mads", label: "MADS", groups: ["mads"], pinKeys: ["MadsSteeringMode"], excludeKeys: ["MadsAutoEngageLateral"] },
      { id: "lane_change", label: "变道与转向灯", groups: ["lane_change"] },
      { id: "lateral", label: "横向与扭矩", groups: ["lateral"], extraKeys: ["MadsAutoEngageLateral"] },
      { id: "longitudinal", label: "纵向与 ACC", groups: ["longitudinal"], pinKeys: ["LongitudinalPersonality", "HyundaiLongitudinalTuning"], excludeKeys: ["AccelPersonality", "AccelPersonalityEnabled", "GreenLightAlert", "LeadDepartAlert", "RocketFuel", "StandstillTimer"] },
      {
        id: "vision_sl",
        label: "限速与红绿灯",
        groups: ["vision"],
        extraKeys: ["GreenLightAlert"],
        excludeKeys: [
          "MapAdvisorySpeedLimit", "MapSpeedLimit", "NextMapSpeedLimit",
          "VisionSpeedLimit", "VisionSpeedLimitConfidence", "VisionSpeedLimitEndOfLimit",
          "VisionSpeedLimitSignKind", "VisionSpeedLimitStatus", "VisionSpeedLimitStream",
          "VisionSpeedLimitSupportCount", "VisionSpeedLimitSupportSpeed",
          "VisionTrafficLightConfidence", "VisionTrafficLightCount", "VisionTrafficLightSource",
          "VisionTrafficLightState", "VisionTrafficLightTimestamp",
          "VASMLastUpdateMonoTime", "VASMLeftActive", "VASMLeftConfidence",
          "VASMRightActive", "VASMRightConfidence", "VASMTimestampEof",
        ],
      },
    ],
  },
  {
    id: "models", icon: "🧠", label: "模型与视觉",
    subtabs: [
      { id: "models", label: "驾驶模型", groups: ["models"], excludeKeys: ["ModelSelection"] },
    ],
  },
  {
    id: "navigation", icon: "🗺", label: "地图与导航", showGaodeLink: true,
    subtabs: [
      {
        id: "nav",
        label: "导航与 BYD 地图桥",
        groups: ["navigation"],
        pinKeys: [
          "BydNoaModelNavInput",
          "OPPathBand",
          "OPBandOpacity",
          "ARArrowOverlay",
          "ARArrowOpacity",
          "BydHdMapEnable",
          "BydNoaBasePrepDist",
          "BydNoaLaneGuidance",
          "BydNoaLanePrep",
          "BydNoaLaneProofPrompt",
          "BydNoaLaneScalePerLane",
          "BydHdMapDebugLog",
          "MapDisplayMode",
        ],
        excludeKeys: [
          "OsmDbUpdatesCheck", "OSMDownloadBounds", "OsmDownloadedDate",
          "OSMDownloadLocations", "OSMDownloadProgress", "OsmLocal",
          "OsmLocationName", "OsmLocationTitle", "OsmLocationUrl",
          "OsmStateName", "OsmStateTitle", "OsmWayTest",
          "MapdVersion", "Mapd_ClearCache",
          "BydNavDestRequest", "BydNavDestStatus", "BydNavPreferences", "NavDestination", "MapTargetVelocities",
          "NavigationEnabled", "RoadName", "RoadNameToggle",
        ],
      },
    ],
  },
  {
    id: "vehicle", icon: "🔧", label: "车型与硬件",
    subtabs: [
      { id: "vehicle", label: "车型选择", groups: ["vehicle"] },
      { id: "hardware", label: "相机与标定", groups: ["hardware"], excludeKeys: ["CarBatteryCapacity", "WideCalibActive", "WideCalibResult", "FcamCalibResult"] },
    ],
  },
  {
    id: "network", icon: "📡", label: "网络与录像",
    subtabs: [
      { id: "recording", label: "录像与上传", groups: ["recording"], extraKeys: ["EnableSunnylinkUploader"] },
    ],
  },
  {
    id: "system", icon: "⚙", label: "设备与系统",
    subtabs: [
      {
        id: "power",
        label: "电源与模式",
        groups: ["updates"],
        actionGroups: ["device"],
        pinKeys: [
          "BackupManager_RestoreVersion", "SunnylinkEnabled", "BackupManager_CreateBackup",
          "DoQuit", "ForcePowerDown", "DisablePowerDown", "MaxTimeOffroad",
          "PandaFlashEnabled", "PrimeType", "QuickBootToggle",
        ],
        extraKeys: ["SunnylinkEnabled"],
        excludeKeys: [
          "DoReboot", "DoShutdown", "DoUninstall", "DoExit",
          "DisableUpdates", "SnoozeUpdate", "UpdateAvailable", "UpdateFailedCount",
          "LastUpdateException", "LastUpdateRouteCount", "LastUpdateTime", "LastUpdateUptimeOnroad",
          "Offroad_OSMUpdateRequired", "Offroad_UpdateFailed",
          "UpdaterAvailableBranches", "UpdaterCurrentDescription", "UpdaterFetchAvailable",
          "UpdaterLastFetchTime", "UpdaterNewDescription", "UpdaterState",
          "UpdaterTargetBranch", "UpdaterTargetRemote",
        ],
      },
      { id: "version", label: "版本与引导", groups: ["system"], excludeKeys: ["DoReboot", "DoShutdown", "DoUninstall", "DoExit"] },
    ],
  },
  {
    id: "developer", icon: "🛠", label: "开发者与诊断",
    subtabs: [
      { id: "developer", label: "开发者", groups: ["developer"], extraKeys: ["SshEnabled", "AdbEnabled", "GithubUsername", "GithubSshKeys", "SunnylinkDongleId"], excludeKeys: ["DevUIInfo"] },
      {
        id: "runtime",
        label: "运行状态",
        groups: ["runtime"],
        excludeKeys: [
          "DriverLockoutCount", "DriverTooDistracted", "FirmwareQueryDone", "IsEngaged", "IsRhdDetected",
          "LastAgnosPowerMonitorShutdown", "LastAthenaPingTime", "LastGPSPositionFused",
          "LastManagerExitReason", "LastOffroadStatusPacket", "Notifications", "OnroadCycleRequested",
        ],
      },
      { id: "other", label: "其他", groups: ["other"] },
    ],
  },
];

let spActiveTab = SP_MENU_TREE[0].id;
let spActiveSub = SP_MENU_TREE[0].subtabs[0].id;
let spMenuMode = (() => { try { return localStorage.getItem("sp_menu_mode") === "raw" ? "raw" : "simple"; } catch (_) { return "simple"; } })();
let spRawGroup = "__all__";
let _sbHideTimer = 0;
let _sbBridgeAlive = false;

const sbEls = {
  sidebar: document.getElementById("opSidebar"),
  driveMode: document.getElementById("sbDriveMode"),
  tempDot: document.getElementById("sbTempDot"),
  tempVal: document.getElementById("sbTempVal"),
  gpsDot: document.getElementById("sbGpsDot"),
  gpsVal: document.getElementById("sbGpsVal"),
  bridgeDot: document.getElementById("sbBridgeDot"),
  bridgeVal: document.getElementById("sbBridgeVal"),
  mapModeBtn: document.getElementById("sbMapModeBtn"),
  menuModeBtn: document.getElementById("sbMenuModeBtn"),
  panelMenuModeBtn: document.getElementById("settingsMenuModeBtn"),
  navList: document.getElementById("settingsNavList"),
  subtabs: document.getElementById("settingsSubtabs"),
  tabTitle: document.getElementById("settingsTabTitle"),
  quickBar: document.getElementById("settingsQuickBar"),
  gaodeBtn: document.getElementById("settingsGaodeBtn"),
};

function openSidebar() {
  if (!sbEls.sidebar) return;
  sbEls.sidebar.classList.add("open");
  sbEls.sidebar.setAttribute("aria-hidden", "false");
  clearTimeout(_sbHideTimer);
  _sbHideTimer = setTimeout(closeSidebar, 6500);
}

function closeSidebar() {
  if (!sbEls.sidebar) return;
  sbEls.sidebar.classList.remove("open");
  sbEls.sidebar.setAttribute("aria-hidden", "true");
  clearTimeout(_sbHideTimer);
}

function toggleSidebar() {
  if (!sbEls.sidebar) return;
  if (sbEls.sidebar.classList.contains("open")) closeSidebar();
  else openSidebar();
}

// Tap anywhere on the driving stage (video / HUD canvas) to slide out/hide Sidebar
if (els.stage) {
  els.stage.addEventListener("click", (event) => {
    if (!els.settingsPanel.classList.contains("hidden")) return;
    if (event.target.closest("#opSidebar, .toolbar, #overlay, #actionDialog")) return;
    toggleSidebar();
  });
}

if (sbEls.sidebar) {
  sbEls.sidebar.addEventListener("pointermove", () => {
    if (sbEls.sidebar.classList.contains("open")) {
      clearTimeout(_sbHideTimer);
      _sbHideTimer = setTimeout(closeSidebar, 6500);
    }
  });
}

const MAP_MODE_LABELS = ["分屏: 关", "分屏: 左右分屏", "分屏: 独立地图"];
if (sbEls.mapModeBtn) {
  sbEls.mapModeBtn.addEventListener("click", async () => {
    const nextMode = (_currentMapMode + 1) % 3;
    sbEls.mapModeBtn.textContent = MAP_MODE_LABELS[nextMode];
    try {
      await fetch("/api/params", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: "MapDisplayMode", value: nextMode }),
      });
    } catch (_) {}
  });
}

const _mapSoloSettingsBtn = document.getElementById("mapSoloSettingsBtn");
if (_mapSoloSettingsBtn) {
  _mapSoloSettingsBtn.addEventListener("click", () => {
    if (typeof openSettings === "function") openSettings();
  });
}
const _mapExitSoloBtn = document.getElementById("mapExitSoloBtn");
if (_mapExitSoloBtn) {
  _mapExitSoloBtn.addEventListener("click", async () => {
    // Exit full-screen solo map back to split-screen mode (1)
    try {
      await fetch("/api/params", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: "MapDisplayMode", value: 1 }),
      });
    } catch (_) {}
  });
}

function updateSidebarTelemetry(state) {
  if (!sbEls.sidebar) return;
  if (sbEls.driveMode) {
    const onroad = !!state.onroad;
    sbEls.driveMode.textContent = onroad ? "行车中" : "离线模式";
    sbEls.driveMode.classList.toggle("offroad", !onroad);
  }
  if (sbEls.tempVal) {
    const temp = Number(state.cpuTempC);
    if (Number.isFinite(temp) && temp > 0) {
      sbEls.tempVal.textContent = `${Math.round(temp)}°C ${temp >= 80 ? "偏高" : "正常"}`;
      sbEls.tempDot.className = "sb-dot " + (temp >= 85 ? "bad" : (temp >= 72 ? "warn" : "ok"));
    } else {
      sbEls.tempVal.textContent = "--°C";
      sbEls.tempDot.className = "sb-dot";
    }
  }
  if (sbEls.gpsVal) {
    const g = state.gps;
    const gpsSub = document.getElementById("sbGpsSub");
    if (g && g.hasFix) {
      const acc = g.hAcc != null ? ` · ${Number(g.hAcc).toFixed(2)}m` : "";
      sbEls.gpsVal.textContent = `${g.satellites ?? 0} 颗${acc}`;
      sbEls.gpsDot.className = "sb-dot ok";
      if (gpsSub) {
        const rtk = g.rtkState || "SINGLE";
        const hdop = g.hdop != null ? Number(g.hdop).toFixed(2) : "--";
        const alt = g.alt != null ? `${Number(g.alt).toFixed(1)}m` : "--";
        const brg = _lastMapBearing === null ? "--" : `${Math.round(_lastMapBearing) % 360}°`;
        gpsSub.innerHTML =
          `<span>定位<b>${rtk}</b></span><span>HDOP<b>${hdop}</b></span>` +
          `<span>高程<b>${alt}</b></span><span>航向<b>${brg}</b></span>`;
      }
    } else {
      sbEls.gpsVal.textContent = g ? `搜星中 (${g.satellites ?? 0}颗)` : "等待定位";
      sbEls.gpsDot.className = "sb-dot warn";
      if (gpsSub) gpsSub.innerHTML = "";
    }
  }
  if (sbEls.bridgeVal) {
    const cam = state.cameraMode === "wide" ? "广角 120°" : "远焦 30°";
    sbEls.bridgeVal.textContent = `${_sbBridgeAlive ? "在线" : "待机"} · ${cam}`;
    sbEls.bridgeDot.className = "sb-dot " + (_sbBridgeAlive ? "ok" : "warn");
  }
  if (sbEls.mapModeBtn) {
    const m = Number(state.mapDisplayMode || 0);
    sbEls.mapModeBtn.textContent = MAP_MODE_LABELS[m] || "分屏: 关";
  }
}

function _subtabItems(sub, items, tabId) {
  const grpSet = new Set(sub.groups || []);
  const extraSet = new Set(sub.extraKeys || []);
  const exclSet = new Set(sub.excludeKeys || []);
  const onlySet = sub.onlyKeys ? new Set(sub.onlyKeys) : null;
  const isDev = tabId === "developer";
  const out = items.filter((item) => {
    // Keep raw JSON / read-only debug status blobs out of normal driver menus (1-7); visible in Developer (8)
    if (!isDev && (item.widget === "json" || item.widget === "info") && !extraSet.has(item.key)) return false;
    if (!isDev && /DestinationResult|DestinationStatus|NavStatus/i.test(item.key)) return false;
    // In Runtime diagnostics, hide empty Offroad_* / internal alert flags unless actually triggered
    if (sub.id === "runtime" && (/^Offroad_|^OnroadCycleRequested$|^LastPowerDropDetected$/.test(item.key)) && isUnset(item)) return false;
    if (extraSet.has(item.key)) return true;
    if (!grpSet.has(item.group)) return false;
    if (onlySet && !onlySet.has(item.key)) return false;
    if (exclSet.has(item.key)) return false;
    return true;
  });
  // Put pinned pinKeys / extraKeys at the very top in explicit order
  const pinList = Array.isArray(sub.pinKeys) ? sub.pinKeys : [];
  if (pinList.length || extraSet.size) {
    const rank = (k) => {
      const pi = pinList.indexOf(k);
      if (pi !== -1) return pi;
      if (extraSet.has(k)) return pinList.length;
      return pinList.length + 1;
    };
    out.sort((a, b) => rank(a.key) - rank(b.key));
  }
  // Place DevUIInfo right below ChevronInfo when both are in the same subtab
  const chIdx = out.findIndex((x) => x.key === "ChevronInfo");
  const duIdx = out.findIndex((x) => x.key === "DevUIInfo");
  if (chIdx !== -1 && duIdx !== -1 && duIdx !== chIdx + 1) {
    const [duItem] = out.splice(duIdx, 1);
    const newChIdx = out.findIndex((x) => x.key === "ChevronInfo");
    out.splice(newChIdx + 1, 0, duItem);
  }
  // Place CarrotVisionEnabled right after Brightness when both are in the same subtab
  const brIdx = out.findIndex((x) => x.key === "Brightness");
  const cvIdx = out.findIndex((x) => x.key === "CarrotVisionEnabled");
  if (brIdx !== -1 && cvIdx !== -1 && cvIdx !== brIdx + 1) {
    const [cvItem] = out.splice(cvIdx, 1);
    const newBrIdx = out.findIndex((x) => x.key === "Brightness");
    out.splice(newBrIdx + 1, 0, cvItem);
  }
  return out;
}

function _subtabActions(sub, actions) {
  const grpSet = new Set(sub.actionGroups !== undefined ? sub.actionGroups : (sub.groups || []));
  return actions.filter((a) => grpSet.has(a.group));
}


function _syncMenuModeButtons() {
  const isRaw = spMenuMode === "raw";
  if (sbEls.menuModeBtn) {
    sbEls.menuModeBtn.textContent = isRaw ? "切换精简菜单" : "切换原始菜单";
    sbEls.menuModeBtn.classList.toggle("is-raw", isRaw);
  }
  if (sbEls.panelMenuModeBtn) {
    sbEls.panelMenuModeBtn.textContent = isRaw ? "切换精简菜单" : "切换原始菜单";
    sbEls.panelMenuModeBtn.classList.toggle("is-raw", isRaw);
  }
  if (els.settingsPanel) {
    els.settingsPanel.setAttribute("data-menu-mode", spMenuMode);
  }
}

function setMenuMode(mode, openPanel = false) {
  spMenuMode = mode === "raw" ? "raw" : "simple";
  try { localStorage.setItem("sp_menu_mode", spMenuMode); } catch (_) {}
  _syncMenuModeButtons();
  if (openPanel && els.settingsPanel && els.settingsPanel.classList.contains("hidden")) {
    openSettings();
  } else if (panel.loaded) {
    renderPanel();
  }
}

if (sbEls.menuModeBtn) {
  sbEls.menuModeBtn.addEventListener("click", () => {
    const next = spMenuMode === "raw" ? "simple" : "raw";
    setMenuMode(next, true);
  });
}
if (sbEls.panelMenuModeBtn) {
  sbEls.panelMenuModeBtn.addEventListener("click", () => {
    setMenuMode(spMenuMode === "raw" ? "simple" : "raw", false);
  });
}
_syncMenuModeButtons();

function _rawGroupsList() {
  const groups = panel.groups.slice();
  for (const ag of panel.actionGroups) {
    if (!groups.some((g) => g.id === ag.id)) groups.push(ag);
  }
  return groups;
}

function _renderRawNavList(visible, visibleActions) {
  if (!sbEls.navList) return;
  sbEls.navList.textContent = "";
  const allBtn = document.createElement("button");
  allBtn.type = "button";
  allBtn.className = "sp-nav-btn op-raw-nav-btn" + (spRawGroup === "__all__" ? " active" : "");
  allBtn.textContent = `全部参数 (${visible.length + visibleActions.length})`;
  allBtn.addEventListener("click", () => {
    spRawGroup = "__all__";
    renderPanel();
  });
  sbEls.navList.append(allBtn);

  for (const g of _rawGroupsList()) {
    const cnt = visible.filter((it) => it.group === g.id).length + visibleActions.filter((a) => a.group === g.id).length;
    if (cnt === 0) continue;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sp-nav-btn op-raw-nav-btn" + (spRawGroup === g.id ? " active" : "");
    btn.textContent = `${t(g.label || g.id)} (${cnt})`;
    btn.addEventListener("click", () => {
      spRawGroup = g.id;
      renderPanel();
    });
    sbEls.navList.append(btn);
  }
}

function _decorateRawRow(row, key) {
  const label = row.querySelector(".param-label");
  if (!label || row.querySelector(".sp-raw-key-chip")) return;
  const chip = document.createElement("code");
  chip.className = "sp-raw-key-chip";
  chip.textContent = key;
  label.after(chip);
}

function _renderNavList(visible, visibleActions) {
  if (!sbEls.navList) return;
  sbEls.navList.textContent = "";
  for (const tab of SP_MENU_TREE) {
    let cnt = 0;
    for (const sub of tab.subtabs) {
      cnt += _subtabItems(sub, visible, tab.id).length + _subtabActions(sub, visibleActions).length;
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sp-nav-btn" + (tab.id === spActiveTab ? " active" : "");
    btn.innerHTML = `<span class="sp-nav-icon">${tab.icon}</span><span>${tab.label}</span><span class="sp-nav-badge">${cnt}</span>`;
    btn.addEventListener("click", () => {
      spActiveTab = tab.id;
      spActiveSub = tab.subtabs[0].id;
      if (panel.query) {
        panel.query = "";
        els.settingsSearch.value = "";
      }
      renderPanel();
    });
    sbEls.navList.append(btn);
  }
}

function renderPanel() {
  const scrollTop = els.settingsList.scrollTop;
  els.settingsList.textContent = "";

  const searching = panel.query.trim() !== "" || panel.filter !== "all";
  const visible = panel.items.filter(matchesFilter);
  const visibleActions = panel.actions.filter(actionMatches);

  _syncMenuModeButtons();
  if (spMenuMode === "raw" && !searching) {
    _renderRawNavList(visible, visibleActions);
    if (els.settingsPanel) els.settingsPanel.setAttribute("data-tab", "raw");
    const groups = _rawGroupsList();
    const selected = spRawGroup === "__all__" ? null : groups.find((g) => g.id === spRawGroup);
    if (spRawGroup !== "__all__" && !selected) spRawGroup = "__all__";
    if (sbEls.tabTitle) {
      sbEls.tabTitle.textContent = selected ? t(selected.label || selected.id) : "全部参数";
    }
    if (sbEls.subtabs) { sbEls.subtabs.textContent = ""; sbEls.subtabs.classList.add("hidden"); }
    const showQuick = spRawGroup === "__all__" || spRawGroup === "device";
    if (sbEls.quickBar) {
      sbEls.quickBar.classList.toggle("hidden", !showQuick);
      for (const qi of sbEls.quickBar.querySelectorAll(".sp-quick-item")) qi.classList.toggle("hidden", !showQuick);
    }
    if (sbEls.gaodeBtn) sbEls.gaodeBtn.classList.toggle("hidden", !(spRawGroup === "__all__" || spRawGroup === "navigation"));
    const targetGroups = selected ? [selected] : groups;
    let shown = 0;
    for (const group of targetGroups) {
      const gItems = visible.filter((it) => it.group === group.id);
      const gActions = visibleActions.filter((a) => a.group === group.id);
      if (!gItems.length && !gActions.length) continue;
      shown += gItems.length + gActions.length;
      const section = document.createElement("section");
      section.className = "param-group";
      const header = document.createElement("div");
      header.className = "group-header";
      header.innerHTML = `<span class="group-title">${t(group.label || group.id)} <small style="opacity:.6;font-weight:400">(${group.id})</small></span><span class="group-count">${gItems.length + gActions.length}</span>`;
      const body = document.createElement("div");
      body.className = "group-body";
      for (const action of gActions) body.append(createActionRow(action));
      for (const item of gItems) {
        const row = createRow(item);
        _decorateRawRow(row, item.key);
        body.append(row);
      }
      section.append(header, body);
      els.settingsList.append(section);
    }
    if (els.settingsCount) els.settingsCount.textContent = `${shown} / ${panel.items.length}`;
    if (!shown) {
      const empty = document.createElement("p");
      empty.className = "settings-empty";
      empty.textContent = panel.items.length ? "当前分组暂无可调参数" : t("Loading parameters…");
      els.settingsList.append(empty);
    }
    els.settingsList.scrollTop = scrollTop;
    return;
  }
  _renderNavList(visible, visibleActions);

  const activeTab = SP_MENU_TREE.find((tb) => tb.id === spActiveTab) || SP_MENU_TREE[0];
  let activeSub = activeTab.subtabs.find((s) => s.id === spActiveSub) || activeTab.subtabs[0];
  spActiveSub = activeSub.id;
  if (els.settingsPanel) els.settingsPanel.setAttribute("data-tab", searching ? "developer" : activeTab.id);

  if (sbEls.tabTitle) {
    sbEls.tabTitle.textContent = searching ? "全局搜索结果" : activeTab.label;
  }
  if (sbEls.quickBar) {
    sbEls.quickBar.classList.toggle("hidden", searching || (!activeTab.showQuick && !activeTab.showGaodeLink));
    for (const qi of sbEls.quickBar.querySelectorAll(".sp-quick-item")) {
      qi.classList.toggle("hidden", !activeTab.showQuick);
    }
  }
  if (sbEls.gaodeBtn) {
    sbEls.gaodeBtn.classList.toggle("hidden", !activeTab.showGaodeLink);
  }

  // Render Level-2 sub-tabs
  if (sbEls.subtabs) {
    sbEls.subtabs.textContent = "";
    if (searching || activeTab.subtabs.length <= 1) {
      sbEls.subtabs.classList.add("hidden");
    } else {
      sbEls.subtabs.classList.remove("hidden");
      for (const sub of activeTab.subtabs) {
        const subCnt = _subtabItems(sub, visible, activeTab.id).length + _subtabActions(sub, visibleActions).length;
        const sbtn = document.createElement("button");
        sbtn.type = "button";
        sbtn.className = "sp-subtab-btn" + (sub.id === spActiveSub ? " active" : "");
        sbtn.textContent = `${sub.label} (${subCnt})`;
        sbtn.addEventListener("click", () => {
          spActiveSub = sub.id;
          renderPanel();
        });
        sbEls.subtabs.append(sbtn);
      }
    }
  }

  if (searching) {
    // Global search mode across all groups
    els.settingsCount.textContent = visible.length + " / " + panel.items.length;
    if (!visible.length && !visibleActions.length) {
      const empty = document.createElement("p");
      empty.className = "settings-empty";
      empty.textContent = t("No matching parameters");
      els.settingsList.append(empty);
      return;
    }
    const groups = panel.groups.slice();
    for (const ag of panel.actionGroups) {
      if (!groups.some((g) => g.id === ag.id)) groups.push(ag);
    }
    for (const group of groups) {
      const items = visible.filter((item) => item.group === group.id);
      const actions = visibleActions.filter((action) => action.group === group.id);
      if (!items.length && !actions.length) continue;
      const section = document.createElement("section");
      section.className = "param-group";
      const header = document.createElement("div");
      header.className = "group-header";
      header.innerHTML = `<span class="group-title">${t(group.label)}</span><span class="group-count">${items.length + actions.length}</span>`;
      const body = document.createElement("div");
      body.className = "group-body";
      for (const action of actions) body.append(createActionRow(action));
      for (const item of items) body.append(createRow(item));
      section.append(header, body);
      els.settingsList.append(section);
    }
    els.settingsList.scrollTop = 0;
    return;
  }

function renderVehiclePickerCard() {
  const carListItem = panel.items.find((it) => it.key === "CarList");
  const bundleItem = panel.items.find((it) => it.key === "CarPlatformBundle");
  let carMap = carListItem ? carListItem.value : null;
  if (typeof carMap === "string") {
    try { carMap = JSON.parse(carMap); } catch (_) { carMap = null; }
  }
  let curBundle = bundleItem ? bundleItem.value : null;
  if (typeof curBundle === "string") {
    try { curBundle = JSON.parse(curBundle); } catch (_) { curBundle = null; }
  }

  const card = document.createElement("div");
  card.className = "veh-picker-card";

  const head = document.createElement("div");
  head.className = "veh-picker-head";
  const title = document.createElement("div");
  title.className = "veh-picker-title";
  title.textContent = "车型选择（自动识别 / 手动指定）";

  const status = document.createElement("span");
  const curName = curBundle && (curBundle.name || curBundle.platform);
  status.className = "veh-picker-status" + (curName ? " manual" : "");
  status.textContent = curName ? `手动指定: ${curName}` : "自动识别指纹";

  const toggleBtn = document.createElement("button");
  toggleBtn.type = "button";
  toggleBtn.className = "veh-toggle-btn";
  toggleBtn.textContent = "选择车型 ▾";

  const headRight = document.createElement("div");
  headRight.style.display = "flex";
  headRight.style.alignItems = "center";
  headRight.style.gap = "8px";
  headRight.append(status, toggleBtn);

  head.append(title, headRight);
  card.append(head);

  const pickerBody = document.createElement("div");
  pickerBody.className = "veh-picker-body hidden";
  card.append(pickerBody);

  toggleBtn.addEventListener("click", () => {
    const isHidden = pickerBody.classList.toggle("hidden");
    toggleBtn.textContent = isHidden ? "选择车型 ▾" : "收起列表 ▴";
  });

  const msg = document.createElement("div");
  msg.className = "veh-picker-msg";

  if (!carMap || typeof carMap !== "object" || !Object.keys(carMap).length) {
    msg.textContent = "未读取到车型列表 (CarList)，请确认车辆已上电后刷新。";
    pickerBody.append(msg);
    return card;
  }

  const allNames = Object.keys(carMap).sort();
  const makes = Array.from(new Set(allNames.map((n) => String((carMap[n] && carMap[n].make) || "Other")))).sort();

  const controls = document.createElement("div");
  controls.className = "veh-picker-controls";

  const searchBox = document.createElement("input");
  searchBox.type = "search";
  searchBox.placeholder = "筛选品牌/车型（如 BYD、Lexus）";

  const makeSel = document.createElement("select");
  const allOpt = document.createElement("option");
  allOpt.value = "";
  allOpt.textContent = `全部品牌 (${makes.length})`;
  makeSel.append(allOpt);
  for (const mk of makes) {
    const o = document.createElement("option");
    o.value = mk;
    o.textContent = mk;
    makeSel.append(o);
  }
  if (curBundle && curBundle.make && makes.includes(curBundle.make)) {
    makeSel.value = curBundle.make;
  }

  const modelSel = document.createElement("select");
  modelSel.className = "veh-model-sel";

  function populateModels() {
    const mk = makeSel.value;
    const kw = searchBox.value.trim().toLowerCase();
    modelSel.textContent = "";
    const filtered = allNames.filter((n) => {
      const entry = carMap[n] || {};
      if (mk && String(entry.make || "Other") !== mk) return false;
      if (kw) {
        const hay = `${n} ${entry.make || ""} ${entry.brand || ""} ${entry.platform || ""}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
    if (!filtered.length) {
      const o = document.createElement("option");
      o.value = "";
      o.textContent = "无匹配车型";
      modelSel.append(o);
      return;
    }
    for (const n of filtered) {
      const o = document.createElement("option");
      o.value = n;
      o.textContent = n;
      if (curName && (n === curName || (carMap[n] && carMap[n].platform === curName))) o.selected = true;
      modelSel.append(o);
    }
  }
  populateModels();

  makeSel.addEventListener("change", populateModels);
  searchBox.addEventListener("input", populateModels);

  const applyBtn = document.createElement("button");
  applyBtn.type = "button";
  applyBtn.className = "veh-btn";
  applyBtn.textContent = "确认指定车型";
  applyBtn.addEventListener("click", async () => {
    const picked = modelSel.value;
    if (!picked || !carMap[picked]) return;
    msg.textContent = `正在保存车型: ${picked}...`;
    const payload = { ...carMap[picked], name: picked };
    try {
      const r = await fetch("/api/params", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: "CarPlatformBundle", value: JSON.stringify(payload) }),
      });
      const d = await r.json();
      if (d.ok || r.ok) {
        if (bundleItem) bundleItem.value = payload;
        status.className = "veh-picker-status manual";
        status.textContent = `手动指定: ${picked}`;
        msg.textContent = `已切换为 ${picked}（离线/下次上电生效）。`;
      } else {
        msg.textContent = `保存失败: ${d.error || r.status}`;
      }
    } catch (e) {
      msg.textContent = `保存出错: ${e.message || e}`;
    }
  });

  const autoBtn = document.createElement("button");
  autoBtn.type = "button";
  autoBtn.className = "veh-btn auto";
  autoBtn.textContent = "恢复自动识别";
  autoBtn.addEventListener("click", async () => {
    msg.textContent = "正在恢复自动识别指纹...";
    try {
      const r = await fetch("/api/params", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: "CarPlatformBundle", reset: true }),
      });
      const d = await r.json();
      if (d.ok || r.ok) {
        if (bundleItem) bundleItem.value = null;
        status.className = "veh-picker-status";
        status.textContent = "自动识别指纹";
        msg.textContent = "已恢复自动识别指纹（插上 USB Panda 自动匹配当前车辆）。";
      } else {
        msg.textContent = `操作失败: ${d.error || r.status}`;
      }
    } catch (e) {
      msg.textContent = `操作出错: ${e.message || e}`;
    }
  });

  controls.append(makeSel, modelSel, applyBtn, autoBtn);
  pickerBody.append(controls);
  msg.textContent = `共加载 ${allNames.length} 款支持车型；上车正常使用建议点「恢复自动识别」，需固定车型时可手动指定。`;
  pickerBody.append(msg);
  return card;
}

  // Normal 2-level mode: render active Level-2 sub-tab items cleanly (no collapsed walls!)
  const items = _subtabItems(activeSub, visible, activeTab.id);
  const actions = _subtabActions(activeSub, visibleActions);
  els.settingsCount.textContent = `${items.length + actions.length} 项`;

function renderStreamModeCard() {
  const card = document.createElement("div");
  card.className = "veh-picker-card";

  const head = document.createElement("div");
  head.className = "veh-picker-head";
  const title = document.createElement("div");
  title.className = "veh-picker-title";
  title.textContent = "投屏 / 推流方案（1920×1080 原画）";

  const modeNames = {
    h264: "H.264 低延迟",
    hevc: "H.265 超省流",
    webrtc: "WebRTC 原生",
    mjpeg: "MJPEG 兜底",
  };
  const status = document.createElement("span");
  status.className = "veh-picker-status manual";
  status.textContent = `${modeNames[_streamCfg.mode] || _streamCfg.mode} · ${(_streamCfg.bitrateKbps / 1000).toFixed(1)}M`;
  head.append(title, status);
  card.append(head);

  let pickedMode = (_streamCfg.mode === "mjpeg") ? "mjpeg" : "h264";
  let pickedBr = Number(_streamCfg.bitrateKbps || 3000);

  const modeLbl = document.createElement("div");
  modeLbl.className = "sp-stream-group-lbl";
  modeLbl.textContent = "选择推流协议（点选后点下方应用）：";
  const modeWrap = document.createElement("div");
  modeWrap.className = "sp-stream-pills";
  const modeBtns = [];
  for (const [val, lbl] of [
    ["h264", "H.264 低延迟 (推荐)"],
    ["mjpeg", "MJPEG 兼容兜底"],
  ]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "sp-stream-pill" + (pickedMode === val ? " active" : "");
    b.textContent = lbl;
    b.addEventListener("click", () => {
      pickedMode = val;
      modeBtns.forEach((x) => x.classList.toggle("active", x === b));
    });
    modeBtns.push(b);
    modeWrap.append(b);
  }

  const brLbl = document.createElement("div");
  brLbl.className = "sp-stream-group-lbl";
  brLbl.textContent = "目标码率（手机 WiFi 推荐 3.0M）：";
  const brWrap = document.createElement("div");
  brWrap.className = "sp-stream-pills br-pills";
  const brBtns = [];
  for (const [val, lbl] of [
    [1500, "1.5M 省流"],
    [3000, "3.0M 推荐"],
    [5000, "5.0M 高清"],
    [8000, "8.0M 极清"],
  ]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "sp-stream-pill" + (pickedBr === val ? " active" : "");
    b.textContent = lbl;
    b.addEventListener("click", () => {
      pickedBr = val;
      brBtns.forEach((x) => x.classList.toggle("active", x === b));
    });
    brBtns.push(b);
    brWrap.append(b);
  }

  const applyRow = document.createElement("div");
  applyRow.style.marginTop = "10px";
  const applyBtn = document.createElement("button");
  applyBtn.type = "button";
  applyBtn.className = "veh-btn";
  applyBtn.style.width = "100%";
  applyBtn.textContent = "应用并切换方案";
  applyRow.append(applyBtn);

  const liveLine = document.createElement("div");
  liveLine.id = "spStreamLiveState";
  liveLine.className = "sp-stream-live-line" + (_activeTransport.tone ? " " + _activeTransport.tone : "");
  liveLine.textContent = _activeTransport.detail || "等待视频流状态...";

  const msg = document.createElement("div");
  msg.className = "veh-picker-msg";
  const enc = _streamCfg.encoders || {};
  const h264Txt = enc.h264 && enc.h264.available
    ? `${enc.h264.encoder}(${enc.h264.hardware ? "硬件" : "软件"})` : "待检测";
  const hevcTxt = enc.hevc && enc.hevc.available
    ? `${enc.hevc.encoder}(${enc.hevc.hardware ? "硬件" : "软件"})` : "待检测";
  msg.textContent = `编码器：H.264=${h264Txt} | H.265=${hevcTxt}（行车画面右上角绿点也会实时显示 H.264 / H.265 / MJPEG）`;

  applyBtn.addEventListener("click", async () => {
    liveLine.className = "sp-stream-live-line";
    liveLine.textContent = `正在切换至 ${modeNames[pickedMode]} (${(pickedBr / 1000).toFixed(1)} Mbps)...`;
    try {
      const r = await fetch("/api/stream_config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: pickedMode, bitrateKbps: pickedBr }),
      });
      const d = await r.json();
      if (d && d.ok) {
        _streamCfg = { mode: d.mode, bitrateKbps: Number(d.bitrateKbps), encoders: d.encoders || {} };
        status.textContent = `${modeNames[_streamCfg.mode] || _streamCfg.mode} · ${(_streamCfg.bitrateKbps / 1000).toFixed(1)}M`;
        connect();
      } else {
        liveLine.className = "sp-stream-live-line warn";
        liveLine.textContent = "切换失败，后端返回异常。";
      }
    } catch (e) {
      liveLine.className = "sp-stream-live-line warn";
      liveLine.textContent = `切换出错: ${e.message || e}`;
    }
  });

  card.append(modeLbl, modeWrap, brLbl, brWrap, applyRow, liveLine, msg);
  return card;
}

  if (activeTab.id === "display" && activeSub.id === "stream") {
    els.settingsList.append(renderStreamModeCard());
    /* ES200_CARTV_CARD_HOOK */
    const cartvSlot = document.createElement("div");
    cartvSlot.dataset.cartvSlot = "1";
    els.settingsList.append(cartvSlot);
    const mountCarTv = () => {
      if (spActiveTab !== "display" || spActiveSub !== "stream" || !cartvSlot.isConnected) return;
      if (typeof window.renderCarTvSettingsCard === "function" && !cartvSlot.childElementCount) {
        cartvSlot.append(window.renderCarTvSettingsCard());
      }
    };
    if (typeof window.renderCarTvSettingsCard === "function") {
      mountCarTv();
    } else {
      let sc = document.getElementById("es200CartvScript");
      if (!sc) {
        sc = document.createElement("script");
        sc.id = "es200CartvScript";
        sc.src = `${location.protocol}//${location.hostname}:7001/cartv_card.js`;
        sc.onerror = () => { sc.remove(); };
        document.head.append(sc);
      }
      sc.addEventListener("load", mountCarTv, { once: true });
    }
  }

  if (activeTab.id === "models" && activeSub.id === "models") {
    const selItem = panel.items.find((it) => it.key === "ModelSelection");
    const allOpts = (selItem && Array.isArray(selItem.options)) ? selItem.options : [];
    const isBigOpt = (o) => {
      const v = String((o && o.value) || "");
      const l = String((o && o.label) || "");
      return v.startsWith("PC ") || v.startsWith("pc:") || /\(big\)/i.test(l);
    };
    const bigOpts = allOpts.filter(isBigOpt);
    const smallOpts = allOpts.filter((o) => !isBigOpt(o));
    const selVal = selItem ? String(selItem.value || "") : "";
    const isBigActive = selVal.startsWith("PC ") || selVal.startsWith("pc:");
    const activeBigVal = isBigActive ? selVal : ((bigOpts[0] && bigOpts[0].value) || "PC BigVIEW");
    const activeBigName = activeBigVal.replace(/^(PC |pc:)/, "");
    const savedSmallVal = !isBigActive ? selVal : (localStorage.getItem("spFallbackSmallRef") || "");
    const smallMatch = smallOpts.find((o) => String(o.value) === savedSmallVal);
    const activeSmallName = savedSmallVal
      ? ((smallMatch && smallMatch.label) || savedSmallVal)
      : "Stock (small) · Crumbly Cheddar";

    const precItem = panel.items.find((it) => it.key === "BigViewPrecision");
    const activePrec = (precItem && String(precItem.value || "").toLowerCase() === "fp32") ? "fp32" : "fp16";
    const livePlanPath = (precItem && precItem.livePlan) ? String(precItem.livePlan) : "";
    const livePlanName = livePlanPath ? livePlanPath.split("/").pop() : (activePrec === "fp32" ? "big_f32.plan" : "big_fp16_opt.plan");
    const bigPlanDesc = activeBigName === "N16_Nav"
      ? `${livePlanName} · TensorRT GPU`
      : (activePrec === "fp32" ? `${livePlanName} · FP32 原始精度 · ~24.8 ms` : `${livePlanName} · FP16 混合精度 · ~18.5 ms`);

    const trtCard = document.createElement("div");
    trtCard.className = "trt-engine-card";
    trtCard.innerHTML =
      `<div class="trt-engine-title">● 当前生效引擎：${isBigActive ? `${activeBigName} 大模型 (${bigPlanDesc})` : `${activeSmallName} (小模型 · CUDA)`}</div>` +
      `<div class="trt-engine-sub">红绿灯/限速：traffic_light_cn_fp16 (GPU) · 小障碍物：yolov8n_oiv7_fp16 (GPU)</div>`;

    const grid = document.createElement("div");
    grid.className = "sp-model-quick-row";

    async function applyModelRef(ref, label, isFallbackPick) {
      if (isFallbackPick) localStorage.setItem("spFallbackSmallRef", ref);
      swMsg.textContent = `正在保存并切换至 ${label}...`;
      try {
        const r = await fetch("/api/params", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: "ModelSelection", value: ref }),
        });
        const d = await r.json();
        if (r.ok && d.ok) {
          if (selItem) selItem.value = ref;
          swMsg.textContent = `● 已切换为 ${label}（下次重启/上电生效）。`;
          renderPanel();
        } else {
          swMsg.textContent = `切换失败：${(d && d.error) || r.status}`;
        }
      } catch (e) {
        swMsg.textContent = `切换出错：${e.message || e}`;
      }
    }

    function openModelSubPicker(titleText, options, currentVal, onPick) {
      const backdrop = document.createElement("div");
      backdrop.className = "sp-picker-backdrop";
      const sheet = document.createElement("div");
      sheet.className = "sp-picker-sheet";
      const head = document.createElement("div");
      head.className = "sp-picker-header";
      head.innerHTML = `<strong>${titleText}</strong>`;
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "sp-picker-close";
      closeBtn.textContent = "✕";
      head.append(closeBtn);

      const searchWrap = document.createElement("div");
      searchWrap.className = "sp-picker-search-wrap";
      const searchInput = document.createElement("input");
      searchInput.type = "search";
      searchInput.className = "sp-picker-search";
      searchInput.placeholder = "输入首字母或名称快速搜索...";
      searchWrap.append(searchInput);

      const list = document.createElement("div");
      list.className = "sp-picker-list";
      const renderList = () => {
        const kw = searchInput.value.trim().toLowerCase();
        list.textContent = "";
        for (const opt of options) {
          const lbl = opt.value === "" ? "Stock (small) · Crumbly Cheddar（内置兜底）" : (opt.label || opt.value);
          if (kw && !lbl.toLowerCase().includes(kw) && !String(opt.value).toLowerCase().includes(kw)) continue;
          const b = document.createElement("button");
          b.type = "button";
          b.className = "sp-picker-opt" + (String(opt.value) === String(currentVal) ? " selected" : "");
          b.textContent = lbl;
          b.addEventListener("click", () => {
            backdrop.remove();
            onPick(String(opt.value), lbl);
          });
          list.append(b);
        }
      };
      searchInput.addEventListener("input", renderList);
      renderList();

      const close = () => backdrop.remove();
      closeBtn.addEventListener("click", close);
      backdrop.addEventListener("click", (e) => { if (e.target === backdrop) close(); });
      sheet.append(head, searchWrap, list);
      backdrop.append(sheet);
      document.body.append(backdrop);
    }

    // Box 1: 主力大模型
    const bigBox = document.createElement("div");
    bigBox.className = "sp-model-slot-box" + (isBigActive ? " active" : "");
    bigBox.innerHTML = `<div class="sp-model-slot-head"><span>主力大模型（Big Model）</span><span class="sp-model-tag ${isBigActive ? "on" : ""}">${isBigActive ? "运行中" : "未启用"}</span></div>`;
    const bigTrigger = document.createElement("button");
    bigTrigger.type = "button";
    bigTrigger.className = "sp-picker-trigger";
    bigTrigger.innerHTML = `<span class="sp-picker-trigger-text">${activeBigName}</span><span>▾</span>`;
    bigTrigger.addEventListener("click", () => {
      const list = bigOpts.length ? bigOpts : [{ value: "PC BigVIEW", label: "BigVIEW" }];
      openModelSubPicker("选择主力大模型", list, activeBigVal, (v, l) => applyModelRef(v, `${l} 大模型`, false));
    });
    const bigUseBtn = document.createElement("button");
    bigUseBtn.type = "button";
    bigUseBtn.className = "sp-stream-pill" + (isBigActive ? " active" : "");
    bigUseBtn.style.marginTop = "6px";
    bigUseBtn.style.width = "100%";
    bigUseBtn.textContent = isBigActive ? "✓ 当前使用此大模型" : "设为当前主力模型";
    bigUseBtn.addEventListener("click", () => applyModelRef(activeBigVal, `${activeBigName} 大模型`, false));
    bigBox.append(bigTrigger, bigUseBtn);

    if (activeBigName === "BigVIEW") {
      const precWrap = document.createElement("div");
      precWrap.style.cssText = "display:flex;gap:6px;margin-top:8px;flex-wrap:wrap";
      const makePrecBtn = (val, label, targetFile) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "sp-stream-pill" + (activePrec === val ? " active" : "");
        b.style.flex = "1 1 0";
        b.style.minWidth = "110px";
        b.textContent = (activePrec === val ? "✓ " : "") + label;
        b.addEventListener("click", async () => {
          if (b.disabled) return;
          const allBtns = precWrap.querySelectorAll("button");
          allBtns.forEach((x) => { x.disabled = true; });
          swMsg.textContent = `正在切换 BigVIEW 为 ${label}（${targetFile}）并重启 TensorRT 引擎（约 2~3 秒）...`;
          try {
            const r = await fetch("/api/params", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ key: "BigViewPrecision", value: val }),
            });
            const d = await r.json();
            if (!r.ok || !d.ok) {
              swMsg.textContent = `切换失败：${(d && d.error) || r.status}`;
              return;
            }
            if (precItem) precItem.value = val;
            let confirmed = "";
            for (let i = 0; i < 20; i++) {
              await new Promise((res) => setTimeout(res, 600));
              try {
                const pr = await fetch("/api/params");
                const pd = await pr.json();
                const hit = pd && Array.isArray(pd.params) ? pd.params.find((x) => x.key === "BigViewPrecision") : null;
                if (hit && hit.livePlan && String(hit.livePlan).endsWith(targetFile)) {
                  confirmed = String(hit.livePlan).split("/").pop();
                  if (precItem) {
                    precItem.value = hit.value;
                    precItem.livePlan = hit.livePlan;
                  }
                  break;
                }
              } catch (_) {}
            }
            swMsg.textContent = confirmed
              ? `● 已切换并生效：${label}（${confirmed}）。`
              : `● 已写入 ${label}，TRT 引擎正在重启中，请稍后刷新查看。`;
            renderPanel();
          } catch (e) {
            swMsg.textContent = `切换出错：${e.message || e}`;
          } finally {
            allBtns.forEach((x) => { x.disabled = false; });
          }
        });
        return b;
      };
      precWrap.append(
        makePrecBtn("fp16", "FP16 混合 (~18.5ms)", "big_fp16_opt.plan"),
        makePrecBtn("fp32", "FP32 原始 (~24.8ms)", "big_f32.plan"),
      );
      const precHint = document.createElement("div");
      precHint.style.cssText = "font-size:11px;color:var(--muted);margin-top:4px";
      precHint.textContent = "精度对比：请停车/退出巡航后切换，重启引擎约 2~3 秒";
      bigBox.append(precWrap, precHint);
    }

    // Box 2: 兜底小模型
    const smallBox = document.createElement("div");
    smallBox.className = "sp-model-slot-box" + (!isBigActive ? " active" : "");
    smallBox.innerHTML = `<div class="sp-model-slot-head"><span>兜底小模型（Small Model）</span><span class="sp-model-tag ${!isBigActive ? "on" : ""}">${!isBigActive ? "运行中" : "兜底待命"}</span></div>`;
    const smallTrigger = document.createElement("button");
    smallTrigger.type = "button";
    smallTrigger.className = "sp-picker-trigger";
    smallTrigger.innerHTML = `<span class="sp-picker-trigger-text">${activeSmallName}</span><span>▾</span>`;
    smallTrigger.addEventListener("click", () => {
      const list = smallOpts.length ? smallOpts : [{ value: "", label: "Stock (small)" }];
      openModelSubPicker("选择兜底小模型（支持首字母搜索）", list, savedSmallVal, (v, l) => applyModelRef(v, `小模型 ${l}`, true));
    });
    const smallUseBtn = document.createElement("button");
    smallUseBtn.type = "button";
    smallUseBtn.className = "sp-stream-pill" + (!isBigActive ? " active" : "");
    smallUseBtn.style.marginTop = "6px";
    smallUseBtn.style.width = "100%";
    smallUseBtn.textContent = !isBigActive ? "✓ 当前使用此小模型" : "临时切到此小模型";
    smallUseBtn.addEventListener("click", () => applyModelRef(savedSmallVal, `小模型 ${activeSmallName}`, true));
    smallBox.append(smallTrigger, smallUseBtn);

    const swMsg = document.createElement("div");
    swMsg.className = "veh-picker-msg";
    swMsg.style.marginTop = "6px";
    swMsg.textContent = "说明：左侧选择主力大模型（默认 BigVIEW TensorRT），右侧选择兜底小模型（默认内置 Crumbly Cheddar），清晰分开互不混淆。";

    grid.append(bigBox, smallBox);
    trtCard.append(grid, swMsg);
    els.settingsList.append(trtCard);
  }

  if (activeTab.id === "navigation" && activeSub.id === "nav") {
    const navCard = document.createElement("div");
    navCard.className = "veh-picker-card";
    navCard.innerHTML = `<div class="veh-picker-head"><div class="veh-picker-title">🗺 目的地快捷导航（直接接入 OP）</div></div>`;

    const controls = document.createElement("div");
    controls.className = "veh-picker-controls";
    const inp = document.createElement("input");
    inp.type = "search";
    inp.placeholder = "输入目的地（如：梧桐大厦、北京站）";
    inp.style.flex = "1";

    const goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.className = "veh-btn";
    goBtn.textContent = "搜索";

    const stopBtn = document.createElement("button");
    stopBtn.type = "button";
    stopBtn.className = "veh-btn auto";
    stopBtn.style.background = "rgba(220, 38, 38, 0.25)";
    stopBtn.style.borderColor = "rgba(248, 113, 113, 0.45)";
    stopBtn.style.color = "#fecaca";
    stopBtn.textContent = "退出导航";

    const tipsBox = document.createElement("div");
    tipsBox.className = "sp-nav-tips";

    const navMsg = document.createElement("div");
    navMsg.className = "veh-picker-msg";
    navMsg.textContent = "输入地名后点选联想结果，立即算路并同步到分屏地图与 OP。";

    async function startNavTo(destGcjLat, destGcjLon, destName) {
      navMsg.textContent = `正在算路前往：${destName}...`;
      tipsBox.textContent = "";
      if (!_hasRealGps || performance.now() - lastFixAt > 1500) {
        navMsg.textContent = "等待有效定位后再开始导航";
        return;
      }
      const [oglat, oglon] = wgs84ToGcj02(_lastMapLat, _lastMapLon);
      try {
        const r = await fetch("/api/gaode/route", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ origLat: oglat, origLon: oglon, destLat: destGcjLat, destLon: destGcjLon, destName, strategy: 10 }),
        });
        const d = await r.json();
        if (d && d.ok) {
          ++routeSeq;
          setRoute(d);
          navMsg.textContent = `● 已发起导航：${destName}（分屏地图与 OP 已同步）`;
        } else {
          navMsg.textContent = `算路失败：${(d && d.error) || "请检查网络或定位"}`;
        }
      } catch (e) {
        navMsg.textContent = `导航请求出错：${e.message || e}`;
      }
    }

    async function doSearch(kw) {
      const q = (kw || "").trim();
      if (!q) { tipsBox.textContent = ""; return; }
      try {
        const [oglat, oglon] = wgs84ToGcj02(_lastMapLat, _lastMapLon);
        const loc = `${oglon.toFixed(6)},${oglat.toFixed(6)}`;
        const r = await fetch(`/api/gaode/tips?q=${encodeURIComponent(q)}&location=${encodeURIComponent(loc)}`, { cache: "no-store" });
        const d = await r.json();
        const list = (d && (d.tips || d.pois)) || [];
        tipsBox.textContent = "";
        if (!list.length) {
          navMsg.textContent = "未找到匹配地点，可换个关键词试试。";
          return;
        }
        for (const p of list.slice(0, 6)) {
          const dlat = p.gcjLat ?? p.lat;
          const dlon = p.gcjLon ?? p.lon;
          if (dlat == null || dlon == null) continue;
          const itemBtn = document.createElement("button");
          itemBtn.type = "button";
          itemBtn.className = "sp-nav-tip-item";
          itemBtn.innerHTML = `${p.name || q}<small>${p.address || p.district || ""}</small>`;
          itemBtn.addEventListener("click", () => startNavTo(Number(dlat), Number(dlon), p.name || q));
          tipsBox.append(itemBtn);
        }
      } catch (_) {}
    }

    let tipTimer = 0;
    inp.addEventListener("input", () => {
      clearTimeout(tipTimer);
      tipTimer = setTimeout(() => doSearch(inp.value), 300);
    });
    goBtn.addEventListener("click", () => doSearch(inp.value));
    stopBtn.addEventListener("click", async () => {
      ++navSeq;
      ++routeSeq;
      clearGuidance();
      try {
        const r = await fetch("/api/gaode/stop", { cache: "no-store" });
        if (!r.ok || !(await r.json()).ok) throw new Error();
      } catch (_) {
        navMsg.textContent = "退出导航失败，请重试";
        return;
      }
      ++routeSeq;
      setRoute(null);
      tipsBox.textContent = "";
      navMsg.textContent = "已退出当前导航。";
    });

    controls.append(inp, goBtn, stopBtn);
    navCard.append(controls, tipsBox, navMsg);
    els.settingsList.append(navCard);

    // Compact 256x256 grayscale NOA nav_map preview card
    const prevCard = document.createElement("div");
    prevCard.className = "veh-picker-card sp-noa-preview-card";
    prevCard.innerHTML =
      `<div class="veh-picker-head" style="justify-content:space-between">` +
      `<div class="veh-picker-title">🧭 大模型 NOA 导航视野预览（黑白路网图）</div>` +
      `<button type="button" class="sp-nav-btn" id="noaPrevRefreshBtn">刷新预览</button></div>` +
      `<div style="display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin-top:8px">` +
      `<img id="noaPrevImg" width="144" height="144" alt="nav_map" style="background:#000;border-radius:10px;border:1px solid rgba(56,189,248,0.35);image-rendering:pixelated" />` +
      `<div id="noaPrevInfo" style="font-size:13px;line-height:1.7;color:var(--muted)">点击刷新查看当前喂给 BigVIEW / N16 的白路网 + 灰导航线 + 47 维指令状态...</div></div>`;
    els.settingsList.append(prevCard);

    const loadNoaPreview = async () => {
      const infoEl = prevCard.querySelector("#noaPrevInfo");
      const imgEl = prevCard.querySelector("#noaPrevImg");
      try {
        const r = await fetch("/api/gaode/nav_map_preview", { cache: "no-store" });
        const d = await r.json();
        if (d && d.ok) {
          if (imgEl && d.imgBase64) imgEl.src = "data:image/png;base64," + d.imgBase64;
          if (infoEl) {
            const st = d.enabled ? "<b style='color:#4ade80'>已开启</b>" : "<b style='color:#94a3b8'>已关闭（仅预览）</b>";
            const distStr = d.distM != null ? `${Math.round(d.distM)} m` : "--";
            const roadStr = d.roadsDrawn > 0 ? `${d.roadsDrawn} 条（最近 ${d.minRoadDistM != null ? d.minRoadDistM.toFixed(1) + "m" : "--"}）` : "当前位置 350m 内无高精路网";
            infoEl.innerHTML =
              `模型导航输入：${st}<br>` +
              `白线(BYD高精路网)：${roadStr}<br>` +
              `灰线(高德路线)：${d.routeDrawn ? "已叠加" : "未导航"}<br>` +
              `47维指令码：${d.cmdId != null ? d.cmdId : "无"} · 下个路口距离：${distStr}`;
          }
        } else if (infoEl) {
          infoEl.textContent = "预览暂不可用：" + ((d && d.error) || "无定位");
        }
      } catch (e) {
        if (infoEl) infoEl.textContent = "预览加载失败：" + (e.message || e);
      }
    };
    const refBtn = prevCard.querySelector("#noaPrevRefreshBtn");
    if (refBtn) refBtn.addEventListener("click", loadNoaPreview);
    loadNoaPreview();
  }

  if (activeTab.id === "vehicle" && activeSub.id === "vehicle") {
    els.settingsList.append(renderVehiclePickerCard());
  }

  if (!items.length && !actions.length) {
    if (activeTab.id === "vehicle" && activeSub.id === "vehicle") return;
    if (activeTab.id === "display" && activeSub.id === "stream") return;
    const empty = document.createElement("p");
    empty.className = "settings-empty";
    empty.textContent = panel.items.length ? "当前分类暂无可调参数" : t("Loading parameters…");
    els.settingsList.append(empty);
    return;
  }

  const section = document.createElement("section");
  section.className = "param-group";
  const body = document.createElement("div");
  body.className = "group-body";
  if (activeTab.id === "system" && activeSub.id === "power") {
    for (const action of actions) body.append(createActionRow(action));
    for (const item of items) body.append(createRow(item));
  } else {
    for (const action of actions) body.append(createActionRow(action));
    for (const item of items) body.append(createRow(item));
  }
  section.append(body);
  els.settingsList.append(section);
  els.settingsList.scrollTop = scrollTop;
}

async function loadActions() {
  try {
    const response = await fetch("/api/actions", { cache: "no-store" });
    if (!response.ok) return;
    const data = await response.json();
    panel.actions = Array.isArray(data.actions) ? data.actions : [];
    panel.actionGroups = Array.isArray(data.action_groups) ? data.action_groups : [];
    if (!panel.loaded) return;

    const layout = panel.actions.map((action) => action.id + ":" + action.group).join("|") +
      "||" + panel.actionGroups.map((group) => group.id).join(",");
    if (layout !== panel.actionLayout) {
      panel.actionLayout = layout;
      renderPanel();
    } else {
      applyActionState();
    }
  } catch (_) {
    // Keep the last known state on a transient failure.
  }
}

function startActionPolling() {
  if (panel.actionTimer) return;
  panel.actionTimer = setInterval(loadActions, CONFIG.ACTION_POLL_MS);
}

function stopActionPolling() {
  if (!panel.actionTimer) return;
  clearInterval(panel.actionTimer);
  panel.actionTimer = 0;
}

async function loadParams(quiet) {
  if (panel.loading) return;
  panel.loading = true;
  if (!quiet) setPanelStatus(t("Loading parameters…"), "loading");
  try {
    const response = await fetch("/api/params", { cache: "no-store" });
    if (!response.ok) throw new Error("HTTP " + response.status);
    const data = await response.json();
    panel.groups = Array.isArray(data.groups) ? data.groups : [];
    panel.items = Array.isArray(data.params) ? data.params : [];
    panel.loaded = true;
    await loadActions();
    setPanelStatus("", "");
    renderPanel();
  } catch (error) {
    setPanelStatus(t("Failed to load parameters: {error}", { error: error.message || error }), "error");
  } finally {
    panel.loading = false;
  }
}

function openSettings() {
  closeSidebar();
  els.settingsPanel.classList.remove("hidden");
  els.settingsPanel.setAttribute("aria-hidden", "false");
  revealToolbar();
  startActionPolling();
  if (!_streamCfgLoaded) {
    loadStreamConfig().then(() => {
      if (!els.settingsPanel.classList.contains("hidden")) renderPanel();
    });
  }
  if (!panel.loaded) loadParams(false);
  else {
    loadActions();
    renderPanel();
  }
}

function closeSettings() {
  els.settingsPanel.classList.add("hidden");
  els.settingsPanel.setAttribute("aria-hidden", "true");
  stopActionPolling();
  revealToolbar();
}

els.settingsBtn.addEventListener("click", openSettings);
els.settingsClose.addEventListener("click", closeSettings);
els.settingsSearch.addEventListener("input", () => {
  panel.query = els.settingsSearch.value;
  renderPanel();
});
els.settingsFilter.addEventListener("change", () => {
  panel.filter = els.settingsFilter.value;
  renderPanel();
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (els.actionDialog && !els.actionDialog.classList.contains("hidden")) {
    hideActionDialog();
    return;
  }
  if (!els.settingsPanel.classList.contains("hidden")) {
    closeSettings();
    return;
  }
  closeSidebar();
});

initI18n().finally(() => {
  if (window.OnroadHud) {
    onroadHud = window.OnroadHud.create(els.modelOverlay, els.video);
    if (onroadHud) onroadHud.start();
  }
  setStatus("connecting", "warn");
  connect();
  pollState();
  pollModel();
  pollHealth();
});
