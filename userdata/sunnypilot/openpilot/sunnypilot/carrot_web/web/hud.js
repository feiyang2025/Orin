"use strict";

// ---------------------------------------------------------------------------
// Onroad HUD, ported from the raylib on-device renderers.
//
// The device composes the onroad view at a 2160x1080 UI: a 30 px border, then a
// content rect that every widget positions itself inside. This file reproduces
// that layout in a canvas over the video. Only the geometry source changed
// (camera pixels instead of Vulkan pixels); the drawing constants are the ones
// from `openpilot/selfdrive/ui/{,sunnypilot/}onroad/`.
//
// A skin is a palette plus a few drawing preferences; the layout stays the
// same, which is exactly how the on-device HUD works.
// ---------------------------------------------------------------------------
(() => {
  const UI_W = 2160;
  const UI_H = 1080;
  const UI_BORDER = 30;
  // Widget constants are relative to the content rect (2160-60 x 1080-60).
  const REF_W = UI_W - 2 * UI_BORDER;
  const REF_H = UI_H - 2 * UI_BORDER;

  const SET_SPEED_NA = 255;
  const KM_TO_MILE = 0.621371;
  const MS_TO_KPH = 3.6;
  const MS_TO_MPH = 2.23694;
  const METER_TO_FOOT = 3.28084;
  const METER_TO_MILE = 0.000621371;

  // system/ui/lib/application.py patches draw_text_ex and measure_text_cached so
  // the pixel sizes the renderers pass match the old Qt UI.  Every text call in
  // the renderers goes through that, so every size here is scaled the same way.
  const FONT_SCALE = 1.16;

  // The textures circular_alerts.py, turn_signal.py and blind_spot_indicators.py
  // draw; the server maps these names onto openpilot's asset directories.
  const HUD_ICONS = {
    greenLight: "/assets/green_light.png",
    leadDepart: "/assets/lead_depart.png",
    turnSignal: "/assets/turn_signal_left.png",
    blindSpot: "/assets/blind_spot_left.png",
    // gen_cockpit_assets.py: the car top view and the status / navigation glyphs.
    carTop: "/assets/car_top.svg",
    wifi: "/assets/ic_wifi.svg",
    cell: "/assets/ic_cell.svg",
    sat: "/assets/ic_sat.svg",
    thermo: "/assets/ic_thermo.svg",
    volt: "/assets/ic_volt.svg",
    turnLeft: "/assets/ic_turn_left.svg",
    turnRight: "/assets/ic_turn_right.svg",
  };

  // Constants carried over from model_renderer.py and augmented_road_view.py.
  const CLIP_MARGIN = 500;
  const MODEL_TTL_MS = 1200;
  const RAINBOW_SEGMENTS = 8;
  const RAINBOW_SPEED = 50.0;
  const RAINBOW_ALPHA = 0.8;
  const RAINBOW_FADE = 0.3;
  const FADE_HEIGHT = 0.3;
  const FADE_BANDS = [[0.0, 0.4, 0, 20], [0.4, 0.75, 20, 110], [0.75, 1.0, 110, 210]];
  const FADE_RC = 0.1;

  // mici/onroad/torque_bar.py
  const TORQUE_RC = 0.1;
  const TORQUE_ANGLE_SPAN = 12.7 * Math.PI / 180;

  // mici/onroad/alert_renderer.py: the blink rate a Mazda heartbeat signal blinks at
  const TURN_SIGNAL_BLINK = 1 / (80 / 60);

  // Cockpit layout, in the device's reference pixels.
  const COCKPIT_BAR = 84;
  const COCKPIT_TOP = COCKPIT_BAR + 24;
  const COCKPIT_MARGIN = 40;
  const COCKPIT_WIDTH = 440;
  // The left card carries the cluster, and its row is the tightest fit of the
  // layout, so it is the narrower of the two; the right card keeps the width its
  // two-column trip block needs.
  const COCKPIT_WIDTH_LEFT = 400;
  const COCKPIT_LEFT = COCKPIT_MARGIN;
  const COCKPIT_PAD = 26;
  const COCKPIT_GAP = 22;
  const COCKPIT_RADIUS = 0.16;
  // The status border is a band half inside and half outside the content rect, so
  // bar text starts a border's width plus a margin in from it.
  const COCKPIT_EDGE = UI_BORDER + 22;
  // The navigation instruction and the lane guidance are not drawn yet, but the
  // gap between the two cards is theirs. The curve banner is the first occupant
  // of the navigation band; the band under it is kept clear for lane guidance so
  // neither widget has to be squeezed in later.
  const COCKPIT_GUIDE_LEFT = COCKPIT_LEFT + COCKPIT_WIDTH_LEFT + COCKPIT_GAP;
  // The narrowest window in which both cards still fit side by side. The HUD
  // scales with the window height; if the window is narrower than this, the
  // width takes over and the extra height is left to the letterbox.
  const MIN_UI_WIDTH = 2 * UI_BORDER + 2 * COCKPIT_MARGIN + COCKPIT_WIDTH_LEFT + COCKPIT_WIDTH;
  const COCKPIT_GUIDE_TOP = COCKPIT_TOP;
  const COCKPIT_NAV_HEIGHT = 72;
  const COCKPIT_LANE_TOP = COCKPIT_GUIDE_TOP + COCKPIT_NAV_HEIGHT + 16;
  const COCKPIT_LANE_HEIGHT = 76;
  const COMPASS_POINTS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];

  // The floating cluster of the two modern skins, in the same reference pixels.
  // `glass` wraps it in a card; `minimal` draws it straight on the picture.
  const MODERN_MARGIN = 28;
  const MODERN_TOP = 26;
  const MODERN_CARD_WIDTH = 448;
  const MODERN_CARD_HEIGHT = 264;

  // SelfdriveState.Status -> the word the onroad UI uses for it.
  const STATUS_LABEL = {
    enabled: "Engaged",
    active: "Active",
    alert: "Alert",
    preEnabled: "Pre enabled",
    overriding: "Overriding",
    userDisable: "User disable",
    softDisable: "Soft disable",
    immediateDisable: "Immediate disable",
    terminal: "Error",
    engaged: "Engaged",
    lat_only: "Lane only",
    long_only: "Longitudinal only",
    override: "Overriding",
    disengaged: "Passive",
  };

  // selfdriveStateSP.mads.state, the lateral control state readout.
  const MADS_LABEL = {
    disabled: "Off",
    paused: "Paused",
    enabled: "Running",
    softDisabling: "Soft disable",
    overriding: "Overriding",
  };

  function compassName(bearing) {
    const index = Math.round(((bearing % 360) + 360) % 360 / 45) % 8;
    return COMPASS_POINTS[index];
  }

  const FONT_STACK = '"Inter", system-ui, -apple-system, "Segoe UI", "Carrot CJK", "Carrot Thai", Roboto, sans-serif';

  const SKINS = {
    sunnypilot: {
      font: FONT_STACK,
      engaged: "#80d8a6",
      disengaged: "#919b95",
      override: "#919b95",
      latOnly: "#00c8c8",
      longOnly: "#961ca8",
      white: "#ffffff",
      grey: "#a6a6a6",
      darkGrey: "#727272",
      border: {
        engaged: "#167f40",
        disengaged: "#122839",
        override: "#89928d",
        lat_only: "#00c8c8",
        long_only: "#961ca8",
      },
      headerAlpha: 114,
      borderRoundness: 0.12,
      path: [
        [0.0, "rgba(13, 248, 122, 0.40)"],
        [0.5, "rgba(114, 255, 92, 0.35)"],
        [1.0, "rgba(114, 255, 92, 0.0)"],
      ],
    },
    // The second look is not a palette swap: it arranges the same values in the
    // cockpit layout of the reference screenshots, with two information cards
    // beside the road. Everything it prints comes from the same HUD payload, so
    // a value the device never publishes hides its whole row instead of printing
    // a placeholder.
    "sunnypilot-onroad": {
      font: FONT_STACK,
      cockpit: true,
      engaged: "#80d8a6",
      disengaged: "#919b95",
      override: "#919b95",
      latOnly: "#00c8c8",
      longOnly: "#961ca8",
      white: "#ffffff",
      grey: "#a6a6a6",
      darkGrey: "#727272",
      border: {
        engaged: "#167f40",
        disengaged: "#122839",
        override: "#89928d",
        lat_only: "#00c8c8",
        long_only: "#961ca8",
      },
      headerAlpha: 150,
      borderRoundness: 0.12,
      // Measured off the reference tongue: an aqua band, strongest in the middle of
      // the frame and gone at the horizon. The stock skin's green wash and its hue
      // ramps are stock-skin features, so this skin paints the path from here.
      path: [
        [0.0, "rgba(52, 196, 200, 0.40)"],
        [0.35, "rgba(96, 224, 226, 0.50)"],
        [1.0, "rgba(96, 224, 226, 0.0)"],
      ],
      panel: "rgba(10, 14, 20, 0.80)",
      panelBorder: "rgba(255, 255, 255, 0.14)",
      divider: "rgba(255, 255, 255, 0.12)",
      muted: "rgba(255, 255, 255, 0.62)",
      accent: "#5ac8fa",
    },
    // The two "modern" looks are not palette swaps either: they drop the card
    // grid and float one cluster over the road. `minimal` keeps the speed,
    // limit and steering readout directly on the picture; `glass` puts the same
    // cluster inside a frosted card and turns the accent cyan. Both share the
    // top status pill, the telemetry strip and the lead brackets below.
    "sunnypilot-minimal": {
      font: FONT_STACK,
      modern: true,
      glass: false,
      engaged: "#3ee08a",
      disengaged: "#93a1aa",
      override: "#f0b429",
      latOnly: "#25d8c6",
      longOnly: "#b06bd6",
      white: "#ffffff",
      grey: "#c9d4dc",
      darkGrey: "#6e7a84",
      border: {
        engaged: "#131f1a",
        disengaged: "#0b0e10",
        override: "#221d12",
        lat_only: "#0a211f",
        long_only: "#1a1320",
      },
      headerAlpha: 0,
      borderRoundness: 0.02,
      path: [
        [0.0, "rgba(28, 232, 178, 0.48)"],
        [0.42, "rgba(86, 247, 220, 0.42)"],
        [1.0, "rgba(86, 247, 220, 0.0)"],
      ],
      pathOutline: "rgba(92, 255, 222, 0.50)",
      pathOutlineWidth: 3,
      chevron: { count: 5, color: "rgba(210, 255, 247, 0.94)", width: 9, half: 0.26, back: 1.70 },
      leadColor: "#ffb547",
      panel: "rgba(12, 20, 24, 0.78)",
      panelBorder: "rgba(255, 255, 255, 0.12)",
      divider: "rgba(255, 255, 255, 0.10)",
      muted: "rgba(255, 255, 255, 0.68)",
      accent: "#3ee08a",
      unitColor: "#dfe9ef",
      setText: "#f2f8ff",
      setBorder: "rgba(168, 208, 255, 0.55)",
      setFillTop: "#3f8cff",
      setFillBottom: "#1c55c8",
      pillBg: "rgba(10, 30, 24, 0.60)",
      pillBorder: "rgba(94, 230, 160, 0.40)",
      telemetry: "rgba(248, 251, 253, 0.94)",
    },
    "sunnypilot-glass": {
      font: FONT_STACK,
      modern: true,
      glass: true,
      engaged: "#4be0a0",
      disengaged: "#93a1aa",
      override: "#f0b429",
      latOnly: "#25d8c6",
      longOnly: "#b06bd6",
      white: "#ffffff",
      grey: "#c9d4dc",
      darkGrey: "#6e7a84",
      border: {
        engaged: "#13201b",
        disengaged: "#0b0e10",
        override: "#221d12",
        lat_only: "#0a211f",
        long_only: "#1a1320",
      },
      headerAlpha: 0,
      borderRoundness: 0.02,
      path: [
        [0.0, "rgba(46, 208, 231, 0.42)"],
        [0.42, "rgba(106, 238, 249, 0.46)"],
        [1.0, "rgba(106, 238, 249, 0.0)"],
      ],
      pathOutline: "rgba(134, 244, 255, 0.70)",
      pathOutlineWidth: 3.5,
      chevron: { count: 5, color: "rgba(220, 253, 255, 0.92)", width: 7, half: 0.22, back: 1.55 },
      leadColor: "#8ceef8",
      panel: "rgba(16, 25, 33, 0.78)",
      panelBorder: "rgba(255, 255, 255, 0.14)",
      divider: "rgba(255, 255, 255, 0.12)",
      muted: "rgba(255, 255, 255, 0.64)",
      accent: "#5ac8fa",
      unitColor: "#8fdcf0",
      setText: "#f2f8ff",
      setBorder: "rgba(88, 160, 255, 0.90)",
      setFillTop: "rgba(20, 44, 84, 0.72)",
      setFillBottom: "rgba(10, 24, 50, 0.72)",
      pillBg: "rgba(8, 24, 30, 0.74)",
      pillBorder: "rgba(120, 220, 245, 0.30)",
      telemetry: "rgba(248, 251, 253, 0.94)",
    },
    "sunnypilot-arc": {
      font: FONT_STACK,
      arc: true,
      engaged: "#38d694",
      disengaged: "#94a3b8",
      override: "#f5b041",
      latOnly: "#29d3e6",
      longOnly: "#a855f7",
      white: "#f8fafc",
      grey: "#cbd5e1",
      darkGrey: "#64748b",
      border: {
        engaged: "#0f2e24",
        disengaged: "#0b1220",
        override: "#2b1f0d",
        lat_only: "#0c2832",
        long_only: "#201334",
      },
      headerAlpha: 0,
      borderRoundness: 0.04,
      path: [
        [0.0, "rgba(139, 92, 246, 0.56)"],
        [0.42, "rgba(124, 96, 255, 0.44)"],
        [1.0, "rgba(110, 130, 255, 0.0)"],
      ],
      pathOutline: "rgba(147, 197, 253, 0.45)",
      pathOutlineWidth: 2.5,
      panel: "rgba(11, 22, 36, 0.80)",
      panelBorder: "rgba(160, 200, 255, 0.22)",
      divider: "rgba(255, 255, 255, 0.14)",
      muted: "rgba(214, 226, 240, 0.68)",
      accent: "#38bdf8",
    },
  };

  function tr(text) {
    try {
      return window.carrotTranslate ? window.carrotTranslate(text) : text;
    } catch (_) {
      return text;
    }
  }

  function num(value, fallback = 0) {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
  }

  // A reading that rounds to zero must not print as "-0.0" or "-0.00 G".
  function fixed(value, digits) {
    const text = value.toFixed(digits);
    return /^-0(\.0+)?$/.test(text) ? text.slice(1) : text;
  }

  // AlertSize as cereal sends it, and as the JSON payload already spells it.
  function alertSize(alert) {
    const aliases = { 0: "none", 1: "small", 2: "mid", 3: "full" };
    return typeof alert.size === "number" ? (aliases[alert.size] || "none") : (alert.size || "none");
  }

  function clamp(value, low, high) {
    return Math.min(high, Math.max(low, value));
  }

  function rgba(hex, alpha) {
    const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
    if (!m) return `rgba(255,255,255,${alpha})`;
    const n = parseInt(m[1], 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
  }

  // np.interp over the two-point break tables the renderers use: clamped at both ends.
  function interp(value, x0, x1, y0, y1) {
    if (value <= x0) return y0;
    if (value >= x1) return y1;
    return y0 + (value - x0) * (y1 - y0) / (x1 - x0);
  }

  // blend_colors() blends in HSV along the shortest hue path and lerps alpha.
  function rgbToHsv(r, g, b) {
    const max = Math.max(r, g, b);
    const min = Math.min(r, g, b);
    const delta = max - min;
    let hue = 0;
    if (delta) {
      if (max === r) hue = 60 * ((g - b) / delta);
      else if (max === g) hue = 60 * ((b - r) / delta + 2);
      else hue = 60 * ((r - g) / delta + 4);
    }
    return [(hue + 360) % 360, max ? delta / max : 0, max / 255];
  }

  function hsvToRgb(hue, saturation, value) {
    const chroma = value * saturation;
    const x = chroma * (1 - Math.abs(((hue / 60) % 2) - 1));
    const m = value - chroma;
    const sector = Math.floor((((hue % 360) + 360) % 360) / 60) % 6;
    const rgb = [[chroma, x, 0], [x, chroma, 0], [0, chroma, x],
                 [0, x, chroma], [x, 0, chroma], [chroma, 0, x]][sector];
    return [(rgb[0] + m) * 255, (rgb[1] + m) * 255, (rgb[2] + m) * 255];
  }

  function blendColors(a, b, amount) {
    const f = clamp(amount, 0, 1);
    const [h0, s0, v0] = rgbToHsv(a[0], a[1], a[2]);
    const [h1, s1, v1] = rgbToHsv(b[0], b[1], b[2]);
    const delta = ((h1 - h0 + 180) % 360) - 180;
    const rgb = hsvToRgb(h0 + f * delta, s0 + f * (s1 - s0), v0 + f * (v1 - v0));
    return [rgb[0], rgb[1], rgb[2], a[3] + f * (b[3] - a[3])];
  }

  function rgbaColor(color) {
    return `rgba(${Math.round(color[0])},${Math.round(color[1])},${Math.round(color[2])},${(color[3] / 255).toFixed(3)})`;
  }

  function statusColor(skin, status) {
    if (status === "engaged") return skin.engaged;
    if (status === "lat_only") return skin.latOnly;
    if (status === "long_only") return skin.longOnly;
    if (status === "override") return skin.override;
    return skin.disengaged;
  }

  function wrapText(ctx, text, maxWidth) {
    const paragraphs = String(text || "").split("\n");
    const lines = [];
    for (const paragraph of paragraphs) {
      const words = paragraph.split(/\s+/).filter(Boolean);
      if (!words.length) {
        lines.push("");
        continue;
      }
      let line = words[0];
      for (let i = 1; i < words.length; i += 1) {
        const candidate = `${line} ${words[i]}`;
        if (ctx.measureText(candidate).width <= maxWidth) {
          line = candidate;
        } else {
          lines.push(line);
          line = words[i];
        }
      }
      lines.push(line);
    }
    return lines;
  }

  class OnroadHud {
    constructor(canvas, video) {
      this.canvas = canvas;
      this.video = video || document.getElementById("video");
      this.ctx = canvas.getContext("2d");
      this.state = null;
      this.model = null;
      this.modelAt = 0;
      this.now = 0;
      this.prevNow = 0;
      this.dt = 1 / 60;
      this.frame = 0;
      this.raf = 0;

      this.ui = { x: 0, y: 0, w: 0, h: 0 };
      this.content = { x: 0, y: 0, w: 0, h: 0 };
      this.k = 1;
      // Road camera -> screen, the AR view's video transform.
      this.zoom = 1;
      this.frameW = 1928;
      this.frameH = 1208;
      this.tx = 0;
      this.ty = 0;
      this.videoBox = document.getElementById("videoClip");
      this.fadeAlpha = 0;
      this.leadAlpha = 0;
      this.e2eText = "";
      this.e2eIcon = null;
      this.icons = {};
      for (const [name, src] of Object.entries(HUD_ICONS)) {
        const image = new Image();
        image.src = src;
        this.icons[name] = image;
      }
      this.signalAlpha = { left: 0, right: 0 };
      this.signalTimer = { left: null, right: null };
      this.cornerBlind = { left: 0, right: 0 };

      this.torque = 0;
      this.barShown = 0;
      this.barEngaged = 0;
      this.accel = 0;
      this.fps = 0;
      this.e2eUntil = 0;
      this.standstillSeconds = 0;
      this.opPathBand = localStorage.getItem("spOpPathBand") || "0";
      this.arArrowOverlay = localStorage.getItem("spArArrowOverlay") !== "0";
      this.opBandOpacity = clamp(Number(localStorage.getItem("spOpBandOpacity") || 68) / 100, 0.1, 1.0);
      this.arArrowOpacity = clamp(Number(localStorage.getItem("spArArrowOpacity") || 95) / 100, 0.1, 1.0);
      this.navHint = null;

      this.loop = this.loop.bind(this);
    }

    skin() {
      const name = document.documentElement.dataset.skin || "sunnypilot";
      return SKINS[name] || SKINS.sunnypilot;
    }

    start() {
      if (this.raf) return;
      this.raf = requestAnimationFrame(this.loop);
    }

    setModel(data) {
      if (!data || !this.model || data.frameId == null || data.frameId !== this.model.frameId) {
        this.modelAt = performance.now();
      }
      this.model = data;
    }

    setState(data) {
      this.state = data;
    }

    setOpPathBand(band) {
      this.opPathBand = String(band) === "1" ? "1" : "0";
    }

    setArArrowOverlay(enabled) {
      this.arArrowOverlay = !!enabled;
    }

    setOpBandOpacity(pct) {
      this.opBandOpacity = clamp((Number(pct) || 68) / 100, 0.1, 1.0);
    }

    setArArrowOpacity(pct) {
      this.arArrowOpacity = clamp((Number(pct) || 95) / 100, 0.1, 1.0);
    }

    setNavHint(hint) {
      this.navHint = hint || null;
    }

    setLaneMatch(lm) {
      this.laneMatch = lm || null;
    }

    setNavBar(info) {
      this.navBar = info || null;
    }

    currentTurn() {
      const h = this.navHint;
      return this.arArrowOverlay && h && h.valid && h.symbol && h.guideAction !== 8 &&
        h.distM >= 0 && h.distM <= 300 && performance.now() < h.expires ? h : null;
    }

    loop(now) {
      this.now = now / 1000;
      // The device's animations are frame counted at its target fps; every one of
      // them is expressed here as a rate so a 60 Hz browser and a 30 Hz panel agree.
      this.dt = this.prevNow ? clamp(this.now - this.prevNow, 0.001, 0.1) : 1 / 60;
      this.prevNow = this.now;
      // Low-passed so the number in the cockpit status bar does not flicker.
      const instant = 1 / this.dt;
      this.fps = this.fps ? this.fps + (instant - this.fps) * 0.05 : instant;
      this.frame += 1;
      try {
        this.draw();
      } catch (error) {
        if (!this._logged) {
          this._logged = true;
          console.error("HUD render failed", error);
        }
      }
      this.raf = requestAnimationFrame(this.loop);
    }

    // -- layout --------------------------------------------------------------
    measure() {
      const rect = this.canvas.getBoundingClientRect();
      const width = Math.max(1, rect.width);
      const height = Math.max(1, rect.height);
      const dpr = window.devicePixelRatio || 1;
      const pixelWidth = Math.max(1, Math.round(width * dpr));
      const pixelHeight = Math.max(1, Math.round(height * dpr));
      if (this.canvas.width !== pixelWidth || this.canvas.height !== pixelHeight) {
        this.canvas.width = pixelWidth;
        this.canvas.height = pixelHeight;
      }
      const ctx = this.ctx;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);

      // The device draws its whole UI at 2160x1080. Instead of letterboxing that
      // fixed 2:1 panel into the browser, follow the window: the height sets the
      // scale, the border hugs the window's edge and the cockpit cards anchor to
      // the left/right edges, so the road view and the HUD fill the tab. A window
      // narrower than the two cards only scales by width, which is the one case
      // that still leaves a vertical bar.
      const scale = Math.min(height / UI_H, width / MIN_UI_WIDTH);
      this.k = scale;
      this.ui = { x: 0, y: 0, w: width, h: height };
      const border = UI_BORDER * scale;
      this.content = {
        x: border,
        y: border,
        w: Math.max(1, width - 2 * border),
        h: Math.max(1, height - 2 * border),
      };
      this.border = border;
      this.fitVideo();
    }

    // -- video crop ----------------------------------------------------------
    // CameraView draws the frame zoomed into the content rect and slides it
    // around the vanishing point (augmented_road_view._calc_frame_matrix). Doing
    // the same here is what makes the model overlay land on the road it predicts.
    fitVideo() {
      if (!this.videoBox) return;
      // Before the first model payload, fall back to the stream's own frame so the
      // picture still fills the content rect instead of letterboxing.
      const frame = (this.model && this.model.frame) ||
        (this.video && this.video.videoWidth ? { w: this.video.videoWidth, h: this.video.videoHeight } : null);
      if (!frame) return;
      const cw = num(frame.w, 1928);
      const ch = num(frame.h, 1208);
      const cx = num(frame.cx, cw / 2);
      const cy = num(frame.cy, ch / 2);
      // The renderers express the AR zoom in reference pixels, and one of those
      // is `this.k` CSS pixels here. Without multiplying by k a small window drew
      // the full 1928 px frame and showed only its middle; a phone in particular
      // looked like a tiny block of the camera.
      const nominal = num(frame.zoom, 1.1) * this.k;
      const cover = Math.max(this.content.w / cw, this.content.h / ch);
      const contain = Math.min(this.content.w / cw, this.content.h / ch);
      // Covering a portrait window would leave a thin horizontal strip of the
      // landscape camera, so show the whole width and letterbox top and bottom
      // there. Landscape windows keep the device's crop-to-fill behaviour.
      const zoom = this.content.h > this.content.w ? contain : Math.max(nominal, cover);
      const vp = Array.isArray(frame.vp) ? frame.vp : [cx, cy];
      const maxX = Math.max(0, cx * zoom - this.content.w / 2 - 5);
      const maxY = Math.max(0, cy * zoom - this.content.h / 2 - 5);
      const offX = clamp((vp[0] - cx) * zoom, -maxX, maxX);
      const offY = clamp((vp[1] - cy) * zoom, -maxY, maxY);

      this.zoom = zoom;
      this.frameW = cw;
      this.frameH = ch;
      this.tx = this.content.w / 2 + this.content.x - offX - cx * zoom;
      this.ty = this.content.h / 2 + this.content.y - offY - cy * zoom;

      const box = this.videoBox.style;
      box.left = `${this.content.x}px`;
      box.top = `${this.content.y}px`;
      box.width = `${this.content.w}px`;
      box.height = `${this.content.h}px`;
      for (const child of [this.video, document.getElementById("videoFallback")]) {
        if (!child) continue;
        child.style.left = `${this.tx - this.content.x}px`;
        child.style.top = `${this.ty - this.content.y}px`;
        child.style.width = `${cw * zoom}px`;
        child.style.height = `${ch * zoom}px`;
      }
    }

    // -- layout --------------------------------------------------------------
    x(value) {
      return this.content.x + value * this.k;
    }

    y(value) {
      return this.content.y + value * this.k;
    }

    cx() {
      return this.content.x + this.content.w / 2;
    }

    // Right card's left edge in reference pixels: always the content's right
    // margin minus its width, whatever the window's aspect ratio is.
    cockpitRight() {
      return this.content.w / this.k - COCKPIT_MARGIN - COCKPIT_WIDTH;
    }

    // -- text helpers --------------------------------------------------------
    font(size, weight = 600) {
      return `${weight} ${(size * FONT_SCALE * this.k).toFixed(2)}px ${this.skin().font}`;
    }

    text(value, x, y, size, color, weight = 600, align = "center", baseline = "middle") {
      const ctx = this.ctx;
      ctx.font = this.font(size, weight);
      ctx.fillStyle = color;
      ctx.textAlign = align;
      ctx.textBaseline = baseline;
      ctx.fillText(String(value), x, y);
    }

    lineText(value, x, y, size, color, weight, align = "center") {
      // raylib draws text from the top-left; use the top baseline to match the
      // y constants in the renderers.
      this.text(value, x, y, size, color, weight, align, "top");
    }

    roundedRect(x, y, w, h, roundness, fill, stroke, lineWidth) {
      const ctx = this.ctx;
      const radius = clamp(roundness, 0, 1) * Math.min(w, h) / 2;
      ctx.beginPath();
      ctx.moveTo(x + radius, y);
      ctx.arcTo(x + w, y, x + w, y + h, radius);
      ctx.arcTo(x + w, y + h, x, y + h, radius);
      ctx.arcTo(x, y + h, x, y, radius);
      ctx.arcTo(x, y, x + w, y, radius);
      ctx.closePath();
      if (fill) {
        ctx.fillStyle = fill;
        ctx.fill();
      }
      if (stroke) {
        ctx.lineWidth = lineWidth;
        ctx.strokeStyle = stroke;
        ctx.stroke();
      }
    }

    // -- main ----------------------------------------------------------------
    draw() {
      this.measure();
      const state = this.state;
      if (!state || !state.hud) {
        this.drawBorder("disengaged");
        return;
      }

      // AugmentedRoadView._render brackets the camera view, the model overlay and
      // the HUD in begin_scissor_mode, so nothing of them spills past the content
      // rect; the border is drawn once the scissor is off.
      const ctx = this.ctx;
      ctx.save();
      ctx.beginPath();
      ctx.rect(this.content.x, this.content.y, this.content.w, this.content.h);
      ctx.clip();
      const video = this.videoRect();
      if (video.w > 0 && video.h > 0) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(video.x, video.y, video.w, video.h);
        ctx.clip();
        this.drawModel();
        this.drawFade();
        const turn = this.currentTurn();
        if (turn && !this.skin().arc) this.drawArTurnBadge(turn);
        if (this.arArrowOverlay) this.drawArLaneGuidance(video, turn);
        ctx.restore();
      }
      this.drawHud(state.hud);
      ctx.restore();

      this.drawBorder(state.hud.status);
    }

    // -- camera overlays -----------------------------------------------------
    // model_renderer.py again, from the other side: points arrive in road camera
    // pixels, the AR view's transform maps them onto this window, and the clip
    // region, polygon assembly and gradients are the ones the panel uses.
    modelPoint(point) {
      return [this.zoom * point[0] + this.tx, this.zoom * point[1] + this.ty];
    }

    // The part of the camera picture actually visible inside the content rect.
    // On a landscape window the picture covers the rect, so this is the rect
    // itself; on a portrait window the letterboxed picture is shorter, and the
    // road overlays must stop at its edge instead of drawing on the bars.
    videoRect() {
      const right = Math.min(this.content.x + this.content.w, this.tx + this.frameW * this.zoom);
      const bottom = Math.min(this.content.y + this.content.h, this.ty + this.frameH * this.zoom);
      const x = Math.max(this.content.x, this.tx);
      const y = Math.max(this.content.y, this.ty);
      return { x, y, w: Math.max(0, right - x), h: Math.max(0, bottom - y) };
    }

    clipRegion() {
      const margin = CLIP_MARGIN * this.k;
      return {
        x: this.content.x - margin,
        y: this.content.y - margin,
        right: this.content.x + this.content.w + margin,
        bottom: this.content.y + this.content.h + margin,
      };
    }

    inside(rect, point) {
      return point[0] >= rect.x && point[0] <= rect.right && point[1] >= rect.y && point[1] <= rect.bottom;
    }

    // The half of _map_line_to_polygon that runs after projection: keep the pairs
    // the clip region still sees, drop the ones behind the camera, and for the
    // path only, cut the run that climbs back up over a hill.
    sides(left, right, allowInvert = true) {
      if (!left || !right) return null;
      const clip = this.clipRegion();
      const keptLeft = [];
      const keptRight = [];
      for (let i = 0; i < Math.min(left.length, right.length); i += 1) {
        if (!left[i] || !right[i]) continue;
        const a = this.modelPoint(left[i]);
        const b = this.modelPoint(right[i]);
        if (!this.inside(clip, a) || !this.inside(clip, b)) continue;
        keptLeft.push(a);
        keptRight.push(b);
      }
      if (keptLeft.length < 2) return null;
      if (allowInvert) return { left: keptLeft, right: keptRight };

      const leftOnHill = [];
      const rightOnHill = [];
      let lowest = Infinity;
      for (let i = 0; i < keptLeft.length; i += 1) {
        if (keptLeft[i][1] > lowest) continue;
        lowest = keptLeft[i][1];
        leftOnHill.push(keptLeft[i]);
        rightOnHill.push(keptRight[i]);
      }
      if (leftOnHill.length < 2) return null;
      return { left: leftOnHill, right: rightOnHill };
    }

    fillPolygon(band, style) {
      const polygon = band.left.concat(band.right.slice().reverse());
      if (polygon.length < 3) return;
      const ctx = this.ctx;
      ctx.beginPath();
      ctx.moveTo(polygon[0][0], polygon[0][1]);
      for (let i = 1; i < polygon.length; i += 1) ctx.lineTo(polygon[i][0], polygon[i][1]);
      ctx.closePath();
      ctx.fillStyle = style;
      ctx.fill();
    }

    // Gradient(start=(0,1), end=(0,0)) over the content rect: its t runs from the
    // bottom of the frame up, which is how the device's shaders measure it too.
    verticalGradient(stops) {
      const gradient = this.ctx.createLinearGradient(0, this.content.y + this.content.h, 0, this.content.y);
      for (const [stop, color] of stops) gradient.addColorStop(clamp(stop, 0, 1), color);
      return gradient;
    }

    // ModelRenderer._update_path_gradient: speeding up goes yellow, slowing down
    // red, and the band fades out as it reaches the horizon.
    accelGradient(edge) {
      const accel = (this.model && this.model.accelX) || [];
      const top = this.content.y;
      const bottom = top + this.content.h;
      const maxLen = Math.min(edge.length, accel.length);
      const stops = [];
      for (let i = 0; i < maxLen; i += 1) {
        const y = edge[i][1];
        if (y < top || y > bottom) continue;
        const point = 1 - (y - top) / this.content.h;
        const hue = clamp(60 + accel[i] * 35, 0, 120);
        const saturation = Math.min(Math.abs(accel[i] * 1.5), 1);
        const lightness = 0.95 - 0.33 * saturation;
        const alpha = 0.4 - 0.4 * clamp((point - 0.375) / 0.375, 0, 1);
        const color = `hsla(${hue.toFixed(1)}, ${(saturation * 100).toFixed(1)}%, ${(lightness * 100).toFixed(1)}%, ${alpha.toFixed(3)})`;
        stops.push([point, color]);
      }
      stops.sort((a, b) => a[0] - b[0]);
      return stops.length > 1 ? this.verticalGradient(stops) : null;
    }

    // RainbowPath: eight hue segments scrolling at 50 deg/s, thinning towards the horizon.
    rainbowGradient(alphaScale = 1.0) {
      const offset = (this.now * RAINBOW_SPEED) % 360;
      const stops = [];
      for (let i = 0; i < RAINBOW_SEGMENTS; i += 1) {
        const position = i / (RAINBOW_SEGMENTS - 1);
        const hue = (offset + position * 360) % 360;
        const alpha = RAINBOW_ALPHA * alphaScale * (1 - position * RAINBOW_FADE);
        stops.push([position, `hsla(${hue.toFixed(1)}, 90%, 60%, ${alpha.toFixed(2)})`]);
      }
      return this.verticalGradient(stops);
    }

    drawModel() {
      const data = this.model;
      if (!data || !data.ok || !data.path) return;
      if (performance.now() - this.modelAt > MODEL_TTL_MS) return;
      const hud = this.state ? this.state.hud : null;
      const skin = this.skin();

      // Lane lines, then road edges, then the band: ModelRenderer._render's order.
      for (const lane of data.laneLines || []) {
        const band = this.sides(lane.left, lane.right);
        const alpha = clamp(num(lane.prob), 0, 0.7);
        if (band && alpha > 0.02) this.fillPolygon(band, `rgba(255,255,255,${alpha.toFixed(3)})`);
      }
      for (const edge of data.roadEdges || []) {
        const band = this.sides(edge.left, edge.right);
        const alpha = clamp(1 - num(edge.std), 0, 1);
        if (band && alpha > 0.02) this.fillPolygon(band, `rgba(255,0,0,${alpha.toFixed(3)})`);
      }

      const path = this.sides(data.path.left, data.path.right, false);
      if (path) {
        const toggles = (hud && hud.toggles) || {};
        const isRainbow = this.opPathBand === "1";
        const arOn = !!this.arArrowOverlay;
        const nearTurn = !!this.currentTurn();
        const bandAlpha = clamp(this.opBandOpacity || 0.68, 0.1, 1.0);

        // Layer 2: Base trajectory band (Default teal/skin OR Tesla Rainbow), scaled by OPBandOpacity
        this.ctx.save();
        this.ctx.globalAlpha = bandAlpha;
        if (nearTurn) {
          // Subtly dimmed dark emerald-amber band so yellow turn guidance takes clear focus
          this.fillPolygon(path, this.verticalGradient([
            [0.0, "rgba(206, 150, 45, 0.75)"],
            [0.36, "rgba(11, 79, 75, 0.72)"],
            [0.85, "rgba(12, 73, 66, 0.46)"],
            [1.0, "rgba(16, 100, 82, 0.00)"],
          ]));
          this.strokePath(path, { pathOutline: "rgba(253, 224, 71, 0.85)", pathOutlineWidth: 5.5 });
        } else if (isRainbow) {
          this.fillPolygon(path, this.rainbowGradient(1.0));
          this.strokePath(path, { pathOutline: "rgba(255, 255, 255, 0.55)", pathOutlineWidth: 2.0 });
        } else if (arOn) {
          // Classic teal-green glowing AR base band
          this.fillPolygon(path, this.verticalGradient([
            [0.0, "rgba(16, 224, 170, 0.62)"],
            [0.38, "rgba(34, 211, 238, 0.38)"],
            [0.85, "rgba(34, 211, 238, 0.07)"],
            [1.0, "rgba(34, 211, 238, 0.00)"],
          ]));
          this.strokePath(path, { pathOutline: "rgba(110, 255, 226, 0.78)", pathOutlineWidth: 2.8 });
        } else {
          // Pure stock/skin default band when AR overlay is off
          let style;
          if (skin.modern || skin.cockpit || skin.arc) {
            style = this.verticalGradient(skin.path);
          } else if (toggles.rainbowPath && data.lateralActive) {
            style = this.rainbowGradient();
          } else if (data.longControl) {
            style = this.accelGradient(path.left) || "rgba(255,255,255,0.12)";
          } else {
            style = this.verticalGradient(skin.path);
          }
          this.fillPolygon(path, style);
          if (skin.arc) {
            this.strokePath(path, skin);
          } else if (skin.modern) {
            this.strokePath(path, skin);
            this.drawPathChevrons(path.left, path.right, skin);
          } else if (skin.cockpit) {
            this.drawPathChevrons(path.left, path.right);
          }
        }
        this.ctx.restore();

        // Layer 3: Independent AR flowing centerline chevron overlay + floating turn badge
        if (arOn) {
          if (!nearTurn && data.arRoute && data.arRoute.length >= 3) {
            const ctx = this.ctx;
            ctx.save();
            ctx.beginPath();
            data.arRoute.forEach((p,i) => {
              const [x,y] = this.modelPoint(p);
              if (i) ctx.lineTo(x,y);
              else ctx.moveTo(x,y);
            });
            ctx.strokeStyle = "#092b35";
            ctx.lineWidth = 6 * this.k;
            ctx.stroke();
            ctx.strokeStyle = "#61ebff";
            ctx.lineWidth = 3 * this.k;
            ctx.stroke();
            ctx.restore();
          }
          const hint = this.currentTurn();
          if (hint && hint.distM <= 65) {
            // Only mark the contiguous model/route overlap verified by route_overlay.
            // No yellow arrows continuing straight through an unconfirmed junction.
            const route = (data.arRoute || []).map(p => this.modelPoint(p));
            const hit = path.left.map(([x,y],i) => route.some(([u,v]) =>
              Math.hypot((x+path.right[i][0])/2-u,(y+path.right[i][1])/2-v) < this.k));
            const start = hit.indexOf(true);
            if (start >= 0) {
              const end = hit.indexOf(false,start);
              const stop = end < 0 ? hit.length : end;
              const left=path.left.slice(start,stop), right=path.right.slice(start,stop);
              this.drawArFlowChevrons(left,right,true,isRainbow,this.floatingTurn(left,right,hint));
            }
          } else {
            this.drawArFlowChevrons(path.left, path.right, nearTurn, isRainbow);
          }
        }
      }

      // render_lead_indicator: chevrons are a longitudinal-control feature.
      if (skin.modern) {
        if (data.longControl) this.drawModernLeads(data);
      } else if (data.longControl) {
        this.drawLeads(data);
      }
      this.drawObstacles(hud);
    }

    drawObstacles(hud) {
      const obs = hud && Array.isArray(hud.obstacles) ? hud.obstacles : [];
      if (!obs.length) return;
      const ctx = this.ctx;
      const r = this.content;
      if (!r || !r.w || !r.h) return;
      ctx.save();
      for (const o of obs) {
        if (!o.box || o.box.length !== 4) continue;
        const x1 = r.x + o.box[0] * r.w;
        const y1 = r.y + o.box[1] * r.h;
        const bw = (o.box[2] - o.box[0]) * r.w;
        const bh = (o.box[3] - o.box[1]) * r.h;
        if (bw < 6 || bh < 6) continue;
        const danger = !!o.inLane;
        const color = danger ? "#ef4444" : "#f59e0b";
        ctx.strokeStyle = color;
        ctx.lineWidth = (danger ? 3.0 : 2.0) * this.k;
        ctx.strokeRect(x1, y1, bw, bh);
        const tag = `${o.label || o.cls} ${Number(o.dRel || 0).toFixed(1)}m`;
        ctx.font = `600 ${Math.max(12, Math.round(13 * this.k))}px -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif`;
        const tw = ctx.measureText(tag).width + 10 * this.k;
        const th = 20 * this.k;
        const ty = Math.max(r.y + 2, y1 - th - 2);
        ctx.fillStyle = danger ? "rgba(220, 38, 38, 0.88)" : "rgba(180, 83, 9, 0.84)";
        ctx.fillRect(x1, ty, tw, th);
        ctx.fillStyle = "#ffffff";
        ctx.textBaseline = "middle";
        ctx.fillText(tag, x1 + 5 * this.k, ty + th / 2);
      }
      const leadObs = hud.inLaneObstacle;
      if (leadObs) {
        const msg = `⚠ 前方本车道障碍: ${leadObs.label || leadObs.cls} ${Number(leadObs.dRel || 0).toFixed(1)}m`;
        ctx.font = `700 ${Math.max(14, Math.round(16 * this.k))}px -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif`;
        const mw = ctx.measureText(msg).width + 28 * this.k;
        const mh = 32 * this.k;
        const mx = r.x + (r.w - mw) / 2;
        const my = r.y + 18 * this.k;
        ctx.fillStyle = "rgba(185, 28, 28, 0.90)";
        ctx.beginPath();
        ctx.roundRect ? ctx.roundRect(mx, my, mw, mh, 10 * this.k) : ctx.rect(mx, my, mw, mh);
        ctx.fill();
        ctx.strokeStyle = "#fca5a5";
        ctx.lineWidth = 1.5 * this.k;
        ctx.stroke();
        ctx.fillStyle = "#ffffff";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(msg, r.x + r.w / 2, my + mh / 2);
      }
      ctx.restore();
    }

    // Measure in screen pixels after projection. Never stretch an arrow through
    // a bend or snap multiple arrows to the same sparse model vertex.
    flowGeometry(left, right, turn=null) {
      const k = this.k, pts = [];
      let total = 0;
      for (let i = 0; i < Math.min(left.length, right.length); i++) {
        const a = left[i], b = right[i];
        if (!a || !b || ![...a, ...b].every(Number.isFinite)) break;
        const x = (a[0]+b[0])/2, y = (a[1]+b[1])/2;
        const prev = pts[pts.length-1];
        if (prev) {
          const ds = Math.hypot(x-prev.x, y-prev.y);
          if (ds < .1) continue;
          total += ds;
        }
        pts.push({x, y, s:total, dx:b[0]-a[0], dy:b[1]-a[1]});
      }
      if (total < 65*k) return [];
      const sample = s => {
        let i = 1;
        while (i < pts.length-1 && pts[i].s < s) i++;
        const a = pts[i-1], b = pts[i], t = clamp((s-a.s)/(b.s-a.s), 0, 1);
        return ['x','y','dx','dy'].map(key => a[key]+t*(b[key]-a[key]));
      };
      const polygon = pts.map(p=>[p.x-p.dx/2,p.y-p.dy/2]).concat(pts.map(p=>[p.x+p.dx/2,p.y+p.dy/2]).reverse());
      function inside(x,y) {
        let hit = false;
        for (let i=0,j=polygon.length-1; i<polygon.length; j=i++) {
          const [a,b] = polygon[i], [c,d] = polygon[j];
          if ((b>y)!==(d>y) && x < (c-a)*(y-b)/(d-b)+a) hit=!hit;
        }
        return hit;
      }
      // Variable screen spacing, continuous phase even through sparse sections.
      let distance = 0;
      pts[0].phase = 0;
      // A single arc-length phase drives both ground and elevated chevrons.
      // Blend height, pitch, angle and shape over several arrow intervals.
      const smooth = t => { t=clamp(t,0,1); return t*t*(3-2*t); };
      const liftAt = s => {
        if (!turn) return 0;
        const [x,y]=sample(Math.max(0,s-40*k)), [u,v]=sample(Math.min(total,s+40*k));
        const alignment=turn.sign*(u-x)/Math.max(1,Math.hypot(u-x,v-y));
        return smooth((alignment-.16)/.73)*smooth((s-total+405*k)/(265*k));
      };
      const pitch = p => {
        const ground=clamp(.19*Math.hypot(p.dx,p.dy)+16*k,36*k,136*k);
        const t=liftAt(p.s);
        return ground+(68*k-ground)*t-40*k*t*(1-t);
      };
      for (let i=1; i<pts.length; i++) {
        const a=pts[i-1], b=pts[i];
        distance += 2*(b.s-a.s)/(pitch(a)+pitch(b));
        b.phase = distance;
      }
      const arrows = [];
      for (let q = (this.now * 1.08) % 1; q < distance && q < 40; q++) {
        let j=1;
        while (j<pts.length-1 && pts[j].phase<q) j++;
        const a=pts[j-1], b=pts[j];
        const s=a.s+(q-a.phase)*(b.s-a.s)/(b.phase-a.phase);
        if (s < 20*k || total-s < 6*k) continue;
        const [mx,my] = sample(s);
        const [ax,ay] = sample(Math.max(0,s-24*k)), [bx,by] = sample(Math.min(total,s+32*k));
        const len = Math.hypot(bx-ax, by-ay);
        if (len < 24*k) continue;
        const ux = (bx-ax)/len, uy = (by-ay)/len;
        // At hairpins a secant across the apex can point off the road.
        if ((mx-ax)*(bx-mx)+(my-ay)*(by-my) < 0) continue;
        const [,,dx,dy] = sample(s-19*k);
        const width = Math.abs(dx*uy-dy*ux);
        const half = clamp(width*.19, 15*k, 118*k);
        const lift=liftAt(s);
        if (lift>0) {
          const angle=Math.atan2(ux,-uy);
          const heading=angle+(turn.sign*Math.PI/2-angle)*lift*lift;
          const tx=Math.sin(heading), ty=-Math.cos(heading);
          const h=half+(32*k-half)*lift;
          const y=my-54*k*lift;
          const x=mx;
          if (turn.blocked(x,y)) continue;
          const fade=smooth((total-s-6*k)/(38*k))*smooth((s-20*k)/(32*k));
          const back=h*(.36+.35875*lift), lw=h*(.32+.33625*lift);
          if (arrows.some(a=>Math.hypot(a.mx-x,a.my-y)<.76*Math.max(h,a.half)+5*k)) continue;
          arrows.push({mx:x,my:y,ux:tx,uy:ty,half:h,back,lw,fade,lift});
          continue;
        }
        const back = half*.36, lw = half*.32;
        if (s < back+lw+2*k) continue;
        const room = width/2 - half - 2*k;
        const video=this.content && this.videoRect();
        if (video && (my-uy*(back+lw)+Math.abs(ux)*half > video.y+video.h-2*k)) continue;
        if (room<=0 || arrows.some(p=>Math.hypot(p.mx-mx,p.my-my) < .76*Math.max(half,p.half)+5*k)) continue;
        // Keep the entire solid chevron inside the visible road ribbon.
        const fits = (u,v) => inside(mx-ux*v-uy*u,my-uy*v+ux*u);
        if (![1,-1].every(sign => fits(sign*(half+1*k),back+lw) &&
            fits(sign*half,back) && fits(sign*half*.5,back*.5+lw))) continue;
        const fade = clamp(Math.min(room/(8*k), (s-back-lw)/(22*k), ((total-s)/k-6)/29),0,1);
        arrows.push({mx,my,ux,uy,half,back,lw,fade});
      }
      return arrows;
    }

    // A floating sign describes the maneuver, never an extrapolated lane.
    // Sample only the matched portion of a left/right turn, from far to near.
    floatingTurn(left,right,hint) {
      const sign=hint.guideAction===1 ? -1 : hint.guideAction===2 ? 1 : 0;
      const k=this.k, v=this.videoRect(), anchor=this.turnAnchor(hint);
      if (!sign || !anchor || hint.distM<6 || hint.distM>65 || left.length<3) return null;
      const centers=left.map(([x,y],i)=>[(x+right[i][0])/2,(y+right[i][1])/2]);
      const [ex,ey]=centers[centers.length-1];
      if (Math.hypot(ex-anchor[0],ey-anchor[1])>100*k) return null;
      const box=this.turnBadgeBox(hint);
      const obstacles=this.state?.hud?.obstacles || [];
      const blocked=(x,y)=>{
        if (x<v.x+36*k || x>v.x+v.w-36*k || y<v.y+50*k || y>v.y+v.h-70*k) return true;
        if (Math.abs(x-box.ax)<box.bw/2+36*k && Math.abs(y-box.ay)<box.bh/2+40*k) return true;
        if (y<v.y+365*k && Math.abs(x-this.cx())<145*k) return true;
        if (y<v.y+325*k && x<v.x+540*k) return true;
        if ((this.model.leads||[]).some(l=>{
          if (!l.point) return false;
          const [a,b]=this.modelPoint(l.point);
          return Math.abs(a-x)<142*k && Math.abs(b-y)<170*k;
        })) return true;
        return obstacles.some(o=>{
          if (!o.box || o.box.length!==4) return false;
          const [x1,y1,x2,y2]=o.box, r=this.content;
          return x>r.x+x1*r.w-36*k && x<r.x+x2*r.w+36*k &&
            y>r.y+y1*r.h-40*k && y<r.y+y2*r.h+40*k;
        });
      };
      return {sign,blocked};
    }

    displayArrows(left,right,turn) {
      return this.flowGeometry(left,right,turn);
    }

    drawArFlowChevrons(left, right, nearTurn, onRainbow, lifted=null) {
      const ctx = this.ctx;
      for (const {mx,my,ux,uy,half,back,lw,fade,lift} of this.displayArrows(left,right,lifted)) {
        ctx.save();
        ctx.translate(mx,my);
        if (lift) {
          ctx.save();
          ctx.translate(0,54*this.k*lift);
          ctx.scale(1,.30);
          const glow=ctx.createRadialGradient(0,0,0,0,0,half);
          glow.addColorStop(0,"rgba(255,211,80,.38)");
          glow.addColorStop(1,"rgba(255,211,80,0)");
          ctx.globalAlpha=fade*lift*this.arArrowOpacity;
          ctx.fillStyle=glow;
          ctx.fillRect(-half,-half,2*half,2*half);
          ctx.restore();
          ctx.translate(ux*.6875*half*lift,uy*.6875*half*lift);
        }
        ctx.rotate(Math.atan2(ux,-uy));
        ctx.globalAlpha = fade * clamp(this.arArrowOpacity || .95,.1,1);
        ctx.beginPath();
        ctx.moveTo(0,0);
        ctx.lineTo(half*.92,back);
        ctx.lineTo(half,back+lw);
        ctx.lineTo(0,lw);
        ctx.lineTo(-half,back+lw);
        ctx.lineTo(-half*.92,back);
        ctx.closePath();
        const fill=ctx.createLinearGradient(0,0,0,back+lw);
        fill.addColorStop(0,nearTurn ? "#ffed9a" : "#ffffff");
        fill.addColorStop(1,nearTurn ? "#f4b832" : onRainbow ? "#e0f2fe" : "#75f3e2");
        ctx.fillStyle=fill;
        ctx.shadowColor=nearTurn ? "#ffc339" : "#41d8cd";
        ctx.shadowBlur=Math.min(half*.23,16*this.k);
        ctx.fill();
        ctx.shadowBlur=0;
        ctx.lineJoin="round";
        ctx.strokeStyle=nearTurn ? "#ffe787" : "#e7ffff";
        ctx.lineWidth=Math.max(.7,Math.min(half*.055,2*this.k));
        ctx.stroke();
        ctx.restore();
      }
    }

    turnAnchor(hint) {
      const data = this.model;
      if (!data || !data.ok || performance.now() - this.modelAt > MODEL_TTL_MS) return null;
      const turn = data.arTurn;
      const action = hint.guideAction === "exitRing" ? "exit" : hint.guideAction;
      if (!turn || turn[0] !== action || Math.abs(turn[1] - hint.distM) > 10 || !turn[2]) return null;
      return this.modelPoint(turn[2]);
    }

    turnBadgeBox(hint) {
      const video = this.videoRect();
      const point = this.turnAnchor(hint);
      const scale = Math.min(video.w/420,Math.max(.42,this.k*.76));
      const bw = 288*scale, bh = 80*scale;
      const anchored = point && point[0]>=video.x+bw/2 && point[0]<=video.x+video.w-bw/2 &&
        point[1]>=video.y+bh*1.6 && point[1]<=video.y+video.h;
      const skinObj = this.skin();
      const stock = !skinObj.modern && !skinObj.cockpit && !skinObj.arc;
      let defaultX = video.x + video.w / 2;
      let defaultY = video.y + video.h * .405;
      let minY = video.y + 165 * this.k + bh / 2;
      if (stock) {
        // Align capsule bottom flush with the left MAX/limit card bottom border (ref y = 242).
        const stockCy = this.y(242) - bh / 2;
        minY = stockCy;
        defaultY = stockCy;
      } else if (skinObj.cockpit) {
        // Keep turn capsule cleanly centered inside the corridor between left & right cockpit cards.
        const g = this.cockpitGuideRect(0);
        defaultX = g.x + g.w / 2;
        defaultY = g.y + g.h / 2 + 10 * this.k;
        minY = g.y + bh / 2;
      }
      const ax = anchored ? point[0] : defaultX;
      const ay = clamp(anchored ? point[1] - bh * 1.60 : defaultY,
        minY, video.y + video.h - bh / 2);
      return {ax,ay,bw,bh,scale};
    }

    drawArTurnBadge(hint) {
      const {ax,ay,scale}=this.turnBadgeBox(hint);
      const sym = hint.symbol;
      const distTxt = hint.distM === 0 ? (hint.guideAction === 20 ? "已到达" : "当前路口") : `${Math.max(1, Math.round(hint.distM))}m`;
      const ctx = this.ctx;
      ctx.save();
      ctx.globalAlpha = clamp(this.arArrowOpacity || 0.95, 0.1, 1.0);
      ctx.translate(ax,ay);
      ctx.scale(scale,scale);
      ctx.shadowColor="rgba(255,196,56,.32)";
      ctx.shadowBlur=10*scale;
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(-144,-40,288,80,40);
      else ctx.rect(-144,-40,288,80);
      ctx.fillStyle="rgba(10,18,26,.78)";
      ctx.fill();
      ctx.strokeStyle="rgba(255,224,138,.68)";
      ctx.lineWidth=2.0;
      ctx.stroke();
      ctx.shadowBlur=0;
      ctx.textAlign="center";
      ctx.textBaseline="middle";
      const action=hint.guideAction;
      if (action===1 || action===2) {
        ctx.save();
        ctx.translate(-82,0);
        ctx.scale(action===1?0.78:-0.78,0.78);
        ctx.beginPath();
        ctx.moveTo(25,32);
        ctx.lineTo(25,2);
        ctx.quadraticCurveTo(25,-14,8,-14);
        ctx.lineTo(-11,-14);
        ctx.strokeStyle="#ffda73";
        ctx.lineWidth=13;
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(-35,-14);
        ctx.lineTo(-7,-34);
        ctx.lineTo(-7,6);
        ctx.closePath();
        ctx.fillStyle="#ffda73";
        ctx.fill();
        ctx.restore();
      } else {
        ctx.fillStyle="#ffda73";
        ctx.font='700 46px "Inter", "Carrot CJK", "Symbols", sans-serif';
        ctx.fillText(sym,-82,0,82);
      }
      const gold=ctx.createLinearGradient(0,-30,0,32);
      gold.addColorStop(0,"#fffef2");
      gold.addColorStop(1,"#ffda73");
      ctx.fillStyle=gold;
      ctx.font='700 50px "Inter", "Carrot CJK", sans-serif';
      ctx.fillText(distTxt,34,1,158);
      const lm = hint.laneMatch || this.laneMatch;
      if (lm && lm.matched && lm.guidance) {
        const sub = `${lm.laneLabel || ""} · ${lm.guidance.actionHint || ""}`;
        ctx.font='600 22px "Inter", "Carrot CJK", sans-serif';
        ctx.fillStyle = lm.guidance.changeDir === "keep" ? "#86efac" : "#7dd3fc";
        ctx.fillText(sub, 0, 62, 320);
      }
      ctx.restore();
    }

    drawArLaneGuidance(video, turn) {
      const lm = (turn && turn.laneMatch) || this.laneMatch;
      if (!lm || !lm.matched || !lm.guidance) return;
      const ctx = this.ctx;
      const g = lm.guidance;
      const cx = video.x + video.w * 0.5;
      const baseY = video.y + video.h * 0.72;
      const sc = clamp(video.w / 1280, 0.55, 1.15);
      const alpha = clamp(this.arArrowOpacity || 0.95, 0.1, 1.0);
      ctx.save();

      // 1. Solid/double/curb edge alert glow bars + badge
      if (lm.leftLineAlert || lm.rightLineAlert) {
        const pulse = 0.55 + 0.45 * Math.sin(this.now * 10);
        ctx.save();
        ctx.globalAlpha = alpha * pulse;
        const side = lm.leftLineAlert ? -1 : 1;
        const x0 = cx + side * video.w * 0.24;
        const x1 = cx + side * video.w * 0.10;
        const grad = ctx.createLinearGradient(x0, baseY + 80 * sc, x1, baseY - 120 * sc);
        grad.addColorStop(0, "rgba(239, 68, 68, 0.95)");
        grad.addColorStop(1, "rgba(239, 68, 68, 0.0)");
        ctx.strokeStyle = grad;
        ctx.lineWidth = 10 * sc;
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.moveTo(x0, baseY + 70 * sc);
        ctx.lineTo(x1, baseY - 110 * sc);
        ctx.stroke();
        ctx.restore();
        const alertTxt = lm.leftLineAlert ? "⚠ 逼近左侧实线" : "⚠ 逼近右侧实线";
        ctx.save();
        ctx.globalAlpha = alpha;
        const bw = 220 * sc, bh = 38 * sc;
        this.roundedRect(cx - bw / 2, video.y + 84 * sc, bw, bh, 19 * sc,
          "rgba(127,29,29,0.88)", "#ef4444", 2 * sc);
        this.text(alertTxt, cx, video.y + 84 * sc + bh / 2, 18 * sc, "#fecaca", 700);
        ctx.restore();
      }

      // 2. Animated lateral lane-change AR chevron arrows
      if (g.changeDir === "left" || g.changeDir === "right") {
        const dir = g.changeDir === "left" ? -1 : 1;
        const isSolidBlock = (g.changeDir === "left" && lm.lStyle && lm.lStyle !== "dashed" && lm.lStyle !== "virtual") ||
                             (g.changeDir === "right" && lm.rStyle && lm.rStyle !== "dashed" && lm.rStyle !== "virtual");
        const color = isSolidBlock ? "#fbbf24" : "#34d399";
        const phase = (this.now * 2.2) % 1;
        for (let i = 0; i < 3; i++) {
          const p = (phase + i / 3) % 1;
          const fade = Math.sin(p * Math.PI);
          const ox = dir * (40 + p * 120) * sc;
          const oy = baseY - 40 * sc;
          ctx.save();
          ctx.translate(cx + ox, oy);
          ctx.scale(dir, 1);
          ctx.globalAlpha = alpha * fade * 0.92;
          ctx.strokeStyle = color;
          ctx.shadowColor = color;
          ctx.shadowBlur = 12 * sc;
          ctx.lineWidth = 7 * sc;
          ctx.lineCap = "round"; ctx.lineJoin = "round";
          ctx.beginPath();
          ctx.moveTo(-14 * sc, -26 * sc);
          ctx.lineTo(14 * sc, 0);
          ctx.lineTo(-14 * sc, 26 * sc);
          ctx.stroke();
          ctx.restore();
        }
      }

      // 3. Compact bottom lane status pill (visible even when no SD turn card is up)
      if (!turn) {
        const conflict = lm.fusion && lm.fusion.conflict && lm.fusion.conflict !== "none";
        const label = `${lm.laneLabel} · ${g.actionHint}` + (conflict ? ` · 融合${lm.fusion.conflict === "severe" ? "冲突" : "微偏"}` : "");
        const pw = clamp(label.length * 14.5 * sc, 220 * sc, video.w * 0.72);
        const ph = 34 * sc;
        const py = video.y + video.h - 118 * sc;
        ctx.globalAlpha = alpha * 0.92;
        this.roundedRect(cx - pw / 2, py, pw, ph, 17 * sc,
          "rgba(12,22,30,0.82)", conflict ? "#f59e0b" : (g.changeDir === "keep" ? "#22c55e" : "#38bdf8"), 1.6 * sc);
        this.text(label, cx, py + ph / 2, 14.5 * sc, conflict ? "#fde68a" : "#e2e8f0", 600);
      }
      ctx.restore();
    }

    // Lane guidance drawn on the road: five V marks climbing the path, spaced by
    // arc length so they do not bunch up at the horizon, fading as they recede.
    drawPathChevrons(left, right, skin) {
      const n = Math.min(left.length, right.length);
      if (n < 8) return;
      const config = (skin && skin.chevron) || {};
      const count = config.count || 5;
      const color = config.color || "rgba(150, 248, 255, 0.88)";
      const lineWidth = (config.width || 7) * this.k;
      const halfRatio = config.half || 0.24;
      const backRatio = config.back || 1.55;
      const points = [];
      for (let i = 0; i < n; i += 1) {
        points.push([(left[i][0] + right[i][0]) / 2, (left[i][1] + right[i][1]) / 2]);
      }
      const lengths = [0];
      for (let i = 1; i < n; i += 1) {
        lengths.push(lengths[i - 1] + Math.hypot(points[i][0] - points[i - 1][0],
          points[i][1] - points[i - 1][1]));
      }
      const total = lengths[n - 1];
      if (total < 120 * this.k) return;
      const ctx = this.ctx;
      ctx.save();
      ctx.shadowColor = color;
      ctx.shadowBlur = config.width > 7 ? 6 * this.k : 0;
      for (let step = 0; step < count; step += 1) {
        const target = total * (0.18 + step * (0.56 / Math.max(1, count - 1)));
        let i = 1;
        while (i < n - 1 && lengths[i] < target) i += 1;
        if (lengths[i] < target) continue;
        const laneWidth = Math.hypot(left[i][0] - right[i][0], left[i][1] - right[i][1]);
        if (laneWidth < 24 * this.k) continue;
        const [mx, my] = points[i];
        const tx = points[Math.min(i + 1, n - 1)][0] - points[Math.max(i - 1, 0)][0];
        const ty = points[Math.min(i + 1, n - 1)][1] - points[Math.max(i - 1, 0)][1];
        const len = Math.hypot(tx, ty) || 1;
        const ux = tx / len;
        const uy = ty / len;
        const px = -uy;
        const py = ux;
        const half = clamp(laneWidth * halfRatio, 13 * this.k, 30 * this.k);
        const back = half * backRatio;
        ctx.beginPath();
        ctx.moveTo(mx - ux * back + px * half, my - uy * back + py * half);
        ctx.lineTo(mx, my);
        ctx.lineTo(mx - ux * back - px * half, my - uy * back - py * half);
        ctx.strokeStyle = color;
        ctx.globalAlpha = clamp(0.88 - step * (0.42 / Math.max(1, count - 1)), 0, 1);
        ctx.lineWidth = lineWidth;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.stroke();
      }
      ctx.restore();
    }

    // The bright edge lines of the modern path band. The reference has a thin
    // outline on both edges, which is what separates the band from a road that
    // is also cyan in the dusk pictures.
    strokePath(band, skin) {
      if (!skin.pathOutline) return;
      const ctx = this.ctx;
      ctx.save();
      ctx.strokeStyle = skin.pathOutline;
      ctx.lineWidth = (skin.pathOutlineWidth || 3) * this.k;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      for (const edge of [band.left, band.right]) {
        if (edge.length < 2) continue;
        ctx.beginPath();
        ctx.moveTo(edge[0][0], edge[0][1]);
        for (let i = 1; i < edge.length; i += 1) ctx.lineTo(edge[i][0], edge[i][1]);
        ctx.stroke();
      }
      ctx.restore();
    }

    drawLeads(data) {
      const ctx = this.ctx;
      const hud = this.state ? this.state.hud : null;
      const vEgo = handSpeedMs(hud, this.state);
      const clip = this.clipRegion();
      const leads = (data.leads || []).filter((lead) => lead.point && this.inside(clip, this.modelPoint(lead.point)));

      // ChevronMetrics.update_alpha: +0.1 / -0.05 per frame at the device's 30 fps.
      const hasLead = (data.leads || []).some((lead) => lead.point);
      this.leadAlpha = clamp(this.leadAlpha + (hasLead ? 3.0 : -1.5) * this.dt, 0, 1);
      if (!leads.length) return;

      for (const lead of leads) {
        const dRel = num(lead.dRel);
        const vRel = num(lead.vRel);
        const [px, py] = this.modelPoint(lead.point);
        const sz = clamp((25 * 30) / (dRel / 3 + 30), 15, 30) * 2.35 * this.k;
        const x = clamp(px, this.content.x, this.content.x + this.content.w - sz / 2);
        const y = Math.min(py, this.content.y + this.content.h - sz * 0.6);

        let fillAlpha = 0;
        if (dRel < 40) {
          fillAlpha = 255 * (1 - dRel / 40);
          if (vRel < 0) fillAlpha += 255 * (-1 * (vRel / 10));
          fillAlpha = clamp(fillAlpha, 0, 255);
        }

        const gXo = sz / 5;
        const gYo = sz / 10;
        ctx.fillStyle = "rgb(218,202,37)";
        ctx.beginPath();
        ctx.moveTo(x + sz * 1.35 + gXo, y + sz + gYo);
        ctx.lineTo(x, y - gYo);
        ctx.lineTo(x - sz * 1.35 - gXo, y + sz + gYo);
        ctx.closePath();
        ctx.fill();

        ctx.fillStyle = `rgba(201,34,49,${(fillAlpha / 255).toFixed(3)})`;
        ctx.beginPath();
        ctx.moveTo(x + sz * 1.25, y + sz);
        ctx.lineTo(x, y);
        ctx.lineTo(x - sz * 1.25, y + sz);
        ctx.closePath();
        ctx.fill();

        // A second lead only gets its numbers when it is not another read of the same car.
        const other = leads.find((candidate) => candidate !== lead);
        const separated = !other || Math.abs(num(other.dRel) - dRel) > 3.0;
        if (separated) this.drawChevronMetrics(lead, x, y, sz, vEgo, hud);
      }
    }

    // The modern skins replace the on-device chevron with four rounded corner
    // brackets around the lead car, plus a dark pill carrying the same distance,
    // speed and TTC readings ChevronInfo selects.
    drawModernLeads(data) {
      const hud = this.state ? this.state.hud : null;
      if (!hud) return;
      const vEgo = handSpeedMs(hud, this.state);
      const clip = this.clipRegion();
      const leads = (data.leads || []).filter((lead) => lead.point && this.inside(clip, this.modelPoint(lead.point)));
      const hasLead = (data.leads || []).some((lead) => lead.point);
      this.leadAlpha = clamp(this.leadAlpha + (hasLead ? 3.0 : -1.5) * this.dt, 0, 1);
      if (!leads.length || this.leadAlpha <= 0.01) return;

      const skin = this.skin();
      const info = num(hud.toggles.chevronInfo);
      const ctx = this.ctx;
      const conv = hud.isMetric ? 1 : METER_TO_FOOT;
      const unit = hud.isMetric ? "m" : "ft";
      const speedConv = hud.isMetric ? MS_TO_KPH : MS_TO_MPH;
      const speedUnit = hud.isMetric ? "km/h" : "mph";
      const rightEdge = this.content.x + this.content.w;

      leads.forEach((lead, index) => {
        const dRel = num(lead.dRel);
        const vRel = num(lead.vRel);
        const [px, py] = this.modelPoint(lead.point);
        const width = clamp(18000 / (dRel + 40), 150, 520) * this.k;
        const height = width * 0.72;
        const bottom = Math.min(py + 12 * this.k, this.content.y + this.content.h - 10 * this.k);
        const top = bottom - height;
        let left = px - width / 2;
        let right = px + width / 2;
        const margin = 8 * this.k;
        if (left < this.content.x + margin) {
          left = this.content.x + margin;
          right = left + width;
        }
        if (right > rightEdge - margin) {
          right = rightEdge - margin;
          left = right - width;
        }

        const corner = width * 0.22;
        const color = skin.leadColor || skin.accent;
        ctx.save();
        ctx.globalAlpha = this.leadAlpha;
        ctx.strokeStyle = color;
        ctx.lineWidth = 5 * this.k;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.shadowColor = color;
        ctx.shadowBlur = 9 * this.k;
        const corners = [
          [[left, top + corner], [left, top], [left + corner, top]],
          [[right - corner, top], [right, top], [right, top + corner]],
          [[right, bottom - corner], [right, bottom], [right - corner, bottom]],
          [[left + corner, bottom], [left, bottom], [left, bottom - corner]],
        ];
        for (const points of corners) {
          ctx.beginPath();
          ctx.moveTo(points[0][0], points[0][1]);
          ctx.lineTo(points[1][0], points[1][1]);
          ctx.lineTo(points[2][0], points[2][1]);
          ctx.stroke();
        }
        ctx.shadowBlur = 0;
        if (index === 0) {
          this.drawModernLeadLabel(left, right, top, bottom, dRel, vRel, vEgo, info,
            conv, unit, speedConv, speedUnit, skin);
        }
        ctx.restore();
      });
    }

    drawModernLeadLabel(left, right, top, bottom, dRel, vRel, vEgo, info,
                        conv, unit, speedConv, speedUnit, skin) {
      if (info <= 0) return;
      const parts = [];
      if (info === 1 || info === 4) parts.push(`${Math.round(Math.max(0, dRel) * conv)} ${unit}`);
      if (info === 2) parts.push(`${Math.round(Math.max(0, vRel + vEgo) * speedConv)} ${speedUnit}`);
      if (info === 3 || info === 4) {
        const ttc = dRel > 0 && vEgo > 0 ? dRel / vEgo : 0;
        parts.push(ttc > 0 && ttc < 200 ? `${ttc.toFixed(1)} s` : "---");
      }
      if (!parts.length) return;

      const label = parts.join(" · ");
      const width = this.textWidth(label, 27, 600) + 46 * this.k;
      const height = 52 * this.k;
      const x = clamp((left + right) / 2 - width / 2, this.content.x + 12 * this.k,
        this.content.x + this.content.w - width - 12 * this.k);
      let y = bottom + 14 * this.k;
      // The mode pill owns the bottom band. Put the label above the brackets
      // instead of letting the two dark pills touch when the lead is close.
      const modeTop = this.content.y + this.content.h - 62 * this.k - 30 * this.k;
      if (y + height > modeTop - 8 * this.k) {
        y = Math.max(this.content.y + 8 * this.k, top - height - 14 * this.k);
      }
      this.roundedRect(x, y, width, height, 0.35, "rgba(8, 14, 18, 0.78)",
        skin.glass ? skin.leadColor : "rgba(255, 255, 255, 0.18)", 2 * this.k);
      this.text(label, x + width / 2, y + height / 2, 27, skin.white, 600);
    }

    // ChevronMetrics._draw_lead: distance, lead speed and TTC under the chevron.
    drawChevronMetrics(lead, x, y, size, vEgo, hud) {
      if (!hud) return;
      const info = num(hud.toggles.chevronInfo);
      if (info <= 0 || this.leadAlpha <= 0) return;

      const dRel = num(lead.dRel);
      const lines = [];
      if (info === 1 || info === 4) {
        lines.push(`${Math.round(Math.max(0, dRel) * (hud.isMetric ? 1 : METER_TO_FOOT))} ${hud.isMetric ? "m" : "ft"}`);
      }
      if (info === 2 || info === 4) {
        const speed = Math.max(0, (num(lead.vRel) + vEgo) * (hud.isMetric ? MS_TO_KPH : MS_TO_MPH));
        lines.push(`${Math.round(speed)} ${hud.isMetric ? "km/h" : "mph"}`);
      }
      if (info === 3 || info === 4) {
        const ttc = dRel > 0 && vEgo > 0 ? dRel / vEgo : 0;
        lines.push(ttc > 0 && ttc < 200 ? `${ttc.toFixed(1)} s` : "---");
      }

      const margin = 20 * this.k;
      // _render_text_lines: font 40, line height 50. The scale factor that brings
      // this browser's fonts up to the device's metrics has to widen the pitch too,
      // otherwise the three lines print into each other.
      const lineHeight = 50 * FONT_SCALE * this.k;
      const total = lines.length * lineHeight;
      let top = y + size + 15 * this.k;
      if (top + total > this.content.y + this.content.h - margin) {
        top = Math.max(margin, Math.min(y, this.content.y + this.content.h - margin) - 15 * this.k - total);
      }

      const alpha = this.leadAlpha;
      for (let i = 0; i < lines.length; i += 1) {
        const textY = top + i * lineHeight;
        if (textY + lineHeight > this.content.y + this.content.h - margin) break;
        this.ctx.font = this.font(40, 600);
        const width = this.ctx.measureText(lines[i]).width;
        const textX = clamp(x - width / 2, this.content.x + margin, this.content.x + this.content.w - width - margin);
        this.lineText(lines[i], textX + 2 * this.k, textY + 2 * this.k, 40, `rgba(0,0,0,${(0.78 * alpha).toFixed(3)})`, 600);
        this.lineText(lines[i], textX, textY, 40, `rgba(255,255,255,${(0.95 * alpha).toFixed(3)})`, 600);
      }
    }

    drawFade() {
      // AugmentedRoadViewSP.update_fade_out_bottom_overlay: three bands darkening
      // the bottom of the overlays, eased in whenever the car is steering.
      const hud = this.state ? this.state.hud : null;
      const wanted = hud && hud.toggles.torqueBar && hud.status !== "disengaged" ? 1 : 0;
      const step = this.dt / (FADE_RC + this.dt);
      this.fadeAlpha += (wanted - this.fadeAlpha) * step;
      if (this.fadeAlpha <= 0.01) return;

      const ctx = this.ctx;
      const height = this.content.h * FADE_HEIGHT;
      const top = this.content.y + this.content.h - height;
      for (const [from, to, near, far] of FADE_BANDS) {
        const y0 = top + height * from;
        const y1 = top + height * to;
        const gradient = ctx.createLinearGradient(0, y0, 0, y1);
        gradient.addColorStop(0, `rgba(0,0,0,${(near * this.fadeAlpha / 255).toFixed(3)})`);
        gradient.addColorStop(1, `rgba(0,0,0,${(far * this.fadeAlpha / 255).toFixed(3)})`);
        ctx.fillStyle = gradient;
        ctx.fillRect(this.content.x, y0, this.content.w, y1 - y0);
      }
    }

    // -- HUD widgets ---------------------------------------------------------
    drawHud(hud) {
      const skin = this.skin();
      const status = hud.status || "disengaged";

      if (skin.arc) {
        this.drawArcCockpit(hud, skin, status);
        this.drawAlert(hud, skin);
        return;
      }

      if (skin.modern) {
        // A single floating cluster replaces the centred stock widgets. The top
        // pill, telemetry strip and bottom mode pill are the only chrome, and
        // the cluster carries speed, set speed, limit, steering and torque.
        this.drawModernShade(skin);
        this.drawModernCluster(hud, skin);
        this.drawModernBar(hud, skin);
        this.drawModernSignals(hud, skin);
        this.drawModernMode(hud, skin);
        this.drawTorqueBar(hud, skin, status);
        this.drawCircularAlerts(hud);
        this.drawAlert(hud);
        return;
      }

      if (skin.cockpit) {
        // The cockpit layout owns the whole frame: the cards replace the centred
        // speed cluster, so none of the stock widgets are placed here. The device's
        // two blind-spot markers - the pair beside the speed readout and the pair in
        // the corners of the frame - both fall on top of a card at these coordinates,
        // and the car glyph in the left card already shows the same states, so those
        // two textures stay with the stock skin.
        this.drawCockpitBar(skin);
        this.drawCockpitLeft(hud, skin);
        this.drawCockpitRight(hud, skin);
        this.drawCockpitCurve(hud, skin);
        this.drawCockpitLane(hud, skin);
        this.drawCockpitMode(hud, skin);
        this.drawAlert(hud, skin);
        return;
      }

      this.drawHeader(skin);
      if (!hud.toggles.hideVEgoUI) {
        this.drawCurrentSpeed(hud, skin);
      }
      this.drawStockSpeedCard(hud, skin, status);
      this.drawScc(hud, skin);
      this.drawRoadName(hud, skin);
      this.drawTurnSignals(hud, skin);
      this.drawBlindSpots(hud, skin);
      this.drawCircularAlerts(hud, skin);
      this.drawTorqueBar(hud, skin, status);
      this.drawRocketFuel(hud, skin);
      this.drawAlert(hud, skin);
    }


    // -- Arc Cockpit skin ("极境·星弧") --------------------------------------
    arcRoundRect(x, y, w, h, rPx, fill, stroke, lineWidth = 1) {
      const ctx = this.ctx;
      const r = Math.max(0, Math.min(rPx, w / 2, h / 2));
      ctx.beginPath();
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      if (stroke) { ctx.lineWidth = lineWidth; ctx.strokeStyle = stroke; ctx.stroke(); }
    }

    arcText(value, x, y, px, color, weight = 600, align = "left", baseline = "middle", maxWidth = null) {
      const ctx = this.ctx;
      ctx.save();
      ctx.font = `${weight} ${Math.max(9, px).toFixed(1)}px ${this.skin().font}`;
      ctx.fillStyle = color;
      ctx.textAlign = align;
      ctx.textBaseline = baseline;
      if (maxWidth != null && maxWidth > 0) ctx.fillText(String(value), x, y, maxWidth);
      else ctx.fillText(String(value), x, y);
      ctx.restore();
    }

    drawArcCockpit(hud, skin, status) {
      const w = this.content.w;
      const h = this.content.h;
      const ox = this.content.x;
      const oy = this.content.y;
      const s = Math.max(0.55, Math.min(1.25, Math.min(w / 1280, h / 660)));
      const st = this.state || {};
      const ctx = this.ctx;

      // 1. Edge vignette (top & bottom atmospheric fade + soft corners)
      ctx.save();
      const topG = ctx.createLinearGradient(0, oy, 0, oy + 150 * s);
      topG.addColorStop(0, "rgba(7, 14, 24, 0.72)");
      topG.addColorStop(1, "rgba(7, 14, 24, 0.0)");
      ctx.fillStyle = topG;
      ctx.fillRect(ox, oy, w, 150 * s);

      const botG = ctx.createLinearGradient(0, oy + h - 255 * s, 0, oy + h);
      botG.addColorStop(0, "rgba(7, 14, 24, 0.0)");
      botG.addColorStop(0.58, "rgba(8, 16, 28, 0.76)");
      botG.addColorStop(1, "rgba(6, 12, 22, 0.94)");
      ctx.fillStyle = botG;
      ctx.fillRect(ox, oy + h - 255 * s, w, 255 * s);
      ctx.restore();

      const barH = 54 * s;
      const barY = oy + h - barH;
      const padX = Math.max(20 * s, w * 0.032);
      const topY = oy + 18 * s;

      // 2. Top-left vehicle & trip badge
      this.drawArcTopLeft(ox + padX, topY, s, st, hud, skin);

      // 3. Top-right frosted clock + CPU temp + blue ETA card
      this.drawArcTopRight(ox + w - padX, topY, s, st, skin);

      // 4. Top-center status pill + unified nav bar + fusion status pill
      this.drawArcTopCenter(ox + w / 2, topY, s, hud, skin, status);

      // 5. Bottom-left huge speed + gear pill + diagonal tick bar
      this.drawArcSpeedCluster(ox + padX, barY - 12 * s, s, st, hud, skin);

      // 6. Bottom-center signature steering protractor arc
      this.drawArcSteerDial(ox + w / 2, barY, s, st, skin);

      // 7. Bottom-right lead car silhouette + radar arcs + distance
      this.drawArcLeadWidget(ox + w - padX, barY - 14 * s, s, st, hud, skin);

      // 8. Full-width translucent bottom telemetry bar
      this.drawArcBottomBar(ox, barY, w, barH, padX, s, st, hud, skin);
    }

    drawArcTopLeft(x, y, s, st, hud, skin) {
      const ctx = this.ctx;
      const rawName = (st.vehicleName || "").trim();
      const rawMake = (st.vehicleMake || "").trim();
      const rawYear = (st.vehicleYear || "").trim();
      const hasVeh = rawName && rawName.toUpperCase() !== "MOCK";
      const brandLabel = rawMake
        ? rawMake.toUpperCase()
        : (hasVeh ? rawName.split(/[\s_]/)[0].toUpperCase() : "SUNNYPILOT");
      const yearLabel = rawYear ? (rawYear.includes("-") ? rawYear : `${rawYear}款`) : "OS";
      const modelTitle = hasVeh ? rawName.replace(/_/g, " ") : "未选择车型";
      const branch = st.vehicleBranch || "master";
      const nnModel = st.vehicleModel || (st.version ? `v${st.version}` : "--");

      ctx.save();
      this.arcText(brandLabel, x, y + 10 * s, 14 * s, "rgba(226, 232, 240, 0.85)", 600, "left", "middle");
      ctx.save();
      ctx.font = `600 ${(14 * s).toFixed(1)}px ${skin.font}`;
      const bw = ctx.measureText(brandLabel).width;
      ctx.font = `600 ${(10.5 * s).toFixed(1)}px ${skin.font}`;
      const yw = Math.max(46 * s, ctx.measureText(yearLabel).width + 18 * s);
      ctx.restore();
      this.arcRoundRect(x + bw + 8 * s, y, yw, 19 * s, 9.5 * s, "rgba(255,255,255,0.12)", "rgba(255,255,255,0.22)", 1);
      this.arcText(yearLabel, x + bw + 8 * s + yw / 2, y + 10 * s, 10.5 * s, "rgba(241,245,249,0.88)", 600, "center", "middle");

      this.arcText(modelTitle, x, y + 36 * s, 26 * s, "#f8fafc", 700, "left", "middle", 280 * s);
      this.arcText(`分支 ${branch}`, x, y + 60 * s, 12.5 * s, "rgba(203, 213, 225, 0.72)", 500, "left", "middle", 260 * s);
      this.arcText(`模型 ${nnModel}`, x, y + 77 * s, 12.5 * s, "rgba(203, 213, 225, 0.72)", 500, "left", "middle", 260 * s);

      // Recording / Trip timer pill
      const dur = st.trip && Number.isFinite(st.trip.durationS) && st.trip.durationS >= 0 ? st.trip.durationS : 0;
      const mm = String(Math.floor(dur / 60)).padStart(2, "0");
      const ss = String(Math.floor(dur % 60)).padStart(2, "0");
      const onroad = !!st.onroad;
      const pillY = y + 92 * s;
      const pillW = 84 * s;
      const pillH = 26 * s;
      this.arcRoundRect(x, pillY, pillW, pillH, 13 * s,
        onroad ? "rgba(185, 28, 28, 0.80)" : "rgba(15, 23, 42, 0.70)",
        onroad ? "rgba(248, 113, 113, 0.45)" : "rgba(148, 163, 184, 0.30)", 1);
      ctx.beginPath();
      ctx.arc(x + 16 * s, pillY + pillH / 2, 4.5 * s, 0, Math.PI * 2);
      ctx.fillStyle = onroad ? "#ef4444" : "#64748b";
      ctx.fill();
      this.arcText(onroad ? `${mm}:${ss}` : "待机", x + 28 * s, pillY + pillH / 2 + 0.5 * s, 13 * s, "#f8fafc", 600, "left", "middle");

      // Compact RTK/GPS badge next to timer
      const gps = st.gps || {};
      const rtkState = gps.rtkUsed ? (gps.rtkState || "RTK") : (gps.ok ? "GPS" : "待定位");
      const rtkColor = gps.rtkState === "RTK_FIXED" ? "#22c55e" : (gps.rtkState === "RTK_FLOAT" ? "#38bdf8" : (gps.ok ? "#e2e8f0" : "#94a3b8"));
      this.arcRoundRect(x + pillW + 8 * s, pillY, 68 * s, pillH, 13 * s, "rgba(15, 23, 42, 0.68)", "rgba(255,255,255,0.16)", 1);
      this.arcText(rtkState === "RTK_FIXED" ? "RTK·F" : (rtkState === "RTK_FLOAT" ? "RTK·L" : rtkState),
        x + pillW + 42 * s, pillY + pillH / 2 + 0.5 * s, 11 * s, rtkColor, 700, "center", "middle");
      ctx.restore();
    }

    drawArcTopRight(rightX, y, s, st, skin) {
      const ctx = this.ctx;
      const now = new Date();
      const hh = String(now.getHours()).padStart(2, "0");
      const mm = String(now.getMinutes()).padStart(2, "0");
      const ss = String(now.getSeconds()).padStart(2, "0");
      const weeks = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
      const dateStr = `${now.getMonth() + 1}月${now.getDate()}日 ${weeks[now.getDay()]}`;
      const tempC = Number.isFinite(st.cpuTempC) && st.cpuTempC > -50 ? Math.round(st.cpuTempC) : null;

      const nb = this.navBar && this.navBar.valid && performance.now() < this.navBar.expires ? this.navBar : null;
      const showEta = !!(nb && nb.destDistM > 0);
      const cardW = 196 * s;
      const topH = 62 * s;
      const etaH = showEta ? 46 * s : 0;
      const x = rightX - cardW;

      ctx.save();
      this.arcRoundRect(x, y, cardW, topH + etaH, 12 * s, "rgba(15, 28, 46, 0.72)", "rgba(180, 210, 245, 0.24)", 1);

      // Clock
      const hmStr = `${hh}:${mm}`;
      this.arcText(hmStr, x + 14 * s, y + 25 * s, 27 * s, "#f8fafc", 400, "left", "middle");
      ctx.save();
      ctx.font = `400 ${(27 * s).toFixed(1)}px ${skin.font}`;
      const hmW = ctx.measureText(hmStr).width;
      ctx.restore();
      this.arcText(ss, x + 14 * s + hmW + 5 * s, y + 29 * s, 13 * s, "rgba(226, 232, 240, 0.80)", 500, "left", "middle");
      this.arcText(dateStr, x + 14 * s, y + 48 * s, 11.5 * s, "rgba(203, 213, 225, 0.78)", 500, "left", "middle");

      // Divider
      ctx.fillStyle = "rgba(255, 255, 255, 0.16)";
      ctx.fillRect(x + 122 * s, y + 12 * s, 1, topH - 24 * s);

      // Host CPU temperature
      const tx = x + 132 * s;
      ctx.strokeStyle = tempC != null && tempC >= 80 ? "#f87171" : "#34d399";
      ctx.lineWidth = 1.6 * s;
      ctx.beginPath();
      ctx.roundRect ? ctx.roundRect(tx + 2 * s, y + 14 * s, 5 * s, 18 * s, 2.5 * s) : ctx.rect(tx + 2 * s, y + 14 * s, 5 * s, 18 * s);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(tx + 4.5 * s, y + 32 * s, 4 * s, 0, Math.PI * 2);
      ctx.fillStyle = tempC != null && tempC >= 80 ? "#f87171" : "#34d399";
      ctx.fill();
      this.arcText(tempC != null ? `${tempC}°` : "--", tx + 14 * s, y + 22 * s, 17 * s, "#f8fafc", 600, "left", "middle");
      this.arcText("主机", tx + 14 * s, y + 39 * s, 11 * s, "rgba(203, 213, 225, 0.78)", 500, "left", "middle");

      // ETA blue bottom strip (only with real active route distance)
      if (showEta) {
        const ey = y + topH;
        const grad = ctx.createLinearGradient(x, ey, x + cardW, ey + etaH);
        grad.addColorStop(0, "rgba(37, 99, 235, 0.90)");
        grad.addColorStop(1, "rgba(59, 130, 246, 0.88)");
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x, ey);
        ctx.lineTo(x + cardW, ey);
        ctx.lineTo(x + cardW, ey + etaH - 12 * s);
        ctx.arcTo(x + cardW, ey + etaH, x + cardW - 12 * s, ey + etaH, 12 * s);
        ctx.lineTo(x + 12 * s, ey + etaH);
        ctx.arcTo(x, ey + etaH, x, ey + etaH - 12 * s, 12 * s);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
        ctx.restore();

        const avgMs = Math.max(8.33, (Number(st.vEgo) || 0) > 3 ? Number(st.vEgo) : 10.0);
        const remMin = Math.max(1, Math.round(nb.destDistM / avgMs / 60));
        const etaDate = new Date(now.getTime() + remMin * 60000);
        const etaStr = `${String(etaDate.getHours()).padStart(2, "0")}:${String(etaDate.getMinutes()).padStart(2, "0")}`;
        const kmStr = nb.destDistM >= 1000 ? `${(nb.destDistM / 1000).toFixed(1)}公里` : `${Math.round(nb.destDistM)}米`;

        // Flag icon
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(x + 16 * s, ey + 13 * s, 2 * s, 20 * s);
        ctx.beginPath();
        ctx.moveTo(x + 18 * s, ey + 13 * s);
        ctx.lineTo(x + 29 * s, ey + 18 * s);
        ctx.lineTo(x + 18 * s, ey + 23 * s);
        ctx.closePath();
        ctx.fill();

        this.arcText(etaStr, x + 38 * s, ey + 16 * s, 19 * s, "#ffffff", 600, "left", "middle");
        ctx.save();
        ctx.font = `600 ${(19 * s).toFixed(1)}px ${skin.font}`;
        const etaW = ctx.measureText(etaStr).width;
        ctx.restore();
        this.arcText("到达", x + 38 * s + etaW + 6 * s, ey + 17 * s, 12 * s, "rgba(239, 246, 255, 0.90)", 500, "left", "middle");
        this.arcText(`${remMin}分钟 · ${kmStr}`, x + 38 * s, ey + 34 * s, 11.5 * s, "rgba(219, 234, 254, 0.92)", 500, "left", "middle");
      }
      ctx.restore();
    }

    drawArcTopCenter(cx, y, s, hud, skin, status) {
      const ctx = this.ctx;
      const ts = hud.turnSignals || {};
      let modeText = "智驾待命";
      if (status === "engaged") modeText = "智驾巡航中";
      else if (status === "lat_only") modeText = "车道居中";
      else if (status === "long_only") modeText = "纵向跟车";
      else if (status === "override") modeText = "人工接管";
      if (ts.leftBlinker) modeText = "左转待确认";
      else if (ts.rightBlinker) modeText = "右转待确认";

      const pillW = 198 * s;
      const pillH = 38 * s;
      const dotCol = statusColor(skin, status);

      // Fading side wings
      ctx.save();
      const lg = ctx.createLinearGradient(cx - pillW / 2 - 70 * s, 0, cx - pillW / 2 - 8 * s, 0);
      lg.addColorStop(0, "rgba(255,255,255,0.0)");
      lg.addColorStop(1, "rgba(255,255,255,0.34)");
      ctx.fillStyle = lg;
      ctx.fillRect(cx - pillW / 2 - 70 * s, y + pillH / 2 - 0.75, 62 * s, 1.5);
      const rg = ctx.createLinearGradient(cx + pillW / 2 + 8 * s, 0, cx + pillW / 2 + 70 * s, 0);
      rg.addColorStop(0, "rgba(255,255,255,0.34)");
      rg.addColorStop(1, "rgba(255,255,255,0.0)");
      ctx.fillStyle = rg;
      ctx.fillRect(cx + pillW / 2 + 8 * s, y + pillH / 2 - 0.75, 62 * s, 1.5);

      this.arcRoundRect(cx - pillW / 2, y, pillW, pillH, pillH / 2, "rgba(12, 22, 34, 0.80)", "rgba(200, 225, 255, 0.28)", 1.2);
      // Small lane-car glyph
      const gx = cx - pillW / 2 + 28 * s;
      const gy = y + pillH / 2;
      ctx.strokeStyle = dotCol;
      ctx.lineWidth = 1.6 * s;
      ctx.beginPath();
      ctx.moveTo(gx - 12 * s, gy + 8 * s);
      ctx.lineTo(gx - 7 * s, gy - 8 * s);
      ctx.moveTo(gx + 12 * s, gy + 8 * s);
      ctx.lineTo(gx + 7 * s, gy - 8 * s);
      ctx.stroke();
      this.arcRoundRect(gx - 5 * s, gy - 5 * s, 10 * s, 11 * s, 2.5 * s, dotCol, null, 0);
      this.arcText(modeText, cx + 10 * s, gy + 0.5 * s, 16.5 * s, "#f8fafc", 600, "center", "middle");
      ctx.restore();

      // Unified horizontal navigation bar
      const nb = this.navBar && this.navBar.valid && performance.now() < this.navBar.expires ? this.navBar : null;
      const lm = this.laneMatch && this.laneMatch.matched ? this.laneMatch : null;
      let nextY = y + pillH + 10 * s;

      if (nb) {
        const lanes = (Array.isArray(nb.lanes) && nb.lanes.length) ? nb.lanes.slice(0, 6) : [];
        const laneW = lanes.length ? lanes.length * 36 * s + 16 * s : 0;
        const barW = 246 * s + 82 * s + laneW;
        const barH = 66 * s;
        const bx = cx - barW / 2;
        this.arcRoundRect(bx, nextY, barW, barH, 12 * s, "rgba(10, 23, 39, 0.86)", "rgba(180, 215, 255, 0.30)", 1.3);

        // Turn symbol
        this.arcText(nb.symbol || "↑", bx + 34 * s, nextY + barH / 2 - 2 * s, 38 * s, "#38bdf8", 800, "center", "middle");
        // Distance & unit
        const distVal = nb.distM >= 1000 ? (nb.distM / 1000).toFixed(1) : String(Math.round(nb.distM));
        const distUnit = nb.distM >= 1000 ? "公里" : "米";
        this.arcText(distVal, bx + 68 * s, nextY + 23 * s, 27 * s, "#f8fafc", 600, "left", "middle");
        ctx.save();
        ctx.font = `600 ${(27 * s).toFixed(1)}px ${skin.font}`;
        const dvW = ctx.measureText(distVal).width;
        ctx.restore();
        this.arcText(distUnit, bx + 68 * s + dvW + 5 * s, nextY + 27 * s, 12.5 * s, "rgba(226,232,240,0.85)", 500, "left", "middle");
        const road = nb.roadName || nb.actionText || hud.roadName || "";
        this.arcText(road, bx + 68 * s, nextY + 46 * s, 13 * s, "rgba(203, 213, 225, 0.86)", 500, "left", "middle", 145 * s);

        // Divider 1
        let curX = bx + 220 * s;
        ctx.fillStyle = "rgba(255,255,255,0.18)";
        ctx.fillRect(curX, nextY + 12 * s, 1, barH - 24 * s);

        // Traffic light / countdown circle
        const tlX = curX + 41 * s;
        const tlY = nextY + barH / 2 - 2 * s;
        const tlSt = nb.tlStatus || 0;
        const tlCol = tlSt === 1 ? "#ef4444" : (tlSt === 2 ? "#22c55e" : (tlSt === 3 ? "#f59e0b" : "rgba(148,163,184,0.35)"));
        ctx.beginPath();
        ctx.arc(tlX, tlY, 17 * s, 0, Math.PI * 2);
        ctx.fillStyle = tlCol;
        ctx.fill();
        if (tlSt > 0 && nb.tlCountdown > 0) {
          this.arcText(String(Math.round(nb.tlCountdown)), tlX, tlY + 0.5 * s, 15 * s, "#ffffff", 700, "center", "middle");
        } else {
          this.arcText(tlSt === 1 ? "红" : (tlSt === 2 ? "绿" : (tlSt === 3 ? "黄" : "—")),
            tlX, tlY + 0.5 * s, 13 * s, "#ffffff", 700, "center", "middle");
        }
        curX += 82 * s;

        // Lanes
        if (lanes.length) {
          ctx.fillStyle = "rgba(255,255,255,0.18)";
          ctx.fillRect(curX, nextY + 12 * s, 1, barH - 24 * s);
          const hi = new Set((nb.highlightLane || []).map(Number));
          const mapAct = { 0: "↑", 1: "↰", 2: "↱", 3: "↖", 4: "↗", 5: "↶", 6: "↑" };
          lanes.forEach((act, idx) => {
            const lx = curX + 8 * s + idx * 36 * s;
            const isHi = hi.has(idx);
            if (isHi) {
              this.arcRoundRect(lx + 2 * s, nextY + 8 * s, 32 * s, barH - 22 * s, 7 * s, "#2563eb", "rgba(147,197,253,0.7)", 1.2);
            }
            const sym = typeof act === "string" ? act : (mapAct[act] || "↑");
            this.arcText(sym, lx + 18 * s, nextY + barH / 2 - 3 * s, 21 * s, isHi ? "#ffffff" : "rgba(203,213,225,0.52)", 700, "center", "middle");
          });
        }

        // Bottom green progress bar
        const prog = Number.isFinite(nb.progress) ? clamp(nb.progress, 0.04, 1) : 0.08;
        const pbx = bx + 12 * s;
        const pbw = barW - 24 * s;
        const pby = nextY + barH - 6 * s;
        this.arcRoundRect(pbx, pby, pbw, 3 * s, 1.5 * s, "rgba(255,255,255,0.18)", null, 0);
        this.arcRoundRect(pbx, pby, pbw * prog, 3 * s, 1.5 * s, "#22c55e", null, 0);
        ctx.beginPath();
        ctx.arc(pbx + pbw * prog, pby + 1.5 * s, 4 * s, 0, Math.PI * 2);
        ctx.fillStyle = "#38bdf8";
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 1;
        ctx.stroke();

        nextY += barH + 8 * s;
      }

      // Fusion status pill below nav bar (real laneMatch state)
      let fText = "融合待命（原车未请求转向）";
      let fColor = "rgba(241, 245, 249, 0.88)";
      let fBorder = "rgba(255, 255, 255, 0.16)";
      if (lm) {
        if (lm.solidLineAlert) {
          fText = "⚠ 压实线告警 · 请保持车道";
          fColor = "#fecaca";
          fBorder = "rgba(248, 113, 113, 0.55)";
        } else if (lm.guidance && lm.guidance.actionHint) {
          fText = `${lm.laneLabel || "已匹配"} · ${lm.guidance.actionHint}`;
          fColor = lm.guidance.changeDir === "keep" ? "#86efac" : "#7dd3fc";
          fBorder = "rgba(56, 189, 248, 0.42)";
        } else {
          fText = `车道融合 · ${lm.laneLabel || "已锁定"}`;
          fColor = "#86efac";
          fBorder = "rgba(52, 211, 153, 0.40)";
        }
      } else if (hud.roadName) {
        fText = `当前道路 · ${hud.roadName}`;
      }
      ctx.save();
      ctx.font = `500 ${(12.5 * s).toFixed(1)}px ${skin.font}`;
      const fw = Math.min(this.content.w * 0.55, ctx.measureText(fText).width + 28 * s);
      ctx.restore();
      const fh = 26 * s;
      this.arcRoundRect(cx - fw / 2, nextY, fw, fh, 13 * s, "rgba(10, 18, 28, 0.78)", fBorder, 1);
      this.arcText(fText, cx, nextY + fh / 2 + 0.5 * s, 12.5 * s, fColor, 500, "center", "middle", fw - 16 * s);
    }

    drawArcSpeedCluster(x, bottomY, s, st, hud, skin) {
      const ctx = this.ctx;
      const spd = Math.max(0, Math.round(num(hud.speed, 0)));
      const unit = hud.isMetric ? "公里/小时" : "英里/小时";
      const gearRaw = String(st.gearShifter || "").toLowerCase();
      let gearLabel = "前进";
      if (gearRaw === "park") gearLabel = "驻车";
      else if (gearRaw === "reverse" || hud.reverse) gearLabel = "倒车";
      else if (gearRaw === "neutral") gearLabel = "空挡";
      else if (gearRaw === "drive" || gearRaw === "sport" || gearRaw === "low") gearLabel = "前进";
      else if (spd === 0 && !st.onroad) gearLabel = "待机";

      const numStr = String(spd);
      this.arcText(numStr, x, bottomY - 56 * s, 82 * s, "#ffffff", 300, "left", "middle");
      ctx.save();
      ctx.font = `300 ${(82 * s).toFixed(1)}px ${skin.font}`;
      const numW = ctx.measureText(numStr).width;
      ctx.restore();
      const nx = x + numW + 12 * s;

      this.arcRoundRect(nx, bottomY - 76 * s, 54 * s, 26 * s, 6 * s, "rgba(255,255,255,0.08)", "rgba(255,255,255,0.34)", 1.1);
      this.arcText(gearLabel, nx + 27 * s, bottomY - 63 * s, 13.5 * s, "#f8fafc", 600, "center", "middle");
      this.arcText(unit, nx, bottomY - 36 * s, 12.5 * s, "rgba(203, 213, 225, 0.78)", 500, "left", "middle");

      // Slanted diagonal tick bar (speed ratio)
      const ticks = 32;
      const maxSpd = hud.isMetric ? 140 : 90;
      const lit = Math.round(clamp(spd / maxSpd, 0, 1) * ticks);
      const barY = bottomY - 14 * s;
      ctx.save();
      for (let i = 0; i < ticks; i += 1) {
        const tx = x + i * 7.2 * s;
        ctx.beginPath();
        ctx.moveTo(tx, barY + 10 * s);
        ctx.lineTo(tx + 3.8 * s, barY);
        ctx.lineWidth = 2.6 * s;
        ctx.strokeStyle = i < lit ? "#60a5fa" : "rgba(148, 163, 184, 0.30)";
        ctx.stroke();
      }
      ctx.restore();
    }

    drawArcSteerDial(cx, barY, s, st, skin) {
      const ctx = this.ctx;
      const deg = Number.isFinite(st.steeringAngleDeg) ? Number(st.steeringAngleDeg) : 0;
      const desRaw = st.steeringAngleDesiredDeg;
      const hasDes = Number.isFinite(desRaw);
      const desDeg = hasDes ? Number(desRaw) : 0;

      const R = 178 * s;
      const cy = barY + 88 * s; // circle center below bottom bar so an elegant arc rises above
      const maxShowDeg = 60;
      const halfSpan = 1.05; // radians (~60 deg on the protractor visually)

      // Dark translucent dome
      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, R + 32 * s, Math.PI * 1.15, Math.PI * 1.85);
      ctx.lineTo(cx + (R + 32 * s) * Math.cos(Math.PI * 1.85), barY);
      ctx.lineTo(cx + (R + 32 * s) * Math.cos(Math.PI * 1.15), barY);
      ctx.closePath();
      const domeG = ctx.createRadialGradient(cx, barY - 20 * s, 10 * s, cx, barY + 30 * s, R + 38 * s);
      domeG.addColorStop(0, "rgba(25, 42, 62, 0.80)");
      domeG.addColorStop(1, "rgba(9, 17, 29, 0.90)");
      ctx.fillStyle = domeG;
      ctx.fill();

      // Subtle rim
      ctx.beginPath();
      ctx.arc(cx, cy, R + 32 * s, Math.PI * 1.18, Math.PI * 1.82);
      ctx.strokeStyle = "rgba(186, 214, 246, 0.16)";
      ctx.lineWidth = 1.2;
      ctx.stroke();

      const mapA = (d) => -Math.PI / 2 + clamp(d / maxShowDeg, -1, 1) * halfSpan;

      // Radial tick marks
      for (let d = -55; d <= 55; d += 2.5) {
        const a = mapA(d);
        const major = (d === 0 || Math.abs(d) === 5 || Math.abs(d) === 15 || Math.abs(d) === 45);
        const mid = (Math.abs(d) % 10 === 0);
        const rIn = R - (major ? 14 : (mid ? 10 : 6)) * s;
        const rOut = R;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(a) * rIn, cy + Math.sin(a) * rIn);
        ctx.lineTo(cx + Math.cos(a) * rOut, cy + Math.sin(a) * rOut);
        ctx.strokeStyle = major ? "rgba(241, 245, 249, 0.90)" : "rgba(203, 213, 225, 0.42)";
        ctx.lineWidth = (major ? 2.0 : 1.0) * s;
        ctx.stroke();
      }

      // Labels along arc
      for (const lv of [-45, -15, -5, 5, 15, 45]) {
        const a = mapA(lv);
        const rl = R + 16 * s;
        this.arcText(`${Math.abs(lv)}°`, cx + Math.cos(a) * rl, cy + Math.sin(a) * rl, 11 * s,
          "rgba(203, 213, 225, 0.72)", 500, "center", "middle");
      }
      this.arcText("左", cx - 216 * s, barY - 12 * s, 13 * s, "rgba(226, 232, 240, 0.78)", 500, "center", "middle");
      this.arcText("右", cx + 216 * s, barY - 12 * s, 13 * s, "rgba(226, 232, 240, 0.78)", 500, "center", "middle");

      // Center zero marker
      const a0 = -Math.PI / 2;
      ctx.beginPath();
      ctx.moveTo(cx, cy + Math.sin(a0) * (R - 22 * s));
      ctx.lineTo(cx, cy + Math.sin(a0) * (R + 6 * s));
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 2.4 * s;
      ctx.stroke();

      // Actual steering angle blue arc + glowing arrow bar
      const aCur = mapA(-deg); // left is negative visually, positive steerAngleDeg is left in openpilot
      if (Math.abs(deg) > 0.2) {
        ctx.beginPath();
        ctx.arc(cx, cy, R - 10 * s, Math.min(a0, aCur), Math.max(a0, aCur));
        ctx.strokeStyle = "#7dd3fc";
        ctx.lineWidth = 8 * s;
        ctx.lineCap = "round";
        ctx.shadowColor = "#38bdf8";
        ctx.shadowBlur = 12 * s;
        ctx.stroke();
        ctx.shadowBlur = 0;
      }

      // Target steering angle gold hollow diamond
      if (hasDes) {
        const aDes = mapA(-desDeg);
        const dx = cx + Math.cos(aDes) * (R - 18 * s);
        const dy = cy + Math.sin(aDes) * (R - 18 * s);
        ctx.save();
        ctx.translate(dx, dy);
        ctx.rotate(Math.PI / 4);
        ctx.fillStyle = "rgba(15, 23, 42, 0.90)";
        ctx.strokeStyle = "#fde68a";
        ctx.lineWidth = 2.2 * s;
        ctx.fillRect(-5.5 * s, -5.5 * s, 11 * s, 11 * s);
        ctx.strokeRect(-5.5 * s, -5.5 * s, 11 * s, 11 * s);
        ctx.restore();
      }
      ctx.restore();
    }

    drawArcLeadWidget(rightX, bottomY, s, st, hud, skin) {
      const ctx = this.ctx;
      const lead = st.lead;
      const hasLead = !!(lead && Number.isFinite(lead.dRel) && lead.dRel > 0);
      const distText = hasLead
        ? (hud.isMetric ? `${lead.dRel.toFixed(1)} m` : `${(lead.dRel * 3.28084).toFixed(0)} ft`)
        : "暂无数据";

      const tx = rightX - 118 * s;
      this.arcText("前车距离", tx, bottomY - 58 * s, 13 * s, "rgba(203, 213, 225, 0.80)", 500, "left", "middle");
      this.arcText(distText, tx, bottomY - 29 * s, 23 * s, hasLead ? "#f8fafc" : "rgba(226, 232, 240, 0.72)", 600, "left", "middle");

      // Sleek rear-view car icon + subtle green radar waves
      const carCx = tx - 56 * s;
      const carCy = bottomY - 36 * s;
      ctx.save();
      for (let i = 0; i < 3; i += 1) {
        ctx.beginPath();
        ctx.ellipse(carCx, carCy + 21 * s + i * 5.5 * s, (18 + i * 10) * s, (3.2 + i * 1.1) * s, 0, Math.PI * 0.12, Math.PI * 0.88);
        ctx.strokeStyle = hasLead ? `rgba(52, 211, 153, ${0.72 - i * 0.2})` : `rgba(148, 163, 184, ${0.32 - i * 0.08})`;
        ctx.lineWidth = 1.6 * s;
        ctx.stroke();
      }
      // Roof
      this.arcRoundRect(carCx - 22 * s, carCy - 18 * s, 44 * s, 20 * s, 8 * s, "#1e293b", "rgba(186,214,246,0.55)", 1.3);
      // Body
      this.arcRoundRect(carCx - 30 * s, carCy - 4 * s, 60 * s, 20 * s, 6 * s, "#0f172a", "rgba(226,232,240,0.68)", 1.3);
      // Light bar
      this.arcRoundRect(carCx - 26 * s, carCy + 1 * s, 52 * s, 3.5 * s, 1.5 * s,
        hasLead ? "rgba(251, 146, 60, 0.90)" : "rgba(148, 163, 184, 0.65)", null, 0);
      // License strip
      this.arcRoundRect(carCx - 9 * s, carCy + 9 * s, 18 * s, 3.2 * s, 1.5 * s, "rgba(226,232,240,0.75)", null, 0);
      ctx.restore();
    }

    drawArcBottomBar(ox, y, w, h, padX, s, st, hud, skin) {
      const ctx = this.ctx;
      ctx.save();
      ctx.fillStyle = "rgba(8, 16, 28, 0.88)";
      ctx.fillRect(ox, y, w, h);
      ctx.fillStyle = "rgba(186, 214, 246, 0.14)";
      ctx.fillRect(ox, y, w, 1);

      const midY = y + h / 2 + 1 * s;
      const setSpd = hud.cruiseSet && hud.setSpeed > 0 ? Math.round(hud.setSpeed) : null;
      const gapIdx = Number.isFinite(st.followGap) ? clamp(Math.round(st.followGap), 0, 3) : null;
      const gapLv = gapIdx != null ? gapIdx + 1 : null;
      const actDeg = Number.isFinite(st.steeringAngleDeg) ? Number(st.steeringAngleDeg) : 0;
      const hasDes = Number.isFinite(st.steeringAngleDesiredDeg);
      const desDeg = hasDes ? Number(st.steeringAngleDesiredDeg) : 0;
      const accel = Number.isFinite(st.aEgo) ? Number(st.aEgo) : (Number.isFinite(hud.accel) ? Number(hud.accel) : 0);

      // Left: Cruise set speed
      let lx = ox + padX;
      ctx.beginPath();
      ctx.arc(lx + 11 * s, midY, 10 * s, Math.PI * 0.82, Math.PI * 2.18);
      ctx.strokeStyle = "#86efac";
      ctx.lineWidth = 2 * s;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(lx + 11 * s, midY);
      ctx.lineTo(lx + 17 * s, midY - 6 * s);
      ctx.stroke();
      this.arcText("设定", lx + 28 * s, midY + 1 * s, 14 * s, "rgba(203, 213, 225, 0.82)", 500, "left", "middle");
      this.arcText(setSpd != null ? String(setSpd) : "--", lx + 64 * s, midY, 24 * s, "#f8fafc", 400, "left", "middle");

      // Follow distance bars
      const gx = lx + 128 * s;
      this.arcText("车距", gx, midY + 1 * s, 14 * s, "rgba(203, 213, 225, 0.82)", 500, "left", "middle");
      const bColors = ["#34d399", "#38bdf8", "#60a5fa", "#818cf8"];
      for (let i = 0; i < 4; i += 1) {
        const bh = (8 + i * 3.8) * s;
        this.arcRoundRect(gx + 36 * s + i * 10 * s, midY + 9 * s - bh, 6 * s, bh, 2 * s,
          (gapLv != null && i < gapLv) ? bColors[i] : "rgba(148,163,184,0.28)", null, 0);
      }
      this.arcText(gapLv != null ? String(gapLv) : "--", gx + 84 * s, midY, 20 * s, "#f8fafc", 400, "left", "middle");

      // Vertical dividers framing center steer readouts
      ctx.fillStyle = "rgba(255,255,255,0.16)";
      ctx.fillRect(ox + w * 0.30, y + 12 * s, 1, h - 24 * s);
      ctx.fillRect(ox + w * 0.50, y + 12 * s, 1, h - 24 * s);
      ctx.fillRect(ox + w * 0.70, y + 12 * s, 1, h - 24 * s);

      // Center-left: Actual steer angle
      const alx = ox + w * 0.40;
      const actDir = Math.abs(actDeg) < 0.05 ? "" : (actDeg > 0 ? "左 " : "右 ");
      this.arcRoundRect(alx - 74 * s, midY - 6 * s, 4 * s, 12 * s, 2 * s, "#38bdf8", null, 0);
      this.arcText("实角", alx - 62 * s, midY + 1 * s, 13.5 * s, "rgba(203, 213, 225, 0.80)", 500, "left", "middle");
      this.arcText(`${actDir}${Math.abs(actDeg).toFixed(1)}°`, alx + 68 * s, midY, 19 * s, "#f8fafc", 400, "right", "middle");

      // Center-right: Target steer angle
      const arx = ox + w * 0.60;
      const desDir = !hasDes ? "" : (Math.abs(desDeg) < 0.05 ? "" : (desDeg > 0 ? "左 " : "右 "));
      ctx.save();
      ctx.translate(arx - 72 * s, midY);
      ctx.rotate(Math.PI / 4);
      ctx.strokeStyle = "#fde68a";
      ctx.lineWidth = 1.6 * s;
      ctx.strokeRect(-4 * s, -4 * s, 8 * s, 8 * s);
      ctx.restore();
      this.arcText("目标", arx - 60 * s, midY + 1 * s, 13.5 * s, "rgba(203, 213, 225, 0.80)", 500, "left", "middle");
      this.arcText(hasDes ? `${desDir}${Math.abs(desDeg).toFixed(1)}°` : "--", arx + 68 * s, midY, 19 * s, "#f8fafc", 400, "right", "middle");

      // Right: Acceleration
      const rx = ox + w - padX;
      const sign = accel >= 0 ? "+" : "";
      this.arcText("米/秒²", rx, midY + 2 * s, 13 * s, "rgba(203, 213, 225, 0.78)", 500, "right", "middle");
      this.arcText(`${sign}${accel.toFixed(2)}`, rx - 62 * s, midY, 22 * s,
        accel >= 0.05 ? "#f8fafc" : (accel <= -0.05 ? "#fde68a" : "#e2e8f0"), 400, "right", "middle");
      this.arcText("加速度", rx - 148 * s, midY + 1 * s, 14 * s, "rgba(203, 213, 225, 0.80)", 500, "right", "middle");
      ctx.restore();
    }

    drawHeader(skin) {
      const ctx = this.ctx;
      const gradient = ctx.createLinearGradient(0, this.content.y, 0, this.y(300));
      gradient.addColorStop(0, `rgba(0,0,0,${skin.headerAlpha / 255})`);
      gradient.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = gradient;
      ctx.fillRect(this.content.x, this.content.y, this.content.w, this.y(300) - this.content.y);
    }

    // ---------------------------------------------------------------------
    // Cockpit layout (the `sunnypilot-onroad` look)
    //
    // A status bar, a card beside each side of the road and a mode pill under
    // the path. The sections are described as (height, draw) pairs and only
    // measured when they have a real value to show, so the card shrinks instead
    // of printing an empty row: that is what the reference screenshots do when
    // the car has no radar, no road name or no trip yet.
    // ---------------------------------------------------------------------
    cockpitCard(skin, x, y, width, sections) {
      const live = sections.filter((section) => section.height > 0);
      if (!live.length) return;
      const ctx = this.ctx;
      const pad = COCKPIT_PAD * this.k;
      const left = this.x(x);
      const cardWidth = width * this.k;
      let height = 2 * pad;
      for (const section of live) height += section.height * this.k;
      height += (live.length - 1) * COCKPIT_GAP * this.k;

      this.roundedRect(left, this.y(y), cardWidth, height, COCKPIT_RADIUS, skin.panel, skin.panelBorder,
        2 * this.k);

      // A translated label is often twice as long as the English, so the body of a
      // card is clipped to the card: a row that is still too wide stops at the
      // border instead of printing over the road.
      ctx.save();
      ctx.beginPath();
      ctx.rect(left, this.y(y), cardWidth, height);
      ctx.clip();
      let top = this.y(y) + pad;
      live.forEach((section, index) => {
        if (index > 0) {
          ctx.fillStyle = skin.divider;
          ctx.fillRect(left + pad, top - (COCKPIT_GAP / 2) * this.k, cardWidth - 2 * pad, 1 * this.k);
        }
        section.draw(top, section.height * this.k, left + pad, cardWidth - 2 * pad);
        top += section.height * this.k + COCKPIT_GAP * this.k;
      });
      ctx.restore();
    }

    // -- text that has to fit --------------------------------------------------
    textWidth(value, size, weight = 600) {
      this.ctx.font = this.font(size, weight);
      return this.ctx.measureText(String(value)).width;
    }

    // Draw a string inside maxWidth, shrinking the font first and only then
    // cutting it short. Every cockpit value goes through this: the reference
    // layout is measured in device pixels, but the strings it holds are the
    // translated ones, and those have no fixed length.
    // Height of one line, measured the way the browser will draw it. The CJK
    // fallback face has a much taller line box than Inter, so anything that stacks
    // two strings needs the real metrics instead of a constant.
    textBox(text, size, weight = 600) {
      const ctx = this.ctx;
      ctx.font = this.font(size, weight);
      const metrics = ctx.measureText(String(text));
      const ascent = metrics.fontBoundingBoxAscent ?? metrics.actualBoundingBoxAscent;
      const descent = metrics.fontBoundingBoxDescent ?? metrics.actualBoundingBoxDescent;
      return ascent + descent;
    }

    // A glyph the browser loaded from HUD_ICONS. Returns false while the picture
    // is still decoding, so a caller can fall back to text on the first frames.
    drawPicture(name, x, y, width, height, alpha = 1) {
      const image = this.icons[name];
      if (!image || !image.complete || !image.naturalWidth) return false;
      const ctx = this.ctx;
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.drawImage(image, x, y, width, height);
      ctx.restore();
      return true;
    }

    drawIcon(name, x, y, size, alpha = 0.92) {
      return this.drawPicture(name, x, y - size / 2, size, size, alpha);
    }

    textFitted(value, x, y, size, color, weight, align, baseline, maxWidth) {
      let chosen = size;
      let text = String(value);
      let width = this.textWidth(text, chosen, weight);
      while (width > maxWidth && chosen > size * 0.72) {
        chosen *= 0.94;
        width = this.textWidth(text, chosen, weight);
      }
      // Still too long: drop characters until the shortened string plus its
      // ellipsis fits, so a clipped word always reads as a clipped word.
      if (width > maxWidth) {
        while (text.length > 1 && this.textWidth(`${text}…`, chosen, weight) > maxWidth) {
          text = text.slice(0, -1);
        }
        text = `${text}…`;
        width = this.textWidth(text, chosen, weight);
      }
      this.text(text, x, y, chosen, color, weight, align, baseline);
      return width;
    }

    // A "label: value" line that ends at the edge of its card. The pair shrinks
    // together, and only when even the smallest size is too wide does the value
    // lose characters: the label is the part a driver can infer.
    cockpitRow(x, y, label, value, size, skin, maxWidth) {
      let chosen = size;
      while (chosen > size * 0.72 && this.textWidth(`${label}: ${value}`, chosen, 600) > maxWidth) {
        chosen *= 0.94;
      }
      const prefix = `${label}: `;
      const labelWidth = this.textWidth(prefix, chosen, 500);
      this.text(prefix, x, y, chosen, skin.muted, 500, "left");
      this.textFitted(value, x + labelWidth, y, chosen, skin.white, 700, "left", "middle",
        Math.max(20 * this.k, maxWidth - labelWidth));
    }

    // value above its label, the shape the reference uses inside the cards.
    cockpitStack(x, y, label, value, skin, maxWidth) {
      this.textFitted(label, x, y, 20, skin.muted, 500, "left", "top", maxWidth);
      this.textFitted(value, x, y + 28 * this.k, 28, skin.white, 700, "left", "top", maxWidth);
    }

    drawCockpitBar(skin) {
      const ctx = this.ctx;
      const state = this.state;
      const hud = state.hud;
      const height = COCKPIT_BAR * this.k;
      ctx.fillStyle = "rgba(6, 9, 14, 0.88)";
      ctx.fillRect(this.content.x, this.content.y, this.content.w, height);
      const mid = this.content.y + height / 2;
      // The status colour is a band drawn centred on the content rect, so the bar
      // has to clear half of it plus the corner's rounding.
      const left = this.content.x + COCKPIT_EDGE * this.k;
      const right = this.content.x + this.content.w - COCKPIT_EDGE * this.k;

      // centre first: the side groups are measured against what the pill leaves
      const status = hud.status || "disengaged";
      const parts = [tr(STATUS_LABEL[status] || status)];
      if (hud.cruiseSet > 0) {
        parts.push(`${tr("Cruise")} ${Math.round(hud.setSpeed)} ${hud.isMetric ? "km/h" : "mph"}`);
      }
      const badges = [];
      if (hud.scc && hud.scc.vision !== "disabled") badges.push("SCC-V");
      if (hud.scc && hud.scc.map !== "disabled") badges.push("SCC-M");
      if (badges.length) parts.push(badges.join(" · "));
      const pillText = parts.join(" | ");
      const pillWidth = this.textWidth(pillText, 26, 600) + 96 * this.k;
      const pillHeight = 48 * this.k;
      const pillX = this.cx() - pillWidth / 2;
      const color = statusColor(skin, status);
      this.roundedRect(pillX, mid - pillHeight / 2, pillWidth, pillHeight, 0.5, "rgba(6, 9, 14, 0.72)",
        color, 3 * this.k);
      ctx.beginPath();
      ctx.arc(pillX + 30 * this.k, mid, 9 * this.k, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      this.text(pillText, pillX + 50 * this.k, mid, 26, skin.white, 600, "left");

      // left: brand, version, the connection the device has and the GPS state
      let x = left;
      const version = state.version ? `v${state.version}` : "";
      this.text("sunnypilot", x, mid - 12 * this.k, 28, skin.white, 700, "left");
      if (version) this.text(version, x, mid + 16 * this.k, 20, skin.muted, 500, "left");
      x += this.textWidth("sunnypilot", 28, 700) + 26 * this.k;
      const NETWORK_LABEL = { wifi: "WiFi", cell2G: "2G", cell3G: "3G", cell4G: "4G", cell5G: "5G", ethernet: "LAN" };
      const network = NETWORK_LABEL[state.networkType] || "";
      const iconSize = 25 * this.k;
      const leftLimit = pillX - 24 * this.k;
      if (network && x < leftLimit) {
        // The reference puts the signal picture before the operator text; the
        // ethernet case reuses the Wi-Fi arcs because it is also a fixed link.
        const icon = state.networkType === "cell2G" || state.networkType === "cell3G"
          || state.networkType === "cell4G" || state.networkType === "cell5G" ? "cell" : "wifi";
        x += (this.drawIcon(icon, x, mid, iconSize) ? iconSize : 0) + 9 * this.k;
        if (x + this.textWidth(network, 22, 500) <= leftLimit) {
          this.text(network, x, mid, 22, skin.muted, 500, "left");
          x += this.textWidth(network, 22, 500) + 24 * this.k;
        }
      }
      if (hud.gpsOk) {
        // Satellite count is a device reading, not a fake: when the topic does
        // not carry it the label stops after "GPS fix" instead of printing 0.
        const sat = state.satCount > 0 ? ` (${state.satCount} Sat)` : "";
        const label = `${tr("GPS fix")}${sat}`;
        if (x + this.textWidth(label, 22, 500) <= leftLimit) {
          this.text(label, x, mid, 22, skin.muted, 500, "left");
        }
      }

      // right: what the browser is doing plus the wall clock. The least useful
      // reading goes first when the strip runs out of room.
      const ambient = (state.ambientTempC > -900 && state.ambientTempC !== null && state.ambientTempC !== undefined)
        ? `  ${Math.round(state.ambientTempC)}°C` : "";
      const clock = `${this.clock()}${ambient}`;
      const clockWidth = this.textWidth(clock, 28, 700);
      this.text(clock, right, mid - 14 * this.k, 28, skin.white, 700, "right");
      const telemetry = [];
      if (this.fps > 0) telemetry.push(`${Math.round(this.fps)} ${tr("FPS")}`);
      // Orin reports its GPU clock straight from devfreq; a desktop has no such
      // node and falls back to the usage percentage the device publishes.
      if (state.gpuClockMhz > 0) telemetry.push(`GPU ${Math.round(state.gpuClockMhz)}MHz`);
      else if (state.gpuUsagePct >= 0) telemetry.push(`GPU ${Math.round(state.gpuUsagePct)}%`);
      const temp = state.cpuTempC;
      if (temp !== null && temp !== undefined) telemetry.push(`CPU ${Math.round(temp)}°C`);
      if (state.voltageV > 0) telemetry.push(`${state.voltageV.toFixed(1)}V`);
      const room = right - (pillX + pillWidth) - 40 * this.k - clockWidth;
      while (telemetry.length > 1 && this.textWidth(telemetry.join(" · "), 20, 500) > Math.max(0, room)) {
        telemetry.shift();
      }
      if (telemetry.length) {
        this.textFitted(telemetry.join(" · "), right, mid + 16 * this.k, 20, skin.muted, 500, "right",
          Math.max(0, room));
      }
    }

    clock() {
      const now = new Date();
      const pad2 = (value) => String(value).padStart(2, "0");
      return `${pad2(now.getHours())}:${pad2(now.getMinutes())}`;
    }

    drawCockpitLeft(hud, skin) {
      const state = this.state;
      const sections = [
        {
          // The cluster: current speed, the set speed capsule and the limit sign.
          // Each block is placed after the measured width of the one before it, so
          // a three digit speed never pushes the capsule into the sign.
          height: 240,
          draw: (top, height, x, width) => {
            const unit = hud.isMetric ? "km/h" : "mph";
            const speedText = String(Math.round(num(hud.speed)));
            const limit = hud.speedLimit || {};
            const showSign = Boolean(limit.mode && (limit.valid || limit.lastValid));
            const showCapsule = Boolean(hud.cruiseAvailable);
            const gap = 16 * this.k;
            // The cluster is one row of three blocks. The sign keeps a fixed
            // column - wide enough for its two captions - the capsule may shrink to
            // its minimum, and the speed number gives way first, which is also the
            // block whose size the reference varies.
            const signColumn = showSign ? 138 * this.k : 0;
            const signRadius = 42 * this.k;
            const setValue = hud.cruiseSet > 0 ? String(Math.round(hud.setSpeed)) : "–";
            const setLabel = tr("SET");
            // The label sits above the number, so the capsule only has to be as wide
            // as the wider of the two strings.
            const capsuleMin = 100 * this.k;
            const capsuleFull = Math.max(capsuleMin,
              Math.max(this.textWidth(setLabel, 22, 600), this.textWidth(setValue, 46, 700)) + 40 * this.k);
            const room = width - signColumn - (showCapsule ? gap + capsuleMin : 0);
            let size = 136;
            let speedWidth = this.textWidth(speedText, size, 700);
            while (size > 96 && speedWidth > Math.min(196 * this.k, room - gap)) {
              size -= 8;
              speedWidth = this.textWidth(speedText, size, 700);
            }
            const capsuleWidth = showCapsule
              ? Math.min(capsuleFull, Math.max(capsuleMin, width - signColumn - speedWidth - 2 * gap))
              : 0;

            this.text(speedText, x, top + 10 * this.k, size, skin.white, 700, "left", "top");
            this.text(unit, x, top + height - 12 * this.k, 30, skin.muted, 500, "left", "bottom");

            if (showCapsule) {
              const boxX = x + speedWidth + gap;
              const pad = 11 * this.k;
              const labelSize = 22;
              const valueSize = 46;
              // Both lines are placed from their measured heights, so the label can
              // never land on the number - the CJK fallback face is a lot taller
              // than Inter at the same pixel size.
              const labelBox = this.textBox(setLabel, labelSize, 600);
              const valueBox = this.textBox(setValue, valueSize, 700);
              const lineGap = 5 * this.k;
              const boxH = pad * 2 + labelBox + lineGap + valueBox;
              // No up/down arrows: the capsule is a readout, not a control, so it is
              // centred on the speed number it belongs to instead of on the row.
              const capHeight = 0.72 * size * FONT_SCALE * this.k;
              const boxY = top + 10 * this.k + (capHeight - boxH) / 2;
              this.roundedRect(boxX, boxY, capsuleWidth, boxH, 0.3, "rgba(18, 34, 52, 0.85)",
                skin.accent, 3 * this.k);
              const inner = capsuleWidth - 20 * this.k;
              this.textFitted(setLabel, boxX + capsuleWidth / 2, boxY + pad, labelSize, skin.muted,
                600, "center", "top", inner);
              this.textFitted(setValue, boxX + capsuleWidth / 2, boxY + pad + labelBox + lineGap,
                valueSize, hud.cruiseSet > 0 ? skin.white : skin.darkGrey, 700, "center", "top", inner);
            }

            if (!showSign) return;
            const signLeft = x + width - signColumn;
            const cx = signLeft + signColumn / 2;
            const cy = top + signRadius + 14 * this.k;
            const ctx = this.ctx;
            ctx.beginPath();
            ctx.arc(cx, cy, signRadius, 0, Math.PI * 2);
            ctx.fillStyle = "#ffffff";
            ctx.fill();
            ctx.lineWidth = signRadius * 0.24;
            ctx.strokeStyle = "#eb2020";
            ctx.stroke();
            const value = Math.round(num(limit.last) * (hud.isMetric ? 1 : KM_TO_MILE));
            this.text(value, cx, cy, String(value).length >= 3 ? 40 : 48, "#000000", 700);
            this.textFitted(tr("Current limit"), cx, cy + signRadius + 18 * this.k, 20, skin.muted, 500,
              "center", "top", signColumn);
            this.textFitted(`${value} ${unit}`, cx, cy + signRadius + 44 * this.k, 22, skin.white, 600,
              "center", "top", signColumn);
          },
        },
        {
          // steering angle, the lateral control state and the torque bar
          height: 176,
          draw: (top, height, x, width) => {
            const glyph = 40 * this.k;
            this.wheelGlyph(x + glyph, top + height / 2 - 16 * this.k, glyph, skin);
            const textX = x + glyph * 2 + 24 * this.k;
            const textWidth = width - (textX - x);
            const mads = (hud.mads && hud.mads.state) || hud.status;
            const angle = num(state.steeringAngleDeg);
            const angleText = `${angle > 0.05 ? "+" : angle < -0.05 ? "-" : ""}${fixed(Math.abs(angle), 1)}°`;
            const rows = [
              [tr("Steering angle"), angleText],
            ];
            // The EPS torque is a device reading; when the car does not publish it
            // the row disappears and the remaining rows keep their spacing.
            const steeringTorque = num(state.steeringTorqueNm, -999);
            if (steeringTorque >= 0) {
              rows.push([tr("Torque"), `${fixed(steeringTorque, 1)} Nm`]);
            }
            rows.push([tr("MADS"), tr(MADS_LABEL[mads] || STATUS_LABEL[mads] || mads)]);
            let y = top + 24 * this.k;
            for (const [label, value] of rows) {
              this.cockpitRow(textX, y, label, value, 24, skin, textWidth);
              y += 40 * this.k;
            }
            if (!hud.toggles.torqueBar) return;
            const barW = textWidth - 64 * this.k;
            const barY = y + 2 * this.k;
            this.roundedRect(textX, barY, barW, 13 * this.k, 0.5, "rgba(255,255,255,0.14)", null, 0);
            const torque = clamp(num(hud.torque), -1, 1);
            const centre = textX + barW / 2;
            const span = (barW / 2) * Math.abs(torque);
            if (span > 0.5) {
              this.roundedRect(torque >= 0 ? centre : centre - span, barY, span, 13 * this.k, 0.5,
                statusColor(skin, hud.status || "disengaged"), null, 0);
            }
            this.text(`${Math.round(Math.abs(torque) * 100)}%`, textX + barW + 12 * this.k, barY + 6 * this.k,
              24, skin.white, 600, "left");
          },
        },
        {
          // the car with the sensors that watch it. This is also where the cockpit
          // skin shows the turn signals: the device's own blinker widgets sit on the
          // speed cluster, which the cards have already taken over.
          height: hud.toggles.blindSpot || hud.toggles.turnSignals || hud.radarOk !== undefined ? 280 : 0,
          draw: (top, height, x, width) => {
            const cx = x + width / 2;
            this.carGlyph(cx, top + (height - 34 * this.k) / 2, skin, hud, (height - 40 * this.k) / 2);
            const status = [];
            if (hud.radarOk !== undefined) status.push(`${tr("Front radar")}: ${tr(hud.radarOk ? "Online" : "Fault")}`);
            if (hud.toggles.blindSpot) {
              const blind = hud.turnSignals && (hud.turnSignals.leftBlindspot || hud.turnSignals.rightBlindspot);
              status.push(`${tr("Blind spot")}: ${tr(blind ? "Occupied" : "Clear")}`);
            }
            this.textFitted(status.join("   |   "), cx, top + height - 10 * this.k, 22, skin.muted, 500,
              "center", "bottom", width);
          },
        },
      ];
      this.cockpitCard(skin, COCKPIT_LEFT, COCKPIT_TOP, COCKPIT_WIDTH_LEFT, sections);
    }

    drawCockpitRight(hud, skin) {
      const state = this.state;
      const lead = state.lead;
      const trip = state.trip;
      const sections = [
        {
          height: lead ? 196 : 0,
          draw: (top, height, x, width) => {
            const vEgo = handSpeedMs(hud, state);
            const gap = vEgo > 1 ? num(lead.dRel) / vEgo : -1;
            this.cockpitRow(x, top + 12 * this.k, tr("Time gap"),
              gap > 0 ? `${gap.toFixed(1)}s` : tr("Standstill"), 24, skin, width);
            const distance = String(Math.round(num(lead.dRel) * (hud.isMetric ? 1 : METER_TO_FOOT)));
            const unit = hud.isMetric ? "m" : "ft";
            this.text(distance, x, top + height - 50 * this.k, 70, skin.white, 700, "left", "bottom");
            this.text(unit, x + this.textWidth(distance, 70, 700) + 10 * this.k, top + height - 50 * this.k,
              30, skin.muted, 500, "left", "bottom");
            this.textFitted(lead.radar ? tr("Radar fusion") : tr("Vision tracking"), x,
              top + height - 10 * this.k, 22, skin.muted, 500, "left", "bottom", width);
          },
        },
        {
          // The rose draws the same two numbers the rows spell out, so neither of
          // them has to share a line and no label can run out of card.
          height: 196,
          draw: (top, height, x, width) => {
            const glyph = 40 * this.k;
            this.gForceGlyph(x + glyph, top + height / 2, glyph, hud, skin);
            const textX = x + glyph * 2 + 24 * this.k;
            const textWidth = width - (textX - x);
            const lat = num(hud.latAccel) / 9.81;
            const lon = num(state.aEgo) / 9.81;
            // The G belongs to the label, not to both halves of the row: the
            // reference prints "0.080G lat" once, so the value stays a number.
            const rows = [
              [tr("Lateral G"), fixed(lat, 2)],
              [tr("Longitudinal G"), fixed(lon, 2)],
              [tr("Yaw rate"), `${fixed(num(hud.yawRate) * 57.2958, 1)}°/s`],
            ];
            let y = top + height / 2 - 44 * this.k;
            for (const [label, value] of rows) {
              this.cockpitRow(textX, y, label, value, 24, skin, textWidth);
              y += 44 * this.k;
            }
          },
        },
        {
          height: trip && trip.distanceM >= 0 ? 176 : 0,
          draw: (top, height, x, width) => {
            const metric = hud.isMetric;
            const speedUnit = metric ? "km/h" : "mph";
            const columns = [x, x + width / 2];
            const tripMeters = num(trip.distanceM);
            const cells = [
              [tr("Trip distance"),
                `${(metric ? tripMeters / 1000 : tripMeters * METER_TO_MILE).toFixed(1)} ${metric ? "km" : "mi"}`],
              [tr("Duration"), `${Math.round(num(trip.durationS) / 60)} ${tr("min")}`],
              [tr("Average speed"), trip.avgKph >= 0 ? `${Math.round(trip.avgKph * (metric ? 1 : KM_TO_MILE))} ${speedUnit}` : "–"],
            ];
            cells.forEach(([label, value], index) => {
              this.cockpitStack(columns[index % 2], top + 8 * this.k + Math.floor(index / 2) * 80 * this.k,
                label, value, skin, width / 2 - 12 * this.k);
            });
          },
        },
        {
          height: hud.compassDeg >= 0 || (hud.roadName && hud.toggles.roadName) ? 150 : 0,
          draw: (top, height, x, width) => {
            this.compassStrip(x, top + 36 * this.k, width, hud, skin);
            let cursor = x;
            if (hud.compassDeg >= 0) {
              const bearing = hud.compassDeg;
              cursor += this.textFitted(`${compassName(bearing)} ${Math.round(bearing)}°`, x,
                top + height - 12 * this.k, 24, skin.white, 600, "left", "bottom", width);
            }
            if (hud.roadName && hud.toggles.roadName && cursor < x + width - 40 * this.k) {
              this.textFitted(hud.roadName, cursor + 16 * this.k, top + height - 12 * this.k, 22,
                skin.muted, 500, "left", "bottom", x + width - cursor - 16 * this.k);
            }
          },
        },
      ];
      this.cockpitCard(skin, this.cockpitRight(), COCKPIT_TOP, COCKPIT_WIDTH, sections);
    }

    // The band between the two cards, in device reference pixels. `band` is 0
    // for the navigation instruction and 1 for the lane guidance strip. Both
    // spans are already clear of the cards, so a widget only has to centre
    // itself inside its band.
    cockpitGuideRect(band = 0) {
      const top = band === 1 ? COCKPIT_LANE_TOP : COCKPIT_GUIDE_TOP;
      const height = band === 1 ? COCKPIT_LANE_HEIGHT : COCKPIT_NAV_HEIGHT;
      const left = this.x(COCKPIT_GUIDE_LEFT);
      return {
        x: left,
        y: this.y(top),
        w: this.x(this.cockpitRight() - COCKPIT_GAP) - left,
        h: height * this.k,
      };
    }

    drawCockpitCurve(hud, skin) {
      const model = this.model;
      if (!model || !model.curvature) return;
      const curvature = num(model.curvature);
      if (Math.abs(curvature) < 1 / 1500) return;
      // The model reports curvature in 1/m; the card speaks the unit the driver set.
      const radius = (1 / Math.abs(curvature)) * (hud.isMetric ? 1 : METER_TO_FOOT);
      const label = `${tr("Curve ahead")}  R=${Math.round(radius)} ${hud.isMetric ? "m" : "ft"}`;
      // The curve banner is a navigation instruction, so it lives in the nav band
      // and never grows past it: a long radius shrinks the row instead of pushing
      // into a card.
      const band = this.cockpitGuideRect(0);
      const width = Math.min(band.w, this.textWidth(label, 26, 600) + 116 * this.k);
      const height = Math.min(band.h, 58 * this.k);
      const x = band.x + (band.w - width) / 2;
      const y = band.y + (band.h - height) / 2;
      this.roundedRect(x, y, width, height, 0.3, "rgba(6, 9, 14, 0.78)", skin.panelBorder, 2 * this.k);
      this.textFitted(label, x + 72 * this.k, y + height / 2, 26, skin.white, 600, "left", "middle",
        width - 72 * this.k - 14 * this.k);
      // A positive curvature bends to the left, and the arrow says which way.
      this.chevron(x + 34 * this.k, y + height / 2, 18 * this.k, skin.accent, 0, curvature > 0 ? 1 : -1);
    }

    // The band under the navigation instruction is the lane guidance strip. A
    // turn the model sees is the only lane event the payload carries today, so
    // the strip stays empty unless there is one; the rest of the space is kept
    // for the navigation lane diagram that comes next.
    drawCockpitLane(hud, skin) {
      const direction = hud.turnDirection;
      if (direction !== "turnLeft" && direction !== "turnRight") return;
      const band = this.cockpitGuideRect(1);
      const label = direction === "turnLeft" ? tr("Lane change left") : tr("Lane change right");
      const width = Math.min(band.w, this.textWidth(label, 26, 600) + 96 * this.k);
      const height = Math.min(band.h, 56 * this.k);
      const x = band.x + (band.w - width) / 2;
      const y = band.y + (band.h - height) / 2;
      this.roundedRect(x, y, width, height, 0.35, "rgba(6, 9, 14, 0.78)", skin.accent, 2 * this.k);
      this.drawIcon(direction === "turnLeft" ? "turnLeft" : "turnRight",
        x + 16 * this.k, y + height / 2, 34 * this.k, 0.95);
      this.textFitted(label, x + 60 * this.k, y + height / 2, 26, skin.white, 600, "left", "middle",
        width - 60 * this.k - 14 * this.k);
    }

    drawCockpitMode(hud, skin) {
      // alert.py puts its banner across the bottom of the frame, and that is exactly
      // the strip this pill occupies. The banner is the louder of the two, so the
      // pill gives way while an alert owns the screen.
      const alert = hud.alert || {};
      if (alertSize(alert) !== "none" && alert.text1) return;

      const status = hud.status || "disengaged";
      const parts = ["EGO", tr(STATUS_LABEL[status] || status)];
      if (hud.toggles.torqueBar) parts.push(`${Math.round(Math.abs(clamp(num(hud.torque), -1, 1)) * 100)}%`);
      const text = parts.join(" · ");
      const width = this.textWidth(text, 26, 600) + 70 * this.k;
      const height = 54 * this.k;
      const x = this.cx() - width / 2;
      const y = this.content.y + this.content.h - height - 30 * this.k;
      const color = statusColor(skin, status);
      this.roundedRect(x, y, width, height, 0.5, "rgba(6, 9, 14, 0.80)", color, 2 * this.k);
      this.text(text, x + width / 2, y + height / 2, 26, skin.white, 600);
    }

    // -- modern floating HUD (sunnypilot-minimal / sunnypilot-glass) ---------
    // Both reference screenshots share one cluster: speed and set speed, then a
    // limit sign and the steering readout. Only the chrome differs, so the same
    // code draws the values and `skin.glass` decides whether they sit in a card.
    shadowText(value, x, y, size, color, weight = 600, align = "center", baseline = "middle") {
      const ctx = this.ctx;
      ctx.save();
      ctx.shadowColor = "rgba(0, 0, 0, 0.60)";
      ctx.shadowBlur = 8 * this.k;
      ctx.shadowOffsetY = 2 * this.k;
      this.text(value, x, y, size, color, weight, align, baseline);
      ctx.restore();
    }

    drawModernShade() {
      const ctx = this.ctx;
      const bottom = this.content.y + 240 * this.k;
      const gradient = ctx.createLinearGradient(0, this.content.y, 0, bottom);
      gradient.addColorStop(0, "rgba(0, 0, 0, 0.30)");
      gradient.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = gradient;
      ctx.fillRect(this.content.x, this.content.y, this.content.w, bottom - this.content.y);
    }

    drawModernCluster(hud, skin) {
      if (hud.toggles.hideVEgoUI) return;
      const state = this.state;
      const ctx = this.ctx;
      const glass = skin.glass;
      const cardX = this.x(MODERN_MARGIN);
      const cardY = this.y(MODERN_TOP);
      const cardW = MODERN_CARD_WIDTH * this.k;
      const cardH = MODERN_CARD_HEIGHT * this.k;
      const pad = glass ? 32 * this.k : 0;
      const rightLimit = glass ? cardX + cardW - pad : this.content.x + this.content.w - 30 * this.k;

      if (glass) {
        ctx.save();
        ctx.shadowColor = "rgba(70, 170, 230, 0.26)";
        ctx.shadowBlur = 22 * this.k;
        ctx.shadowOffsetY = 6 * this.k;
        this.roundedRect(cardX, cardY, cardW, cardH, 0.12, skin.panel, skin.panelBorder, 2 * this.k);
        ctx.restore();
        // A short cyan highlight on the top edge, the way the reference card
        // catches the sky instead of reading as a flat rectangle.
        const glint = ctx.createLinearGradient(cardX + cardW * 0.28, 0, cardX + cardW * 0.72, 0);
        glint.addColorStop(0, "rgba(120, 226, 255, 0)");
        glint.addColorStop(0.5, "rgba(120, 226, 255, 0.42)");
        glint.addColorStop(1, "rgba(120, 226, 255, 0)");
        ctx.fillStyle = glint;
        ctx.fillRect(cardX + cardW * 0.28, cardY, cardW * 0.44, 2 * this.k);
      }

      const left = cardX + pad + (glass ? 0 : 16 * this.k);
      const top = cardY + (glass ? 28 * this.k : 34 * this.k);
      const speedSize = glass ? 140 : 156;
      const speed = String(Math.round(num(hud.speed)));
      const speedWidth = this.textWidth(speed, speedSize, 700);
      this.shadowText(speed, left, top, speedSize, skin.white, 700, "left", "top");

      const unit = tr(hud.isMetric ? "km/h" : "mph");
      const unitSize = glass ? 38 : 40;
      const capsuleW = (glass ? 124 : 136) * this.k;
      const capsuleH = glass ? 84 * this.k : 72 * this.k;
      let capX = glass ? cardX + cardW - pad - capsuleW : left + speedWidth + 26 * this.k;
      const capY = glass ? cardY + 46 * this.k : top + 6 * this.k;
      const unitX = glass ? left + speedWidth + 12 * this.k : capX + 8 * this.k;
      const unitY = glass ? top + 116 * this.k : top + 138 * this.k;
      if (glass) {
        // The unit and the set-speed capsule share one row; measure the capsule
        // first and fit the unit into the space that is actually left, so a long
        // translated unit can never slide under the blue pill.
        const minCapX = unitX + this.textWidth(unit, unitSize, 500) + 18 * this.k;
        if (capX < minCapX) capX = minCapX;
        if (capX + capsuleW > rightLimit) capX = rightLimit - capsuleW;
        this.textFitted(unit, unitX, unitY, unitSize, skin.unitColor, 500, "left", "bottom",
          Math.max(20 * this.k, capX - unitX - 14 * this.k));
      } else {
        this.shadowText(unit, unitX, unitY, unitSize, skin.unitColor, 500, "left", "bottom");
      }
      this.drawModernSetSpeed(capX, capY, capsuleW, capsuleH, hud, skin);

      const rowY = glass ? cardY + 216 * this.k : top + 232 * this.k;
      if (glass) {
        ctx.fillStyle = skin.divider;
        ctx.fillRect(cardX + pad, cardY + 172 * this.k, cardW - 2 * pad, 1.5 * this.k);
      }

      const signSize = glass ? 78 * this.k : 90 * this.k;
      const signCx = left + signSize / 2;
      this.drawModernSpeedLimit(signCx, rowY, signSize, hud, skin);

      const angle = num(state ? state.steeringAngleDeg : 0);
      const angleText = `${angle > 0.05 ? "+" : angle < -0.05 ? "-" : ""}${fixed(Math.abs(angle), 1)}°`;
      let detail = angleText;
      const steeringTorque = num(state ? state.steeringTorqueNm : -999, -999);
      if (steeringTorque >= 0) detail += ` · ${fixed(steeringTorque, 1)} Nm`;
      const wheel = glass ? 36 * this.k : 40 * this.k;
      const detailWidth = this.textWidth(detail, 32, 600);

      let cursor = left + signSize + 24 * this.k;
      const direction = hud.turnDirection;
      if (direction === "turnLeft" || direction === "turnRight") {
        const icon = direction === "turnLeft" ? "turnLeft" : "turnRight";
        if (this.drawIcon(icon, cursor, rowY, 36 * this.k, 0.95)) cursor += 48 * this.k;
      } else if (hud.roadName && hud.toggles.roadName) {
        // The road name is the first thing to go when the row is tight: the
        // steering readout is the value the driver came for.
        const room = rightLimit - cursor - wheel - 16 * this.k - detailWidth - 18 * this.k;
        const roadMax = Math.min(glass ? 108 * this.k : 148 * this.k, room);
        if (roadMax > 72 * this.k) {
          cursor += this.textFitted(hud.roadName, cursor, rowY, 26, skin.muted, 500, "left", "middle",
            roadMax) + 16 * this.k;
        }
      }

      this.wheelGlyph(cursor + wheel / 2, rowY, wheel / 2, skin);
      cursor += wheel + 16 * this.k;
      const maxDetail = Math.max(20 * this.k, rightLimit - cursor);
      const usedDetail = this.shadowFitted(detail, cursor, rowY, 32, skin.white, 600, "left", "middle",
        maxDetail);

      const signals = (hud.turnSignals) || {};
      const blind = hud.toggles.blindSpot && (signals.leftBlindspot || signals.rightBlindspot);
      if (blind && cursor + usedDetail + 22 * this.k < rightLimit) {
        ctx.beginPath();
        ctx.arc(cursor + usedDetail + 14 * this.k, rowY, 7 * this.k, 0, Math.PI * 2);
        ctx.fillStyle = "#ffb547";
        ctx.fill();
      }
    }

    shadowFitted(value, x, y, size, color, weight, align, baseline, maxWidth) {
      const ctx = this.ctx;
      ctx.save();
      ctx.shadowColor = "rgba(0, 0, 0, 0.60)";
      ctx.shadowBlur = 8 * this.k;
      ctx.shadowOffsetY = 2 * this.k;
      const width = this.textFitted(value, x, y, size, color, weight, align, baseline, maxWidth);
      ctx.restore();
      return width;
    }

    drawModernSetSpeed(x, y, width, height, hud, skin) {
      const ctx = this.ctx;
      const gradient = ctx.createLinearGradient(0, y, 0, y + height);
      gradient.addColorStop(0, skin.setFillTop);
      gradient.addColorStop(1, skin.setFillBottom);
      ctx.save();
      if (!skin.glass) {
        ctx.shadowColor = "rgba(64, 140, 255, 0.45)";
        ctx.shadowBlur = 14 * this.k;
      }
      this.roundedRect(x, y, width, height, 0.5, gradient, null, 0);
      ctx.restore();
      this.roundedRect(x, y, width, height, 0.5, null, skin.setBorder, skin.glass ? 3.5 * this.k : 2.5 * this.k);
      const value = hud.cruiseSet ? String(Math.round(hud.setSpeed)) : "–";
      this.text(value, x + width / 2, y + height / 2, 54, skin.setText, 700);
    }

    drawModernSpeedLimit(cx, cy, size, hud, skin) {
      const limit = hud.speedLimit || {};
      const hasLimit = Boolean(limit.mode && (limit.valid || limit.lastValid));
      const metric = hud.isMetric;
      const conv = metric ? 1 : KM_TO_MILE;
      const value = hasLimit ? String(Math.round(num(limit.last) * conv)) : "–";
      const ctx = this.ctx;
      const radius = size / 2;

      if (metric) {
        ctx.beginPath();
        ctx.arc(cx, cy, radius, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff";
        ctx.fill();
        ctx.lineWidth = radius * 0.22;
        ctx.strokeStyle = hasLimit ? "#eb2020" : "#9aa3aa";
        ctx.stroke();
        this.text(value, cx, cy, value.length >= 3 ? radius * 0.86 : radius * 1.02,
          hasLimit ? "#111111" : "#8a939a", 700);
        return;
      }

      const boxW = size * 1.12;
      const boxH = size * 0.82;
      this.roundedRect(cx - boxW / 2, cy - boxH / 2, boxW, boxH, 0.14, "#ffffff", null, 0);
      this.roundedRect(cx - boxW / 2 + 5 * this.k, cy - boxH / 2 + 5 * this.k,
        boxW - 10 * this.k, boxH - 10 * this.k, 0.12, null, "#111111", 2 * this.k);
      this.text(tr("LIMIT"), cx, cy - boxH * 0.18, 20, "#111111", 600);
      this.text(value, cx, cy + boxH * 0.18, value.length >= 3 ? 34 : 40,
        hasLimit ? "#111111" : "#8a939a", 700);
    }

    drawModernBar(hud, skin) {
      const ctx = this.ctx;
      const state = this.state;
      const status = hud.status || "disengaged";
      const madsState = (hud.mads && hud.mads.state) || "";
      const laneActive = Boolean(hud.mads && hud.mads.available && madsState && madsState !== "disabled");
      const pillParts = [];
      if (laneActive) {
        pillParts.push(tr("Lane centering"));
        pillParts.push(hud.radarOk ? tr("Radar fusion") : tr(STATUS_LABEL[status] || status));
      } else {
        pillParts.push(tr(STATUS_LABEL[status] || status));
        if (hud.radarOk) pillParts.push(tr("Radar fusion"));
      }
      const text = pillParts.join(" · ");

      // What the browser is doing on one line, ending in the GPS signal bars.
      const rows = [];
      if (this.fps > 0) rows.push(`${Math.round(this.fps)} ${tr("FPS")}`);
      if (state && state.gpuClockMhz > 0) rows.push(`${Math.round(state.gpuClockMhz)} MHz`);
      else if (state && state.gpuUsagePct >= 0) rows.push(`GPU ${Math.round(state.gpuUsagePct)}%`);
      rows.push(this.clock());
      rows.push("GPS");

      // The pill is centred and both widgets hold translated strings of no fixed
      // length, so the row only fits at some window sizes and not others (a 4 K
      // window that is not maximised is the classic failure). Everything right
      // of the centre line must share it: half the pill, the whole strip, the
      // bars and their margins. Measure that half-plane in UI design px at full
      // size and give pill, strip, paddings, dot and bars one shared scale
      // factor; only after the font floor is reached do trailing entries go, the
      // GPS label first (the bars say it anyway).
      const designW = (value, size) => this.textWidth(value, size, 600) / this.k;
      const halfMargin = 34 + 15 + 12 + 38 + 36 + 24;  // pill right pad, half gap, strip gap, bars, margins
      const need1 = (items) => designW(text, 32) / 2 + designW(items.join("  ·  "), 28) + halfMargin;
      const avail = this.content.w / this.k / 2;
      let items = rows.slice();
      let fit = Math.min(1, avail / need1(items));
      while (fit < 0.55 && items.length > 1) {
        items = items.slice(0, -1);
        fit = Math.min(1, avail / need1(items));
      }
      fit = Math.max(0.55, fit);
      const kk = this.k * fit;

      const height = 70 * kk;
      const leftPad = 54 * kk;
      const width = this.textWidth(text, 32 * fit, 600) + leftPad + 34 * kk;
      const x = this.cx() - width / 2;
      const y = this.content.y + 26 * this.k;
      this.roundedRect(x, y, width, height, 0.5, skin.pillBg, skin.pillBorder, 2 * kk);
      const dot = statusColor(skin, status);
      ctx.save();
      ctx.shadowColor = dot;
      ctx.shadowBlur = 12 * kk;
      ctx.beginPath();
      ctx.arc(x + 32 * kk, y + height / 2, 9 * kk, 0, Math.PI * 2);
      ctx.fillStyle = dot;
      ctx.fill();
      ctx.restore();
      this.shadowText(text, x + leftPad, y + height / 2, 32 * fit, skin.white, 600, "left", "middle");

      const right = this.content.x + this.content.w - 36 * kk;
      const barsW = 38 * kk;
      const textRight = right - barsW - 12 * kk;
      if (items.length) {
        this.shadowText(items.join("  ·  "), textRight, y + height / 2, 28 * fit, skin.telemetry, 600, "right", "middle");
      }

      const gpsOk = Boolean(state && state.gpsOk);
      const barX = right - barsW;
      const barBase = y + height / 2 + 14 * kk;
      for (let i = 0; i < 4; i += 1) {
        const barH = (8 + i * 6) * kk;
        ctx.fillStyle = gpsOk ? "rgba(250, 253, 255, 0.94)" : "rgba(255, 255, 255, 0.34)";
        ctx.fillRect(barX + i * 10 * kk, barBase - barH, 6.5 * kk, barH);
      }
    }

    drawModernMode(hud, skin) {
      const alert = hud.alert || {};
      if (alertSize(alert) !== "none" && alert.text1) return;

      const status = hud.status || "disengaged";
      const madsState = (hud.mads && hud.mads.state) || "";
      const parts = [];
      if (hud.mads && hud.mads.available && madsState && madsState !== "disabled") {
        parts.push(`MADS ${tr(MADS_LABEL[madsState] || madsState)}`);
      } else {
        parts.push(tr(STATUS_LABEL[status] || status));
      }
      if (hud.radarOk) parts.push(tr("Radar fusion"));
      const text = parts.join(" · ");
      // Same row autofit as drawModernBar: measure first, scale pill+font as one.
      const need = this.textWidth(text, 29, 600) / this.k + 52 + 32 + 31 + 24;
      const fit = Math.max(0.55, Math.min(1, this.content.w / this.k / need));
      const kk = this.k * fit;
      const height = 62 * kk;
      const leftPad = 52 * kk;
      const width = this.textWidth(text, 29 * fit, 600) + leftPad + 32 * kk;
      const x = this.cx() - width / 2;
      const y = this.content.y + this.content.h - height - 30 * this.k;
      this.roundedRect(x, y, width, height, 0.5, skin.pillBg, skin.pillBorder, 2 * kk);
      const color = statusColor(skin, status);
      const ctx = this.ctx;
      ctx.save();
      ctx.shadowColor = color;
      ctx.shadowBlur = 10 * kk;
      ctx.beginPath();
      ctx.arc(x + 31 * kk, y + height / 2, 8 * kk, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.restore();
      this.shadowText(text, x + leftPad, y + height / 2, 29 * fit, skin.white, 600, "left", "middle");
    }

    // Blinkers live in the bottom corners of the frame in the modern skins; the
    // cluster has no room for the device's two blinker textures.
    drawModernSignals(hud, skin) {
      const signals = hud.turnSignals || {};
      if (!hud.toggles.turnSignals || this.now % 0.8 >= 0.4) return;
      const ctx = this.ctx;
      const size = 26 * this.k;
      const y = this.content.y + this.content.h - 76 * this.k;
      const color = skin.leadColor || "#ffb547";
      const draw = (side) => {
        const tipX = side < 0 ? this.content.x + 44 * this.k : this.content.x + this.content.w - 44 * this.k;
        const baseX = tipX - side * size;
        ctx.beginPath();
        ctx.moveTo(tipX, y);
        ctx.lineTo(baseX, y - size * 0.72);
        ctx.lineTo(baseX, y + size * 0.72);
        ctx.closePath();
        ctx.fillStyle = color;
        ctx.fill();
      };
      if (signals.leftBlinker) draw(-1);
      if (signals.rightBlinker) draw(1);
    }

    // -- cockpit glyphs ------------------------------------------------------
    chevron(x, y, size, color, up, side = 0) {
      const ctx = this.ctx;
      ctx.save();
      ctx.translate(x, y);
      if (side) ctx.rotate(side * Math.PI / 2);
      ctx.beginPath();
      ctx.moveTo(-size, up > 0 ? size : -size);
      ctx.lineTo(0, up > 0 ? -size : size);
      ctx.lineTo(size, up > 0 ? size : -size);
      ctx.lineWidth = 5 * this.k;
      ctx.strokeStyle = color;
      ctx.lineCap = "round";
      ctx.stroke();
      ctx.restore();
    }

    wheelGlyph(cx, cy, radius, skin) {
      const ctx = this.ctx;
      ctx.lineWidth = 6 * this.k;
      ctx.strokeStyle = skin.muted;
      ctx.beginPath();
      ctx.arc(cx, cy, radius, 0, Math.PI * 2);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(cx, cy, radius * 0.24, 0, Math.PI * 2);
      ctx.stroke();
      for (const angle of [Math.PI, 0, Math.PI / 2]) {
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(angle) * radius * 0.24, cy + Math.sin(angle) * radius * 0.24);
        ctx.lineTo(cx + Math.cos(angle) * radius, cy + Math.sin(angle) * radius);
        ctx.stroke();
      }
    }

    // The car seen from above with the arcs of the sensors that watch it. The
    // front arc is the longitudinal path, the two rear arcs are the blind spots.
    // `limit` is how far the glyph may reach from its centre, so the arcs can
    // never cross into the row of text under them.
    carGlyph(cx, cy, skin, hud, limit) {
      const ctx = this.ctx;
      const height = Math.min(190 * this.k, (limit * 2) / 1.34);
      const width = height * 0.5;
      const color = statusColor(skin, hud.status || "disengaged");
      // The reference draws a real top view. gen_cockpit_assets.py keeps the
      // same silhouette as vector art; the rounded rectangle is only the
      // fallback for the first frames, before the picture has decoded.
      if (!this.drawPicture("carTop", cx - width / 2, cy - height / 2, width, height)) {
        this.roundedRect(cx - width / 2, cy - height / 2, width, height, 0.35, "rgba(255,255,255,0.16)",
          skin.muted, 2 * this.k);
        for (const [x, y] of [[-1, -1], [1, -1], [-1, 1], [1, 1]]) {
          this.roundedRect(cx + x * width / 2 - 11 * this.k, cy + y * height / 2 - y * 26 * this.k - 11 * this.k,
            22 * this.k, height * 0.3, 0.5, "rgba(255,255,255,0.30)", null, 0);
        }
      }
      const signals = hud.turnSignals || {};
      // Front sensor cone above the car, then one cone per rear corner; the
      // blind-spot cones only light up when the model or the radar sees there.
      const arcs = [
        [-0.74, -0.26, this.state.lead || hud.radarOk ? color : skin.darkGrey, 1.34],
        [0.10, 0.40, signals.rightBlindspot ? "#ffb020" : "rgba(255,255,255,0.22)", 1.16],
        [0.60, 0.90, signals.leftBlindspot ? "#ffb020" : "rgba(255,255,255,0.22)", 1.16],
      ];
      for (const [from, to, arcColor, radiusScale] of arcs) {
        ctx.beginPath();
        ctx.arc(cx, cy, (height * radiusScale) / 2, from * Math.PI, to * Math.PI);
        ctx.lineWidth = 7 * this.k;
        ctx.strokeStyle = arcColor;
        ctx.stroke();
      }
      // Turn signals live here too: the device draws its blinker widgets beside the
      // speed readout, and in this skin the cards have replaced that cluster. The
      // 0.8 s period is the one turn_signal.py's blink uses.
      if (hud.toggles.turnSignals && this.now % 0.8 < 0.4) {
        for (const [side, on] of [[-1, signals.leftBlinker], [1, signals.rightBlinker]]) {
          if (!on) continue;
          const tip = cx + side * (width / 2 + 20 * this.k);
          const mid = cy - height * 0.18;
          ctx.beginPath();
          ctx.moveTo(tip, mid);
          ctx.lineTo(tip - side * 18 * this.k, mid - 12 * this.k);
          ctx.lineTo(tip - side * 18 * this.k, mid + 12 * this.k);
          ctx.closePath();
          ctx.fillStyle = skin.accent;
          ctx.fill();
        }
      }
    }

    gForceGlyph(cx, cy, radius, hud, skin) {
      const ctx = this.ctx;
      ctx.lineWidth = 2 * this.k;
      ctx.strokeStyle = "rgba(255,255,255,0.28)";
      for (const scale of [1, 0.6]) {
        ctx.beginPath();
        ctx.arc(cx, cy, radius * scale, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.moveTo(cx - radius, cy);
      ctx.lineTo(cx + radius, cy);
      ctx.moveTo(cx, cy - radius);
      ctx.lineTo(cx, cy + radius);
      ctx.stroke();
      const lat = clamp(num(hud.latAccel) / 9.81, -1, 1);
      const lon = clamp(num(this.state.aEgo) / 9.81, -1, 1);
      ctx.beginPath();
      ctx.arc(cx - lat * radius, cy - lon * radius, 7 * this.k, 0, Math.PI * 2);
      ctx.fillStyle = skin.accent;
      ctx.fill();
    }

    // A heading tape: the cardinal points slide under a fixed needle, which is
    // how the reference reads a compass without drawing a dial. `width` is the
    // card's own inner width, already in device pixels.
    compassStrip(x, cy, width, hud, skin) {
      const ctx = this.ctx;
      const bearing = hud.compassDeg >= 0 ? hud.compassDeg : 0;
      ctx.fillStyle = "rgba(255,255,255,0.10)";
      ctx.fillRect(x, cy - 22 * this.k, width, 44 * this.k);
      const span = 135;
      const perDegree = width / span;
      ctx.save();
      ctx.beginPath();
      ctx.rect(x, cy - 26 * this.k, width, 52 * this.k);
      ctx.clip();
      for (let degree = 0; degree < 360; degree += 15) {
        const delta = ((degree - bearing + 540) % 360) - 180;
        if (Math.abs(delta) > span / 2) continue;
        const markX = x + width / 2 + delta * perDegree;
        if (degree % 45 !== 0) {
          // Minor ticks fill the tape between the named points, so the strip
          // reads as a compass instead of a few floating labels.
          ctx.fillStyle = "rgba(255,255,255,0.32)";
          ctx.fillRect(markX - 0.75 * this.k, cy - 22 * this.k, 1.5 * this.k, 6 * this.k);
          continue;
        }
        const label = COMPASS_POINTS[degree / 45];
        const major = degree % 90 === 0;
        ctx.fillStyle = major ? skin.white : skin.muted;
        ctx.fillRect(markX - 1 * this.k, cy - 22 * this.k, 2 * this.k, major ? 14 * this.k : 8 * this.k);
        this.text(label, markX, cy + 6 * this.k, major ? 24 : 20, major ? skin.white : skin.muted, 600);
      }
      ctx.restore();
      ctx.fillStyle = skin.accent;
      ctx.beginPath();
      ctx.moveTo(x + width / 2 - 8 * this.k, cy - 26 * this.k);
      ctx.lineTo(x + width / 2 + 8 * this.k, cy - 26 * this.k);
      ctx.lineTo(x + width / 2, cy - 15 * this.k);
      ctx.closePath();
      ctx.fill();
    }

    drawCurrentSpeed(hud, skin) {
      const cx = this.cx();
      // Scaled to fit cleanly above the turn capsule whose bottom aligns flush
      // with the bottom edge of the left MAX/limit card (y = 46 + 220 = 266).
      this.text(Math.round(hud.speed), cx, this.y(96), 104, skin.white, 500);
      const unit = tr(hud.isMetric ? "km/h" : "mph");
      this.text(unit, cx, this.y(158), 26, "rgba(255,255,255,0.68)", 500);
    }

    // Unified vertical top-left card: MAX set speed (top) + Speed Limit sign (bottom)
    drawStockSpeedCard(hud, skin, status) {
      const showSet = hud.cruiseAvailable && !hud.toggles.hideVEgoUI;
      const limit = hud.speedLimit;
      const showLimit = Boolean(limit && limit.mode);
      if (!showSet && !showLimit) return;

      const ctx = this.ctx;
      const metric = hud.isMetric;
      const conv = metric ? 1 : KM_TO_MILE;
      const x = this.x(28);
      const y = this.y(40);
      const w = 166 * this.k;
      const setH = showSet ? 92 * this.k : 0;
      const limH = showLimit ? 110 * this.k : 0;
      const h = setH + limH;
      const radius = 24 * this.k;
      const lblX = x + 26 * this.k;
      const valX = x + 104 * this.k;

      ctx.save();
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(x, y, w, h, radius);
      else ctx.rect(x, y, w, h);
      ctx.fillStyle = "rgba(10, 15, 22, 0.72)";
      ctx.fill();
      ctx.lineWidth = Math.max(1.2, 2.0 * this.k);
      ctx.strokeStyle = "rgba(255, 255, 255, 0.16)";
      ctx.stroke();

      // Top row: compact vertical left label "最/大" + large set speed on right
      if (showSet) {
        let maxColor = "rgba(255,255,255,0.52)";
        let speedColor = "rgba(255,255,255,0.46)";
        if (hud.cruiseSet) {
          speedColor = skin.white;
          if (hud.setSpeedAssist.active) {
            speedColor = hud.setSpeedAssist.override ? "#919b95" : "#4ade80";
            maxColor = hud.setSpeedAssist.override ? "#919b95" : "#86efac";
          } else {
            maxColor = statusColor(skin, status);
          }
        }
        const sy = y + setH / 2;
        const maxWord = tr("MAX");
        if (maxWord.length === 2) {
          this.text(maxWord[0], lblX, sy - 12 * this.k, 18, maxColor, 600);
          this.text(maxWord[1], lblX, sy + 12 * this.k, 18, maxColor, 600);
        } else {
          this.text(maxWord, lblX, sy, 18, maxColor, 600);
        }
        const val = hud.cruiseSet ? String(Math.round(hud.setSpeed)) : "–";
        this.text(val, valX, sy + 1.5 * this.k, val.length >= 3 ? 39 : 48, speedColor, 700);
      }

      // Subtle horizontal divider between MAX and Speed Limit rows
      if (showSet && showLimit) {
        ctx.fillStyle = "rgba(255, 255, 255, 0.13)";
        ctx.fillRect(x + 18 * this.k, y + setH - 0.75, w - 36 * this.k, 1.5);
      }

      // Bottom row: compact vertical left label "限/速" + larger limit ring on right
      if (showLimit) {
        const hasLimit = Boolean(limit.valid || limit.lastValid);
        const lastValue = Math.round(num(limit.last) * conv);
        const finalLast = num(limit.finalLast) * conv;
        const overspeed = hasLimit && Math.round(finalLast) < Math.round(hud.speed);
        const val = hasLimit ? String(lastValue) : "--";
        const lcy = y + setH + limH / 2;
        const limWord = tr("限速");
        const limLblColor = hasLimit ? "rgba(255,255,255,0.68)" : "rgba(255,255,255,0.46)";
        if (limWord.length === 2) {
          this.text(limWord[0], lblX, lcy - 12 * this.k, 18, limLblColor, 600);
          this.text(limWord[1], lblX, lcy + 12 * this.k, 18, limLblColor, 600);
        } else {
          this.text(limWord, lblX, lcy, 17, limLblColor, 600);
        }
        const offset = Math.round(num(limit.offset) * conv);
        const sub = (hasLimit && offset !== 0) ? `${offset > 0 ? "+" : "-"}${Math.abs(offset)}` : "";

        if (hasLimit) {
          const textColor = (limit.mode >= 1 && overspeed) ? "#dc2626" : (!limit.valid ? "#6b7280" : "#111111");
          if (metric) {
            // Crisp 6.5px red ring fitted inside slimmer card
            const rOuter = 44 * this.k;
            const rInner = 37.5 * this.k;
            ctx.beginPath();
            ctx.arc(valX, lcy, rOuter, 0, Math.PI * 2);
            ctx.fillStyle = "#e52521";
            ctx.fill();
            ctx.beginPath();
            ctx.arc(valX, lcy, rInner, 0, Math.PI * 2);
            ctx.fillStyle = "#f8fafc";
            ctx.fill();
            this.text(val, valX, lcy + 1.5 * this.k, val.length >= 3 ? 33 : 42, textColor, 700);
            if (sub) {
              const pw = (sub.length >= 3 ? 38 : 32) * this.k;
              const ph = 22 * this.k;
              const px = valX + 35 * this.k - pw / 2;
              const py = lcy - 35 * this.k - ph / 2;
              ctx.beginPath();
              if (ctx.roundRect) ctx.roundRect(px, py, pw, ph, ph / 2);
              else ctx.rect(px, py, pw, ph);
              ctx.fillStyle = "#111827";
              ctx.fill();
              ctx.lineWidth = Math.max(1.2, 1.6 * this.k);
              ctx.strokeStyle = "rgba(255,255,255,0.65)";
              ctx.stroke();
              this.text(sub, px + pw / 2, py + ph / 2 + 0.5 * this.k, 13, "#ffffff", 700);
            }
          } else {
            const sw = 88 * this.k, sh = 90 * this.k;
            this.roundedRect(valX - sw / 2, lcy - sh / 2, sw, sh, 0.25, "#ffffff", "#111111", 2.5 * this.k);
            this.text(tr("LIMIT"), valX, lcy - 24 * this.k, 18, "#111111", 700);
            this.text(val, valX, lcy + 16 * this.k, 40, textColor, 700);
          }
        } else {
          const r = 41 * this.k;
          ctx.beginPath();
          ctx.arc(valX, lcy, r, 0, Math.PI * 2);
          ctx.lineWidth = Math.max(1.8, 3.8 * this.k);
          ctx.strokeStyle = "rgba(239, 68, 68, 0.36)";
          ctx.stroke();
          this.text("--", valX, lcy + 1.5 * this.k, 34, "rgba(255,255,255,0.44)", 600);
        }
      }
      ctx.restore();

      // Ahead speed limit tucked neatly underneath the unified card
      if (showLimit && limit.source === "map" && limit.aheadValid && num(limit.ahead) > 0 &&
          Math.round(num(limit.ahead)) !== Math.round(num(limit.last))) {
        const boxY = y + h + 14 * this.k;
        const boxH = 112 * this.k;
        this.roundedRect(x, boxY, w, boxH, 0.35, "rgba(8,12,18,0.72)", "rgba(255,255,255,0.22)", 2 * this.k);
        this.text(tr("AHEAD"), x + w / 2, boxY + 24 * this.k, 24, "#9ca3af", 600);
        this.text(Math.round(num(limit.ahead) * conv), x + w / 2, boxY + 62 * this.k, 46, "#ffffff", 700);
        this.text(formatDistance(limit.ahead * conv, hud.isMetric), x + w / 2, boxY + 94 * this.k, 24, "#9ca3af", 500);
      }
    }

    drawSetSpeed(hud, skin, status) {
      const metric = hud.isMetric;
      const width = metric ? 200 : 172;
      const x = this.x(60 + (172 - width) / 2);
      const y = this.y(45);
      const w = width * this.k;
      const h = 204 * this.k;

      this.roundedRect(x, y, w, h, 0.35, "rgba(0,0,0,0.65)", "rgba(255,255,255,0.29)", 6 * this.k);

      let maxColor = skin.grey;
      let speedColor = skin.darkGrey;
      if (hud.cruiseSet) {
        speedColor = skin.white;
        if (hud.setSpeedAssist.active) {
          speedColor = hud.setSpeedAssist.override ? "#919b95" : "#00ff00";
          maxColor = hud.setSpeedAssist.override ? "#919b95" : "#80d8a6";
        } else {
          maxColor = statusColor(skin, status);
        }
      }

      this.lineText(tr("MAX"), x + w / 2, y + 27 * this.k, 40, maxColor, 600);

      let value = "–";
      if (hud.cruiseSet) value = String(Math.round(hud.setSpeed * (metric ? 1 : 1)));
      // hud.setSpeed already carries the active unit (see state.py).
      this.lineText(value, x + w / 2, y + 77 * this.k, 90, speedColor, 700);
    }

    drawSpeedLimit(hud, skin) {
      const limit = hud.speedLimit;
      if (!limit || !limit.mode) return;
      const metric = hud.isMetric;
      const conv = metric ? 1 : KM_TO_MILE;
      const width = metric ? 200 : 172;
      const x = this.x(60 + width + 24);
      const y = this.y(39);
      const w = width * this.k;
      const h = 216 * this.k;
      const ctx = this.ctx;

      const hasLimit = limit.valid || limit.lastValid;
      const lastValue = Math.round(num(limit.last) * conv);
      const finalLast = num(limit.finalLast) * conv;
      const overspeed = hasLimit && Math.round(finalLast) < Math.round(hud.speed);
      let textColor = "#000000";
      if (limit.mode >= 1 && overspeed) textColor = "#eb2020";
      else if (!limit.valid) textColor = "#919b95";
      const value = hasLimit ? String(lastValue) : "---";

      let sub = "";
      const offset = Math.round(num(limit.offset) * conv);
      if (offset !== 0) sub = `${offset > 0 ? "" : "-"}${Math.abs(offset)}`;

      if (metric) {
        const cx = x + w / 2;
        const cy = y + h / 2;
        const radius = (w + 18 * this.k) / 2;
        ctx.beginPath();
        ctx.arc(cx, cy, radius, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff";
        ctx.fill();
        ctx.beginPath();
        ctx.arc(cx, cy, radius, 0, Math.PI * 2);
        ctx.lineWidth = radius * 0.25;
        ctx.strokeStyle = "#eb2020";
        ctx.stroke();
        this.text(value, cx, cy, value.length >= 3 ? 70 : 85, textColor, 700);

        if (sub && hasLimit) {
          const sr = radius * 0.4;
          const sx = x + w - sr / 2;
          const sy = y + sr / 2;
          ctx.beginPath();
          ctx.arc(sx, sy, sr, 0, Math.PI * 2);
          ctx.fillStyle = "#000000";
          ctx.fill();
          ctx.lineWidth = 3 * this.k;
          ctx.strokeStyle = "#4d4d4d";
          ctx.stroke();
          this.text(sub, sx, sy, (sr * 2 / this.k) * (sub.length < 3 ? 0.5 : 0.45), "#ffffff", 700);
        }
      } else {
        this.roundedRect(x, y, w, h, 0.35, "#ffffff", null, 0);
        const inner = 10 * this.k;
        this.roundedRect(x + inner, y + inner, w - 2 * inner, h - 2 * inner, 0.2, null, "#000000", 4 * this.k);
        this.text(tr("SPEED"), x + w / 2, y + 40 * this.k, 40, "#000000", 600);
        this.text(tr("LIMIT"), x + w / 2, y + 80 * this.k, 40, "#000000", 600);
        this.text(value, x + w / 2, y + 150 * this.k, 90, textColor, 700);

        if (sub && hasLimit) {
          const box = w * 0.3;
          const bx = x + w - box / 1.5 + box * 0.2;
          const by = y - box / 1.25 + box * 0.2;
          this.roundedRect(bx, by, box, box, 0.35, "#000000", "#4d4d4d", 6 * this.k);
          this.text(sub, bx + box / 2, by + box / 2, (box / this.k) * (sub.length < 3 ? 0.6 : 0.475), "#ffffff", 700);
        }
      }

      if (limit.source === "map" && limit.aheadValid && num(limit.ahead) > 0 &&
          Math.round(num(limit.ahead)) !== Math.round(num(limit.last))) {
        const boxX = this.x(60 + width + 24 + (width - 170) / 2);
        const boxY = this.y(265);
        const boxW = 170 * this.k;
        const boxH = 160 * this.k;
        this.roundedRect(boxX, boxY, boxW, boxH, 0.35, "rgba(0,0,0,0.71)", "rgba(255,255,255,0.39)", 3 * this.k);
        const mid = boxX + boxW / 2;
        this.text(tr("AHEAD"), mid, boxY + 28 * this.k, 40, "#919b95", 600);
        this.text(Math.round(num(limit.ahead) * conv), mid, boxY + 82 * this.k, 70, "#ffffff", 700);
        this.text(formatDistance(limit.ahead * conv, hud.isMetric), mid, boxY + 134 * this.k,
          36, "#919b95", 500);
      }
    }

    rect(w, h, offsetX, offsetY) {
      return {
        x: this.x(offsetX),
        y: this.y(offsetY),
        w: w * this.k,
        h: h * this.k,
      };
    }

    drawScc(hud, skin) {
      const scc = hud.scc || {};
      const badges = [];
      if (scc.vision && scc.vision !== "disabled") badges.push("SCC-V");
      if (scc.map && scc.map !== "disabled") badges.push("SCC-M");
      if (!badges.length) return;
      const ctx = this.ctx;
      const centerX = this.cx();
      const offsets = [-40, -100];
      badges.forEach((label, i) => {
        const alpha = 1;
        const boxW = 160 * this.k;
        const boxH = 46 * this.k;
        const cx = centerX + -260 * this.k;
        const cy = this.content.y + this.content.h / 4 + offsets[i] * this.k;
        const color = hud.setSpeedAssist.override ? "#919b95" : "#00ff00";
        this.roundedRect(cx - boxW / 2, cy - boxH / 2, boxW, boxH, 0.2, rgba(color, alpha), null, 0);
        this.text(label, cx, cy, 36, "#000000", 600);
      });
    }

    drawRoadName(hud, skin) {
      if (!hud.toggles.roadName || !hud.roadName) return;
      const ctx = this.ctx;
      const sizes = 46;
      ctx.font = this.font(sizes, 600);
      const textWidth = ctx.measureText(hud.roadName).width;
      const padding = 40 * this.k;
      const maxWidth = this.content.w - 40 * this.k;
      const width = clamp(textWidth + padding, 200 * this.k, maxWidth);
      const height = 60 * this.k;
      const x = this.cx() - width / 2;
      const y = this.content.y + 4 * this.k;
      this.roundedRect(x, y, width, height, 0.2, "rgba(0,0,0,0.47)", null, 0);
      this.text(hud.roadName, x + width / 2, y + height / 2, sizes, "rgba(255,255,255,0.78)", 600);
    }

    // turn_signal.py: one 150 px widget per side next to the speed readout. A
    // detected blind spot replaces the blinker texture; the blinker itself flashes
    // at the Mazda heartbeat rate and decays through a 0.3 s filter.
    drawTurnSignals(hud) {
      if (!hud.toggles.turnSignals && !hud.toggles.blindSpot) return;
      const signals = hud.turnSignals || {};
      const size = 150 * this.k;
      const cx = this.cx();
      const top = this.y(190);
      this.signalIcon("left", hud, cx - (80 + 150) * this.k, top, size, signals.leftBlindspot, signals.leftBlinker, false);
      this.signalIcon("right", hud, cx + 80 * this.k, top, size, signals.rightBlindspot, signals.rightBlinker, true);
    }

    signalIcon(side, hud, x, y, size, blindspot, blinker, flip) {
      const blind = hud.toggles.blindSpot && blindspot;
      const signal = hud.toggles.turnSignals && blinker;
      if (!blind && !signal) {
        this.signalTimer[side] = null;
        return;
      }

      let alpha = 255;
      let icon = "blindSpot";
      if (!blind) {
        icon = "turnSignal";
        if (this.signalTimer[side] === null || this.now - this.signalTimer[side] > TURN_SIGNAL_BLINK) {
          this.signalTimer[side] = this.now;
          this.signalAlpha[side] = 510;
        } else {
          this.signalAlpha[side] += (51 - this.signalAlpha[side]) * (this.dt / (0.3 + this.dt));
        }
        alpha = Math.min(this.signalAlpha[side], 255);
      }

      const width = 120 * this.k;
      const height = 109 * this.k;
      this.drawTexture(icon, x + (size - width) / 2, y + (size - height) / 2, width, height, alpha, flip);
    }

    // blind_spot_indicators.py: a second, independent indicator in the corners of
    // the frame, faded with a 0.15 s filter.
    drawBlindSpots(hud) {
      if (!hud.toggles.blindSpot) return;
      const signals = hud.turnSignals || {};
      const width = 108 * this.k;
      const height = 128 * this.k;
      const y = this.y(100);
      const sides = [
        ["left", signals.leftBlindspot, this.content.x + 20 * this.k, false],
        ["right", signals.rightBlindspot, this.content.x + this.content.w - (20 + 108) * this.k, true],
      ];
      for (const [side, active, x, flip] of sides) {
        const wanted = active ? 1 : 0;
        this.cornerBlind[side] += (wanted - this.cornerBlind[side]) * (this.dt / (0.15 + this.dt));
        if (this.cornerBlind[side] <= 0.01) continue;
        this.drawTexture("blindSpot", x, y, width, height, 255 * this.cornerBlind[side], flip);
      }
    }

    drawTexture(name, x, y, width, height, alpha, flip) {
      const image = this.icons[name];
      if (!image || !image.complete || !image.naturalWidth) return;
      const ctx = this.ctx;
      ctx.save();
      ctx.globalAlpha = clamp(alpha, 0, 255) / 255;
      if (flip) {
        // The device flips the same left-facing texture for the right side.
        ctx.translate(x + width, y);
        ctx.scale(-1, 1);
        ctx.drawImage(image, 0, 0, width, height);
      } else {
        ctx.drawImage(image, x, y, width, height);
      }
      ctx.restore();
    }

    // circular_alerts.py: a 250 px circle on the right of the frame carries the
    // e2e alerts (green light, lead departing) and the standstill timer.
    drawCircularAlerts(hud) {
      const e2e = hud.e2e || {};
      const alert = hud.alert || {};
      // The device only shows these while no banner alert owns the screen and the
      // car is not in reverse.
      const allowed = (alert.size || "none") === "none" && !hud.reverse;

      if (e2e.greenLight) {
        this.e2eUntil = this.now + 3;
        this.e2eText = tr("GREEN\nLIGHT");
        this.e2eIcon = this.icons.greenLight;
      } else if (e2e.leadDepart) {
        this.e2eUntil = this.now + 3;
        this.e2eText = tr("LEAD VEHICLE\nDEPARTING");
        this.e2eIcon = this.icons.leadDepart;
      }
      const e2eActive = this.now < this.e2eUntil;
      const standstill = hud.toggles.standstillTimer && e2e.standstill;
      if (standstill) this.standstillSeconds += this.dt;
      else if (!e2e.standstill) this.standstillSeconds = 0;
      if (!allowed || (!e2eActive && !standstill)) return;

      const size = 250 * this.k;
      // rect.x + rect.width - size - dev_ui_width_adjustment - UI_BORDER_SIZE * 3
      const cx = this.content.x + this.content.w - size - (100 + 3 * UI_BORDER) * this.k;
      const cy = this.content.y + this.content.h / 2 + 20 * this.k;
      const ctx = this.ctx;

      // frame % target_fps < target_fps / 2.5 is 0.4 s of white in a 1 s cycle.
      const pulsing = (this.now % 1) < 0.4;
      const ring = e2eActive ? (pulsing ? "rgba(255,255,255,0.294)" : "rgba(0,255,0,0.294)")
        : "rgba(255,255,255,0.294)";

      ctx.beginPath();
      ctx.arc(cx, cy, size, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(0,0,0,0.745)";
      ctx.fill();
      ctx.beginPath();
      ctx.arc(cx, cy, size, 0, Math.PI * 2);
      ctx.lineWidth = 15 * this.k;
      ctx.strokeStyle = ring;
      ctx.stroke();

      const icon = e2eActive ? this.e2eIcon : null;
      if (icon && icon.complete && icon.naturalWidth) {
        ctx.drawImage(icon, cx - size, cy - size, 2 * size, 2 * size);
      }

      if (standstill && !e2eActive) {
        this.lineText(tr("STOPPED"), cx, cy - size + (2 * size) / 3.5, 80, "rgba(255,175,3,0.941)", 700);
        const minute = Math.floor(this.standstillSeconds / 60);
        const second = Math.floor(this.standstillSeconds - minute * 60);
        const timer = `${minute}:${String(second).padStart(2, "0")}`;
        this.lineText(timer, cx, cy + size - (2 * size) / 5 - 100 * FONT_SCALE * this.k, 100, "#ffffff", 700);
        return;
      }

      if (!this.e2eText) return;
      const lines = this.e2eText.split("\n");
      const color = pulsing ? "rgba(255,255,255,1)" : "rgba(0,255,0,0.745)";
      const pitch = 48 * FONT_SCALE * this.k;
      let y = (cy + size) - (2 * size) / 7 - lines.length * pitch;
      for (const line of lines) {
        this.lineText(line, cx, y, 48, color, 700);
        y += pitch;
      }
    }

    // TorqueBar(scale=3.0, always=True): the SP HUD's torque readout is a shallow
    // arc of radius 1200*scale bulging out of the bottom edge, thickening with
    // torque.  arc_bar_pts() rounds its caps with min(7*scale, thickness/2), which
    // is exactly thickness/2 here, so a round line cap reproduces it.
    drawTorqueBar(hud, skin, status) {
      if (!hud.toggles.torqueBar) return;
      const ARC = 3.0;
      const ease = (value, target) => value + (target - value) * (this.dt / (TORQUE_RC + this.dt));

      this.torque = ease(this.torque, clamp(num(hud.torque), -1, 1));
      // StatusFade(0.1): the bar fades out through disengaged and long-only, and
      // the whole thing dims while lateral control is not up.
      this.barShown = ease(this.barShown, status !== "disengaged" && status !== "long_only" ? 1 : 0);
      this.barEngaged = ease(this.barEngaged, status === "engaged" || status === "lat_only" ? 1 : 0);
      const lineAlpha = this.barShown;
      if (lineAlpha <= 0.01) return;

      const k = this.k;
      const ctx = this.ctx;
      const magnitude = Math.abs(this.torque);
      const offset = interp(magnitude, 0.5, 1, 22 * ARC, 26 * ARC) * k;
      const thickness = interp(magnitude, 0.5, 1, 14 * ARC, 56 * ARC) * k;
      const radius = 1200 * ARC * k;
      const span = lineAlpha * TORQUE_ANGLE_SPAN * Math.min(1, this.content.w / (476 * ARC * k));
      if (span <= 0) return;

      const cx = this.cx();
      const cy = this.content.y + this.content.h + radius - offset;
      const midR = radius + thickness / 2;
      const top = -Math.PI / 2;

      const bgAlpha = (0.15 + (interp(magnitude, 0.5, 1, 0.25, 0.5) - 0.15) * this.barEngaged) * lineAlpha;
      this.arcBar(cx, cy, midR, thickness, top - span / 2, top + span / 2, `rgba(255,255,255,${bgAlpha.toFixed(3)})`);

      const hot = Math.max(0, magnitude - 0.75) * 4;
      const dimmed = [255, 255, 255, 255 * 0.35 * lineAlpha];
      const startColor = blendColors(dimmed, blendColors([255, 255, 255, 255 * 0.9 * lineAlpha],
        [255, 115, 0, 255 * lineAlpha], hot), this.barEngaged);
      const endColor = blendColors(dimmed, blendColors([255, 255, 255, 255 * 0.9 * lineAlpha],
        [255, 200, 0, 255 * lineAlpha], hot), this.barEngaged);

      const edge = cx + Math.sin(span / 2) * midR * (this.torque < 0 ? -1 : 1);
      const gradient = ctx.createLinearGradient(cx, 0, cx * 0.35 + edge * 0.65, 0);
      gradient.addColorStop(0, rgbaColor(startColor));
      gradient.addColorStop(1, rgbaColor(endColor));
      this.arcBar(cx, cy, midR, thickness, top, top + (span / 2) * this.torque, gradient);

      // Centre dot, only while the bar is short of half scale.
      if (magnitude < 0.5) {
        ctx.beginPath();
        ctx.arc(cx, this.content.y + this.content.h - offset - thickness / 2, 5 * ARC * k, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(182,182,182,${(0.9 * lineAlpha).toFixed(3)})`;
        ctx.fill();
      }
    }

    arcBar(cx, cy, radius, thickness, from, to, style) {
      const ctx = this.ctx;
      ctx.beginPath();
      ctx.arc(cx, cy, radius, Math.min(from, to), Math.max(from, to));
      ctx.lineWidth = thickness;
      ctx.lineCap = "round";
      ctx.strokeStyle = style;
      ctx.stroke();
    }

    drawRocketFuel(hud, skin) {
      if (!hud.toggles.rocketFuel) return;
      const target = num(hud.accel);
      this.accel += (target - this.accel) / 5;
      let hha = 0;
      let color = "rgba(0,0,0,0)";
      if (this.accel > 0) {
        hha = 0.85 - 0.1 / this.accel;
        color = "rgba(0,245,0,0.78)";
      } else if (this.accel < 0) {
        hha = 0.85 + 0.1 / this.accel;
        color = "rgba(245,0,0,0.78)";
      }
      hha = clamp(hha, 0, 1);
      if (hha <= 0) return;
      const ctx = this.ctx;
      const wp = 28 * this.k;
      const height = (hha * this.content.h) / 2;
      const y = this.accel > 0 ? this.content.y + this.content.h / 2 - height : this.content.y + this.content.h / 2;
      ctx.fillStyle = color;
      ctx.fillRect(this.content.x, y, wp, height);
    }

    drawAlert(hud) {
      const alert = hud.alert || {};
      const size = alertSize(alert);
      if (size === "none" || !alert.text1) return;
      const status = typeof alert.status === "number" ? ["normal", "userPrompt", "critical"][alert.status] : alert.status;
      const colors = {
        normal: "rgba(21,21,21,0.95)",
        userPrompt: "rgba(218,111,37,0.95)",
        critical: "rgba(201,34,49,0.95)",
      };
      const ctx = this.ctx;
      const margin = 40 * this.k;
      const padding = 60 * this.k;
      const paddingY = 60 * this.k;
      const full = size === "full";

      let rect;
      if (full) {
        rect = { x: this.content.x, y: this.content.y, w: this.content.w, h: this.content.h };
      } else {
        const innerWidth = this.content.w - 2 * margin;
        const wrapWidth = innerWidth - 2 * padding;
        const size1 = size === "small" ? 74 : 88;
        ctx.font = this.font(size1, 700);
        const lines1 = wrapText(ctx, alert.text1, wrapWidth);
        ctx.font = this.font(66, 400);
        const lines2 = alert.text2 ? wrapText(ctx, alert.text2, wrapWidth) : [];
        const height = 2 * paddingY
          + lines1.length * size1 * this.k * 1.2
          + (lines2.length ? 15 * this.k + lines2.length * 66 * this.k * 1.2 : 0);
        rect = {
          x: this.content.x + margin,
          y: this.content.y + this.content.h - height + margin,
          w: innerWidth,
          h: height - 2 * margin,
        };
      }

      this.roundedRect(rect.x, rect.y, rect.w, rect.h, full ? 0 : (30 / Math.min(rect.w, rect.h) * 2),
        colors[status] || colors.normal, null, 0);

      const tx = rect.x + padding;
      const ty = rect.y + paddingY;
      const tw = rect.w - 2 * padding;

      if (size === "small") {
        ctx.font = this.font(74, 700);
        const lines = wrapText(ctx, alert.text1, tw);
        const lineHeight = 74 * this.k * 1.2;
        let yy = ty + (rect.h - 2 * paddingY - lines.length * lineHeight) / 2;
        for (const line of lines) {
          this.text(line, tx + tw / 2, yy + lineHeight / 2, 74, "#ffffff", 700);
          yy += lineHeight;
        }
      } else if (size === "mid") {
        ctx.font = this.font(88, 700);
        const lines1 = wrapText(ctx, alert.text1, tw);
        ctx.font = this.font(66, 400);
        const lines2 = alert.text2 ? wrapText(ctx, alert.text2, tw) : [];
        let yy = ty;
        for (const line of lines1) {
          this.text(line, tx + tw / 2, yy + 44 * this.k, 88, "#ffffff", 700);
          yy += 88 * this.k * 1.2;
        }
        if (lines2.length) {
          yy += 15 * this.k;
          for (const line of lines2) {
            this.text(line, tx + tw / 2, yy + 33 * this.k, 66, "#ffffff", 400);
            yy += 66 * this.k * 1.2;
          }
        }
      } else {
        const long = String(alert.text1).length > 15;
        this.text(alert.text1, rect.x + rect.w / 2, rect.y + rect.h * 0.42, long ? 132 : 177, "#ffffff", 700);
        if (alert.text2) {
          this.text(alert.text2, rect.x + rect.w / 2, rect.y + rect.h * 0.72, 88, "#ffffff", 400);
        }
      }
    }

    drawBorder(status) {
      const skin = this.skin();
      const ctx = this.ctx;
      const panel = this.ui;
      const b = this.border;
      const color = (skin.border && skin.border[status]) || skin.border.disengaged;

      ctx.save();
      ctx.fillStyle = "#000000";
      ctx.fillRect(panel.x, panel.y, panel.w, b);
      ctx.fillRect(panel.x, panel.y + panel.h - b, panel.w, b);
      ctx.fillRect(panel.x, panel.y, b, panel.h);
      ctx.fillRect(panel.x + panel.w - b, panel.y, b, panel.h);

      // _draw_border(): a black frame the width of the border, then the status
      // colour as a rounded line drawn on the content rect itself, which raylib
      // strokes centred on that outline.
      const radius = skin.borderRoundness * Math.min(this.content.w, this.content.h) / 2;
      ctx.beginPath();
      const x = this.content.x;
      const y = this.content.y;
      const w = this.content.w;
      const h = this.content.h;
      ctx.moveTo(x + radius, y);
      ctx.arcTo(x + w, y, x + w, y + h, radius);
      ctx.arcTo(x + w, y + h, x, y + h, radius);
      ctx.arcTo(x, y + h, x, y, radius);
      ctx.arcTo(x, y, x + w, y, radius);
      ctx.closePath();
      ctx.lineWidth = b;
      ctx.strokeStyle = color;
      ctx.stroke();
      ctx.restore();
    }
  }

  function handSpeedMs(hud, state) {
    if (!hud) return 0;
    return num(hud.speed) / (hud.isMetric ? 3.6 : 2.23694);
  }

  function formatDistance(distance, metric) {
    if (metric) {
      if (distance < 50) return tr("Near");
      if (distance >= 1000) return `${(distance / 1000).toFixed(1)} km`;
      const rounded = distance < 200 ? Math.round(distance / 10) * 10 : Math.round(distance / 100) * 100;
      return `${Math.round(rounded)} m`;
    }
    const feet = distance * METER_TO_FOOT;
    if (feet < 100) return tr("Near");
    if (feet >= 900) return `${(distance * METER_TO_MILE).toFixed(1)} mi`;
    if (feet < 500) return `${Math.round(feet / 50) * 50} ft`;
    return `${Math.round(feet / 100) * 100} ft`;
  }

  window.OnroadHud = {
    create(canvas, video) {
      if (!canvas) return null;
      // Canvas does not wait for a webfont: start fetching the faces now so the
      // first frames measured after the state arrives already use Inter.
      if (document.fonts && document.fonts.load) {
        for (const weight of [400, 500, 600, 700]) document.fonts.load(`${weight} 24px Inter`);
      }
      return new OnroadHud(canvas, video);
    },
    skins: SKINS,
  };
})();
