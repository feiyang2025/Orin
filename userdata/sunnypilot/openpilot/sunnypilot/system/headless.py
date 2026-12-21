"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

无头(台架)模式: 没有能点按的屏幕, 首启的一次性确认必须由程序代答。

判定用环境变量 HEADLESS=1, 由 launch_pc.sh / replay_lexus_py.sh 的 setup_env 置位,
manager 托管起来的所有子进程都继承这个环境。

只在 manager_init 里调一次就够了: 写的都是 PERSISTENT 参数, 之后 hardwared 每轮重算
startup_conditions 时直接通过。不置位的话 started 永远 False, card/controlsd 不启动,
表现就是台架上"没有 carParams/carState"的卡死。
协议与训练版本每次启动都按当前代码里的常量重写, 所以升级后版本变了也不会退回未同意。
"""
import os

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.common.version import sunnylink_consent_declined, terms_version, terms_version_sp, training_version

ENV_VAR = "HEADLESS"

# hardwared 的 startup_conditions 与 UI onboarding 共同依赖的一次性确认项。
# sunnylink 按"已拒绝"写: 台架不联网上报, 也省得 consent 页停在 UI 上。
# IsDriverViewEnabled 必须为 False, 它本身就是 startup_conditions 的一项;
# 开路的相机流用 IsLiveStreaming 看, 不要用 driver view。
_CONFIRMED_PARAMS: dict[str, str | bool] = {
  "HasAcceptedTerms": terms_version,
  "HasAcceptedTermsSP": terms_version_sp,
  "CompletedTrainingVersion": training_version,
  "CompletedSunnylinkConsentVersion": sunnylink_consent_declined,
  "SunnylinkEnabled": False,
  "IsDriverViewEnabled": False,
  "DoUninstall": False,
}

# 单独挡住 started 的 offroad 告警: 正常流程要靠 UI 上点"忽略"才消失, 无头下没人点。
# Offroad_TemperatureTooHigh 不清, 温度是真要命的。
_BLOCKING_ALERTS = ("Offroad_ConnectivityNeeded", "Offroad_ExcessiveActuation")


def headless_mode() -> bool:
  return os.getenv(ENV_VAR, "0") == "1"


def skip_first_boot_confirmations(params: Params) -> None:
  """把协议/训练/consent 写成已完成, 并清掉挡住 startup 的告警。只在无头模式下调用。"""
  changed: list[str] = []
  for key, value in _CONFIRMED_PARAMS.items():
    if isinstance(value, bool):
      if params.get_bool(key) != value:
        params.put_bool(key, value, block=True)
        changed.append(f"{key}={value}")
    elif params.get(key) != value:
      params.put(key, value, block=True)
      changed.append(f"{key}={value}")

  for key in _BLOCKING_ALERTS:
    if params.get(key) is not None:
      params.remove(key)
      changed.append(f"-{key}")

  # Always Offroad(DeviceBootMode=1) 同样让 started 永远 False, 但那是有人在设置里关的,
  # 无头下没人能取消, 只提示不代改
  if params.get("DeviceBootMode") == 1:
    cloudlog.warning("[headless] DeviceBootMode=1 (Always Offroad): hardwared 不会进 onroad, 需要先取消")

  cloudlog.info(f"[headless] first boot confirmations skipped: {', '.join(changed) or 'nothing to change'}")
