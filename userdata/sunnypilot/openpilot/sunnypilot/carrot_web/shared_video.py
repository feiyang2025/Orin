"""Remux the local Car TV TS feed for MSE without decoding or re-encoding."""
import logging
import urllib.request

from .h26x_stream import _ChunkedHttpSink

log = logging.getLogger(__name__)


class _LiveChunks:
  """HTTPResponse.read(n) can wait for several frames. Take available chunks."""
  def __init__(self, response):
    self.read = response.read1


def remux(source, sink):
  import av
  from fractions import Fraction
  with av.open(source, format="mpegts", options={"analyzeduration":"50000","probesize":"65536"}) as incoming:
    video = incoming.streams.video[0]
    if video.codec_context.name != "h264":
      raise ValueError("H264 required")
    with av.open(sink, "w", format="mp4", options={"movflags":"frag_every_frame+empty_moov+default_base_moof","flush_packets":"1"}) as output:
      track = output.add_stream_from_template(video)
      base = None
      for p in incoming.demux(video):
        if p.dts is None or p.pts is None:
          continue
        if base is None:
          if not p.is_keyframe:
            continue
          base = p.dts
        p.pts -= base
        p.dts -= base
        p.duration = p.duration or int(Fraction(1,20) / p.time_base)
        p.stream = track
        output.mux(p)


def serve(handler):
  handler.close_connection = True
  url = "http://127.0.0.1:7001/live/mirror.ts"
  try:
    source = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=4)
  except OSError:
    handler._send_json(503, {"error": "mirror_unavailable"})
    return
  with source:
    handler.connection.settimeout(4)
    handler.send_response_only(200)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
      with _ChunkedHttpSink(handler.wfile) as sink:
        remux(_LiveChunks(source), sink)
      handler.wfile.write(b"0\r\n\r\n")
    except (ConnectionError, TimeoutError):
      pass
    except Exception:
      log.warning("Mirror stream ended", exc_info=True)
