"""HTTP server for ES200 OP display prototype (standard library only).

Endpoints match ES200-OP-display-design.md:
- GET  /settings              Mobile settings page (does NOT start video encoder)
- GET  /preview               Mobile preview page (stale/disconnect detection)
- GET  /op.m3u                Dynamic Car TV single-channel M3U playlist
- GET  /live/index.m3u8       HLS playlist
- GET  /live/seg_<N>.ts       HLS TS segments
- GET  /live/op.ts            Continuous HTTP MPEG-TS stream
- GET  /live/preview.mp4      Fragmented MP4 stream for browser preview
- GET  /live/preview.mjpg     MJPEG fallback stream for browser preview
- GET/POST /api/display/settings
- GET  /api/display/status
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
import queue
import re
import socket
import time
from typing import Any
from urllib.parse import urlparse

from .config import CANVASES, DEFAULT_HOST, DEFAULT_PORT, WEB_DIR, default_route_ip
from .pipeline import DisplayPipeline
from .settings import DisplaySettingsStore
from .stream_log import AckTracker

log = logging.getLogger("es200_display")

_SEG_RE = re.compile(r"^/live/seg_(\d+)\.ts$")
MAX_BODY_BYTES = 1 << 18


def _json_bytes(obj: Any) -> bytes:
  return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _build_base_url(host_header: str | None, port: int) -> str:
  if host_header and host_header.strip():
    return f"http://{host_header.strip()}"
  return f"http://{default_route_ip()}:{port}"


def build_m3u_content(base_url: str, settings: dict[str, Any]) -> str:
  group = settings.get("channelGroup", "ES 200")
  name = settings.get("channelName", "OP 停车预览")
  fmt = settings.get("channelFormat", "hls")
  stream_path = "/live/op.ts" if fmt == "ts" else "/live/index.m3u8"
  return f'#EXTM3U\n#EXTINF:-1 group-title="{group}",{name}\n{base_url}{stream_path}\n'


class DisplayHttpHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"

  settings_store: DisplaySettingsStore
  pipeline: DisplayPipeline

  def log_message(self, fmt: str, *args: object) -> None:
    log.debug("%s - %s", self.address_string(), fmt % args)

  def _send_cors_headers(self) -> None:
    if self.path.startswith("/api/display/log"):
      origin = self.headers.get("Origin")
      if origin and self._allowed_origin():
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
    else:
      self.send_header("Access-Control-Allow-Origin", "*")
    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    self.send_header("Access-Control-Allow-Headers", "Content-Type")

  def _allowed_origin(self):
    origin = self.headers.get("Origin")
    if origin is None:
      return True
    try:
      src = urlparse(origin)
      return (src.scheme in ("http", "https") and src.hostname == urlparse(self._base_url()).hostname
              and src.port in (7000, self.server.server_address[1]))
    except ValueError:
      return False

  def _stream_log(self, method, path):
    stats = self.pipeline.stats
    if not self._allowed_origin():
      self.close_connection = True
      return self._send_json(403, {"error":"forbidden_origin"})
    if path == "/api/display/log/export" and method in ("GET","HEAD"):
      body = stats.export()
      self.send_response(200)
      self._send_cors_headers()
      self.send_header("Content-Disposition", 'attachment; filename="es200-stream.jsonl"')
      self.send_header("Cache-Control", "no-store")
      self.send_header("Content-Type", "application/x-ndjson")
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      if method != "HEAD":
        self.wfile.write(body)
      return
    if path != "/api/display/log":
      return self._send_json(405, {"error":"invalid_method"})
    if method == "POST":
      if self.headers.get_content_type() != "application/json":
        self.close_connection = True
        return self._send_json(415, {"error":"expected_json"})
      try:
        body = json.loads(self._read_body())
        if not isinstance(body, dict):
          raise ValueError()
        if body.get("action") == "browser":
          metrics = {k:v for k,v in body.items() if k in ("webBufferMs","webFrames","webDropped","webReady")
                     and type(v) is int and 0 <= v <= 2**32}
          stats.event(**metrics)
        else:
          stats.change(body.get("action"), body.get("label"))
      except (ValueError, TypeError):
        return self._send_json(400, {"error":"invalid_log_action"})
      except OSError:
        return self._send_json(503, {"error":"log_storage"})
    self._send_json(200, {"ok": True, **stats.status()})

  def _send_bytes(self, status: int, body: bytes, content_type: str, cache_control: str = "no-store") -> None:
    self.send_response(status)
    self._send_cors_headers()
    self.send_header("Content-Type", content_type)
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", cache_control)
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
    if length > MAX_BODY_BYTES:
      self.close_connection = True
      return b""
    return self.rfile.read(length)

  def _serve_web_file(self, filename: str) -> None:
    full = os.path.realpath(os.path.join(WEB_DIR, filename))
    root = os.path.realpath(WEB_DIR)
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
      self._send_json(404, {"error": "not_found"})
      return
    ctype = mimetypes.guess_type(full)[0] or "text/html; charset=utf-8"
    if ctype.startswith("text/"):
      ctype += "; charset=utf-8"
    with open(full, "rb") as fh:
      self._send_bytes(200, fh.read(), ctype)

  def _base_url(self) -> str:
    port = self.server.server_address[1]
    return _build_base_url(self.headers.get("Host"), port)

  def do_GET(self) -> None:
    self._dispatch("GET")

  def do_HEAD(self) -> None:
    self._dispatch("HEAD")

  def do_POST(self) -> None:
    self._dispatch("POST")

  def do_OPTIONS(self) -> None:
    self.send_response(204)
    self._send_cors_headers()
    self.send_header("Content-Length", "0")
    self.end_headers()

  def _dispatch(self, method: str) -> None:
    parsed = urlparse(self.path)
    path = parsed.path
    try:
      if path == "/":
        self.send_response(302)
        self.send_header("Location", "/settings")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return

      if path == "/settings":
        self._serve_web_file("settings.html")
        return

      if path == "/preview":
        self._serve_web_file("preview.html")
        return

      if path == "/cartv_card.js":
        self._serve_web_file("cartv_card.js")
        return

      if path in ("/api/display/log", "/api/display/log/export"):
        return self._stream_log(method, path)
      if path == "/clock":
        return self._serve_web_file("clock.html")
      if path == "/api/display/time":
        return self._send_json(200, {"unixMs": time.time_ns() // 1000000})

      if path == "/op.m3u":
        cfg = self.settings_store.get()
        body = build_m3u_content(self._base_url(), cfg).encode("utf-8")
        self._send_bytes(200, body, "audio/x-mpegurl; charset=utf-8")
        return

      if path == "/api/display/settings":
        if method == "POST":
          raw = self._read_body()
          try:
            patch = json.loads(raw) if raw else {}
          except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid_json"})
            return
          if not isinstance(patch, dict):
            self._send_json(400, {"error": "expected_object"})
            return
          cfg, changed = self.settings_store.update(patch)
          if changed:
            self.pipeline.on_settings_changed(changed)
          self._send_json(200, {"ok": True, "settings": cfg, "changed": sorted(changed.keys())})
        else:
          self._send_json(200, {"ok": True, "settings": self.settings_store.get()})
        return

      if path == "/api/display/status":
        base = self._base_url()
        cfg = self.settings_store.get()
        self._send_json(200, {
          "ok": True,
          "settings": cfg,
          "canvases": CANVASES,
          "pipeline": self.pipeline.status(),
          "urls": {
            "settings": f"{base}/settings",
            "preview": f"{base}/preview",
            "m3u": f"{base}/op.m3u",
            "hls": f"{base}/live/index.m3u8",
            "ts": f"{base}/live/op.ts",
          },
        })
        return

      if path == "/live/index.m3u8":
        playlist = self.pipeline.get_hls_playlist(wait_timeout_s=6.0)
        if playlist is None:
          self._send_json(503, {"error": "hls_not_ready", "message": "HLS stream starting up"})
          return
        self._send_bytes(200, playlist.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8")
        return

      m = _SEG_RE.match(path)
      if m:
        seq = int(m.group(1))
        data = self.pipeline.get_hls_segment(seq)
        if data is None:
          self._send_json(404, {"error": "segment_not_found"})
          return
        start = time.monotonic()
        self._send_bytes(200, data, "video/mp2t", cache_control="no-cache")
        if method == "GET":
          self.pipeline.stats.sent(len(data), (time.monotonic()-start)*1000)
        return

      if path == "/live/mirror.ts":
        self._serve_chunked_hub("ts", "video/mp2t", mirror=True)
        return
      if path == "/live/op.ts":
        self._serve_chunked_hub("ts", "video/mp2t")
        return

      if path == "/live/preview.mp4":
        self._serve_chunked_hub("h264_fmp4", "video/mp4")
        return

      if path == "/live/preview.mjpg":
        self._serve_mjpeg()
        return

      self._send_json(404, {"error": "not_found"})
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
      pass
    except Exception:
      log.exception("unhandled error for %s %s", method, self.path)
      try:
        self._send_json(500, {"error": "internal_error"})
      except Exception:
        pass

  def _write_http_chunk(self, data: bytes) -> int:
    if not data:
      return 0
    header = f"{len(data):x}\r\n".encode("ascii")
    self.wfile.write(header)
    self.wfile.write(data)
    self.wfile.write(b"\r\n")
    self.wfile.flush()
    return len(header)+len(data)+2

  def _serve_chunked_hub(self, mode: str, content_type: str, mirror: bool = False) -> None:
    self.close_connection = True
    if self.command == "HEAD":
      return self._send_bytes(200, b"", content_type)
    if mode == "ts":
      self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
      self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 96*1024)
      self.connection.settimeout(2.0)
      sub = self.pipeline.subscribe_mirror() if mirror else self.pipeline.subscribe_ts()
      if sub is None:
        return self._send_json(409, {"error": "incompatible_output"})
      q, init_chunk = sub
      unsub = self.pipeline.unsubscribe_ts
    else:
      self.connection.settimeout(4.0)
      q, init_chunk = self.pipeline.subscribe_fmp4()
      unsub = self.pipeline.unsubscribe_fmp4

    try:
      self.send_response_only(200)
      self.send_header("Content-Type", content_type)
      self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
      self.send_header("Transfer-Encoding", "chunked")
      self.send_header("Connection", "close")
      self.end_headers()
      tracker = AckTracker(self.connection, self.pipeline.stats) if mode == "ts" else None
      if init_chunk:
        self._write_http_chunk(init_chunk)
      while True:
        try:
          chunk = q.get(timeout=tracker.wait_timeout() if tracker else 5.0)
        except queue.Empty:
          if tracker:
            tracker.observe()
          continue
        if chunk is None:
          break
        start = time.monotonic()
        wire_size = self._write_http_chunk(chunk)
        self.pipeline.stats.sent(len(chunk), (time.monotonic()-start)*1000, q.qsize())
        if tracker:
          tracker.sent(wire_size, getattr(chunk, "captured", None))
    except socket.timeout:
      self.pipeline.stats.count(writeTimeouts=1)
      return
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
      pass
    finally:
      unsub(q)
      try:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
      except Exception:
        pass

  def _serve_mjpeg(self) -> None:
    self.close_connection = True
    content_type = "multipart/x-mixed-replace; boundary=frame"
    if self.command == "HEAD":
      return self._send_bytes(200, b"", content_type)

    self.connection.settimeout(4.0)
    q, _ = self.pipeline.subscribe_mjpeg()
    try:
      self.send_response_only(200)
      self.send_header("Content-Type", content_type)
      self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
      self.send_header("Connection", "close")
      self.end_headers()
      while True:
        try:
          jpeg = q.get(timeout=5.0)
        except queue.Empty:
          continue
        if jpeg is None:
          break
        start = time.monotonic()
        self.wfile.write(b"--frame\r\n")
        self.wfile.write(b"Content-Type: image/jpeg\r\n")
        self.wfile.write(f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii"))
        self.wfile.write(jpeg)
        self.wfile.write(b"\r\n")
        self.wfile.flush()
        self.pipeline.stats.sent(len(jpeg), (time.monotonic()-start)*1000, q.qsize())
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
      pass
    finally:
      self.pipeline.unsubscribe_mjpeg(q)


class DisplayHttpServer(ThreadingHTTPServer):
  daemon_threads = True
  allow_reuse_address = True

  def server_close(self):
    super().server_close()
    if hasattr(self, "pipeline"):
      self.pipeline.stop()
      self.pipeline.stats.close()


def make_server(
  host: str = DEFAULT_HOST,
  port: int = DEFAULT_PORT,
  settings_store: DisplaySettingsStore | None = None,
  pipeline: DisplayPipeline | None = None,
  source_override: str | None = None,
) -> DisplayHttpServer:
  store = settings_store or DisplaySettingsStore()
  pipe = pipeline or DisplayPipeline(store, source_override=source_override)
  server = DisplayHttpServer((host, port), DisplayHttpHandler)
  server.settings_store = store  # type: ignore[attr-defined]
  server.pipeline = pipe         # type: ignore[attr-defined]

  class _BoundHandler(DisplayHttpHandler):
    pass

  _BoundHandler.settings_store = store
  _BoundHandler.pipeline = pipe
  server.RequestHandlerClass = _BoundHandler
  return server
