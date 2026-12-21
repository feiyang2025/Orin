# Vision model assets

One road-camera model is shipped for the Chinese market; the driver-camera
blind-spot monitor keeps its own small asset. All run through OpenCV DNN on
CPU; no PyTorch/torchvision runtime is required.

| File | Task | Consumer |
| --- | --- | --- |
| `traffic_light_cn.onnx` | detect, 30 classes | `tools/camerastream/pc_traffic_light.py` — **the single model**: `0 red / 1 yellow / 2 green / 3 off / 4 wait_on` lights plus `5..21 Speed Limit 5…120` Chinese signs (yolo11n @1280, 11.2 MB, run `extend30_1108_0835`). Lights go to carrot over UDP; confirmed signs publish `VisionSpeedLimit*` and UDP `SPEEDLIMIT`. `22 Speed Limit End` (解除限速), `23..26` warning signs (施工 / 连续弯路 / 易滑 / 铁路道口) and `27..29` supplementary plates (辅路 / 匝道 / 掉头) are decoded by name — see `tools/camerastream/README.md` and `traffic_light_tools/train_extend/`. Plates are associated to the limit box above them at runtime and only gate the limit when the upcoming maneuver matches. |
| `v_asm_model.onnx` | detect (end2end) | `adj_spot_monitor_vision` daemon — driver-camera adjacent-spot (blind-spot) monitor, `adjacent_car` only, off by default |

## Supplementary-plate classes (shipped)

The shipped 30-class model ends with the three plate classes; they cost no extra
model and no extra inference:

```
27 辅路  28 匝道  29 掉头        (English aliases also accepted)
```

They were trained from synthesised plates on real road backgrounds plus the
`TT100K_plates_real` harvest, so **they are train-only in practice**: the
validation split stays TT100K `other`+`test`, which has no plate boxes, and their
accuracy therefore comes from road-test snapshots rather than from the reported
mAP.

`主路` (`MAIN`) is deliberately not a class: a main-road limit sign normally
carries no plate, the runtime treats `MAIN` exactly like "no plate", and
`主路`/`辅路` are the most confusable pair in the label set. The name stays in
the runtime alias table for forward compatibility only.

They must stay **separate plate classes**; do not create `匝道限速40`-style value
classes. `pc_traffic_light` attaches the plate under a `Speed Limit <n>` box to
that sign (`context`). A plate only applies when the immediate upcoming
carrot-man maneuver matches it exactly within 1 km: `匝道` only on an
off/on-ramp/exit/merge, `辅路` only on a turn onto another road, `掉头` only on a
U-turn; a generic fork or a different maneuver unlocks nothing. Normal signs
still use map / carrot-man limits to suppress a sudden, uncorroborated >20% drop
(publisher and `SpeedLimitResolver`). Retrain data can come from the existing
`VisionSignSnapshot` folder; see `tools/camerastream/README.md` for the full
association and cross-check rules.


## Retired external models (do not re-add)

The pre-integration build carried additional plug-in YOLO models selectable at
runtime:
`best.onnx` + `best.pt` (legacy lights, ~1% recall on Chinese signals),
`speed_limit_vision.onnx` (15-class light fallback), `speed_limit_us_detector.onnx`
+ value/reject classifiers (the U.S. sign pair), and YOLO-World. All are removed;
the merged single model replaced them (the 22-class asset measured 99.2% light
recall at 0.01 FP/frame; limits SL40–SL120 mAP50 0.82–0.98; the shipped 30-class
`extend30_1108_0835` run adds 解除限速, the four warning signs and the three
supplementary plates). The old
`speed_limit_vision` daemon code is kept only as history and is not registered in
the process manager; `VisionSpeedLimit*` params are now produced by
`pc_traffic_light`.

## V-ASM annotation

`v_asm_model.onnx` is intentionally inert until the driver-camera side windows
are annotated. Set `VASMAnnotationConfig` to JSON with the driver-camera frame
size and one polygon per side:

```json
{
  "width": 1928,
  "height": 1208,
  "poly_left": [[120, 360], [420, 360], [460, 820], [80, 820]],
  "poly_right": [[1500, 360], [1810, 360], [1860, 820], [1460, 820]]
}
```

The coordinates are pixels in the driver-camera image, with the origin at the
top-left. `poly_left` and `poly_right` are the window regions where an adjacent
vehicle should appear. They do not need to be rectangles. Enabling
**Vision Adjacent Spot Monitoring** without a valid config only publishes an
inactive state; OEM BSM continues to work normally.

## Replacing the road model

Keep the file name `traffic_light_cn.onnx` or point `MODEL_ONNX` in
`tools/camerastream/pc_traffic_light.py` (or `--model`) at a replacement. The
loader reads class names, input size and class count from the ONNX itself —
raw Ultralytics head export (`nms=False`) required, see
`tools/camerastream/README.md` for the exact rules and retraining data.
