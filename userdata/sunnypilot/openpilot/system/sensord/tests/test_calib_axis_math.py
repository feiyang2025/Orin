"""陀螺反解 forward 行偏航误差的闭环, 以及标定器用的 un-rotate, 必须数值正确。

这里不跑整套桥, 而是把两个核心数学步骤单独拿出来验:
  1. unrotate: f = cos(theta)*e - sin(theta)*(up x e) —— 从"带污染的观测方向"反旋回 forward
  2. forward-axis gain: sin(delta) = sum(w.f * w.up) / sum(w.up)^2
     f 被绕 up 转 delta 之后, 这个增益必须正好等于 sin(delta)

第 2 条是自动校准的判据: 改正后再量应当回到 0。符号写反的话, 闭环会朝错误方向越转越偏,
而这在真实数据上只看散布是看不出来的, 必须用构造出来的解析真值来钉。
"""
import numpy as np
import pytest

from openpilot.system.sensord.installation_calibrator import InstallationCalibrator as IC


def unit(v):
  v = np.asarray(v, float)
  return v / np.linalg.norm(v)


def unrotate(e, up, theta):
  return np.cos(theta) * e - np.sin(theta) * np.cross(up, e)


def gain(f, w, up):
  """陀螺反解出的 forward 行偏航误差(度)。

  漏进来的是**俯仰**, 不是横摆: forward 绕 up 转 delta 之后
      w.f = cos(delta)*(w.f_true) + sin(delta)*(w.left_true)
  而纯横摆沿 up, 与任何 forward 行垂直, 所以拿横摆做增益恒为 0。
  """
  w = np.atleast_2d(w)
  left = unit(np.cross(up, f))
  w_pitch = w @ left
  w_roll = w @ f
  keep = np.abs(w_pitch) >= 0.002
  if keep.sum() == 0:
    return None
  return float(np.degrees(np.arcsin(np.clip(
      (w_roll[keep] * w_pitch[keep]).sum() / (w_pitch[keep] ** 2).sum(), -1, 1))))


class TestUnrotate:
  def test_reconstructs_forward_exactly(self):
    """正向造污染, 反向必须还原 —— 含符号, 因为符号反了会把 30 度变成 60 度反向。"""
    for deg in (5.0, 30.0, 60.0):
      th = np.radians(deg)
      up = np.array([0.0, 0.0, 1.0])
      f = unit(np.array([1.0, 0.0, 0.0]))
      left = np.cross(up, f)
      e = np.cos(th) * f + np.sin(th) * left        # forward 被横向污染拧过去的观测方向
      back = unit(unrotate(e, up, th))
      assert np.degrees(np.arccos(np.clip(back @ f, -1, 1))) < 1e-6, \
          f"{deg} 度污染没还原(检查 unrotate 的正负号)"

  def test_works_for_a_tilted_up(self):
    up = unit(np.array([-0.12, -0.01, 1.0]))          # 装得有点斜的真实情况
    f = unit(np.array([1.0, 0.0, 0.05]))
    f = unit(f - float(f @ up) * up)   # forward 与 up 正交, 与代码里的保证一致
    left = np.cross(up, f); left /= np.linalg.norm(left)
    th = np.radians(22.0)
    e = np.cos(th) * f + np.sin(th) * left
    back = unit(unrotate(e, up, th))
    assert np.degrees(np.arccos(np.clip(back @ f, -1, 1))) < 1e-6


class TestForwardAxisGainIsSelfConsistent:
  def test_gain_equals_the_injected_yaw_error(self):
    """把 forward 行故意转 delta, 反解必须报出 delta。"""
    up = unit(np.array([0.0, 0.0, 1.0]))
    f_true = unit(np.array([1.0, 0.0, 0.0]))
    rng = np.random.default_rng(0)
    for deg in (-12.0, -3.0, 3.0, 12.0):
      d = np.radians(deg)
      f_est = IC._rotate_about_up(f_true, up, d)
      # 车辆在转弯: 主要绕 up 转, 另有少量侧倾/俯仰
      yaw = rng.normal(0.10, 0.06, 600)
      pit = rng.normal(0.0, 0.02, 600)
      rol = rng.normal(0.0, 0.0005, 600)
      lt = unit(np.cross(up, f_true))
      w = rol[:, None] * f_true + pit[:, None] * lt + yaw[:, None] * up
      got = gain(f_est, w, up)
      assert abs(got - deg) < 1.0, f"注入 {deg} 度, 反解出 {got:.2f} 度"

  def test_correcting_with_the_measured_error_closes_the_loop(self):
    """这是自动校准的验收条件: 改完再量必须回到 0。"""
    up = unit(np.array([0.05, -0.02, 1.0]))
    f_true = unit(np.array([1.0, 0.0, 0.03]))
    rng = np.random.default_rng(1)
    yaw = rng.normal(0.10, 0.06, 1500)
    pit = rng.normal(0.0, 0.02, 1500)
    rol = rng.normal(0.0, 0.0005, 1500)
    lt = unit(np.cross(up, f_true))
    w = rol[:, None] * f_true + pit[:, None] * lt + yaw[:, None] * up
    for deg in (-9.0, 9.0):
      f_est = IC._rotate_about_up(f_true, up, np.radians(deg))
      first = gain(f_est, w, up)
      f_fixed = IC._rotate_about_up(f_est, up, -np.radians(first))
      second = gain(f_fixed, w, up)
      assert abs(second) < 1.0, f"闭环没收敛: {deg} -> {first:.2f} -> {second:.2f}"

  def test_left_follows_up_cross_f_and_stays_right_handed(self):
    up = unit(np.array([0.02, 0.03, 1.0]))
    f0 = unit(unit(np.array([1.0, 0.0, 0.0])) - float(np.array([1.0, 0.0, 0.0]) @ up) * up)
    f = IC._rotate_about_up(f0, up, np.radians(7.0))
    left = np.cross(up, f)
    left /= np.linalg.norm(left)
    # 旋转矩阵右手, det=+1
    M = np.vstack([f, left, up])
    assert abs(np.linalg.det(M) - 1.0) < 1e-9
    assert np.allclose(M @ M.T, np.eye(3), atol=1e-9)
