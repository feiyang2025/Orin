import os
import platform
import sys

from opendbc.car.structs import car
from openpilot.cereal import custom
from openpilot.common.params import Params
from openpilot.common.hardware import PC, COMMA_HARDWARE
from openpilot.system.manager.process import PythonProcess, NativeProcess, DaemonProcess
from openpilot.common.hardware.hw import Paths

from openpilot.sunnypilot.mapd.mapd_manager import MAPD_PATH

from openpilot.sunnypilot.models.helpers import get_active_model_runner
from openpilot.sunnypilot.sunnylink.utils import sunnylink_need_register, sunnylink_ready, use_sunnylink_uploader

WEBCAM = os.getenv("USE_WEBCAM") is not None
# Desktop C++ V4L2 camera (tools/webcam).  Preferred over the Python webcam
# worker because it publishes NV12 frames straight into VisionIPC at the real
# capture rate and is what the reference PC setup uses.
CPP_CAMERA = os.getenv("USE_CPP_CAMERA") == "1"
# 视频日志(encoderd -> loggerd 写出的 fcamera.hevc / ecamera.hevc / qcamera.ts)。
# PC 上一段录像就能写到 1 GB 以上,攒几天就是几十 GB,而回放和调试都只用 rlog/qlog,
# 所以默认关掉;要看录像时显式 VIDEO_LOG=1 启动。comma 设备保持原行为(靠 deleter 控制空间)。
VIDEO_LOG = os.getenv("VIDEO_LOG") == "1"

def driverview(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started or params.get_bool("IsDriverViewEnabled")

def notcar(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and CP.notCar

def iscar(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and not CP.notCar

def logging(started: bool, params: Params, CP: car.CarParams) -> bool:
  run = (not CP.notCar) or not params.get_bool("DisableLogging")
  return started and run

def ublox_available() -> bool:
  return os.path.exists('/dev/ttyHS0') and not os.path.exists('/persist/comma/use-quectel-gps')

def ublox(started: bool, params: Params, CP: car.CarParams) -> bool:
  use_ublox = ublox_available()
  if use_ublox != params.get_bool("UbloxAvailable"):
    params.put_bool("UbloxAvailable", use_ublox, block=True)
  return started and use_ublox

def joystick(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and params.get_bool("JoystickDebugMode")

def not_joystick(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and not params.get_bool("JoystickDebugMode")

def long_maneuver(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and params.get_bool("LongitudinalManeuverMode")

def lat_maneuver(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and params.get_bool("LateralManeuverMode")

def not_long_maneuver(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and not params.get_bool("LongitudinalManeuverMode")

def qcomgps(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and not ublox_available()

def always_run(started: bool, params: Params, CP: car.CarParams) -> bool:
  return True

def only_onroad(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started

def navigation(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and params.get_bool("NavigationEnabled")

def only_offroad(started: bool, params: Params, CP: car.CarParams) -> bool:
  return not started

def livestream(started: bool, params: Params, CP: car.CarParams) -> bool:
  return params.get_bool("IsLiveStreaming")

def headless(started: bool, params: Params, CP: car.CarParams) -> bool:
  return params.get_bool("HeadlessMode")

def ui_enabled(started: bool, params: Params, CP: car.CarParams) -> bool:
  # Headless servers must not start the on-device UI process.
  return not headless(started, params, CP)

def sound_enabled(started: bool, params: Params, CP: car.CarParams) -> bool:
  return not headless(started, params, CP) and driverview(started, params, CP)

def carrot_vision_enabled(started: bool, params: Params, CP: car.CarParams) -> bool:
  # The web page is useful offroad too (it shows standby + HUD), so the server
  # follows the user setting alone. Headless devices always keep it running so
  # the stream remains reachable on a server without a display.
  return params.get_bool("CarrotVisionEnabled") or headless(started, params, CP)

def carrot_vision_camera(started: bool, params: Params, CP: car.CarParams) -> bool:
  # camerad, the livestream encoders and webrtcd are the pipeline behind the web
  # page.  On a device the road camera is only powered onroad, so the pipeline
  # follows that.  A desktop webcam also works offroad and the page shows a live
  # preview in standby, so on a PC the page setting alone is enough; without this
  # the page opens with no picture at all when the car is offroad.
  return carrot_vision_enabled(started, params, CP) and (started or PC)

def use_copyparty(started, params, CP: car.CarParams) -> bool:
  return bool(params.get_bool("EnableCopyparty"))

def sunnylink_ready_shim(started, params, CP: car.CarParams) -> bool:
  """Shim for sunnylink_ready to match the process manager signature."""
  return sunnylink_ready(params)

def sunnylink_need_register_shim(started, params, CP: car.CarParams) -> bool:
  """Shim for sunnylink_need_register to match the process manager signature."""
  return sunnylink_need_register(params)

def use_sunnylink_uploader_shim(started, params, CP: car.CarParams) -> bool:
  """Shim for use_sunnylink_uploader to match the process manager signature."""
  return use_sunnylink_uploader(params)

def is_tinygrad_model(started, params, CP: car.CarParams) -> bool:
  """Check if the active model runner is tinygrad."""
  return bool(get_active_model_runner(params, not started) == custom.ModelManagerSP.Runner.tinygrad)

def is_stock_model(started, params, CP: car.CarParams) -> bool:
  """Check if the active model runner is stock."""
  return bool(get_active_model_runner(params, not started) == custom.ModelManagerSP.Runner.stock)

def mapd_ready(started: bool, params: Params, CP: car.CarParams) -> bool:
  # mapd 的可执行文件不是所有 PC 平台都具备;PC 上直接不启动,避免 exec 失败。
  if PC:
    return False
  return bool(os.path.exists(Paths.mapd_root()))

def traffic_light_enabled(started: bool, params: Params, CP: car.CarParams) -> bool:
  if not started:
    return False
  value = params.get("TrafficLightDetectMode", return_default=True)
  return (2 if value is None else int(value)) > 0

def vasm_enabled(started: bool, params: Params, CP: car.CarParams) -> bool:
  return started and params.get_bool("VASMEnabled")

def uploader_ready(started: bool, params: Params, CP: car.CarParams) -> bool:
  if not params.get_bool("OnroadUploads"):
    return only_offroad(started, params, CP)

  return always_run(started, params, CP)

def or_(*fns):
  def predicate(*args):
    # Materialize first: some predicates have side effects and must all run,
    # matching the previous eager operator.or_ behaviour.
    values = [fn(*args) for fn in fns]
    return any(values)
  return predicate

def and_(*fns):
  def predicate(*args):
    values = [fn(*args) for fn in fns]
    return all(values)
  return predicate

procs = [
  DaemonProcess("manage_athenad", "openpilot.system.athena.manage_athenad", "AthenadPid", always_run),

  NativeProcess("loggerd", "openpilot/system/loggerd", ["./loggerd"], logging),
  # 视频编码不是行车必需,PC 上默认不启动(见 VIDEO_LOG),减少 CPU 占用和磁盘占用。
  NativeProcess("encoderd", "openpilot/system/loggerd", ["./encoderd"], only_onroad, enabled=VIDEO_LOG or not PC),
  NativeProcess("stream_encoderd", "openpilot/system/loggerd", ["./encoderd", "--stream"],
                or_(livestream, carrot_vision_camera, notcar), enabled=not PC or WEBCAM or CPP_CAMERA),
  PythonProcess("logmessaged", "openpilot.system.logmessaged", always_run),

  # BYD: 相机由 opbridge(system/camerad/byd/opbridge.cc) 提供, 禁用 comma spectra 版 camerad:
  # 它在本机没有 /dev/video* 必然失败, 且会抢 VisionIpcServer("camerad") 的名字(opbridge 已占用)。
  NativeProcess("camerad", "openpilot/system/camerad", ["./camerad"], or_(driverview, livestream, carrot_vision_camera), enabled=False),
  PythonProcess("webcamerad", "openpilot.system.camerad.webcam.camerad", or_(driverview, livestream, carrot_vision_camera), enabled=WEBCAM and not CPP_CAMERA),
  NativeProcess("cppcamerad", "tools/webcam", ["./camerad"], or_(driverview, livestream, carrot_vision_camera), enabled=CPP_CAMERA),
  PythonProcess("proclogd", "openpilot.system.proclogd", only_onroad, enabled=platform.system() != "Darwin"),
  PythonProcess("journald", "openpilot.system.journald", only_onroad, platform.system() != "Darwin"),
  PythonProcess("micd", "openpilot.system.micd", iscar),
  PythonProcess("timed", "openpilot.system.timed", always_run, enabled=not PC),

  PythonProcess("modeld", "openpilot.selfdrive.modeld.modeld", and_(only_onroad, is_stock_model)),
  PythonProcess("navd", "openpilot.selfdrive.navigation.navd", navigation),
  PythonProcess("mapsd", "openpilot.selfdrive.navigation.mapsd", navigation),
  # Driver monitoring 在 PC 上禁用(无驾驶员摄像头,且相关模型/进程非行车必需)。
  PythonProcess("dmonitoringmodeld", "openpilot.selfdrive.modeld.dmonitoringmodeld", driverview, enabled=not PC),

  PythonProcess("sensord", "openpilot.system.sensord.sensord", only_onroad, enabled=not PC),
  # BYD 车机内置 IMU/GNSS 桥(byd_sensor_reader 订阅 DDS, 发布 accelerometer/gyroscope/
  # gpsLocationExternal, 并挂 InstallationCalibrator 在线标定安装矩阵)。静止标定需要
  # 停车时段, 所以是 always_run 而不是 only_onroad。
  # 注意不要用 enabled=not PC: 本车非 comma 硬件, PC 恒为 True(见 common/hardware)。
  # BYD 高精地图桥(MFR 总线只读订阅, 非 BYD 设备上静默重试)。只读数据面, 停止无副作用。
  PythonProcess("byd_map_bridge", "openpilot.sunnypilot.mapd.byd.bridge", always_run),
  PythonProcess("byd_sensor_bridge", "openpilot.system.sensord.byd_sensor_bridge", always_run),
  PythonProcess("ui", "openpilot.selfdrive.ui.ui", ui_enabled),
  PythonProcess("soundd", "openpilot.selfdrive.ui.soundd", sound_enabled),
  PythonProcess("locationd", "openpilot.selfdrive.locationd.locationd", only_onroad),
  NativeProcess("_pandad", "openpilot/selfdrive/pandad", ["./pandad"], always_run, enabled=False),
  PythonProcess("calibrationd", "openpilot.selfdrive.locationd.calibrationd", only_onroad),
  PythonProcess("torqued", "openpilot.selfdrive.locationd.torqued", only_onroad),
  PythonProcess("controlsd", "openpilot.selfdrive.controls.controlsd", and_(not_joystick, iscar)),
  PythonProcess("joystickd", "openpilot.tools.joystick.joystickd", or_(joystick, notcar)),
  PythonProcess("selfdrived", "openpilot.selfdrive.selfdrived.selfdrived", only_onroad),
  PythonProcess("card", "openpilot.selfdrive.car.card", only_onroad),
  PythonProcess("deleter", "openpilot.system.loggerd.deleter", always_run),
  PythonProcess("dmonitoringd", "openpilot.selfdrive.monitoring.dmonitoringd", driverview, enabled=not PC),
  PythonProcess("qcomgpsd", "openpilot.system.qcomgpsd.qcomgpsd", qcomgps, enabled=COMMA_HARDWARE),
  PythonProcess("pandad", "openpilot.selfdrive.pandad.pandad", always_run),
  PythonProcess("paramsd", "openpilot.selfdrive.locationd.paramsd", only_onroad),
  PythonProcess("lagd", "openpilot.selfdrive.locationd.lagd", only_onroad),
  PythonProcess("ubloxd", "openpilot.system.ubloxd.ubloxd", ublox, enabled=COMMA_HARDWARE),
  PythonProcess("pigeond", "openpilot.system.ubloxd.pigeond", ublox, enabled=COMMA_HARDWARE),
  PythonProcess("plannerd", "openpilot.selfdrive.controls.plannerd", not_long_maneuver),
  PythonProcess("maneuversd", "openpilot.tools.longitudinal_maneuvers.maneuversd", long_maneuver),
  PythonProcess("lateral_maneuversd", "openpilot.tools.lateral_maneuvers.lateral_maneuversd", lat_maneuver),
  PythonProcess("radard", "openpilot.selfdrive.controls.radard", only_onroad),
  PythonProcess("hardwared", "openpilot.system.hardware.hardwared", always_run),
  PythonProcess("tombstoned", "openpilot.system.tombstoned", always_run, enabled=not PC),
  PythonProcess("updated", "openpilot.system.updated.updated", only_offroad),
  PythonProcess("uploader", "openpilot.system.loggerd.uploader", uploader_ready),
  PythonProcess("statsd", "openpilot.sunnypilot.system.statsd", always_run),

  # debug procs
  PythonProcess("webrtcd", "openpilot.system.webrtc.webrtcd", or_(livestream, carrot_vision_camera, notcar)),
  PythonProcess("carrotWeb", "openpilot.sunnypilot.carrot_web.main", carrot_vision_enabled),
  PythonProcess("joystick", "openpilot.tools.joystick.joystick_control", and_(joystick, iscar)),

  # sunnylink <3
  DaemonProcess("manage_sunnylinkd", "openpilot.sunnypilot.sunnylink.athena.manage_sunnylinkd", "SunnylinkdPid", always_run),
  PythonProcess("sunnylink_registration_manager", "openpilot.sunnypilot.sunnylink.registration_manager", sunnylink_need_register_shim),
  PythonProcess("statsd_sp", "openpilot.sunnypilot.sunnylink.statsd", and_(always_run, sunnylink_ready_shim)),
]

# sunnypilot
procs += [
  # Models
  PythonProcess("models_manager", "openpilot.sunnypilot.models.manager", only_offroad),
  NativeProcess("modeld_tinygrad", "openpilot/sunnypilot/modeld_v2", ["./modeld"], and_(only_onroad, is_tinygrad_model)),
  PythonProcess("modeld_warmup", "openpilot.sunnypilot.modeld_v2.warmup", only_offroad),

  # Backup
  PythonProcess("backup_manager", "openpilot.sunnypilot.sunnylink.backups.manager", and_(only_offroad, sunnylink_ready_shim)),

  # mapd
  NativeProcess("mapd", Paths.mapd_root(), ["bash", "-c", f"{MAPD_PATH} > /dev/null 2>&1"], mapd_ready, enabled=not PC),
  PythonProcess("mapd_manager", "openpilot.sunnypilot.mapd.mapd_manager", always_run, enabled=not PC),

  PythonProcess("gps_fuser", "openpilot.sunnypilot.selfdrive.locationd.gps_fuser", only_onroad),

  # Vision perception. The single road model (traffic_light_cn.onnx) detects
  # traffic lights, Chinese speed-limit / end-of-limit / warning signs, and
  # publishes them through memory params for the speed-limit resolver and the
  # HUD. V-ASM is the driver-camera adjacent-spot monitor.
  PythonProcess("adj_spot_monitor_vision", "openpilot.sunnypilot.system.adj_spot_monitor_vision", vasm_enabled),
  NativeProcess("pc_traffic_light", "tools/camerastream",
                [sys.executable, "-u", "pc_traffic_light.py"],
                traffic_light_enabled, enabled=PC),
]

if os.path.exists("../../sunnypilot/sunnylink/uploader.py"):
  procs += [PythonProcess("sunnylink_uploader", "openpilot.sunnypilot.sunnylink.uploader", use_sunnylink_uploader_shim)]

if os.path.exists("../../third_party/copyparty/copyparty-sfx.py"):
  sunnypilot_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
  copyparty_args = [f"-v{Paths.crash_log_root()}:/swaglogs:r"]
  copyparty_args += [f"-v{Paths.log_root()}:/routes:r"]
  copyparty_args += [f"-v{Paths.model_root()}:/models:rw"]
  copyparty_args += [f"-v{sunnypilot_root}:/sunnypilot:rw"]
  copyparty_args += ["-p8080"]
  copyparty_args += ["-z"]
  copyparty_args += ["-q"]
  procs += [NativeProcess("copyparty-sfx", "openpilot/third_party/copyparty", ["./copyparty-sfx.py", *copyparty_args], and_(only_offroad, use_copyparty))]

managed_processes = {p.name: p for p in procs}
