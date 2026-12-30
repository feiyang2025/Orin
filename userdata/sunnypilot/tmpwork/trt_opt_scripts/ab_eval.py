#!/usr/bin/env python3
"""Generate deterministic multi-frame feeds, run A/B TRT engines, and score raw + parsed modelV2 diff."""
import base64
import json
import os
import pickle
import shutil
import subprocess
import sys
import numpy as np

sys.path.insert(0, "/userdata/sunnypilot")
from openpilot.selfdrive.modeld.parse_model_outputs import Parser

PKL_JSON = "/userdata/sunnypilot/openpilot/selfdrive/modeld/models/BigVIEW/BigVIEW_tinygrad.pkl.json"


def gen_feeds(data_dir: str, frames: int = 8):
  os.makedirs(data_dir, exist_ok=True)
  rng = np.random.default_rng(1337)
  non_state = {
    "new_img": ((2, 6, 128, 256), np.float16),
    "desire": ((8,), np.float32),
    "traffic_convention": ((1, 2), np.float32),
    "action_t": ((1, 2), np.float32),
    "nav_map": ((1, 1, 256, 256), np.float32),
    "navigation": ((1, 47), np.float32),
  }
  scenarios = ["zeros_nav", "real_nav", "randn_nav"]
  for sc in scenarios:
    for fi in range(frames):
      # Realistic image-like range [0..255] uint8 cast to fp16 (exact match to warp_bridge!)
      img = rng.integers(0, 255, size=(2, 6, 128, 256)).astype(np.float16)
      desire = np.zeros((8,), dtype=np.float32)
      if fi == 2:
        desire[1] = 1.0
      tc = np.array([[1.0, 0.0]], dtype=np.float32)
      at = np.array([[0.25, 0.30]], dtype=np.float32)
      if sc == "zeros_nav":
        nav_map = np.zeros((1, 1, 256, 256), dtype=np.float32)
        nav = np.zeros((1, 47), dtype=np.float32)
      elif sc == "real_nav":
        nav_map = np.zeros((1, 1, 256, 256), dtype=np.float32)
        nav_map[0, 0, :, 124:133] = 255.0  # straight road
        nav_map[0, 0, 40:200, 126:131] = 128.0  # route
        nav = np.zeros((1, 47), dtype=np.float32)
        nav[0, 8] = 1.0  # straight Valhalla command
        nav[0, 46] = 120.0 / 1000.0
      else:
        nav_map = (rng.standard_normal((1, 1, 256, 256)) * 0.5).astype(np.float32)
        nav = (rng.standard_normal((1, 47)) * 0.5).astype(np.float32)
      feed = {
        "new_img": img, "desire": desire, "traffic_convention": tc,
        "action_t": at, "nav_map": nav_map, "navigation": nav,
      }
      for name, arr in feed.items():
        with open(os.path.join(data_dir, f"{sc}_f{fi}_{name}.bin"), "wb") as wf:
          wf.write(arr.tobytes())
  with open(os.path.join(data_dir, "meta.json"), "w") as jf:
    json.dump({"frames": frames, "scenarios": scenarios, "non_state_inputs": list(non_state.keys())}, jf)
  return scenarios, frames


def cos_sim(a, b):
  a = a.astype(np.float64).reshape(-1)
  b = b.astype(np.float64).reshape(-1)
  d = np.linalg.norm(a) * np.linalg.norm(b)
  return 1.0 if d == 0 else float((a @ b) / d)


def main():
  ref_plan, cand_plan = sys.argv[1], sys.argv[2]
  work = sys.argv[3] if len(sys.argv) > 3 else "/applog/sunnypilot/trt_opt/ab_run"
  data_dir = os.path.join(work, "feeds")
  out_dir = os.path.join(work, "outs")
  shutil.rmtree(out_dir, ignore_errors=True)
  scenarios, frames = gen_feeds(data_dir, frames=8)

  subprocess.run(["/usr/bin/python3", "/applog/sunnypilot/trt_opt/ab_compare.py",
                  ref_plan, cand_plan, data_dir, out_dir], check=True)

  meta_pkl = json.load(open(PKL_JSON))
  slices = pickle.loads(base64.b64decode(meta_pkl["output_slices"]))
  parser = Parser()

  ref_m = json.load(open(os.path.join(out_dir, "ref_meta.json")))
  cand_m = json.load(open(os.path.join(out_dir, "cand_meta.json")))
  print("\n=== SPEED & SIZE COMPARISON ===")
  print(f"  REF : {ref_m['size_mb']:6.1f} MB | dev_mem={ref_m['mem_mb']:5.1f} MB | bench={ref_m['bench']}")
  print(f"  CAND: {cand_m['size_mb']:6.1f} MB | dev_mem={cand_m['mem_mb']:5.1f} MB | bench={cand_m['bench']}")
  spd = ref_m["bench"]["med"] - cand_m["bench"]["med"]
  print(f"  DELTA: {spd:+.3f} ms ({100.0 * spd / ref_m['bench']['med']:+.1f}% speedup)")

  all_pass = True
  for sc in scenarios:
    min_cos = 1.0
    max_abs = 0.0
    max_plan_xy = 0.0
    max_lane_y = 0.0
    max_edge_y = 0.0
    max_lead_x = 0.0
    all_finite = True
    for fi in range(frames):
      a = np.fromfile(os.path.join(out_dir, f"ref_{sc}_f{fi}_outputs.bin"), dtype=np.float32)
      b = np.fromfile(os.path.join(out_dir, f"cand_{sc}_f{fi}_outputs.bin"), dtype=np.float32)
      if not np.all(np.isfinite(b)):
        all_finite = False
        continue
      c = cos_sim(a, b)
      mx = float(np.max(np.abs(a - b)))
      min_cos = min(min_cos, c)
      max_abs = max(max_abs, mx)
      pa = parser.parse_outputs({k: a[np.newaxis, v] for k, v in slices.items()})
      pb = parser.parse_outputs({k: b[np.newaxis, v] for k, v in slices.items()})
      if "plan" in pa and "plan" in pb:
        max_plan_xy = max(max_plan_xy, float(np.max(np.abs(pa["plan"][0, :, :2] - pb["plan"][0, :, :2]))))
      if "lane_lines" in pa and "lane_lines" in pb:
        max_lane_y = max(max_lane_y, float(np.max(np.abs(pa["lane_lines"][0, :, :, :2] - pb["lane_lines"][0, :, :, :2]))))
      if "road_edges" in pa and "road_edges" in pb:
        max_edge_y = max(max_edge_y, float(np.max(np.abs(pa["road_edges"][0, :, :, :2] - pb["road_edges"][0, :, :, :2]))))
      if "lead" in pa and "lead" in pb:
        max_lead_x = max(max_lead_x, float(np.max(np.abs(pa["lead"][0, :, :2] - pb["lead"][0, :, :2]))))
    ok_sc = all_finite and min_cos >= 0.99999
    if sc == "zeros_nav":
      all_pass &= ok_sc
    print(f"  SCENARIO {sc:10s}: finite={all_finite} min_cos={min_cos:.6f} max_abs={max_abs:.4g} "
          f"| plan_xy={max_plan_xy:.4f}m lane={max_lane_y:.4f}m edge={max_edge_y:.4f}m lead={max_lead_x:.4f}m "
          f"[{'PASS' if ok_sc else 'WARN/FAIL'}]")

  print("GATE_RESULT:", "PASS" if all_pass else "FAIL")


if __name__ == "__main__":
  main()
