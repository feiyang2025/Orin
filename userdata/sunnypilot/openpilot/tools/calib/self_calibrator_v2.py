#!/usr/bin/env python3
"""
Self-consistency calibration for camera intrinsics — v2 (vehicle-position-based).
Replaces LaneWidthCalibrator with VehiclePositionCalibrator.

Core idea:
  On straight roads at speed > 60 km/h, the vehicle SHOULD be centered.
  The model outputs lane line positions at x=0: leftY (negative) and rightY (positive).
  If the focal length is correct:
    - leftY ≈ -rightY  (vehicle centered, leftY + rightY ≈ 0)
    - lane_width = rightY - leftY ≈ expected_width (3.75/3.50m)
  If fl is wrong, the warp matrix distorts the model's perception, causing
  both a lane-width scaling and a center shift.  The asymmetry
  (leftY+rightY ≠ 0) and the width error both encode the fl error.

Methods fused:
  1. Radar-Vision lead distance comparison  (unchanged)
  2. Vehicle position in lane  (replaces lane-width measurement)
  3. IMU-Model curvature consistency  (unchanged)

Usage:
  python self_calibrator_v2.py --route 0000003b--b85bf4ef47--2
  python self_calibrator_v2.py --scan
  python self_calibrator_v2.py --live --output result.json
"""

import numpy as np
import os
import sys
import json
import signal
import time
from typing import Dict, List, Optional, Tuple

_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from openpilot.tools.lib.logreader import LogReader
from openpilot.common.transformations.orientation import rot_from_euler


def _current_fl(param_key, default_fl, width=1920, height=1080):
    try:
        from openpilot.common.transformations.camera import read_intrinsics_fl as _rif
        return int(_rif(param_key, default_fl, width, height))
    except Exception:
        return default_fl



CAMERA_RADAR_OFFSET = 1.5  # m; camera (windshield) behind radar (bumper)
FL_CURRENT = 2520  # default FCAM fl; overridden in main() for --ecam
HIGHWAY_SPEED_MS = 90 / 3.6   # 25 m/s
EXPRESS_SPEED_MS = 60 / 3.6   # 16.7 m/s
STRAIGHT_THRESHOLD = 0.008    # rad/m max |curv| for "straight road" filter
LANE_MARKING_WIDTH = 0.15     # m; standard Chinese lane marking width (inner-edge to center)
BIN_WIDTH = 0.1
MIN_SAMPLES_PER_BIN = 5
PEAK_STD_MAX = 8.0

HISTORY_PATH = os.path.join(os.path.dirname(__file__), "calib_history.json")


def load_history(path=None):
    if path is None:
        path = HISTORY_PATH
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"entries": []}

def save_history(history, path=None):
    if path is None:
        path = HISTORY_PATH
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, "w") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)

VIEW_FROM_DEVICE = np.array([[0., 0., 1.],
                              [1., 0., 0.],
                              [0., 1., 0.]], dtype=np.float64)
DEVICE_FROM_VIEW = VIEW_FROM_DEVICE.T


def gaussian_bin_calib(pairs, fcam_fl, d_min=5, d_max=80, bin_width=BIN_WIDTH, min_samples=MIN_SAMPLES_PER_BIN):
    if len(pairs) < 30:
        return {"valid": False, "samples": len(pairs), "error": f"不足30样本 ({len(pairs)})"}

    d_r_all = np.array([p[0] for p in pairs])
    d_v_all = np.array([p[1] for p in pairs])

    bin_edges = np.arange(d_min, d_max + bin_width, bin_width)
    bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2

    bin_results = []
    for lo, hi, center in zip(bin_edges[:-1], bin_edges[1:], bin_centers):
        mask = (d_r_all >= lo) & (d_r_all < hi)
        n_raw = int(mask.sum())
        if n_raw < min_samples:
            continue

        d_v_bin = d_v_all[mask].copy()
        for _ in range(3):
            q1, q3 = np.percentile(d_v_bin, [25, 75])
            iqr = q3 - q1
            m = (d_v_bin > q1 - 2.5 * iqr) & (d_v_bin < q3 + 2.5 * iqr)
            if m.sum() < min_samples:
                break
            d_v_bin = d_v_bin[m]

        n = len(d_v_bin)
        mu = float(np.mean(d_v_bin))
        sigma = float(np.std(d_v_bin))

        if sigma > PEAK_STD_MAX or mu < 0:
            continue

        bin_results.append({
            "bin_center": center, "bin_lo": lo, "bin_hi": hi,
            "n_raw": n_raw, "n": n, "peak": mu, "std": sigma,
        })

    n_bins = len(bin_results)
    if n_bins < 3:
        return {"valid": False, "samples": len(pairs), "error": f"有效分箱不足 ({n_bins})"}

    x = np.array([b["bin_center"] for b in bin_results])
    y = np.array([b["peak"] for b in bin_results])
    w = np.array([b["n"] for b in bin_results], dtype=float)

    sw = w.sum()
    xw = np.average(x, weights=w)
    yw = np.average(y, weights=w)
    slope = np.sum(w * (x - xw) * (y - yw)) / np.sum(w * (x - xw)**2)
    intercept = yw - slope * xw

    y_pred = slope * x + intercept
    ss_res = np.sum(w * (y - y_pred)**2)
    ss_tot = np.sum(w * (y - yw)**2)
    r_squared = 1 - ss_res / ss_tot if ss_tot > 0 else 0
    s2 = ss_res / (n_bins - 2) if n_bins > 2 else 0
    se_slope = np.sqrt(s2 / np.sum(w * (x - xw)**2))
    se_intercept = np.sqrt(s2 * (1.0 / sw + xw**2 / np.sum(w * (x - xw)**2)))

    fl_factor = 1.0 / slope if slope > 0 else 1.0

    return {
        "valid": True,
        "samples": len(d_r_all), "n_bins": n_bins,
        "slope": float(slope), "intercept": float(intercept),
        "se_slope": float(se_slope), "se_intercept": float(se_intercept),
        "r_squared": float(r_squared),
        "fl_factor": float(fl_factor),
        "fl_suggested": int(fcam_fl * fl_factor),
        "bins": bin_results,
    }


class RadarVisionCalibrator:
    def __init__(self):
        self.pairs = []

    def add(self, d_radar: float, d_vision: float, v_ego: float):
        if d_radar > 3 and d_vision > 3:
            self.pairs.append((float(d_radar), float(d_vision), float(v_ego)))

    @property
    def count(self) -> int:
        return len(self.pairs)

    def compute(self) -> Dict:
        pairs = [(p[0], p[1]) for p in self.pairs if 5 < p[0] < 80 and p[1] > 3]
        result = gaussian_bin_calib(pairs, FL_CURRENT)
        if result["valid"]:
            result["samples_total"] = len(self.pairs)
        else:
            result = {"valid": False, "samples": len(self.pairs), "samples_total": len(self.pairs), "error": result.get("error", "数据不足")}
        return result


class VehiclePositionCalibrator:
    """
    Calibrates focal length using vehicle position symmetry in lane.

    On straight roads at speed > 60 km/h the vehicle should be centered.
    The model outputs leftY, rightY (lane-line lateral positions at x=0
    in device frame).  When fl is correct:
        leftY ≈ -rightY  →  center_offset = (leftY+rightY)/2 ≈ 0
        lane_width = rightY-leftY ≈ expected_width (3.75/3.50 m)
    """

    ALPHA = 1.09

    def __init__(self, fcam_fl: int = 2520, left_reserve_offset: float = 0.0):
        self.obs = []
        self._fcam_fl = fcam_fl
        self._left_reserve_offset = left_reserve_offset

    def add(self, leftY: float, rightY: float, v_ego: float, curvature: float = None):
        if v_ego < 15:
            return
        if curvature is not None and abs(curvature) > STRAIGHT_THRESHOLD:
            return

        if v_ego >= HIGHWAY_SPEED_MS:
            road = "highway"
            expected = 3.75
        elif v_ego >= EXPRESS_SPEED_MS:
            road = "expressway"
            expected = 3.50
        else:
            return

        lane_width = rightY - leftY
        if not (2.0 < lane_width < 6.0):
            return
        if not (0.85 < lane_width / expected < 1.15):
            return

        center_offset = (leftY + rightY) / 2.0
        self.obs.append({
            "width": lane_width, "expected": expected,
            "center_offset": center_offset, "road": road, "v_ego": v_ego,
        })

    @property
    def count(self) -> int:
        return len(self.obs)

    def compute(self) -> Dict:
        if len(self.obs) < 10:
            return {"valid": False, "samples": len(self.obs), "error": "不足10个样本"}

        clean = [o for o in self.obs if 0.85 < o["width"] / o["expected"] < 1.15]
        if len(clean) < 10:
            return {"valid": False, "samples": len(clean), "filtered": len(self.obs),
                    "error": f"车道宽度过滤后样本不足 ({len(clean)}/{len(self.obs)})"}

        by_type = {}
        for rt in ["highway", "expressway"]:
            pts = [o for o in clean if o["road"] == rt]
            if len(pts) < 5:
                continue
            cos = np.array([o["center_offset"] for o in pts], dtype=np.float64)
            for _ in range(3):
                q1, q3 = np.percentile(cos, [25, 75])
                iqr = q3 - q1
                mask = (cos > q1 - 2.5 * iqr) & (cos < q3 + 2.5 * iqr)
                if sum(mask) < 5:
                    break
                cos = cos[mask]
            ws = np.array([o["width"] for o in pts])[:len(cos)]
            exp = pts[0]["expected"]
            by_type[rt] = {
                "n": len(cos),
                "mean_center_offset": float(np.mean(cos)),
                "median_center_offset": float(np.median(cos)),
                "std_center_offset": float(np.std(cos)),
                "mean_width": float(np.mean(ws)),
                "expected": exp,
                "width_ratio": float(np.mean(ws)) / exp,
            }

        if not by_type:
            return {"valid": False, "samples": len(clean), "filtered": len(self.obs),
                    "error": "无有效道路类型数据"}

        total_n = sum(d["n"] for d in by_type.values())
        robust_co = sum(d["median_center_offset"] * d["n"] for d in by_type.values()) / total_n

        adjusted_co = robust_co - self._left_reserve_offset
        fl_factor = self.ALPHA / (self.ALPHA + adjusted_co) if (self.ALPHA + adjusted_co) != 0 else 1.0

        results = {}
        for rt, d in by_type.items():
            results[rt] = {
                "n": d["n"], "mean_center_offset": d["mean_center_offset"],
                "median_center_offset": d["median_center_offset"],
                "std_center_offset": d["std_center_offset"],
                "mean_width": d["mean_width"], "expected": d["expected"],
                "width_ratio": d["mean_width"] / d["expected"],
            }

        return {
            "valid": True, "samples": total_n, "raw_samples": len(self.obs),
            "filtered_samples": len(self.obs) - len(clean),
            "by_type": results, "mean_center_offset_overall": robust_co,
            "left_reserve_offset": self._left_reserve_offset,
            "adjusted_center_offset": float(adjusted_co),
            "directional_only": self._left_reserve_offset == 0.0,
            "fl_factor": fl_factor, "fl_suggested": int(self._fcam_fl * fl_factor),
        }

    @staticmethod
    def _add_history_entry(fcam_fl, median_center_offset, samples, path=None):
        history = load_history(path)
        history.setdefault("entries", []).append({
            "fcam_fl": fcam_fl, "median_center_offset": round(median_center_offset, 6),
            "samples": samples, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        save_history(history, path)

    @staticmethod
    def solve_bias_from_history(path=None):
        history = load_history(path)
        entries = history.get("entries", [])
        unique_fls = set(e["fcam_fl"] for e in entries)
        if len(unique_fls) < 2:
            return None

        fls = np.array([e["fcam_fl"] for e in entries], dtype=np.float64)
        cos = np.array([e["median_center_offset"] for e in entries], dtype=np.float64)
        w = np.array([e["samples"] for e in entries], dtype=np.float64)
        w = w / w.sum()

        if len(entries) == 2:
            co1, co2 = cos; fl1, fl2 = fls
            if abs(co1 - co2) < 1e-8:
                return None
            fl_true = VehiclePositionCalibrator.ALPHA * (fl1 - fl2) / (co1 - co2)
            bias = co1 - VehiclePositionCalibrator.ALPHA * (fl1 - fl_true) / fl_true
            method = "analytic_2_entry"
        else:
            A = np.vstack([fls, np.ones_like(fls)]).T
            W = np.diag(w)
            m, c = np.linalg.lstsq(W @ A, W @ cos, rcond=None)[0]
            fl_true = VehiclePositionCalibrator.ALPHA / m
            bias = c + VehiclePositionCalibrator.ALPHA
            method = "weighted_least_squares"

        return {
            "fl_true": round(float(fl_true), 1),
            "left_reserve_bias": round(float(bias), 6),
            "method": method, "entries_used": len(entries),
        }


class CurvatureCalibrator:
    def __init__(self):
        self.pairs = []

    def add(self, yaw_rate: float, v_ego: float, model_curv: float):
        if v_ego < 5:
            return
        curv_imu = yaw_rate / v_ego
        if abs(curv_imu) < STRAIGHT_THRESHOLD and abs(model_curv) < 0.02:
            self.pairs.append((curv_imu, model_curv, v_ego))

    @property
    def count(self) -> int:
        return len(self.pairs)

    def compute(self) -> Dict:
        if len(self.pairs) < 30:
            return {"valid": False, "samples": len(self.pairs), "error": "不足30个样本"}
        c_imu = np.array([p[0] for p in self.pairs])
        c_model = np.array([p[1] for p in self.pairs])
        bias = c_model - c_imu
        return {"valid": True, "samples": len(self.pairs),
                "bias_mean": float(np.mean(bias)), "bias_std": float(np.std(bias)),
                "bias_max_abs": float(np.max(np.abs(bias))),}


class SelfCalibrator:
    def __init__(self, ecam: bool = False, fcam_fl: int = 2520,
                 left_reserve_offset: float = 0.0, history_path: Optional[str] = None,
                 data_fl: Optional[int] = None):
        data_fl = data_fl if data_fl is not None else fcam_fl
        self.rv = RadarVisionCalibrator()
        self.vp = VehiclePositionCalibrator(fcam_fl=data_fl, left_reserve_offset=left_reserve_offset)
        self.cv = CurvatureCalibrator()
        self._ecam = ecam
        self._fcam_fl = fcam_fl
        self._data_fl = data_fl
        self._history_path = history_path
        self._last_v = 0
        self._last_yaw = 0
        self._last_radar_d = 0
        self._last_vision_x = 0
        self._rpy = np.zeros(3, dtype=np.float64)
        self._rpy_samples = []
        self._rpy_stable = False
        self._fcam_f, self._fcam_cx, self._fcam_cy = self._read_intrinsics()

    def _read_intrinsics(self) -> Tuple[float, float, float]:
        from openpilot.common.transformations.camera import _read_calib_from_params
        try:
            fl, cx, cy = _read_calib_from_params("FcamIntrinsics", 1920, 1080, self._fcam_fl)
            return fl, cx, cy
        except Exception:
            return float(self._fcam_fl), 960.0, 540.0

    def _compute_eff_f(self, rpy: np.ndarray, f: float, cx: float, cy: float) -> float:
        V = VIEW_FROM_DEVICE
        V_inv = DEVICE_FROM_VIEW
        R = rot_from_euler(rpy)
        K = np.array([[f, 0, cx], [0, f, cy], [0, 0, 1]], dtype=np.float64)
        K_eff = K @ V @ R @ V_inv
        return float(K_eff[0, 0])

    def process_log(self, path: str) -> Tuple[int, int]:
        total_msgs = 0
        frames_model = 0
        for m in LogReader(path):
            total_msgs += 1
            w = m.which()
            if w == 'carState':
                self._last_v = m.carState.vEgo
                self._last_yaw = getattr(m.carState, 'yawRate', 0)
            elif w == 'radarState':
                rs = m.radarState
                if rs.leadOne.present:
                    self._last_radar_d = rs.leadOne.dRel
            elif w == 'extrinsicsCalibration':
                try:
                    rpy = list(m.extrinsicsCalibration.rpyCalib)
                    if len(rpy) == 3:
                        self._rpy = np.array(rpy, dtype=np.float64)
                        self._rpy_samples.append(self._rpy.copy())
                except Exception:
                    pass
            elif w == 'modelV2':
                frames_model += 1
                md = m.modelV2
                leads = md.leadsV3
                cf = None
                if len(self._rpy_samples) > 0:
                    f_eff = self._compute_eff_f(self._rpy, self._fcam_f, self._fcam_cx, self._fcam_cy)
                    cf = f_eff / self._fcam_f
                if leads[0].prob > 0.5:
                    d_v = leads[0].x[0]
                    if cf is not None:
                        d_v = d_v * cf
                    self.rv.add(self._last_radar_d, d_v, self._last_v)
                probs = list(md.laneLineProbs)
                try:
                    mu = md.action
                    model_curv = mu.desiredCurvature
                    self.cv.add(self._last_yaw, self._last_v, model_curv)
                except Exception:
                    model_curv = None
                if len(probs) >= 3 and probs[1] > 0.5 and probs[2] > 0.5:
                    try:
                        l1 = md.laneLines[1]; l2 = md.laneLines[2]
                        x1, y1 = np.array(list(l1.x)), np.array(list(l1.y))
                        x2, y2 = np.array(list(l2.x)), np.array(list(l2.y))
                        leftY = float(np.interp(0, x1, y1))
                        rightY = float(np.interp(0, x2, y2))
                        if cf is not None:
                            leftY = leftY / cf
                            rightY = rightY / cf
                        self.vp.add(leftY, rightY, self._last_v, curvature=model_curv)
                    except Exception:
                        pass
        return total_msgs, frames_model

    def _compute_ratio(self) -> Dict:
        pairs = [(p[0], p[1]) for p in self.rv.pairs if 50 <= p[0] < 80 and p[1] > 3]
        if len(pairs) < 30:
            return {"valid": False, "error": f"不足30样本 ({len(pairs)})", "samples": len(pairs)}

        gb = gaussian_bin_calib(pairs, self._data_fl, d_min=50, d_max=80)

        if not gb["valid"]:
            d_r = np.array([p[0] for p in pairs])
            d_v = np.array([p[1] for p in pairs])
            raw = d_v / d_r
            for _ in range(3):
                q1, q3 = np.percentile(raw, [25, 75])
                iqr = q3 - q1
                mask = (raw >= q1 - 2.5 * iqr) & (raw <= q3 + 2.5 * iqr)
                if sum(mask) < 30: break
                raw = raw[mask]; d_r = d_r[mask]
            med_ratio = float(np.median(raw))
            fl_factor = 1.0 / med_ratio if med_ratio > 0 else 1.0
            return {
                "valid": True, "samples": len(raw), "samples_total": len(self.rv.pairs),
                "raw_ratio_median": med_ratio, "raw_ratio_mean": float(np.mean(raw)),
                "raw_ratio_std": float(np.std(raw)), "fcam_fl": self._data_fl,
                "fl_factor": fl_factor, "fl_suggested": int(self._data_fl * fl_factor),
                "error": f"高斯分箱法失败, 使用比率法: {gb.get('error', '')}",
            }

        return {
            "valid": True, "samples": gb["samples"], "samples_total": len(self.rv.pairs),
            "fcam_fl": self._data_fl, "fl_factor": gb["fl_factor"],
            "fl_suggested": gb["fl_suggested"],
            "slope": gb["slope"], "intercept": gb["intercept"],
            "se_slope": gb["se_slope"], "se_intercept": gb["se_intercept"],
            "r_squared": gb["r_squared"], "n_bins": gb["n_bins"],
        }

    def _extrinsic_summary(self) -> Dict:
        if len(self._rpy_samples) < 3:
            return {"valid": False, "samples": len(self._rpy_samples)}
        rpys = np.array(self._rpy_samples)
        rpy_mean = np.mean(rpys, axis=0)
        rpy_std = np.std(rpys, axis=0)
        f_effs = [self._compute_eff_f(r, self._fcam_f, self._fcam_cx, self._fcam_cy) for r in rpys]
        f_eff_mean = float(np.mean(f_effs))
        f_eff_std = float(np.std(f_effs))
        return {
            "valid": True, "samples": len(self._rpy_samples),
            "rpy_mean": [round(float(v), 5) for v in rpy_mean],
            "rpy_std": [round(float(v), 5) for v in rpy_std],
            "f_eff_mean": round(f_eff_mean, 1), "f_eff_std": round(f_eff_std, 1),
            "f_set": round(self._fcam_f, 1),
            "compensation_ratio": round(f_eff_mean / self._fcam_f, 5),
        }

    def compute(self) -> Dict:
        rv_r = self._compute_ratio()
        vp_r = self.vp.compute()
        cv_r = self.cv.compute()
        extr = self._extrinsic_summary()

        result = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "methods": {"radar_vision_ratio": rv_r, "vehicle_position": vp_r, "curvature": cv_r, "extrinsics": extr},
            "fused": {}, "history": {},
        }

        if vp_r.get("valid"):
            VehiclePositionCalibrator._add_history_entry(
                fcam_fl=self._data_fl,
                median_center_offset=vp_r["mean_center_offset_overall"],
                samples=vp_r["samples"], path=self._history_path,
            )

        bias_solution = VehiclePositionCalibrator.solve_bias_from_history(path=self._history_path)
        if bias_solution is not None:
            result["history"]["bias_solution"] = bias_solution
            result["history"]["entries"] = load_history(self._history_path).get("entries", [])

        total = self.rv.count + self.vp.count + self.cv.count

        fl_factor = 1.0
        fl_source = "none"
        conf = "low"

        if rv_r.get("valid") and rv_r.get("slope") is not None:
            fl_factor = rv_r["fl_factor"]
            fl_source = "radar_vision_gaussian"
            rv_quality = rv_r.get("r_squared", 0)
            conf = "high" if rv_r["samples"] > 1000 and rv_quality > 0.99 else \
                   "medium" if rv_r["samples"] > 200 else "low"
        elif rv_r.get("valid"):
            fl_factor = rv_r["fl_factor"]
            fl_source = "radar_vision_ratio"
            conf = "medium" if rv_r["samples"] > 200 else "low"
        elif vp_r.get("valid"):
            fl_factor = vp_r["fl_factor"]
            fl_source = "vehicle_position"
            conf = "medium" if vp_r["samples"] > 200 else "low"

        result["fused"] = {
            "fl_current": self._data_fl, "fl_suggested": round(self._data_fl * fl_factor),
            "fl_factor": round(fl_factor, 4), "fl_delta_pct": round((fl_factor - 1) * 100, 1),
            "confidence": conf, "primary_source": fl_source, "total_observations": total,
            "samples": {"rv": self.rv.count, "vp": self.vp.count, "cv": self.cv.count},
        }
        return result

    def report(self, result: Dict = None) -> str:
        if result is None:
            result = self.compute()
        f = result["fused"]
        lines = ["=" * 58,
                 "  自标定报告 v2 | Self-Calibration Report (Vehicle-Position Method)",
                 "=" * 58, "",
                 f"时间: {result['timestamp']}", f"置信度: {f['confidence']}",
                 f"总样本: {f['total_observations']}", ""]

        rv = result["methods"]["radar_vision_ratio"]
        vp = result["methods"]["vehicle_position"]
        cv = result["methods"]["curvature"]

        lines.append("─" * 58)
        lines.append("  方法1: 雷达-视觉高斯分箱法 (0.1m分箱, 50-80m远距)")
        lines.append("─" * 58)
        if rv.get("valid") and rv.get("slope") is not None:
            lines.append(f"  样本: {rv['samples']}/{rv['samples_total']} (仅远距50-80m)")
            lines.append(f"  回归: d_v = {rv['slope']:.5f} × d_r  {rv['intercept']:+.5f}")
            lines.append(f"  斜率: {rv['slope']:.5f} ± {rv.get('se_slope', 0):.5f}")
            lines.append(f"  截距: {rv['intercept']:.3f} ± {rv.get('se_intercept', 0):.3f} m")
            lines.append(f"  R² = {rv.get('r_squared', 0):.6f}  分箱数: {rv.get('n_bins', 0)}")
            lines.append(f"  FCAM参考fl: {rv['fcam_fl']}")
            lines.append(f"  → fl校正因子: {rv['fl_factor']:.4f}")
            lines.append(f"  → 推算fl: {rv['fl_suggested']}")
        elif rv.get("valid"):
            lines.append(f"  样本: {rv['samples']}/{rv['samples_total']} (比率法, 高斯分箱失败)")
            lines.append(f"  比率: {rv.get('raw_ratio_median', 0):.3f} (均值 {rv.get('raw_ratio_mean', 0):.3f})")
            lines.append(f"  → fl校正因子: {rv['fl_factor']:.4f}")
        else:
            lines.append(f"  {rv.get('error', '数据不足')} (n={rv.get('samples', 0)})")

        lines.append("")
        lines.append("─" * 58)
        lines.append("  方法2: 车辆位置对称性 (左比例/右比例) — 新方法")
        lines.append("─" * 58)
        if vp.get("valid"):
            lines.append(f"  总样本: {vp['samples']} (原始{vp.get('raw_samples', vp['samples'])})")
            for rt, d in vp.get("by_type", {}).items():
                label = {"highway": "高速 ≥90km/h→3.75m", "expressway": "快速路60-90→3.50m"}.get(rt, rt)
                lines.append(f"  {label}:")
                lines.append(f"    车道宽度:   {d['mean_width']:.2f}m (期望{d['expected']}m, 比值{d['width_ratio']:.3f})")
                lines.append(f"    中心偏移:   μ={d['mean_center_offset']:+.4f}m  med={d['median_center_offset']:+.4f}m  σ={d['std_center_offset']:.4f} (n={d['n']})")
            lines.append("  ───────────────────────────────────")
            lines.append(f"  全量中心偏移(中位数): {vp['mean_center_offset_overall']:+.4f}m")
            offset_label = vp.get("left_reserve_offset", 0)
            if offset_label != 0:
                lines.append(f"  左侧预留偏置: {offset_label:+.4f}m")
            lines.append(f"  α = {VehiclePositionCalibrator.ALPHA:.2f}  (经验标定)")
            lines.append(f"  → 校正后中心偏移: {vp.get('adjusted_center_offset', vp['mean_center_offset_overall']):+.4f}m")
            if vp.get("directional_only"):
                lines.append("  ⚠ 左侧预留偏置未知 (left_reserve_offset=0), 此结果仅指示方向")
            lines.append(f"  → fl校正因子: {vp['fl_factor']:.4f}")
            lines.append(f"  → 推算fl: {int(f['fl_current'] * vp['fl_factor'])}")
        else:
            lines.append(f"  {vp.get('error', '数据不足')} (n={vp['samples']})")

        lines.append("")
        lines.append("─" * 58)
        lines.append("  方法3: IMU-模型曲率一致性")
        lines.append("─" * 58)
        if cv.get("valid"):
            lines.append(f"  样本: {cv['samples']}")
            lines.append(f"  偏置 (模型-IMU): {cv['bias_mean']:.6f} ± {cv['bias_std']:.6f} rad/m")
            lines.append(f"  最大偏置: {cv['bias_max_abs']:.6f} rad/m")
        else:
            lines.append(f"  {cv.get('error', '数据不足')} (n={cv['samples']})")

        lines.append("")
        lines.append("─" * 58)
        lines.append("  方法4: 外参补偿分析")
        lines.append("─" * 58)
        extr = result["methods"].get("extrinsics", {})
        if extr.get("valid"):
            rpy = extr["rpy_mean"]
            cr = extr['compensation_ratio']
            lines.append(f"  样本: {extr['samples']}")
            lines.append(f"  rpyCalib 均值: roll={rpy[0]:.5f}  pitch={rpy[1]:.5f}  yaw={rpy[2]:.5f}")
            lines.append(f"  rpyCalib 标准差: {extr['rpy_std']}")
            lines.append(f"  设置焦距 f_set: {extr['f_set']:.0f}")
            lines.append(f"  有效焦距 f_eff: {extr['f_eff_mean']:.1f} ± {extr['f_eff_std']:.1f}")
            lines.append(f"  补偿比 cr = f_eff/f_set: {cr:.5f}")
        else:
            lines.append(f"  无外参数据 (n={extr.get('samples', 0)})")

        hist = result.get("history", {})
        bias_sol = hist.get("bias_solution")
        if bias_sol:
            lines.append("")
            lines.append("─" * 58)
            lines.append("  校准历史: 偏置反推")
            lines.append("─" * 58)
            entries = hist.get("entries", [])
            for e in entries:
                lines.append(f"  fl={e['fcam_fl']}  co={e['median_center_offset']:+.6f}m  n={e['samples']:,}")
            lines.append("  ───────────────────────────────────")
            lines.append(f"  反推真值fl: {bias_sol['fl_true']}  ({bias_sol['method']})")
            lines.append(f"  反推左侧预留偏置: {bias_sol['left_reserve_bias']:+.6f}m")
            lines.append(f"  可用数据点: {bias_sol['entries_used']} 个")

        lines.append("")
        lines.append("═" * 58)
        fl_suggested = f["fl_suggested"]
        adj_needed = abs(f["fl_delta_pct"]) > 2 and f["confidence"] != "low"

        if adj_needed:
            lines.append(f"  建议: fl {f['fl_current']} → {fl_suggested} ({f['fl_delta_pct']:+.1f}%)")
            lines.append("  警告: 建议确认后再修改 camera.py")
            if rv.get("valid") and rv.get("slope") is not None:
                lines.append(f"  雷达-视觉高斯分箱: R²={rv['r_squared']:.4f} 斜率={rv['slope']:.4f} 截距={rv['intercept']:.2f}m bins={rv['n_bins']}")
            elif rv.get("valid"):
                lines.append(f"  雷达-视觉比率法: 样本={rv['samples']} 因子={rv['fl_factor']:.4f}")
            if vp.get("valid"):
                lines.append(f"  车辆位置方法: 样本={vp['samples']} 因子={vp['fl_factor']:.4f}  偏置={vp.get('left_reserve_offset', 0):+.3f}")
                if vp.get("directional_only"):
                    lines.append(f"  ⚠ VP左侧预留偏置未知, 建议值仅指示方向(应{'增加' if vp['fl_factor'] > 1 else '减少'}fl)")
        elif f["confidence"] == "low":
            lines.append("  数据不足, 继续收集...")
            lines.append(f"  fl当前: {f['fl_current']}, 建议: {fl_suggested}")
        else:
            lines.append(f"  结论: 内参在合理范围内 (偏差 {f['fl_delta_pct']:+.1f}%)")
            lines.append(f"  fl = {f['fl_current']} 无需调整")

        if f.get("primary_source") == "weighted":
            lines.append("  (融合: VP×2 + RV×1 加权平均)")

        fcheck = result.get("fusion_check", {})
        if not fcheck.get("rv_vp_agree", True):
            lines.append("  ⚠ 雷达-视觉法与车辆位置法方向冲突! ")
            lines.append(f"    rv因子={fcheck.get('rv_fl_factor', 'N/A'):.4f}  vp因子={fcheck.get('vp_fl_factor', 'N/A'):.4f}")
            lines.append("    以加权融合为准")
        lines.append("=" * 58)
        return "\n".join(lines)


def find_routes(base_dir: str = None) -> List[str]:
    if base_dir is None:
        from openpilot.common.hardware.hw import Paths
        base_dir = Paths.log_root()
    routes = []
    if not os.path.isdir(base_dir):
        print(f"错误: 日志目录不存在: {base_dir}")
        return routes
    for d in os.listdir(base_dir):
        full = os.path.join(base_dir, d)
        if os.path.isdir(full):
            for f in os.listdir(full):
                if f.endswith(".zst") and "rlog" in f:
                    routes.append(os.path.join(full, f))
    return sorted(routes)


def _default_realdata():
    from openpilot.common.hardware.hw import Paths
    return Paths.log_root()


def run_live(output_path: str, ecam: bool = False, fcam_fl: int = 2520,
             left_reserve_offset: float = 0.0, history_path: Optional[str] = None,
             data_fl: Optional[int] = None):
    from openpilot.common.params import Params
    from openpilot.cereal import messaging

    exit_now = False
    def _handler(sig, fr):
        nonlocal exit_now
        exit_now = True
        print("\n收到退出信号，处理中...", flush=True)
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

    params = Params()
    cal = SelfCalibrator(fcam_fl=fcam_fl, left_reserve_offset=left_reserve_offset, history_path=history_path, data_fl=data_fl)
    sm = messaging.SubMaster(['carState', 'modelV2'])

    print("实时采集已启动 (v2 车辆位置法), 等待数据...", flush=True)
    tick = 0
    start_time = time.time()
    active_key = "WideCalibActive" if ecam else "FcamLiveActive"
    while not exit_now and params.get_bool(active_key):
        sm.update()
        if sm.updated['carState']:
            cal._last_v = sm['carState'].vEgo
            cal._last_yaw = getattr(sm['carState'], 'yawRate', 0)
        if sm.updated['modelV2']:
            md = sm['modelV2']
            leads = md.leadsV3
            if leads[0].prob > 0.5:
                cal._last_vision_x = leads[0].x[0]
                cal.rv.add(cal._last_radar_d, cal._last_vision_x, cal._last_v)
            try:
                mu = md.action
                model_curv = mu.desiredCurvature
                cal.cv.add(cal._last_yaw, cal._last_v, model_curv)
            except Exception:
                model_curv = None
            probs = list(md.laneLineProbs)
            if len(probs) >= 3 and probs[1] > 0.5 and probs[2] > 0.5:
                try:
                    l1 = md.laneLines[1]; l2 = md.laneLines[2]
                    x1, y1 = np.array(list(l1.x)), np.array(list(l1.y))
                    x2, y2 = np.array(list(l2.x)), np.array(list(l2.y))
                    leftY = float(np.interp(0, x1, y1))
                    rightY = float(np.interp(0, x2, y2))
                    cal.vp.add(leftY, rightY, cal._last_v, curvature=model_curv)
                except Exception:
                    pass
        tick += 1
        if tick % 50 == 0:
            elapsed = time.time() - start_time
            print(f"收集 rv={cal.rv.count} vp={cal.vp.count} cv={cal.cv.count} 时间={elapsed:.0f}s", flush=True)

    print("计算 进度=0%", flush=True)
    print(f"\n采集结束，共 {cal.rv.count + cal.vp.count + cal.cv.count} 个样本，开始计算...")
    result = cal.compute()
    if output_path:
        os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
        with open(output_path, "w") as f:
            json.dump(result, f, indent=2, ensure_ascii=False, default=str)
        print(f"结果已保存: {output_path}")
    print()
    print(cal.report(result))
    f = result["fused"]
    label = "ECAM" if ecam else "FCAM"
    if f.get("fl_suggested"):
        fl_c = f["fl_current"]
        fl_s = f["fl_suggested"]
        pct = (fl_s / fl_c - 1) * 100
        print(f"结果 {label} fl={fl_c}→{fl_s} ({pct:+.1f}%) 置信={f['confidence']} 样本={f['total_observations']}", flush=True)

    try:
        result_key = "WideCalibResult" if ecam else "FcamCalibResult"
        params.put(result_key, json.dumps(result))
    except Exception:
        pass


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Self-calibration v2 (vehicle-position-based)")
    parser.add_argument("--route", type=str, help="Route name, e.g. 0000003b--b85bf4ef47--2")
    parser.add_argument("--routes", type=str, help="Comma-separated route names")
    parser.add_argument("--scan", action="store_true", help="Scan all routes in realdata/")
    parser.add_argument("--live", action="store_true", help="Live collection mode (SIGTERM to stop)")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument("--output", type=str, help="Save JSON result to file")
    parser.add_argument("--base-dir", type=str, default=_default_realdata())
    parser.add_argument("--ecam", action="store_true", help="ECAM (wide camera) calibration mode")
    parser.add_argument("--history-path", type=str, default=None, help="Path to calibration history JSON")
    parser.add_argument("--left-reserve-offset", type=float, default=0.0,
                        help="Known left-reserve bias (m), set after cross-fl calibration")
    parser.add_argument("--data-fl", type=int, default=None,
                        help="FL value used during data collection (for history); defaults to current camera fl")
    parser.add_argument("--show-history", action="store_true", help="Show accumulated calibration history and exit")
    args = parser.parse_args()

    if args.show_history:
        hist = load_history(args.history_path)
        if not hist.get("entries"):
            print("校准历史为空")
        else:
            print(f"校准历史 ({len(hist['entries'])} 条):")
            for e in hist["entries"]:
                print(f"  fl={e['fcam_fl']}  co={e['median_center_offset']:+.6f}m  n={e['samples']:,}  {e['timestamp']}")
            sol = VehiclePositionCalibrator.solve_bias_from_history(path=args.history_path)
            if sol:
                print(f"  反推真值fl: {sol['fl_true']}")
                print(f"  反推左侧预留偏置: {sol['left_reserve_bias']:+.6f}m")
                print(f"  方法: {sol['method']}  数据点: {sol['entries_used']}")
            else:
                print("  (数据不足, 无法反推偏置: 需要2个及以上不同fl的校准结果)")
        return

    fcam_fl = 2520
    fcam_w = int(os.getenv("ROAD_CAM_WIDTH", "1920"))
    fcam_h = int(os.getenv("ROAD_CAM_HEIGHT", "1080"))
    try:
        fcam_fl = _current_fl("FcamIntrinsics", fcam_fl, fcam_w, fcam_h)
    except Exception:
        pass
    FL_CURRENT = fcam_fl

    if args.ecam:
        FL_CURRENT = 605
        ecam_w = int(os.getenv("WIDE_CAM_WIDTH", "1920"))
        ecam_h = int(os.getenv("WIDE_CAM_HEIGHT", "1080"))
        try:
            FL_CURRENT = _current_fl("EcamIntrinsics", FL_CURRENT, ecam_w, ecam_h)
        except Exception:
            pass

    if args.live:
        run_live(args.output, ecam=args.ecam, fcam_fl=fcam_fl,
                 left_reserve_offset=args.left_reserve_offset, history_path=args.history_path,
                 data_fl=args.data_fl)
        return

    if args.json and args.route and args.route.endswith(".json"):
        with open(args.route) as f:
            result = json.load(f)
            print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return

    paths = []
    if args.route:
        for candidate in [args.route, os.path.join(args.base_dir, args.route)]:
            if os.path.isdir(candidate):
                for f in sorted(os.listdir(candidate)):
                    if "rlog" in f and f.endswith(".zst"):
                        paths.append(os.path.join(candidate, f))
                break
            elif os.path.isfile(candidate) and candidate.endswith(".zst"):
                paths.append(candidate)
                break
        else:
            prefix = args.route + "--"
            for entry in sorted(os.listdir(args.base_dir)):
                if entry.startswith(prefix):
                    p = os.path.join(args.base_dir, entry, "rlog.zst")
                    if os.path.isfile(p):
                        paths.append(p)
    elif args.routes:
        for r in args.routes.split(","):
            prefix = r + "--"
            for entry in sorted(os.listdir(args.base_dir)):
                if entry.startswith(prefix):
                    p = os.path.join(args.base_dir, entry, "rlog.zst")
                    if os.path.isfile(p):
                        paths.append(p)
    elif args.scan:
        paths = find_routes(args.base_dir)

    if not paths:
        print("未找到日志文件")
        return

    cal = SelfCalibrator(fcam_fl=fcam_fl, left_reserve_offset=args.left_reserve_offset,
                         history_path=args.history_path, data_fl=args.data_fl)
    total_msgs = 0
    total_frames = 0
    print(f"分析 {len(paths)} 个日志段 (v2 车辆位置法)...")
    for i, p in enumerate(paths):
        short = os.path.basename(os.path.dirname(p))
        print(f"  [{i+1}/{len(paths)}] {short}...", end=" ", flush=True)
        msgs, frames = cal.process_log(p)
        total_msgs += msgs
        total_frames += frames
        print(f"{msgs}条消息, {frames}帧模型")

    result = cal.compute()
    if args.output:
        with open(args.output, "w") as f:
            json.dump(result, f, indent=2, ensure_ascii=False, default=str)
        print(f"结果已保存: {args.output}")
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    else:
        print()
        print(cal.report(result))


if __name__ == "__main__":
    main()
