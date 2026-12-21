#!/usr/bin/env python3
"""
Radar-vision calibration — Gaussian bin peak method + Lane Width + Curvature.

Method:
  1. Bin radar distances (0.1m bins), for each bin fit Gaussian → peak = visual distance
  2. WLS regression: d_v_peak = slope × d_r + intercept
     - intercept → radar/camera mounting offset (systematic error)
     - slope → focal length scale (intrinsic calibration)
  3. fl_suggested = FCAM_FL / slope

Usage:
  python plot_calib.py --dir /home/dengjian/.commaspold/media/0/realdata
  python plot_calib.py --dir /home/dengjian/.commaspold/media/0/realdata --output calib.png
"""

import argparse
import os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from collections import defaultdict
from openpilot.tools.lib.logreader import LogReader

FL_CURRENT = 2690
try:
  from openpilot.common.transformations.camera import read_intrinsics_fl
  _fl = read_intrinsics_fl("FcamIntrinsics", FL_CURRENT,
                           int(os.getenv("ROAD_CAM_WIDTH", "1920")),
                           int(os.getenv("ROAD_CAM_HEIGHT", "1080")))
  FL_CURRENT = int(float(_fl))
except Exception:
  pass

FCAM_FL = FL_CURRENT
STD_CLIP = 2.5
D_MIN, D_MAX = 5, 80
BIN_WIDTH = 0.1
MIN_SAMPLES_PER_BIN = 5
LANE_MARKING_WIDTH = 0.15
HIGHWAY_V = 90 / 3.6
EXPRESS_V = 60 / 3.6
STRAIGHT_THRESH = 0.008
PEAK_STD_MAX = 8.0


def find_rlogs(base_dir):
    rlogs = []
    for entry in sorted(os.listdir(base_dir)):
        full = os.path.join(base_dir, entry)
        rlog = os.path.join(full, "rlog.zst")
        if os.path.isfile(rlog):
            rlogs.append(rlog)
    return rlogs


def collect_all(paths):
    rv_pairs = []
    lw_obs = []
    cv_pairs = []
    seg_counts = []

    for i, path in enumerate(paths):
        seg_name = os.path.basename(os.path.dirname(path))
        try:
            lr = LogReader(path)
            n_rv, n_lw, n_cv = 0, 0, 0
            radar_d, v_ego, yaw_rate = None, 0, 0
            for m in lr:
                w = m.which()
                if w == 'carState':
                    v_ego = m.carState.vEgo
                    yaw_rate = getattr(m.carState, 'yawRate', 0)
                elif w == 'radarState':
                    rs = m.radarState
                    radar_d = rs.leadOne.dRel if rs.leadOne.present else None
                elif w == 'modelV2':
                    md = m.modelV2
                    leads = md.leadsV3

                    # 1. Radar-Vision
                    if radar_d and leads[0].prob > 0.5:
                        vd = leads[0].x[0]
                        if D_MIN < radar_d < D_MAX and vd > 3:
                            rv_pairs.append((radar_d, vd))
                            n_rv += 1

                    # 2. Lane width
                    probs = list(md.laneLineProbs)
                    if len(probs) >= 3 and probs[1] > 0.5 and probs[2] > 0.5:
                        try:
                            l1, l2 = md.laneLines[1], md.laneLines[2]
                            x1, y1 = np.array(list(l1.x)), np.array(list(l1.y))
                            x2, y2 = np.array(list(l2.x)), np.array(list(l2.y))
                            w_left = np.interp(0, x1, y1)
                            w_right = np.interp(0, x2, y2)
                            lw_obs.append((w_right - w_left, v_ego))
                            n_lw += 1
                        except Exception:
                            pass

                    # 3. Curvature
                    try:
                        mu = md.action
                        cv_pairs.append((yaw_rate, v_ego, mu.desiredCurvature))
                        n_cv += 1
                    except Exception:
                        pass

            any_data = n_rv + n_lw + n_cv
            if any_data > 0:
                seg_counts.append(any_data)
                print(f"  [{i+1}/{len(paths)}] {seg_name}: rv={n_rv} lw={n_lw} cv={n_cv}")
        except Exception as e:
            print(f"  [{i+1}/{len(paths)}] {seg_name}: SKIP ({e})")

    return rv_pairs, lw_obs, cv_pairs, seg_counts


def gaussian_pdf(x, mu, sigma):
    return np.exp(-0.5 * ((x - mu) / sigma)**2) / (sigma * np.sqrt(2 * np.pi))


def compute_rv(rv_pairs):
    if len(rv_pairs) < 30:
        return None

    d_r_all = np.array([p[0] for p in rv_pairs])
    d_v_all = np.array([p[1] for p in rv_pairs])

    bin_edges = np.arange(D_MIN, D_MAX + BIN_WIDTH, BIN_WIDTH)
    bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2

    bin_results = []
    for lo, hi, center in zip(bin_edges[:-1], bin_edges[1:], bin_centers):
        mask = (d_r_all >= lo) & (d_r_all < hi)
        n_raw = int(mask.sum())
        if n_raw < MIN_SAMPLES_PER_BIN:
            continue

        d_v_bin = d_v_all[mask].copy()
        for _ in range(3):
            q1, q3 = np.percentile(d_v_bin, [25, 75])
            iqr = q3 - q1
            m = (d_v_bin > q1 - STD_CLIP * iqr) & (d_v_bin < q3 + STD_CLIP * iqr)
            if m.sum() < MIN_SAMPLES_PER_BIN:
                break
            d_v_bin = d_v_bin[m]

        n = len(d_v_bin)
        mu = float(np.mean(d_v_bin))
        sigma = float(np.std(d_v_bin))

        if sigma > PEAK_STD_MAX or mu < 0:
            continue

        bin_results.append({
            "bin_center": center,
            "bin_lo": lo,
            "bin_hi": hi,
            "n_raw": n_raw,
            "n": n,
            "peak": mu,
            "std": sigma,
            "d_v_raw": d_v_all[mask],
            "d_v_filtered": d_v_bin,
        })

    n_bins = len(bin_results)
    if n_bins < 3:
        return None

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

    fl_sug = int(FCAM_FL / slope) if slope > 0 else FCAM_FL

    rv = {
        "bin_results": bin_results,
        "slope": slope, "intercept": intercept,
        "se_slope": se_slope, "se_intercept": se_intercept,
        "r_squared": r_squared, "s2": s2,
        "fl_suggested": fl_sug,
        "samples_total": len(rv_pairs),
        "n_bins": n_bins,
        "d_r_all": d_r_all, "d_v_all": d_v_all,
    }
    return rv


# ── Lane Width ──

def compute_lw(lw_obs):
    if len(lw_obs) < 10:
        return None
    by_type = defaultdict(list)
    for w, v in lw_obs:
        if v < 15 or not (2 < w < 6):
            continue
        if v >= HIGHWAY_V:
            by_type["highway"].append((w, 3.75))
        elif v >= EXPRESS_V:
            by_type["expressway"].append((w, 3.50))
    if not by_type:
        return None
    results = {}
    for rt, exp_w in [("highway", 3.75), ("expressway", 3.50)]:
        if rt not in by_type:
            continue
        ws = np.array([x[0] for x in by_type[rt]])
        w_corr = ws + LANE_MARKING_WIDTH
        r = float(np.mean(w_corr)) / exp_w
        results[rt] = {
            "n": len(ws), "mean_raw": float(np.mean(ws)),
            "mean_corr": float(np.mean(w_corr)), "expected": exp_w,
            "ratio": r, "std": float(np.std(ws)),
        }
    combined_r = float(
        np.average([v["ratio"] for v in results.values()],
                   weights=[v["n"] for v in results.values()])
    ) if results else 1.0
    return {
        "results": results, "combined_ratio": combined_r,
        "fl_factor": 1.0 / combined_r,
        "fl_suggested": int(FCAM_FL / combined_r),
        "samples": len(lw_obs),
    }


# ── Curvature ──

def compute_cv(cv_pairs):
    if len(cv_pairs) < 30:
        return None
    c_imu = np.array([p[0] / p[1] for p in cv_pairs if p[1] > 5])
    c_mod = np.array([-p[2] for p in cv_pairs if p[1] > 5])  # negate: align sign with IMU
    if len(c_imu) < 30:
        return None
    bias = c_mod - c_imu
    return {
        "bias": bias, "c_imu": c_imu, "c_mod": c_mod,
        "samples": len(bias),
        "bias_mean": float(np.mean(bias)),
        "bias_std": float(np.std(bias)),
    }


# ── Plot ──

def _plot(rv, lw, cv, seg_info, output):
    fig = plt.figure(figsize=(20, 14), facecolor='#1a1a1a')
    gs = fig.add_gridspec(3, 3, hspace=0.32, wspace=0.28,
                           height_ratios=[1.4, 1.0, 0.7])

    # ──── Row 0: Gaussian bin RV (3 subplots) ────
    ax_2d = fig.add_subplot(gs[0, 0])
    ax_gf = fig.add_subplot(gs[0, 1])
    ax_reg = fig.add_subplot(gs[0, 2])

    if rv:
        bins = rv["bin_results"]
        d_r, d_v = rv["d_r_all"], rv["d_v_all"]
        slope = rv["slope"]
        intercept = rv["intercept"]
        r2 = rv["r_squared"]
        fl_sug = rv["fl_suggested"]
        fl_delta = (fl_sug / FCAM_FL - 1) * 100

        x_bins = np.array([b["bin_center"] for b in bins])
        y_peak = np.array([b["peak"] for b in bins])
        y_pred = slope * x_bins + intercept

        # ── (0,0) 2D histogram with bin peaks ──
        ax_2d.set_facecolor('#2a2a2a')
        h = ax_2d.hist2d(d_r, d_v, bins=200, cmap='plasma',
                          range=[[0, 100], [0, 100]], cmin=1)
        fig.colorbar(h[3], ax=ax_2d, label='Obs', pad=0.01)

        xl = np.linspace(5, 100, 200)
        ax_2d.plot(xl, xl, ':', '#555', lw=1, label='ideal (y=x)')
        ax_2d.plot(xl, slope * xl + intercept, '--', color='lime', lw=1.5,
                   label=f'reg: y={slope:.3f}x+{intercept:.2f}')
        ax_2d.scatter(x_bins, y_peak, s=30, c='cyan', edgecolors='w',
                       linewidths=0.5, zorder=5, label='bin peaks')
        ax_2d.plot(x_bins, y_peak, '-', color='cyan', lw=1, alpha=0.5, zorder=4)

        ax_2d.set_xlim(0, 100)
        ax_2d.set_ylim(0, 100)
        ax_2d.set_xlabel('Radar distance (m)', color='white')
        ax_2d.set_ylabel('Vision distance (m)', color='white')
        ax_2d.set_title('Gaussian Bin Peaks on 2D Hist', color='white', fontsize=11)
        ax_2d.legend(loc='upper left', facecolor='#333', edgecolor='#555',
                     labelcolor='white', fontsize=7)
        ax_2d.grid(True, alpha=0.15)
        ax_2d.tick_params(colors='white')

        nfo = (f"total samples: {rv['samples_total']:,}\n"
               f"bins: {rv['n_bins']}\n"
               f"fl: {FCAM_FL}\u2192{fl_sug} ({fl_delta:+.1f}%)")
        ax_2d.text(0.97, 0.05, nfo, transform=ax_2d.transAxes,
                   fontsize=8, va='bottom', ha='right', color='white',
                   bbox=dict(boxstyle='round', facecolor='#333', edgecolor='#555', alpha=0.85))

        # ── (0,1) Gaussian fit examples ──
        ax_gf.set_facecolor('#2a2a2a')
        n_bins = len(bins)
        if n_bins >= 3:
            idxs = [0, n_bins // 2, n_bins - 1]
        elif n_bins == 2:
            idxs = [0, 1]
        else:
            idxs = [0]

        colors_gf = ['#e74c3c', '#2ecc71', '#3498db']
        for idx, ci in zip(idxs, colors_gf[:len(idxs)]):
            b = bins[idx]
            vals = b["d_v_filtered"]
            mu = b["peak"]
            sigma = b["std"]
            ct = b["bin_center"]

            ax_gf.hist(vals, bins=min(40, len(vals) // 2), density=True,
                       alpha=0.35, color=ci, edgecolor='none')
            x_g = np.linspace(mu - 4 * sigma, mu + 4 * sigma, 200)
            y_g = gaussian_pdf(x_g, mu, sigma)
            ax_gf.plot(x_g, y_g, '-', color=ci, lw=2,
                       label=f'{ct:.0f}m  μ={mu:.2f} σ={sigma:.2f} n={b["n"]}')
            ax_gf.axvline(mu, color=ci, lw=1, ls='--', alpha=0.6)

        ax_gf.set_xlabel('Vision distance (m)', color='white')
        ax_gf.set_ylabel('Density', color='white')
        ax_gf.set_title('Gaussian Fit per Distance Bin', color='white', fontsize=11)
        ax_gf.legend(loc='upper right', facecolor='#333', edgecolor='#555',
                     labelcolor='white', fontsize=7)
        ax_gf.tick_params(colors='white')
        ax_gf.grid(True, alpha=0.15)
        ax_gf.text(0.97, 0.95, '— hist  — gauss fit\n-- peak', fontsize=7,
                   color='#aaa', ha='right', va='top', transform=ax_gf.transAxes)

        # ── (0,2) WLS regression + residuals inset ──
        ax_reg.set_facecolor('#2a2a2a')

        sizes = np.array([b["n"] for b in bins], dtype=float)
        sizes_scaled = 10 + 60 * (sizes - sizes.min()) / (sizes.max() - sizes.min() + 1e-6)
        ax_reg.scatter(x_bins, y_peak, s=sizes_scaled, c='cyan', alpha=0.8,
                       edgecolors='w', linewidths=0.5, zorder=5)

        x_sorted = np.sort(x_bins)
        y_line = slope * x_sorted + intercept
        ax_reg.plot(x_sorted, y_line, '-', color='lime', lw=2.5, zorder=4)

        margin = 0.5 * (x_bins.max() - x_bins.min())
        x_band = np.linspace(x_bins.min() - margin, x_bins.max() + margin, 100)
        y_band = slope * x_band + intercept
        se_pred = np.sqrt(rv["s2"] * (1.0 / sizes.sum() +
                          (x_band - np.average(x_bins, weights=sizes))**2 /
                          np.sum(sizes * (x_bins - np.average(x_bins, weights=sizes))**2)))
        ax_reg.fill_between(x_band, y_band - 2 * se_pred, y_band + 2 * se_pred,
                            color='lime', alpha=0.12, label='±2σ confidence')

        ax_reg.set_xlabel('Bin center radar distance (m)', color='white')
        ax_reg.set_ylabel('Gaussian peak vision distance (m)', color='white')
        ax_reg.set_title('WLS Regression: Peak vs Radar', color='white', fontsize=11)
        ax_reg.legend(loc='upper left', facecolor='#333', edgecolor='#555',
                      labelcolor='white', fontsize=7)
        ax_reg.tick_params(colors='white')
        ax_reg.grid(True, alpha=0.15)

        t_slope = slope / rv["se_slope"]
        eqn = (f'd_v = {slope:.5f} × d_r  {intercept:+.5f}\n'
               f'slope = {slope:.5f} ± {rv["se_slope"]:.5f}  (t={t_slope:.2f})\n'
               f'intercept = {intercept:.3f} ± {rv["se_intercept"]:.3f} m\n'
               f'R² = {r2:.6f}\n'
               f'n_bins = {rv["n_bins"]}')
        ax_reg.text(0.05, 0.97, eqn, transform=ax_reg.transAxes,
                    fontsize=8, va='top', ha='left', color='white',
                    fontfamily='monospace',
                    bbox=dict(boxstyle='round', facecolor='#333', edgecolor='#555', alpha=0.85))

        pos = ax_reg.get_position()
        ax_res = fig.add_axes([pos.x0 + 0.04, pos.y0 + 0.02, pos.width * 0.92, pos.height * 0.14])
        ax_res.set_facecolor('#2a2a2a')
        res = y_peak - y_pred
        res_colors = np.where(res >= 0, '#2ecc71', '#e74c3c')
        ax_res.scatter(x_bins, res, s=2, c=res_colors, alpha=0.6, edgecolors='none')
        ax_res.axhline(0, color='#888', lw=0.8)
        ax_res.axhline(np.std(res), color='#e74c3c', lw=0.8, ls=':', alpha=0.5)
        ax_res.axhline(-np.std(res), color='#e74c3c', lw=0.8, ls=':', alpha=0.5)
        ax_res.set_xlim(x_bins.min() - 1, x_bins.max() + 1)
        ax_res.set_ylabel('res', color='white', fontsize=7)
        ax_res.tick_params(colors='white', labelsize=6)
        ax_res.set_title(f'residuals σ={np.std(res):.3f}m', color='white', fontsize=7)
        ax_res.grid(True, alpha=0.1, axis='x')

        cax = fig.add_axes([pos.x0 + pos.width + 0.005, pos.y0 + 0.3, 0.006, pos.height * 0.4])
        cax.set_facecolor('#1a1a1a')
        norm = plt.Normalize(vmin=sizes.min(), vmax=sizes.max())
        sm = plt.cm.ScalarMappable(norm=norm, cmap='plasma')
        sm.set_array([])
        fig.colorbar(sm, cax=cax, label='bin n')
        cax.tick_params(colors='white', labelsize=6)

        for ax in [ax_2d, ax_gf, ax_reg]:
            ax.text(0.98, 0.98, '★ PRIMARY', transform=ax.transAxes,
                    fontsize=9, color='#f1c40f', ha='right', va='top',
                    bbox=dict(boxstyle='round', facecolor='#333', edgecolor='#f1c40f', alpha=0.8))
    else:
        for ax in [ax_2d, ax_gf, ax_reg]:
            ax.set_facecolor('#2a2a2a')
            ax.text(0.5, 0.5, 'Insufficient data', color='#888', fontsize=14,
                    ha='center', va='center', transform=ax.transAxes)
            ax.tick_params(colors='white')

    # ──── Row 1: Lane Width + Curvature ────
    ax_lw = fig.add_subplot(gs[1, 0])
    ax_cv_s = fig.add_subplot(gs[1, 1])
    ax_cv_h = fig.add_subplot(gs[1, 2])

    ax_lw.set_facecolor('#2a2a2a')
    if lw:
        res = lw["results"]
        types = list(res.keys())
        x = np.arange(len(types))
        w = 0.28
        for i, rt in enumerate(types):
            d = res[rt]
            ax_lw.bar(i - w / 2, d["mean_raw"], w, label=f'{rt} raw' if i == 0 else '',
                      color='#e67e22', alpha=0.7)
            ax_lw.bar(i + w / 2, d["mean_corr"], w, label=f'{rt} corrected' if i == 0 else '',
                      color='#f1c40f', alpha=0.7)
            ax_lw.axhline(d["expected"], color='cyan', lw=1.5, ls=':',
                          xmin=(i + 0.2) / len(types),
                          xmax=(i + 0.8) / len(types))
        ax_lw.set_xticks(x)
        labels = []
        for rt in types:
            d = res[rt]
            labels.append(f'{rt}\n(d={d["std"]:.2f}, n={d["n"]})')
        ax_lw.set_xticklabels(labels, color='white', fontsize=8)
        ax_lw.set_ylabel('Width (m)', color='white')
        ax_lw.set_title(f'Lane Width  (factor={lw["fl_factor"]:.4f})',
                        color='white', fontsize=11)
        ax_lw.legend(loc='upper right', facecolor='#333', edgecolor='#555',
                     labelcolor='white', fontsize=7)
        ax_lw.tick_params(colors='white')
        ax_lw.grid(True, alpha=0.15, axis='y')
        stats_lw = (f'samples={lw["samples"]:,}\n'
                    f'combined ratio={lw["combined_ratio"]:.4f}\n'
                    f'fl→{lw["fl_suggested"]}')
        ax_lw.text(0.97, 0.05, stats_lw, transform=ax_lw.transAxes,
                   fontsize=8, va='bottom', ha='right', color='white',
                   bbox=dict(boxstyle='round', facecolor='#333', edgecolor='#555', alpha=0.85))
    else:
        ax_lw.text(0.5, 0.5, 'Insufficient data', color='#888', fontsize=14,
                   ha='center', va='center', transform=ax_lw.transAxes)
        ax_lw.tick_params(colors='white')

    # Curvature scatter
    ax_cv_s.set_facecolor('#2a2a2a')

    if cv:
        c_imu, c_mod = cv["c_imu"], cv["c_mod"]
        ax_cv_s.scatter(c_imu, c_mod, s=1, color=plt.cm.plasma(0.3), alpha=0.3)
        lim = max(abs(c_imu).max(), abs(c_mod).max()) * 1.1
        ax_cv_s.plot([-lim, lim], [-lim, lim], ':', '#555', lw=1)
        ax_cv_s.set_xlim(-lim, lim); ax_cv_s.set_ylim(-lim, lim)
        ax_cv_s.set_xlabel('IMU curvature (rad/m)', color='white')
        ax_cv_s.set_ylabel('Model curvature (rad/m)', color='white')
        ax_cv_s.set_title('Curvature: IMU vs Model', color='white', fontsize=11)
        ax_cv_s.tick_params(colors='white')
        ax_cv_s.grid(True, alpha=0.15)
        ax_cv_s.set_aspect('equal')
    else:
        ax_cv_s.text(0.5, 0.5, 'Insufficient data', color='#888', fontsize=14,
                     ha='center', va='center', transform=ax_cv_s.transAxes)
        ax_cv_s.tick_params(colors='white')

    # Curvature bias histogram
    ax_cv_h.set_facecolor('#2a2a2a')
    if cv:
        bias = cv["bias"]
        ax_cv_h.hist(bias, bins=80, color=plt.cm.plasma(0.5), alpha=0.8, edgecolor='none')
        ax_cv_h.axvline(0, color='#555', lw=1, ls=':', label='0')
        ax_cv_h.axvline(np.mean(bias), color='cyan', lw=2,
                        label=f'\u03bc={np.mean(bias):.5f}')
        ax_cv_h.set_xlabel('Bias (model - IMU) rad/m', color='white')
        ax_cv_h.set_ylabel('Count', color='white')
        ax_cv_h.set_title(f'Curvature bias  (\u03c3={np.std(bias):.5f})',
                          color='white', fontsize=11)
        ax_cv_h.legend(loc='upper right', facecolor='#333', edgecolor='#555',
                       labelcolor='white', fontsize=8)
        ax_cv_h.tick_params(colors='white')
        ax_cv_h.grid(True, alpha=0.15)
        stats_cv = f'n={cv["samples"]:,}'
        ax_cv_h.text(0.97, 0.05, stats_cv, transform=ax_cv_h.transAxes,
                     fontsize=9, va='bottom', ha='right', color='white',
                     bbox=dict(boxstyle='round', facecolor='#333', alpha=0.85))
    else:
        ax_cv_h.text(0.5, 0.5, 'Insufficient data', color='#888', fontsize=14,
                     ha='center', va='center', transform=ax_cv_h.transAxes)
        ax_cv_h.tick_params(colors='white')
    for ax in [ax_lw, ax_cv_s, ax_cv_h]:
        ax.text(0.98, 0.98, 'verify', transform=ax.transAxes,
                fontsize=8, color='#888', ha='right', va='top', alpha=0.7)

    # ──── Row 2: Summary ────
    ax_sum = fig.add_subplot(gs[2, :])
    ax_sum.set_facecolor('#2a2a2a')
    ax_sum.axis('off')

    lines = ["★ PRIMARY RESULT ★", "",
             f"FL current: {FCAM_FL}"]
    if rv:
        lines.append("  ► Radar-Vision (Gaussian)")
        lines.append(f"    fl: {FCAM_FL} → {fl_sug} ({fl_delta:+.1f}%)")
        lines.append(f"    offset (mount) = {intercept:.3f}m  slope = {slope:.5f}")
        lines.append(f"    R² = {r2:.6f}   bins = {rv['n_bins']}   n = {rv['samples_total']:,}")
    lines.append("")
    lines.append("  ── Verification ──")
    if lw:
        lw_delta = (lw["fl_suggested"] / FCAM_FL - 1) * 100
        lines.append(f"  Lane Width:    fl {FCAM_FL}→{lw['fl_suggested']} ({lw_delta:+.1f}%)")
    else:
        lines.append("  Lane Width:    (insufficient data)")
    if cv:
        lines.append(f"  Curvature:     bias μ={cv['bias_mean']:.5f} σ={cv['bias_std']:.5f}")
    else:
        lines.append("  Curvature:     (insufficient data)")
    ax_sum.text(0.03, 0.95, "\n".join(lines), transform=ax_sum.transAxes,
                fontsize=11, color='white', va='top', ha='left',
                fontfamily='monospace')

    # Title
    fig.suptitle(f'Calibration Result (Primary: Radar-Vision Gaussian)  {seg_info}',
                 color='white', fontsize=14, y=0.98)
    fig.savefig(output, dpi=150, bbox_inches='tight')
    print(f"\nPlot saved to {output}")

    # Console
    print(f"\n{'='*55}")
    print("  ★ PRIMARY RESULT: Radar-Vision Gaussian Bin ★")
    if rv:
        print(f"    n_total={rv['samples_total']:,}  bins={rv['n_bins']}")
        print(f"    d_v_peak = {slope:.5f} * d_r  {intercept:+.5f}")
        print(f"    slope = {slope:.5f} ± {rv['se_slope']:.5f}")
        print(f"    intercept = {intercept:.3f} ± {rv['se_intercept']:.3f} m  ← mount offset")
        print(f"    R² = {r2:.6f}")
        print(f"    fl: {FCAM_FL} → {fl_sug} ({fl_delta:+.1f}%)  ← APPLY THIS")
        print(f"    Bin details ({len(bins)} bins, showing edge+sampled):")
        step = max(1, len(bins) // 20)
        for i, b in enumerate(bins):
            if i == 0 or i == len(bins) - 1 or i % step == 0:
                print(f"      [{b['bin_lo']:.1f}-{b['bin_hi']:.1f})m: "
                      f"peak={b['peak']:.3f}m  σ={b['std']:.3f}m  n={b['n']}/{b['n_raw']}")
    else:
        print("    (insufficient data)")
    print("  ── Verification ──")
    print("  Lane Width:")
    if lw:
        lw_delta = (lw['fl_suggested'] / FCAM_FL - 1) * 100
        print(f"    combined ratio={lw['combined_ratio']:.4f}  n={lw['samples']:,}")
        for rt, d in lw["results"].items():
            print(f"      {rt}: {d['mean_corr']:.2f}m vs {d['expected']}m (raw={d['mean_raw']:.2f}m) n={d['n']}")
        print(f"    fl: {FCAM_FL} → {lw['fl_suggested']} ({lw_delta:+.1f}%)")
    else:
        print("    (insufficient data)")
    print("  Curvature:")
    if cv:
        print(f"    bias μ={cv['bias_mean']:.5f} σ={cv['bias_std']:.5f} n={cv['samples']:,}")
    else:
        print("    (insufficient data)")
    print(f"{'='*55}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", help="Directory with segment subdirs (rlog.zst)")
    parser.add_argument("--route", help="Single rlog.zst path")
    parser.add_argument("--output", default="calib_three_methods.png")
    parser.add_argument("--max", type=int, help="Max segments to process")
    args = parser.parse_args()

    paths = []
    if args.route:
        paths = [args.route]
    elif args.dir:
        paths = find_rlogs(args.dir)
    if not paths:
        parser.print_help()
        return
    if args.max:
        paths = paths[:args.max]
    print(f"Found {len(paths)} rlog files, processing...")

    rv_pairs, lw_obs, cv_pairs, seg_counts = collect_all(paths)
    total_samples = len(rv_pairs) + len(lw_obs) + len(cv_pairs)
    if total_samples < 10:
        print(f"Too few samples: {total_samples}")
        return

    rv = compute_rv(rv_pairs)
    lw = compute_lw(lw_obs)
    cv = compute_cv(cv_pairs)

    seg_info = f"segs={len(seg_counts)}" if seg_counts else ""
    _plot(rv, lw, cv, seg_info, args.output)


if __name__ == "__main__":
    main()
