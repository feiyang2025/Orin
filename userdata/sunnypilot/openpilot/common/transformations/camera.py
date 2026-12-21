import itertools
import numpy as np
from dataclasses import dataclass

import openpilot.common.transformations.orientation as orient


def _read_calib_from_params(param_key: str, width: int, height: int, default_fl: float) -> tuple[float, float, float]:
  """Read the intrinsics (fl, cx, cy) for ``width`` x ``height`` from a param.

  The param is a JSON document shaped like::

    {"fl": 2672, "cx": 960, "cy": 540,
     "calibrations": {"1920x1080": {"fl": 2672, "cx": 960, "cy": 540}}}

  The per-resolution entry wins. When there is no exact match, the closest
  available entry is scaled by the width/height ratio, which is what makes a
  calibration done at one camera resolution usable at another. The top-level
  values are the final fallback.
  """
  from openpilot.common.params import Params
  data = Params().get(param_key)
  if not isinstance(data, dict):
    data = {}

  key = f"{width}x{height}"
  calibs = data.get("calibrations")
  if isinstance(calibs, dict):
    entry = calibs.get(key)
    if isinstance(entry, dict) and "fl" in entry:
      try:
        return float(entry["fl"]), float(entry.get("cx", width / 2.0)), float(entry.get("cy", height / 2.0))
      except (TypeError, ValueError):
        pass

    best_cal = None
    for cal_key, cal_entry in calibs.items():
      if not isinstance(cal_entry, dict):
        continue
      try:
        cal_w, cal_h = (int(v) for v in cal_key.split("x"))
        if cal_w <= 0 or cal_h <= 0:
          continue
        dist = abs(cal_w - width) + abs(cal_h - height)
        if best_cal is None or dist < best_cal[0]:
          best_cal = (dist, cal_w, cal_h, cal_entry)
      except (TypeError, ValueError):
        continue

    if best_cal is not None:
      _, cal_w, cal_h, cal_entry = best_cal
      try:
        fl = float(cal_entry.get("fl", default_fl)) * width / cal_w
        cx = float(cal_entry.get("cx", cal_w / 2.0)) * width / cal_w
        cy = float(cal_entry.get("cy", cal_h / 2.0)) * height / cal_h
        return fl, cx, cy
      except (TypeError, ValueError):
        pass

  try:
    fl = float(data.get("fl", default_fl))
    cx = float(data.get("cx", width / 2.0))
    cy = float(data.get("cy", height / 2.0))
    return fl, cx, cy
  except (TypeError, ValueError):
    return float(default_fl), width / 2.0, height / 2.0


def get_camera_intrinsics_matrix(param_key: str, default_config: "CameraConfig") -> np.ndarray:
  """Return the K matrix for a camera, honouring the calibrated intrinsic param.

  ``param_key`` is ``FcamIntrinsics`` for the telephoto/narrow road camera or
  ``EcamIntrinsics`` for the wide-angle camera. Falls back to the hardware
  default when the param is missing or invalid.
  """
  fl, cx, cy = _read_calib_from_params(param_key, default_config.width, default_config.height,
                                       default_config.focal_length)
  if fl <= 0 or default_config.width <= 0 or default_config.height <= 0:
    return default_config.intrinsics
  return np.array([[fl, 0.0, cx], [0.0, fl, cy], [0.0, 0.0, 1.0]])


def read_intrinsics_fl(param_key: str, default_fl: float, width: int = 1920, height: int = 1080) -> float:
  """Read just the focal length from an intrinsics param (used by calib tools)."""
  fl, _, _ = _read_calib_from_params(param_key, width, height, default_fl)
  return fl


def write_intrinsics(param_key: str, fl: float, width: int, height: int) -> None:
  """Persist a calibrated focal length for one camera resolution.

  Writes both the per-resolution entry and the top-level effective values so
  older readers (and video replay) keep working.
  """
  from openpilot.common.params import Params
  params = Params()
  data = params.get(param_key)
  if not isinstance(data, dict):
    data = {}

  cx, cy = width / 2.0, height / 2.0
  data["fl"] = float(fl)
  data["cx"] = cx
  data["cy"] = cy

  calibs = data.get("calibrations")
  if not isinstance(calibs, dict):
    calibs = {}
  calibs[f"{width}x{height}"] = {"fl": float(fl), "cx": cx, "cy": cy}
  data["calibrations"] = calibs
  params.put(param_key, data, block=True)


## -- hardcoded hardware params --
@dataclass(frozen=True)
class CameraConfig:
  width: int
  height: int
  focal_length: float

  @property
  def size(self):
    return (self.width, self.height)

  @property
  def intrinsics(self):
    # aka 'K' aka camera_frame_from_view_frame
    return np.array([
      [self.focal_length,  0.0, float(self.width)/2],
      [0.0, self.focal_length, float(self.height)/2],
      [0.0,  0.0, 1.0]
    ])

  @property
  def intrinsics_inv(self):
    # aka 'K_inv' aka view_frame_from_camera_frame
    return np.linalg.inv(self.intrinsics)

@dataclass(frozen=True)
class _NoneCameraConfig(CameraConfig):
  width: int = 0
  height: int = 0
  focal_length: float = 0

@dataclass(frozen=True)
class DeviceCameraConfig:
  narrow_road: CameraConfig
  cabin: CameraConfig
  wide_road: CameraConfig

  def all_cams(self):
    for cam in ['narrow_road', 'cabin', 'wide_road']:
      if not isinstance(getattr(self, cam), _NoneCameraConfig):
        yield cam, getattr(self, cam)

_ar_ox_fisheye = CameraConfig(1928, 1208, 567.0)  # focal length probably wrong? magnification is not consistent across frame
_os_fisheye = CameraConfig(2688 // 2, 1520 // 2, 567.0 / 4 * 3)
_ar_ox_config = DeviceCameraConfig(CameraConfig(1928, 1208, 2648.0), _ar_ox_fisheye, _ar_ox_fisheye)
_os_config = DeviceCameraConfig(CameraConfig(2688 // 2, 1520 // 2, 1522.0 * 3 / 4), _os_fisheye, _os_fisheye)
_neo_config = DeviceCameraConfig(CameraConfig(1164, 874, 910.0), CameraConfig(816, 612, 650.0), _NoneCameraConfig())

# BYD X2 (D9) front cameras fed through /userdata/cambridge/op-bridge: the OEM ISP delivers the
# 3840x2160 sensors as 1920x1080 NV12, so these are the factory line-calibration intrinsics / 2.
# Source (per-vehicle): /appdata/algorithm/D9_X2/intrinsic/camera_front_{far,wide}.yaml,
# 2025-07-28 production-line calib; see BYD_X2_FACTORY_INTRINSICS below for the raw 4K values.
# narrow_road == the 30-degree front_far tele (ROAD + DRIVER streams), wide_road == the ~100-degree
# front_wide (WIDE_ROAD stream). Polyn distortion kc2/kc3 is not modelled by these pinhole configs.
_byd_x2_narrow = CameraConfig(1920, 1080, 3705.491834)
_byd_x2_wide = CameraConfig(1920, 1080, 927.606467)
_byd_x2_config = DeviceCameraConfig(_byd_x2_narrow, _byd_x2_narrow, _byd_x2_wide)

# Factory intrinsics at the native 3840x2160 resolution, fx=fy (polyn pinhole part only).
# camera_front_far.yaml serial MY25521042839 (kc2=0.00850416, kc3=0.00925348),
# camera_front_wide.yaml serial RY25522017102 (kc2=-0.02018205, kc3=0.00123910).
# params_migration seeds these into FcamIntrinsics/EcamIntrinsics on fresh installs.
BYD_X2_FACTORY_INTRINSICS: dict[str, dict[str, float]] = {
  "FcamIntrinsics": {"fl": 7410.9836683535, "cx": 1924.4946270716, "cy": 1072.0819458927},
  "EcamIntrinsics": {"fl": 1855.2129332388, "cx": 1920.7960566475, "cy": 1082.9711828614},
}

DEVICE_CAMERAS: dict[tuple[str, str], DeviceCameraConfig] = {
  # A "device camera" is defined by a device type and sensor

  # sensor type was never set on eon/neo/two
  ("neo", "unknown"): _neo_config,
  # unknown here is AR0231, field was added with OX03C10 support
  ("tici", "unknown"): _ar_ox_config,

  # before deviceState.deviceType was set, assume tici AR config
  ("unknown", "ar0231"): _ar_ox_config,
  ("unknown", "ox03c10"): _ar_ox_config,

  # simulator / this fork's Orin bench runs in PC mode (no /AGNOS) and op-bridge publishes
  # sensor=UNKNOWN, so ("pc", "unknown") is the BYD X2 pairing on every deployment.
  ("pc", "unknown"): _byd_x2_config,
}
prods = itertools.product(('tici', 'tizi', 'mici'), (('ar0231', _ar_ox_config), ('ox03c10', _ar_ox_config), ('os04c10', _os_config)))
DEVICE_CAMERAS.update({(d, c[0]): c[1] for d, c in prods})

# device/mesh : x->forward, y-> right, z->down
# view : x->right, y->down, z->forward
device_frame_from_view_frame = np.array([
  [ 0.,  0.,  1.],
  [ 1.,  0.,  0.],
  [ 0.,  1.,  0.]
])
view_frame_from_device_frame = device_frame_from_view_frame.T


# aka 'extrinsic_matrix'
# road : x->forward, y -> left, z->up
def get_view_frame_from_road_frame(roll, pitch, yaw, height):
  device_from_road = orient.rot_from_euler([roll, pitch, yaw]).dot(np.diag([1, -1, -1]))
  view_from_road = view_frame_from_device_frame.dot(device_from_road)
  return np.hstack((view_from_road, [[0], [height], [0]]))



# aka 'extrinsic_matrix'
def get_view_frame_from_calib_frame(roll, pitch, yaw, height):
  device_from_calib= orient.rot_from_euler([roll, pitch, yaw])
  view_from_calib = view_frame_from_device_frame.dot(device_from_calib)
  return np.hstack((view_from_calib, [[0], [height], [0]]))


def vp_from_ke(m):
  """
  Computes the vanishing point from the product of the intrinsic and extrinsic
  matrices C = KE.

  The vanishing point is defined as lim x->infinity C (x, 0, 0, 1).T
  """
  return (m[0, 0]/m[2, 0], m[1, 0]/m[2, 0])


def roll_from_ke(m):
  # note: different from calibration.h/RollAnglefromKE: i think that one's just wrong
  return np.arctan2(-(m[1, 0] - m[1, 1] * m[2, 0] / m[2, 1]),
                    -(m[0, 0] - m[0, 1] * m[2, 0] / m[2, 1]))


def normalize(img_pts, intrinsics):
  # normalizes image coordinates
  # accepts single pt or array of pts
  intrinsics_inv = np.linalg.inv(intrinsics)
  img_pts = np.array(img_pts)
  input_shape = img_pts.shape
  img_pts = np.atleast_2d(img_pts)
  img_pts = np.hstack((img_pts, np.ones((img_pts.shape[0], 1))))
  img_pts_normalized = img_pts.dot(intrinsics_inv.T)
  img_pts_normalized[(img_pts < 0).any(axis=1)] = np.nan
  return img_pts_normalized[:, :2].reshape(input_shape)


def denormalize(img_pts, intrinsics, width=np.inf, height=np.inf):
  # denormalizes image coordinates
  # accepts single pt or array of pts
  img_pts = np.array(img_pts)
  input_shape = img_pts.shape
  img_pts = np.atleast_2d(img_pts)
  img_pts = np.hstack((img_pts, np.ones((img_pts.shape[0], 1), dtype=img_pts.dtype)))
  img_pts_denormalized = img_pts.dot(intrinsics.T)
  if np.isfinite(width):
    img_pts_denormalized[img_pts_denormalized[:, 0] > width] = np.nan
    img_pts_denormalized[img_pts_denormalized[:, 0] < 0] = np.nan
  if np.isfinite(height):
    img_pts_denormalized[img_pts_denormalized[:, 1] > height] = np.nan
    img_pts_denormalized[img_pts_denormalized[:, 1] < 0] = np.nan
  return img_pts_denormalized[:, :2].reshape(input_shape)


def get_calib_from_vp(vp, intrinsics):
  vp_norm = normalize(vp, intrinsics)
  yaw_calib = np.arctan(vp_norm[0])
  pitch_calib = -np.arctan(vp_norm[1]*np.cos(yaw_calib))
  roll_calib = 0
  return roll_calib, pitch_calib, yaw_calib


def device_from_ecef(pos_ecef, orientation_ecef, pt_ecef):
  # device from ecef frame
  # device frame is x -> forward, y-> right, z -> down
  # accepts single pt or array of pts
  input_shape = pt_ecef.shape
  pt_ecef = np.atleast_2d(pt_ecef)
  ecef_from_device_rot = orient.rotations_from_quats(orientation_ecef)
  device_from_ecef_rot = ecef_from_device_rot.T
  pt_ecef_rel = pt_ecef - pos_ecef
  pt_device = np.einsum('jk,ik->ij', device_from_ecef_rot, pt_ecef_rel)
  return pt_device.reshape(input_shape)


def img_from_device(pt_device):
  # img coordinates from pts in device frame
  # first transforms to view frame, then to img coords
  # accepts single pt or array of pts
  input_shape = pt_device.shape
  pt_device = np.atleast_2d(pt_device)
  pt_view = np.einsum('jk,ik->ij', view_frame_from_device_frame, pt_device)

  # This function should never return negative depths
  pt_view[pt_view[:, 2] < 0] = np.nan

  pt_img = pt_view/pt_view[:, 2:3]
  return pt_img.reshape(input_shape)[:, :2]
