"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""HTTP server for the sunnypilot Vision page.

Standard library only. The browser talks to this server; ``/stream`` is
forwarded verbatim to the local ``webrtcd`` so the WebRTC stack, keyframe
handling and SDP sanitising all live in one place. The page polls
``/api/state`` for the compact HUD instead of opening a second socket.
"""


import json
import logging
import mimetypes
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from openpilot.common.params import UnknownKeyName
from openpilot.system.webrtc.helpers import WEBRTCD_PORT

from . import actions, gaode_api, i18n, nav_api, params_api
from .config import DEFAULT_HOST, DEFAULT_PORT, WEB_DIR
from .settings import WebSettings
from .state import VisionStateStore

log = logging.getLogger("carrot_web")

WEBRTCD_URL = os.environ.get("CARROT_WEBRTCD_URL", f"http://127.0.0.1:{WEBRTCD_PORT}")
STREAM_TIMEOUT_SECONDS = 30.0
MAX_STREAM_BODY_BYTES = 1 << 20


def _json_bytes(obj: Any) -> bytes:
  return json.dumps(obj).encode("utf-8")


def _resolve_static(path: str) -> str | None:
  """Map a URL path onto the bundled web directory, rejecting traversal."""
  rel = path.lstrip("/") or "index.html"
  root = os.path.realpath(WEB_DIR)
  full = os.path.realpath(os.path.join(root, rel))
  if full != root and not full.startswith(root + os.sep):
    return None
  return full if os.path.isfile(full) else None


# circular_alerts.py, turn_signal.py and blind_spot_indicators.py draw on-device
# textures; the web HUD draws the same pictures, so the server hands out exactly
# these names from openpilot's asset directories.
UI_ASSETS = {
  "green_light.png": "sunnypilot/selfdrive/assets/images",
  "lead_depart.png": "sunnypilot/selfdrive/assets/images",
  "turn_signal_left.png": "selfdrive/assets/icons_mici/onroad",
  "blind_spot_left.png": "selfdrive/assets/icons_mici/onroad",
  # The renderers draw every string with these faces (FontWeight in
  # system/ui/lib/application.py); the browser HUD loads the same files so it
  # measures text exactly like the panel does.
  "Inter-Regular.ttf": "selfdrive/assets/fonts",
  "Inter-Medium.ttf": "selfdrive/assets/fonts",
  "Inter-SemiBold.ttf": "selfdrive/assets/fonts",
  "Inter-Bold.ttf": "selfdrive/assets/fonts",
  # Pictures the browser HUD generates itself (gen_cockpit_assets.py): the car
  # top view and the small status / navigation glyphs.  They live beside the web
  # app instead of in the device asset folders because only the browser uses them.
  "car_top.svg": "sunnypilot/carrot_web/web/assets",
  "ic_wifi.svg": "sunnypilot/carrot_web/web/assets",
  "ic_cell.svg": "sunnypilot/carrot_web/web/assets",
  "ic_sat.svg": "sunnypilot/carrot_web/web/assets",
  "ic_thermo.svg": "sunnypilot/carrot_web/web/assets",
  "ic_volt.svg": "sunnypilot/carrot_web/web/assets",
  "ic_turn_left.svg": "sunnypilot/carrot_web/web/assets",
  "ic_turn_right.svg": "sunnypilot/carrot_web/web/assets",
}
ASSET_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir)


def _resolve_ui_asset(path: str) -> str | None:
  name = os.path.basename(path)
  if name not in UI_ASSETS:
    return None
  full = os.path.realpath(os.path.join(ASSET_ROOT, UI_ASSETS[name], name))
  return full if os.path.isfile(full) else None


def _stream_payload(body: dict[str, Any]) -> dict[str, Any]:
  """Build a webrtcd request from the browser offer.

  webrtcd's ``StreamRequestBody`` is a strict dataclass, so extra browser
  bookkeeping fields (client/tab/attempt ids) are dropped here rather than
  leaking into the transport layer.
  """
  cameras = body.get("cameras") or ["road"]
  if not isinstance(cameras, list):
    cameras = ["road"]
  cameras = [camera for camera in cameras if camera in ("driver", "wideRoad", "road")]
  return {
    "sdp": body.get("sdp", ""),
    "cameras": cameras or ["road"],
    "enabled": True,
    "bridge_services_in": [],
    "bridge_services_out": [],
    "raw": False,
  }


def _sdp_lines(sdp: str, prefix: str) -> list[str]:
  return [line.strip() for line in sdp.splitlines() if line.strip().startswith(prefix)]


def _candidate_addresses(sdp: str) -> list[str]:
  """Addresses an SDP offers as ICE candidates.

  These are the two things that decide whether a viewer can get a picture: what
  it could reach us on, and what we told it to reach us on.
  """
  addresses = []
  for line in _sdp_lines(sdp, "a=candidate:"):
    fields = line.removeprefix("a=").split()
    if len(fields) >= 5 and fields[4] not in addresses:
      addresses.append(fields[4])
  return addresses


def _answer_addresses(payload: bytes) -> list[str]:
  """Candidate addresses of a webrtcd answer, which is JSON with the SDP inside."""
  try:
    sdp = json.loads(payload).get("sdp", "")
  except (json.JSONDecodeError, AttributeError):
    sdp = ""
  return _candidate_addresses(sdp if isinstance(sdp, str) else "")


class StreamAttempts:
  """The last few /stream negotiations, kept for diagnosis in the browser.

  manager throws away a child's stdout, so a log line is no use to someone
  standing in front of a black screen. /api/health shows the same thing.
  """

  KEEP = 8

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._recent: list[dict[str, Any]] = []

  def record(self, entry: dict[str, Any]) -> None:
    with self._lock:
      self._recent = (self._recent + [entry])[-self.KEEP:]

  def snapshot(self) -> list[dict[str, Any]]:
    with self._lock:
      return list(self._recent)


stream_attempts = StreamAttempts()


class CarrotWebHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"

  # set on the server instance
  state_store: VisionStateStore
  settings: WebSettings

  def log_message(self, fmt: str, *args: object) -> None:
    log.debug("%s - %s", self.address_string(), fmt % args)

  # -- helpers ---------------------------------------------------------------
  def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
    self.send_response(status)
    self.send_header("Content-Type", content_type)
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    if self.command != "HEAD":
      self.wfile.write(body)

  def _send_json(self, status: int, obj: Any) -> None:
    self._send_bytes(status, _json_bytes(obj), "application/json; charset=utf-8")

  def _read_body(self) -> bytes:
    try:
      length = int(self.headers.get("Content-Length", 0))
    except ValueError:
      length = 0
    if length <= 0:
      return b""
    if length > MAX_STREAM_BODY_BYTES:
      # Do not leave an unread body on a keep-alive connection.
      self.close_connection = True
      return b""
    return self.rfile.read(length)

  # -- routes ----------------------------------------------------------------
  def do_GET(self) -> None:
    self._dispatch("GET")

  def do_HEAD(self) -> None:
    self._dispatch("HEAD")

  def do_POST(self) -> None:
    self._dispatch("POST")

  def _dispatch(self, method: str) -> None:
    parsed = urlparse(self.path)
    try:
      if parsed.path == "/stream":
        if method != "POST":
          self._send_json(405, {"error": "method not allowed"})
        else:
          self._handle_stream()
      elif parsed.path == "/api/state":
        self._send_json(200, self.state_store.snapshot())
      elif parsed.path == "/mirror.mp4" and method == "GET":
        from .shared_video import serve
        serve(self)
      elif parsed.path == "/api/model":
        model = dict(self.state_store.model_snapshot())
        model["arTurn"] = None
        model["arRoute"] = []
        if model.get("ok"):
          try:
            with self.server.guidance_lock:
              gps = self.state_store.snapshot().get("gps") or {}
              model["arTurn"] = self.server.guidance.read(self.state_store, gps, model, model["frameId"], model["cameraMode"])
              model["arRoute"] = self.server.guidance.route(gps, model, model["frameId"], model["cameraMode"])
          except (TypeError, KeyError, ValueError, IndexError, OSError):
            pass
        self._send_json(200, model)
      elif parsed.path == "/api/settings":
        if method == "POST":
          self._handle_settings_update()
        else:
          self._send_json(200, self.settings.get())
      elif parsed.path == "/api/i18n":
        self._handle_i18n(parsed.query)
      elif parsed.path == "/api/params":
        if method == "GET":
          self._send_json(200, {"ok": True, **params_api.catalog()})
        elif method == "POST":
          self._handle_param_update()
        else:
          self._send_json(405, {"error": "method not allowed"})
      elif parsed.path == "/api/actions":
        if method == "GET":
          self._send_json(200, {"ok": True, **actions.catalog()})
        else:
          self._send_json(405, {"error": "method not allowed"})
      elif parsed.path == "/api/action":
        if method == "POST":
          self._handle_action()
        else:
          self._send_json(405, {"error": "method not allowed"})
      elif parsed.path == "/gaode":
        self._serve_static("/gaode.html")
      elif parsed.path == "/api/gaode/config":
        if method == "POST":
          raw = self._read_body()
          body = json.loads(raw) if raw else {}
          cfg = gaode_api.save_config(body)
          self._send_json(200, {"ok": True, "hasKey": bool(cfg.get("amapWebKey")), "lastLat": cfg.get("lastLat"), "lastLon": cfg.get("lastLon")})
        else:
          cfg = gaode_api.load_config()
          self._send_json(200, {"ok": True, "hasKey": bool(cfg.get("amapWebKey")), "lastLat": cfg.get("lastLat"), "lastLon": cfg.get("lastLon")})
      elif parsed.path == "/api/gaode/search":
        q = parse_qs(parsed.query)
        res = gaode_api.search_poi(q.get("q", [""])[0], q.get("city", [""])[0], q.get("location", [""])[0])
        self._send_json(200, res)
      elif parsed.path == "/api/gaode/tips":
        q = parse_qs(parsed.query)
        res = gaode_api.search_tips(q.get("q", [""])[0], q.get("city", [""])[0], q.get("location", [""])[0])
        self._send_json(200, res)
      elif parsed.path == "/api/gaode/stop":
        try:
          os.remove("/run/carrot-byd-nav-live/lane_route.json")
        except OSError:
          pass
        self._send_json(200, gaode_api.stop_route())
      elif parsed.path == "/api/gaode/route":
        if method == "POST":
          raw = self._read_body()
          body = json.loads(raw) if raw else {}
          res = gaode_api.calc_route(
            float(body.get("origLat", 0)), float(body.get("origLon", 0)),
            float(body.get("destLat", 0)), float(body.get("destLon", 0)),
            str(body.get("destName", "")), int(body.get("strategy", 10)),
          )
          self._send_json(200, res)
        else:
          self._send_json(200, {"ok": True, "route": gaode_api.active_route()})
      elif parsed.path == "/api/gaode/hdmap":
        self._send_json(200, gaode_api.load_byd_hdmap())
      elif parsed.path == "/api/gaode/lane_match":
        import sys as _sys
        if "/userdata/lane_extractor" not in _sys.path:
          _sys.path.insert(0, "/userdata/lane_extractor")
        try:
          import lane_matcher as _lm
          if method == "POST":
            raw = self._read_body()
            body = json.loads(raw) if raw else {}
            lat = body.get("lat")
            lon = body.get("lon")
            hdg = body.get("heading")
            rtk_st = str(body.get("rtkState") or "SINGLE")
            rtk_used = bool(body.get("rtkUsed"))
            h_acc = body.get("hAcc")
            route_info = body.get("routeInfo")
          else:
            st_snap = self.state_store.snapshot() if hasattr(self, "state_store") and self.state_store else {}
            g = (st_snap or {}).get("gps") or {}
            lat = g.get("lat")
            lon = g.get("lon")
            hdg = g.get("bearingDeg") if g.get("bearingDeg") is not None else g.get("bearing")
            rtk_st = str(g.get("rtkState") or "SINGLE")
            rtk_used = bool(g.get("rtkUsed"))
            h_acc = g.get("hAcc")
            route_info = None
          vision_lanes = None
          try:
            import vision_fusion as _vf
            ev = None
            if hasattr(self, "state_store") and self.state_store:
              if hasattr(self.state_store, "raw"):
                ev = self.state_store.raw("modelV2")
              elif hasattr(self.state_store, "latest_messages"):
                ev = (self.state_store.latest_messages() or {}).get("modelV2")
            vision_lanes = _vf.extract_vision_lanes(ev)
          except Exception:
            vision_lanes = None
          res = _lm.match_and_guide(
            lat_wgs=float(lat) if lat is not None else None,
            lon_wgs=float(lon) if lon is not None else None,
            heading_deg=float(hdg) if hdg is not None else None,
            rtk_state=rtk_st, rtk_used=rtk_used,
            h_acc_m=float(h_acc) if h_acc is not None else None,
            route_info=route_info,
            vision_lanes=vision_lanes,
          )
          res["visionReady"] = True
          res["visionActive"] = vision_lanes is not None
          if vision_lanes is not None:
            res["vision"] = vision_lanes
          self._send_json(200, res)
        except Exception as exc:
          self._send_json(200, {"ok": False, "matched": False, "reason": str(exc)})
      elif parsed.path == "/api/gaode/sim_path":
        import math as _math
        try:
          lm_data = None
          for lp in ("/run/carrot-byd-nav-live/lane_map.json", "/userdata/carrot-byd-road-refresh/state/lane_map.json"):
            try:
              with open(lp, "r", encoding="utf-8") as lf:
                lm_data = json.load(lf)
              break
            except (OSError, ValueError):
              continue
          if not lm_data or not lm_data.get("lanes"):
            self._send_json(200, {"ok": False, "error": "no lane_map"})
          else:
            by_id = {l["id"]: l for l in lm_data["lanes"]}
            by_lg = {}
            for l in lm_data["lanes"]:
              by_lg.setdefault(l["lgId"], []).append(l)
            for gl in by_lg.values():
              gl.sort(key=lambda x: x["laneIdx"])
            # Prefer real 北凤道 4-lane -> 3-lane -> 2-lane corridor lg=33495889
            start_lg = "33495889" if "33495889" in by_lg else max(by_lg.keys(), key=lambda k: len(by_lg[k]))
            cur_lg = start_lg
            seen = set()
            segs = []
            for step in range(9):
              if cur_lg in seen or cur_lg not in by_lg:
                break
              seen.add(cur_lg)
              gl = by_lg[cur_lg]
              # Pick simulated lane index: start rightmost, smoothly shift left across corridor!
              if step <= 2:
                pick = len(gl) - 1
              elif step <= 4:
                pick = max(0, len(gl) - 2)
              else:
                pick = 0
              ln = gl[pick]
              segs.append({
                "lgId": cur_lg, "laneId": ln["id"], "laneIdx": ln["laneIdx"],
                "laneCount": len(gl), "lStyle": ln.get("lStyle", ""), "rStyle": ln.get("rStyle", ""),
                "widthM": ln.get("widthM", 3.6), "pts": ln["pts"],
              })
              nxts = []
              for l in gl:
                for nid in (l.get("next") or []):
                  nl = by_id.get(nid)
                  if nl and nl["lgId"] not in seen:
                    nxts.append(nl["lgId"])
              if not nxts:
                break
              cur_lg = max(set(nxts), key=lambda x: len(by_lg[x]))
            # Interpolate smooth ~2.5m-spaced simulation frames (GCJ-02 -> approx WGS84)
            import sys as _sys
            if "/userdata/lane_extractor" not in _sys.path:
              _sys.path.insert(0, "/userdata/lane_extractor")
            import lane_matcher as _lm
            frames = []
            cum_m = 0.0
            for si, seg in enumerate(segs):
              pts = seg["pts"]
              for pi in range(len(pts) - 1):
                a, b = pts[pi], pts[pi + 1]
                dy = (b[0] - a[0]) * 111320.0
                dx = (b[1] - a[1]) * 111320.0 * _math.cos(_math.radians(a[0]))
                L = _math.hypot(dx, dy)
                if L < 0.2:
                  continue
                hdg = _math.degrees(_math.atan2(dx, dy)) % 360.0
                steps_n = max(1, int(L / 4.0))
                for k in range(steps_n):
                  t = k / float(steps_n)
                  gla = a[0] + (b[0] - a[0]) * t
                  glo = a[1] + (b[1] - a[1]) * t
                  # Small realistic drift right before lane change (demonstrates solid-line alert naturally if solid)
                  gl_chk, glo_chk = _lm.wgs84_to_gcj02(gla, glo)
                  wla = gla - (gl_chk - gla)
                  wlo = glo - (glo_chk - glo)
                  frames.append({
                    "gcjLat": round(gla, 7), "gcjLon": round(glo, 7),
                    "wgsLat": round(wla, 7), "wgsLon": round(wlo, 7),
                    "heading": round(hdg, 1), "sM": round(cum_m + t * L, 1),
                    "segIdx": si, "targetLane": seg["laneIdx"], "laneCount": seg["laneCount"],
                  })
                cum_m += L
            for fr in frames:
              fr["remM"] = round(max(10.0, cum_m - fr["sM"]), 1)
            self._send_json(200, {"ok": True, "name": "北凤道 4→3→2 车道拓扑实测模拟", "totalM": round(cum_m, 1), "frameCount": len(frames), "frames": frames})
        except Exception as exc:
          self._send_json(200, {"ok": False, "error": str(exc)})
      elif parsed.path == "/api/gaode/lane_prefetch":
        import sys as _sys
        if "/userdata/lane_extractor" not in _sys.path:
          _sys.path.insert(0, "/userdata/lane_extractor")
        try:
          import lane_route_prefetch as _pf
          if method == "POST":
            raw = self._read_body()
            body = json.loads(raw) if raw else {}
            spd = 0.0
            try:
              snap = self.state_store.snapshot() if hasattr(self, "state_store") and self.state_store else {}
              spd = float((snap or {}).get("vEgoKph") or 0.0)
            except Exception:
              spd = 0.0
            res = _pf.start_prefetch_async(body.get("polyline") or [], force=bool(body.get("force")), speed_kph=spd)
          else:
            res = _pf.read_status()
          self._send_json(200, res)
        except Exception as exc:
          self._send_json(200, {"state": "error", "message": str(exc)})
      elif parsed.path == "/api/gaode/lane_route":
        import sys as _sys
        if "/userdata/lane_extractor" not in _sys.path:
          _sys.path.insert(0, "/userdata/lane_extractor")
        try:
          import lane_router as _lr
          body = {}
          if method == "POST":
            raw = self._read_body()
            body = json.loads(raw) if raw else {}
          res = _lr.plan_lane_route(
            route_polyline=body.get("polyline"),
            orig_gcj=body.get("origGcj"),
            dest_gcj=body.get("destGcj"),
            start_lane_id=body.get("startLaneId"),
            goal_lane_id=body.get("goalLaneId"),
          )
          if res.get("routed"):
            try:
              tmp_lr = "/run/carrot-byd-nav-live/lane_route.json.tmp"
              with open(tmp_lr, "w", encoding="utf-8") as lrf:
                json.dump(res, lrf, ensure_ascii=False, separators=(",", ":"))
              os.replace(tmp_lr, "/run/carrot-byd-nav-live/lane_route.json")
            except OSError:
              pass
          self._send_json(200, res)
        except Exception as exc:
          self._send_json(200, {"ok": False, "routed": False, "reason": str(exc)})
      elif parsed.path == "/api/gaode/lane_map":
        data = {"ok": False, "lanes": [], "boundaries": [], "laneGroups": []}
        for lp in ("/run/carrot-byd-nav-live/lane_map.json", "/userdata/carrot-byd-road-refresh/state/lane_map.json"):
          try:
            with open(lp, "r", encoding="utf-8") as lf:
              data = json.load(lf)
            break
          except (OSError, ValueError):
            continue
        self._send_json(200, data)
      elif parsed.path == "/api/gaode/nav_map_preview":
        self._send_json(200, self._render_nav_map_preview())
      elif parsed.path == "/api/nav_status":
        if method != "GET":
          self._send_json(405, {"error": "method not allowed"})
        else:
          self._send_json(200, nav_api.status(self.state_store))
      elif parsed.path == "/api/destination":
        if method != "POST":
          self._send_json(405, {"error": "method not allowed"})
        else:
          self._handle_destination()
      elif parsed.path in ("/video.mjpg", "/video"):
        if method not in ("GET", "HEAD"):
          self._send_json(405, {"error": "method not allowed"})
        else:
          self._serve_mjpeg()
      elif parsed.path == "/video.mp4":
        if method != "GET":
          self._send_json(405, {"error": "method not allowed"})
        else:
          self._serve_fmp4()
      elif parsed.path == "/api/stream_config":
        from . import h26x_stream
        if method == "POST":
          raw = self._read_body()
          try:
            body = json.loads(raw) if raw else {}
          except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return
          if not isinstance(body, dict):
            self._send_json(400, {"error": "expected an object"})
            return
          cfg = h26x_stream.save_stream_config(body)
          self._send_json(200, {"ok": True, **cfg, "encoders": h26x_stream.probe_encoders()})
        else:
          cfg = h26x_stream.load_stream_config()
          self._send_json(200, {"ok": True, **cfg, "encoders": h26x_stream.probe_encoders()})
      elif parsed.path == "/api/health":
        from . import mjpeg
        self._send_json(200, {"ok": True, "webrtcd": WEBRTCD_URL, "cameraAge": mjpeg.camera_age(),
                              "streamAttempts": stream_attempts.snapshot()})
      elif parsed.path.startswith("/fonts/"):
        self._serve_font(parsed.path)
      elif parsed.path.startswith("/assets/"):
        self._serve_ui_asset(parsed.path)
      elif parsed.path == "/" and method in ("GET", "HEAD") and not parsed.query:
        self._serve_static("/mirror.html")
      elif method in ("GET", "HEAD"):
        self._serve_static(parsed.path)
      else:
        self._send_json(404, {"error": "not found"})
    except BrokenPipeError:
      pass
    except Exception:
      log.exception("unhandled error for %s %s", method, self.path)
      try:
        self._send_json(500, {"error": "internal error"})
      except Exception:
        pass

  def _serve_mjpeg(self) -> None:
    from . import mjpeg
    mjpeg.serve(self)

  def _serve_fmp4(self) -> None:
    import threading
    from . import h26x_stream
    stop_ev = getattr(self.server, "stop_event", None) or threading.Event()
    h26x_stream.stream_fmp4(self, stop_ev)

  def _serve_static(self, path: str) -> None:
    full = _resolve_static(path)
    if full is None:
      self._send_json(404, {"error": "not found"})
      return
    content_type = mimetypes.guess_type(full)[0] or "application/octet-stream"
    try:
      with open(full, "rb") as fh:
        data = fh.read()
    except OSError:
      self._send_json(404, {"error": "not found"})
      return
    self._send_bytes(200, data, content_type)

  def _handle_i18n(self, query: str) -> None:
    from urllib.parse import parse_qs
    requested = parse_qs(query).get("lang", [""])[0]
    language = requested or str(self.settings.get().get("language", "auto"))
    if language == "auto":
      language = None
    self._send_json(200, i18n.catalog(language, self.headers.get("Accept-Language", "")))

  def _serve_font(self, path: str) -> None:
    full = i18n.font_path(os.path.basename(path))
    if full is None:
      self._send_json(404, {"error": "not found"})
      return
    try:
      data = full.read_bytes()
    except OSError:
      self._send_json(404, {"error": "not found"})
      return
    self._send_bytes(200, data, mimetypes.guess_type(full)[0] or "font/otf")

  def _serve_ui_asset(self, path: str) -> None:
    full = _resolve_ui_asset(path)
    if full is None:
      self._send_json(404, {"error": "not found"})
      return
    try:
      with open(full, "rb") as fh:
        data = fh.read()
    except OSError:
      self._send_json(404, {"error": "not found"})
      return
    self._send_bytes(200, data, mimetypes.guess_type(full)[0] or "application/octet-stream")

  def _handle_settings_update(self) -> None:
    raw = self._read_body()
    try:
      patch = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
      self._send_json(400, {"error": "invalid json"})
      return
    if not isinstance(patch, dict):
      self._send_json(400, {"error": "expected an object"})
      return
    self._send_json(200, self.settings.update(patch))

  def _handle_param_update(self) -> None:
    raw = self._read_body()
    try:
      body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
      self._send_json(400, {"error": "invalid json"})
      return
    if not isinstance(body, dict) or not isinstance(body.get("key"), str):
      self._send_json(400, {"error": "missing key"})
      return

    try:
      if body.get("reset"):
        result = params_api.reset_param(body["key"])
      else:
        result = params_api.set_param(body["key"], body.get("value"))
    except PermissionError as exc:
      self._send_json(403, {"error": str(exc)})
      return
    except UnknownKeyName:
      self._send_json(400, {"error": f"unknown parameter: {body['key']}"})
      return
    except (ValueError, TypeError):
      self._send_json(400, {"error": f"invalid value for {body['key']}"})
      return
    except Exception:
      log.exception("failed updating parameter %s", body.get("key"))
      self._send_json(500, {"error": "failed to update parameter"})
      return

    self._send_json(200, {"ok": True, **result})

  def _render_nav_map_preview(self) -> dict:
    try:
      import base64
      import cv2
      from openpilot.selfdrive.modeld.byd_nav_input import BydNavInput, _is_enabled
      if not hasattr(self.__class__, "_nav_preview_renderer"):
        self.__class__._nav_preview_renderer = BydNavInput()
      renderer = self.__class__._nav_preview_renderer
      snap = self.state_store.snapshot() if hasattr(self.state_store, "snapshot") else {}
      gps = (snap or {}).get("gps") or {}
      lat = gps.get("lat")
      lon = gps.get("lon")
      brg = float(gps.get("bearingDeg") or 0.0)
      if lat is None or lon is None:
        return {"ok": False, "error": "等待 GPS 定位"}
      nav_st = nav_api.status(self.state_store) or {}
      nv = nav_st.get("nav") or {}
      guide_action = int(nv.get("guideAction") or 0) if nv.get("valid") else None
      dist_m = float(nv.get("distanceToNextGuidance") or 0.0) if nv.get("valid") else None
      res = renderer.render_frame(float(lat), float(lon), brg, guide_action=guide_action, dist_m=dist_m)
      ok_enc, png = cv2.imencode(".png", res["img_u8"])
      b64 = base64.b64encode(png.tobytes()).decode("ascii") if ok_enc else ""
      return {
        "ok": True,
        "enabled": _is_enabled(),
        "imgBase64": b64,
        "roadsDrawn": res["roads_drawn"],
        "routeDrawn": res["route_drawn"],
        "hasNearbyRoads": res["has_nearby_roads"],
        "minRoadDistM": round(res["min_road_dist_m"], 1) if res["min_road_dist_m"] is not None else None,
        "cmdId": res["cmd_id"],
        "distM": dist_m,
      }
    except Exception as exc:
      return {"ok": False, "error": str(exc)}

  def _handle_action(self) -> None:
    raw = self._read_body()
    try:
      body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
      self._send_json(400, {"error": "invalid json"})
      return
    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
      self._send_json(400, {"error": "missing action id"})
      return
    payload = body.get("payload")
    if payload is not None and not isinstance(payload, dict):
      self._send_json(400, {"error": "payload must be an object"})
      return

    try:
      result = actions.perform(body["id"], payload or {})
    except actions.ActionError as exc:
      self._send_json(400, {"error": str(exc)})
      return
    except PermissionError as exc:
      self._send_json(403, {"error": str(exc)})
      return
    except Exception:
      log.exception("failed running action %s", body.get("id"))
      self._send_json(500, {"error": "failed to run action"})
      return

    self._send_json(200, {"ok": True, **result, **actions.catalog()})

  def _handle_destination(self) -> None:
    """POST {"lat": float, "lon": float} -> BYD 目的地算路(经 byd_map_bridge)。"""
    raw = self._read_body()
    try:
      body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
      self._send_json(400, {"error": "invalid json"})
      return
    if not isinstance(body, dict) or "lat" not in body or "lon" not in body:
      self._send_json(400, {"error": "expected {lat, lon}"})
      return
    try:
      result = nav_api.set_destination(body["lat"], body["lon"])
    except Exception:
      log.exception("failed setting destination")
      self._send_json(500, {"error": "failed to set destination"})
      return
    self._send_json(200 if result.get("ok") or result.get("state") == "sent" else 502, result)

  def _handle_stream(self) -> None:
    raw = self._read_body()
    try:
      body = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
      self._send_json(400, {"error": "invalid json"})
      return
    if not isinstance(body, dict) or not isinstance(body.get("sdp"), str) or not body["sdp"].strip():
      self._send_json(400, {"error": "missing sdp"})
      return

    client = self.client_address[0]
    offered = _candidate_addresses(body["sdp"])
    try:
      response = requests.post(f"{WEBRTCD_URL}/stream", json=_stream_payload(body), timeout=STREAM_TIMEOUT_SECONDS)
    except requests.Timeout:
      stream_attempts.record({"client": client, "offered": offered, "error": "webrtcd_timeout"})
      log.warning("stream request from %s: webrtcd did not answer in time", client)
      self._send_json(504, {"error": "webrtcd_timeout", "message": "the device did not answer in time"})
      return
    except requests.RequestException as exc:
      stream_attempts.record({"client": client, "offered": offered, "error": "webrtcd_unavailable"})
      log.warning("webrtcd unavailable: %s", exc)
      self._send_json(503, {"error": "webrtcd_unavailable", "message": "the device streamer is not running"})
      return

    # Pass the answer (or the busy error) through untouched so the browser sees
    # exactly what webrtcd produced.
    content_type = response.headers.get("Content-Type", "application/json; charset=utf-8")
    if response.status_code == 200:
      # Every failed viewer looks like "black screen" from the outside. The pair
      # that separates a reachability problem from a codec or signalling one is
      # what the viewer offered against what we handed back.
      answered = _answer_addresses(response.content)
      stream_attempts.record({"client": client, "offered": offered, "answered": answered})
      log.info("stream offer from %s: offered %s, answered %s",
               client, ", ".join(offered) or "no candidates", ", ".join(answered) or "no candidates")
    else:
      stream_attempts.record({"client": client, "offered": offered, "status": response.status_code,
                              "error": response.content.decode("utf-8", errors="replace")[:200]})
      log.warning("webrtcd rejected a stream request from %s: HTTP %d %s",
                  client, response.status_code, response.content.decode("utf-8", errors="replace")[:300])
    self._send_bytes(response.status_code, response.content, content_type)


class CarrotWebServer(ThreadingHTTPServer):
  daemon_threads = True
  allow_reuse_address = True


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                state_store: VisionStateStore | None = None,
                settings: WebSettings | None = None) -> CarrotWebServer:
  store = state_store if state_store is not None else VisionStateStore()
  from .fusion import Guidance
  server = CarrotWebServer((host, port), CarrotWebHandler)
  server.guidance_lock = threading.Lock()
  server.guidance = Guidance()
  # Attach shared dependencies to the server so the handler class stays
  # stateless and ThreadingHTTPServer can create handlers per connection.
  server.state_store = store  # type: ignore[attr-defined]
  server.settings = settings if settings is not None else WebSettings()  # type: ignore[attr-defined]
  CarrotWebHandler.state_store = store
  CarrotWebHandler.settings = server.settings  # type: ignore[attr-defined]
  return server
