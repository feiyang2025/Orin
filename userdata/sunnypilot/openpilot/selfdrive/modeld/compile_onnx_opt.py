#!/usr/bin/env python3
"""examples/openpilot/compile_onnx.py with opt-in ONNX op rewrites (model_opt.py).

Adds --opt (repeatable) and --conv-fp32-accum on top of the stock compiler's
arguments and installs the requested rewrite table on every OnnxRunner before
the graph is traced.  The stock script is executed unmodified through runpy,
so the tinygrad submodule stays untouched.

usage: DEV=NV python3 compile_onnx_opt.py in.onnx out.pkl --out-of-band \
           --opt conv2mm --opt merge-heads --opt cat-contig --opt gather-contig --conv-fp32-accum
"""
import argparse
import os
import runpy
import sys

parser = argparse.ArgumentParser(add_help=False)
parser.add_argument('--opt', action='append', default=[],
                    help="opt-in ONNX op rewrite (see model_opt.py), repeatable")
parser.add_argument('--conv-fp32-accum', action='store_true',
                    help="conv2mm: accumulate in fp32 (required for stateful models)")
args, rest = parser.parse_known_args()

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
  sys.path.insert(0, REPO_ROOT)

from openpilot.selfdrive.modeld.model_opt import get_optimized_ops  # noqa: E402

if (ops := get_optimized_ops(args.opt, conv_fp32_accum=args.conv_fp32_accum)) is not None:
  from tinygrad.nn.onnx import OnnxRunner
  _init = OnnxRunner.__init__
  def _patched_init(self, *a, **k):
    _init(self, *a, **k)
    self.onnx_ops = ops
  OnnxRunner.__init__ = _patched_init
  print(f"compile_onnx_opt: installed ops {sorted(args.opt)} (conv fp32 accum: {args.conv_fp32_accum})")

target = os.path.join(os.environ.get('TINYGRAD_PATH', 'tinygrad_repo'), 'examples', 'openpilot', 'compile_onnx.py')
sys.argv = [target, *rest]
runpy.run_path(target, run_name='__main__')
