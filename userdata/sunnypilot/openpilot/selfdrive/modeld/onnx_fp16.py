#!/usr/bin/env python3
"""Full-fp16 rewrite for the BigVIEW supercombo (route A: Orin FP16 tensor cores).

big_driving_supercombo.onnx is already mostly fp16 (619 f16 vs 129 f32 initializers); this
converts every FLOAT tensor to FLOAT16 while KEEPING the graph I/O contract (modeld feeds f32
features / u8 img and reads f32 outputs).

A subgraph can be kept in f32 with --protect <tensor> (producer cone) and/or --protect-ws
<substr> (initializer-name seed expanded downstream within the FLOAT-outputs cone). Every
dtype-crossing edge gets an explicit Cast node: ONNX ops require uniform input dtypes, and
tinygrad's OnnxRunner executes nodes strictly in LIST ORDER, so casts are inserted right after
their producer (inputs: at list head; graph outputs: appended at the tail renaming the
producer tensor).

Nodes are tracked by INDEX, never id(): protobuf python proxy ids get recycled when proxies
are garbage-collected, silently corrupting id-keyed sets.

Usage: python3 onnx_fp16.py <in.onnx> <out.onnx> [--protect t1 t2] [--protect-ws s1 s2]
"""
import sys
import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

F16, F32 = int(TensorProto.FLOAT16), int(TensorProto.FLOAT)


def main(path_in: str, path_out: str, protect=(), protect_ws=(), upstream_only=False):
  model = onnx.load(path_in)
  g = model.graph
  nodes = list(g.node)
  prod = {o: i for i, n in enumerate(nodes) for o in n.output}
  users_of = {}
  for i, node in enumerate(nodes):
    for name in node.input:
      users_of.setdefault(name, []).append(i)

  # original dtype per tensor name (shape inference on the UNMODIFIED graph)
  inferred = onnx.shape_inference.infer_shapes(onnx.load(path_in), strict_mode=False)
  dt0 = {v.name: v.type.tensor_type.elem_type for v in
         list(inferred.graph.value_info) + list(inferred.graph.input) + list(inferred.graph.output)
         if v.type.HasField("tensor_type")}
  for init in g.initializer:
    dt0[init.name] = init.data_type
  for o in g.output:
    dt0[o.name] = o.type.tensor_type.elem_type

  # protection set (node indices)
  protected = set()
  stack = list(protect)
  while stack:
    i = prod.get(stack.pop())
    if i is None or i in protected:
      continue
    protected.add(i)
    stack.extend(nodes[i].input)
  if protect_ws:
    seeds = {i for init in g.initializer if any(s in init.name for s in protect_ws) for i in users_of.get(init.name, [])}
    if upstream_only:
      # keep only the branch itself: seed nodes + everything upstream of them (its own weights/
      # inputs). Downstream consumers (e.g. summarizer attention) run f16 again, which is what
      # the export does -- they only see small normalized features from the protected branch.
      protected |= seeds
      stack = list(seeds)
      while stack:
        i = stack.pop()
        for x in nodes[i].input:
          j = prod.get(x)
          if j is not None and j not in protected:
            protected.add(j)
            stack.append(j)
    else:
      in_cone, stack = set(), [o.name for o in g.output if o.type.tensor_type.elem_type == F32]
      while stack:
        i = prod.get(stack.pop())
        if i is None or i in in_cone:
          continue
        in_cone.add(i)
        stack.extend(nodes[i].input)
      reach, stack = set(seeds), list(seeds)
      while stack:
        i = stack.pop()
        for o in nodes[i].output:
          for j in users_of.get(o, []):
            if j not in reach:
              reach.add(j)
              stack.append(j)
      protected |= (reach & in_cone)
  def inside(idx): return idx in protected

  # 1) FLOAT initializers -> FLOAT16 unless every consumer is protected (cone weights stay f32)
  n_init = 0
  for i, init in enumerate(g.initializer):
    users = users_of.get(init.name, [])
    if init.data_type != F32 or (users and protected and all(j in protected for j in users)):
      continue
    g.initializer[i].CopyFrom(numpy_helper.from_array(numpy_helper.to_array(init).astype(np.float16), name=init.name))
    n_init += 1

  # 2) internal Cast(to=FLOAT) -> FLOAT16 outside the protection set
  n_cast = 0
  for i, node in enumerate(nodes):
    if node.op_type != "Cast" or inside(i):
      continue
    for attr in node.attribute:
      if attr.name == "to" and attr.i == F32:
        attr.i = F16
        n_cast += 1

  # effective output dtype per tensor after steps 1-2:
  #   Cast node -> its (possibly flipped) `to`; protected node -> stays original (f32 float);
  #   unprotected node with FLOAT-original output -> F16; non-float -> untouched.
  def eff(name):
    if name not in dt0 or dt0[name] not in (F16, F32):
      return dt0.get(name)
    i = prod.get(name)
    if i is None:
      return dt0[name]  # graph input: original dtype (consumers get edge casts)
    node = nodes[i]
    if node.op_type == "Cast":
      return next((a.i for a in node.attribute if a.name == "to"), dt0[name])
    return F32 if inside(i) else F16

  # 3) plan explicit casts for crossing edges: expectation of a consumer's FLOAT input is
  # F32 inside the protection set, F16 outside; Cast-consumers take whatever (their `to` wins).
  cast_out = {}  # (tensor, to_dt) -> casted tensor name
  def cast_name(name, to_dt): return f"{name}.__f{to_dt}"
  edge_casts = {}  # producer index (None=graph input) -> list of (src, to_dt)
  def need_edge(name, to_dt, prod_idx):
    if (name, to_dt) in cast_out:
      return cast_out[name, to_dt]
    new = cast_name(name, to_dt)
    cast_out[name, to_dt] = new
    edge_casts.setdefault(prod_idx, []).append((name, to_dt))
    return new

  edge_ren = {}  # consumer idx -> {pos: new name} (edge casts)
  src_ren = {}   # consumer idx -> {pos: new name} (graph-output tensor renames)
  for i, node in enumerate(nodes):
    if node.op_type == "Cast":
      continue
    exp = F32 if inside(i) else F16
    for k, name in enumerate(node.input):
      src = eff(name)
      if src not in (F16, F32) or src == exp:
        continue  # non-float, matching dtype, or producer Cast already emits what we need
      edge_ren.setdefault(i, {})[k] = need_edge(name, exp, prod.get(name))
  # graph-output wrappers: producer tensor (eff) vs declared output dtype
  out_wrap = [o.name for o in g.output
              if o.type.tensor_type.elem_type in (F16, F32) and eff(o.name) not in (None, o.type.tensor_type.elem_type)]

  # producer-tensor renaming when a graph output must be re-emitted by a cast at the tail:
  # rename producer's output to <name>__src, rewire ALL consumers, tail-cast back to name.
  tail = []
  for name in out_wrap:
    src_name = name + "__src"
    declared = dt0[name]
    p = prod.get(name)
    if p is not None:
      node = nodes[p]
      for k, oname in enumerate(node.output):
        if oname == name:
          node.output[k] = src_name
      for j, cnode in enumerate(nodes):
        if j == p:
          continue
        for k, iname in enumerate(cnode.input):
          if iname == name:
            src_ren.setdefault(j, {})[k] = src_name
    tail.append(helper.make_node("Cast", [src_name], [name], to=declared, name=name + f"__to{declared}"))

  # apply rewiring (edge casts first, then source renames; a pos never gets both: an edge cast
  # consumer points at a casted name produced from the ORIGINAL producer output, so src_ren
  # must not overwrite it -> apply src_ren only where edge_ren did not)
  for j, mapping in edge_ren.items():
    for k, new in mapping.items():
      nodes[j].input[k] = new
  for j, mapping in src_ren.items():
    for k, new in mapping.items():
      if j not in edge_ren or k not in edge_ren[j]:
        nodes[j].input[k] = new

  # 4) build final list: head casts (graph inputs) + [node, casts-after-producer...] + tail
  head_casts = [helper.make_node("Cast", [nm], [cast_name(nm, dt)], to=dt, name=f"{nm}.__to{dt}")
                for nm, dt in edge_casts.get(None, [])]
  final = list(head_casts)
  emitted = set()
  for i, node in enumerate(nodes):
    final.append(node)
    for nm, dt in edge_casts.get(i, []):
      if (nm, dt) not in emitted:
        emitted.add((nm, dt))
        final.append(helper.make_node("Cast", [nm], [cast_name(nm, dt)], to=dt, name=f"{nm}.__to{dt}"))
  final.extend(tail)

  del g.node[:]
  g.node.extend(final)
  del g.value_info[:]  # stale f32 dtypes would break downstream shape inference (conv2mm)
  onnx.save(model, path_out)
  n_edges = sum(len(v) for k, v in edge_casts.items() if k is not None)
  print(f"fp16 rewrite: {n_init} initializers, {n_cast} internal casts, "
        f"{len(head_casts)}+{n_edges} edge casts, {len(tail)} output wrappers, "
        f"protected nodes: {len(protected)}/{len(nodes)}")


if __name__ == "__main__":
  args = sys.argv[1:]
  protect, protect_ws, upstream_only = (), (), False
  if "--upstream-only" in args:
    upstream_only, args = True, [a for a in args if a != "--upstream-only"]
  for flag in ("--protect", "--protect-ws"):
    if flag in args:
      k = args.index(flag)
      rest = args[k + 1:]
      stop = next((i for i, a in enumerate(rest) if a.startswith("--")), len(rest))
      if flag == "--protect":
        protect = tuple(rest[:stop])
      else:
        protect_ws = tuple(rest[:stop])
      args = args[:k] + rest[stop:]
  main(args[0], args[1], protect, protect_ws, upstream_only)
