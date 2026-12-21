"""fill_route_state 单测: 多路线状态缓存的事件合并逻辑(纯函数, 无 OEM 依赖)。"""
from types import SimpleNamespace

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.mapd.byd.bridge import fill_route_state


def lane_navi(sd_n, path_id, id_valid=True):
  avail = 1 if id_valid else 0
  return SimpleNamespace(sd_paths=list(range(sd_n)),
                         path=SimpleNamespace(available=avail, id=path_id))


def fresh():
  return {"count": 0, "selected": 0, "req": 0, "ok": False}


class TestFillRouteState(OpenpilotTestCase):
  def test_lane_navi_sets_count_and_selected(self):
    r = fresh()
    fill_route_state(r, lane_navi=lane_navi(3, 101))
    assert r["count"] == 3 and r["selected"] == 101

  def test_invalid_path_id_keeps_prior_selected(self):
    r = fresh()
    fill_route_state(r, lane_navi=lane_navi(2, 55))
    fill_route_state(r, lane_navi=lane_navi(2, 0, id_valid=False))
    assert r["selected"] == 55  # ID_VALID 未置位, 不覆盖

  def test_sts_records_request(self):
    r = fresh()
    fill_route_state(r, sts=SimpleNamespace(path_id_req=7))
    assert r["req"] == 7
    fill_route_state(r, sts=SimpleNamespace(path_id_req=0))
    assert r["req"] == 7  # 0 视为无请求, 不覆盖

  def test_confirm_updates_selected_and_ok(self):
    r = fresh()
    fill_route_state(r, conf=SimpleNamespace(path_id_resp=9, status_code=0))
    assert r["selected"] == 9 and r["ok"] is True
    fill_route_state(r, conf=SimpleNamespace(path_id_resp=12, status_code=1))
    assert r["selected"] == 12 and r["ok"] is False

  def test_events_are_independent(self):
    r = fresh()
    fill_route_state(r, lane_navi=lane_navi(4, 200))
    fill_route_state(r, sts=SimpleNamespace(path_id_req=201))
    # 只有 lane_navi 事件的一帧不应清掉 count
    fill_route_state(r, lane_navi=lane_navi(4, 201))
    assert r["count"] == 4 and r["selected"] == 201 and r["req"] == 201
