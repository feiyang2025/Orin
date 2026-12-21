openpilot in simulator
=====================

openpilot implements a [bridge](run_bridge.py) that allows it to run in the [MetaDrive simulator](https://github.com/metadriverse/metadrive).

## Launching openpilot
First, start openpilot.
``` bash
# Run locally
./openpilot/tools/sim/launch_openpilot.sh
```

## Bridge usage
```
$ ./run_bridge.py -h
usage: run_bridge.py [-h] [--joystick] [--high_quality] [--dual_camera]
Bridge between the simulator and openpilot.

options:
  -h, --help            show this help message and exit
  --joystick
  --high_quality
  --dual_camera
```

#### Bridge Controls:
- To engage openpilot press 2, then press 1 to increase the speed and 2 to decrease.
- To disengage, press "S" (simulates a user brake)

#### All inputs:

```
| key  |   functionality       |
|------|-----------------------|
|  1   | Cruise Resume / Accel |
|  2   | Cruise Set    / Decel |
|  3   | Cruise Cancel         |
|  r   | Reset Simulation      |
|  i   | Toggle Ignition       |
|  q   | Exit all              |
| wasd | Control manually      |
```

## CAN replay

`replay_data.py` publishes recorded CAN data as `can`, `pandaStates` and
`peripheralState`, standing in for a real panda. Start it before openpilot,
and bypass `pandad` (for example by adding `pandad` to `BLOCK`).

Replay a directory written by the collector (`can_*.npz` segments):

``` bash
python3 openpilot/tools/sim/replay_data.py --data-dir ~/can_recordings/20260521_075751
```

Replay rlogs from `Paths.log_root()` instead, optionally starting partway in:

``` bash
python3 openpilot/tools/sim/replay_data.py --start-offset 30 --speed 1.0
python3 openpilot/tools/sim/replay_data.py --route 00000078--3a04a526a5 --max-seg 9
```

Useful flags: `--speed` to accelerate or slow the replay, `--loop` to restart
the recording, and `--start-offset` to skip the beginning. `FAKE_PANDA_TYPE`,
`FAKE_PANDA_SAFETY_MODEL` and `FAKE_PANDA_ALT_EXP` override the reported panda
state when a platform needs something other than the defaults.

## MetaDrive

### Launching Metadrive
Start bridge processes located in openpilot/tools/sim:
``` bash
./run_bridge.py
```