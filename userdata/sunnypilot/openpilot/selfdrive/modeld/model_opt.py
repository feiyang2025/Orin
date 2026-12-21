"""Opt-in ONNX op rewrites for the modeld compile path.

Nothing here runs unless a model asks for it: the default compile path stays
numerically identical to the ONNX graph for every model. A model opts in through
its registry entry (`model_registry.COMPILE_OVERRIDES`), which also picks the
tinygrad backend the pkl is compiled for.

Rewrites (pass the name to `patched_ops`):

  conv2mm      patchify (kernel == stride, no pad) and 1x1 convs become matmuls.
               tinygrad's OpenCL/ROCm conv schedule is far from the tensor-core
               rate on these shapes; as a matmul it reaches ~1.6 TFLOPS.
  merge-heads  fold the supercombo output-head GEMMs that read the same pooled
               state into one GEMM (see _HeadMerge).
  half-acc     MatMul/Gemm accumulate in fp16 instead of fp32. On RDNA3 the
               packed f16 MMA is ~1.9x the fp32-accumulate path. Accuracy against
               the CL fp32 baseline: mean abs error 1.6e-2 (vs 7.5e-3 for fp32
               accumulate), output correlation 0.99992.
  fp16-io      Feed the graph its declared fp16 inputs instead of fp32. Handled by
               compile_modeld, not an op rewrite: with fp32 buffers every
               activation is upcast, and tinygrad only reaches the RDNA3 tensor
               cores when the matmul operands are fp16 (measured 4-5x on this
               model's GEMM shapes). LayerNorm upcasts to fp32 internally, so the
               accuracy cost over half-acc alone is small: mean abs error 1.7e-2
               (was 1.6e-2), output correlation 0.99988 (was 0.99992).
  local-n2     tinygrad schedule knob (TC_LOCAL_N=2), not an op rewrite: RDNA3
               measures local N=2 faster than the heuristic's 4 on thin-M GEMMs.
  cat-contig   materialize the inputs of the final output Concat. Fused into one
               kernel, every lazy head (the 4-element action/pose dot products)
               is recomputed for all 18452 output positions, WHERE-masked:
               3.9 ms of a 45 ms run.
  gather-contig materialize small Gather outputs (the desire one-hot grids) before
               they are inlined into a GEMM, where their bounds-checked scalar
               masked loads run for every K step.
  feat-precast materialize the new feature frame (fp32->fp16 cast) into its own
               kernel BEFORE the recurrent queue shift. Fused instead, the cast
               makes the 4 MB shift copy read the fp32 packed-npy param and
               masked-add it, forcing 4 scalar 16-bit accesses per thread
               (0.79 ms); a pre-casted fp16 frame lets the copy use half4
               lanes (0.17 ms). ~0.6 ms/frame on RDNA3.
   ln-onesum   LayerNorm with both statistics (sum x, sum x^2) coming out of ONE
                stack+reduce kernel instead of the stock two separate reduces
                (3 kernels per LN -> 2). BigVIEW has 120 LayerNorms: 685 -> 569
                kernels, -0.7 ms device time. The E[x^2]-mean^2 form is safe
                here because the stash stays fp32 and the feature dims are
                <= 2048; verified against onnxruntime on the full stateful
                stream. Wall-neutral on the NV backend so far (submit pacing,
                see dw-unroll note) but off the critical path on weaker GPUs.
   dw-unroll   depthwise k x k convs (groups == channels) as k*k shifted
                multiply-add slices. The stock grouped-conv lowering is a
                k*k-deep reduce kernel nothing can fuse into (BigVIEW: 48 of
                them, mostly 7x7 at a few GFLOPS). NOTE: on the NV backend this
                cuts device time (-0.5 ms) but LENGTHENS wall (+7.6 ms) - the
                wide lazy fan-out is re-evaluated by every consumer branch, and
                batched-QMD submit pacing rewards it badly. Keep it switched off
                there; revisit only on backends with cheap in-register fusion.
"""

import functools
import math

from tinygrad.dtype import dtypes
from tinygrad.nn.onnx import onnx_ops
from tinygrad.tensor import Tensor

OPTS = ('conv2mm', 'merge-heads', 'half-acc', 'fp16-io', 'local-n2', 'thin-tile', 'cat-contig', 'gather-contig',
        'feat-precast', 'ln-onesum', 'dw-unroll')
# 'local-n2' and 'thin-tile' are not op rewrites: they pin tinygrad's tensor-core heuristic
# (codegen/opt/heuristic.py) for RDNA3. local-n2 -> local N=2; thin-tile -> 2x2 per-thread tiles
# for GEMMs whose output is too small to fill the GPU. See TC_LOCAL_N / TC_THIN_UPCAST.
# 'feat-precast' is not an op rewrite either: it changes how the feature queue shift
# is fed (see compile_modeld.make_run_policy).


def opt_conv(X: Tensor, W: Tensor, B: Tensor | None = None, auto_pad="NOTSET", dilations=1, group: int = 1,
             kernel_shape=None, pads=0, strides=1, fp32_accum=False):
  """Non-overlapping patchify convs (kernel == stride, no padding) and 1x1 convs as matmuls.

  fp32_accum keeps the matmul accumulator in fp32 and casts the result back to the
  conv's input dtype.  The stateful exports are sensitive to fp16 accumulation
  (the policy drifts by meters); the old supercombo can keep the faster fp16 path.
  """
  acc_dtype = dtypes.float if fp32_accum else dtypes.half
  orig_conv = onnx_ops["Conv"]
  ks = list(kernel_shape or W.shape[2:])
  st = list(strides) if isinstance(strides, (list, tuple)) else [strides] * len(ks)
  dl = list(dilations) if isinstance(dilations, (list, tuple)) else [dilations] * len(ks)
  pd = list(pads) if isinstance(pads, (list, tuple)) else [pads] * 2 * len(ks)
  if group == 1 and all(d == 1 for d in dl) and auto_pad == "NOTSET" and all(p == 0 for p in pd):
    if ks == st:  # patchify: non-overlapping windows -> pure reshape + matmul
      n, c, h, w = X.shape
      kh, kw = ks
      if h % kh == 0 and w % kw == 0:
        # Some exports feed a permuted (channels-last) tensor into these convs;
        # reshape would otherwise reinterpret the underlying buffer in the
        # wrong order and corrupt every later activation.
        X = X.contiguous()
        patches = X.reshape(n, c, h // kh, kh, w // kw, kw).permute(0, 2, 4, 1, 3, 5).flatten(3)
        out = patches.matmul(W.reshape(W.shape[0], -1).permute(1, 0), dtype=acc_dtype)  # (n, h', w', K)
        out = out.permute(0, 3, 1, 2)
        if B is not None:
          out = out + B.reshape(1, -1, 1, 1)
        return out.cast(X.dtype)
    if ks == [1, 1]:  # 1x1 -> matmul over channels
      n, c, h, w = X.shape
      X = X.contiguous()
      xr = X.permute(0, 2, 3, 1)
      out = xr.matmul(W.reshape(W.shape[0], -1).permute(1, 0), dtype=acc_dtype).permute(0, 3, 1, 2)
      if B is not None:
        out = out + B.reshape(1, -1, 1, 1)
      return out.cast(X.dtype)
  return orig_conv(X, W, B, auto_pad=auto_pad, dilations=dilations, group=group,
                   kernel_shape=kernel_shape, pads=pads, strides=strides)


def half_matmul(a: Tensor, b: Tensor):
  return a.matmul(b, dtype=dtypes.half)


def half_gemm(A: Tensor, B: Tensor, C: Tensor | None = None, alpha: float = 1.0, beta: float = 1.0,
              transA: int = 0, transB: int = 0, broadcast: int = 0):
  ret = alpha * (A.transpose(transA).matmul(B.transpose(transB), dtype=dtypes.half))
  if C is not None:
    ret = ret + beta * (C if broadcast == 0 else C.reshape([-1 if i < len(C.shape) else 1 for i in range(ret.ndim)][::-1]))
  return ret


def gather_contig(x: Tensor, indices: Tensor | list[int] | int, axis: int = 0):
  """Materialize small Gather outputs. A lazy gather inlined into a GEMM turns every
  K step of that GEMM into bounds-checked scalar masked loads of the gathered tensor
  (the desire one-hot grids: 0.87 ms for a 0.9 MMAC matmul)."""
  ret = onnx_ops['Gather'](x, indices, axis)
  return ret.contiguous() if ret.numel() <= 8192 else ret


def ln_onesum(x: Tensor, scale: Tensor, bias: Tensor | None = None, axis: int = -1,
              epsilon: float = 1e-05, stash_type: int = 1):
  """LayerNorm with the two statistics reduces merged into ONE kernel.

  The stock onnx impl computes mean and variance with two separate full-axis reduces
  (3 kernels per LN on NV: r_mean, r_var, E_apply). Here sum(x) and sum(x*x) come out
  of a single stack+reduce, so the LN costs 2 kernels (stats, apply). Numerically this
  is the textbook E[x^2]-mean^2 form - acceptable because the stash stays fp32 and the
  LN feature dims are <= 2048; verified against onnxruntime on the full stateful
  stream (all output slices cos >= 0.999996 with it enabled)."""
  assert stash_type == 1, "only float32 is supported"
  axis_i = axis if axis >= 0 else x.ndim + axis
  x32 = x.cast(dtypes.float)
  folded = math.prod(x32.shape[axis_i:])
  xr = x32.reshape(*x32.shape[:axis_i], -1, folded) if axis_i < x32.ndim - 1 else x32
  stats = Tensor.stack(xr, xr * xr, dim=-2).sum(axis=-1, keepdim=True)  # (..., 2, 1): sum x, sum x^2
  s1 = stats[..., 0, :]
  s2 = stats[..., 1, :]
  mean = (s1 / folded).reshape(*[1 if i >= axis_i else s for i, s in enumerate(x.shape)])
  var = (s2 / folded - (s1 / folded) * (s1 / folded)).reshape(*mean.shape)
  inv_std = (var + epsilon).rsqrt()
  ret = (x32 - mean) * inv_std
  if x.dtype != dtypes.float:
    ret = ret.cast(x.dtype)
  ret = ret * scale
  return ((ret + bias) if bias is not None else ret), mean, inv_std


def dw_unroll(X: Tensor, W: Tensor, B: Tensor | None = None, auto_pad="NOTSET", dilations=1, group: int = 1,
              kernel_shape=None, pads=0, strides=1, **kwargs):
  """Depthwise k x k convs (groups == channels) as k*k shifted multiply-adds.

  tinygrad lowers a grouped conv to one reduce kernel per output tile (7x7 = 49-deep
  reduce at a few GFLOPS) that nothing else can fuse into. As elementwise shifted
  slices the whole conv folds into whatever kernel reads/writes it (LN, gelu, bias),
  which is what the GPU wants for these bandwidth-bound shapes. Falls back to the
  stock path for anything outside stride-1 / dilation-1 / 2D / channelwise."""
  fallback = onnx_ops["Conv"]
  nd = W.ndim - 2
  ks = tuple(kernel_shape or W.shape[2:])
  st = tuple(strides) if isinstance(strides, (list, tuple)) else (strides,) * nd
  dl = tuple(dilations) if isinstance(dilations, (list, tuple)) else (dilations,) * nd
  pd = list(pads) if isinstance(pads, (list, tuple)) else [pads] * (2 * nd)
  if not (nd == 2 and group > 1 and group == W.shape[0] and group == X.shape[1]
          and st == (1, 1) and dl == (1, 1) and len(ks) == 2 and ks[0] == ks[1] and ks[0] ** 2 <= 121):
    return fallback(X, W, B, auto_pad=auto_pad, dilations=dilations, group=group,
                    kernel_shape=kernel_shape, pads=pads, strides=strides, **kwargs)
  kh, kw = ks
  pt, pl, pb, pr = pd[0], pd[1], pd[2 + 2 * (nd - 2)], pd[3 + 2 * (nd - 2)]  # [t, l, b, r]
  h, w = X.shape[2] + pt + pb - kh + 1, X.shape[3] + pl + pr - kw + 1
  xp = X.pad(((0, 0), (0, 0), (pt, pb), (pl, pr)))
  Wc = W.reshape(W.shape[0], kh, kw)
  acc = None
  for i in range(kh):
    for j in range(kw):
      w_ij = Wc[:, i, j].reshape(1, W.shape[0], 1, 1)
      term = xp[:, :, i:i + h, j:j + w] * w_ij
      acc = term if acc is None else acc + term
  if B is not None:
    acc = acc + B.reshape(1, -1, 1, 1)
  return acc


def _head_merge_ops(gemm_impl):
  """The supercombo's model-output Concat (13 head GEMMs + hidden-state flatten + gathers, 18452 elements)
  fuses every head into one kernel, so each output element evaluates *every* head's dot product
  (WHERE-masked): 24x redundant work, 26 GFLOPS, 9.4 ms of a 55 ms run. Graph-level barriers cannot
  fix it - tinygrad's JIT devirtualizes through them - so it has to be algebraic: heads that read the
  same pooled (1,K) state share one GEMM, and an element then costs one dot per group.

  Returns the replacement Gemm/Mul/Concat impls. They have to be plain functions, OnnxRunner._select_op
  only accepts a function or an opset->function dict for an op."""
  orig_mul, orig_concat = onnx_ops["Mul"], onnx_ops["Concat"]
  heads: dict[int, dict] = {}  # id(concat input tensor) -> the head GEMM that produced it

  def _is_head(A, B, C) -> bool:
    """The model-output heads: Gemm((1,K), (N,K), (N,)) reading a pooled state."""
    return C is not None and len(A.shape) == 2 and A.shape[0] == 1 and len(B.shape) == 2 and B.shape[1] == A.shape[1] \
      and 0 < B.shape[0] <= 1024

  def gemm(A, B, C=None, alpha=1.0, beta=1.0, transA=0, transB=0, broadcast=0):
    ret = gemm_impl(A, B, C, alpha, beta, transA, transB, broadcast)
    if _is_head(A, B, C):
      heads[id(ret)] = {'t': ret, 'A': A, 'B': B, 'C': C, 'flags': (alpha, beta, transA, transB, broadcast),
                        'scale': None}
    return ret

  def mul(a, b):
    ret = orig_mul(a, b)
    for t, o in ((a, b), (b, a)):
      if (h := heads.get(id(t))) is not None and o.numel() == t.numel() and o.numel() <= 1024:
        heads[id(ret)] = {**h, 't': ret, 'scale': o}
        break
    return ret

  def concat(*tensors, axis=0):
    if len(tensors) >= 8:
      hs = [heads.get(id(t)) for t in tensors]
      matched = [h for h in hs if h is not None]
      groups: dict[int, list[int]] = {}
      for i, h in enumerate(hs):
        if h is not None and len(h['A'].shape) == 2 and h['A'].shape[0] == 1:
          groups.setdefault(id(h['A']), []).append(i)
      # merging assumes every head shares one GEMM config; the fp32/fp16 accum choice is uniform already
      if len(matched) >= 8 and len({h['flags'] for h in matched}) == 1:
        out = list(tensors)
        for _, idxs in groups.items():
          if len(idxs) < 2:
            continue
          g = [hs[i] for i in idxs]
          A, flags = g[0]['A'], g[0]['flags']
          W = functools.reduce(lambda x, y: x.cat(y, dim=0), [h['B'] for h in g])
          bias = functools.reduce(lambda x, y: x.cat(y, dim=0), [h['C'] for h in g])
          Y = gemm_impl(A, W, bias, *flags)
          off = 0
          for i in idxs:
            n = hs[i]['B'].shape[0]
            sl = Y[:, off:off + n]
            off += n
            out[i] = sl if hs[i]['scale'] is None else sl * hs[i]['scale']
        tensors = tuple(out)
    return orig_concat(*tensors, axis=axis)

  return gemm, mul, concat


def get_optimized_ops(opts: list[str] | tuple[str, ...], conv_fp32_accum: bool = False) -> dict | None:
  """ONNX op table with the requested rewrites installed, for OnnxRunner.onnx_ops.
  Returns None when nothing is requested, so the runner keeps tinygrad's defaults."""
  unknown = set(opts) - set(OPTS)
  if unknown:
    raise ValueError(f"unknown modeld compile opt(s): {sorted(unknown)}; valid: {list(OPTS)}")
  if not opts:
    return None

  ops, gemm_impl = dict(onnx_ops), onnx_ops["Gemm"]
  if 'conv2mm' in opts:
    def conv_impl(*args, **kwargs):
      return opt_conv(*args, fp32_accum=conv_fp32_accum, **kwargs)
    ops['Conv'] = conv_impl
  if 'half-acc' in opts:
    ops['MatMul'] = half_matmul
    gemm_impl = half_gemm
  if 'gather-contig' in opts:
    ops['Gather'] = gather_contig
  if 'merge-heads' in opts:
    ops['Gemm'], ops['Mul'], ops['Concat'] = _head_merge_ops(gemm_impl)
  if 'cat-contig' in opts:
    # the final Concat (15 inputs, the graph output) fuses into a single kernel, so any lazy
    # head in it - the tiny dot products behind action/pose/... - is recomputed for all 18452
    # output positions, masked to zero. 3.9 ms of waste. contiguous() is a no-op for inputs
    # that already have buffer identity, so only the lazy heads get their own (tiny) kernels.
    # the >=8 input gate keeps the 2-input mid-graph concats untouched.
    base_concat = ops['Concat']
    def cat_contig(*xs, axis=0):
      return base_concat(*[x.contiguous() for x in xs] if len(xs) >= 8 else xs, axis=axis)
    ops['Concat'] = cat_contig
  if 'ln-onesum' in opts:
    ops['LayerNormalization'] = ln_onesum
  if 'dw-unroll' in opts:
    # wrap whatever Conv table is current so it composes with conv2mm (the depthwise test
    # fires first, everything else delegates)
    prev_conv = ops['Conv']
    def dw_impl(*args, **kwargs):
      X, W = args[0], args[1]
      group = kwargs.get('group', args[5] if len(args) > 5 else 1)
      if group > 1 and W.ndim == 4 and group == W.shape[0] == X.shape[1]:
        return dw_unroll(*args, **kwargs)
      return prev_conv(*args, **kwargs)
    ops['Conv'] = dw_impl
  return ops
