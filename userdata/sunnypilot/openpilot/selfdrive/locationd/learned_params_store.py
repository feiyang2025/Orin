"""Per-vehicle persistent store for the live learners and the camera extrinsics.

What uses it
------------
  * `LiveTorqueParameters` (torqued)
  * `LiveDelay` (lagd)
  * `CalibrationParams` (calibrationd) - the camera extrinsics that calibrationd publishes
  * `LiveParametersV2` (paramsd) - the vehicle dynamics estimate (steer ratio / angle offset)

Why this exists
---------------
Upstream openpilot persists all of these in a single flat Param key holding a serialized
`log.Event` blob, and gates the restore on `CarParamsPrevRoute`. That combination has two failure
modes that we hit repeatedly on the PC build:

  1. The restore key is derived from `CarParamsPrevRoute`, which `card` rewrites on every route
     start. Any mismatch (opendbc update changing `lateralTuning.torque.*`, a fingerprint bump,
     the param being cleared) silently drops every point that had been learned.
  2. Both learners write their cache on a timer *regardless of whether anything was learned*.
     An unusable sensor stream therefore overwrites a fully-learned cache with an empty one,
     making progress non-monotonic: LT reached 100% (5692 points) and was back to 0 the next
     power cycle.

The layout used here fixes all of that (and a third problem that only the extrinsics have: one
global blob means car B drives with car A's camera extrinsics until calibrationd's spread check
finally trips - see calibrationd.py):

  * one Param key holds a JSON document keyed by `carFingerprint`, so switching vehicles keeps
    each car's progress isolated instead of invalidating it;
  * the legacy flat capnp blob is imported once, then rewritten in the new format;
  * a failed read logs and keeps going, it never deletes the cache;
  * callers decide *what* to save via a `keep` predicate, so a save can never move progress
    backwards. A learner that deliberately resets (poisoned bucket, or calibrationd deciding the
    mount moved) passes ``force=True``.
  * a vehicle with no entry gets *nothing*, i.e. it starts uncalibrated. Refusing to engage is the
    correct outcome for "we have never calibrated this car"; borrowing another car's numbers is what
    caused the steering fight on vehicle switch.

Cache entries are plain JSON so they stay readable with `strings` on a device that is not
booting, which is what makes this debuggable in the field.
"""
import base64
import json

from openpilot.cereal import log, messaging
from opendbc.car.structs import car
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

# Bump when the on-disk entry layout changes in a way that old entries cannot be read as.
# Entries carrying a different version are ignored (and overwritten), never crash the learner.
STORE_VERSION = 1

# log.ExtrinsicsCalibration.Status, in capnp declaration order. Stored as text rather than as the
# enum's int so the document stays readable with `strings`, which is what makes it debuggable on a
# device that is not booting.
CALIB_STATUS_NAMES = ("uncalibrated", "calibrated", "invalid", "recalibrating")


def calib_status_name(status) -> str:
  """Normalises an extrinsics calibration status to its capnp short name.

  Needed because the two sources disagree about the type: calibrationd assigns the enum member from
  the class (a plain int), while a blob reader hands back a `_DynamicEnum` that cannot be int()'d.
  Both have to serialise to the same text or the UI reads a different word per write.
  """
  if isinstance(status, int):
    return CALIB_STATUS_NAMES[status] if 0 <= status < len(CALIB_STATUS_NAMES) else CALIB_STATUS_NAMES[0]
  return str(status)


class LearnedParamsStore:
  """JSON document in a single Param key, namespaced per carFingerprint.

  Args:
    param_key: Param key holding the JSON document.
    legacy_decoder: optional ``fn(raw_bytes) -> dict | None`` used to import a cache that was
      written in the previous flat capnp format.
  """

  def __init__(self, param_key: str, legacy_decoder=None):
    self.param_key = param_key
    self.params = Params()
    self.legacy_decoder = legacy_decoder

  # ---------------------------------------------------------------- loading

  def _read_document(self) -> dict:
    """Always re-reads the param; there is deliberately no in-memory copy.

    These documents are written at most once every ~20 s, so the read is free, while a cached copy
    goes stale the moment a second instance (the UI, a reset button, the other learner) writes the
    same key - after which either side reads stale progress or clobbers the other's write.
    """
    raw = self.params.get(self.param_key)
    if raw is None:
      return {}
    if isinstance(raw, str):
      raw = raw.encode()

    # fast path: already the JSON document
    try:
      data = json.loads(raw.decode("utf-8"))
      if isinstance(data, dict):
        return data
    except (UnicodeDecodeError, json.JSONDecodeError):
      pass

    # legacy: a single serialized log.Event with no fingerprint attached. Park it under a
    # sentinel so any fingerprint can claim it; the next save rewrites the document for real.
    if self.legacy_decoder is not None:
      try:
        entry = self.legacy_decoder(raw)
        if entry is not None:
          cloudlog.info(f"{self.param_key}: imported legacy cache")
          return {"__legacy__": entry}
      except Exception:
        cloudlog.exception(f"{self.param_key}: failed to import legacy cache")

    cloudlog.warning(f"{self.param_key}: unrecognized cache format, starting empty")
    return {}

  def load(self, fingerprint: str, version: int = STORE_VERSION) -> dict | None:
    """Returns the entry for `fingerprint`, or None if absent/unusable.

    Never raises: a learner must always be able to start, even with a corrupt cache.
    """
    if not fingerprint:
      return None

    doc = self._read_document()
    entry = doc.get(fingerprint)
    if entry is None:
      legacy = doc.get("__legacy__")
      if isinstance(legacy, dict):
        # The legacy decoder already converts into the *current* entry layout, so an imported
        # blob carries the current store version by definition.
        entry = dict(legacy)
        entry.setdefault("version", version)

    if not isinstance(entry, dict):
      return None
    if entry.get("version") != version:
      cloudlog.info(f"{self.param_key}: ignoring cache for {fingerprint} (version {entry.get('version')} != {version})")
      return None

    return entry

  def _write(self, data: bytes) -> None:
    """Synchronous param write.

    Deliberately *not* put_nonblocking. Params::putNonBlocking pushes onto a queue owned by the
    C++ Params instance and drains it from a detached std::async thread, which means (a) a
    following get() from another instance may not see the value yet and (b) a write still queued
    when the process exits is lost outright. Both are unacceptable for a cache whose whole purpose
    is to survive a power cycle. These are written at most every ~20 s, so one fsync here is
    irrelevant next to the risk.
    """
    self.params.put(self.param_key, data, block=True)

  # ---------------------------------------------------------------- saving

  def save(self, fingerprint: str, entry: dict, keep=None, force: bool = False,
           version: int = STORE_VERSION) -> bool:
    """Merges `entry` into the document under `fingerprint` and writes it back.

    Args:
      keep: optional ``fn(current_entry | None, new_entry) -> bool``. Returning False skips the
        write, which is how a save is prevented from discarding progress that already exists.
      force: write even when `keep` says no. Used when a learner deliberately resets a poisoned
        accumulator and *wants* the empty state persisted.

    Returns:
      True if the param was written.
    """
    if not fingerprint:
      return False

    doc = self._read_document()
    current = doc.get(fingerprint)
    if not isinstance(current, dict):
      current = None

    if not force and keep is not None and not keep(current, entry):
      return False

    payload = dict(entry)
    payload["version"] = version
    if current == payload:
      return False

    doc = {k: v for k, v in doc.items() if k != "__legacy__"}
    doc[fingerprint] = payload
    try:
      # allow_nan=False on purpose: Python happily emits bare `NaN`, which is not valid JSON and
      # makes the whole document unreadable for the settings page. Failing loudly here (logged)
      # beats silently writing a cache that only Python can parse.
      self._write(json.dumps(doc, allow_nan=False).encode())
    except Exception:
      cloudlog.exception(f"{self.param_key}: failed to save cache")
      return False

    return True

  def clear(self, fingerprint: str | None = None) -> None:
    """Drops one fingerprint, or the whole document when fingerprint is None."""
    if fingerprint is None:
      try:
        self.params.remove(self.param_key)
      except Exception:
        cloudlog.exception(f"{self.param_key}: failed to clear cache")
      return

    doc = self._read_document()
    if doc.pop(fingerprint, None) is None:
      return
    try:
      # rewrite the pruned document rather than removing the param, so the other vehicles'
      # progress survives a per-car reset
      self._write(json.dumps(doc, allow_nan=False).encode())
    except Exception:
      cloudlog.exception(f"{self.param_key}: failed to clear entry for {fingerprint}")


# --------------------------------------------------------------------------- which vehicle is this


def car_fingerprint(params: Params) -> str | None:
  """carFingerprint of the vehicle these caches belong to, or None if it is not known yet.

  Prefers "CarParams" because that is the exact key torqued/lagd read to obtain the CarParams they
  key their cache on, so a reader cannot disagree with a writer about which vehicle a cache entry
  belongs to. card.py writes "CarParams" and "CarParamsPersistent" from the same bytes, so the two
  agree in practice; the fallback only matters on a device where "CarParams" has not been written
  yet, where reading the persistent one beats reporting no progress at all.
  """
  for key in ("CarParams", "CarParamsPersistent"):
    cp_bytes = params.get(key)
    if not cp_bytes:
      continue
    try:
      return messaging.log_from_bytes(cp_bytes, car.CarParams).carFingerprint or None
    except Exception:
      cloudlog.exception(f"invalid {key}")
  return None


# --------------------------------------------------------------------------- legacy import


def legacy_torque_entry(raw: bytes) -> dict:
  """Converts a flat `log.Event` lateralTorqueParameters blob into a store entry."""
  with log.Event.from_bytes(raw) as evt:
    ltp = evt.lateralTorqueParameters
    return {
      "valid": bool(ltp.valid),
      "useParams": bool(ltp.useParams),
      "latAccelFactorFiltered": float(ltp.latAccelFactorFiltered),
      "latAccelOffsetFiltered": float(ltp.latAccelOffsetFiltered),
      "frictionCoefficientFiltered": float(ltp.frictionCoefficientFiltered),
      "points": [[float(p[0]), float(p[1])] for p in ltp.points],
      "decay": float(ltp.decay),
      "legacyVersion": int(ltp.version),
    }


def legacy_delay_entry(raw: bytes) -> dict:
  """Converts a flat `log.Event` lateralDelay blob into a store entry."""
  with log.Event.from_bytes(raw) as evt:
    ld = evt.lateralDelay
    return {
      "lag": float(ld.lateralDelayEstimate),
      "blocks": int(ld.validBlocks),
      "idx": 0,  # the flat format never persisted the in-block cursor
      "legacyVersion": int(ld.version),
    }


def legacy_calib_entry(raw: bytes) -> dict:
  """Converts a flat `log.Event` extrinsicsCalibration blob into a store entry.

  This is the pre-keying format: one global blob for whichever car was last driven. It is adopted
  by the first vehicle to read it, then rewritten under that fingerprint, exactly like the learner
  caches. Every other vehicle starts uncalibrated.
  """
  with log.Event.from_bytes(raw) as evt:
    lc = evt.extrinsicsCalibration
    return {
      "rpy": [float(v) for v in lc.rpyCalib],
      "validBlocks": int(lc.validBlocks),
      "wideFromDeviceEuler": [float(v) for v in lc.wideFromDeviceEuler],
      "height": [float(v) for v in lc.height],
      "calStatus": calib_status_name(lc.calStatus),
    }


def live_parameters_entry(raw: bytes) -> dict:
  """Wraps a flat `log.Event` vehicleParameters blob as a store entry.

  The blob is kept whole (base64) instead of expanding the fields: paramsd also restores the
  filter's debug state, so a field-by-field entry would have to track every cereal schema change.
  """
  with log.Event.from_bytes(raw) as evt:
    _ = evt.vehicleParameters
  return {"blob": base64.b64encode(raw).decode("ascii")}


# --------------------------------------------------------------------------- keep predicates


def keep_more_points(current, new) -> bool:
  """Only accept a save that does not lose accumulated samples.

  The filtered values may legitimately move while re-converging, so only the sample count —
  the actual progress — is compared.
  """
  if current is None:
    return True
  return len(new.get("points") or []) >= len(current.get("points") or [])


def keep_more_blocks(current, new) -> bool:
  """lagd progress is the pair (valid_blocks, in-block cursor); it must not go backwards."""
  if current is None:
    return True
  return (new.get("blocks", 0), new.get("idx", 0)) >= (current.get("blocks", 0), current.get("idx", 0))


def keep_more_valid_blocks(current, new) -> bool:
  """Camera extrinsics progress is `validBlocks`; it must not go backwards."""
  if current is None:
    return True
  return new.get("validBlocks", 0) >= current.get("validBlocks", 0)
