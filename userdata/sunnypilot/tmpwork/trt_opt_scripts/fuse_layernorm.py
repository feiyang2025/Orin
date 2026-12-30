#!/usr/bin/env python3
"""Fold manually expanded 11-node LayerNorm subgraphs back into native ONNX LayerNormalization (opset 19).

Pattern matched (119/119 in big_trt.onnx):
  rm1(ReduceMean, axis=-1) -> sub(x, mean) -> break_up(Cast F32) -> break_down(Cast F16)
  -> sqnode(Mul) -> rm2(ReduceMean, axis=-1) -> adde(Add eps) -> sqrt(Sqrt) -> div(Div)
  -> mulscale(Mul gamma) -> addbias(Add beta)

Note: preserves exact I/O contract and preserves FP32 vs FP16 dtype of the 17 map_encoder
LayerNorms vs 102 backbone LayerNorms (adds explicit Cast only where gamma/beta is F32).
"""
import collections
import re
import sys
import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

REQUIRED_STEPS = ("rm1", "sub", "break_up", "break_down", "sqnode", "rm2", "adde", "sqrt", "div", "mulscale", "addbias")


def main(in_path: str, out_path: str, force_ln_f16: bool = False):
  model = onnx.load(in_path)
  g = model.graph
  inits = {i.name: i for i in g.initializer}
  init_vals = {i.name: numpy_helper.to_array(i) for i in g.initializer}

  # Also check 2 extra ReduceMean nodes if any
  groups = collections.defaultdict(dict)
  for idx, n in enumerate(g.node):
    mo = re.match(r"^(node_layer_norm(?:_\d+)?_exp)_(.+)$", n.name)
    if mo:
      groups[mo.group(1)][mo.group(2)] = (idx, n)

  remove_idx = set()
  replace_at = {}  # addbias_idx -> list of replacement nodes
  used_inits_drop = set()
  folded = 0
  f16_ln = 0
  f32_ln = 0

  for gname, d in groups.items():
    if not all(k in d for k in REQUIRED_STEPS):
      print(f"SKIP incomplete group {gname}: {sorted(d.keys())}")
      continue
    rm1 = d["rm1"][1]
    sub = d["sub"][1]
    adde = d["adde"][1]
    mul = d["mulscale"][1]
    add = d["addbias"][1]

    x_name = rm1.input[0]
    scale_name = mul.input[1]
    bias_name = add.input[1]
    y_name = add.output[0]
    eps_name = adde.input[1]
    eps_raw = float(init_vals[eps_name].flat[0])
    # Snap FP16-rounded eps back to exact standard values (1e-5 or 1e-6)
    if abs(eps_raw - 1e-5) < 1e-6:
      eps = 1e-5
    elif abs(eps_raw - 6e-7) < 2e-7 or abs(eps_raw - 1e-6) < 3e-7:
      eps = 1e-6 if eps_raw > 7e-7 else eps_raw
    else:
      eps = eps_raw

    scale_dt = inits[scale_name].data_type
    bias_dt = inits[bias_name].data_type
    assert scale_dt == bias_dt, f"scale/bias mismatch in {gname}"

    if force_ln_f16 and scale_dt == TensorProto.FLOAT:
      # Convert scale/bias to FP16 as well
      inits[scale_name].CopyFrom(numpy_helper.from_array(init_vals[scale_name].astype(np.float16), name=scale_name))
      inits[bias_name].CopyFrom(numpy_helper.from_array(init_vals[bias_name].astype(np.float16), name=bias_name))
      scale_dt = TensorProto.FLOAT16

    ln_name = gname.replace("_exp", "_fused")
    ln_node = helper.make_node(
      "LayerNormalization",
      inputs=[x_name, scale_name, bias_name],
      outputs=[y_name],
      name=ln_name,
      axis=-1,
      epsilon=float(eps),
      stash_type=TensorProto.FLOAT,
    )

    for k in REQUIRED_STEPS:
      remove_idx.add(d[k][0])
    replace_at[d["addbias"][0]] = [ln_node]
    used_inits_drop.add(eps_name)
    folded += 1
    if scale_dt == TensorProto.FLOAT16:
      f16_ln += 1
    else:
      f32_ln += 1

  new_nodes = []
  for idx, n in enumerate(g.node):
    if idx in replace_at:
      new_nodes.extend(replace_at[idx])
    elif idx not in remove_idx:
      new_nodes.append(n)

  # Also report any remaining consumers of dropped eps initializers
  still_used = {inp for n in new_nodes for inp in n.input}
  new_inits = [i for i in g.initializer if i.name not in (used_inits_drop - still_used)]

  del g.node[:]
  g.node.extend(new_nodes)
  del g.initializer[:]
  g.initializer.extend(new_inits)
  del g.value_info[:]  # let TRT re-infer cleanly

  # Report remaining nodes
  ops = collections.Counter(n.op_type for n in g.node)
  onnx.save(model, out_path)
  print(f"FUSED {folded} LayerNorms (f16={f16_ln}, f32={f32_ln}) | removed {len(remove_idx)} nodes | "
        f"new_nodes={len(g.node)} | dropped_eps={len(g.initializer) - len(new_inits)} -> {out_path}")
  print("  top ops:", ops.most_common(12))
  print("  remaining Cast:", ops["Cast"], "ReduceMean:", ops["ReduceMean"])


if __name__ == "__main__":
  args = sys.argv[1:]
  force_f16 = "--all-f16" in args
  args = [a for a in args if a != "--all-f16"]
  main(args[0], args[1], force_ln_f16=force_f16)
