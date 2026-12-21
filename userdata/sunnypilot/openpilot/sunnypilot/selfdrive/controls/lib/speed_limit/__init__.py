"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
LIMIT_ADAPT_ACC = -1.  # m/s^2 Ideal acceleration for the adapting (braking) phase when approaching speed limits.
LIMIT_MAX_MAP_DATA_AGE = 10.  # s Maximum time to hold to map data, then consider it invalid inside limits controllers.

# Maximum age of the speed limit reported by the navigation app (`carrotMan.navSpdLimit`).
# When mapd / web_mapd has no limit for the road, a fresh navigation-app limit is used
# as the map source. Once the app stops refreshing it (route ended, phone disconnected)
# the value must stop counting as map data.
LIMIT_CARROT_NAV_DATA_AGE = 10.  # s

# Maximum age of the speed limit carried by the BYD HD navigation feed
# (`bydNavInfo.speedLimitKph`, from the OEM TBT stream). While the bridge is
# publishing, SubMaster freshness gates it; this window additionally retires the
# value when the road changed and the TBT keep-repeats the previous limit.
LIMIT_HD_NAV_DATA_AGE = 10.  # s

# In map-priority mode, keep the last valid map limit across short gaps (stale
# navigation packet, temporary GPS loss) instead of letting a camera reading
# take over. The hold is cleared when the map reports a different road.
LIMIT_MAP_HOLD_TIME = 10.  # s

# Vision speed-limit cross-check against map / carrot-man navigation data.
# A camera reading that is not corroborated by any valid reference and drops
# more than LIMIT_VISION_SUDDEN_DROP_RATIO below the highest reference is held
# at the previous confirmed value. This is the "100 km/h sign ahead but actually
# a 40 km/h ramp sign" case: the plate is hard to read, the map usually is not.
LIMIT_VISION_SUDDEN_DROP_RATIO = 0.20
LIMIT_VISION_MATCH_RATIO = 0.10       # relative tolerance when comparing values
LIMIT_VISION_MATCH_MIN_KPH = 5.0      # absolute floor for that tolerance
LIMIT_VISION_AHEAD_MAX_DISTANCE = 300.0  # m, how far ahead a map limit may corroborate
LIMIT_VISION_MAX_KPH = 200.0

# Speed Limit Assist constants
PCM_LONG_REQUIRED_MAX_SET_SPEED = {
  True: (33.3333, 36.1111),  # km/h, (120, 130)
  False: (31.2928, 35.7632),  # mph, (70, 80)
}

CONFIRM_SPEED_THRESHOLD = {
  True: 80,   # km/h
  False: 50,  # mph
}
