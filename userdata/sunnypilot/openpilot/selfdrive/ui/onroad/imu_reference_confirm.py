"""首次(或重建)重力基准时, 在 onroad 停车那一刻弹一次确认框。

逐文件移植自参考项目(/home/dengjian/Sunnypilot, 分支 pc-port)
openpilot/selfdrive/ui/onroad/imu_reference_confirm.py, 仅把
params.put("InstallationCalibConfirmUp", "1") 改为 put int(本仓库 Params
对 INT 键做了严格类型校验, 写字符串会 TypeError)。

为什么放在这里, 而不是让驾驶员自己去设置里找:
  基准能不能存, 取决于路面是不是**平**, 加速度计分辨不了 —— 2% 坡上停车读数和在平路上完全
  一样。所以必须有人点一下头。既然要人参与, 就该在驾驶员本来就在看的地方出现。

为什么只在停车时弹:
  确认的对象是"车静止于平地", 所以条件本身就是静止。行驶中弹窗既没有意义, 也会分散注意力。

去重:
  ImuCalibState 会一直是 4 直到确认成功, 所以必须按 state 的**进入沿**触发, 而不是每帧判断。
  否则确认后桥还没来得及消费掉 param, 就会被反复弹。
"""
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog
from openpilot.selfdrive.ui.ui_state import ui_state

# 与 byd_sensor_bridge.ImuCalib 的 STATE_NEEDS_CONFIRM 一致
STATE_NEEDS_CONFIRM = 4
# 低于这个速度才算"停住"。和标定那边的静止判据同一个量级。
STOPPED_VEGO = 0.5


class ImuReferenceConfirmOnce:
  """边沿触发的单次确认框。只在 state 进入 4 的那一刻、且车辆静止时弹一次。"""

  def __init__(self):
    self._last_state: int | None = None

  def update(self, params) -> None:
    try:
      state = int(params.get("ImuCalibState", return_default=True))
    except Exception:
      return

    # 只在进入沿触发。退出沿(确认成功或条件消失)只记录, 不弹。
    just_entered = self._last_state is not None and self._last_state != STATE_NEEDS_CONFIRM
    self._last_state = state
    if state != STATE_NEEDS_CONFIRM or not just_entered:
      return

    cs = ui_state.sm.get("carState")
    v_ego = float(getattr(cs, "vEgo", 0.0)) if cs is not None else 0.0
    if v_ego > STOPPED_VEGO:
      return

    def on_confirm(result: int) -> None:
      if result == DialogResult.CONFIRM:
        params.put("InstallationCalibConfirmUp", 1)

    gui_app.push_widget(ConfirmDialog(
      tr("车辆已静止, 已捕获重力方向。\n\n"
         "请确认当前停在**水平路面**上。加速度计无法区分平地与 2% 的坡, 但这个基准一旦保存"
         "就会长期使用, 若采在坡上将无法自动纠正。\n\n"
         "确认后不再需要这一步。"),
      tr("确认水平"), tr("取消"), rich=False, callback=on_confirm))
