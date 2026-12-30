"""
Standalone Amap (Gaode) Web Service API helper for carrot_web (/gaode).

Provides:
- Persistent AmapWebKey storage under CARROT_STATE_DIR/amap_config.json
- POI text search via restapi.amap.com/v3/place/text
- Driving route calculation via restapi.amap.com/v3/direction/driving
- Active route state cache (ready for fusion with BYD map_provider / SP)
"""
from __future__ import annotations

import json
import math
import os
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from .config import CARROT_STATE_DIR

AMAP_CONFIG_PATH = os.path.join(CARROT_STATE_DIR, "amap_config.json")
WEB_NAV_STATE_PATH = "/run/carrot-byd-nav-live/web_nav.json"
_active_route: dict[str, Any] | None = None


_route_lock = threading.RLock()


def _write_web_nav_state(payload: dict[str, Any]) -> None:
  os.makedirs(os.path.dirname(WEB_NAV_STATE_PATH), exist_ok=True)
  tmp = WEB_NAV_STATE_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False)
  os.replace(tmp, WEB_NAV_STATE_PATH)


def _activate(result, steps):
  global _active_route
  if not result["paths"] or not steps or any(not st.get("endWgs") for st in steps):
    return {"ok": False, "error": "路线缺少路口坐标，请重新算路"}
  path = result["paths"][0]
  with _route_lock:
    _write_web_nav_state({
      "active": True, "ts": result["ts"], "destName": result["destName"],
      "destWgs": result["destWgs"], "destGcj": result["destGcj"],
      "originWgs": steps[0]["shapeWgs"][0], "steps": steps,
      **{k: path.get(k, []) for k in ("distanceM", "durationS", "trafficLights", "polyline", "tmcs")},
    })
    _active_route = result
  return result


def _out_of_china(lat: float, lon: float) -> bool:
  return lon < 72.004 or lon > 137.8347 or lat < 0.8293 or lat > 55.8271


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
  if _out_of_china(lat, lon):
    return lat, lon
  a = 6378245.0
  ee = 0.00669342162296594323
  x, y = lon - 105.0, lat - 35.0
  dlat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
  dlat += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  dlat += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
  dlat += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
  dlon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
  dlon += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  dlon += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
  dlon += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
  rad = lat / 180.0 * math.pi
  magic = 1.0 - ee * math.sin(rad) ** 2
  sqrt_m = math.sqrt(magic)
  dlat = (dlat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrt_m) * math.pi)
  dlon = (dlon * 180.0) / (a / sqrt_m * math.cos(rad) * math.pi)
  return lat + dlat, lon + dlon


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
  if _out_of_china(lat, lon):
    return lat, lon
  glat, glon = wgs84_to_gcj02(lat, lon)
  return lat * 2.0 - glat, lon * 2.0 - glon


def load_config() -> dict[str, Any]:
  cfg: dict[str, Any] = {"amapWebKey": "", "lastLat": 39.5551, "lastLon": 116.7584}
  try:
    if os.path.isfile(AMAP_CONFIG_PATH):
      with open(AMAP_CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
      if isinstance(data, dict):
        cfg.update(data)
  except Exception:
    pass
  return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
  cfg = load_config()
  if "amapWebKey" in updates:
    cfg["amapWebKey"] = str(updates["amapWebKey"] or "").strip()
  if "lastLat" in updates and "lastLon" in updates:
    try:
      cfg["lastLat"] = float(updates["lastLat"])
      cfg["lastLon"] = float(updates["lastLon"])
    except (TypeError, ValueError):
      pass
  os.makedirs(os.path.dirname(AMAP_CONFIG_PATH), exist_ok=True)
  tmp = AMAP_CONFIG_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
  os.replace(tmp, AMAP_CONFIG_PATH)
  return cfg


def _ssl_context() -> ssl.SSLContext:
  for ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
    if os.path.isfile(ca):
      return ssl.create_default_context(cafile=ca)
  try:
    import certifi
    return ssl.create_default_context(cafile=certifi.where())
  except Exception:
    return ssl.create_default_context()


def _amap_get(url: str, params: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
  qs = urllib.parse.urlencode(params)
  req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "sunnypilot-gaode/1.0"})
  with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
    return json.loads(resp.read().decode("utf-8", "replace"))


def _http_get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 7.0) -> Any:
  hdrs = {"User-Agent": "Mozilla/5.0 (sunnypilot-nav/1.0)"}
  if headers:
    hdrs.update(headers)
  req = urllib.request.Request(url, headers=hdrs)
  with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
    return json.loads(resp.read().decode("utf-8", "replace"))


def _parse_coord_query(kw: str) -> dict[str, Any] | None:
  """Allow direct 'lat,lon' or 'lon,lat' input with zero network/key."""
  s = kw.replace("，", ",").strip()
  if "," not in s:
    return None
  parts = [p.strip() for p in s.split(",")]
  if len(parts) != 2:
    return None
  try:
    a, b = float(parts[0]), float(parts[1])
  except ValueError:
    return None
  # Heuristic for China: lat in [3, 55], lon in [72, 138]
  if 3.0 <= a <= 55.0 and 72.0 <= b <= 138.0:
    wlat, wlon = a, b
  elif 72.0 <= a <= 138.0 and 3.0 <= b <= 55.0:
    wlon, wlat = a, b
  else:
    return None
  glat, glon = wgs84_to_gcj02(wlat, wlon)
  return {
    "name": f"坐标 ({wlat:.5f}, {wlon:.5f})",
    "address": "直输 WGS-84 坐标",
    "cityname": "",
    "gcjLat": round(glat, 6),
    "gcjLon": round(glon, 6),
    "wgsLat": round(wlat, 6),
    "wgsLon": round(wlon, 6),
  }


def _baidu_tips_fallback(kw: str) -> dict[str, Any]:
  """Keyless fallback autocomplete via Baidu public web /su endpoint."""
  url = "https://map.baidu.com/su?" + urllib.parse.urlencode({"wd": kw, "cid": "1", "type": "0", "newmap": "1"})
  try:
    data = _http_get_json(url, headers={"Referer": "https://map.baidu.com/"}, timeout=5.0)
  except Exception as e:
    return {"ok": False, "error": f"免费百度联想失败: {e}"}
  tips = []
  for item in data.get("s") or []:
    parts = str(item).split("$")
    if len(parts) < 4:
      continue
    city_s = parts[0].strip()
    dist_s = parts[1].strip()
    name = parts[3].strip()
    if not name:
      continue
    tips.append({
      "name": name,
      "district": f"{city_s}{dist_s}",
      "address": f"{city_s} {dist_s} (免Key兜底)".strip(),
      "gcjLat": None,
      "gcjLon": None,
      "wgsLat": None,
      "wgsLon": None,
    })
  return {"ok": True, "source": "baidu_free", "tips": tips[:10]}


def _osm_poi_fallback(kw: str, location_gcj: str = "") -> dict[str, Any]:
  """Keyless fallback geocoding via Nominatim + Photon (WGS84 -> GCJ02)."""
  pois: list[dict[str, Any]] = []
  # 1) Nominatim
  try:
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({
      "q": kw, "format": "json", "limit": 6, "countrycodes": "cn",
    })
    arr = _http_get_json(url, timeout=6.0)
    if isinstance(arr, list):
      for item in arr:
        try:
          wlat, wlon = float(item["lat"]), float(item["lon"])
          glat, glon = wgs84_to_gcj02(wlat, wlon)
          disp = str(item.get("display_name", ""))
          name = str(item.get("name") or disp.split(",")[0] or kw).strip()
          pois.append({
            "name": name,
            "address": disp[:60] + " (免Key兜底)",
            "cityname": "",
            "gcjLat": round(glat, 6), "gcjLon": round(glon, 6),
            "wgsLat": round(wlat, 6), "wgsLon": round(wlon, 6),
          })
        except (KeyError, ValueError, TypeError):
          continue
  except Exception:
    pass
  # 2) Photon (if Nominatim returned empty)
  if not pois:
    try:
      p_params: dict[str, Any] = {"q": kw, "limit": 6}
      if "," in location_gcj:
        lo_s, la_s = location_gcj.split(",", 1)
        p_params["lat"], p_params["lon"] = float(la_s), float(lo_s)
      url = "https://photon.komoot.io/api/?" + urllib.parse.urlencode(p_params)
      data = _http_get_json(url, timeout=6.0)
      for feat in (data.get("features") or []):
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        props = feat.get("properties") or {}
        if len(coords) >= 2:
          wlon, wlat = float(coords[0]), float(coords[1])
          glat, glon = wgs84_to_gcj02(wlat, wlon)
          pois.append({
            "name": str(props.get("name") or kw),
            "address": f"{props.get('city', '')} {props.get('district', '')} (免Key兜底)".strip(),
            "cityname": str(props.get("city", "")),
            "gcjLat": round(glat, 6), "gcjLon": round(glon, 6),
            "wgsLat": round(wlat, 6), "wgsLon": round(wlon, 6),
          })
    except Exception:
      pass
  if pois:
    return {"ok": True, "source": "osm_free", "pois": pois}
  return {"ok": False, "error": "免Key兜底未搜到该地名，可尝试加城市名或直接输入经纬度"}


def _osrm_maneuver_cn(mtype: str, mod: str) -> str:
  m = (mod or "").lower()
  t = (mtype or "").lower()
  if t == "arrive":
    return "到达目的地"
  if "uturn" in m:
    return "掉头"
  if t in ("exit roundabout", "exit rotary"):
    return "驶出环岛"
  if "roundabout" in t or t == "rotary":
    return "进入环岛"
  if "slight left" in m:
    return "左前方"
  if "slight right" in m:
    return "右前方"
  if "left" in m:
    return "左转"
  if "right" in m:
    return "右转"
  return "直行"


def _osrm_route_fallback(orig_gcj_lat: float, orig_gcj_lon: float,
                         dest_gcj_lat: float, dest_gcj_lon: float,
                         dest_name: str = "") -> dict[str, Any]:
  """Keyless fallback driving route via public OSRM (WGS84 -> GCJ02)."""
  owlat, owlon = gcj02_to_wgs84(orig_gcj_lat, orig_gcj_lon)
  dwlat, dwlon = gcj02_to_wgs84(dest_gcj_lat, dest_gcj_lon)
  url = (f"https://router.project-osrm.org/route/v1/driving/"
         f"{owlon:.6f},{owlat:.6f};{dwlon:.6f},{dwlat:.6f}"
         f"?overview=full&geometries=geojson&steps=true")
  try:
    data = _http_get_json(url, timeout=10.0)
  except Exception as e:
    return {"ok": False, "error": f"免Key兜底算路失败: {e}"}
  routes = data.get("routes") or []
  if data.get("code") != "Ok" or not routes:
    return {"ok": False, "error": "免Key兜底未规划出路线"}

  rt = routes[0]
  coords_gcj: list[list[float]] = []
  for pt in ((rt.get("geometry") or {}).get("coordinates") or []):
    if len(pt) >= 2:
      gla, glo = wgs84_to_gcj02(float(pt[1]), float(pt[0]))
      coords_gcj.append([round(gla, 6), round(glo, 6)])

  steps_out = []
  live_steps = []
  for leg in (rt.get("legs") or []):
    items = leg.get("steps") or []
    # Each OSRM action occurs at the start of that step. Pair it with the preceding approach.
    for st, following in zip(items, items[1:], strict=False):
      man = following.get("maneuver") or {}
      act = _osrm_maneuver_cn(str(man.get("type", "")), str(man.get("modifier", "")))
      road = str(st.get("name", "") or "")
      dist = int(float(st.get("distance", 0) or 0))
      shape = [[float(y), float(x)] for x, y, *_ in (st.get("geometry") or {}).get("coordinates", [])]
      if not shape:
        return {"ok": False, "error": "路线缺少道路形状"}
      step = {
        "instruction": f"沿{road}行驶{dist}米后{act}", "road": road, "distance": dist, "action": act,
        "endGcj": list(wgs84_to_gcj02(*shape[-1])), "endWgs": shape[-1],
      }
      steps_out.append(step)
      live_steps.append({**step, "shapeWgs": shape})

  path_item = {
    "index": 0,
    "strategy": "免Key兜底路线 (OSRM)",
    "distanceM": int(float(rt.get("distance", 0) or 0)),
    "durationS": int(float(rt.get("duration", 0) or 0)),
    "trafficLights": 0,
    "polyline": coords_gcj,
    "steps": steps_out,
  }
  result = {
    "ok": True,
    "source": "osrm_free",
    "ts": time.time(),
    "destName": dest_name,
    "destGcj": [round(dest_gcj_lat, 6), round(dest_gcj_lon, 6)],
    "destWgs": [round(dwlat, 6), round(dwlon, 6)],
    "paths": [path_item],
  }
  return _activate(result, live_steps)


def search_poi(keywords: str, city: str = "", location_gcj: str = "") -> dict[str, Any]:
  kw = (keywords or "").strip()
  if not kw:
    return {"ok": False, "error": "请输入搜索关键词"}
  # Direct coordinate input always works offline without any key
  direct = _parse_coord_query(kw)
  if direct is not None:
    return {"ok": True, "source": "coord", "pois": [direct]}

  cfg = load_config()
  key = cfg.get("amapWebKey", "").strip()
  if not key:
    return _osm_poi_fallback(kw, location_gcj)
  params: dict[str, Any] = {
    "key": key,
    "keywords": kw,
    "offset": 12,
    "page": 1,
    "extensions": "base",
  }
  if city:
    params["city"] = city
  if location_gcj:
    params["location"] = location_gcj
  try:
    data = _amap_get("https://restapi.amap.com/v3/place/text", params)
  except Exception:
    return _osm_poi_fallback(kw, location_gcj)
  if str(data.get("status")) != "1":
    return _osm_poi_fallback(kw, location_gcj)

  pois = []
  for p in data.get("pois", []) or []:
    loc = str(p.get("location", ""))
    if "," not in loc:
      continue
    try:
      lon_s, lat_s = loc.split(",", 1)
      glon, glat = float(lon_s), float(lat_s)
      wlat, wlon = gcj02_to_wgs84(glat, glon)
    except ValueError:
      continue
    pois.append({
      "name": str(p.get("name", "")),
      "address": str(p.get("address", "") or p.get("adname", "")),
      "cityname": str(p.get("cityname", "")),
      "gcjLat": round(glat, 6),
      "gcjLon": round(glon, 6),
      "wgsLat": round(wlat, 6),
      "wgsLon": round(wlon, 6),
    })
  return {"ok": True, "source": "amap", "pois": pois}


def search_tips(keywords: str, city: str = "", location_gcj: str = "") -> dict[str, Any]:
  """Real-time place name autocomplete: Amap primary, keyless Baidu /su fallback."""
  kw = (keywords or "").strip()
  if not kw:
    return {"ok": True, "tips": []}
  cfg = load_config()
  key = cfg.get("amapWebKey", "").strip()
  if not key:
    return _baidu_tips_fallback(kw)
  params: dict[str, Any] = {
    "key": key,
    "keywords": kw,
    "datatype": "all",
  }
  if city:
    params["city"] = city
  if location_gcj:
    params["location"] = location_gcj
  try:
    data = _amap_get("https://restapi.amap.com/v3/assistant/inputtips", params, timeout=5.0)
  except Exception:
    return _baidu_tips_fallback(kw)
  if str(data.get("status")) != "1":
    return _baidu_tips_fallback(kw)

  tips = []
  for t in data.get("tips", []) or []:
    name = str(t.get("name", "")).strip()
    if not name:
      continue
    loc = str(t.get("location", "") or "")
    glat = glon = wlat = wlon = None
    if "," in loc:
      try:
        lon_s, lat_s = loc.split(",", 1)
        glon, glat = float(lon_s), float(lat_s)
        wlat, wlon = gcj02_to_wgs84(glat, glon)
        glat, glon = round(glat, 6), round(glon, 6)
        wlat, wlon = round(wlat, 6), round(wlon, 6)
      except ValueError:
        glat = glon = wlat = wlon = None
    addr = t.get("address", "")
    if isinstance(addr, list):
      addr = " ".join(str(x) for x in addr if x)
    dist = str(t.get("district", "") or "")
    tips.append({
      "name": name,
      "district": dist,
      "address": str(addr or dist),
      "gcjLat": glat,
      "gcjLon": glon,
      "wgsLat": wlat,
      "wgsLon": wlon,
    })
  return {"ok": True, "source": "amap", "tips": tips[:10]}


def calc_route(orig_gcj_lat: float, orig_gcj_lon: float,
               dest_gcj_lat: float, dest_gcj_lon: float,
               dest_name: str = "", strategy: int = 10) -> dict[str, Any]:
  cfg = load_config()
  key = cfg.get("amapWebKey", "").strip()
  if not key:
    return _osrm_route_fallback(orig_gcj_lat, orig_gcj_lon, dest_gcj_lat, dest_gcj_lon, dest_name)

  params = {
    "key": key,
    "origin": f"{orig_gcj_lon:.6f},{orig_gcj_lat:.6f}",
    "destination": f"{dest_gcj_lon:.6f},{dest_gcj_lat:.6f}",
    "strategy": strategy,
    "extensions": "all",
  }
  try:
    data = _amap_get("https://restapi.amap.com/v3/direction/driving", params, timeout=10.0)
  except Exception:
    return _osrm_route_fallback(orig_gcj_lat, orig_gcj_lon, dest_gcj_lat, dest_gcj_lon, dest_name)
  if str(data.get("status")) != "1":
    return _osrm_route_fallback(orig_gcj_lat, orig_gcj_lon, dest_gcj_lat, dest_gcj_lon, dest_name)

  paths_out = []
  live_steps = []
  for idx, path in enumerate((data.get("route") or {}).get("paths") or []):
    coords: list[list[float]] = []
    steps_out = []
    tmcs_out = []
    for st in path.get("steps") or []:
      for tmc in st.get("tmcs") or []:
        try:
          td = int(float(tmc.get("distance", 0) or 0))
          if td > 0:
            tmcs_out.append({"status": str(tmc.get("status", "未知")), "distance": td})
        except (TypeError, ValueError):
          pass
      poly = str(st.get("polyline", ""))
      step_pts: list[list[float]] = []
      for pair in poly.split(";"):
        if "," in pair:
          try:
            lo, la = pair.split(",", 1)
            pt = [round(float(la), 6), round(float(lo), 6)]
            coords.append(pt)
            step_pts.append(pt)
          except ValueError:
            pass
      if not step_pts:
        return {"ok": False, "error": "路线缺少道路形状"}
      end_gcj = step_pts[-1]
      ewlat, ewlon = gcj02_to_wgs84(*end_gcj)
      end_wgs = [round(ewlat, 6), round(ewlon, 6)]
      steps_out.append({
        "instruction": str(st.get("instruction", "")),
        "road": st.get("road") if isinstance(st.get("road"), str) else "",
        "distance": int(float(st.get("distance", 0) or 0)),
        "action": str(st.get("action", "")),
        "endGcj": end_gcj,
        "endWgs": end_wgs,
      })
      if idx == 0:
        live_steps.append({**steps_out[-1], "shapeWgs": [gcj02_to_wgs84(*pt) for pt in step_pts]})
    paths_out.append({
      "index": idx,
      "strategy": str(path.get("strategy", f"方案 {idx + 1}")),
      "distanceM": int(float(path.get("distance", 0) or 0)),
      "durationS": int(float(path.get("duration", 0) or 0)),
      "trafficLights": int(float(path.get("traffic_lights", 0) or 0)),
      "polyline": coords,
      "steps": steps_out,
      "tmcs": tmcs_out,
    })

  wlat, wlon = gcj02_to_wgs84(dest_gcj_lat, dest_gcj_lon)
  result = {
    "ok": True,
    "ts": time.time(),
    "destName": dest_name,
    "destGcj": [round(dest_gcj_lat, 6), round(dest_gcj_lon, 6)],
    "destWgs": [round(wlat, 6), round(wlon, 6)],
    "paths": paths_out,
  }
  return _activate(result, live_steps)


def stop_route() -> dict[str, Any]:
  global _active_route
  with _route_lock:
    _write_web_nav_state({"active": False, "ts": time.time()})
    _active_route = None
  return {"ok": True}


def active_route() -> dict[str, Any] | None:
  with _route_lock:
    return _read_active_route()


def _read_active_route() -> dict[str, Any] | None:
  global _active_route
  if _active_route is not None:
    return _active_route
  try:
    if os.path.isfile(WEB_NAV_STATE_PATH):
      with open(WEB_NAV_STATE_PATH, encoding="utf-8") as f:
        raw = json.load(f)
      if isinstance(raw, dict) and raw.get("active"):
        steps = [{k: v for k, v in st.items() if k != "shapeWgs"} for st in raw.get("steps") or []]
        poly = raw.get("polyline")
        if not poly:
          poly = [st["endGcj"] for st in steps if isinstance(st, dict) and st.get("endGcj")]
        dest_gcj = raw.get("destGcj")
        if not dest_gcj and raw.get("destWgs"):
          gla, glo = wgs84_to_gcj02(float(raw["destWgs"][0]), float(raw["destWgs"][1]))
          dest_gcj = [round(gla, 6), round(glo, 6)]
        if poly and len(poly) >= 2:
          _active_route = {
            "ok": True,
            "ts": raw.get("ts", time.time()),
            "destName": str(raw.get("destName", "")),
            "destGcj": dest_gcj,
            "destWgs": raw.get("destWgs"),
            "paths": [{
              "index": 0,
              "strategy": "当前导航路线",
              "distanceM": int(raw.get("distanceM", 0) or 0),
              "durationS": int(raw.get("durationS", 0) or 0),
              "trafficLights": int(raw.get("trafficLights", 0) or 0),
              "polyline": poly,
              "steps": steps,
              "tmcs": raw.get("tmcs", []),
            }],
          }
  except Exception:
    pass
  return _active_route


HD_ROAD_TSV_CANDIDATES = (
  "/userdata/carrot-byd-road-refresh/state/road_accumulator.tsv",
  "/userdata/carrot-byd-road-refresh/state/final_verify/roads-from-mfr.tsv",
  "/userdata/carrot-byd-road-refresh/state/v3_wide/roads-mfr.tsv",
)
HD_ANCHOR_PATH = "/userdata/carrot-byd-road-refresh/state/anchor.json"


_hd_lock = threading.Lock()
_hd_signature = None
_hd_result = None
HD_LANE_PATHS = (
  os.path.join(os.path.dirname(__file__), "web", "assets", "byd-lane-cache.json"),
  "/userdata/openpilot/openpilot/selfdrive/carrot/web/assets/byd-lane-cache.json",
)


def _file_version(path):
  try:
    st = os.stat(path)
    return st.st_ino, st.st_size, st.st_mtime_ns
  except OSError:
    return None


def _lane_overlay():
  # Only refresh.publish_lanes outputs a validated, explicitly tagged cache.
  # Raw lane-frame.json and local-metre previews are never map coordinates.
  for path in HD_LANE_PATHS:
    try:
      with open(path, "rb") as f:
        raw = f.read(2_000_001)
      if len(raw) > 2_000_000:
        continue
      data = json.loads(raw)
      if not isinstance(data, dict) or data.get("coordinateSpace") != "gcj02":
        continue
      stamp = int(data["fetchedAtMs"])
      lines = data["lanes"]
      if not isinstance(lines, list) or not 0 < len(lines) <= 128:
        continue
      checked = []
      for line in lines:
        if not isinstance(line, list) or not 2 <= len(line) <= 4096:
          raise ValueError("invalid line")
        points = [[float(y), float(x)] for x, y in line]
        if not all(0 < lat < 60 and 70 < lon < 140 for lat, lon in points):
          raise ValueError("invalid coordinates")
        checked.append(points)
      return stamp, checked
    except (OSError, ValueError, KeyError, OverflowError, TypeError, RecursionError):
      continue
  return 0, []


def load_byd_hdmap() -> dict[str, Any]:
  global _hd_signature, _hd_result
  with _hd_lock:
    paths = (*HD_ROAD_TSV_CANDIDATES, HD_ANCHOR_PATH)
    sig = tuple((path, _file_version(path)) for path in paths)
    if sig != _hd_signature or _hd_result is None:
      result = _decode_hdmap()
      # Never retain a parse made across a concurrent cache replacement.
      if sig != tuple((path, _file_version(path)) for path in paths):
        return {"ok": False, "roads": [], "laneLines": []}
      _hd_signature, _hd_result = sig, result
    # Refuse future or old lane snapshots. Never infer a lane ID from a line.
    # A producer may rewrite a same-length lane frame within one filesystem tick.
    stamp, lanes = _lane_overlay()
    age_ms = time.time_ns() // 1_000_000 - stamp
    return {**_hd_result, "laneLines": lanes if 0 <= age_ms < 300_000 else [],
            "laneTtlMs": 300_000 - age_ms if 0 <= age_ms < 300_000 else 0}


def _decode_hdmap() -> dict[str, Any]:
  """Load accumulated BYD HD road polylines (decoded from delta-encoded 1e-6 deg TSV) + tile bbox."""
  tsv_path = None
  for cand in HD_ROAD_TSV_CANDIDATES:
    if os.path.isfile(cand) and os.path.getsize(cand) > 0:
      tsv_path = cand
      break

  roads: list[dict[str, Any]] = []
  min_lat, max_lat = 90.0, -90.0
  min_lon, max_lon = 180.0, -180.0
  total_pts = 0

  if tsv_path:
    try:
      with open(tsv_path, encoding="utf-8", errors="replace") as f:
        for line in f:
          parts = line.strip().split()
          if len(parts) < 5 or len(parts) % 2 == 0 or len(parts) > 8193:
            continue
          try:
            road_id = parts[0]
            lon_i = int(parts[1])
            lat_i = int(parts[2])
            pts: list[list[float]] = []
            # Convert WGS84 -> GCJ-02 so BYD HD roads align with Amap tiles
            glat, glon = wgs84_to_gcj02(lat_i / 1e6, lon_i / 1e6)
            pts.append([round(glat, 6), round(glon, 6)])
            for j in range(3, len(parts) - 1, 2):
              lon_i += int(parts[j])
              lat_i += int(parts[j + 1])
              glat, glon = wgs84_to_gcj02(lat_i / 1e6, lon_i / 1e6)
              pts.append([round(glat, 6), round(glon, 6)])
            if not all(0 < la < 60 and 70 < lo < 140 for la, lo in pts):
              continue
            for la, lo in pts:
              if la < min_lat: min_lat = la
              if la > max_lat: max_lat = la
              if lo < min_lon: min_lon = lo
              if lo > max_lon: max_lon = lo
            total_pts += len(pts)
            roads.append({"id": road_id, "pts": pts})
          except (ValueError, OverflowError, ArithmeticError):
            continue
    except OSError:
      pass

  anchor = None
  try:
    if os.path.isfile(HD_ANCHOR_PATH):
      with open(HD_ANCHOR_PATH, encoding="utf-8") as f:
        anchor = json.load(f)
  except Exception:
    anchor = None

  bbox = [round(min_lat, 6), round(min_lon, 6), round(max_lat, 6), round(max_lon, 6)] if roads else None
  return {
    "ok": True,
    "source": tsv_path or "",
    "roadCount": len(roads),
    "pointCount": total_pts,
    "bbox": bbox,
    "anchor": anchor,
    "roads": roads,
  }

