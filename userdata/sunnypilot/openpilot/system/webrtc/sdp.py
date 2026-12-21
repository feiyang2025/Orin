from openpilot.common.hardware import PC


def sanitize_browser_sdp(sdp: str) -> str:
  """Strip ICE signaling that WebRTC stacks mishandle in a browser offer.

  Browsers hide their host candidates behind mDNS names (``<uuid>.local``) and
  then send ``a=end-of-candidates``. When the local ICE agent cannot resolve
  those names it drops every one of them, and the end-of-candidates hint can
  make it prune its local components down to the components it saw - none - so
  gathering produces no candidates at all and the answer carries an ``m=video``
  line with no address. The viewer can then never connect.

  Both hints are only signaling conveniences here:
  * dropping end-of-candidates keeps the local components (and thus the host
    candidate we actually need),
  * dropping the unresolvable mDNS candidates avoids a pointless name
    resolution stall before the answer is built.

  The viewer still connects because it sends its own connectivity checks to our
  host candidate, and ICE learns the peer-reflexive pair from those checks.
  """
  if not PC:
    return sdp

  kept = []
  for line in sdp.splitlines():
    if line.startswith("a=end-of-candidates"):
      continue
    if line.startswith("a=candidate:") and ".local " in line:
      continue
    kept.append(line)
  return "\r\n".join(kept) + "\r\n"
