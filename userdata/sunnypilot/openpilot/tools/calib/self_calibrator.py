#!/usr/bin/env python3
"""
Self-consistency calibration for camera intrinsics.
Three methods fused:
  1. Radar-Vision lead distance comparison
  2. Lane width measurement (speed-classified road type)
  3. IMU-Model curvature consistency

Usage:
  # Analyze one route
  python self_calibrator.py --route 0000003b--b85bf4ef47--2

  # Analyze multiple routes
  python self_calibrator.py --routes 0000003b--b85bf4ef47--2,0000003c--b85bf4ef47--0

  # Scan all routes in realdata/
  python self_calibrator.py --scan

  # Live collection mode (toggle ON during driving, SIGTERM to compute)
  python self_calibrator.py --live --output result.json
"""

import numpy as np
import os
import sys
import json
import signal
import time
from collections import defaultdict
from typing import Dict, List, Tuple

_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from openpilot.tools.lib.logreader import LogReader
from openpilot.common.transformations.orientation import rot_from_euler


CAMERA_RADAR_OFFSET = 1.5  # m; camera (windshield) behind radar (bumper)
FL_CURRENT = 2520  # default FCAM fl; overridden in main() for --ecam
HIGHWAY_SPEED_MS = 90 / 3.6   # 25 m/s
EXPRESS_SPEED_MS = 60 / 3.6   # 16.7 m/s
STRAIGHT_THRESHOLD = 0.008    # rad/m max |curv| for "straight road" filter
LANE_MARKING_WIDTH = 0.15     # m; standard Chinese lane marking width (inner-edge to center)
BIN_WIDTH = 0.1
MIN_SAMPLES_PER_BIN = 5
PEAK_STD_MAX = 8.0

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


class LaneWidthCalibrator:
    def __init__(self, lane_marking_width: float = LANE_MARKING_WIDTH):
        self.obs = []
        self._marking_w = lane_marking_width  # single-side marking → inner-edge offset

    def add(self, width: float, v_ego: float):
        if v_ego < 15 or not (2.0 < width < 6.0):
            return
        if v_ego >= HIGHWAY_SPEED_MS:
            road = "highway"
            expected = 3.75
        elif v_ego >= EXPRESS_SPEED_MS:
            road = "expressway"
            expected = 3.50
        else:
            return
        self.obs.append((width, expected, road, v_ego))

    @property
    def count(self) -> int:
        return len(self.obs)

    def compute(self) -> Dict:
        if len(self.obs) < 10:
            return {"valid": False, "samples": len(self.obs), "error": "不足10个样本"}

        by_type = defaultdict(list)
        for w, exp, rt, _ in self.obs:
            by_type[rt].append((w, exp))

        results = {}
        all_w, all_exp = [], []
        for rt in ["highway", "expressway"]:
            if rt not in by_type:
                continue
            ws = np.array([x[0] for x in by_type[rt]])
            exp = by_type[rt][0][1]
            # Lane model detects inner edges of lane markings.
            # True lane center-to-center = measured inner-edge gap + marking width.
            all_w.extend(ws + self._marking_w)
            all_exp.extend([exp] * len(ws))
            mw_raw = float(np.mean(ws))
            mw_corrected = mw_raw + self._marking_w
            results[rt] = {
                "n": len(ws), "mean_width_raw": mw_raw, "mean_width": mw_corrected,
                "marking_width": self._marking_w, "expected": exp,
                "ratio": mw_corrected / exp, "std": float(np.std(ws)),
            }

        if not results:
            return {"valid": False, "samples": len(self.obs), "error": "无有效道路类型数据"}

        combined_ratio = np.average(
            [r["ratio"] for r in results.values()],
            weights=[r["n"] for r in results.values()]
        )
        return {
            "valid": True,
            "samples": len(self.obs),
            "by_type": results,
            "combined_ratio": float(combined_ratio),
            "fl_factor": float(1.0 / combined_ratio),
            "fl_suggested": FL_CURRENT / combined_ratio,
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

        return {
            "valid": True,
            "samples": len(self.pairs),
            "bias_mean": float(np.mean(bias)),
            "bias_std": float(np.std(bias)),
            "bias_max_abs": float(np.max(np.abs(bias))),
        }


class SelfCalibrator:
    def __init__(self, ecam: bool = False, fcam_fl: int = 2520):
        self.rv = RadarVisionCalibrator()
        self.lw = LaneWidthCalibrator()
        self.cv = CurvatureCalibrator()
        self._ecam = ecam
        self._fcam_fl = fcam_fl
        self._last_v = 0
        self._last_yaw = 0
        self._last_radar_d = 0
        self._last_vision_x = 0
        self._rpy = np.zeros(3, dtype=np.float64)
        self._rpy_samples = []  # collect rpy per frame for averaging
        self._rpy_stable = False
        self._fcam_f, self._fcam_cx, self._fcam_cy = self._read_intrinsics()

    def _read_intrinsics(self) -> Tuple[float, float, float]:
        """Read current intrinsics (fl, cx, cy) from FcamIntrinsics param."""
        from openpilot.common.transformations.camera import _read_calib_from_params
        try:
            fl, cx, cy = _read_calib_from_params("FcamIntrinsics", 1920, 1080, self._fcam_fl)
            return fl, cx, cy
        except Exception as e:
            print(f"[calib] WARN: _read_intrinsics failed, fallback fl={self._fcam_fl} cx=960 cy=540: {e}", flush=True)
            return float(self._fcam_fl), 960.0, 540.0

    def _compute_eff_f(self, rpy: np.ndarray, f: float, cx: float, cy: float) -> float:
        """Compute effective horizontal focal length from K and extrinsic rotation.
        
        K_eff = K @ V @ R @ V_inv  (extrinsics re-expressed in camera view frame)
        f_eff = K_eff[0, 0]
        
        If calibrationd has compensated (R changed), f_eff differs from K[0,0].
        Returns f_eff as the focal length the system effectively behaves as.
        """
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
                if len(probs) >= 3 and probs[1] > 0.5 and probs[2] > 0.5:
                    try:
                        l1 = md.laneLines[1]; l2 = md.laneLines[2]
                        x1, y1 = np.array(list(l1.x)), np.array(list(l1.y))
                        x2, y2 = np.array(list(l2.x)), np.array(list(l2.y))
                        y1_0 = np.interp(0, x1, y1); y2_0 = np.interp(0, x2, y2)
                        w = y2_0 - y1_0
                        if cf is not None:
                            w = w / cf
                        self.lw.add(w, self._last_v)
                    except:
                        pass
                try:
                    mu = md.action
                    self.cv.add(self._last_yaw, self._last_v, mu.desiredCurvature)
                except:
                    pass
        return total_msgs, frames_model

    def _compute_ratio(self) -> Dict:
        """Gaussian bin radar-vision calibration, auto-detects FCAM vs ECAM.

        Two-pass:
          1. Compute overall ratios to detect ECAM mode (median > 1.5).
          2. If ECAM, filter to ECAM-only pairs (ratio > 1.5) and re-compute.
          3. Apply Gaussian bin method: 0.1m bins → peak → WLS regression.
        """
        pairs = [(p[0], p[1]) for p in self.rv.pairs if 5 < p[0] < 80 and p[1] > 3]
        if len(pairs) < 30:
            return {"valid": False, "error": f"不足30样本 ({len(pairs)})", "samples": len(pairs)}

        d_r = np.array([p[0] for p in pairs])
        d_v = np.array([p[1] for p in pairs])
        ratios = d_v / d_r
        for _ in range(3):
            q1, q3 = np.percentile(ratios, [25, 75])
            iqr = q3 - q1
            mask = (ratios > q1 - 2.5 * iqr) & (ratios < q3 + 2.5 * iqr)
            if sum(mask) < 30: break
            ratios = ratios[mask]; d_r = d_r[mask]; d_v = d_v[mask]

        med_all = float(np.median(ratios))
        is_ecam = med_all > 1.5

        if is_ecam:
            ecam_mask = ratios > 1.5
            if int(ecam_mask.sum()) >= 30:
                ratios = ratios[ecam_mask]; d_r = d_r[ecam_mask]; d_v = d_v[ecam_mask]
                for _ in range(2):
                    q1, q3 = np.percentile(ratios, [25, 75])
                    iqr = q3 - q1
                    m = (ratios > q1 - 2.5 * iqr) & (ratios < q3 + 2.5 * iqr)
                    if sum(m) < 30: break
                    ratios = ratios[m]; d_r = d_r[m]; d_v = d_v[m]

        med_ratio = float(np.median(ratios))
        mean_ratio = float(np.mean(ratios))
        std_ratio = float(np.std(ratios))

        use_pairs = list(zip(d_r, d_v))
        gb = gaussian_bin_calib(use_pairs, self._fcam_fl)

        if not gb["valid"]:
            fl_actual = self._fcam_fl / med_ratio if med_ratio > 0 else self._fcam_fl
            return {
                "valid": True, "samples": len(ratios),
                "samples_total": len(self.rv.pairs),
                "ratio_mean": mean_ratio, "ratio_median": med_ratio, "ratio_std": std_ratio,
                "fcam_fl": self._fcam_fl, "fl_actual": int(fl_actual),
                "fl_factor": float(self._fcam_fl / fl_actual) if fl_actual > 0 else 1.0,
                "fl_suggested": int(fl_actual), "is_ecam": is_ecam,
                "slope": None, "intercept": None,
                "error": f"高斯分箱法失败, 使用比率法: {gb.get('error', '')}",
            }

        return {
            "valid": True,
            "samples": len(ratios), "samples_total": len(self.rv.pairs),
            "ratio_mean": mean_ratio, "ratio_median": med_ratio, "ratio_std": std_ratio,
            "fcam_fl": self._fcam_fl,
            "fl_actual": gb["fl_suggested"],
            "fl_factor": gb["fl_factor"],
            "fl_suggested": gb["fl_suggested"],
            "is_ecam": is_ecam,
            "slope": gb["slope"], "intercept": gb["intercept"],
            "se_slope": gb["se_slope"], "se_intercept": gb["se_intercept"],
            "r_squared": gb["r_squared"], "n_bins": gb["n_bins"],
        }

    def _extrinsic_summary(self) -> Dict:
        """Compute summary of extrinsic compensation from collected rpy samples."""
        if len(self._rpy_samples) < 3:
            return {"valid": False, "samples": len(self._rpy_samples)}

        rpys = np.array(self._rpy_samples)
        rpy_mean = np.mean(rpys, axis=0)
        rpy_std = np.std(rpys, axis=0)
        f_effs = [self._compute_eff_f(r, self._fcam_f, self._fcam_cx, self._fcam_cy) for r in rpys]
        f_eff_mean = float(np.mean(f_effs))
        f_eff_std = float(np.std(f_effs))

        return {
            "valid": True,
            "samples": len(self._rpy_samples),
            "rpy_mean": [round(float(v), 5) for v in rpy_mean],
            "rpy_std": [round(float(v), 5) for v in rpy_std],
            "f_eff_mean": round(f_eff_mean, 1),
            "f_eff_std": round(f_eff_std, 1),
            "f_set": round(self._fcam_f, 1),
            "compensation_ratio": round(f_eff_mean / self._fcam_f, 5),
        }

    def compute(self) -> Dict:
        rv_r = self._compute_ratio()
        lw_r = self.lw.compute()
        cv_r = self.cv.compute()
        extr = self._extrinsic_summary()

        result = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "methods": {"radar_vision_ratio": rv_r, "lane_width": lw_r, "curvature": cv_r, "extrinsics": extr},
            "fused": {},
        }

        # Primary: radar-vision gaussian bin
        # Lane width + curvature as cross-validation only
        fl_factor_primary = 1.0
        fl_source = "none"
        if rv_r.get("valid") and rv_r.get("slope") is not None:
            fl_factor_primary = rv_r["fl_factor"]
            fl_source = "radar_vision_gaussian"
            rv_quality = rv_r.get("r_squared", 0)
            conf = "high" if rv_r["samples"] > 1000 and rv_quality > 0.99 else \
                   "medium" if rv_r["samples"] > 200 else "low"
        elif rv_r.get("valid"):
            fl_factor_primary = rv_r["fl_factor"]
            fl_source = "radar_vision_ratio"
            conf = "medium" if rv_r["samples"] > 200 else "low"
        else:
            rv_lin = self.rv.compute()
            if rv_lin.get("valid"):
                fl_factor_primary = rv_lin["fl_factor"]
                fl_source = "radar_vision_linear"
                conf = "medium" if rv_lin["samples"] > 200 else "low"
            else:
                conf = "low"

        total = self.rv.count + self.lw.count + self.cv.count
        if fl_source != "none":
            result["fused"] = {
                "fl_current": self._fcam_fl,
                "fl_suggested": round(self._fcam_fl * fl_factor_primary),
                "fl_factor": round(fl_factor_primary, 4),
                "fl_delta_pct": round((fl_factor_primary - 1) * 100, 1),
                "confidence": conf,
                "primary_source": fl_source,
                "total_observations": total,
            }
        else:
            result["fused"] = {
                "fl_current": self._fcam_fl,
                "fl_suggested": self._fcam_fl,
                "fl_factor": 1.0, "fl_delta_pct": 0.0,
                "confidence": "low", "primary_source": "none",
                "total_observations": total,
            }

        return result

    def report(self, result: Dict = None) -> str:
        if result is None:
            result = self.compute()
        f = result["fused"]

        lines = ["=" * 58,
                 "  自标定报告 | Self-Calibration Report",
                 "=" * 58, "",
                 f"时间: {result['timestamp']}",
                 f"置信度: {f['confidence']}",
                 f"总样本: {f['total_observations']}", ""]

        # Method 1: Gaussian bin method
        rv = result["methods"].get("radar_vision_ratio", result["methods"].get("radar_vision", {}))
        lw = result["methods"]["lane_width"]
        cv = result["methods"]["curvature"]

        lines.append("─" * 58)
        lines.append("  方法1: 雷达-视觉高斯分箱法 (0.1m分箱 → 峰值 → WLS回归)")
        lines.append("─" * 58)
        if rv.get("valid") and rv.get("slope") is not None:
            dtype = "ECAM" if rv.get("is_ecam", rv.get("ratio_median", 0) > 1.5) else "FCAM"
            lines.append(f"  样本: {rv['samples']}/{rv['samples_total']}")
            lines.append(f"  检测到: {dtype}  (比率中位数={rv.get('ratio_median', 1.0):.3f})")
            lines.append(f"  回归: d_v = {rv['slope']:.5f} × d_r  {rv['intercept']:+.5f}")
            lines.append(f"  斜率: {rv['slope']:.5f} ± {rv.get('se_slope', 0):.5f}")
            lines.append(f"  截距: {rv['intercept']:.3f} ± {rv.get('se_intercept', 0):.3f} m  ← 安装偏移")
            lines.append(f"  R² = {rv.get('r_squared', 0):.6f}  分箱数: {rv.get('n_bins', 0)}")
            lines.append(f"  参考FCAM fl: {rv['fcam_fl']}")
            lines.append(f"  → fl校正因子: {rv['fl_factor']:.4f}")
            lines.append(f"  → 推算fl: {rv['fl_suggested']}")
        elif rv.get("valid"):
            dtype = "ECAM" if rv.get("is_ecam", False) else "FCAM"
            lines.append(f"  样本: {rv['samples']}/{rv['samples_total']}  (比率法, 高斯分箱失败)")
            lines.append(f"  检测到: {dtype}")
            lines.append(f"  比率: {rv.get('ratio_median', 0):.3f} (均值 {rv.get('ratio_mean', 0):.3f} ± {rv.get('ratio_std', 0):.3f})")
            lines.append(f"  → fl校正因子: {rv['fl_factor']:.4f}")
            lines.append(f"  → 推算fl: {rv['fl_suggested']}")
        else:
            lines.append(f"  {rv.get('error', '数据不足')} (n={rv.get('samples', 0)})")

        lines.append("")
        lines.append("─" * 58)
        lines.append("  方法2: 车道宽度 (速度分类)")
        lines.append("─" * 58)
        if lw.get("valid"):
            lines.append(f"  总样本: {lw['samples']}")
            marking_w = lw.get("by_type", {}).get(list(lw["by_type"])[0], {}).get("marking_width", 0)
            if marking_w:
                lines.append(f"  (标线宽 {marking_w:.0f}cm: 内缘→中线校正)")
            for rt, d in lw.get("by_type", {}).items():
                label = {"highway": "高速 ≥90km/h→3.75m", "expressway": "快速路60-90→3.50m"}.get(rt, rt)
                lines.append(f"  {label}: {d['mean_width']:.2f}m (内缘 {d['mean_width_raw']:.2f}m) ± {d['std']:.2f} (n={d['n']}, 期望{d['expected']}m)")
            lines.append(f"  → fl校正因子: {lw['fl_factor']:.4f}")
        else:
            lines.append(f"  {lw.get('error', '数据不足')} (n={lw['samples']})")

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
        lines.append("  方法4: 外参补偿分析 (修正方法2原始数据)")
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
            lines.append(f"  方法2修正: 车道宽度 ÷ {cr:.4f} = ×{1/cr:.4f}")
            if abs(cr - 1.0) > 0.005:
                lines.append("  ⚠ 外参补偿显著 (>0.5%), 已修正方法2数据")
            else:
                lines.append("  外参补偿可忽略, 方法2数据不变")
        else:
            lines.append(f"  无外参数据 (n={extr.get('samples', 0)})")

        lines.append("")
        lines.append("═" * 58)
        fl_suggested = f["fl_suggested"]
        if abs(f["fl_delta_pct"]) > 2 and f["confidence"] != "low":
            lines.append(f"  建议: fl {f['fl_current']} → {fl_suggested} ({f['fl_delta_pct']:+.1f}%)")
            lines.append("  警告: 建议确认后再修改 camera.py")
            rv_r = result["methods"].get("radar_vision_ratio", {})
            if rv_r.get("valid") and rv_r.get("slope") is not None:
                lines.append(f"  雷达-视觉高斯分箱: R²={rv_r['r_squared']:.4f} 斜率={rv_r['slope']:.4f} 截距={rv_r['intercept']:.2f}m bins={rv_r['n_bins']}")
            elif rv_r.get("valid"):
                lines.append(f"  雷达-视觉比率法: 样本={rv_r['samples']} 比率={rv_r.get('ratio_median', 'N/A')}")
            lw = result["methods"].get("lane_width", {})
            if lw.get("valid"):
                lines.append(f"  车道宽度方法: 样本={lw['samples']} 校正因子={lw.get('fl_factor', 'N/A')}")
            extr = result["methods"].get("extrinsics", {})
            if extr.get("valid"):
                lines.append(f"  外参补偿: f_eff={extr['f_eff_mean']:.0f} 补偿比={extr['compensation_ratio']:.4f}")
        elif f["confidence"] == "low":
            lines.append("  数据不足, 继续收集...")
            lines.append(f"  fl当前: {f['fl_current']}, 建议: {fl_suggested}")
        else:
            lines.append(f"  结论: 内参在合理范围内 (偏差 {f['fl_delta_pct']:+.1f}%)")
            lines.append(f"  fl = {f['fl_current']} 无需调整")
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


def run_live(output_path: str, ecam: bool = False, fcam_fl: int = 2520):
    """Live collection mode: subscribe to messages, collect data, compute on exit."""
    from openpilot.common.params import Params
    from openpilot.cereal import messaging

    exit_now = False
    def _handler(sig, fr):
        nonlocal exit_now
        exit_now = True
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

    params = Params()
    cal = SelfCalibrator(fcam_fl=fcam_fl)
    sm = messaging.SubMaster(['carState', 'radarState', 'modelV2'])

    print("实时采集已启动，等待数据...", flush=True)
    tick = 0
    start_time = time.time()
    active_key = "WideCalibActive" if ecam else "FcamLiveActive"
    while not exit_now and params.get_bool(active_key):
        sm.update()
        if sm.updated['carState']:
            cal._last_v = sm['carState'].vEgo
            cal._last_yaw = getattr(sm['carState'], 'yawRate', 0)
        if sm.updated['radarState']:
            rs = sm['radarState']
            if rs.leadOne.present:
                cal._last_radar_d = rs.leadOne.dRel
        if sm.updated['modelV2']:
            md = sm['modelV2']
            leads = md.leadsV3
            if leads[0].prob > 0.5:
                cal._last_vision_x = leads[0].x[0]
                cal.rv.add(cal._last_radar_d, cal._last_vision_x, cal._last_v)
            probs = list(md.laneLineProbs)
            if len(probs) >= 3 and probs[1] > 0.5 and probs[2] > 0.5:
                try:
                    l1 = md.laneLines[1]; l2 = md.laneLines[2]
                    x1, y1 = np.array(list(l1.x)), np.array(list(l1.y))
                    x2, y2 = np.array(list(l2.x)), np.array(list(l2.y))
                    y1_0 = np.interp(0, x1, y1); y2_0 = np.interp(0, x2, y2)
                    cal.lw.add(y2_0 - y1_0, cal._last_v)
                except:
                    pass
            try:
                mu = md.action
                cal.cv.add(cal._last_yaw, cal._last_v, mu.desiredCurvature)
            except:
                pass
        tick += 1
        if tick % 50 == 0:
            elapsed = time.time() - start_time
            print(f"收集 rv={cal.rv.count} lw={cal.lw.count} cv={cal.cv.count} 时间={elapsed:.0f}s", flush=True)

    print("计算 进度=0%", flush=True)
    print(f"\n采集结束，共 {cal.rv.count + cal.lw.count + cal.cv.count} 个样本，开始计算...")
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

    # Save to Params for UI to read
    try:
        result_key = "WideCalibResult" if ecam else "FcamCalibResult"
        params.put(result_key, json.dumps(result))
    except:
        pass



def main():
    import argparse
    parser = argparse.ArgumentParser(description="Self-calibration for camera intrinsics")
    parser.add_argument("--route", type=str, help="Route name, e.g. 0000003b--b85bf4ef47--2")
    parser.add_argument("--routes", type=str, help="Comma-separated route names")
    parser.add_argument("--scan", action="store_true", help="Scan all routes in realdata/")
    parser.add_argument("--live", action="store_true", help="Live collection mode (SIGTERM to stop)")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument("--output", type=str, help="Save JSON result to file")
    parser.add_argument("--base-dir", type=str, default=_default_realdata())
    parser.add_argument("--ecam", action="store_true", help="ECAM (wide camera) calibration mode")
    args = parser.parse_args()

    # Read true FCAM focal length from Params (fallback 2520).
    # Resolve per-resolution entries saved by camerad (calibrations["WxH"]),
    # falling back to a top-level "fl" if present.
    fcam_fl = 2520
    try:
        from openpilot.common.transformations.camera import read_intrinsics_fl as _rif
        fcam_fl = int(_rif("FcamIntrinsics", fcam_fl,
                           int(os.getenv("ROAD_CAM_WIDTH", "1920")),
                           int(os.getenv("ROAD_CAM_HEIGHT", "1080"))))
    except Exception:
        pass
    FL_CURRENT = fcam_fl

    # For ECAM mode, we override FL_CURRENT but keep fcam_fl for ratio calc
    if args.ecam:
        FL_CURRENT = 605
        try:
            from openpilot.common.transformations.camera import read_intrinsics_fl as _rif
            FL_CURRENT = int(_rif("EcamIntrinsics", FL_CURRENT,
                                  int(os.getenv("WIDE_CAM_WIDTH", "1920")),
                                  int(os.getenv("WIDE_CAM_HEIGHT", "1080"))))
        except Exception:
            pass

    if args.live:
        run_live(args.output, ecam=args.ecam, fcam_fl=fcam_fl)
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

    cal = SelfCalibrator(fcam_fl=fcam_fl)
    total_msgs = 0
    total_frames = 0
    print(f"分析 {len(paths)} 个日志段...")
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
