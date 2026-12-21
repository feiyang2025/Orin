"""A sanity clip that is anchored to the seed value but can widen when the seed is wrong.

Why this exists
---------------
`torqued` fits `latAccelFactor` and `friction` by total-least-squares on live driving data, then
clamps the result to +-FACTOR_SANITY around the value the car shipped with:

    lo = (1 - 0.3) * seed,   hi = (1 + 0.3) * seed

That clamp does its job: a bad fit cannot run away with the steering. The problem is what it does
when the *seed* is the thing that is wrong. The fit pins against the edge forever, the first-order
filter creeps toward a number the data never supports, and the car spends the whole drive steering
with values nobody measured. From the driver's seat that is indistinguishable from "openpilot is
weak on this car", and the only cure is a long drive - tens of miles of the learner grinding toward
a ceiling it is structurally unable to cross.

A clamp that cannot be escaped is not a safety feature, it is a permanent silent bias. So this band
keeps the part that is load-bearing and gives up the part that blocks learning:

  * The edge the fit keeps pushing against grows, toward the fit, with damping.
  * Growth is one-sided. If the data only ever says "higher", only the upper edge moves.
  * Growth needs a *streak* of consistently pinned fits, so one bad stretch of road - a pothole, a
    crosswind, an unloaded junction - cannot move it on its own.
  * An absolute floor/ceiling is never crossed, so a fit that is merely wrong by an order of
    magnitude still cannot take the steering with it.
  * The band never shrinks, so it cannot oscillate around the seed.
  * The grown band is persisted alongside the learned values, so the escape survives a restart and
    the car does not spend the next drive rediscovering it.

Behaviour at startup is identical to the plain seed-relative clamp it replaces; the escape only
becomes reachable once the fit has actually been pinned.
"""
import math

from openpilot.common.swaglog import cloudlog

# Consecutive clipped fits before an edge is allowed to move. The fit is produced ~20x/s, so this
# is about a second of *consistently* pinned data rather than a single outlier.
PIN_STREAK = 25

# EMA over the raw estimates. The edge is aimed at this rather than at the latest value, so one
# spike cannot drag the band wide open.
EMA_ALPHA = 0.05

# How far past the seed the edge is placed when it moves. 1.0 would put it exactly on the EMA and
# immediately re-pin; 0 would never move. 0.8 lands inside the EMA with headroom on both sides,
# which is what makes the escape converge in a few steps instead of creeping.
RELAXATION = 0.8

# Minimum geometric step, so progress cannot stall if the EMA is flat or stale.
MIN_STEP = 1.05

# How much the pinned values may disagree before the streak stops counting as a signal. A genuinely
# mis-seeded car disagrees *consistently*; a degenerate fit scatters. Scaled by max(|ema|, |seed|)
# so a small parameter like friction is not failed by absolute noise on a near-zero mean.
PIN_TIGHT_REL = 0.25


class SeedBand:
  """Clips a learned quantity to a range around the value the car shipped with.

  Args:
    center: the seed value (`latAccelFactor` / `friction` from `torque_data/*.toml`).
    initial_frac: seed-relative half-width used before any escape, i.e. `FACTOR_SANITY`.
    abs_lo / abs_hi: hard bounds. No amount of escaping crosses these.
    name: label used in logs.

  A non-positive `center`, or one outside `[abs_lo, abs_hi]`, means there is no usable seed to be
  anchored to. In that case the band is the absolute range and does not grow - growth from a
  meaningless centre has no direction.
  """

  def __init__(self, center: float, initial_frac: float, abs_lo: float, abs_hi: float, name: str = ""):
    self.name = name
    self.abs_lo = float(abs_lo)
    self.abs_hi = float(abs_hi)
    self.center = float(center)
    self.growable = self.abs_lo < self.center < self.abs_hi

    if self.growable:
      self.lo = max(self.center * (1.0 - initial_frac), self.abs_lo)
      self.hi = min(self.center * (1.0 + initial_frac), self.abs_hi)
    else:
      self.lo, self.hi = self.abs_lo, self.abs_hi

    # per-side EMA and pin streak, so "the data says higher" and "the data says lower" are
    # tracked independently instead of cancelling out. The squared EMA tracks the second moment of
    # the same stream, which is what makes the tightness gate possible.
    self._ema_lo: float | None = None
    self._ema_hi: float | None = None
    self._sq_lo: float | None = None
    self._sq_hi: float | None = None
    self._pin_lo = 0
    self._pin_hi = 0
    self._tight_rejects = 0

  def __repr__(self) -> str:
    return f"SeedBand({self.name}, seed={self.center:.4f}, lo={self.lo:.4f}, hi={self.hi:.4f})"

  # ------------------------------------------------------------------ the hot path

  def observe(self, value: float, plausible: bool = True) -> float:
    """Feed one raw fit result, get back the value that is allowed through.

    `plausible` is the caller's verdict on whether this fit means anything at all. torqued derives it
    from the fit jointly; see `fit_is_plausible`. An implausible pin is still clipped, because the
    clip protects the steering whatever the fit says, but it is not allowed to widen the band.
    """
    value = float(value)
    if not math.isfinite(value):
      return value

    if plausible and value < self.lo:
      self._ema_lo, self._sq_lo = self._feed(self._ema_lo, self._sq_lo, value)
      self._pin_lo += 1
      self._pin_hi = 0
    elif plausible and value > self.hi:
      self._ema_hi, self._sq_hi = self._feed(self._ema_hi, self._sq_hi, value)
      self._pin_hi += 1
      self._pin_lo = 0
    else:
      # Drop the streaks *and* the EMAs. Keeping an EMA built from implausible pins would let a later
      # short run of plausible ones aim the edge at numbers that were never believable.
      self._pin_lo = 0
      self._pin_hi = 0
      self._ema_lo = self._ema_hi = None
      self._sq_lo = self._sq_hi = None

    if self.growable:
      if self._pin_hi >= PIN_STREAK:
        self._pin_hi = 0
        self._grow(+1)
      elif self._pin_lo >= PIN_STREAK:
        self._pin_lo = 0
        self._grow(-1)

    return min(max(value, self.lo), self.hi)

  @staticmethod
  def _feed(ema: float | None, sq: float | None, v: float) -> tuple[float, float]:
    """One EMA step for the value and for its square, so std comes from ema_sq - ema^2."""
    ema = v if ema is None else ema + EMA_ALPHA * (v - ema)
    sq = v * v if sq is None else sq + EMA_ALPHA * (v * v - sq)
    return ema, sq

  def _spread(self, side: int) -> float:
    """Stddev of the pinned stream on one side. Large means the disagreement is not a signal."""
    ema = self._ema_hi if side > 0 else self._ema_lo
    sq = self._sq_hi if side > 0 else self._sq_lo
    if ema is None or sq is None:
      return math.inf
    return math.sqrt(max(sq - ema * ema, 0.0))

  def _grow(self, side: int) -> None:
    """Move one edge toward the fit. Monotonic: an edge never walks back."""
    ema = self._ema_hi if side > 0 else self._ema_lo
    if ema is None:
      return

    # A streak of pins is only evidence if the pinned values agree with each other.
    spread = self._spread(side)
    if spread > PIN_TIGHT_REL * max(abs(ema), abs(self.center)):
      self._tight_rejects += 1
      if self._tight_rejects == 1 or self._tight_rejects % 40 == 0:
        cloudlog.info(f"torqued: {self.name} pinned {PIN_STREAK}x but those pins disagree "
                      + f"(mean {ema:.4f}, stddev {spread:.4f}) - degenerate fit, band held at "
                      + f"[{self.lo:.4f}, {self.hi:.4f}]")
      return

    before = self.hi if side > 0 else self.lo
    target = self.center + RELAXATION * (ema - self.center)
    if side > 0:
      self.hi = min(max(before * MIN_STEP, target), self.abs_hi)
    else:
      self.lo = max(min(before / MIN_STEP, target), self.abs_lo)
    after = self.hi if side > 0 else self.lo

    if after != before:
      # This is the definitive field signal that a shipped torque value is wrong: a fit that was both
      # believable and self-consistent could not fit inside the band around the seed.
      msg = f"torqued: {self.name} seed band {before:.4f} -> {after:.4f} (seed {self.center:.4f}); shipped torque_data value looks wrong"
      cloudlog.warning(msg)

  # ------------------------------------------------------------------ persistence

  def state(self) -> dict:
    return {"center": self.center, "lo": self.lo, "hi": self.hi}

  def restore(self, state) -> None:
    """Reinstate a persisted band, tolerating a seed that has since changed.

    An opendbc update or a CustomTorqueParams edit moves the seed under a stored band. The band is
    kept - it records where the car *actually* settled, which did not change - but it is widened to
    re-contain the new seed, otherwise the learner would be clipped against an edge that has
    nothing to do with it.
    """
    if not isinstance(state, dict):
      return
    try:
      lo = float(state["lo"])
      hi = float(state["hi"])
    except (KeyError, TypeError, ValueError):
      return
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
      return

    lo = min(max(lo, self.abs_lo), self.abs_hi)
    hi = min(max(hi, self.abs_lo), self.abs_hi)
    if hi <= lo:
      return

    self.lo = min(lo, self.center, self.abs_hi)
    self.hi = max(hi, self.center, self.abs_lo)
    self.lo = max(self.lo, self.abs_lo)
    self.hi = min(self.hi, self.abs_hi)
