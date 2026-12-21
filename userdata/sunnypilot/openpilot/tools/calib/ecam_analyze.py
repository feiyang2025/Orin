#!/usr/bin/env python3
"""
Analyze per-frame radar-vision ratio to separate FCAM/ECAM frames
and estimate ECAM focal length.

For each frame with a valid lead:
  ratio = d_vision / d_radar
  
  With correct extrinsics:  ratio ≈ fl_fcam / fl_cam
    FCAM: ratio ≈ 1
    ECAM: ratio ≈ fl_fcam / fl_ecam ≈ 2656/605 ≈ 4.4

  With wrong extrinsics: ratio deviates due to pitch/height errors.
  We cluster frames by ratio and pick the ECAM cluster.
"""

import numpy as np
import os
import json
import argparse
import sys
from openpilot.tools.lib.logreader import LogReader


def gaussian_bin_calib(pairs, ref_fl, d_min=5, d_max=100, bin_width=0.1, min_samples=5):
    if len(pairs) < 10:
        return {"valid": False, "samples": len(pairs), "error": f"不足10样本 ({len(pairs)})"}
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
        if sigma > 8.0 or mu < 0:
            continue
        bin_results.append({"bin_center": center, "bin_lo": lo, "bin_hi": hi, "n": n, "n_raw": n_raw, "peak": mu, "std": sigma})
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
        "valid": True, "samples": len(d_r_all), "n_bins": n_bins,
        "slope": float(slope), "intercept": float(intercept),
        "se_slope": float(se_slope), "se_intercept": float(se_intercept),
        "r_squared": float(r_squared), "fl_factor": float(fl_factor),
        "fl_suggested": int(ref_fl * fl_factor), "bins": bin_results,
    }


def find_rlogs(base_dir: str, route: str = None):
    rlogs = []
    if route:
        prefix = route + "--"
        for entry in sorted(os.listdir(base_dir)):
            if entry.startswith(prefix):
                p = os.path.join(base_dir, entry, "rlog.zst")
                if os.path.isfile(p):
                    rlogs.append(p)
    else:
        for entry in sorted(os.listdir(base_dir)):
            full = os.path.join(base_dir, entry)
            rlog = os.path.join(full, "rlog.zst")
            if os.path.isfile(rlog):
                rlogs.append(rlog)
    return rlogs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", help="Directory with segment subdirs")
    parser.add_argument("--route", type=str)
    parser.add_argument("--base-dir", default="/home/dengjian/realdata")
    parser.add_argument("--output", default="ecam_analyze.json")
    parser.add_argument("--ratio-min", type=float, default=1.5,
                        help="Minimum d_vision/d_radar ratio to consider ECAM (default: 1.5)")
    parser.add_argument("--fcam-fl", type=float, default=2656,
                        help="FCAM focal length (default: 2656 from FcamIntrinsics)")
    args = parser.parse_args()

    paths = []
    if args.dir:
        paths = find_rlogs(args.dir)
    elif args.route:
        paths = find_rlogs(args.base_dir, args.route)
    else:
        print("Specify --dir or --route")
        return

    if not paths:
        print("No rlog files found")
        return

    # Read FCAM fl from Params if available
    fcam_fl = args.fcam_fl
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))
        from openpilot.common.transformations.camera import read_intrinsics_fl
        fcam_fl = int(read_intrinsics_fl("FcamIntrinsics", fcam_fl,
                                         int(os.getenv("ROAD_CAM_WIDTH", "1920")),
                                         int(os.getenv("ROAD_CAM_HEIGHT", "1080"))))
    except Exception:
        pass
    print(f"FCAM fl: {fcam_fl}")

    # Collect per-frame ratios
    ratios = []
    pairs = []
    for p in paths:
        radar_d = None
        seg_name = os.path.basename(os.path.dirname(p))
        for m in LogReader(p):
            w = m.which()
            if w == 'radarState' and m.radarState.leadOne.present:
                radar_d = m.radarState.leadOne.dRel
            elif w == 'modelV2' and m.modelV2.leadsV3[0].prob > 0.5 and radar_d is not None:
                d_v = float(m.modelV2.leadsV3[0].x[0])
                d_r = float(radar_d)
                if d_r > 5 and d_v > 5:
                    ratio = d_v / d_r
                    ratios.append(ratio)
                    pairs.append((d_r, d_v, ratio, seg_name))

    ratios = np.array(ratios)
    print(f"\nTotal pairs: {len(ratios)}")
    print("Ratio stats:")
    print(f"  min:  {ratios.min():.3f}")
    print(f"  max:  {ratios.max():.3f}")
    print(f"  mean: {ratios.mean():.3f}")
    print(f"  median: {np.median(ratios):.3f}")
    print(f"  std:  {ratios.std():.3f}")

    # Histogram
    hist, bins = np.histogram(ratios, bins=80, range=(0, 10))
    print("\nRatio distribution (top 10 peaks):")
    peak_indices = np.argsort(hist)[-10:][::-1]
    for idx in peak_indices:
        if hist[idx] > 0:
            print(f"  ratio≈{bins[idx]+(bins[idx+1]-bins[idx])/2:.2f}: {hist[idx]} frames")

    # Separate ECAM frames: ratio > threshold
    ecam_mask = ratios > args.ratio_min
    fcam_mask = ~ecam_mask
    n_ecam = int(ecam_mask.sum())
    n_fcam = int(fcam_mask.sum())
    print(f"\nFCAM frames (ratio ≤ {args.ratio_min}): {n_fcam}")
    print(f"ECAM frames (ratio > {args.ratio_min}): {n_ecam}")

    # Per-segment breakdown
    print("\nPer-segment breakdown:")
    seg_data = {}
    for d_r, d_v, ratio, seg in pairs:
        if seg not in seg_data:
            seg_data[seg] = {"ecam_pairs": [], "fcam_pairs": []}
        bucket = "ecam_pairs" if ratio > args.ratio_min else "fcam_pairs"
        seg_data[seg][bucket].append((d_r, d_v, ratio))

    for seg in sorted(seg_data.keys()):
        d = seg_data[seg]
        n_ec = len(d["ecam_pairs"])
        n_fc = len(d["fcam_pairs"])
        ratios_ec = np.array([x[2] for x in d["ecam_pairs"]])
        ratios_fc = np.array([x[2] for x in d["fcam_pairs"]])
        med_ec = np.median(ratios_ec) if n_ec > 0 else 0
        med_fc = np.median(ratios_fc) if n_fc > 0 else 0
        ec_fl = fcam_fl / med_ec if med_ec > 0 else 0
        print(f"  {seg}:  ECAM={n_ec} (median ratio={med_ec:.2f}, fl_ecam≈{ec_fl:.0f})  FCAM={n_fc} (ratio={med_fc:.2f})")

    # Gaussian bin calibration on ECAM pairs
    ecam_pairs = [(p[0], p[1]) for i, p in enumerate(pairs) if ecam_mask[i]]
    ecam_raw_ratios = ratios[ecam_mask]
    ecam_d_r = np.array([p[0] for p in ecam_pairs])
    ecam_d_v = np.array([p[1] for p in ecam_pairs])

    print(f"\nECAM analysis ({len(ecam_raw_ratios)} frames):")
    print(f"  Mean ratio: {np.mean(ecam_raw_ratios):.3f} ± {np.std(ecam_raw_ratios):.3f}")
    print(f"  Median ratio: {np.median(ecam_raw_ratios):.3f}")
    print("  ECAM fl = fcam_fl / ratio:")
    print(f"    from median: fl_ecam = {fcam_fl} / {np.median(ecam_raw_ratios):.3f} = {fcam_fl/np.median(ecam_raw_ratios):.0f}")

    # Gaussian bin method
    gb = gaussian_bin_calib(ecam_pairs, fcam_fl, d_min=5, d_max=100)
    if gb["valid"]:
        print("\n  Gaussian bin method (0.1m bins, 5-100m):")
        print(f"    d_v = {gb['slope']:.5f} × d_r  {gb['intercept']:+.5f}")
        print(f"    slope = {gb['slope']:.5f} ± {gb['se_slope']:.5f}")
        print(f"    intercept = {gb['intercept']:.3f} ± {gb['se_intercept']:.3f} m")
        print(f"    R² = {gb['r_squared']:.6f}  bins = {gb['n_bins']}")
        print(f"    fl_ecam (from slope) = fcam_fl / {gb['slope']:.5f} = {gb['fl_suggested']}")
        if gb["n_bins"] > 0:
            print("    Bin details (sampled):")
            step = max(1, len(gb["bins"]) // 10)
            for i, b in enumerate(gb["bins"]):
                if i == 0 or i == len(gb["bins"]) - 1 or i % step == 0:
                    print(f"      [{b['bin_lo']:.1f}-{b['bin_hi']:.1f})m: peak={b['peak']:.3f}m  σ={b['std']:.3f}m  n={b['n']}/{b['n_raw']}")
    else:
        print(f"\n  Gaussian bin method failed: {gb.get('error', '')}")
        print("  Falling back to simple linear regression:")
        A = np.vstack([ecam_d_r, np.ones(len(ecam_d_r))]).T
        k, b = np.linalg.lstsq(A, ecam_d_v, rcond=None)[0]
        print(f"    d_vision = {k:.4f} * d_radar + {b:.2f}")
        print(f"    fl_ecam = fcam_fl / k = {fcam_fl/k:.0f}")

    # Near range ECAM
    near_mask = ecam_d_r < 30
    if near_mask.sum() > 10:
        near_pairs = [(ecam_d_r[i], ecam_d_v[i]) for i in range(len(ecam_d_r)) if near_mask[i]]
        gb_near = gaussian_bin_calib(near_pairs, fcam_fl, d_min=5, d_max=30)
        if gb_near["valid"]:
            print("\n  Near range (<30m, best for fl estimation):")
            print(f"    d_v = {gb_near['slope']:.5f} × d_r  {gb_near['intercept']:+.5f}")
            print(f"    R² = {gb_near['r_squared']:.6f}  bins = {gb_near['n_bins']}")
            print(f"    fl_ecam = {gb_near['fl_suggested']}  (n={int(near_mask.sum())})")

    # Save
    ecam_ratio_median = float(np.median(ecam_raw_ratios))
    ecam_ratio_mean = float(np.mean(ecam_raw_ratios))
    ecam_ratio_std = float(np.std(ecam_raw_ratios))
    result = {
        "fcam_fl": int(fcam_fl),
        "ecam_ratio_threshold_used": args.ratio_min,
        "n_fcam": n_fcam,
        "n_ecam": int(n_ecam),
        "ecam_ratio_mean": round(ecam_ratio_mean, 3),
        "ecam_ratio_median": round(ecam_ratio_median, 3),
        "ecam_ratio_std": round(ecam_ratio_std, 3),
        "ecam_fl_from_median": int(fcam_fl / ecam_ratio_median) if ecam_ratio_median > 0 else 0,
        "ecam_fl_from_gaussian": gb["fl_suggested"] if gb["valid"] else 0,
        "ecam_gaussian_slope": round(gb["slope"], 5) if gb["valid"] else 0,
        "ecam_gaussian_intercept": round(gb["intercept"], 3) if gb["valid"] else 0,
        "ecam_gaussian_r2": round(gb["r_squared"], 6) if gb["valid"] else 0,
        "ecam_gaussian_bins": gb["n_bins"] if gb["valid"] else 0,
    }
    if args.output:
        with open(args.output, "w") as f:
            json.dump(result, f, indent=2)
        print(f"\nSaved to {args.output}")


if __name__ == "__main__":
    main()
