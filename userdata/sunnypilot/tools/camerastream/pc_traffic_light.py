#!/usr/bin/env python3
"""
PC-side single-model road vision.

One ONNX (traffic_light_cn.onnx) produces everything:
  * traffic lights  -> UDP "DETECT" to carrot_serv (same protocol as the phone)
  * speed-limit signs -> memory params VisionSpeedLimit* consumed by the
    speed_limit_resolver (longitudinal control, same params the retired
    external-model daemon used) + UDP "SPEEDLIMIT" to carrot_man.
  * end-of-limit signs (解除限速) -> UDP "SPEEDLIMITEND" to carrot_serv; the
    previous cached limit is restored, or the params are cleared when there
    was no earlier limit.
  * warning signs (施工/连续弯路/易滑/铁路道口) -> UDP "SIGN" to carrot_serv.
    Advisory only: nothing here touches longitudinal control.
  * supplementary plates (辅路/匝道/掉头) are separate classes attached to the
    limit box above them; they only apply when carrot-man navigation's
    immediate upcoming maneuver matches that carriageway within 1 km. `主路`
    (`MAIN`) is still accepted as an alias for forward compatibility, but the
    model does not predict it: a main-road limit sign normally carries no plate.

The shipped asset is the 30-class extension; the decoder reads class *names*, so
a future retrain of the same layout (see traffic_light_tools/train_extend/) is
understood without any change here. Unknown names are dropped.

Frames come from VisionIPC shared memory (preferred) or roadEncodeData ZMQ.
"""
import argparse
import ast
import json
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

# openpilot infra
import openpilot.cereal.messaging as messaging
from openpilot.common.params import Params

# ── Model ──────────────────────────────────────────────────────────
CLASS_NAMES = {
    0: "Green Light",
    1: "Green Light",
    2: "Red Light",
    3: "Red Left",
    4: "Yellow Light",
    5: "Green Left",
    6: "Red Yellow",
}

DETECT_MAP = {
    0: ("Green Light",  False),
    1: ("Green Light",  False),
    2: ("Red Light",    False),
    3: ("Left turn",    True),    # RED_LEFT → left turn
    4: ("Yellow Light", False),
    5: ("Left turn",    True),    # GREEN_LEFT → left turn
    6: ("Red Light",    False),
}

# Labels that mean "a lit traffic signal" for the carrot_serv protocol. Anything
# else the model can output (speed limits, stop signs, ...) must not be sent as a
# detection, otherwise a mixed detector reports road signs as traffic lights.
LIGHT_LABELS = {"Green Light", "Red Light", "Yellow Light", "Left turn"}

# Ultralytics exports bake a fixed square input into the graph, so the accepted
# size has to be discovered when the `onnx` package is not installed.
INPUT_SIZE_CANDIDATES = (640, 512, 960, 416, 1280, 1024, 320, 256)

# ── The single detector ──────────────────────────────────────────────
# One ONNX does everything: traffic lights AND Chinese road signs. There is
# deliberately no second model — earlier builds carried YOLO-World, best.onnx
# and speed_limit_vision.onnx selectable from the UI, and every road test showed
# the extra models were pure cost (wrong on Chinese roads, double CPU, double
# maintenance). traffic_light_cn.onnx (yolo11n @1280, 11.2 MB, 30 classes:
# red/yellow/green/off/wait_on + 17 Chinese speed limits + end-of-limit + four
# warning signs + three supplementary plates, run extend30_1108_0835) replaced
# all of them: the class-name
# decoder below drives the VisionSpeedLimit params and warning/UDP channels.
# Swapping in a retrain with the same class names is the only step (train_extend/).
# --model remains as a developer override only.
_ASSET_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir,
                                          "openpilot", "sunnypilot", "assets", "vision_models"))
MODEL_ONNX = os.path.join(_ASSET_DIR, "traffic_light_cn.onnx")

# 0.30 trades 0.3% light recall for 3x fewer false positives vs 0.20
# (0.01 vs 0.03 per frame on held-out frames) - the FP rate is what real-road
# testing complained about, so the shipped default is the stricter one.
MODEL_CONF = 0.30

# Speed signs need a little more evidence than traffic lights. The detector's
# light classes are well separated, while a distant limit sign can be confused
# with a nearby piece of road furniture. This is a *publisher* gate, not a model
# gate: low-confidence sign boxes still reach the snapshot folder for retraining.
SIGN_CONF_MIN = 0.40

# When two different limit classes claim the same physical box with similar
# confidence, the model is guessing (e.g. a 30 sign reported as both 80 and 60).
# Dropping both is safer than letting the higher one become a confirmed limit;
# the publisher keeps the previously confirmed value instead.
SIGN_AMBIGUITY_IOU = 0.50
SIGN_AMBIGUITY_CONF_DELTA = 0.20

# The sign classes are the Chinese speed-limit signs ("Speed Limit 60" and
# friends in TT100K naming). The number is the signed km/h value consumers
# (speed_limit_resolver via VisionSpeedLimit params, carrot_man over UDP) need.
SIGN_RE = re.compile(r"speed\s*limit\s*(\d+)", re.IGNORECASE)

# "Speed Limit End" (解除限速) is its own class: consumers drop the current
# vision limit once it is confirmed, then restore the value cached before it.
END_RE = re.compile(r"speed\s*limit\s*(?:end|lifted|cancel)", re.IGNORECASE)

# Warning signs the extended model emits (train_extend/class_map.json keeps the
# training names in sync). Names are matched case-insensitively; anything the
# model emits that is not listed here is ignored, so adding a training class
# without a consumer is harmless.
WARNING_NAMES = {
    "construction": "CONSTRUCTION",
    "continuous curves": "CURVES",
    "slippery": "SLIPPERY",
    "railway crossing": "RAILWAY",
}

# Supplementary plates ("辅路" / "匝道" / "掉头" ...) are their own classes, not
# extra speed-limit classes. The sign image itself cannot tell a main-road 40
# from a ramp 40 - only the plate next to it can - and one value class per
# context would fragment the training data and break the value decoder. The
# runtime associates the plate box to the limit box instead (see
# `attach_sign_contexts`), so a 40 stays class "Speed Limit 40" and the plate
# says which carriageway it belongs to.
#
# The three plate contexts mean "this limit does not apply to the carriageway
# the car is on unless map/navigation agrees". `主路`/`MAIN` is kept only as a
# forward-compatibility alias - the trained model has no MAIN class, because a
# main-road limit sign normally carries no plate and a 辅路 -> 主路 misread
# would silently drop the maneuver gate below.
CONTEXT_NAMES = {
    "main road": "MAIN", "mainline": "MAIN", "主路": "MAIN",
    "side road": "SIDE_ROAD", "service road": "SIDE_ROAD",
    "frontage road": "SIDE_ROAD", "辅路": "SIDE_ROAD", "辅道": "SIDE_ROAD",
    "ramp": "RAMP", "on ramp": "RAMP", "off ramp": "RAMP",
    "slip road": "RAMP", "匝道": "RAMP", "上匝道": "RAMP", "下匝道": "RAMP",
    "u turn": "UTURN", "uturn": "UTURN", "掉头": "UTURN", "调头": "UTURN",
}
NON_MAIN_CONTEXTS = frozenset({"SIDE_ROAD", "RAMP", "UTURN"})


def _normalize_class_name(name: str) -> str:
    """Lower-case and collapse separators so `U-Turn`/`u_turn`/`u turn` match."""
    return " ".join(name.strip().lower().replace("_", " ").replace("-", " ").split())


def parse_sign_classes(names: dict[int, str], num_classes: int, light_ids) -> tuple[dict, set, dict, dict]:
    """Split the non-light classes into speed-limit / end / context / warning.

    A class means something only because of its *name*; anything unrecognised is
    dropped, so a retrained model can add classes without breaking the decoder.
    Context classes are supplementary plates, not limits: the shipped 30-class
    model carries 辅路/匝道/掉头 (27..29), and they are decoded here with no
    special case.
    """
    sign_ids, end_ids, warning_ids, context_ids = {}, set(), {}, {}
    for i in range(num_classes):
        if i in light_ids:
            continue
        name = names.get(i, "")
        m = SIGN_RE.search(name)
        if m:
            sign_ids[i] = int(m.group(1))
            continue
        if END_RE.search(name):
            end_ids.add(i)
            continue
        normalized = _normalize_class_name(name)
        context = CONTEXT_NAMES.get(normalized)
        if context:
            context_ids[i] = context
            continue
        code = WARNING_NAMES.get(normalized)
        if code:
            warning_ids[i] = code
    return sign_ids, end_ids, warning_ids, context_ids


def _box_iou(a: dict, b: dict) -> float:
  """IoU of two decoded boxes (pixel coordinates)."""
  x1 = max(a["x1"], b["x1"])
  y1 = max(a["y1"], b["y1"])
  x2 = min(a["x2"], b["x2"])
  y2 = min(a["y2"], b["y2"])
  intersection = max(0, x2 - x1) * max(0, y2 - y1)
  if intersection <= 0:
    return 0.0
  area_a = max(0, a["x2"] - a["x1"]) * max(0, a["y2"] - a["y1"])
  area_b = max(0, b["x2"] - b["x1"]) * max(0, b["y2"] - b["y1"])
  union = area_a + area_b - intersection
  return intersection / union if union > 0 else 0.0


def drop_ambiguous_signs(signs: list[dict]) -> list[dict]:
  """Drop overlapping speed-limit classes whose confidences are too close.

  Class-aware NMS deliberately keeps, say, a 60 and an 80 box on the same sign.
  That is useful for the snapshot writer, but not for control: the model is
  telling us it cannot read the number. Keep both boxes only when one class is
  clearly ahead; otherwise let the temporal publisher hold the old limit.
  """
  ambiguous: set[int] = set()
  for i, sign in enumerate(signs):
    for j in range(i + 1, len(signs)):
      other = signs[j]
      if sign["value"] == other["value"]:
        continue
      if abs(sign["conf"] - other["conf"]) >= SIGN_AMBIGUITY_CONF_DELTA:
        continue
      if _box_iou(sign, other) >= SIGN_AMBIGUITY_IOU:
        ambiguous.add(i)
        ambiguous.add(j)
  if not ambiguous:
    return signs
  return [sign for i, sign in enumerate(signs) if i not in ambiguous]


# A supplementary plate is mounted directly under its sign, usually a little
# narrower. The association only needs to answer "is this plate part of that
# sign?" - it never reads the plate text, so it stays cheap and language-neutral.
PLATE_X_OVERLAP_RATIO = 0.35   # overlap of the narrower box
PLATE_MAX_GAP_RATIO = 2.5      # vertical gap, in sign heights
PLATE_MAX_OVERLAP_RATIO = 0.5  # how far the plate may rise into the sign


def _overlap_1d(a1, a2, b1, b2):
  return max(0.0, min(a2, b2) - max(a1, b1))


def plate_belongs_to_sign(sign: dict, plate: dict) -> bool:
  """True when a plate box sits under (or slightly over) a sign box."""
  sign_w = max(1.0, sign["x2"] - sign["x1"])
  sign_h = max(1.0, sign["y2"] - sign["y1"])
  plate_w = max(1.0, plate["x2"] - plate["x1"])
  if _overlap_1d(sign["x1"], sign["x2"], plate["x1"], plate["x2"]) / min(sign_w, plate_w) < PLATE_X_OVERLAP_RATIO:
    return False
  # Negative gap = the boxes overlap vertically (a tight plate); positive gap =
  # the plate hangs below the sign. Anything far above/below is another sign.
  gap = plate["y1"] - sign["y2"]
  return -PLATE_MAX_OVERLAP_RATIO * sign_h <= gap <= PLATE_MAX_GAP_RATIO * sign_h


def attach_sign_contexts(signs: list[dict], plates: list[dict]) -> list[dict]:
  """Tag each limit sign with the code of its closest matching plate.

  The best (highest-confidence) attached plate wins. Signs without a plate are
  left untouched, so a model that ships no context classes behaves exactly as
  before. All boxes keep their own class ids for the snapshot writer.
  """
  for sign in signs:
    best = None
    for plate in plates:
      if not plate_belongs_to_sign(sign, plate):
        continue
      if best is None or plate["conf"] > best["conf"]:
        best = plate
    if best is not None:
      sign["context"] = best["code"]
      sign["context_conf"] = best["conf"]
      sign["context_class_id"] = best["class_id"]
  return signs


def _scan_onnx_class_names(model_path: str) -> dict[int, str]:
    """Recover Ultralytics' class table without the onnx package.

    The names are stored in metadata_props as a plain Python-dict string, which
    sits after the graph in the file, so it can be read out of the raw bytes. This
    only ever fills in what `import onnx` would have given; anything malformed is
    ignored and the caller then refuses to guess class meanings.
    """
    try:
        with open(model_path, "rb") as f:
            blob = f.read()
    except OSError:
        return {}

    for anchor in (blob.rfind(b"names"), blob.rfind(b"{0:")):
        if anchor < 0:
            continue
        start = blob.find(b"{", anchor)
        end = blob.find(b"}", start)
        if start < 0 or end < 0 or end - start > 16384:
            continue
        try:
            parsed = ast.literal_eval(blob[start:end + 1].decode("utf-8", "ignore"))
        except (ValueError, SyntaxError):
            continue
        if (isinstance(parsed, dict) and len(parsed) > 1 and
                all(isinstance(k, int) and isinstance(v, str) for k, v in parsed.items())):
            return {int(k): str(v) for k, v in parsed.items()}
    return {}


# ── ONNX traffic-light model (OpenCV DNN, no torch/ultralytics) ─────
class OnnxTrafficLightModel:
    """YOLOv8 traffic-light ONNX model with colour/arrow classes.

    The class table, the baked input size and the emitted class count are all read
    from the model itself, so any raw-head Ultralytics detector can be dropped in
    with --model. The onnx package is optional: without it the class table is
    recovered from the model bytes and the input size is discovered by probing.
    """

    def __init__(self, model_path: str, imgsz: int | None = None):
        self.model_path = model_path
        self.net = cv2.dnn.readNetFromONNX(model_path)
        self.names = dict(CLASS_NAMES)
        self.names_from_model = False
        self.imgsz = int(imgsz or 512)
        requested_imgsz = self.imgsz
        declared_classes = 0

        try:
            import onnx
            m = onnx.load(model_path, load_external_data=False)
            for prop in m.metadata_props:
                if prop.key == "names":
                    parsed = ast.literal_eval(prop.value)
                    if isinstance(parsed, dict):
                        self.names = {int(k): str(v) for k, v in parsed.items()}
                        self.names_from_model = True
            dims = m.graph.input[0].type.tensor_type.shape.dim
            if len(dims) >= 4 and dims[2].dim_value > 0:
                self.imgsz = int(dims[2].dim_value)
            if m.graph.output:
                widths = [d.dim_value - 4 for d in m.graph.output[0].type.tensor_type.shape.dim
                          if d.dim_value > 4]
                if len(set(widths)) == 1:
                    declared_classes = widths[0]
        except Exception:
            pass

        if not self.names_from_model:
            scanned = _scan_onnx_class_names(model_path)
            if scanned:
                self.names = scanned
                self.names_from_model = True
                print("[tl] class names recovered from model bytes (onnx package not installed)")

        if self.imgsz != requested_imgsz:
            print(f"[tl] input size from model: {self.imgsz} (CLI --imgsz {requested_imgsz} ignored)")

        self.transposed = True
        self.num_classes = declared_classes
        if not self.num_classes:
            self.imgsz, self.transposed, self.num_classes = self._probe_contract(self.imgsz)

        if not self.names_from_model and self.num_classes != len(self.names):
            raise SystemExit(f"[tl] {model_path}: {self.num_classes} classes, built-in table has {len(self.names)}; install onnx")

        self.names = {i: self.names.get(i, f"class {i}") for i in range(self.num_classes)}
        self.light_ids = {i for i in range(self.num_classes)
                          if self._label_for_class(i, self.names[i])[0] in LIGHT_LABELS}
        self.sign_ids, self.end_ids, self.warning_ids, self.context_ids = parse_sign_classes(
            self.names, self.num_classes, self.light_ids)
        print(f"[tl] ONNX model: {model_path} imgsz={self.imgsz} classes={self.num_classes} names={self.names}")
        light_names = ", ".join(self.names[i] for i in sorted(self.light_ids))
        print(f"[tl] classes read as traffic lights: [{light_names}]")
        sign_names = ", ".join(f"{self.names[i]}={v}" for i, v in sorted(self.sign_ids.items()))
        print(f"[tl] classes read as speed signs: [{sign_names}]")
        if self.end_ids:
            print(f"[tl] classes read as end-of-limit: "
                  f"[{', '.join(self.names[i] for i in sorted(self.end_ids))}]")
        if self.context_ids:
            print(f"[tl] classes read as road context plates: "
                  f"[{', '.join(f'{self.names[i]}={c}' for i, c in sorted(self.context_ids.items()))}]")
        if self.warning_ids:
            print(f"[tl] classes read as warning signs: "
                  f"[{', '.join(f'{self.names[i]}={c}' for i, c in sorted(self.warning_ids.items()))}]")
        if not self.light_ids:
            print("[tl] WARNING: no model class maps to a traffic light - check --model")
        self._trt_enabled = True
        self._trt_last_try = 0.0
        self._trt_sock = None
        self._trt_mm = None
        self._trt_in = None
        self._trt_out = None
        self._trt_in_view = None
        self._trt_out_view = None
        self.backend_name = "opencv-dnn"
        self._try_connect_trt()

    def _close_trt(self) -> None:
        self._trt_in_view = None
        self._trt_out_view = None
        if getattr(self, "_trt_sock", None) is not None:
            try:
                self._trt_sock.close()
            except Exception:
                pass
            self._trt_sock = None
        if getattr(self, "_trt_mm", None) is not None:
            try:
                self._trt_mm.close()
            except Exception:
                pass
            self._trt_mm = None
        self._trt_in = None
        self._trt_out = None

    def _try_connect_trt(self) -> None:
        self._trt_last_try = time.monotonic()
        meta_path = os.environ.get("TL_TRT_META", "/dev/shm/op_trt_tl_meta.json")
        if not os.path.isfile(meta_path):
            return
        self._close_trt()
        mm = None
        sock = None
        try:
            import mmap as _mmap
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            ins = [b for b in meta["bindings"] if b["input"]]
            outs = [b for b in meta["bindings"] if not b["input"]]
            if len(ins) != 1 or len(outs) != 1:
                return
            fd = os.open(meta["shm"], os.O_RDWR)
            try:
                mm = _mmap.mmap(fd, int(meta["total"]), _mmap.MAP_SHARED, _mmap.PROT_READ | _mmap.PROT_WRITE)
            finally:
                os.close(fd)
            in_b, out_b = ins[0], outs[0]
            in_dt = np.float16 if in_b["dtype"] == "HALF" else np.float32
            out_dt = np.float16 if out_b["dtype"] == "HALF" else np.float32
            in_view = np.ndarray(tuple(int(d) for d in in_b["shape"]), dtype=in_dt,
                                 buffer=mm, offset=int(in_b["offset"]))
            out_view = np.ndarray(tuple(int(d) for d in out_b["shape"]), dtype=out_dt,
                                  buffer=mm, offset=int(out_b["offset"]))
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(meta["sock"])
            self._trt_mm = mm
            self._trt_sock = sock
            self._trt_in = in_b
            self._trt_out = out_b
            self._trt_in_view = in_view
            self._trt_out_view = out_view
            self.backend_name = "trt-fp16"
            print(f"[tl] TensorRT GPU daemon connected: {meta['sock']} in={self._trt_in['shape']} out={self._trt_out['shape']}")
        except Exception as e:
            print(f"[tl] TensorRT daemon unavailable ({e}), using CPU opencv-dnn")
            in_view = out_view = None
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
            self._close_trt()

    def _forward(self, blob: np.ndarray) -> np.ndarray:
        if getattr(self, "_trt_enabled", False) and getattr(self, "_trt_sock", None) is None:
            if time.monotonic() - getattr(self, "_trt_last_try", 0.0) >= 5.0:
                self._try_connect_trt()
        if getattr(self, "_trt_sock", None) is not None and getattr(self, "_trt_in_view", None) is not None:
            try:
                if blob.shape != self._trt_in_view.shape:
                    raise ValueError(f"blob shape {blob.shape} != TRT {self._trt_in_view.shape}")
                self._trt_in_view[...] = blob
                self._trt_sock.sendall(b"R")
                resp = b""
                while len(resp) < 9:
                    chunk = self._trt_sock.recv(9 - len(resp))
                    if not chunk:
                        raise ConnectionError("trt daemon closed")
                    resp += chunk
                if resp[0:1] != b"K":
                    raise RuntimeError(f"trt daemon err: {resp!r}")
                return np.array(self._trt_out_view, dtype=np.float32, copy=True)
            except Exception as e:
                print(f"[tl] TRT call failed ({e}), falling back to CPU opencv-dnn")
                self._close_trt()
                self._trt_last_try = time.monotonic()
                self.backend_name = "opencv-dnn"
        self.net.setInput(blob)
        return self.net.forward()

    def _probe_contract(self, imgsz: int) -> tuple[int, bool, int]:
        """Find the input size and class count by running the graph once.

        Ultralytics exports bake a fixed-size reshape into the graph, so a wrong
        input size fails inside OpenCV rather than returning a wrong-shaped tensor,
        and the class count is whatever the head emits. Both are needed before the
        first real frame, and neither needs the onnx package.
        """
        probe = np.zeros((64, 64, 3), dtype=np.uint8)
        for size in (imgsz,) + tuple(c for c in INPUT_SIZE_CANDIDATES if c != imgsz):
            padded, *_ = self._letterbox(probe, size)
            try:
                self.net.setInput(cv2.dnn.blobFromImage(padded, 1 / 255.0, (size, size),
                                                        swapRB=True, crop=False))
                out = self.net.forward()
            except cv2.error:
                continue
            if out.ndim != 3:
                continue
            rows, cols = out.shape[1], out.shape[2]
            transposed = rows < cols
            channels = rows if transposed else cols
            if channels > 4:
                if size != imgsz:
                    print(f"[tl] input size probed from model: {size} (CLI --imgsz {imgsz} ignored)")
                return size, transposed, channels - 4
        raise SystemExit(f"[tl] cannot determine input size / class count of {self.model_path}")

    @staticmethod
    def _label_for_class(class_id: int, name: str) -> tuple[str, bool, int]:
        upper = name.upper().replace(" ", "_")
        if "RED" in upper and "YELLOW" in upper:
            return "Red Light", False, 2
        if "RED" in upper:
            if "LEFT" in upper:
                return "Left turn", True, 3
            return "Red Light", False, 2
        if "GREEN" in upper:
            if "LEFT" in upper:
                return "Left turn", True, 3
            return "Green Light", False, 0
        if "YELLOW" in upper:
            return "Yellow Light", False, 4

        # The id-based table only describes best.onnx. Applying it to a different
        # detector silently relabels that model's other classes (id 2 of the
        # speed-limit detector is "Speed Limit 10"), so use it only when the model
        # came without readable class names.
        if not upper or upper.isdigit() or upper == f"CLASS_{class_id}":
            fallback = DETECT_MAP.get(class_id)
            if fallback:
                label, is_arrow = fallback
                if is_arrow:
                    return label, True, 3
                if "Red" in label:
                    return label, False, 2
                if "Yellow" in label:
                    return label, False, 4
                return label, False, 0
        return name.title() or "Unknown", False, -1

    def _letterbox(self, img: np.ndarray, size: int | None = None) -> tuple[np.ndarray, float, int, int]:
        imgsz = int(size or self.imgsz)
        h, w = img.shape[:2]
        r = min(imgsz / max(h, 1), imgsz / max(w, 1))
        nw, nh = int(round(w * r)), int(round(h * r))
        resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        dw, dh = (imgsz - nw) / 2, (imgsz - nh) / 2
        top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
        left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
        padded = cv2.copyMakeBorder(resized, top, bottom, left, right,
                                    cv2.BORDER_CONSTANT, value=(114, 114, 114))
        return padded, r, left, top

    def detect(self, img_bgr: np.ndarray, conf_thresh: float, iou_thresh: float = 0.45):
        if img_bgr is None or img_bgr.size == 0:
            return {"dets": [], "signs": [], "end": [], "warnings": [], "plates": [],
                    "raw_yolo": 0, "color_unknown": 0}

        padded, r, pad_x, pad_y = self._letterbox(img_bgr)
        blob = cv2.dnn.blobFromImage(padded, 1 / 255.0, (self.imgsz, self.imgsz),
                                     swapRB=True, crop=False)
        out = self._forward(blob)
        if out.ndim != 3 or out.shape[0] < 1:
            return {"dets": [], "signs": [], "end": [], "warnings": [], "plates": [],
                    "raw_yolo": 0, "color_unknown": 0}

        pred = out[0].T if self.transposed else out[0]
        H, W = img_bgr.shape[:2]
        boxes, scores, class_ids = [], [], []
        raw_lights = 0
        if pred.ndim == 2 and pred.shape[1] >= 4 + self.num_classes and pred.shape[0] > 0:
            cls_mat = pred[:, 4:4 + self.num_classes]
            best_ids = np.argmax(cls_mat, axis=1)
            best_confs = cls_mat[np.arange(pred.shape[0]), best_ids]
            cand_indices = np.flatnonzero(best_confs >= conf_thresh)
            for idx in cand_indices:
                class_id = int(best_ids[idx])
                conf = float(best_confs[idx])
                if (class_id not in self.light_ids and class_id not in self.sign_ids
                        and class_id not in self.end_ids and class_id not in self.warning_ids
                        and class_id not in self.context_ids):
                    continue
                if class_id in self.light_ids:
                    raw_lights += 1
                cx, cy, bw, bh = (float(v) for v in pred[idx, :4])
                x1 = (cx - bw / 2 - pad_x) / r
                y1 = (cy - bh / 2 - pad_y) / r
                x2 = (cx + bw / 2 - pad_x) / r
                y2 = (cy + bh / 2 - pad_y) / r
                x1, y1 = max(0, int(round(x1))), max(0, int(round(y1)))
                x2, y2 = min(W - 1, int(round(x2))), min(H - 1, int(round(y2)))
                if x2 <= x1 or y2 <= y1:
                    continue
                boxes.append([x1, y1, x2 - x1, y2 - y1])
                scores.append(conf)
                class_ids.append(class_id)

        dets, signs, ends, warnings, plates = [], [], [], [], []
        # Class-aware NMS so a red light and a green light in the same housing
        # are not suppressed by each other.
        for class_id in sorted(set(class_ids)):
            indices = [i for i, c in enumerate(class_ids) if c == class_id]
            keep = cv2.dnn.NMSBoxes(
                [boxes[i] for i in indices],
                [scores[i] for i in indices],
                conf_thresh, iou_thresh,
            )
            for k in (np.array(keep).flatten() if len(keep) else []):
                i = indices[int(k)]
                x, y, bw, bh = boxes[i]
                x2, y2 = x + bw, y + bh
                # Every detection keeps its *model* class id: the snapshot writer
                # turns a saved frame into a YOLO label in the deployed class
                # order, so the images are directly retrainable.
                common = {
                    "class_id": class_id, "name": self.names.get(class_id, str(class_id)),
                    "conf": scores[i],
                    "x1": x, "y1": y, "x2": x2, "y2": y2,
                    "cx": (x + x2) / 2.0 / W, "cy": (y + y2) / 2.0 / H,
                }
                if class_id in self.sign_ids:
                    signs.append({**common, "kind": "limit", "value": self.sign_ids[class_id]})
                    continue
                if class_id in self.end_ids:
                    ends.append({**common, "kind": "end"})
                    continue
                if class_id in self.context_ids:
                    plates.append({**common, "kind": "plate",
                                   "code": self.context_ids[class_id]})
                    continue
                if class_id in self.warning_ids:
                    warnings.append({**common, "kind": "warning",
                                     "code": self.warning_ids[class_id]})
                    continue
                label, is_arrow, protocol_cls = self._label_for_class(
                    class_id, self.names.get(class_id, str(class_id)))
                dets.append({
                    **common, "kind": "light",
                    "cls_id": protocol_cls, "label": label, "display_label": label,
                    "is_arrow": is_arrow, "is_tl": True,
                })

        # A limit sign and its supplementary plate are separate boxes; the
        # control path needs them joined, the snapshot writer needs them apart.
        attach_sign_contexts(signs, plates)

        return {"dets": dets, "signs": signs, "end": ends, "warnings": warnings,
                "plates": plates, "raw_yolo": raw_lights, "color_unknown": 0}


def load_model(model_path: str, imgsz: int = 512):
    if not model_path.lower().endswith(".onnx"):
        raise SystemExit(f"[tl] {model_path}: only ONNX is supported since the single-model switch-over")
    return OnnxTrafficLightModel(model_path, imgsz=imgsz)


# ── Small Obstacle / Cone / Pedestrian TRT GPU Detector (OIV7 601-class) ────
import math
_MAP_JUNC_CACHE = {"ts": 0.0, "dist_m": None}


def _nearest_route_junction_m():
    """Return distance (m) to nearest upcoming active route junction, or None if unavailable."""
    now = time.monotonic()
    if now - _MAP_JUNC_CACHE["ts"] < 1.0:
        return _MAP_JUNC_CACHE["dist_m"]
    _MAP_JUNC_CACHE["ts"] = now
    dist_m = None
    try:
        with open("/run/carrot-byd-nav-live/state.json", "r", encoding="utf-8") as f:
            st = json.load(f)
        with open("/run/carrot-byd-nav-live/web_nav.json", "r", encoding="utf-8") as f:
            wn = json.load(f)
        if st.get("fix") and wn.get("active"):
            lat = float(st["latitude"])
            lon = float(st["longitude"])
            m_lat = 111320.0
            m_lon = 111320.0 * math.cos(math.radians(lat))
            steps = []
            for p in (wn.get("paths") or []):
                steps = p.get("steps") or []
                if steps:
                    break
            best = None
            for step in steps:
                ew = step.get("endWgs")
                if isinstance(ew, list) and len(ew) >= 2:
                    d = math.hypot((float(ew[0]) - lat) * m_lat, (float(ew[1]) - lon) * m_lon)
                    if best is None or d < best:
                        best = d
            dist_m = best
    except Exception:
        dist_m = None
    _MAP_JUNC_CACHE["dist_m"] = dist_m
    return dist_m


OBS_STATE_PATH = "/run/carrot-byd-nav-live/obstacles.json"
OIV7_OBS_CLASSES: dict[int, tuple[str, str]] = {
    25:  ("barrel", "桶/路障"),
    62:  ("box", "箱子/障碍"),
    42:  ("bicycle", "自行车"),
    342: ("motorcycle", "电动车/摩托"),
    322: ("person", "行人"),
    594: ("person", "行人"),
    63:  ("person", "行人"),
    216: ("person", "行人"),
    381: ("person", "行人"),
    96:  ("animal", "动物"),
    160: ("animal", "动物"),
    255: ("animal", "动物"),
    219: ("animal", "动物"),
    452: ("animal", "动物"),
    99:  ("animal", "动物"),
    152: ("animal", "动物"),
}
_OIV7_OBS_IDS = np.array(sorted(OIV7_OBS_CLASSES.keys()), dtype=np.int32)


class Oiv7ObstacleDetector:
    """Lightweight TensorRT FP16 small-obstacle/cone/pedestrian detector over /dev/shm/op_trt_obs."""

    GEOM_REFRESH_S = 5.0
    RECONNECT_INTERVAL_S = 5.0

    def __init__(self, meta_path: str = "/dev/shm/op_trt_obs_meta.json",
                 conf_thresh: float = 0.30, wide: bool = False):
        self.meta_path = meta_path
        self.conf_thresh = conf_thresh
        self.wide = bool(wide)
        self._sock = None
        self._mm = None
        self._in = None
        self._out = None
        self._in_view = None
        self._out_view = None
        self._last_try = 0.0
        self.imgsz = 640
        # Camera intrinsics & extrinsics for 3D ray-ground projection (refreshed from Params + live extrinsicsCalibration)
        self.cam_h = 1.22
        self._geom_size = (0, 0)
        self._geom_ts = 0.0
        self._K_inv: np.ndarray | None = None
        self._R_view_from_calib: np.ndarray | None = None
        self._cal_sm = None
        self._cal_unavailable = False
        self._connect()

    def _close(self) -> None:
        self._in_view = None
        self._out_view = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
        self._in = None
        self._out = None

    def _connect(self) -> None:
        self._last_try = time.monotonic()
        if not os.path.isfile(self.meta_path):
            return
        self._close()
        mm = None
        sock = None
        try:
            import mmap as _mmap
            with open(self.meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            ins = [b for b in meta["bindings"] if b["input"]]
            outs = [b for b in meta["bindings"] if not b["input"]]
            if len(ins) != 1 or len(outs) != 1:
                return
            fd = os.open(meta["shm"], os.O_RDWR)
            try:
                mm = _mmap.mmap(fd, int(meta["total"]), _mmap.MAP_SHARED, _mmap.PROT_READ | _mmap.PROT_WRITE)
            finally:
                os.close(fd)
            in_b, out_b = ins[0], outs[0]
            in_dt = np.float16 if in_b["dtype"] == "HALF" else np.float32
            out_dt = np.float16 if out_b["dtype"] == "HALF" else np.float32
            in_view = np.ndarray(tuple(int(d) for d in in_b["shape"]), dtype=in_dt,
                                 buffer=mm, offset=int(in_b["offset"]))
            out_view = np.ndarray(tuple(int(d) for d in out_b["shape"]), dtype=out_dt,
                                  buffer=mm, offset=int(out_b["offset"]))
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.5)
            sock.connect(meta["sock"])
            self._mm = mm
            self._sock = sock
            self._in = in_b
            self._out = out_b
            self._in_view = in_view
            self._out_view = out_view
            self.imgsz = int(in_b["shape"][2])
            print(f"[obs] TensorRT FP16 obstacle detector connected: {meta['sock']} in={in_b['shape']} out={out_b['shape']} wide={self.wide}")
        except Exception as e:
            print(f"[obs] obstacle TRT daemon unavailable ({e}), disabled")
            in_view = out_view = None
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
            self._close()

    def maybe_reconnect(self, now: float | None = None) -> None:
        if self.active:
            return
        now = time.monotonic() if now is None else now
        if now - self._last_try >= self.RECONNECT_INTERVAL_S:
            self._connect()

    @property
    def active(self) -> bool:
        return self._sock is not None and self._in_view is not None and self._out_view is not None

    def _set_camera_geometry(self, K: np.ndarray, rpy: np.ndarray,
                             wide_euler: np.ndarray | None = None,
                             cam_h: float = 1.22) -> None:
        from openpilot.common.transformations.camera import view_frame_from_device_frame
        from openpilot.common.transformations.orientation import rot_from_euler

        K64 = np.asarray(K, dtype=np.float64).reshape(3, 3)
        R_rpy = rot_from_euler(np.asarray(rpy, dtype=np.float64))
        if self.wide and wide_euler is not None:
            R_dev = rot_from_euler(np.asarray(wide_euler, dtype=np.float64)) @ R_rpy
        else:
            R_dev = R_rpy
        self._R_view_from_calib = np.asarray(view_frame_from_device_frame, dtype=np.float64) @ R_dev
        self._K_inv = np.linalg.inv(K64)
        self.cam_h = float(np.clip(cam_h, 0.5, 3.0))

    def _read_cached_calibration(self) -> tuple[np.ndarray, np.ndarray, float]:
        rpy = np.zeros(3, dtype=np.float64)
        wide_euler = np.zeros(3, dtype=np.float64)
        cam_h = 1.22
        try:
            raw = Params().get("CalibrationParams")
            if isinstance(raw, (bytes, bytearray)):
                data = json.loads(raw.decode("utf-8"))
            elif isinstance(raw, dict):
                data = raw
            else:
                data = None
            if isinstance(data, dict) and data:
                if "rpy" in data:
                    entry = data
                else:
                    cands = [v for v in data.values() if isinstance(v, dict) and "rpy" in v]
                    entry = max(cands, key=lambda e: int(e.get("validBlocks", 0))) if cands else None
                if entry:
                    r = entry.get("rpy")
                    if isinstance(r, (list, tuple)) and len(r) == 3:
                        rpy = np.array([float(x) for x in r], dtype=np.float64)
                    w = entry.get("wideFromDeviceEuler")
                    if isinstance(w, (list, tuple)) and len(w) == 3:
                        wide_euler = np.array([float(x) for x in w], dtype=np.float64)
                    h = entry.get("height")
                    if isinstance(h, (list, tuple)) and len(h) >= 1:
                        cam_h = float(h[0])
                    elif isinstance(h, (int, float)):
                        cam_h = float(h)
        except Exception:
            pass
        return rpy, wide_euler, cam_h

    def _refresh_camera_geometry(self, W: int, H: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._K_inv is not None and self._geom_size == (W, H) and (now - self._geom_ts) < self.GEOM_REFRESH_S:
            return
        self._geom_ts = now
        self._geom_size = (W, H)

        # Intrinsics K (honouring calibrated FcamIntrinsics / EcamIntrinsics)
        default_fl = 927.6 if self.wide else 3705.5
        K = np.array([[default_fl * W / 1920.0, 0.0, W * 0.5],
                      [0.0, default_fl * H / 1080.0, H * 0.5],
                      [0.0, 0.0, 1.0]], dtype=np.float64)
        try:
            from openpilot.common.transformations.camera import DEVICE_CAMERAS, get_camera_intrinsics_matrix
            cfg = DEVICE_CAMERAS[("pc", "unknown")]
            cam = cfg.wide_road if (self.wide and cfg.wide_road is not None) else cfg.narrow_road
            key = "EcamIntrinsics" if self.wide else "FcamIntrinsics"
            K_cam = np.asarray(get_camera_intrinsics_matrix(key, cam), dtype=np.float64)
            if cam.width > 0 and cam.height > 0:
                sx = float(W) / float(cam.width)
                sy = float(H) / float(cam.height)
                K = K_cam.copy()
                K[0, :] *= sx
                K[1, :] *= sy
        except Exception:
            pass

        rpy, wide_euler, cam_h = self._read_cached_calibration()

        # Prefer live extrinsicsCalibration when available on cereal bus
        if self._cal_sm is None and not self._cal_unavailable:
            try:
                self._cal_sm = messaging.SubMaster(["extrinsicsCalibration"])
            except Exception:
                self._cal_unavailable = True
        if self._cal_sm is not None:
            try:
                self._cal_sm.update(0)
                if self._cal_sm.alive.get("extrinsicsCalibration", False):
                    cal = self._cal_sm["extrinsicsCalibration"]
                    if len(cal.rpyCalib) == 3:
                        rpy = np.array([float(x) for x in cal.rpyCalib], dtype=np.float64)
                    if len(cal.wideFromDeviceEuler) == 3:
                        wide_euler = np.array([float(x) for x in cal.wideFromDeviceEuler], dtype=np.float64)
                    if len(cal.height) >= 1 and float(cal.height[0]) > 0.3:
                        cam_h = float(cal.height[0])
            except Exception:
                pass

        try:
            self._set_camera_geometry(K, rpy, wide_euler if self.wide else None, cam_h)
        except Exception:
            self._K_inv = np.linalg.inv(K)
            self._R_view_from_calib = np.array([[0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]], dtype=np.float64)
            self.cam_h = float(np.clip(cam_h, 0.5, 3.0))

    def pixel_to_ground(self, u: float, v: float) -> tuple[float, float]:
        """Intersect camera pixel (u, v) with road plane z_calib = +cam_h -> (d_rel_m, y_rel_m)."""
        ray_cam = self._K_inv @ np.array((float(u), float(v), 1.0), dtype=np.float64)
        ray_calib = self._R_view_from_calib.T @ ray_cam
        x_r, y_r, z_r = float(ray_calib[0]), float(ray_calib[1]), float(ray_calib[2])
        if x_r <= 1e-4:
            return 80.0, 0.0
        if z_r <= 1e-4:
            d_rel = 80.0
        else:
            t = self.cam_h / z_r
            d_rel = float(np.clip(t * x_r, 2.0, 80.0))
        y_rel = float(d_rel * (y_r / x_r))
        return d_rel, y_rel

    def detect_and_publish(self, img_bgr: np.ndarray) -> list[dict]:
        if not self.active or img_bgr is None or img_bgr.size == 0:
            return []
        try:
            H, W = img_bgr.shape[:2]
            self._refresh_camera_geometry(W, H)
            sz = self.imgsz
            r = min(sz / max(H, 1), sz / max(W, 1))
            nw, nh = int(round(W * r)), int(round(H * r))
            resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
            dw, dh = (sz - nw) / 2, (sz - nh) / 2
            top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
            left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
            padded = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
            blob = cv2.dnn.blobFromImage(padded, 1.0 / 255.0, (sz, sz), swapRB=True, crop=False)

            if blob.shape != self._in_view.shape:
                raise ValueError(f"obs blob shape {blob.shape} != TRT {self._in_view.shape}")
            self._in_view[...] = blob
            self._sock.sendall(b"R")
            resp = b""
            while len(resp) < 9:
                ch = self._sock.recv(9 - len(resp))
                if not ch:
                    raise ConnectionError("obs daemon closed")
                resp += ch
            if resp[0:1] != b"K":
                raise RuntimeError(f"obs daemon err: {resp!r}")

            out_shape = self._out_view.shape
            pred = self._out_view[0].T if out_shape[1] < out_shape[2] else self._out_view[0]  # (8400, 605)

            sub_scores = pred[:, 4 + _OIV7_OBS_IDS]
            best_col = np.argmax(sub_scores, axis=1)
            best_conf = sub_scores[np.arange(pred.shape[0]), best_col]
            cands = np.flatnonzero(best_conf >= self.conf_thresh)

            boxes, scores, meta_list = [], [], []
            for idx in cands:
                cid = int(_OIV7_OBS_IDS[best_col[idx]])
                conf = float(best_conf[idx])
                cx, cy, bw, bh = (float(v) for v in pred[idx, :4])
                x1 = max(0.0, (cx - bw / 2 - left) / r)
                y1 = max(0.0, (cy - bh / 2 - top) / r)
                x2 = min(float(W - 1), (cx + bw / 2 - left) / r)
                y2 = min(float(H - 1), (cy + bh / 2 - top) / r)
                if (x2 - x1) < 10 or (y2 - y1) < 10:
                    continue
                # Calibrated 3D ray-ground intersection at box bottom-center
                d_rel, y_rel = self.pixel_to_ground((x1 + x2) * 0.5, y2)
                cls_key, label_cn = OIV7_OBS_CLASSES[cid]
                boxes.append([int(x1), int(y1), int(x2 - x1), int(y2 - y1)])
                scores.append(conf)
                meta_list.append((cls_key, label_cn, d_rel, y_rel, x1 / W, y1 / H, x2 / W, y2 / H))
            pred = sub_scores = None

            out_obs = []
            if boxes:
                keep = cv2.dnn.NMSBoxes(boxes, scores, self.conf_thresh, 0.45)
                for k in (np.array(keep).flatten() if len(keep) else []):
                    i = int(k)
                    cls_key, label_cn, d_rel, y_rel, nx1, ny1, nx2, ny2 = meta_list[i]
                    in_lane = abs(y_rel) <= 1.65 and 2.0 <= d_rel <= 45.0
                    out_obs.append({
                        "cls": cls_key,
                        "label": label_cn,
                        "conf": round(scores[i], 2),
                        "dRel": round(d_rel, 1),
                        "yRel": round(y_rel, 2),
                        "inLane": in_lane,
                        "box": [round(nx1, 4), round(ny1, 4), round(nx2, 4), round(ny2, 4)],
                    })
            out_obs.sort(key=lambda o: (not o["inLane"], o["dRel"]))
            in_lane_first = next((o for o in out_obs if o["inLane"]), None)

            payload = {
                "ts": time.time(),
                "count": len(out_obs),
                "inLane": in_lane_first,
                "obstacles": out_obs[:12],
            }
            os.makedirs(os.path.dirname(OBS_STATE_PATH), exist_ok=True)
            tmp = OBS_STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, OBS_STATE_PATH)
            return out_obs
        except Exception as e:
            pred = sub_scores = None
            print(f"[obs] detect error ({e}), disconnecting for retry")
            self._close()
            self._last_try = time.monotonic()
            return []


# ── UDP sender ───────────────────────────────────────────────────────
class UDPSender:
    def __init__(self, port: int, params=None):
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.connect(("127.0.0.1", port))
        self.params = params

    def _publish_traffic_state(self, state: str, conf: float, detect_count: int):
        """Mirror the detected light colour into shared memory params.

        carrot_serv is not part of every build (the PC port has no carrot), so
        the HUD and soundd read the same detection from the memory params the
        speed-limit resolver already uses. Only lit states are written: a short
        gap between inferences must not look like the light disappeared.
        """
        if self.params is None:
            return
        name = str(state or "")
        if name in ("Red Light", "Yellow Light"):
            value = 1
        elif name in ("Green Light", "Left turn"):
            value = 2
        else:
            return
        try:
            self.params.put("VisionTrafficLightState", value)
            self.params.put("VisionTrafficLightConfidence", float(conf))
            self.params.put("VisionTrafficLightCount", int(detect_count))
            self.params.put("VisionTrafficLightSource", 1)
            self.params.put("VisionTrafficLightTimestamp", str(time.monotonic()))
        except (OSError, TypeError, ValueError):
            pass

    def send_detect(self, state: str, x: float, y: float, conf: float,
                    detect_count: int = 0, infer_ms: float = 0.0,
                    class_id: int = -1, camera: str = "road",
                    all_dets: str = ""):
        arg = f"{state},{x:.4f},{y:.4f},{conf:.3f},{detect_count},{infer_ms:.1f},{class_id},{camera},{all_dets}"
        msg = json.dumps({"carrotCmd": "DETECT", "carrotArg": arg})
        try:
            self.sock.send(msg.encode())
        except OSError:
            pass
        self._publish_traffic_state(state, conf, detect_count)

    def send_speed_limit(self, value_kph: int, conf: float, cx: float, cy: float):
        """Publish a confirmed speed-limit sign to carrot_man (SPEEDLIMIT cmd).

        Sent on every inference while the sign stays published, so carrot_man can
        use a simple keep-alive timeout instead of trusting a single packet.
        """
        arg = f"{int(value_kph)},{conf:.3f},{cx:.4f},{cy:.4f}"
        msg = json.dumps({"carrotCmd": "SPEEDLIMIT", "carrotArg": arg})
        try:
            self.sock.send(msg.encode())
        except OSError:
            pass

    def send_speed_limit_end(self, conf: float, cx: float, cy: float):
        """Tell carrot_man an end-of-limit sign was confirmed (drop the value)."""
        arg = f"{conf:.3f},{cx:.4f},{cy:.4f}"
        msg = json.dumps({"carrotCmd": "SPEEDLIMITEND", "carrotArg": arg})
        try:
            self.sock.send(msg.encode())
        except OSError:
            pass

    def send_sign(self, name: str, conf: float, cx: float, cy: float):
        """Publish a confirmed warning sign (施工/连续弯路/易滑/铁路道口)."""
        arg = f"{name},{conf:.3f},{cx:.4f},{cy:.4f}"
        msg = json.dumps({"carrotCmd": "SIGN", "carrotArg": arg})
        try:
            self.sock.send(msg.encode())
        except OSError:
            pass


# ── Speed-limit publishing (single model -> speed limit consumers) ─────
class SpeedLimitPublisher:
    """Turn raw sign detections into the params carrot/controls already read.

    Same contract the retired external-model daemon had for its consumers:
      * VisionSpeedLimit            m/s, 0 = nothing published
      * VisionSpeedLimitConfidence  0..1
      * VisionSpeedLimitSupportCount  >= 2 before speed_limit_resolver accepts it
      * VisionSpeedLimitSupportSpeed  m/s of the supported value
      * VisionSpeedLimitEndOfLimit / VisionSpeedLimitSignKind / ...Status / ...Stream

    A confirmed limit is *sticky*: losing sight of the sign never clears it. The
    value changes only when another value is confirmed, or when an explicit
    end-of-limit sign is confirmed. This is what a human does while driving:
    keep the last sign in mind until the next one appears.

    A new value needs more evidence than the initial lock. A sign that is just
    entering the frame is often low-confidence and may be one of the detector's
    false positives; requiring three observations in five seconds (four in six
    for a drop into the low-speed classes) keeps a one-frame 30/20 ghost from
    replacing an established 80. The last published value is cached before a
    change (and before an end sign), so an immediate noisy revert can be
    rejected instead of making the UI oscillate.

    Signs are km/h by definition, so the m/s conversion never follows the
    IsMetric display setting.
    """

    INITIAL_CONFIRM_MIN = 2
    INITIAL_CONFIRM_WINDOW_S = 3.0
    INITIAL_MIN_CONF = 0.45

    # A first lock at a low value is the most expensive false positive: with a
    # sticky publisher it can stay on screen for the rest of the drive. Require
    # one more repeat when the model is reading a low-speed class, where most of
    # the roadside texture false positives live.
    LOW_SPEED_INITIAL_CONFIRM_MIN = 3
    LOW_SPEED_INITIAL_WINDOW_S = 4.0
    LOW_SPEED_INITIAL_THRESHOLD_KPH = 50

    CHANGE_CONFIRM_MIN = 3
    CHANGE_CONFIRM_WINDOW_S = 5.0
    LOW_SPEED_CHANGE_CONFIRM_MIN = 4
    LOW_SPEED_CHANGE_WINDOW_S = 6.0
    LOW_SPEED_CHANGE_THRESHOLD_KPH = 50
    CHANGE_MIN_CONF = 0.45

    END_CONFIRM_MIN = 2
    END_CONFIRM_WINDOW_S = 3.0
    END_MIN_CONF = 0.50

    # A low-confidence return to the value we just left is exactly the
    # 80 -> 30 -> 80 flap seen on real roads. Only a very strong read may do it.
    REVERT_CONFIDENCE = 0.90
    REVERT_COOLDOWN_S = 5.0

    # A temporary limit (e.g. roadworks 30 inside a normal 80) ends with an
    # end-of-limit sign. Restoring the cached value before that temporary limit
    # is safer than falling back to "no vision limit" (which can let the map or
    # default limit accelerate the car).
    RESTORE_PREVIOUS_ON_END = True

    # Kept for callers/tests that used the old timeout. There is deliberately no
    # time-based expiry any more: only a new sign or an end sign changes state.
    HOLD_S = None

    # Map/navigation cross-check. A sign claiming "much slower" than every valid
    # map/nav reference is exactly what a ramp or side-road sign looks like from
    # the main carriageway. Those reads are not published; the last confirmed
    # limit is held until a corroborated value arrives (or the map/nav agrees).
    SUDDEN_DROP_RATIO = 0.20
    REFERENCE_MATCH_RATIO = 0.10
    REFERENCE_MATCH_MIN_KPH = 5.0

    PARAMS = ("VisionSpeedLimit", "VisionSpeedLimitConfidence",
              "VisionSpeedLimitSupportCount", "VisionSpeedLimitSupportSpeed",
              "VisionSpeedLimitEndOfLimit", "VisionSpeedLimitSignKind",
              "VisionSpeedLimitStatus", "VisionSpeedLimitStream")

    def __init__(self, params, reference_provider=None, route_context_provider=None):
        self.params = params
        self.reference_provider = reference_provider
        self.route_context_provider = route_context_provider
        self.samples = deque()          # (value, conf, monotonic)
        self.end_samples = deque()      # (conf, monotonic) end-of-limit sightings
        self.published = None           # (value, conf, cx, cy) while confirmed+held
        self.previous_published = None  # value cached across a change/end sign
        self._previous_state = None     # full (value, conf, cx, cy) to restore
        self.last_active = None         # value the last end sign cancelled
        self._last_change_t = 0.0
        self._status_written = ""
        self._end_active = False        # an end-of-limit sign is in force
        self._guard_note = ""           # why the last sightings were not published
        self._guard_logged = ""

    def reset(self):
        """Forget all history, e.g. when the user turns vision limits off."""
        self._clear()
        self.previous_published = None
        self._previous_state = None
        self.last_active = None
        self.end_samples.clear()
        self._status_written = ""
        self._guard_note = ""
        self._guard_logged = ""

    def _prune(self, now):
        window = max(self.INITIAL_CONFIRM_WINDOW_S, self.CHANGE_CONFIRM_WINDOW_S,
                     self.LOW_SPEED_CHANGE_WINDOW_S)
        while self.samples and now - self.samples[0][2] > window:
            self.samples.popleft()

    def _supports(self, value, now, window):
        return sum(1 for v, _c, t in self.samples
                   if v == value and now - t <= window)

    def _max_conf(self, value, now, window):
        return max((c for v, c, t in self.samples
                    if v == value and now - t <= window), default=0.0)

    def _reference_limits(self, now) -> list[tuple[str, float]]:
        """Map/nav speed limits (km/h), or [] when there is no valid reference."""
        if self.reference_provider is None:
            return []
        try:
            items = self.reference_provider(now) or []
        except Exception as e:  # a dead reference must not stop signs
            print(f"[tl] WARN: map/nav limit reference failed: {e}")
            return []
        refs: list[tuple[str, float]] = []
        for item in items:
            try:
                source, value = item
                value = float(value)
            except (TypeError, ValueError):
                continue
            if 0.0 < value <= 400.0:
                refs.append((str(source), value))
        return refs

    @classmethod
    def _corroborated(cls, value: float, refs: list[tuple[str, float]]) -> bool:
        tolerance = max(cls.REFERENCE_MATCH_MIN_KPH, value * cls.REFERENCE_MATCH_RATIO)
        return any(abs(value - ref) <= tolerance for _source, ref in refs)

    @classmethod
    def _reject_reason(cls, sign: dict, refs: list[tuple[str, float]],
                       route_contexts: set[str] | None = None) -> str:
        """Why this sighting must not replace the published limit, or ''.

        A plate-tagged sign is not evidence about *this* carriageway unless the
        route is entering exactly that carriageway now:
          * `SIDE_ROAD` only while the next maneuver is a turn onto another road;
          * `RAMP` only while it is an off/on-ramp, exit or merge;
          * `UTURN` only while it is a U-turn.
        Any other combination is rejected, even if a map limit happens to match
        the number - e.g. a U-turn sign seen during a right turn does not count.
        For a normal (or `MAIN`) sign the only extra rule is a >20% drop from
        every valid map/nav reference.
        """
        route_contexts = route_contexts or set()
        value = float(sign.get("value", 0) or 0)
        context = str(sign.get("context", "")).upper()
        if context in NON_MAIN_CONTEXTS:
            if context in route_contexts:
                return ""       # the next maneuver is exactly this carriageway
            if not route_contexts:
                return f"{context.lower()} plate, route has no matching maneuver"
            other = ", ".join(sorted(route_contexts))
            return f"{context.lower()} plate, route is {other.lower()}"
        if refs and not cls._corroborated(value, refs):
            highest = max(ref for _source, ref in refs)
            if value < highest * (1.0 - cls.SUDDEN_DROP_RATIO):
                return f"drop {highest:.0f}->{value:.0f}"
        return ""

    def _route_contexts(self, now) -> set[str]:
        """Immediate upcoming route maneuver (RAMP / SIDE_ROAD / UTURN)."""
        if self.route_context_provider is None:
            return set()
        try:
            contexts = self.route_context_provider(now) or ()
        except Exception as e:  # a dead route provider must not stop signs
            print(f"[tl] WARN: route context failed: {e}")
            return set()
        return {str(c).upper() for c in contexts}

    def _note_rejections(self, rejected: list[tuple[int, str]]) -> None:
        if not rejected:
            self._guard_note = ""
            return
        value, reason = max(rejected, key=lambda item: item[0])
        self._guard_note = f"ignored {value} ({reason})"
        if self._guard_note != self._guard_logged:
            self._guard_logged = self._guard_note
            print(f"[tl] speed-limit cross-check: {self._guard_note}")

    def _can_initial(self, best, now):
        value = int(best["value"])
        required = self.INITIAL_CONFIRM_MIN
        window = self.INITIAL_CONFIRM_WINDOW_S
        if value < self.LOW_SPEED_INITIAL_THRESHOLD_KPH:
            required = self.LOW_SPEED_INITIAL_CONFIRM_MIN
            window = self.LOW_SPEED_INITIAL_WINDOW_S
        return (self._supports(value, now, window) >= required
                and self._max_conf(value, now, window) >= self.INITIAL_MIN_CONF)

    def _can_change(self, best, now):
        value = int(best["value"])
        current = int(self.published[0])

        # The spotted value may be an intermittent ghost. A real next sign stays
        # in view for several inference ticks, so require a longer streak.
        required = self.CHANGE_CONFIRM_MIN
        window = self.CHANGE_CONFIRM_WINDOW_S
        if value < current and value < self.LOW_SPEED_CHANGE_THRESHOLD_KPH:
            required = self.LOW_SPEED_CHANGE_CONFIRM_MIN
            window = self.LOW_SPEED_CHANGE_WINDOW_S

        if (value == self.previous_published
                and best["conf"] < self.REVERT_CONFIDENCE
                and now - self._last_change_t < self.REVERT_COOLDOWN_S):
            return False
        return (self._supports(value, now, window) >= required
                and self._max_conf(value, now, window) >= self.CHANGE_MIN_CONF)

    def _set_published(self, best, now):
        if self.published is not None:
            self.previous_published = self.published[0]
            self._previous_state = self.published
        self.published = (int(best["value"]), float(best["conf"]),
                          float(best["cx"]), float(best["cy"]))
        self._last_change_t = now
        self._end_active = False
        # Drop the old value's evidence so it needs a fresh confirmation before
        # it can take over again.
        self.samples.clear()
        self.samples.append((self.published[0], self.published[1], now))

    def update(self, signs, now):
        """Feed one inference result; returns the published sign or None."""
        # Keep the raw boxes for snapshots/retraining; only the control path
        # rejects a box that the model tagged with two different values.
        signs = drop_ambiguous_signs(signs)
        # Map/nav limits and the upcoming route are read once per tick and
        # reused for every sign.
        refs = self._reference_limits(now)
        route_contexts = self._route_contexts(now)
        # One sample per value per frame: two boxes of the same class on one
        # frame (e.g. two 60 signs) must not count as two confirmations.
        by_value: dict[int, dict] = {}
        rejected: list[tuple[int, str]] = []
        for sign in signs:
            conf = float(sign.get("conf", 0.0))
            value = int(sign.get("value", 0) or 0)
            if value <= 0 or conf < SIGN_CONF_MIN:
                continue
            reason = self._reject_reason(sign, refs, route_contexts)
            if reason:
                rejected.append((value, reason))
                continue
            held = by_value.get(value)
            if held is None or conf > held["conf"]:
                by_value[value] = sign
        self._note_rejections(rejected)
        for value, sign in by_value.items():
            self.samples.append((value, float(sign["conf"]), now))
        self._prune(now)

        best = max(by_value.values(), key=lambda s: s["conf"], default=None)

        if self.published is not None:
            current = int(self.published[0])
            if best is not None and int(best["value"]) == current:
                # Refresh the current sign's confidence while it is in view.
                self.published = (current, float(best["conf"]),
                                  float(best["cx"]), float(best["cy"]))
            elif best is not None and self._can_change(best, now):
                self._set_published(best, now)
        elif best is not None and self._can_initial(best, now):
            self._set_published(best, now)

        self._publish(now)
        return self.published

    def _publish(self, now):
        if self.params is None:
            return
        # block=True forces a synchronous write. The default Params.put is
        # fire-and-forget on a background thread, so a consumer (or a test)
        # reading right after our write would still see the previous value.
        if self.published is None:
            if self._end_active:
                # Keep "END ..." in VisionSpeedLimitStatus: the limit is gone on
                # purpose, and overwriting it with "Idle" would hide that from
                # the settings page / logs.
                return
            idle = f"Idle - {self._guard_note}" if self._guard_note else "Idle - no sign"
            if self._status_written != idle:
                self._status_written = idle
                try:
                    self.params.put("VisionSpeedLimitStatus", self._status_written, True)
                except Exception as e:
                    print(f"[tl] WARN param write: {e}")
            return
        self._end_active = False
        value, conf, _cx, _cy = self.published
        speed_ms = value / 3.6
        status = f"YOLO {value} km/h ({conf * 100:.0f}%)"
        if self._guard_note:
            status += f" - {self._guard_note}"
        try:
            self.params.put_float("VisionSpeedLimit", speed_ms, True)
            self.params.put_float("VisionSpeedLimitConfidence", conf, True)
            self.params.put_int("VisionSpeedLimitSupportCount", self.INITIAL_CONFIRM_MIN, True)
            self.params.put_float("VisionSpeedLimitSupportSpeed", speed_ms, True)
            self.params.put_bool("VisionSpeedLimitEndOfLimit", False, True)
            self.params.put("VisionSpeedLimitSignKind", "maximum", True)
            if status != self._status_written:
                self._status_written = status
                self.params.put("VisionSpeedLimitStatus", status, True)
            self.params.put("VisionSpeedLimitStream", "pc_traffic_light", True)
        except Exception as e:
            print(f"[tl] WARN param write: {e}")

    def _prune_end(self, now):
        while self.end_samples and now - self.end_samples[0][1] > self.END_CONFIRM_WINDOW_S:
            self.end_samples.popleft()

    def update_end_of_limit(self, end_dets, now):
        """Feed one inference of end-of-limit signs; returns the firing sign.

        Confirmation is the same repeat rule the limits use: a single frame of a
        slashed sign must not drop a limit the car is currently following. On
        confirmation the old value is cached (for diagnostics / anti-flap) and
        every pending limit sample is dropped, so the old value cannot come back
        without being seen again.
        """
        best = max((det for det in end_dets
                    if float(det.get("conf", 0.0)) >= self.END_MIN_CONF),
                   key=lambda s: s["conf"], default=None)
        if best is None:
            self._prune_end(now)
            return None
        self.end_samples.append((float(best["conf"]), now))
        self._prune_end(now)
        if len(self.end_samples) < self.END_CONFIRM_MIN:
            return None
        self.end_samples.clear()
        ended = self.published[0] if self.published is not None else None
        restore = self._previous_state if self.RESTORE_PREVIOUS_ON_END else None
        self._clear()
        self.last_active = ended
        if restore is not None:
            # The sign ended a temporary limit; fall back to the value that was
            # active before it. Publish it as a normal limit, not as "END".
            self.published = restore
            self.previous_published = None
            self._previous_state = None
            self._last_change_t = now
            self._publish(now)
        else:
            self._publish_end_of_limit(best, ended)
        return (best["conf"], best["cx"], best["cy"])

    def _publish_end_of_limit(self, det, ended=None):
        self._end_active = True
        if self.params is None:
            return
        previous = f" (was {ended} km/h)" if ended else ""
        status = f"END{previous} ({det['conf'] * 100:.0f}%)"
        try:
            self.params.put_float("VisionSpeedLimit", 0.0, True)
            self.params.put_int("VisionSpeedLimitSupportCount", 0, True)
            self.params.put_float("VisionSpeedLimitSupportSpeed", 0.0, True)
            self.params.put_bool("VisionSpeedLimitEndOfLimit", True, True)
            self.params.put("VisionSpeedLimitSignKind", "end", True)
            self._status_written = status
            self.params.put("VisionSpeedLimitStatus", status, True)
            self.params.put("VisionSpeedLimitStream", "pc_traffic_light", True)
        except Exception as e:
            print(f"[tl] WARN param write: {e}")

    def _clear(self):
        self.published = None
        self._end_active = False
        self.samples.clear()
        if self.params is None:
            return
        try:
            self.params.put_float("VisionSpeedLimit", 0.0, True)
            self.params.put_int("VisionSpeedLimitSupportCount", 0, True)
            self.params.put_bool("VisionSpeedLimitEndOfLimit", False, True)
        except Exception as e:
            print(f"[tl] WARN param clear: {e}")


class LiveLimitReference:
    """Map + carrot_man speed limits and upcoming route context.

    Two limit sources already on the cereal bus:
      * `liveMapDataSP` (mapd / web_mapd): current limit and the next limit ahead
      * `carrotMan.navSpdLimit` (carrot_man): the navigation-app limit in km/h,
        already tied to its road by carrot_serv's freshness check

    `navInstructionCarrot` is still subscribed for the upcoming maneuver, but
    its speedLimit is deliberately not used here: it is derived from
    `nRoadLimitSpeed`, which mixes TSR/default values and may keep repeating
    the previous road's number after a turn.

    The route context answers one question only: is the car about to take a ramp
    or make a U-turn *now*? A 匝道/掉头 sign read at other times belongs to another
    carriageway, so its value must not be confirmed even when the map happens to
    contain the same number somewhere else.

    Subscribed lazily on first use; if the ZMQ bus is not reachable the provider
    simply returns nothing and signs publish exactly as before. Freshness is
    checked here so a stale map/nav value can never veto a real sign.
    """

    MAP_MSG = "liveMapDataSP"
    BYD_NAV_MSG = "bydNavInfo"
    NAV_MSG = "navInstructionCarrot"
    CARROT_MSG = "carrotMan"
    MAP_MAX_AGE_S = 10.0
    NAV_MAX_AGE_S = 5.0
    CARROT_MAX_AGE_S = 2.0
    CARROT_NAV_MAX_AGE_S = 10.0
    AHEAD_MAX_DISTANCE_M = 300.0
    MAX_KPH = 200.0

    # Route context. The plate category must match the *immediate* upcoming
    # maneuver exactly: a 匝道 sign only counts while the route takes a ramp, a
    # 掉头 sign only while it makes a U-turn, and a 辅路 sign only while it turns
    # onto another (side/service) road. A generic fork is ambiguous and unlocks
    # nothing. The maneuver must be within 1 km - farther away the plate is not
    # legible anyway and no limit should be confirmed from it.
    ROUTE_MAX_DISTANCE_M = 1000.0
    RAMP_MANEUVER_TYPES = frozenset({"off ramp", "on ramp", "exit", "merge"})
    UTURN_MANEUVER_WORDS = ("uturn", "u turn", "掉头", "调头")
    SIDE_ROAD_MANEUVER_TYPES = frozenset({"turn"})

    def __init__(self):
        self._sm = None
        self._avail: set[str] | None = None
        self._unavailable = False
        self._polled_at: float | None = None

    def _has(self, name: str) -> bool:
        return self._avail is None or name in self._avail

    def _ensure(self) -> None:
        if self._sm is not None or self._unavailable:
            return
        try:
            from openpilot.cereal.services import SERVICE_LIST
            wanted = [self.MAP_MSG, self.BYD_NAV_MSG, self.NAV_MSG, self.CARROT_MSG]
            avail = [s for s in wanted if s in SERVICE_LIST]
            if not avail:
                raise KeyError("no map/nav services in SERVICE_LIST")
            self._avail = set(avail)
            self._sm = messaging.SubMaster(avail, poll=avail[0])
            print(f"[tl] map/nav limit cross-check enabled ({' + '.join(avail)})")
        except Exception as e:  # cross-check is optional
            self._unavailable = True
            print(f"[tl] WARN: map/nav limit cross-check unavailable ({e}); signs publish as before")

    def _poll(self, now: float) -> bool:
        """Read the bus at most once per detection tick (both providers share it)."""
        self._ensure()
        if self._sm is None:
            return False
        if self._polled_at != now:
            try:
                self._sm.update(0)
            except Exception:  # nothing to read yet
                return False
            self._polled_at = now
        return True

    def _age(self, name: str, now: float) -> float:
        # SubMaster records receive times on the same clock `now` uses
        # (time.monotonic), unlike logMonoTime which is CLOCK_BOOTTIME.
        stamp = self._sm.recv_time.get(name, 0.0)
        return now - stamp if stamp else 1e9

    def _fresh(self, name: str, now: float, max_age: float) -> bool:
        return self._sm.alive.get(name, False) and self._age(name, now) <= max_age

    def limits_kph(self, now: float | None = None) -> list[tuple[str, float]]:
        now = time.monotonic() if now is None else now
        if not self._poll(now):
            return []
        refs: list[tuple[str, float]] = []
        try:
            if self._fresh(self.MAP_MSG, now, self.MAP_MAX_AGE_S):
                md = self._sm[self.MAP_MSG]
                if md.speedLimitValid and 0.0 < md.speedLimit <= self.MAX_KPH / 3.6:
                    refs.append(("map", float(md.speedLimit) * 3.6))
                if (md.speedLimitAheadValid and 0.0 < md.speedLimitAhead <= self.MAX_KPH / 3.6
                        and 0.0 < md.speedLimitAheadDistance <= self.AHEAD_MAX_DISTANCE_M):
                    refs.append(("map_ahead", float(md.speedLimitAhead) * 3.6))
        except Exception:  # message shape is not worth crashing over
            pass
        try:
            if self._has(self.BYD_NAV_MSG) and self._fresh(self.BYD_NAV_MSG, now, self.NAV_MAX_AGE_S):
                bnav = self._sm[self.BYD_NAV_MSG]
                if bnav.speedLimitValid and 0.0 < float(bnav.speedLimitKph) <= self.MAX_KPH:
                    refs.append(("byd_nav", float(bnav.speedLimitKph)))
        except Exception:
            pass
        try:
            if self._has(self.CARROT_MSG) and self._fresh(self.CARROT_MSG, now, self.CARROT_MAX_AGE_S):
                carrot = self._sm[self.CARROT_MSG]
                # carrot_serv publishes 0 once the navigation limit no longer
                # belongs to the current road (or has aged out). Its age field
                # lets us apply the same tolerance as the resolver.
                nav_limit = float(carrot.navSpdLimit)
                nav_age = float(carrot.navSpdLimitAge)
                if 0.0 < nav_limit <= self.MAX_KPH and nav_age <= self.CARROT_NAV_MAX_AGE_S:
                    refs.append(("navi", nav_limit))
        except Exception:  # message shape is not worth crashing over
            pass
        return refs

    @classmethod
    def _classify_maneuver(cls, maneuver_type, modifier) -> str | None:
        def normalize(value) -> str:
            text = str(value or "").strip().lower()
            return " ".join(text.replace("-", " ").replace("_", " ").split())

        mtype = normalize(maneuver_type)
        mmod = normalize(modifier)
        if mtype in cls.RAMP_MANEUVER_TYPES:
            return "RAMP"
        if mtype == "turn":
            if mmod in cls.UTURN_MANEUVER_WORDS:
                return "UTURN"
            # A non-U-turn turn enters another road. When that road is the side
            # road, the detected plate must say 辅路 (SIDE_ROAD) - a ramp or
            # U-turn plate at the same moment is a different maneuver and the
            # publisher rejects it.
            if mmod and mmod != "straight":
                return "SIDE_ROAD"
        if any(word in mtype for word in cls.UTURN_MANEUVER_WORDS):
            return "UTURN"
        return None

    @classmethod
    def _maneuver_context(cls, maneuver_type, modifier, distance) -> str | None:
        try:
            distance = float(distance)
        except (TypeError, ValueError):
            return None
        if not 0.0 < distance <= cls.ROUTE_MAX_DISTANCE_M:
            return None
        return cls._classify_maneuver(maneuver_type, modifier)

    def route_contexts(self, now: float | None = None) -> set[str]:
        """Context of the immediate upcoming maneuver: RAMP / SIDE_ROAD / UTURN.

        Only the *next* maneuver counts, and only when it is at most 1 km away.
        The publisher requires an exact category match between this context and
        the detected plate, so a side-road/right-turn route never accepts a
        ramp or U-turn sign that happens to be visible at the same time.
        """
        now = time.monotonic() if now is None else now
        if not self._poll(now):
            return set()
        try:
            if (self._has(self.BYD_NAV_MSG)
                    and self._fresh(self.BYD_NAV_MSG, now, self.NAV_MAX_AGE_S)):
                bnav = self._sm[self.BYD_NAV_MSG]
                if bnav.valid:
                    ga = int(bnav.guideAction)
                    d_next = float(bnav.distanceToNextGuidance)
                    d_ramp = float(bnav.distanceToRamp)
                    if 0.0 < d_ramp <= self.ROUTE_MAX_DISTANCE_M:
                        return {"RAMP"}
                    if ga == 7 and 0.0 < d_next <= self.ROUTE_MAX_DISTANCE_M:
                        return {"UTURN"}
                    if ga in (1, 2, 3, 4, 5, 6, 11, 12, 13, 14) and 0.0 < d_next <= self.ROUTE_MAX_DISTANCE_M:
                        return {"SIDE_ROAD"}
        except Exception:
            pass
        try:
            if (self._has(self.NAV_MSG)
                    and self._fresh(self.NAV_MSG, now, self.NAV_MAX_AGE_S)
                    and self._sm.valid.get(self.NAV_MSG, False)):
                nav = self._sm[self.NAV_MSG]
                context = self._maneuver_context(nav.maneuverType, nav.maneuverModifier,
                                                 nav.maneuverDistance)
                return {context} if context else set()
        except Exception:  # nothing to read yet
            pass
        try:
            if self._has(self.CARROT_MSG) and self._fresh(self.CARROT_MSG, now, self.CARROT_MAX_AGE_S):
                carrot = self._sm[self.CARROT_MSG]
                # xTurnInfo 7 is nav_type_mapping's u-turn code. The off-ramp
                # codes share their value with ordinary forks, so the int field
                # cannot distinguish those - only navInstructionCarrot can.
                if int(carrot.xTurnInfo) == 7:
                    context = self._maneuver_context("turn", "uturn", carrot.xDistToTurn)
                    return {context} if context else set()
        except Exception:  # message shape is not worth crashing over
            pass
        return set()


# ── Frame sources ────────────────────────────────────────────────────
class VisionIPCFrameSource:
    """Read NV12 frames from webcamerad via VisionIPC shared memory (no disk I/O).

    camerad publishes raw NV12 buffers, not an encoded stream, so every frame is
    a complete image and there is no I/P-frame distinction. `has_keyframes` is
    False to tell the main loop not to wait for a keyframe that can never come;
    `last_keyframe` stays True so callers that only test the flag behave as if
    every raw frame were intra-coded.
    """
    def __init__(self, wide: bool = False, conflate: bool = True):
        from openpilot.cereal.visionipc import VisionStreamType
        from msgq.visionipc import VisionIpcClient
        stream_type = VisionStreamType.VISION_STREAM_WIDE_ROAD if wide else VisionStreamType.VISION_STREAM_NARROW_ROAD
        self.stream_name = "wide_road" if wide else "road"
        self.client = VisionIpcClient("camerad", stream_type, conflate)
        self.frame_cnt = 0
        self._connected = False
        self.has_keyframes = False
        self.last_keyframe = True

    def connect(self, timeout: float = 5.0) -> bool:
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.client.connect(False):
                self._connected = True
                self.W = self.client.width
                self.H = self.client.height
                print(f"[tl] VisionIPC: connected to camerad/{self.stream_name}  {self.W}x{self.H}")
                return True
            time.sleep(0.1)
        return False

    def read(self):
        if not self._connected:
            return None
        buf = self.client.recv(timeout_ms=100)
        if buf is None:
            return None
        self.frame_cnt += 1
        self.last_keyframe = True  # raw NV12: every frame is independently decodable
        h, w = buf.height, buf.width
        raw = np.asarray(buf.data, dtype=np.uint8)[:h * w * 3 // 2]
        nv12 = raw.reshape(h * 3 // 2, w)
        return cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)


def _decoded_frame_pict_type(frame):
    """Return 'I'/'P'/'B'... for a PyAV frame, or None when it is unavailable.

    The packet flag already says whether the *packet* was a keyframe; this lets
    the caller verify the *returned picture* is really intra-coded when the
    decoder buffers a frame across packets.
    """
    try:
        pict_type = getattr(frame, "pict_type", None)
        name = getattr(pict_type, "name", None) or str(pict_type)
        return name if name in ("I", "P", "B", "BI", "S", "SI", "SP") else None
    except Exception:
        return None


class ZMQFrameSource:
    """Decode the HEVC road stream (roadEncodeData) as a fallback frame source.

    HEVC inter-codes P frames against earlier pictures, so one dropped packet
    corrupts every following frame until the next I frame. Two rules keep the
    decoder chain valid and the frames usable:

      * the socket is NOT conflated: every packet is decoded in order (conflate
        keeps only the newest message and silently drops the reference frames);
      * a gap in `encodeId` throws the decoder away and re-primes it from the
        next keyframe instead of decoding against missing references.

    `last_keyframe` reports whether the returned frame was intra-coded, and
    `has_keyframes=True` tells the main loop it may wait for one.
    """
    def __init__(self, addr: str = "127.0.0.1", conflate: bool = False, wide: bool = False):
        import av
        self.addr = addr
        self.conflate = conflate
        self.codec = av.CodecContext.create("hevc", "r")
        self.seen_iframe = False
        self.last_eid = -1
        self.frame_cnt = 0
        self._fallback_tried = False
        self.has_keyframes = True
        self.last_keyframe = False
        self.keyframe_count = 0
        self.resync_count = 0
        # Start with requested stream; fallback to roadEncodeData if no data arrives
        self.stream_name = "wideRoadEncodeData" if wide else "roadEncodeData"
        self.sock = messaging.sub_sock(self.stream_name, None, addr=addr, conflate=conflate)
        self._no_data_count = 0
        print(f"[tl] ZMQ: subscribing {self.stream_name} from {addr} (conflate={conflate})")

    def read(self):
        # Check for data with a short timeout instead of blocking forever
        msgs = messaging.drain_sock(self.sock, wait_for_one=False)
        if not msgs:
            self._no_data_count += 1
            # If wide stream requested but no data after ~3s, fall back to road
            if self.stream_name == "wideRoadEncodeData" and self._no_data_count > 300 \
               and not self._fallback_tried:
                print(f"[tl] WARN: no data from {self.stream_name}, falling back to roadEncodeData")
                self.stream_name = "roadEncodeData"
                self.sock = messaging.sub_sock(self.stream_name, None, addr=self.addr, conflate=self.conflate)
                self._fallback_tried = True
                self._no_data_count = 0
                # Reset decoder for new stream
                import av
                self.codec = av.CodecContext.create("hevc", "r")
                self.seen_iframe = False
                self.last_eid = -1
            time.sleep(0.01)
            return None
        self._no_data_count = 0

        import av
        latest = None
        latest_is_key = False
        for evt in msgs:
            evta = getattr(evt, evt.which())
            eid = int(evta.idx.encodeId)
            is_key = bool(evta.idx.flags & 8)  # V4L2_BUF_FLAG_KEYFRAME

            if self.last_eid != -1 and eid != self.last_eid + 1:
                # Packets were lost: every following P frame references data we
                # never saw. Drop the decoder and wait for the next keyframe.
                self.resync_count += 1
                self.codec = av.CodecContext.create("hevc", "r")
                self.seen_iframe = False
            self.last_eid = eid

            if not self.seen_iframe:
                if not is_key:
                    continue
                try:
                    self.codec.decode(av.packet.Packet(evta.header))
                except Exception:
                    continue
                self.seen_iframe = True

            try:
                frames = self.codec.decode(av.packet.Packet(evta.data))
            except Exception:
                # A broken packet poisons the reference chain; re-prime.
                self.seen_iframe = False
                continue
            if not frames:
                continue

            # Decode every packet to keep the chain intact, but hand the main
            # loop only the newest picture from this drain.
            latest = frames[-1].to_ndarray(format="bgr24")
            pict_type = _decoded_frame_pict_type(frames[-1])
            latest_is_key = is_key if pict_type is None else pict_type == "I"

        if latest is None:
            return None
        self.frame_cnt += 1
        self.last_keyframe = latest_is_key
        if latest_is_key:
            self.keyframe_count += 1
        return latest


# ── Sharpest-frame picker ────────────────────────────────────────────
# Exposure time is chosen by the camera's AE from scene luminance, so a frame
# taken in a garage, under a bridge or at night can be motion-blurred even in
# daylight. The detector only gets one frame per tick while the camera delivers
# several, so instead of inferring on whichever frame happens to be due, score
# every candidate cheaply and keep the sharpest one from the current tick.
SHARPNESS_WIDTH = 320          # downscale target: 1080p -> 320x180 costs ~1.5 ms
PICK_SHARPEST_MAX_AGE_S = 0.5  # never hand the model a frame older than this
PICK_SHARPEST_MIN_GAIN = 1.05  # require a real gain, not a rounding wobble
PICK_STATS_INTERVAL_S = 60.0   # diagnostic line cadence


def frame_sharpness(frame) -> float:
    """Variance of the Laplacian on a downscaled gray frame; higher = sharper.

    Laplacian variance is the standard cheap focus measure: blurring an edge
    spreads its energy over more pixels and lowers the variance. Within one
    detection tick the scene (and therefore its contrast) is essentially
    unchanged, so the raw score is comparable between the frames being ranked.
    """
    if frame is None or frame.size == 0:
        return 0.0
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    if w > SHARPNESS_WIDTH:
        nh = max(1, int(round(h * SHARPNESS_WIDTH / w)))
        gray = cv2.resize(gray, (SHARPNESS_WIDTH, nh), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(gray, cv2.CV_32F).var())


# ── Auto data collector (heuristic labels from vehicle speed) ─────
class AutoCollector:
    STOP_SPEED = 0.5      # km/h – below this is "stopped"
    GO_SPEED   = 5.0      # km/h – above this is "moving"
    HOLD_TIME  = 4.0      # seconds – how long stopped before RED event
    SAVE_GAP   = 2.0      # seconds – min gap between saves of same class

    def __init__(self, save_dir: str):
        self.save_dir = save_dir
        self._state = "MOVING"       # MOVING → STOPPING → STOPPED → ACCELERATING
        self._v_ego = 0.0
        self._stop_since = 0.0       # when STOPPING started
        self._last_save = {"red": 0.0, "green": 0.0, "unknown": 0.0}
        self._n_saved  = {"red": 0, "green": 0, "unknown": 0}
        for tag in ("red", "green", "unknown"):
            os.makedirs(os.path.join(save_dir, "raw", tag), exist_ok=True)

    def feed_speed(self, v_ego: float, t: float):
        self._v_ego = v_ego
        prev = self._state

        if v_ego < self.STOP_SPEED:
            if self._state in ("MOVING", "ACCELERATING"):
                self._state = "STOPPING"
                self._stop_since = t
            elif self._state == "STOPPING" and t - self._stop_since >= self.HOLD_TIME:
                self._state = "STOPPED"
        elif v_ego > self.GO_SPEED:
            if self._state in ("STOPPING", "STOPPED"):
                self._state = "ACCELERATING"
            elif self._state != "MOVING":
                self._state = "MOVING"
        else:
            # Between 0.5 and 5 – coasting, no state transition
            pass

        return self._state != prev  # state changed

    def should_save_red(self, t: float) -> bool:
        return (self._state == "STOPPED"
                and t - self._last_save["red"] >= self.SAVE_GAP)

    def should_save_green(self, t: float) -> bool:
        return (self._state == "ACCELERATING"
                and t - self._last_save["green"] >= self.SAVE_GAP)

    def save(self, frame, tag: str, t: float):
        self._n_saved[tag] += 1
        self._last_save[tag] = t
        n = self._n_saved[tag]
        fname = f"{tag}_{n:04d}_{time.strftime('%H%M%S')}.jpg"
        path = os.path.join(self.save_dir, "raw", tag, fname)
        cv2.imwrite(path, frame)
        return path

    def status_line(self):
        return f"[collect] state={self._state}  v={self._v_ego:.1f}  red={self._n_saved['red']}  green={self._n_saved['green']}"


# ── Detection-triggered snapshots (the opposite of continuous recording) ──
SNAPSHOT_PARAM = "VisionSignSnapshot"
SNAPSHOT_DIR_ENV = "TL_SNAPSHOT_DIR"
SNAPSHOT_TRIGGER_KINDS = ("limit", "end", "warning")
SNAPSHOT_INDEX_HEADER = "iso_time,uptime_s,camera,speed_kph,class_id,class_name,conf,cx,cy,w,h,image\n"


def default_snapshot_dir() -> str:
  """Next to realdata/models: /data/media/0 on the car, ~/.commaspmaster/media/0 on the PC.

  Derived from the project's own log root instead of a hardcoded "/data/media/0":
  the PC port keeps everything under ~/.commaspmaster/media/0 (that is where
  realdata, models and osm live), and "/data" does not exist there at all.
  """
  override = os.environ.get(SNAPSHOT_DIR_ENV)
  if override:
    return override
  try:
    from openpilot.common.hardware.hw import Paths
    base = os.path.dirname(Paths.log_root().rstrip("/"))
  except Exception:
    base = "/data/media/0" if os.path.isdir("/data/media/0") else os.path.expanduser("~")
  return os.path.join(base, "traffic_light_snapshots")


class SignSnapshotter:
  """Save ONE frame per sign sighting instead of recording the whole drive.

  A continuous recording at 20 fps is tens of GB per trip and ~all of it is empty
  road. What the next training round actually needs is the few hundred frames
  where a sign *was* there, so the detection itself is the trigger:

  * only road-sign classes trigger (限速 / 解除限速 / 4 个警告标志); traffic lights
    never do — they already have 99% recall and 5k+ frames of their own
  * edge-triggered: a class must have been absent for `gap` seconds before it can
    save again, so one sign that stays in view for 5 s yields exactly one image
  * at most one image per detection tick, carrying *every* box in that frame
    (lights included) so the label file is complete
  * saved at full resolution with a YOLO label in the deployed class order plus
    an `index.csv` row, so the folder is directly retrainable
  * grouped into one self-contained dataset per local date (`YYYY-MM-DD/`), so
    a day that has already been reviewed can be moved or deleted on its own
  * hard caps (files / megabytes) so a long trip cannot fill the disk

  Encoding happens on a worker thread: a JPEG write must never add latency to the
  detection loop that feeds the car.
  """

  GAP_S = 4.0             # a class must be unseen this long to count as new
  MIN_INTERVAL_S = 0.8    # floor between two writes, even across classes
  MAX_FILES = 4000
  MAX_MB = 2048

  def __init__(self, out_dir: str, names: dict[int, str], num_classes: int,
               gap: float = GAP_S, min_interval: float = MIN_INTERVAL_S,
               max_files: int = MAX_FILES, max_mb: float = MAX_MB,
               clock=None):
    self.root = Path(out_dir)
    self._clock = clock or time.localtime

    # Each local date gets its own self-contained YOLO dataset.  Keeping the
    # images/labels/index in a day folder means a day that has already been
    # reviewed can be moved or deleted without touching the rest.
    self._day = ""
    self._day_dir = self.root
    self._img_dir = self.root / "images"
    self._lbl_dir = self.root / "labels"
    self._index_path = self.root / "index.csv"

    self.names = dict(names)
    self.num_classes = int(num_classes)
    self.gap = gap
    self.min_interval = min_interval
    self.max_files = max_files
    self.max_bytes = int(max_mb * 2 ** 20) if max_mb > 0 else 0

    self._last_seen: dict[str, float] = {}
    self._last_write = 0.0
    self._accepted = 0        # queued + written, counted on the main thread so the
                              # cap and the file names never depend on the worker
    self._saved = 0
    self._bytes = 0
    self._dropped = 0
    self._full = False
    self._lock = threading.Lock()

    self._q: queue.Queue = queue.Queue(maxsize=2)
    self._worker = threading.Thread(target=self._run, name="tl-snapshot", daemon=True)
    self._worker.start()

  def _ensure_day(self, day: str):
    """Create (or switch to) the dataset folder for a local date."""
    if day == self._day:
      return
    day_dir = self.root / day
    img_dir = day_dir / "images"
    lbl_dir = day_dir / "labels"
    img_dir.mkdir(parents=True, exist_ok=True)
    lbl_dir.mkdir(parents=True, exist_ok=True)
    index_path = day_dir / "index.csv"
    if not index_path.exists():
      index_path.write_text(SNAPSHOT_INDEX_HEADER)
    self._day = day
    self._day_dir = day_dir
    self._img_dir = img_dir
    self._lbl_dir = lbl_dir
    self._index_path = index_path
    self._write_data_yaml(day_dir)

  # ── public ────────────────────────────────────────────────────────
  def update(self, frame, detections, t: float, camera: str = "road",
             speed_kph: float = 0.0):
    """Called every detection tick. Returns a dict when a frame was queued."""
    if frame is None or not detections:
      return None
    if self._full:
      return None

    candidates = [d for d in detections if d.get("kind") in SNAPSHOT_TRIGGER_KINDS]
    if not candidates:
      return None

    # Rate floor first: do not consume the edge, so the next tick still sees it.
    if self._last_write and t - self._last_write < self.min_interval:
      return None

    fresh: dict[str, dict] = {}
    for d in candidates:
      key = str(d.get("name") or d.get("class_id"))
      prev = self._last_seen.get(key)
      self._last_seen[key] = t
      if prev is not None and t - prev < self.gap:
        continue
      held = fresh.get(key)
      if held is None or d["conf"] > held["conf"]:
        fresh[key] = d
    if not fresh:
      return None

    with self._lock:
      if self.max_files > 0 and self._accepted >= self.max_files:
        self._full = True
      if self.max_bytes > 0 and self._bytes >= self.max_bytes:
        self._full = True
    if self._full:
      print(f"[snap] 达到上限（{self._accepted} 张 / {self._bytes / 2**20:.0f} MB），停止保存：{self.root}")
      return None

    H, W = frame.shape[:2]
    label_lines = []
    for d in detections:
      bw, bh = (d["x2"] - d["x1"]) / W, (d["y2"] - d["y1"]) / H
      cx, cy = (d["x1"] + d["x2"]) / 2.0 / W, (d["y1"] + d["y2"]) / 2.0 / H
      if bw <= 0 or bh <= 0:
        continue
      label_lines.append(f"{int(d['class_id'])} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")
    if not label_lines:
      return None

    now = self._clock()
    day = time.strftime("%Y-%m-%d", now)
    try:
      self._ensure_day(day)
    except OSError as e:
      self._dropped += 1
      print(f"[snap] 无法创建日期目录 {self.root / day}: {type(e).__name__}: {e}")
      return None

    self._last_write = t
    stamp = time.strftime("%Y%m%d_%H%M%S", now)
    tag = "_".join(sorted(k.replace(" ", "") for k in fresh))[:40]
    stem = f"{stamp}_{camera}_{tag}_{self._accepted:05d}"
    iso = time.strftime("%Y-%m-%d %H:%M:%S", now)
    rows = []
    for key, d in fresh.items():
      bw, bh = (d["x2"] - d["x1"]) / W, (d["y2"] - d["y1"]) / H
      cx, cy = (d["x1"] + d["x2"]) / 2.0 / W, (d["y1"] + d["y2"]) / 2.0 / H
      rows.append(f"{iso},{t:.1f},{camera},{speed_kph:.1f},{int(d['class_id'])},"
                  f"\"{key}\",{d['conf']:.3f},{cx:.4f},{cy:.4f},{bw:.4f},{bh:.4f},{stem}.jpg")

    payload = {
      "stem": stem,
      "img_dir": self._img_dir,
      "lbl_dir": self._lbl_dir,
      "index_path": self._index_path,
      "frame": frame.copy(),          # the loop keeps drawing on `frame`
      "label": "\n".join(label_lines) + "\n",
      "rows": rows,
      "names": sorted(fresh),
    }
    try:
      self._q.put_nowait(payload)
      self._accepted += 1
    except queue.Full:
      self._dropped += 1
      return None
    return {"path": str(self._img_dir / f"{stem}.jpg"), "names": payload["names"],
            "conf": max(d["conf"] for d in fresh.values())}

  def status_line(self) -> str:
    pending = self._q.qsize()
    mb = self._bytes / 2 ** 20
    size = f"{mb:.1f} MB" if mb >= 1 else f"{self._bytes / 1024:.0f} KB"
    return (f"[snap] 已存 {self._saved} 张 {size}  "
            f"待写 {pending}  丢弃 {self._dropped}")

  def close(self):
    try:
      self._q.put(None, timeout=1.0)
    except queue.Full:
      pass
    self._worker.join(timeout=3.0)

  # ── worker ────────────────────────────────────────────────────────
  def _run(self):
    while True:
      item = self._q.get()
      if item is None:
        return
      try:
        self._write(item)
      except Exception as e:  # noqa: BLE001 - a bad frame must not kill the daemon
        print(f"[snap] 写盘失败 {item['stem']}: {type(e).__name__}: {e}")

  def _write(self, item: dict):
    img_path = item["img_dir"] / f"{item['stem']}.jpg"
    ok = cv2.imwrite(str(img_path), item["frame"],
                     [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
      raise IOError(f"cv2.imwrite 失败: {img_path}")
    (item["lbl_dir"] / f"{item['stem']}.txt").write_text(item["label"])
    size = img_path.stat().st_size
    with self._lock:
      self._saved += 1
      self._bytes += size
    with item["index_path"].open("a") as f:
      for row in item["rows"]:
        f.write(row + "\n")

  def _write_data_yaml(self, day_dir: Path):
    """Make one day's folder a YOLO dataset so it can be trained on as-is."""
    names = [self.names.get(i, f"class {i}") for i in range(self.num_classes)]
    if any(n.startswith("class ") for n in names):
      return   # unreadable class table: skip, do not lie
    quoted = ", ".join(json.dumps(n, ensure_ascii=False) for n in names)
    (day_dir / "classes.txt").write_text("\n".join(names) + "\n")
    (day_dir / "data.yaml").write_text(
      "# auto-written by pc_traffic_light.py: detection-triggered snapshots\n"
      "# train-only by design: validate on the real TT100K other+test split,\n"
      "# never on these frames (they are the ones the model already gets right).\n"
      f"path: {day_dir.resolve()}\n"
      "train: images\n"
      "val: images\n"
      f"nc: {self.num_classes}\n"
      f"names: [{quoted}]\n")


# ── Main ─────────────────────────────────────────────────────────────
def parse_cpu_list(spec: str) -> list[int]:
    """'0-5,8-13' -> [0,1,2,3,4,5,8,9,10,11,12,13]."""
    cpus: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            cpus.update(range(int(lo), int(hi) + 1))
        else:
            cpus.add(int(part))
    return sorted(cpus)


def default_cpu_affinity() -> list[int]:
    """Keep the 1 Hz advisory YOLO off the cores the driving path uses.

    modeld's main thread is pinned to CPU 7 (config_realtime_process(7, 54)),
    camerad to CPU 6, and modeld's warp worker defaults to CPU 5.  On SMT
    machines 13/14/15 are their siblings.  Use the current affinity mask as the
    base so this stays valid on smaller PCs.
    """
    try:
        available = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        available = list(range(os.cpu_count() or 1))
    reserved = {5, 6, 7, 13, 14, 15}
    return [c for c in available if c not in reserved] or available


def apply_cpu_affinity(cpus: list[int], *, log: bool = True) -> int:
    """Apply *cpus* to every thread that already exists in this process.

    ``os.sched_setaffinity(0, ...)`` only changes the calling thread.  OpenCV
    and ZMQ can create their worker threads at import time, before main() gets
    a chance to set the mask, so those threads would otherwise stay on 0-15 and
    steal time from modeld/camerad.  Threads created later inherit the calling
    thread's mask, but binding the existing pool explicitly makes startup
    deterministic.
    """
    try:
        tids = [int(t) for t in os.listdir("/proc/self/task")]
    except OSError:
        tids = [0]

    bound = 0
    for tid in tids:
        try:
            os.sched_setaffinity(tid, cpus)
            bound += 1
        except (ProcessLookupError, OSError):
            # A short-lived thread may disappear between listdir() and the
            # syscall; it is harmless.
            pass
    if log:
        print(f"[tl] CPU affinity: {cpus} ({bound} existing threads)")
    return bound


def parse_args():
    parser = argparse.ArgumentParser(description="PC-side single-model road vision")
    parser.add_argument("--model", default=None,
                        help=f"developer override for the detector file; default {MODEL_ONNX}")
    parser.add_argument("--conf", type=float, default=None,
                        help=f"confidence threshold (default {MODEL_CONF})")
    parser.add_argument("--imgsz", type=int, default=512,
                        help="fallback inference size; the size baked into the ONNX model wins")
    parser.add_argument("--udp-port", type=int, default=7706, help="carrot_man UDP port")
    parser.add_argument("--zmq-addr", default="127.0.0.1",
                        help="ZMQ address for roadEncodeData")
    parser.add_argument("--skip", type=int, default=19, help="process every N frames (20fps camera → ~1Hz)")
    parser.add_argument("--display", action="store_true", help="show detection window")
    parser.add_argument("--save-dir", default=None,
                        help="save annotated frames to this dir for data collection")
    parser.add_argument("--snapshot-dir", default=None,
                        help="detection-triggered snapshot folder (default: "
                             f"${SNAPSHOT_DIR_ENV} or {default_snapshot_dir()}); "
                             f"only writes while the {SNAPSHOT_PARAM} setting is on")
    parser.add_argument("--wide", action="store_true",
                        help="use wide road camera instead of main road camera")
    parser.add_argument("--log-dir", default=None,
                        help="save CSV detection log to this dir for offline analysis")
    parser.add_argument("--no-signs", action="store_true",
                        help="do not publish speed signs (lights only)")
    parser.add_argument("--threads", type=int, default=int(os.environ.get("TL_THREADS", "4")),
                        help="cap OpenCV CPU threads (0 = all cores). The 1280 model eats ~12 cores and "
                             "starves the driving model; 4 keeps inference under the 0.3 s keep-alive "
                             "with a fraction of the CPU. Env: TL_THREADS")
    parser.add_argument("--cpus", default=os.environ.get("TL_CPUS", "auto"),
                        help="CPU affinity for the detector, e.g. '0-4,8-12'. 'auto' excludes "
                             "modeld warp CPU 5, camerad CPU 6, modeld CPU 7 (and SMT siblings 13/14/15). "
                             "Env: TL_CPUS")
    parser.add_argument("--no-pick-sharpest", dest="pick_sharpest", action="store_false",
                        help="infer on the frame that is due instead of the sharpest frame "
                             "seen since the last inference (default: pick sharpest)")
    return parser.parse_args()


# ── Keep-alive constraint ────────────────────────────────────────────
# carrot_serv runs its command loop at 10 Hz and clears traffic_state after
# 5 ticks (0.5 s) without a DETECT packet. The configured frame skip alone
# (19-30 frames at 20 fps ≈ 1-1.5 s) is far slower than that, so the state
# used to drop back to "none" between inferences. Cap the wall-clock gap
# between inferences instead of trusting the frame skip.
MAX_DETECT_INTERVAL = 0.3  # seconds (UDP keep-alive cadence for carrot_serv)
RAW_DETECT_INTERVAL = 0.5  # seconds (2 Hz TL/sign inference on raw NV12; UDP keep-alive stays <=0.3s)
OBS_DETECT_INTERVAL = 0.5  # seconds (2 Hz small-obstacle inference, staggered off TL ticks)
OBS_STAGGER_S = 0.15       # seconds (min gap after TL inference to avoid GPU contention with BigVIEW)

# HEVC keyframes arrive once per GOP: 20 frames on the main road camera, 30 on
# the wide one (loggerd/loggerd.h), i.e. 1.0 s / 1.5 s at 20 fps. Inference is
# aligned to those I frames because they carry no motion-compensation error.
# 1.2 s is longer than the main-camera GOP, so a healthy stream never falls
# back; the wide camera still gets one fallback frame per GOP. If no keyframe
# shows up at all (broken stream, encoder restart) inference continues at this
# interval instead of stalling.
KEYFRAME_STALE_S = 1.2  # seconds

def main():
    args = parse_args()
    # This is a background perception feed: its results are advisory, so the
    # UI (rendering) and the control loops must never wait on it for CPU.
    # A lower scheduling priority gives every core to them under load; with
    # idle cores it changes nothing.
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass

    # The driving path owns CPU 6 (camerad) and CPU 7 (modeld).  Keep this
    # advisory detector off those cores instead of letting OpenCV's worker
    # threads spread over the whole machine.
    cpus: list[int] = []
    try:
        cpus = default_cpu_affinity() if args.cpus.strip().lower() == "auto" else parse_cpu_list(args.cpus)
    except (AttributeError, OSError, ValueError) as e:
        print(f"[tl] WARN: could not set CPU affinity ({args.cpus!r}): {e}")

    if args.threads > 0:
        # 20 cores at 1280 buys ~140 ms but burns ~12 cores; the driving model needs
        # them more than this 1 Hz detector does.
        cv2.setNumThreads(args.threads)
        print(f"[tl] OpenCV threads capped at {args.threads}")

    # Bind after cv2.setNumThreads() so OpenCV's already-created pool is included.
    if cpus:
        try:
            apply_cpu_affinity(cpus)
        except (AttributeError, OSError, ValueError) as e:
            print(f"[tl] WARN: could not set CPU affinity ({args.cpus!r}): {e}")

    # Read skip from Params (overrides --skip if set)
    try:
        skip_val = int(Params().get("TrafficLightSkip", return_default=True) or 0)
        if skip_val > 0:
            args.skip = skip_val
    except Exception:
        pass

    model_path = args.model or MODEL_ONNX
    model = load_model(model_path, imgsz=args.imgsz)
    device = getattr(model, "backend_name", "opencv-dnn")
    obs_detector = Oiv7ObstacleDetector(wide=args.wide)

    # Speed signs go to the memory params speed_limit_resolver already reads.
    # Params() here is the ephemeral /dev/shm store, same as controlsd's
    # get_memory_params(); the persistent VisionSpeedLimitDetection key stays
    # the user-facing on/off switch.
    sl_publisher = None
    sl_params = None
    sl_enabled = True
    if not args.no_signs:
        try:
            from openpilot.sunnypilot.common.params_memory import get_memory_params
            sl_params = get_memory_params()
            # Map/nav limits veto a normal sign's >20% drop, and the upcoming
            # route is the only thing that may unlock a 匝道/掉头 plate; without
            # them the publisher behaves as before for normal signs.
            limit_ref = LiveLimitReference()
            sl_publisher = SpeedLimitPublisher(sl_params,
                                               reference_provider=limit_ref.limits_kph,
                                               route_context_provider=limit_ref.route_contexts)
        except Exception as e:
            print(f"[tl] WARN: speed-sign publishing unavailable ({e}); lights only")

    # Detection-triggered snapshots. Off by default (the setting is a persistent
    # param), created lazily so a disabled car never grows a folder. Polled at the
    # same 5 s cadence as the speed-sign switch, so the toggle takes effect
    # without restarting the process.
    snapshotter = None
    snapshot_dir = args.snapshot_dir or default_snapshot_dir()
    snap_enabled = False
    snap_gate_checked = 0.0
    if args.snapshot_dir:
        print(f"[snap] snapshot dir: {snapshot_dir}")

    if args.conf is None:
        args.conf = MODEL_CONF
    print(f"[tl] using device: {device}")

    # Determine camera source name
    camera_name = "wide_road" if args.wide else "road"

    # 只从数据流取帧 (VisionIPC 共享内存 > ZMQ), 绝不直接打开摄像头。
    # VisionIPC 是首选: camerad 已在采集并产出 NV12, 无需再独占 V4L2 设备。
    source = None
    source_vipc = VisionIPCFrameSource(wide=args.wide)
    for attempt in range(10):
        if source_vipc.connect(timeout=2.0):
            source = source_vipc
            print(f"[tl] using VisionIPC ({camera_name})")
            break
        print(f"[tl] VisionIPC not ready (attempt {attempt + 1}/10), retrying...")
        time.sleep(0.5)
    else:
        print("[tl] VisionIPC unavailable, trying ZMQ...")
        source = ZMQFrameSource(args.zmq_addr, wide=args.wide)
        for _ in range(30):
            if source.read() is not None:
                break
            time.sleep(0.1)
        else:
            print("[tl] ERROR: no frame source available (VisionIPC or ZMQ). Ensure camerad is running; exiting.")
            sys.exit(1)

    # Raw NV12 frames have no I/P distinction: every frame is complete, so the
    # keyframe preference only applies to the HEVC fallback. Print the decision
    # once so a log makes clear which path this run actually took.
    has_keyframes = getattr(source, "has_keyframes", False)
    if has_keyframes:
        print(f"[tl] frame selection: HEVC keyframes (GOP 20/30), "
              f"non-keyframe fallback after {KEYFRAME_STALE_S:.1f}s")
    else:
        print(f"[tl] frame selection: raw NV12 frames (no keyframes), "
              f"skip={args.skip}, keep-alive {MAX_DETECT_INTERVAL:.1f}s")
    if args.pick_sharpest:
        print(f"[tl] sharpest-frame picker: ON "
              f"({SHARPNESS_WIDTH}px Laplacian, max age {PICK_SHARPEST_MAX_AGE_S:.1f}s)")
    else:
        print("[tl] sharpest-frame picker: OFF")

    # Traffic-light colour is mirrored into memory params for the HUD/soundd,
    # which have no carrot_serv to consume the UDP packet.
    traffic_params = sl_params
    if traffic_params is None:
        try:
            from openpilot.sunnypilot.common.params_memory import get_memory_params
            traffic_params = get_memory_params()
        except Exception as e:
            print(f"[tl] WARN: traffic-light state publishing unavailable ({e})")

    udp = UDPSender(args.udp_port, params=traffic_params)

    # Smoothing: keep last 3 detections per position to reduce flicker
    vote_window = deque(maxlen=6)

    # ── CSV log for offline analysis ──────────────────────────────────
    csv_fd = None
    if args.log_dir:
        os.makedirs(args.log_dir, exist_ok=True)
        log_path = os.path.join(args.log_dir, "traffic_light_log.csv")
        write_header = not os.path.exists(log_path)
        csv_fd = open(log_path, "a")
        if write_header:
            csv_fd.write("timestamp,frame_cnt,detect_count,infer_ms,raw_yolo,color_unknown,best_class,best_label,best_conf,best_cx,best_cy,camera,traffic_state,sign_value,sign_conf,sign_end_conf,warn_name,warn_conf\n")
        print(f"[tl] CSV log: {log_path}")

    # ── Auto data collector ─────────────────────────────────────────
    collector = AutoCollector(args.save_dir) if args.save_dir else None

    # ── Vehicle speed (carState via ZMQ, for auto-collect) ─────────
    speed_sock = None
    speed_val  = 0.0
    if collector:
        try:
            speed_sock = messaging.sub_sock("carState", conflate=True, addr=args.zmq_addr)
            print(f"[tl] subscribed to carState for speed ({args.zmq_addr})")
        except Exception as e:
            print(f"[tl] WARN: cannot subscribe carState: {e}")

    # ── Watchdog heartbeat (managed by process_config) ──────────────
    watchdog_path = f"/dev/shm/wd_{os.getpid()}"
    last_wd = 0.0

    print(f"[tl] started  |  skip={args.skip}  conf={args.conf}  imgsz={args.imgsz}  udp=:{args.udp_port}  camera={camera_name}")
    print(f"[tl] watchdog: {watchdog_path}")

    last_detect_t = 0.0
    last_tl_done_t = 0.0
    last_obs_t = 0.0
    last_detect_msg = None
    last_detect_sent_t = 0.0
    last_sl_gate_check = 0.0

    # Sharpest-frame cache: holds the best-scoring frame since the last
    # inference. Reset on every detection tick so a frame is never reused.
    best_frame = None
    best_score = -1.0
    best_t = 0.0
    pick_ticks = 0
    pick_used = 0
    pick_gain = 0.0
    pick_stats_t = time.monotonic()
    try:
        while True:
            # Heartbeat every 5s so the manager knows we're alive
            now = time.monotonic()
            if now - last_wd > 5.0:
                try:
                    with open(watchdog_path, "wb") as f:
                        f.write(struct.pack("Q", time.monotonic_ns()))
                except OSError:
                    pass
                last_wd = now

            # Honour the persistent speed-vision on/off switch without a restart.
            if sl_publisher is not None and now - last_sl_gate_check > 5.0:
                last_sl_gate_check = now
                try:
                    val = Params().get("VisionSpeedLimitDetection", return_default=True)
                    enabled = True if val is None else bool(val)
                except Exception:
                    enabled = True
                if enabled != sl_enabled:
                    sl_enabled = enabled
                    if not enabled:
                        sl_publisher.reset()
                    print(f"[tl] speed-sign publishing {'enabled' if enabled else 'disabled'}")

            # Same treatment for the snapshot switch: read the persistent param
            # every 5 s and build the writer only once it is actually on.
            if now - snap_gate_checked > 5.0:
                snap_gate_checked = now
                try:
                    val = Params().get(SNAPSHOT_PARAM, return_default=True)
                    want = bool(val) if val is not None else False
                except Exception:
                    want = False
                if want != snap_enabled:
                    snap_enabled = want
                    if snap_enabled and snapshotter is None:
                        try:
                            snapshotter = SignSnapshotter(snapshot_dir, model.names,
                                                          model.num_classes)
                            print(f"[snap] 开启：识别到标志就存一帧 -> {snapshot_dir}")
                        except OSError as e:
                            print(f"[snap] 无法创建 {snapshot_dir}（{e}），自动存帧关闭")
                            snap_enabled = False
                    elif not snap_enabled and snapshotter is not None:
                        print(f"[snap] 关闭；{snapshotter.status_line()}")

            # UDP keep-alive: carrot_serv drops traffic_state after 0.5 s
            # without a DETECT packet. Both keyframe-aligned (~1 s) and raw NV12
            # (0.5 s) inference can exceed 0.3 s, so resend the last confirmed
            # result cheaply instead of forcing extra GPU inference passes.
            if last_detect_msg is not None \
               and now - last_detect_sent_t >= MAX_DETECT_INTERVAL:
                udp.send_detect(**last_detect_msg)
                last_detect_sent_t = now

            frame = source.read()
            if frame is None:
                time.sleep(0.01)
                continue
            frame_t = time.monotonic()

            # ── Poll vehicle speed every frame (not skip-filtered) ───────
            if speed_sock is not None:
                msgs = messaging.drain_sock(speed_sock, wait_for_one=False)
                for evt in msgs:
                    cs = getattr(evt, evt.which(), None)
                    if cs is not None and hasattr(cs, "vEgo"):
                        speed_val = cs.vEgo * 3.6  # m/s → km/h

            keyframe = getattr(source, "last_keyframe", True)

            # ── Sharpest-frame cache ────────────────────────────────────
            # Score every candidate frame and remember the sharpest one since
            # the last inference. On the HEVC fallback only I frames qualify:
            # a P frame carries motion-compensation error on top of optical
            # blur, which no sharpness score can undo.
            frame_score = 0.0
            if args.pick_sharpest and (keyframe or not has_keyframes):
                frame_score = frame_sharpness(frame)
                if best_frame is None or frame_score > best_score:
                    best_frame, best_score, best_t = frame, frame_score, frame_t

            if has_keyframes:
                # Prefer I frames: they are complete pictures with no motion
                # compensation error. If no keyframe arrives within
                # KEYFRAME_STALE_S (broken stream / encoder restart), fall back
                # to whatever frame we have so detection does not stall.
                due = keyframe or (now - last_detect_t) >= KEYFRAME_STALE_S
            else:
                # Raw NV12: no keyframes; 2 Hz inference decoupled from 0.3s UDP keep-alive.
                due = (source.frame_cnt % args.skip == 0) or \
                      (now - last_detect_t) >= RAW_DETECT_INTERVAL
            if not due:
                obs_detector.maybe_reconnect(now)
                if obs_detector.active and (now - last_obs_t) >= OBS_DETECT_INTERVAL \
                   and (now - last_tl_done_t) >= OBS_STAGGER_S:
                    obs_detector.detect_and_publish(frame)
                    last_obs_t = time.monotonic()
                continue
            last_detect_t = now

            # Hand the model the sharpest frame from this tick instead of the
            # one that happened to be due. Replacing only when the gain is
            # meaningful keeps the freshest frame in the common case.
            if args.pick_sharpest:
                pick_ticks += 1
                if best_frame is not None:
                    age = frame_t - best_t
                    use_best = best_frame is not frame and age <= PICK_SHARPEST_MAX_AGE_S
                    if use_best and frame_score > 0:
                        use_best = best_score >= frame_score * PICK_SHARPEST_MIN_GAIN
                    if use_best:
                        frame = best_frame
                        pick_used += 1
                        pick_gain += best_score / frame_score if frame_score > 0 else 1.0
                best_frame, best_score, best_t = None, -1.0, 0.0

                if pick_ticks and frame_t - pick_stats_t >= PICK_STATS_INTERVAL_S:
                    pick_stats_t = frame_t
                    pct = 100.0 * pick_used / pick_ticks
                    gain = pick_gain / pick_used if pick_used else 1.0
                    print(f"[tl] sharpest-frame: earlier frame used on {pct:.0f}% of "
                          f"{pick_ticks} ticks (avg {gain:.2f}x sharper)")
                    pick_ticks = pick_used = 0
                    pick_gain = 0.0

            # Detect
            t0 = time.monotonic()
            result = model.detect(frame, args.conf)
            last_tl_done_t = time.monotonic()
            dets = result["dets"]
            signs = result["signs"]
            ends = result["end"]
            warnings = result["warnings"]
            plates = result["plates"]
            raw_yolo = result["raw_yolo"]
            infer_ms = (time.monotonic() - t0) * 1000.0

            # ── Speed signs -> params + UDP SPEEDLIMIT keep-alive ─────────
            published_sign = None
            if sl_publisher is not None and sl_enabled:
                published_sign = sl_publisher.update(signs, now)
                if published_sign is not None:
                    value, conf, cx, cy = published_sign
                    udp.send_speed_limit(value, conf, cx, cy)
                # 解除限速: clear the active value (the publisher caches it for diagnostics)
                end_hit = sl_publisher.update_end_of_limit(ends, now)
                if end_hit is not None:
                    conf, cx, cy = end_hit
                    udp.send_speed_limit_end(conf, cx, cy)
                    print(f"[tl] end-of-limit sign confirmed ({conf:.2f}) - vision limit cleared")

            # ── Warning signs (施工/连续弯路/易滑/铁路道口) -> carrot keep-alive ──
            if warnings:
                best_warn = max(warnings, key=lambda w: w["conf"])
                udp.send_sign(best_warn["code"], best_warn["conf"],
                              best_warn["cx"], best_warn["cy"])

            # ── Detection-triggered snapshots (never a continuous recording) ──
            # One frame per sign sighting, deduped per class, capped on disk. The
            # write happens on the snapshotter's own thread, so the detection loop
            # that feeds the car never waits for a JPEG encode.
            if snap_enabled and snapshotter is not None:
                hit = snapshotter.update(frame, dets + signs + ends + warnings + plates, now,
                                         camera=camera_name, speed_kph=speed_val)
                if hit is not None:
                    print(f"[snap] {hit['path']}  ({', '.join(hit['names'])} "
                          f"{hit['conf']:.2f})")

            # Diagnostics: a light candidate that vanishes between raw decode
            # and NMS output means the boxes were degenerate.
            if raw_yolo > 0 and not dets:
                print(f"[tl] WARN: {raw_yolo} raw light candidates, none survived NMS/cropping")

            # Build all-detections string for UI display. Fields are separated
            # with '|' (not ',') because carrot_serv splits the whole UDP arg
            # on commas — commas here would truncate the list to the first
            # field and the HUD overlay would never see a full detection.
            all_parts = []
            for d in dets:
                label_short = d.get("display_label", d["label"]).replace(" Light", "").replace(" ", "_")
                all_parts.append(f"{d['cls_id']}|{d['cx']:.4f}|{d['cy']:.4f}|{d['conf']:.3f}|{label_short}")
            all_dets_str = ";".join(all_parts)

            # Keep only the highest-confidence traffic light; every other class
            # the single model emits either went to signs (handled above) or was
            # dropped at decode time, so nothing non-light can leak into DETECT.
            best = None
            if dets:
                dets.sort(key=lambda d: (d["conf"], d["is_arrow"]), reverse=True)
                best = next((d for d in dets if d.get("is_tl", True)), None)

            best_label = "none"
            best_class = -1
            if best is not None:
                vote_window.append(best)
                best_label = best["label"]
                best_class = best["cls_id"]

                # Send every inference and cache it: in keyframe mode the next
                # inference may be ~1 s away, so the loop resends this payload
                # to keep carrot_serv's 0.5 s traffic_state alive.
                # Map + Vision fusion: when an active route is running and we are >220m
                # from any known route junction, suppress low-confidence (<0.68) roadside
                # false positives while always keeping high-confidence real lights.
                junc_m = _nearest_route_junction_m()
                if junc_m is not None and junc_m > 220.0 and float(best["conf"]) < 0.68:
                    last_detect_msg = None
                else:
                    last_detect_msg = dict(
                        state=best_label, x=best["cx"], y=best["cy"], conf=best["conf"],
                        detect_count=sum(1 for d in dets if d.get("is_tl", True)),
                        infer_ms=infer_ms, class_id=best_class,
                        camera=camera_name, all_dets=all_dets_str)
                    udp.send_detect(**last_detect_msg)
                    last_detect_sent_t = now
            else:
                vote_window.append(None)
                last_detect_msg = None
                # No UDP when no detection — carrot_serv uses its own timeout to reset traffic_state

            # ── CSV log line (every frame, for offline analysis) ─────────
            if csv_fd is not None:
                ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
                frame_cnt = getattr(source, "frame_cnt", 0)
                best_sign = max(signs, key=lambda s: s["conf"], default=None)
                best_end = max(ends, key=lambda s: s["conf"], default=None)
                best_warn = max(warnings, key=lambda s: s["conf"], default=None)
                csv_row = [
                    ts_str, str(frame_cnt), str(len(dets)), f"{infer_ms:.1f}",
                    str(raw_yolo), str(result["color_unknown"]), str(best_class),
                    best_label, f"{best['conf'] if best else 0:.3f}",
                    f"{best['cx'] if best else 0:.4f}",
                    f"{best['cy'] if best else 0:.4f}", camera_name, best_label,
                    str(best_sign["value"] if best_sign else 0),
                    f"{best_sign['conf'] if best_sign else 0:.3f}",
                    f"{best_end['conf'] if best_end else 0:.3f}",
                    best_warn["code"] if best_warn else "",
                    f"{best_warn['conf'] if best_warn else 0:.3f}",
                ]
                csv_fd.write(",".join(csv_row) + "\n")
                csv_fd.flush()

            # Display
            if args.display:
                for d in dets:
                    color = (0, 255, 0) if "Green" in d["label"] else (0, 0, 255) if "Red" in d["label"] else (0, 255, 255)
                    cv2.rectangle(frame, (d["x1"], d["y1"]), (d["x2"], d["y2"]), color, 2)
                    label = f"{d['label']} {d['conf']:.2f}"
                    cv2.putText(frame, label, (d["x1"], max(10, d["y1"] - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
                for s in signs:
                    cv2.rectangle(frame, (s["x1"], s["y1"]), (s["x2"], s["y2"]), (255, 255, 0), 2)
                    label = f"{s['value']} {s['conf']:.2f}"
                    if s.get("context"):
                        label += f" [{s['context']}]"
                    cv2.putText(frame, label, (s["x1"], max(10, s["y1"] - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 0), 2)
                for p in plates:
                    # Attached plates are drawn in a different colour so it is
                    # obvious which limit box the context was associated with.
                    attached = any(s.get("context_class_id") == p["class_id"] and
                                   s.get("context") == p["code"] for s in signs)
                    color = (0, 255, 0) if attached else (160, 160, 160)
                    cv2.rectangle(frame, (p["x1"], p["y1"]), (p["x2"], p["y2"]), color, 2)
                    cv2.putText(frame, f"{p['code']} {p['conf']:.2f}", (p["x1"], max(10, p["y1"] - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
                for e in ends:
                    cv2.rectangle(frame, (e["x1"], e["y1"]), (e["x2"], e["y2"]), (0, 165, 255), 2)
                    cv2.putText(frame, f"END {e['conf']:.2f}", (e["x1"], max(10, e["y1"] - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 165, 255), 2)
                for w in warnings:
                    cv2.rectangle(frame, (w["x1"], w["y1"]), (w["x2"], w["y2"]), (255, 0, 255), 2)
                    cv2.putText(frame, f"{w['code']} {w['conf']:.2f}", (w["x1"], max(10, w["y1"] - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 255), 2)
                sl = f"SL={published_sign[0] if published_sign else '-'}"
                info = f"infer={infer_ms:.0f}ms  det={len(dets)}  {sl}  dev={device}"
                cv2.putText(frame, info, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
                cv2.imshow("Traffic Light", frame)
                if cv2.waitKey(1) & 0xFF == ord('q'):
                    break

            if infer_ms > 500:
                print(f"[tl] infer={infer_ms:.0f}ms  det={len(dets)}  dev={device}  camera={camera_name}")

            # ── Auto-collect (rate-limited by collector.SAVE_GAP) ────────
            if collector is not None:
                t = time.monotonic()
                changed = collector.feed_speed(speed_val, t)
                if changed:
                    print(collector.status_line())

                tag = None
                if collector.should_save_red(t):
                    tag = "red"
                elif collector.should_save_green(t):
                    tag = "green"

                if tag is not None:
                    path = collector.save(frame, tag, t)
                    print(f"[collect] saved {path}")
    except KeyboardInterrupt:
        print("[tl] shutting down")
    finally:
        if snapshotter is not None:
            snapshotter.close()
            print(snapshotter.status_line())
        if csv_fd is not None:
            csv_fd.close()
        print("[tl] goodbye")


if __name__ == "__main__":
    main()
