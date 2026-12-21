# PC-side single-model road vision

This directory contains the PC-side road detector run by the `pc_traffic_light`
manager process. It reads frames from VisionIPC (or the ZMQ encoded stream as a
fallback) and runs **one** ONNX that produces everything downstream needs:

| Output | Channel | Consumer |
|---|---|---|
| traffic lights | UDP `{"carrotCmd": "DETECT", "carrotArg": "state,cx,cy,conf,..."}` on :7706 | `carrot_serv` → traffic_state / HUD |
| speed-limit signs (confirmed) | memory params `VisionSpeedLimit*` (`/dev/shm/params`) | `speed_limit_resolver` → longitudinal plan + SP HUD speed widget |
| speed-limit signs (confirmed) | UDP `{"carrotCmd": "SPEEDLIMIT", "carrotArg": "km/h,conf,cx,cy"}` | `carrot_serv` → `carrotMan.visionSpdLimit*` capnp fields |
| end-of-limit signs (confirmed) | params cleared (`VisionSpeedLimit=0`, `EndOfLimit=True`) + UDP `{"carrotCmd": "SPEEDLIMITEND", "carrotArg": "conf,cx,cy"}` | `speed_limit_resolver` drops the value at once; `carrot_serv` → `carrotMan.visionSign*` |
| warning signs (confirmed) | UDP `{"carrotCmd": "SIGN", "carrotArg": "NAME,conf,cx,cy"}` | `carrot_serv` → `carrotMan.visionSign*` → HUD advisory only |
| lane-line type (**not trained yet**) | UDP `{"carrotCmd": "LANELINE", "carrotArg": "left,right[,conf]"}`, codes `0 unknown / 1 dashed / 2 solid / 3 double solid` | `carrot_serv` → `carrotMan.visionLineLeft/Right/Age` → 实线 veto for NOA lane changes (guide request + auto-lane-change start) |

## The single model

`openpilot/sunnypilot/assets/vision_models/traffic_light_cn.onnx` — yolo11n
exported at 1280, 11.2 MB, **30 classes as shipped** (run `extend30_1108_0835`,
trained 2026-11-08 from the `train_extend/` data plan in the SMB toolbox):

```
0 red  1 yellow  2 green  3 off  4 wait_on          (S2TLD lights)
5..21  Speed Limit 5 … Speed Limit 120               (TT100K Chinese limits)
22 Speed Limit End      解除限速   pr5…pr100 (all end-of-limit plates merged)
23 Construction         施工       w32
24 Continuous Curves    连续弯路   w24
25 Slippery             易滑       w44
26 Railway Crossing     铁路道口   w40 + w46
27 辅路                 辅路       white plate
28 匝道                 匝道       white plate
29 掉头                 掉头       white plate + blue board
```

The decoder splits these by class *name*, so swapping in a future retrain of the
same class layout needs **no code change**. Adding a name the runtime does not
know is harmless: unknown classes are dropped at decode time.

### Lane-line type (`LANELINE`) — reserved contract for the next retrain

Nothing in the stack can currently tell a solid line from a dashed one: the
driving model outputs four lane lines and two road edges with **no attributes**,
and 高德车机版 exposes no line type either, so `AmapNavi.leftLine/rightLine`
stays empty. That is the one fact that separates "the lane the route wants" from
"the 应急车道", so the car side already listens for it:

```
{"carrotCmd": "LANELINE", "carrotArg": "<left>,<right>[,<conf>]"}
    left / right : 0 unknown, 1 dashed, 2 solid, 3 double solid
                   the marking on ego's own left / right boundary, i.e. the two
                   we would have to cross -- not the outer edge of the road
    sent         : on every inference that still confirms it (same keep-alive
                   style as SPEEDLIMIT). CarrotServ keeps the freshest reading
                   and publishes `carrotMan.visionLineLeft/Right/Age`; readings
                   older than 1 s are ignored by DesireHelper, and the detector
                   owns confirmation, so publish nothing when unsure
```

Association is deliberately left to the sender: report the **two boundaries of
our own lane**, not a list of every dash in view. The detection sits in the
lower corners of the frame where the marking is largest, and modelV2's
`laneLines[1]/[2]` already say where those boundaries are in metres, so the
simplest sender projects those two lines and classifies what it finds inside
each strip.

Downstream behaviour once it arrives: a fresh `2`/`3` on the step side stops a
NOA lane change at both ends (the guide drops the request, `reason="solid"`, and
the auto-lane-change state machine refuses to start it), a fresh `1` unlocks a
map that claims the stretch is solid, and an unknown changes nothing -- unknown
is never read as "dashed". Only the **start** of a change is gated: a car
already straddling the lines always finishes the move.

### Supplementary plates (辅路 / 匝道 / 掉头)

The limit sign itself cannot say whether it belongs to a side road, a ramp or a
U-turn link — only the small plate next to it can. Rather than splitting every
value class into three (which would fragment the training data and break the
`Speed Limit <n>` decoder), plates are **separate classes**:

| Class names recognised | Runtime code | Meaning |
|---|---|---|
| `辅路`, `辅道`, `side road`, `service road`, `frontage road` | `SIDE_ROAD` | not the main carriageway |
| `匝道`, `上匝道`, `下匝道`, `ramp`, `on ramp`, `off ramp`, `slip road` | `RAMP` | ramp link |
| `掉头`, `调头`, `u-turn`, `uturn` | `UTURN` | U-turn link |
| `主路`, `main road`, `mainline` | `MAIN` | alias only — no `主路` class is trained |

`主路` is deliberately **not** a trained class: a main-road limit sign normally
carries no plate, the runtime treats `MAIN` exactly like "no plate", and
`主路`/`辅路` are the most confusable pair in the label set (two white CJK
characters, same size). A `辅路` read as `主路` would silently lose the maneuver
gate, so the name stays in the alias table for forward compatibility only.

The shipped 30-class model already carries all three (`27`/`28`/`29`), so this
path is live: same yolo11n, 3 extra outputs — no second model, no second
inference, no OCR. At runtime `attach_sign_contexts()`
associates a plate box with the limit box directly above it (horizontal overlap
of the narrower box ≥ 0.35, vertical gap ≤ 2.5 sign heights) and stores
`context` on the limit box only. All boxes keep their own class id, so snapshot
labels stay retrainable.

A plate is **not** merged into the value: the sign is still `Speed Limit 40` with
`context = RAMP`. The publisher then decides whether it may apply (next section).

### Map / carrot-man cross-check

`SpeedLimitPublisher` reads valid map/nav limits once per tick from
`liveMapDataSP` (current limit, plus the limit ahead when ≤ 300 m, message
received within the last 10 s) and `carrotMan.navSpdLimit` (km/h, with
`navSpdLimitAge` ≤ 10 s). `carrotMan.navSpdLimit` is tied to the road it was
accepted on by `carrot_serv`, so a navigation keep-alive from the previous road
is published as 0 and cannot veto a new vision reading. A reading is
**corroborated** when it is within ±10% (or 5 km/h) of any reference.

Two cases are rejected — the previous confirmed limit is held instead, and the
status line shows the reason (`ignored 40 (ramp plate, route is ramp, uturn)` or
`ignored 40 (side_road plate, route has no matching maneuver)`):

* a plate-tagged read whose category does not exactly match the **immediate**
  upcoming maneuver (only the primary `maneuverType`/`maneuverModifier` counts,
  never the later items in `allManeuvers`; the maneuver must be within **1 km** —
  farther away the plate is not legible and no limit should be confirmed from
  it). Matching is exact by category:
  * `off ramp` / `on ramp` / `exit` / `merge` → only a `RAMP` plate may apply;
  * `turn` with a non-U-turn, non-straight modifier (e.g. right/left) → only a
    `SIDE_ROAD` plate (辅路) may apply;
  * `turn` + `uturn` (or a U-turn in the type) → only a `UTURN` plate;
  * a generic `fork` is ambiguous (AMap uses it for both carriageways) and
    unlocks nothing; `straight`/no maneuver unlocks nothing.

  Examples: a U-turn sign seen during a right turn does not apply, a ramp sign
  during a side-road turn does not apply, and a matching map value alone is
  never enough — the same 40 can exist on a ramp we are not taking;
* for a normal (or `MAIN`-tagged) sign, any value more than **20% below the
  highest valid reference** when no reference corroborates it.

A route-confirmed ramp/side-road/U-turn reading bypasses the 20% rule on
purpose: braking from 100 to a 40 ramp limit is exactly what the route says is
coming. That also means the sign must be seen while the maneuver is active, so
it cannot be confirmed out of context.

Corroborated values apply immediately (still after the normal temporal
confirmation). With no map/nav data at all — no phone, no map, stale GPS — an
untagged sign publishes exactly as before (camera-only), while a plate-tagged
`SIDE_ROAD`/`RAMP`/`UTURN` reading is held because nothing can confirm that the
car is entering that carriageway.

The control side repeats the guard independently in `SpeedLimitResolver`, which
already subscribes to the needed messages (`liveMapDataSP`, `carrotMan`,
`gpsLocation`). References there are `liveMapDataSP` (GPS younger than
`LIMIT_MAX_MAP_DATA_AGE`, current + ≤300 m ahead) and
`carrotMan.navSpdLimit` (**km/h**, with `navSpdLimitAge` ≤
`LIMIT_CARROT_NAV_DATA_AGE`). A vision value that is not corroborated and is more
than 20% below the highest reference is not used: the resolver keeps the previous
vision value (`_vision_solution_last`) or falls through to the map/car source.
This covers `vision_priority`, `vision_only` and `combined` without touching the
policy logic. Plate context exists only in the detector, so the route gate above
is enforced where it is known — before `VisionSpeedLimit*` is written — and the
resolver sees only values that already passed it.

There is deliberately **no model selector any more** (the `TrafficLightModel`
param, the "YOLO Model" UI buttons, YOLO-World, `best.onnx` and
`speed_limit_vision.onnx` are all removed — they failed on Chinese roads or
duplicated work). `--model` remains as a developer override only.

Latest 30-class run (`extend30_1108_0835`, epoch 119, val): precision 0.817,
recall 0.831, mAP50 0.842, mAP50-95 0.649 across all classes — same 1125-image /
2188-box split as the previous 30-class run (`extend30_1105_1927`: P 0.868 /
R 0.735 / 0.831 / 0.654), so recall +9.6 points and mAP50 +1.1 for precision
-5.1 and mAP50-95 -0.5. On the 72 labelled road-snapshot frames at the shipped
conf 0.30 the speed-limit boxes go from P 0.779 / R 0.779 to P 0.807 / R 0.846
(and P 0.890 / R 0.779 at conf 0.50); those frames are part of train, so treat
that as a regression check rather than a holdout. The 11 road frames where a
passenger coach's painted-on "100" decal had been labelled as a speed sign were
converted to empty negatives before this run: the previous model read that decal
at conf 0.30–0.72, the shipped model detects nothing there at 0.30.
**The plate classes are not covered by that number**:
validation stays TT100K
`other`+`test`, which contains no 辅路/匝道/掉头 boxes (`Speed Limit 65` is absent
for the same reason), so plate accuracy is unmeasured until the road-test
snapshots are labelled. The earlier
22-class asset measured 99.2% light recall at 0.01 false positives/frame (444
held-out S2TLD frames, conf 0.30); re-run that benchmark and the per-class sign
mAP before quoting it for this model.

CPU cost is the real limit on the car: at 1280 inference takes ~121 ms on 4
threads but burns ~12 cores when uncapped. `TL_THREADS=4` (or `--threads 4`) is
the shipped default; inference must stay under the 0.3 s keep-alive carrot uses.

### Frame selection

VisionIPC is the primary source and delivers raw NV12, so every frame is a
complete image and there is no keyframe to wait for. The ZMQ HEVC fallback is
different: P frames depend on earlier pictures, so the socket is not conflated,
packet gaps force a decoder resync, and inference is aligned to I frames
(GOP 20 main / 30 wide) with a 1.2 s fallback so a broken stream cannot stall
detection.

On top of that, the detector scores every frame with a 320 px Laplacian
variance (~1.5 ms/frame) and infers on the sharpest frame seen since the last
tick, provided it is at most 0.5 s old and at least 5% sharper than the frame
that was due. This targets motion blur from long AE exposures in garages,
tunnels and at night without changing the camera. `--no-pick-sharpest` turns it
off; a periodic `[tl] sharpest-frame:` line reports how often an earlier frame
was used and by how much it was sharper.

### Sign publishing rules

`SpeedLimitPublisher` confirms before it publishes, and holds until the next
sign:

* a clear sign (value ≥ 50) seen **2 times within 3 s** → publish
* a low-speed sign (value < 50) needs **3 sightings within 4 s**; most roadside
  false positives are in this range
* once published, the value is **sticky**: losing sight of the sign never
  clears it; only a different confirmed sign or an end-of-limit sign changes it
* a different value needs **3 sightings within 5 s**; a drop into a low-speed
  class (below 50 km/h) needs **4 within 6 s**
* if two different limit classes claim the same box with nearly equal
  confidence, both are ignored; the previous value is kept
* a plate-tagged reading (`辅路`/`匝道`/`掉头`) is not added to the sample history
  at all unless the route is actually entering that carriageway; the same applies
  to any >20% drop that the map/nav data does not corroborate, so a repeating
  ramp sign can never accumulate enough hits to win
* the just-left value is cached; a weak immediate return to it is rejected, which
  stops the 80 → 30 → 80 UI flap
* values are km/h signs → stored as m/s in `VisionSpeedLimit`
* the persistent param `VisionSpeedLimitDetection` (Settings → Speed Limit →
  "Vision Speed Limit Detection") gates publishing without a restart

The params are exactly the ones the retired external-model daemon wrote, so
`speed_limit_resolver` (and the SP HUD speed-limit widget it feeds) works
unchanged. Resolution follows the Speed Limit policy setting;
`vision_priority`/`combined` make signs visible immediately.

**解除限速 (`Speed Limit End`) is separate** and skips the hold: 2 sightings
within 3 s (confidence ≥ 0.50) → a UDP `SPEEDLIMITEND` is always sent. If the
ended limit replaced an earlier one (for example roadworks **30** inside a
normal **80**), the cached earlier value is restored and published as a normal
limit. If there was no earlier value, `VisionSpeedLimit=0`,
`SupportCount=0`, `EndOfLimit=True` clear it, and the status shows
`END (was 80 km/h)` for diagnostics. Set
`SpeedLimitPublisher.RESTORE_PREVIOUS_ON_END = False` if end signs should always
clear instead.

**Warning signs** (`Construction` / `Continuous Curves` / `Slippery` /
`Railway Crossing`) publish UDP `SIGN` with a keep-alive while the sign stays in
view. They are **advisory only**: nothing here touches the longitudinal plan, and
warning mode never brakes. The driver's gas/brake always wins; map/nav stays a
suggestion.

## Swapping the detector model

The ONNX loader takes what it needs from the model itself, so any Ultralytics
raw-head detector can be dropped in with `--model`:

| Read from the model | How |
|---|---|
| class names | `onnx` metadata, or that same metadata string scraped from the file bytes when `onnx` is not installed |
| input size | ONNX input dims, otherwise discovered by probing candidate square sizes |
| class count | output shape (`4 + nc`), which also decides the channel/anchor orientation |

Rules:

- the graph must be a raw head, `[1, 4+nc, anchors]` with sigmoid scores and **no**
  NMS baked in: `yolo export ... format=onnx nms=False dynamic=False`
- a class is a traffic light only if its name carries a signal colour
  (`red`/`yellow`/`green`); a class is a speed sign only if its name matches
  `Speed Limit <number>`; a class is an end-of-limit sign if its name matches
  `Speed Limit End` (also accepts `lifted`/`cancel`); a class is a warning sign if
  its name is one of the four above; a class is a supplementary plate if its name
  is one of the plate names above. Everything else is dropped at decode time, so
  a renamed/foreign model can never report a road sign as a traffic light
- class id meanings never fall back to the built-in table when the model ships
  readable names
- if the class count and the class table disagree and no names could be read, the
  process refuses to start instead of guessing meanings

## Direction arrows

The shipped detector cannot tell an arrow from a round lamp: S2TLD has no arrow
labels, and the ONNX decoder maps class name → colour only. A green left-turn
arrow is reported as `Green Light` (advisory-only; warning mode never brakes).
Closing this gap needs arrow classes (BSTLD/LISA crops or self-labelled close-ups),
see `train/README_ALL_IN_ONE.md` in the SMB toolbox for the data plan.

## Detection-triggered snapshots (not a continuous recording)

Recording a whole drive at 20 fps is tens of GB per trip and almost all of it is
empty road. The frames the next training round needs are the ones where a sign
*was* there, so the detector itself is the trigger.

Settings → Speed Limit → **Vision Sign Snapshot** (param `VisionSignSnapshot`,
**off by default**). When on, every detection tick that contains a road sign
writes exactly one frame:

* triggers on 限速 / 解除限速 / 4 个警告标志; **traffic lights never trigger**
  (they already have 5k+ frames and 99% recall); supplementary plates never
  trigger on their own but are labelled when they appear in a triggered frame
  (that is the data the next retrain needs)
* edge-triggered per class: a sign must be absent for 4 s before the same class
  can save again, so one sign that stays in view for 5 s yields one image
* at most one image per tick, and the label carries **every** box in that frame
  (lights included) — otherwise the image would teach "no light here"
* full-resolution JPEG + YOLO label in the deployed class order + `index.csv`
  row, plus a generated `data.yaml`, so each date folder is directly trainable
* grouped by local date (`YYYY-MM-DD/`); after a day has been reviewed it can be
  moved or deleted without touching the other days
* hard caps: 4000 images / 2 GB, then it stops (the caps are constants in
  `SignSnapshotter`, not params)
* encoding runs on the snapshotter's own thread, so a JPEG write never adds
  latency to the detection loop that feeds the car

```
/data/media/0/traffic_light_snapshots/                  # car
~/.commaspmaster/media/0/traffic_light_snapshots/       # PC port (next to realdata/models)
├── 2026-11-11/                            # one self-contained dataset per local date
│   ├── images/  labels/                   # YOLO layout
│   ├── data.yaml  classes.txt             # written on the first save of the day
│   └── index.csv                          # time, speed, class, conf, box
└── 2026-11-12/ ...                        # a new folder after midnight
```

The folder comes from the project's own log root (`Paths.log_root()`), not a
hardcoded `/data/media/0` — the PC port keeps everything under
`~/.commaspmaster/media/0` and has no `/data` at all. Override with
`TL_SNAPSHOT_DIR` or `--snapshot-dir`.

To train on the snapshots, merge them with the real data (they are train-only;
validate on TT100K `other`+`test`, never on the frames the model already gets
right):

```bash
SNAP=~/.commaspmaster/media/0/traffic_light_snapshots      # car: /data/media/0/...
python3 merge_datasets.py --out ~/tl/all_in_one_30 --order class_map.json \
    --add lights=... --add speed=... --add signs=... --add synth=... \
    --add snap="$SNAP/2026-11-11"                           # one date at a time
```

Pass only the date folders you have not processed yet; a reviewed day can then
be archived or deleted on its own.

The older `--save-dir` (`AutoCollector`) is a different thing: it saves red/green
light frames on stop/go events, with no labels.

## CSV log

`--log-dir DIR` writes `DIR/traffic_light_log.csv` per frame: lights
(`best_*`), plus `sign_value,sign_conf` (raw best limit sign that frame, 0 =
none), `sign_end_conf` (best 解除限速 that frame, 0 = none) and
`warn_name,warn_conf` (best warning sign, empty = none).

## Training / re-benchmarking

Everything (S2TLD + curated TT100K sign data, merge script, one-command GPU
trainer, benchmarks) lives in the SMB toolbox `traffic_light_tools/`
(`train/train_all_in_one.sh` produces the 22-class base layout).

The 27-class extension and the 30-class retrain
(`27 辅路 / 28 匝道 / 29 掉头`) both live in
`traffic_light_tools/train_extend/` — one command does
download, data prep, merge, train, ONNX export and the runtime-contract check:

```bash
bash train_extend/train_extend.sh ~/tl
```

It fetches only the 541 TT100K images that contain the five new signs (HTTP Range
against the official zip, ~604 MiB instead of the 19.2 GB archive), synthesises
the zero-sample classes from the official `marks/*.png` icons on real road
backgrounds, and keeps the 22-class data untouched so the light/limit numbers do
not regress.
