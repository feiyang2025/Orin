"""BYD IMU 安装矩阵在线标定(InstallationCalibrator)。

逐文件照搬自参考项目 /home/dengjian/Sunnypilot(分支 pc-port)
openpilot/system/sensord/sensord.py 的 InstallationCalibrator 类(= 其 ch347t.cc 的 Python 镜像)。
常量、存储格式、状态机必须与那边保持一致;改动前先对照参考实现。
byd_sensor_bridge 在 publish 前用它:feed_gyro/audit_axes/feed_accel(原始设备系) → apply(m)。
"""
import math

import numpy as np

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

class InstallationCalibrator:
  """在线安装矩阵（IMU 安装校准）标定与应用。

  这是 ch347t.cc 里 InstallationCalibrator 的 Python 镜像。常量、存储格式、状态机都必须与
  那边保持一致 —— 只有 C++ 的 ch347t 会被 process_config.py 启动，但这份一旦分叉就会有两类
  后果: 存储格式不同会把 params 里按车索引的 JSON 拍扁(所有车的矩阵一起丢), 阈值不同会让
  "调参到底在调哪一个"变得无法回答。
  openpilot/system/sensord/tests/test_install_calib_parity.py 会直接比对两个源文件, 分叉就红。

  关键设计（与 ch347t.cc 一致）:
    * up 行由静止时的重力定, 并用 write-once 的 ImuReferenceUp 做斜坡校验;
    * forward 行由直线加速时的水平分量定, 是最脆弱的一行, 因此必须与已存矩阵一致才被采纳;
    * "直线"不能全信 carState: yawRate 在未填充的平台上恒为 0, steeringAngleDeg 会失效。
  """
  GRAVITY_NEED = 60
  # 取 104 个直线加速样本 (104 Hz 下正好一秒的量)。
  # 刻意固定长度: "看起来够好就停"会让估计依赖于何时停止, 两次运行平均的样本数就不一样 ——
  # 而消除运行间差异正是这个标定要做的事。样本不要求连续, 理由见 feed_accel。
  FORWARD_NEED = 104                         # 1 s @ 104 Hz
  # 一次加速必须是**连续**的; 门控一断就丢弃重来, 绝不把下一次事件接上。
  STRAIGHT_LATERAL_MAX = 0.20
  # 第三阶段: 用转向确认左右。左转向心指向左, 若持续不符说明平面内两轴反了。
  TURN_YAW_MIN = 0.05
  TURN_VEGO_MIN = 5.0
  # 逐帧幅值门。从 0.30 提到 0.80 同时改善了两个指标, 看着反直觉但机制清楚:
  # 每帧只投一票, 接近噪声的帧会把优势稀释到 TURN_MIN_MARGIN 以下, 整桶被丢 -> 永远确认不了。
  # 实测(确认行程数 / 票优势中位): 0.30 -> 7/10, 84%   0.50 -> 9/10, 93%
  #                                0.80 -> 10/10, 98%   1.20 -> 10/10, 99%
  # 要求更明显的弯道代价也小: 这一步只是**校验**坐标系, 不参与构造 —— left 在第二阶段就由
  # up x forward 定好了, 且 aEgo > 0.8 已排除 forward 反了 180 度, 所以不触发也不影响正确性。
  TURN_LAT_MIN = 0.80
  # 单个转弯方向攒够这么多样本即可 —— 分开统计, 所以车只往一个方向拐也能确认。
  TURN_MIN_SAMPLES = 100
  # 逐帧幅值门之外的第二道保险: 桶攒够 TURN_MIN_SAMPLES 之后, 票还必须占到这个比例, 否则作废重来。
  # 实测各段的票优势随 TURN_LAT_MIN 在 65%~100% 之间浮动, 说明有些转弯确实含相当比例的帧,
  # 其符号由噪声决定。翻转是破坏性的(约 7 度误差 -> 约 177 度), 边缘证据应丢弃。
  TURN_MIN_MARGIN = 0.80
  NORM_MIN, NORM_MAX = 9.3, 10.3
  MOTION_H_MIN = 0.6
  SWITCH_ANGLE_DEG = 3.0
  MATCH_ANGLE_DEG = 10.0
  FORWARD_MIN_ENERGY = 0.95
  GRAVITY_Z_MIN = 9.0
  REFERENCE_MAX_ANGLE_DEG = 5.0
  REFERENCE_RESET_ANGLE_DEG = 30.0
  REFERENCE_BOOTSTRAP_DEG = 2.0
  # UI 的"路面是平的, 就存它"请求。由 UI 置 1, sensord 立即消费(清零)——
  # 车里在动的时候也清, 否则行驶中的一次点击会在很久之后停车时被误当成"那一刻的确认"。
  CONFIRM_UP_PARAM = "InstallationCalibConfirmUp"
  CS_STEER_MAX = 5.0
  CS_AEGO_MIN = 0.8
  CS_VEGO_MIN = 3.0
  FORWARD_AGREE_DEG = 3.0
  # 轴自检阈值: 只在横摆占主导(>=2 度/秒)的帧上判断, 且要攒够样本最小二乘增益才有意义。
  AXIS_CHECK_PITCH_MIN = 0.002
  AXIS_CHECK_MIN_SAMPLES = 300
  # 同一个增益, 但针对 phase 2 正在累积的候选 forward 行, 用来驱动自动修正。
  FORWARD_GAIN_PITCH_MIN = 0.002
  FORWARD_GAIN_MIN_SAMPLES = 30
  # 前向行偏这么多, 就会在横滚通道里看到横摆。阈值取自 115 段真实日志实测的标定间漂移
  # p50 6.6 度, 留了余量。
  AXIS_YAW_ERROR_MAX_DEG = 8.0
  STILL_VEGO_MAX = 0.15
  STILL_AEGO_MAX = 0.20
  PARAM_KEY = "InstallationMatrix"
  REF_PARAM = "ImuReferenceUp"

  def __init__(self, params=None, fingerprint=""):
    self.params = params if params is not None else Params()
    self.fingerprint = fingerprint
    self.m = np.eye(3)
    self.saved_m = np.eye(3)
    self.saved_loaded_ = False
    self.loaded_ = False
    self.computed_ = False
    self.has_reference_ = False
    self.ref_up = np.zeros(3)
    self.pending_ref = np.zeros(3)
    self.pending_ref_frames = 0
    # 上一次被采纳的重力采集之后, 车有没有真的动过。互证要的是两次**独立**采集, 而同一停车点
    # 里没动车就再攒一窗, 等于把同一个测量数两遍, 什么也印证不了。初值 true, 让开机后第一次
    # 停车就能采; 只有真正的运动才会重新武装(见 feed_accel)。
    self.moved_since_capture = True
    # 通过互证、等待驾驶员确认的平地候选。与 pending_ref 分开: 后者只是第一次采集,
    # 用来做一致性 bootstrap; 这个已经过了互证, 是真正会被落盘的那一份。
    self.confirm_waiting = False
    self.confirm_up = np.zeros(3)
    self.gravity_samples = 0
    self.g_sum = np.zeros(3)
    self.gmag_ = 9.8
    self.forward_samples = 0
    self.f_sum = np.zeros(3)
    self.cs_seen = False
    self.cs_vego = 0.0
    self.cs_aego = 0.0
    self.cs_steer = 0.0
    self.cs_yaw = 0.0
    self.cs_yaw_live = 0
    self.gyro = np.zeros(3)
    self.gyro_seen = False
    self.contam_sum = 0.0
    self.roll_gyz = 0.0
    self.yaw_gyz = 0.0
    self.axis_check_samples = 0
    self.axis_warned = False
    self.pitch_gyz = 0.0
    self.turn_votes = [0, 0]           # [0] 左转, [1] 右转; 只记符号票
    self.turn_samples = [0, 0]
    self.left_right_confirmed = False
    self.fwd_roll_gyz = 0.0
    self.fwd_pitch_gyz = 0.0
    self.fwd_gain_samples = 0
    self.pitch_gyz = 0.0
    self.turn_votes = [0, 0]           # [0] 左转, [1] 右转; 只记符号票
    self.turn_samples = [0, 0]
    self.left_right_confirmed = False
    self.provisional_ = False       # 见 matrix_ready: 存矩阵已用于发布, 但还没过校验
    self.load_matrix()

  def loaded(self):
    return self.loaded_

  def matrix_ready(self):
    # 与 ch347t.cc 的 matrix_ready() 同义: 有矩阵可发布 != 矩阵已被标定确认。
    # 重新标定期间不扣 IMU —— 扣掉的后果是 locationd 起不来 -> liveParameters 整段失效 ->
    # 横向控制退回默认车辆参数, 而车照开。详见 ch347t.cc 里 matrix_ready 的注释。
    return self.loaded_ or self.provisional_

  def apply(self, v):
    v[:] = self.m @ v
    return v

  def set_fingerprint(self, fp):
    if not fp or fp == self.fingerprint:
      return
    self.fingerprint = fp
    self.load_matrix()
    self.load_reference()

  # ------------------------------------------------------------------
  # per-vehicle document helpers (same shape as ch347t.cc's)
  # ------------------------------------------------------------------
  def _entry(self, doc, key=PARAM_KEY):
    if not self.fingerprint or "{" not in doc:
      return ""
    k = '"%s"' % self.fingerprint
    i = doc.find(k)
    if i < 0:
      return ""
    j = doc.find('"', doc.find(':', i + len(k)))
    if j < 0:
      return ""
    e = doc.find('"', j + 1)
    return doc[j + 1:e] if e > 0 else ""

  def _upsert(self, doc, value):
    if not self.fingerprint:
      return doc
    k = '"%s"' % self.fingerprint
    i = doc.find(k)
    if i >= 0:
      j = doc.find('"', doc.find(':', i + len(k)))
      e = doc.find('"', j + 1)
      return doc[:j + 1] + value + doc[e:]
    if "{" not in doc:
      return '{"%s": "%s"}' % (self.fingerprint, value)
    return doc.rstrip().rstrip("}").rstrip().rstrip(",") + ', "%s": "%s"}' % (self.fingerprint, value)

  # ------------------------------------------------------------------
  def forward_window_open(self):
    """这一帧能不能用于 forward 行。

    "直"由陀螺判定: w_yaw = w.up 只依赖 up, 而 forward/left 还没求出来时它已经是准的, 所以
    没有循环依赖。不用方向盘角 —— 本车型上它不可信(carstate.py 在 |steer|>90 之后冻结 offset,
    实测漂到 ±377 度)。门控一断, 上层会把这次加速整段丢弃, 保证"一次加速"是连续的。
    """
    if not self.cs_seen:
      return False
    if not (self.cs_aego > self.CS_AEGO_MIN and self.cs_vego > self.CS_VEGO_MIN):
      return False
    if not self.gyro_seen:
      return False
    # "直"由陀螺判定: w_yaw = w.up 只依赖 up, forward/left 还没求出来时它已经是准的
    w_yaw = float(self.gyro @ self.g_sum)
    return abs(w_yaw * self.cs_vego) <= self.STRAIGHT_LATERAL_MAX

  def feed_car_state(self, vego, aego, steering_deg):
    self.cs_vego = vego
    self.cs_aego = aego
    self.cs_steer = steering_deg
    self.cs_seen = True

  def feed_gyro(self, g):
    """未套安装矩阵的陀螺原始值, 与加速度计同一个设备坐标系。

    phase 2 只取它在 up 轴上的分量 —— 已知轴上的角速度分量不依赖另外两根轴, 所以这一步
    不含 forward/left 的信息, 也就没有循环依赖。陀螺是校准其他数据的基准, 这里不对它的
    数值做任何缩放/去偏/平滑, 只确定方向。
    """
    self.gyro = np.asarray(g, dtype=float)
    self.gyro_seen = True

  def _accumulate_forward_axis_gain(self, f):
    """累积"候选 forward 行"的俯仰对横滚增益, 用来自动反解该行的偏航误差。

    为什么是俯仰而不是横摆: forward 行绕 up 转 delta 之后,
        w . f = cos(delta)*(w . f_true) + sin(delta)*(w . left_true)
    漏进来的是**俯仰**。横摆不会漏 —— 纯横摆沿 up, 而 up 与任何 forward 行都垂直, 所以拿横摆
    做的增益恒等于 0, 无论 forward 行错多少。俯仰才是有信号的那个(纵向加减速引起的点头)。
    """
    left = np.cross(self.g_sum, f)
    w_pitch = float(self.gyro @ left)
    if abs(w_pitch) < self.FORWARD_GAIN_PITCH_MIN:
      return
    w_roll = float(self.gyro @ f)
    self.fwd_roll_gyz += w_roll * w_pitch
    self.fwd_pitch_gyz += w_pitch * w_pitch
    self.fwd_gain_samples += 1

  def _forward_axis_yaw_error(self):
    """返回候选 forward 行的偏航误差(弧度), 弯道样本不够时返回 None。"""
    if self.fwd_gain_samples < self.FORWARD_GAIN_MIN_SAMPLES or self.fwd_pitch_gyz <= 1e-9:
      return None
    return math.asin(max(-1.0, min(1.0, self.fwd_roll_gyz / self.fwd_pitch_gyz)))

  def _reset_forward_axis_gain(self):
    self.fwd_roll_gyz = 0.0
    self.fwd_pitch_gyz = 0.0
    self.fwd_gain_samples = 0

  @staticmethod
  def _rotate_about_up(f, up, rad):
    """Rodrigues 旋转, 绕 up 转 rad, 返回归一化后的向量。"""
    c, s = math.cos(rad), math.sin(rad)
    k = np.cross(up, f)
    kd = float(up @ f)
    out = c * f + s * k + (1.0 - c) * kd * up
    n = float(np.linalg.norm(out))
    return out / n if n > 1e-6 else f

  def _confirm_left_right(self, a):
    """第三阶段: 一次转向定左右。

    up(重力) + forward(直线加速) 已经把坐标系定死了 —— left = up x forward —— 所以理论上没有
    可争的。这一步只做**符号确认**: 万一"直线加速"那一下其实采在弯里, forward 就是拧偏的,
    left 整个反了。左转时向心加速度指向左, 若持续不符, 说明平面内两轴要一起翻, 才保持右手。
    """
    if self.left_right_confirmed or not self.loaded_ or not self.gyro_seen or not self.cs_seen:
      return
    # 下面全部在**激活矩阵**自己的坐标系里算, 一律用它的行, 不能用 g_sum。
    # g_sum 是第一阶段的累加器: 会被 check_reset_request 清零、在还在收集时被运动清零、每次重新
    # 标定开头又清零。已有矩阵时 loaded_ 为真但 g_sum 可能只累了一半 —— w_yaw 和去重力用的是半
    # 成品向量, 而 m[1] 来自活矩阵, 两个来源混起来会给符号判据带来系统性偏差(实测 7 段里 2 段
    # 因此投成"反了", 而它们的 forward 互相只差 7 度, 真翻转应该差约 180 度)。
    u = self.m[2]
    w_yaw = float(self.gyro @ u)
    if abs(w_yaw) < self.TURN_YAW_MIN or self.cs_vego < self.TURN_VEGO_MIN:
      return
    dot = float(a @ u)
    h = a - dot * u
    lat = float(self.m[1] @ h)          # 横向比力在"左"轴上的投影
    if abs(lat) < self.TURN_LAT_MIN:
      return
    # 只用**符号**, 按转弯方向分别投票, 多数者胜。
    #
    # 左转时车体系横向比力必然为正(右转为负): 本车型悬挂侧倾只有 1~3 度, g*sin(roll) 约
    # 0.17 m/s^2, 而弯道向心加速度是好几 m/s^2, 抵消不掉。所以符号本身就是可靠判据。
    #
    # 投票而不是累加幅值很关键: 接近零的帧就不该按"有多小"折算权重 —— 之前的幅值加权和
    # 造成过假翻转(7 段里 2 段判成"反了", 而它们的 forward 距其他段只有 3~14 度; 真翻转应该
    # 显示约 180 度)。
    idx = 0 if w_yaw > 0 else 1
    self.turn_votes[idx] += 1 if lat * w_yaw > 0 else -1
    self.turn_samples[idx] += 1
    if self.turn_samples[idx] < self.TURN_MIN_SAMPLES:
      return
    which = "左" if idx == 0 else "右"
    margin = abs(self.turn_votes[idx])
    # 第二道保险: 攒够帧数之后, 票还必须**明确**占优, 否则这个桶作废继续等。
    # 实测票优势随 TURN_LAT_MIN 在 65%~100% 之间浮动, 说明有些转弯确实含相当比例的帧,
    # 其符号完全由噪声决定。翻转是破坏性的(把约 7 度误差变成约 177 度), 边缘证据应该丢掉,
    # 而不是让它去定坐标系。
    if margin < self.TURN_MIN_MARGIN * self.turn_samples[idx]:
      cloudlog.warning(
        f"InstallationCalib: {which}转攒到 {self.turn_samples[idx]} 帧, 但票数只有 "
        f"{margin}/{self.turn_samples[idx]} ({100.0*margin/max(1,self.turn_samples[idx]):.0f}%), "
        f"不足以定左右, 丢弃该桶继续等下一次转弯")
      self.turn_votes[idx] = 0
      self.turn_samples[idx] = 0
      return
    self.left_right_confirmed = True
    if self.turn_votes[idx] < 0:
      self.m[0] = -self.m[0]
      self.m[1] = -self.m[1]
      cloudlog.warning(
        f"InstallationCalib: {margin}/{self.turn_samples[idx]} 个{which}转样本投票认为平面内两轴反了"
        f"(多数差 {margin}), 已翻转 forward 与 left")
    else:
      cloudlog.info(
        f"InstallationCalib: 左右已由{which}转确认: {margin}/{self.turn_samples[idx]} 票一致"
        f"(多数差 {margin})")

  def audit_axes(self, g):
    """矩阵到底描述的是陀螺的轴, 还是只描述了加速度计的轴。

    已知轴上的角速度分量只依赖该轴本身, 不依赖另外两根轴。up 由重力捕获定好之后:
        w_yaw  = w . up    已经是对的
        w_roll = w . f     弯道里应该很小, 因为车几乎不侧倾
    如果 forward 行绕 up 转了 delta(正是 phase 2 在解的那个误差), 横摆就会漏进横滚通道:
        w_roll ~ w_yaw * sin(delta)
    于是横摆对横滚的最小二乘增益就直接量出了 delta, 而且只用这一个设备:
        sin(delta) = sum(w_roll * w_yaw) / sum(w_yaw^2)
    正确的矩阵会让增益趋于 0。这只是**方向**的检查: 全程不对陀螺数值做任何缩放/去偏/滤波;
    矩阵不对, 被拒的是矩阵。
    """
    if not self.loaded_:
      return
    g = np.asarray(g, dtype=float)
    w_pitch = float(self.m[1] @ g)
    if abs(w_pitch) < self.AXIS_CHECK_PITCH_MIN:
      return
    w_roll = float(self.m[0] @ g)
    self.roll_gyz += w_roll * w_pitch
    self.pitch_gyz += w_pitch * w_pitch
    self.axis_check_samples += 1

    if self.axis_warned or self.axis_check_samples < self.AXIS_CHECK_MIN_SAMPLES:
      return
    if self.pitch_gyz <= 1e-9:
      return
    deg = math.degrees(math.asin(max(-1.0, min(1.0, self.roll_gyz / self.pitch_gyz))))
    if abs(deg) > self.AXIS_YAW_ERROR_MAX_DEG:
      self.axis_warned = True
      cloudlog.warning(
        f"InstallationCalib: 使用中的矩阵把 forward 行偏了 {deg:.1f} 度 —— 横摆漏进了横滚通道, "
        f"所以 gyro x 不是横滚角速度。矩阵不对, 陀螺数据没问题; 需要重新标定。")

  def feed_accel(self, a):
    n = float(np.linalg.norm(a))
    if n > 30.0:
      return

    # 第三阶段: 只要矩阵在位就随时可跑, 只需要一次真的转向
    self._confirm_left_right(a)

    # ---- phase 1: gravity -> up ----
    if self.gravity_samples < self.GRAVITY_NEED:
      # 加速度幅值分不出"停住"和"以0.5 m/s 蠕行": 两者都没有加速度, |a| 都是 9.8。
      # 只看幅值累积的话, 攒出来的窗口里全是蠕行帧, 然后在验收那一步被 car_confirmed_still()
      # 整窗丢掉。实测重放真实行程时, 8 次攒满的窗口有 7 次是在车还在滚动(vEgo 0.27~0.81)
      # 时完成的, 于是状态机无限重启、永远出不了阶段1, 整趟行程 forward_samples 保持 0。
      #
      # 所以累加本身就用验收那一套静止判据, 让这 60 帧真的是 60 帧静止。
      # 车没重新动过之前不攒新一窗: 互证要的是两次独立采集(见 moved_since_capture)。
      if (self.moved_since_capture and self.NORM_MIN < n < self.NORM_MAX and
          self.car_confirmed_still()):
        self.g_sum += a
        self.gravity_samples += 1
      else:
        self.reset_gravity()
        # 只有真的动了才重新武装。car_confirmed_still() 正是区分"车动了"和"这一窗还不许开"的判据。
        if not self.car_confirmed_still():
          self.moved_since_capture = True
      if self.gravity_samples >= self.GRAVITY_NEED:
        up = self.g_sum / self.gravity_samples
        self.g_sum = up
        gn = float(np.linalg.norm(up))
        if 9.0 < gn < 10.5:
          self.g_sum = up / gn
          self.gmag_ = gn
          self.accept_gravity_candidate()
        else:
          self.reset_gravity()
      return

    # ---- phase 2: 直线加速 -> forward ----
    #
    # 三段各自取最干净的源, 互相交叉验证:
    #   up      <- 静止时的加速度计(重力; write-once 的参考把它钉住)
    #   forward <- 加速时的加速度计(牵引力指向车头)
    #   left    <- up x forward, 再由一次转向**确认**
    # 固定 1 秒、取连续的一段。事后不做任何修正: 中途不加速或开始转向, 整段作废。
    if self.forward_samples < self.FORWARD_NEED:
      if self.forward_window_open():
        dot = float(a @ self.g_sum)
        h = a - dot * self.g_sum
        hn = float(np.linalg.norm(h))
        if hn > self.MOTION_H_MIN:
          self.f_sum += h / hn
          self.forward_samples += 1
      # 门控断了就跳过。样本**允许跨多次直线加速拼接**: 这里不做任何积分, 每个加速度样本都
      # 独立给出一个方向, 所以把不同事件的样本平均, 量的还是同一个物理量(车头方向)。
      # 实测拼接比"必须连续一秒"只多 0.6 度 p50, 却换来高得多的可采段数。
      # 也试过"偏离当前均值就丢"的鲁棒平均, 结果更差(p90 49 度, 且丢掉 83% 样本) ——
      # 运行均值一旦起偏, 就会把后面正确的样本当成离群丢掉。
      return

    if not self.computed_:
      self.compute_and_apply()

  def car_confirmed_still(self):
    return self.cs_seen and abs(self.cs_vego) < self.STILL_VEGO_MAX and abs(self.cs_aego) < self.STILL_AEGO_MAX

  def accept_gravity_candidate(self):
    up = self.g_sum
    angle = None
    if self.has_reference_:
      angle = math.degrees(math.acos(max(-1.0, min(1.0, float(self.ref_up @ up)))))
    ok = (angle <= self.REFERENCE_MAX_ANGLE_DEG) if self.has_reference_ else self.car_confirmed_still()
    if not ok:
      if self.has_reference_:
        cloudlog.warning(f"InstallationCalib: gravity capture {angle:.1f} deg from reference, discarding")
        if angle > self.REFERENCE_RESET_ANGLE_DEG:
          self.clear_reference()
      else:
        cloudlog.warning("InstallationCalib: first gravity capture discarded, car was not confirmed stationary")
      self.reset_gravity()
      return

    if not self.has_reference_:
      # write-once 意味着一次坡道上的采集会永久成为这把尺子, 而 Auto Hold 在坡道上同样满足
      # "静止"。所以必须两次独立采集互相印证之后才落盘。
      if self.pending_ref_frames > 0:
        pang = math.degrees(math.acos(max(-1.0, min(1.0, float(self.pending_ref @ up)))))
        if pang <= self.REFERENCE_BOOTSTRAP_DEG:
          # 两次互证只说明测量可重复, 说明不了路面是**平**的 —— 同一个坡上两次也会完美吻合。
          # 这一点只能由驾驶员确认, 所以先把候选挂起等按钮。
          cloudlog.info(
            "InstallationCalib: second capture agrees to %.2f deg - holding it as the flat-ground "
            "candidate, waiting for the driver to confirm the road is level", pang)
          self.confirm_up = up.copy()
          self.confirm_waiting = True
        else:
          cloudlog.warning(f"InstallationCalib: two stationary captures differ by {pang:.1f} deg, waiting for a third")
          self.pending_ref = up.copy()
          # 挂起的候选必须作废: 它是在另一个地点、另一个时间采到的, 现在已经不代表车所在的位置。
          # 留着它的话, 驾驶员此刻在另一个坡上点确认, 存进去的就是那个坡。
          self.confirm_waiting = False
      else:
        self.pending_ref = up.copy()
        self.pending_ref_frames = 1
      # 刚挂起的候选(首个 / 刷新后的 / 凑齐互证的那一对)都是**这一次**停车采到的; 同一次停车里
      # 再攒一窗不算独立样本。
      self.moved_since_capture = False
    else:
      self.confirm_waiting = False
    self.validate_saved_matrix()

    # ...并且只在还没有 reference 时清累积器。这是让"两次互证"这条路走得通的开关: 以前一窗攒满之后
    # gravity_samples 就一直停在 GRAVITY_NEED, feed_accel 里的阶段1从此被跳过, 那句 "waiting for a
    # second" 承诺的第二次采集永远不会来, confirm_waiting 永远不会武装, 驾驶员永远不会被问, 而
    # 阶段2/3 直接拿这一份没确认过的 up 跑了。实测在驾驶员自己的 route 00000020 (Camry, 该车首次
    # 标定) 上: 15:24:46 "first stationary capture held as a candidate - waiting for a second", 之后
    # 41 段再无第二次采集; 15:37:52 "installation matrix updated and saved" 就是拿那一份采的, 而
    # ImuReferenceUp 在任何一条路线上都不存在。
    #
    # 留在阶段1 同时也挡住了"拿未验证的 up 去存矩阵": feed_accel 在 gravity_samples < GRAVITY_NEED
    # 时提前 return, 阶段2/3 起不来, compute_and_apply() 也就跑不到。g_sum 一起清零 —— 它就是
    # 阶段2/3 要用的 up, 也正是我们还不信任的那个值。驾驶员确认后由 check_confirm_up_request()
    # 把两者放回去。
    if not self.has_reference_:
      self.reset_gravity()

  def check_confirm_up_request(self):
    """消费 UI 的"路面是平的, 就存它"请求。

    只在**还没有 reference** 时有意义: 一旦有了 reference, 它会锚定之后所有采集,
    没有东西需要驾驶员确认。行车中触发则直接清掉不采纳 —— 否则行驶中的一次点击会被
    应用在很久之后的某个停车点, 那不是驾驶员想确认的位置。
    """
    requested = False
    try:
      requested = self.params.get_bool(self.CONFIRM_UP_PARAM)
    except Exception as e:
      cloudlog.warning(f"InstallationCalib: confirm-up read error: {e}")
      return
    if not requested:
      return
    self.params.remove(self.CONFIRM_UP_PARAM)
    if self.has_reference_:
      cloudlog.info("InstallationCalib: confirm-up ignored, a reference already exists")
      return
    if not self.confirm_waiting:
      cloudlog.warning(
        "InstallationCalib: confirm-up ignored - no corroborated flat-ground candidate yet "
        "(park still until the gravity reference is ready, then confirm)")
      return
    if not self.car_confirmed_still():
      cloudlog.warning("InstallationCalib: confirm-up ignored - the car is not stationary")
      return
    self.g_sum = self.confirm_up.copy()
    # 阶段1 就此算"已完成", 而且用的是确认过的 up —— 这样阶段2/3 可以马上开始, 不必再等一次停车。
    self.gravity_samples = self.GRAVITY_NEED
    self.moved_since_capture = True
    self.confirm_waiting = False
    self.save_reference()
    cloudlog.warning("InstallationCalib: driver confirmed level ground, stored the gravity reference")

  def reset_gravity(self):
    self.gravity_samples = 0
    self.g_sum = np.zeros(3)

  def reset_forward(self):
    self.forward_samples = 0
    self.f_sum = np.zeros(3)

  def validate_saved_matrix(self):
    if not self.saved_loaded_:
      return
    up = self.g_sum
    ang = math.degrees(math.acos(max(-1.0, min(1.0, float(self.saved_m[2] @ up)))))
    limit = self.REFERENCE_MAX_ANGLE_DEG if self.has_reference_ else self.MATCH_ANGLE_DEG
    if ang > limit:
      self.invalidate_saved()
      return
    z = float(self.saved_m[2] @ up) * self.gmag_
    if abs(z) > self.GRAVITY_Z_MIN:
      self.m = self.saved_m.copy()
      self.loaded_ = True
      self.provisional_ = False
    else:
      self.invalidate_saved()

  def compute_and_apply(self):
    self.computed_ = True
    if self.gravity_samples < self.GRAVITY_NEED:
      return
    f = self.f_sum / self.forward_samples
    fn = float(np.linalg.norm(f))
    if fn < self.FORWARD_MIN_ENERGY:
      self.reset_forward()
      self.computed_ = False
      return
    f = f / fn
    up = self.g_sum
    f = f - float(f @ up) * up
    fn = float(np.linalg.norm(f))
    if fn < self.FORWARD_MIN_ENERGY:
      return
    f = f / fn

    # 用陀螺自身的动力学, 自动把 forward 行的偏航误差转回去。
    # 累积量是在这一行构建过程中填的, 所以它报的是**这一行**的偏航误差, 不是上一版矩阵的。
    # 绕 up 转 -delta 之后, left 由 up x f 重建, 整个平面内的朝向一起改正且保持右手。
    # 事后重测应当回到 0, 这本身就是验收条件。
    # 只报告, 不用来改矩阵。gain 确实真实且高度可重复, 但 37 段真实日志量到 median -14.7 度、
    # 97% 同号 —— 远大于它本该消除的 6.6 度段间漂移, 因为车自身的俯仰/横滚动力学落在同一个通道上。
    # 逐段按它旋转会让跨段散布在两个方向上都变差(半信任 1.10x, 反向 1.82x), 拿它去改矩阵等于
    # 用更大的误差换 6.6 度。改这里之前先看 analysis_oscillation/verify_correction_helps.py。
    fix = self._forward_axis_yaw_error()
    if fix is not None:
      cloudlog.info(
        f"InstallationCalib: 陀螺俯仰增益反推 forward 行偏了 {math.degrees(fix):.1f} 度偏航 "
        f"({self.fwd_gain_samples} 样本) —— 仅报告, 不应用")
    self._reset_forward_axis_gain()
    new_m = np.vstack([f, np.cross(up, f), up])

    if self.has_reference_:
      rang = math.degrees(math.acos(max(-1.0, min(1.0, float(new_m[2] @ self.ref_up)))))
      if rang > self.REFERENCE_MAX_ANGLE_DEG:
        self.reset_forward()
        self.computed_ = False
        return

    # forward 行没有独立的参考, 它就是"直线加速时水平分量"的方向, 而持续的小弯会把那个方向抹偏。
    # 实测 115 段真实日志, 这一行在标定之间漂移 p50 6.6 度 / p90 10.0 度 —— 比离散度门控能拦的
    # 都大, 因为持续转弯是高度自洽的, 能量高但方向是错的。
    # 但安装方式在两次行驶之间不会变, 所以已有存矩阵时, 新的 forward 行差这么多就是采集被污染,
    # 而不是 IMU 被移动过(后者由 up 行和重力校验负责)。
    if self.saved_loaded_:
        fang = math.degrees(math.acos(max(-1.0, min(1.0, float(new_m[0] @ self.saved_m[0])))))
        if fang > self.FORWARD_AGREE_DEG:
          cloudlog.warning(f"InstallationCalib: new forward row is {fang:.1f} deg from stored matrix, discarding")
          self.reset_forward()
          self.computed_ = False
          return

    tr = float(np.trace(new_m @ self.m.T))
    angle = math.degrees(math.acos(max(-1.0, min(1.0, (tr - 1.0) / 2.0))))
    # 和真正在发布的矩阵比, 它可能只是 provisional 的存矩阵。无条件采纳会让每次行驶都重写
    # 存矩阵, 哪怕新估计与旧的只差远小于 SWITCH_ANGLE_DEG。
    if angle >= self.SWITCH_ANGLE_DEG or not (self.loaded_ or self.provisional_):
      self.m = new_m
      self.loaded_ = True
      self.provisional_ = False
      self.save_matrix()
      cloudlog.info("InstallationCalib: installation matrix updated and saved")

  # ------------------------------------------------------------------
  def load_matrix(self):
    self.saved_loaded_ = False
    # 换车时不能把 A 车的矩阵挂在 B 车名下继续发布
    self.provisional_ = False
    self.m = np.eye(3)
    self.saved_m = np.eye(3)
    if not self.fingerprint:
      return
    try:
      raw = str(self.params.get(self.PARAM_KEY) or "")
    except Exception as e:
      cloudlog.warning(f"InstallationCalib: load error: {e}")
      return
    if not raw.strip():
      return
    entry = self._entry(raw) or (raw.strip() if "{" not in raw else "")
    if not entry:
      return
    try:
      vals = [float(x) for x in entry.split(",")]
    except ValueError:
      cloudlog.warning(f"InstallationCalib: failed to parse saved matrix for {self.fingerprint}")
      return
    if len(vals) != 9:
      cloudlog.warning(f"InstallationCalib: failed to parse saved matrix ({len(vals)} values)")
      return
    self.saved_m = np.array(vals).reshape(3, 3)
    self.saved_loaded_ = True
    # 立刻用它发布, 不等重力采集和人工确认。重新标定那几分钟车是开着的, 扣住 IMU 等于
    # 让车在没有姿态的情况下跑默认横向模型。validate_saved_matrix() 仍然负责判断这台
    # IMU 有没有被重新安装; 若被移动过, invalidate_saved() 会清掉这里, 那时静默是应该的。
    self.m = self.saved_m.copy()
    self.provisional_ = True
    cloudlog.info(f"InstallationCalib: loaded matrix for {self.fingerprint}, publishing with it now "
                  f"(pending validation)")

  def load_reference(self):
    self.has_reference_ = False
    self.ref_up = np.zeros(3)
    if not self.fingerprint:
      return
    try:
      raw = str(self.params.get(self.REF_PARAM) or "")
    except Exception:
      return
    if not raw.strip():
      return
    entry = self._entry(raw, self.REF_PARAM) or (raw.strip() if "{" not in raw else "")
    if not entry:
      return
    try:
      v = np.array([float(x) for x in entry.split(",")])
    except ValueError:
      return
    if v.size != 3 or np.linalg.norm(v) < 0.5:
      return
    self.ref_up = v / np.linalg.norm(v)
    self.has_reference_ = True

  def save_reference(self):
    self.ref_up = self.g_sum.copy()
    self.has_reference_ = True
    try:
      buf = ",".join(f"{x:.9f}" for x in self.ref_up)
      doc = str(self.params.get(self.REF_PARAM) or "")
      if "{" not in doc and doc.strip():
        doc = '{"__legacy__": "%s"}' % doc.strip()
      self.params.put(self.REF_PARAM, self._upsert(doc, buf))
    except Exception as e:
      cloudlog.warning(f"InstallationCalib: reference save error: {e}")

  def clear_reference(self):
    # reference 一掉, 两次互证的流程就重来, 而它必须能在**当前**这个停车点就开始采: 要么是驾驶员
    # 在这里按了"重新标定", 要么是安装确实动了。
    self.moved_since_capture = True
    self.has_reference_ = False
    self.ref_up = np.zeros(3)
    self.pending_ref_frames = 0
    self.confirm_waiting = False

  def save_matrix(self):
    if not self.fingerprint:
      cloudlog.warning("InstallationCalib: no car fingerprint, not saving matrix")
      return
    try:
      buf = ",".join(f"{x:.9f}" for x in self.m.ravel())
      doc = str(self.params.get(self.PARAM_KEY) or "")
      # 裸的逗号分隔值是"还没有按车索引"时代的旧格式, 收编进 keyed 文档再写回。
      if "{" not in doc and doc.strip():
        doc = '{"__legacy__": "%s"}' % doc.strip()
      self.params.put(self.PARAM_KEY, self._upsert(doc, buf))
    except Exception as e:
      cloudlog.warning(f"InstallationCalib: save error: {e}")

  def invalidate_saved(self):
    self.saved_loaded_ = False
    self.loaded_ = False
    self.provisional_ = False
    self.saved_m = np.eye(3)
    self.m = np.eye(3)

