"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""Entry point for the sunnypilot Vision web viewer process."""


import logging
import signal
import sys
import threading

from .actions import shutdown as shutdown_actions
from .config import DEFAULT_HOST, DEFAULT_PORT, default_route_ip
from .server import make_server
from .state import VisionStateStore

log = logging.getLogger("carrot_web")


def main() -> int:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

  store = VisionStateStore()
  store.start()

  try:
    server = make_server(DEFAULT_HOST, DEFAULT_PORT, state_store=store)
  except OSError:
    log.exception("cannot bind %s:%d (is another sunnypilot Vision/web server already running?)",
                  DEFAULT_HOST, DEFAULT_PORT)
    store.stop()
    return 1

  ip = default_route_ip() or "127.0.0.1"
  log.info("sunnypilot Vision listening on %s:%d (http://%s:%d/)", DEFAULT_HOST, DEFAULT_PORT, ip, DEFAULT_PORT)

  stopping = False

  def _stop(_signum, _frame):
    nonlocal stopping
    if stopping:
      return
    stopping = True
    log.info("shutting down sunnypilot Vision")
    # serve_forever() is running on this thread; shutdown() blocks until it
    # returns, so it must be triggered from a helper thread.
    threading.Thread(target=server.shutdown, daemon=True).start()

  signal.signal(signal.SIGINT, _stop)
  signal.signal(signal.SIGTERM, _stop)

  try:
    server.serve_forever(poll_interval=0.5)
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()
    store.stop()
    shutdown_actions()
  return 0


if __name__ == "__main__":
  sys.exit(main())
