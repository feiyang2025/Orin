#!/usr/bin/env python3
"""Fold the BigVIEW output-head GEMMs that share an input into single GEMMs.

The exported supercombo ends with ~13 small Gemm heads (2..990 cols, all K=512) feeding one
Concat -> `outputs`. tinygrad's scheduler fuses every head into ONE kernel with a predicated
loop per head and LS=[1,1,1] -- a single thread per block, 10.2 ms/frame measured (17% of the
frame). A plain (1,512)@(512,N) gemv schedules fine (2.2 ms for N=18580), so merging each
CONTIGUOUS run of same-input heads into one Gemm removes most of the predication.

Contiguity matters: modeld slices `outputs` by fixed offsets (output_slices), so the concat
column order is the model contract and may NOT be reordered.

Also folds each head's post-Gemm `Mul(scale)` into the weights (W*s[:,None], b*s), since a
scale-Mul riding inside the fused kernel costs more predication for zero math.

Usage: python3 head_fold.py <in.onnx> <out.onnx>
"""
import sys
import numpy as np
import onnx
from onnx import helper, numpy_helper


def gemm_heads(node, inits, prod):
  """(A, W, b, scale) for a concat input produced by Gemm or Gemm->Mul(const)."""
  mul_scale = None
  if node.op_type == "Mul" and len(node.input) == 2:
    src = prod.get(node.input[0])
    const = node.input[1] if node.input[1] in inits else None
    if src is not None and src.op_type == "Gemm" and const is not None:
      node, mul_scale = src, node.input[1]
    else:
      return None
  if node.op_type != "Gemm" or len(node.input) != 3:
    return None
  A, W, B = node.input
  if W not in inits or B not in inits:
    return None
  attrs = {a.name: (a.f if a.type == onnx.AttributeProto.FLOAT else a.i) for a in node.attribute}
  if attrs.get("transA", 0) or attrs.get("transB", 0) != 1 or attrs.get("alpha", 1) != 1 or attrs.get("beta", 1) != 1:
    return None
  return A, W, B, mul_scale


def main(path_in, path_out):
  model = onnx.load(path_in)
  g = model.graph
  inits = {i.name: numpy_helper.to_array(i) for i in g.initializer}
  prod = {o: n for n in g.node for o in n.output}
  out_names = {o.name for o in g.output}

  # locate the concat feeding a graph output (possibly through a Cast)
  def find_concat(name, seen=()):
    if name in seen:
      return None
    n = prod.get(name)
    if n is None:
      return None
    if n.op_type == "Concat":
      return n
    if n.op_type in {"Cast", "Reshape", "Identity"}:
      return find_concat(n.input[0], seen + (name,))
    return None
  head_concat = next((c for o in g.output for c in [find_concat(o.name)] if c is not None), None)
  assert head_concat is not None, "no head concat found feeding a graph output"

  # annotate concat inputs, group contiguous same-A runs
  meta = []
  for cname in head_concat.input:
    n = prod.get(cname)
    meta.append(gemm_heads(n, inits, prod) if n is not None else None)

  drop_nodes, new_inputs, folded = set(), [], []
  i = 0
  while i < len(head_concat.input):
    if meta[i] is None:
      new_inputs.append(head_concat.input[i]); i += 1; continue
    j = i
    while j < len(meta) and meta[j] is not None and meta[j][0] == meta[i][0]:
      j += 1
    run = meta[i:j]
    if len(run) == 1 and run[0][3] is None:
      new_inputs.append(head_concat.input[i]); i = j; continue
    # fold the run: keep concat order by concatenating W rows / biases in run order
    A = run[0][0]
    Ws, Bs = [], []
    for _, W, B, sc in run:
      w, b = inits[W].copy(), inits[B].copy()
      if sc is not None:
        s = inits[sc].reshape(-1).astype(np.float32)
        w = (w.astype(np.float32) * s[:, None]).astype(w.dtype)
        b = (b.astype(np.float32) * s).astype(b.dtype)
      Ws.append(w); Bs.append(b)
      # the head (and its scale-Mul) disappear
      for n in g.node:
        if (n.op_type == "Gemm" and n.input[0] == A and n.input[1] == W) or \
           (n.op_type == "Mul" and sc is not None and sc in n.input and n.input[0] in prod and
            prod[n.input[0]].op_type == "Gemm" and prod[n.input[0]].input[1] == W):
          drop_nodes.add(n.name)
    tag = f"headfold/{A.replace('/', '_')}/{i}"
    g.initializer.append(numpy_helper.from_array(np.concatenate(Ws, axis=0), name=tag + ".W"))
    g.initializer.append(numpy_helper.from_array(np.concatenate(Bs, axis=0), name=tag + ".b"))
    out_t = tag + ".out"
    # emitted separately and spliced in just before the concat: the graph must stay in
    # topological order, and OnnxRunner executes nodes strictly in list order
    folded.append(helper.make_node("Gemm", [A, tag + ".W", tag + ".b"], [out_t], name=tag, transB=1))
    new_inputs.append(out_t)
    i = j

  if not folded:
    print("head_fold: nothing to fold, copying unchanged")
    onnx.save(model, path_out)
    return
  del head_concat.input[:]
  head_concat.input.extend(new_inputs)
  # drop folded heads (and any orphaned scale-Muls) from the node list
  keep = [n for n in g.node if n.name not in drop_nodes]
  # also drop nodes whose outputs no longer feed anything (defensive: folded head tensors)
  needed = {x for n in keep + folded for x in n.input} | {o.name for o in g.output}
  keep = [n for n in keep if any(o in needed for o in n.output)]
  ci = next(idx for idx, n in enumerate(keep) if n.name == head_concat.name)
  keep[ci:ci] = folded  # folded Gemms must precede the concat (topological order)
  del g.node[:]
  g.node.extend(keep)
  del g.value_info[:]
  onnx.save(model, path_out)
  print(f"head_fold: folded into {len(folded)} merged Gemms, concat inputs {len(meta)} -> {len(new_inputs)}")


if __name__ == "__main__":
  main(*sys.argv[1:3])
