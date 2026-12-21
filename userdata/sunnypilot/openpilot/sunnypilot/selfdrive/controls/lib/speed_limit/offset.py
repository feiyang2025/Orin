"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.common.constants import CV
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.common import OffsetType

# Limits at or below this value are treated as strict (parking areas, factory
# grounds, ...). Chinese enforcement is especially strict there, so never add a
# positive offset: the target is the limit itself. A negative offset is still
# allowed.
STRICT_LIMIT_KPH = 30.


def speed_limit_offset_kph(limit_kph: float, offset_type: int, offset_value: float,
                           is_metric: bool) -> float:
  """Return the speed-limit offset in km/h for a limit given in km/h.

  Keep this policy in one place. The planner resolver and Carrot's road-limit
  path must compute the same target; otherwise the resolver can ask for
  100 + 10% = 110 km/h while `carrotMan.desiredSpeed` stays at 100.
  """
  if limit_kph <= 0. or offset_type == OffsetType.off:
    return 0.

  if offset_type == OffsetType.fixed:
    offset = float(offset_value)
    if not is_metric:
      offset *= CV.MPH_TO_KPH
  elif offset_type == OffsetType.percentage:
    offset = float(offset_value) * 0.01 * limit_kph
  elif offset_type == OffsetType.china_tolerance:
    # Chinese enforcement tolerance:
    #   limit <= 30 km/h  -> no overspeed (strict park / compound limit)
    #   limit < 45 km/h   -> 60 km/h
    #   45..59 km/h       -> +50%
    #   exactly 60 km/h   -> +20% (72 km/h)
    #   above 60 km/h     -> +10%
    # The rule is defined in km/h; leave imperial builds untouched.
    if not is_metric:
      return 0.
    if limit_kph <= STRICT_LIMIT_KPH:
      target_kph = limit_kph
    elif limit_kph < 45.:
      target_kph = 60.
    elif limit_kph < 60.:
      target_kph = limit_kph * 1.5
    elif limit_kph <= 60.:
      target_kph = limit_kph * 1.2
    else:
      target_kph = limit_kph * 1.1
    offset = target_kph - limit_kph
  else:
    raise NotImplementedError("Offset not supported")

  if limit_kph <= STRICT_LIMIT_KPH:
    # Applies to every offset type, not only china_tolerance. A fixed +10 in a
    # 30 km/h park would otherwise still command 40 km/h.
    offset = min(0., offset)
  return float(offset)
