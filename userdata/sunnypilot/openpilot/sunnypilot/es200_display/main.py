"""CLI entry point for ES200 OP display prototype."""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from .config import DEFAULT_HOST, DEFAULT_PORT, default_route_ip
from .server import make_server

log = logging.getLogger("es200_display")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="ES200 openpilot display & Car TV streaming server")
  parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
  parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 7000)")
  parser.add_argument("--source", default=None, choices=("auto", "mock", "visionipc", "x11"),
                      help="Override frame source (default: from settings / auto)")
  args = parser.parse_args(argv)

  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
  import cv2
  cv2.setNumThreads(min(4, cv2.getNumThreads()))
  server = make_server(host=args.host, port=args.port, source_override=args.source)
  ip = default_route_ip()
  log.info("ES200 OP Display listening on %s:%d", args.host, args.port)
  log.info("  Settings : http://%s:%d/settings", ip, args.port)
  log.info("  Preview  : http://%s:%d/preview", ip, args.port)
  log.info("  Car TV   : http://%s:%d/op.m3u", ip, args.port)
  log.info("  HLS      : http://%s:%d/live/index.m3u8", ip, args.port)
  log.info("  MPEG-TS  : http://%s:%d/live/op.ts", ip, args.port)

  stopping = False

  def _stop(_sig, _frame):
    nonlocal stopping
    if stopping:
      return
    stopping = True
    log.info("shutting down ES200 OP Display")
    threading.Thread(target=server.shutdown, daemon=True).start()

  signal.signal(signal.SIGINT, _stop)
  signal.signal(signal.SIGTERM, _stop)

  try:
    server.serve_forever(poll_interval=0.5)
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()
    server.pipeline.stop()  # type: ignore[attr-defined]
  return 0


if __name__ == "__main__":
  sys.exit(main())
