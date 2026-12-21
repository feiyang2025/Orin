"""BYD 桥集成仿真: InstallationCalibrator 的状态机必须在合成数据上收敛到真安装矩阵。

车不在车上, 所以行驶相位全部用解析构造的传感器数据覆盖:
  静止重力 -> up 行; 直线加速 -> forward 行; 左转 -> 左右符号确认。
FakeParams 注入, 不依赖真实 params 库(新键可能还没编译进当前构建)。
"""
import math

import numpy as np

from openpilot.system.sensord.installation_calibrator import InstallationCalibrator
from openpilot.system.sensord.byd_sensor_bridge import ImuCalib

G = 9.80665


class FakeParams:
  """InstallationCalibrator / ImuCalib 用到的 Params 最小子集(get/put/get_bool/remove)。"""

  def __init__(self):
    self.d = {}

  def get(self, key, **kwargs):
    v = self.d.get(key)
    if v is None and kwargs.get("return_default"):
      return b"0"
    return v

  def put(self, key, value):
    self.d[key] = value if isinstance(value, bytes) else str(value).encode()

  def get_bool(self, key):
    v = self.d.get(key)
    return v is not None and v != b"0"

  def remove(self, key):
    self.d.pop(key, None)


def rot_y(deg):
  t = math.radians(deg)
  return np.array([[math.cos(t), 0, math.sin(t)], [0, 1, 0], [-math.sin(t), 0, math.cos(t)]])


def rot_z(deg):
  t = math.radians(deg)
  return np.array([[math.cos(t), -math.sin(t), 0], [math.sin(t), math.cos(t), 0], [0, 0, 1]])


def rot_x(deg):
  t = math.radians(deg)
  return np.array([[1, 0, 0], [0, math.cos(t), -math.sin(t)], [0, math.sin(t), math.cos(t)]])


def vehicle_to_sensor(v):
  """车体系向量 -> 传感器系: 真安装矩阵 M 把传感器系映到车体系, 所以反过来是 M.T。"""
  return M_TRUE.T @ np.asarray(v, float)


# 一个"装得不太正"的真实安装: 偏航 7 度、横滚 -3 度、俯仰 2 度(均为小角度)。
M_TRUE = rot_z(7.0) @ rot_x(-3.0) @ rot_y(2.0)


def make_calib():
  p = FakeParams()
  calib = InstallationCalibrator(params=p, fingerprint="TESTFP")
  return p, calib


def feed_state(calib, vego, aego, steer=0.0):
  calib.feed_car_state(vego, aego, steer)


def stationary_frame():
  """静止: 传感器只读到重力。"""
  return vehicle_to_sensor([0.0, 0.0, G])


def drive_frame(a_long=2.0):
  """直线加速: 车体系 = 前向牵引 + 重力, 转回传感器系。"""
  return vehicle_to_sensor([a_long, 0.0, G])


def yaw_gyro(w_yaw):
  """绕车体系 up 的纯横摆, 转到传感器系(feed_gyro 用原始 rad/s)。"""
  return vehicle_to_sensor([0.0, 0.0, w_yaw])


def capture_gravity(calib, n=InstallationCalibrator.GRAVITY_NEED + 2):
  feed_state(calib, 0.0, 0.0)
  for _ in range(n):
    a = stationary_frame()
    calib.feed_gyro(np.zeros(3))
    calib.feed_accel(a)


def drive_much(calib, n=30):
  feed_state(calib, 8.0, 1.5)
  w = yaw_gyro(0.0)
  for _ in range(n):
    calib.feed_gyro(w)
    calib.feed_accel(drive_frame())


class TestFullFlow:
  def test_converges_to_true_matrix(self):
    """静止两次互证 -> 驾驶员确认 -> 直线加速 1s -> 矩阵收敛到真值(2 度内)。"""
    p, calib = make_calib()
    assert not calib.matrix_ready()

    # 第一次停车采集: 只是挂起候选, 不采纳
    capture_gravity(calib)
    assert calib.pending_ref_frames == 1
    assert not calib.has_reference_
    assert not calib.confirm_waiting

    # 车必须真的动过, 第二次采集才算独立样本
    drive_much(calib)
    assert calib.moved_since_capture

    # 第二次停车采集: 互证通过, 等待驾驶员确认
    capture_gravity(calib)
    assert calib.confirm_waiting
    assert not calib.has_reference_

    # 驾驶员确认"路面是平的"
    p.put("InstallationCalibConfirmUp", b"1")
    feed_state(calib, 0.0, 0.0)
    calib.check_confirm_up_request()
    assert calib.has_reference_
    assert "InstallationCalibConfirmUp" not in p.d  # 请求必须被消费

    # 直线加速 1 秒(104 样本 @104Hz): 陀螺给"直"的证据, carState 给"在加速"的证据
    feed_state(calib, 10.0, 2.0)
    w = yaw_gyro(0.01)
    for _ in range(InstallationCalibrator.FORWARD_NEED + 2):
      calib.feed_gyro(w)
      calib.feed_accel(drive_frame(a_long=2.0))

    assert calib.loaded_
    assert calib.matrix_ready()
    angle = math.degrees(math.acos(np.clip((np.trace(calib.m @ M_TRUE.T) - 1) / 2, -1, 1)))
    assert angle < 2.0, f"矩阵与真值差 {angle:.2f} 度"

    # apply() 必须把传感器系重力转成车体系 (0, 0, g)
    v = calib.apply(stationary_frame().copy())
    assert np.allclose(v, [0.0, 0.0, G], atol=0.05)

  def test_matrix_survives_roundtrip_via_params(self):
    """矩阵按指纹存 JSON 文档, 新建实例(同一 FakeParams)必须原样载回。"""
    p, calib = make_calib()
    self_run = calib
    capture_gravity(self_run)
    drive_much(self_run)
    capture_gravity(self_run)
    p.put("InstallationCalibConfirmUp", b"1")
    feed_state(self_run, 0.0, 0.0)
    self_run.check_confirm_up_request()
    feed_state(self_run, 10.0, 2.0)
    w = yaw_gyro(0.01)
    for _ in range(InstallationCalibrator.FORWARD_NEED + 2):
      self_run.feed_gyro(w)
      self_run.feed_accel(drive_frame())
    assert self_run.loaded_

    calib2 = InstallationCalibrator(params=p, fingerprint="TESTFP")
    assert calib2.matrix_ready()
    assert np.allclose(calib2.m, self_run.m, atol=1e-6)

  def test_left_right_confirm_with_real_turn(self):
    """左转 + 指左的横向比力必须把左右符号确认为'对'。"""
    p, calib = make_calib()
    capture_gravity(calib)
    drive_much(calib)
    capture_gravity(calib)
    p.put("InstallationCalibConfirmUp", b"1")
    feed_state(calib, 0.0, 0.0)
    calib.check_confirm_up_request()
    feed_state(calib, 10.0, 2.0)
    w = yaw_gyro(0.01)
    for _ in range(InstallationCalibrator.FORWARD_NEED + 2):
      calib.feed_gyro(w)
      calib.feed_accel(drive_frame())
    assert calib.loaded_

    # 左转: 车体系 +z 角速度, 比力指向左(+y), vEgo 高于门限
    w_left = yaw_gyro(0.30)
    turn_a = vehicle_to_sensor([0.5, 2.0, G])
    feed_state(calib, 12.0, 0.0)
    for _ in range(InstallationCalibrator.TURN_MIN_SAMPLES + 5):
      calib.feed_gyro(w_left)
      calib.feed_accel(turn_a)
    assert calib.left_right_confirmed

  def test_rejects_gravity_on_a_ramp_after_reference(self):
    """已有 reference 后, 坡道上采到的重力(>5 度)必须被丢弃, 不动矩阵。"""
    p, calib = make_calib()
    capture_gravity(calib)
    drive_much(calib)
    capture_gravity(calib)
    p.put("InstallationCalibConfirmUp", b"1")
    feed_state(calib, 0.0, 0.0)
    calib.check_confirm_up_request()
    m_before = calib.m.copy()

    # 8 度坡: 重力方向偏离 reference 8 度 (> REFERENCE_MAX_ANGLE_DEG=5)
    ramp = M_TRUE.T @ (rot_y(8.0).T @ np.array([0.0, 0.0, G]))
    feed_state(calib, 0.0, 0.0)
    for _ in range(InstallationCalibrator.GRAVITY_NEED + 2):
      calib.feed_gyro(np.zeros(3))
      calib.feed_accel(ramp)
    assert calib.gravity_samples < InstallationCalibrator.GRAVITY_NEED or calib.g_sum @ calib.ref_up > 0.999
    assert np.allclose(calib.m, m_before)


def run_to_ready(p):
  """在 FakeParams 上把 ImuCalib 走到"矩阵已生效"。返回 wrapper。"""
  w = ImuCalib(p)
  w.set_fingerprint("TESTFP")
  c = w.calib
  capture_gravity(c)
  drive_much(c)
  capture_gravity(c)
  p.put("InstallationCalibConfirmUp", 1)
  feed_state(c, 0.0, 0.0)
  c.check_confirm_up_request()
  feed_state(c, 10.0, 2.0)
  wgyr = yaw_gyro(0.01)
  for _ in range(InstallationCalibrator.FORWARD_NEED + 2):
    c.feed_gyro(wgyr)
    c.feed_accel(drive_frame())
  return w


class TestBridgeCalibShell:
  """ImuCalib 外壳: 模式常量/门控、状态上报、重置 —— 对齐 ch347t.cc 的语义。"""

  def test_seeds_mode_and_first_time_state(self):
    p = FakeParams()
    w = ImuCalib(p)
    assert p.d["InstallationCalibMode"] == b"0"  # 播种默认值, Web 目录才能列出该行
    assert w.state() == ImuCalib.STATE_FIRST_TIME
    assert p.d["ImuCalibState"] == b"1"

  def test_disabled_mode_publishes_raw(self):
    p = FakeParams()
    p.put("InstallationCalibMode", ImuCalib.MODE_DISABLED)
    w = ImuCalib(p)
    assert w.state() == ImuCalib.STATE_DISABLED
    assert p.d["ImuCalibState"] == b"3"
    assert w.matrix_ready()  # 禁用态按"可发布"处理(发布原始数据)
    v = np.array([1.0, 2.0, 3.0])
    assert np.allclose(w.apply(v), v)  # 不套矩阵
    w.feed(list(np.zeros(3)), list(stationary_frame()))
    assert w.calib.gravity_samples == 0  # 完全不学习

  def test_manual_mode_never_updates_applied_matrix(self):
    p = FakeParams()
    p.put("InstallationCalibMode", ImuCalib.MODE_MANUAL)
    w = run_to_ready(p)
    assert w.calib.loaded_
    m1 = w.calib.m.copy()
    for _ in range(InstallationCalibrator.FORWARD_NEED + 2):
      w.feed(list(yaw_gyro(0.0)), list(drive_frame(a_long=3.0)))
    assert np.allclose(w.calib.m, m1)  # 已生效矩阵永不再学
    assert w.state() == ImuCalib.STATE_READY

  def test_auto_mode_reaches_ready_with_correct_state_param(self):
    p = FakeParams()
    w = run_to_ready(p)
    w.check_periodic()  # 真实主循环每 ~1s 一次, 测试里手动模拟这一拍
    assert w.calib.loaded_
    assert w.state() == ImuCalib.STATE_READY
    assert p.d["ImuCalibState"] == b"0"

  def test_confirm_request_flows_through_state_four(self):
    p = FakeParams()
    w = ImuCalib(p)
    w.set_fingerprint("TESTFP")
    c = w.calib
    capture_gravity(c)
    drive_much(c)
    capture_gravity(c)
    w.check_periodic()
    assert w.state() == ImuCalib.STATE_NEEDS_CONFIRM
    assert p.d["ImuCalibState"] == b"4"
    p.put("InstallationCalibConfirmUp", 1)
    feed_state(c, 0.0, 0.0)
    w.check_periodic()
    assert c.has_reference_
    assert "InstallationCalibConfirmUp" not in p.d

  def test_reset_request_clears_matrix_and_reference(self):
    p = FakeParams()
    w = run_to_ready(p)
    p.put("InstallationCalibrationReset", 1)
    w.check_periodic()
    assert "InstallationCalibrationReset" not in p.d
    assert not w.calib.loaded_
    assert not w.calib.has_reference_
    assert np.allclose(w.calib.m, np.eye(3))
    assert w.state() == ImuCalib.STATE_RECALIBRATING  # 见过矩阵 -> 重新标定, 不是首次
    assert p.d["ImuCalibState"] == b"2"
