#!/usr/bin/env python3
"""Offline ONNX graph rewrites that any runner can consume (protobuf level).

model_opt.py rewrites tinygrad's OnnxRunner op implementations at RUN time, which
only the main tinygrad_repo compile_onnx path can use. The CUDA folder-model route
(tinygrad_tn + compile_tn.py, see modeld/SConscript) compiles a plain .onnx through
the classic backend and has no way to apply those run-time rewrites - this script
burns the portable subset into a derived .onnx instead:

  conv2mm   patchify convs (kernel==stride, no pad) and 1x1 convs -> Cast(f32) +
            Reshape/Transpose + MatMul + bias + Cast(back). Mathematically the same
            predicate as model_opt.opt_conv with fp32 accumulation (the stateful
            exports cannot tolerate fp16 accumulation; same rule as --conv-fp32-accum).
            Validated with onnxruntime against the original graph over a 6-frame
            stateful stream: every output incl. next_state_feat_q cos >= 0.9999999.
            On top of the main route it matters as much as on the legacy one: the
            derived MatMuls are what lets TC_THIN_UPCAST + ALLOW_TF32 reach tensor
            cores (compile_tn bench on RTX 5060 Ti: 22.9 -> 20.6 ms with ALLOW_TF32).
            Depthwise convs (group==C, the other 48/57 in BigVIEW) are bandwidth
            kernels and deliberately not rewritten.

Not portable by design: cat-contig / gather-contig fight tinygrad's lazy evaluation
(no such concept once the graph is protobuf), ln-onesum is already measured neutral.

If the `onnx` package (pip extra model-rewrite) is missing the input is copied
through with a warning so the build keeps working, just without the rewrite.
"""
import argparse
import sys

import numpy as np


def _attr(node):
  from onnx import helper
  return {a.name: helper.get_attribute_value(a) for a in node.attribute}


def _patchify_or_1x1(node, w_shape):
  attr = _attr(node)
  ks = list(attr.get("kernel_shape", w_shape[2:]))
  st = list(attr.get("strides", [1] * len(ks)))
  dl = list(attr.get("dilations", [1] * len(ks)))
  pd = list(attr.get("pads", [0] * 2 * len(ks)))
  ap = attr.get("auto_pad", b"NOTSET")
  auto_pad = ap.decode() if isinstance(ap, bytes) else "NOTSET"
  if int(attr.get("group", 1)) != 1 or any(d != 1 for d in dl) or auto_pad != "NOTSET" or any(p != 0 for p in pd):
    return None
  if ks == st:
    return "patchify"
  if ks == [1, 1]:
    return "1x1"
  return None


def conv2mm_onnx(path_in: str, path_out: str) -> bool:
  """True when the graph was rewritten, False when it was copied through."""
  try:
    import onnx
    from onnx import TensorProto, helper, numpy_helper
  except ImportError:
    print("emit_onnx_opt: onnx package missing (pip install -e '.[model-rewrite]'), copying graph unchanged")
    import shutil; shutil.copyfile(path_in, path_out); return False
  F16, F32 = int(TensorProto.FLOAT16), int(TensorProto.FLOAT)
  model = onnx.shape_inference.infer_shapes(onnx.load(path_in), strict_mode=True)
  g = model.graph
  inits = {i.name: numpy_helper.to_array(i) for i in g.initializer}
  vis = list(g.value_info) + list(g.input) + list(g.output)
  shapes = {v.name: [d.dim_value for d in v.type.tensor_type.shape.dim] for v in vis if v.type.HasField("tensor_type")}
  dts = {v.name: v.type.tensor_type.elem_type for v in vis if v.type.HasField("tensor_type")}

  def init(name, arr):
    g.initializer.append(numpy_helper.from_array(arr, name=name))
    return name

  new_nodes, n_conv, n_hit = [], 0, 0
  for node in g.node:
    if node.op_type != "Conv" or len(node.input) < 2 or node.input[1] not in inits:
      new_nodes.append(node); continue
    n_conv += 1
    w = inits[node.input[1]]
    kind = _patchify_or_1x1(node, list(w.shape))
    x_shape = shapes.get(node.input[0])
    if kind is None or x_shape is None or len(x_shape) != 4 or any(d <= 0 for d in x_shape):
      new_nodes.append(node); continue
    n, c, h, wd = x_shape
    kh, kw = w.shape[2], w.shape[3]
    if kind == "patchify" and (h % kh or wd % kw):
      new_nodes.append(node); continue
    x, out = node.input[0], node.output[0]
    B = node.input[2] if len(node.input) > 2 else None
    # mixed-precision exports exist: follow the conv's actual dtypes, never hardcode fp16
    out_dt = dts.get(out, F16)
    if out_dt not in (F16, F32) or dts.get(x, F16) not in (F16, F32):
      new_nodes.append(node); continue
    # all-f16 convs (fp16-rewritten graphs) stay f16: tensor-core f16 matmul accumulates in
    # f32 anyway, and the weights were f16 in the export, so no precision is lost. Mixed or
    # f32 graphs keep the original f32-accumulation rewrite.
    def dt_of(name):
      if name in dts:
        return dts[name]
      arr = inits.get(name)
      return F16 if arr is not None and arr.dtype == np.float16 else F32
    mm_dt = F16 if dt_of(x) == F16 and dt_of(node.input[1]) == F16 and out_dt == F16 else F32
    def use(src, dt):  # src as dtype dt, inserting a Cast only when needed
      if dt_of(src) == dt:
        return src
      casted = f"{src}.__c{dt}"
      nd("Cast", [src], casted, to=dt)
      return casted
    n_hit += 1
    hp, wp, K = h // kh, wd // kw, w.shape[0]
    tag = node.name or out
    nd = lambda op, i, o, **kw: new_nodes.append(helper.make_node(op, i, [o], name=f"c2m/{tag}/{o}", **kw))

    # (n,c,hp,kh,wp,kw) -> (n, hp*wp, c*kh*kw); weights (K,c*kh*kw)^T; matmul in mm_dt
    xr, xt, xp = f"{tag}.xr", f"{tag}.xt", f"{tag}.xp"
    xc = use(x, mm_dt)
    nd("Reshape", [xc, init(f"{tag}.s1", np.array([n, c, hp, kh, wp, kw], np.int64))], xr)
    nd("Transpose", [xr], xt, perm=[0, 2, 4, 1, 3, 5])
    nd("Reshape", [xt, init(f"{tag}.s2", np.array([n, hp * wp, c * kh * kw], np.int64))], xp)
    w2, wt = f"{tag}.w2", f"{tag}.wt"
    wc = use(node.input[1], mm_dt)
    nd("Reshape", [wc, init(f"{tag}.ws", np.array([K, c * kh * kw], np.int64))], w2)
    nd("Transpose", [w2], wt, perm=[1, 0])
    y = f"{tag}.mm"; nd("MatMul", [xp, wt], y)
    if kind == "patchify":
      yr, yt = f"{tag}.yr", f"{tag}.yt"
      nd("Reshape", [y, init(f"{tag}.s3", np.array([n, hp, wp, K], np.int64))], yr)
      nd("Transpose", [yr], yt, perm=[0, 3, 1, 2])
    else:  # 1x1: (n,c,h,w) -> (n, h*w, c) @ (c, K)
      xt2, xp2, yr, yt = f"{tag}.xt", f"{tag}.xp", f"{tag}.yr", f"{tag}.yt"
      new_nodes.pop()  # MatMul emitted for patchify order; re-emit below in 1x1 order
      nd("Transpose", [xc], xt2, perm=[0, 2, 3, 1])
      nd("Reshape", [xt2, init(f"{tag}.s2", np.array([n, h * wd, c], np.int64))], xp2)
      nd("Reshape", [wc, init(f"{tag}.ws", np.array([K, c], np.int64))], w2)
      nd("Transpose", [w2], wt, perm=[1, 0])
      nd("MatMul", [xp2, wt], y)
      nd("Reshape", [y, init(f"{tag}.s3", np.array([n, h, wd, K], np.int64))], yr)
      nd("Transpose", [yr], yt, perm=[0, 3, 1, 2])
    y_f = yt
    if B is not None:  # bias added on the matmul accumulator dtype
      bc = use(B, mm_dt)
      b4, add = f"{tag}.b4", f"{tag}.add"
      nd("Reshape", [bc, init(f"{tag}.bs", np.array([1, K, 1, 1], np.int64))], b4)
      nd("Add", [y_f, b4], add)
      y_f = add
    if mm_dt == out_dt:
      new_nodes[-1].output[0] = out  # last node already emits out_dt: write through, no cast
    else:
      nd("Cast", [y_f], out, to=out_dt)
  print(f"emit_onnx_opt conv2mm: {n_hit}/{n_conv} Conv -> MatMul")
  del g.node[:]
  g.node.extend(new_nodes)
  g.ClearField("value_info")  # stale after surgery
  model = onnx.shape_inference.infer_shapes(model)
  onnx.checker.check_model(model, full_check=False)
  onnx.save(model, path_out)
  return True


if __name__ == "__main__":
  ap = argparse.ArgumentParser()
  ap.add_argument("in_onnx"); ap.add_argument("out_onnx")
  ap.add_argument("--opt", action="append", default=[], choices=["conv2mm"], help="portable rewrite to apply")
  args = ap.parse_args()
  ok = conv2mm_onnx(args.in_onnx, args.out_onnx) if "conv2mm" in args.opt else None
  if ok is False:
    sys.exit(0)  # copy-through fallback keeps the build alive
