#!/usr/bin/env python3
"""Exact power-of-2 rescaling of map_encoder stages.3.blocks.{0,1} outputs
to eliminate FP16 overflow in add_46 (~46k), conv2d_56 (~73k), and add_47 (~70k)
without adding any FP32 Myelin fallback cluster.

Math invariance:
  LayerNorm(x / s, gamma, beta, eps / s^2) == LayerNorm(x, gamma, beta, eps)
"""
import sys
import numpy as np
import onnx
from onnx import helper, numpy_helper


def rescale_map_tail(src: str, dst: str, scale: float = 32.0):
  assert scale > 0 and (int(scale) & (int(scale) - 1)) == 0 if scale == int(scale) else True
  mod = onnx.load(src)
  g = mod.graph
  init_map = {i.name: i for i in g.initializer}
  inv = np.float32(1.0 / scale)
  inv2 = np.float32(1.0 / (scale * scale))

  def scale_init(name, factor):
    old = numpy_helper.to_array(init_map[name])
    new = (old.astype(np.float32) * factor).astype(old.dtype)
    init_map[name].CopyFrom(numpy_helper.from_array(new, name=name))

  # 1) Scale blocks.0 mlp.fc2 (val_710 + fc2.bias) by 1/scale
  scale_init("val_710", inv)
  scale_init("model.off_policy.temporal_summarizer.map_encoder.module.stages.3.blocks.0.mlp.fc2.bias", inv)

  # 2) Scale conv2d_54 input into node_add_46 ONLY (node_conv2d_55 also reads conv2d_54!)
  c_name = "tail_rescale_inv_c"
  g.initializer.append(numpy_helper.from_array(np.array(inv, dtype=np.float32), name=c_name))
  mul_out = "conv2d_54_scaled"
  mul_node = helper.make_node("Mul", ["conv2d_54", c_name], [mul_out], name="node_conv2d_54_rescale")
  patched_add46 = False
  for idx, n in enumerate(g.node):
    if n.name == "node_add_46":
      g.node.insert(idx, mul_node)
      for k, inp in enumerate(n.input):
        if inp == "conv2d_54":
          n.input[k] = mul_out
          patched_add46 = True
      break
  assert patched_add46, "Failed to patch node_add_46"

  # 3) Scale blocks.1 conv_dw.bias by 1/scale (add_46 is already /scale)
  scale_init("model.off_policy.temporal_summarizer.map_encoder.module.stages.3.blocks.1.conv_dw.bias", inv)

  # 4) Scale blocks.1 mlp.fc2 (val_722 + fc2.bias) by 1/scale
  scale_init("val_722", inv)
  scale_init("model.off_policy.temporal_summarizer.map_encoder.module.stages.3.blocks.1.mlp.fc2.bias", inv)

  # 5) Scale epsilon of layer_norm_56 and layer_norm_57 by 1/scale^2
  eps_patched = 0
  for n in g.node:
    if n.name in ("node_layer_norm_56_fused", "node_layer_norm_57_fused"):
      for a in n.attribute:
        if a.name == "epsilon":
          old_eps = a.f
          a.f = float(old_eps * inv2)
          print(f"  [fused] {n.name} eps: {old_eps:.3e} -> {a.f:.3e}")
          eps_patched += 1
  for name in ("node_layer_norm_56_exp_eps_c", "node_layer_norm_57_exp_eps_c"):
    if name in init_map:
      old = numpy_helper.to_array(init_map[name])
      new_f32 = (old.astype(np.float32) * inv2).astype(np.float32)
      # Keep FP32 if unfused so 1e-5/s^2 does not underflow to 0 in FP16 subnormals
      init_map[name].CopyFrom(numpy_helper.from_array(new_f32, name=name))
      print(f"  [exp]   {name}: {old.dtype} {float(old):.3e} -> float32 {float(new_f32):.3e}")
      eps_patched += 1
  assert eps_patched == 2, f"Expected 2 LN epsilons patched, got {eps_patched}"

  onnx.save(mod, dst)
  print(f"Saved {dst} (scale={scale})")


if __name__ == "__main__":
  rescale_map_tail(sys.argv[1], sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 32.0)
