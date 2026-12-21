import pytest

from openpilot.common.hardware import PC
from openpilot.system.updated.updated import Updater


class FakeParams(dict):
  def get(self, key, return_default=False):
    return dict.get(self, key)

  def put(self, key, value, block=False):
    self[key] = value

  def put_bool(self, key, value, block=False):
    self[key] = value

  def get_bool(self, key, return_default=False):
    return bool(dict.get(self, key, return_default))


def make_updater(**params):
  updater = Updater.__new__(Updater)
  updater.params = FakeParams(params)
  updater.branches = {}
  updater._branches_remote = params.get("UpdaterTargetRemote", "origin")
  updater._has_internet = False
  updater._pc_restart_required = False
  return updater


def test_target_remote_defaults_to_origin():
  assert make_updater().target_remote == "origin"
  assert make_updater(UpdaterTargetRemote="my-fork").target_remote == "my-fork"


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_is_not_ready_until_the_build_finished():
  updater = make_updater()
  assert updater.update_ready is False

  updater._pc_restart_required = True
  assert updater.update_ready is True


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_does_not_offer_an_update_without_the_target_branch():
  updater = make_updater(UpdaterTargetBranch="pc-port")
  updater.branches = {"other-branch": "deadbeef"}
  assert updater.update_available is False


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_fetch_pulls_builds_and_asks_for_a_restart(tmp_path, monkeypatch):
  import openpilot.system.updated.updated as updated_mod

  phases = tmp_path / "phases.txt"
  script = tmp_path / "pc_update.sh"
  script.write_text(f'#!/bin/bash\necho "$@" >> "{phases}"\nexit 0\n')
  script.chmod(0o755)
  monkeypatch.setattr(updated_mod, "PC_UPDATE_SCRIPT", str(script))

  updater = make_updater(UpdaterTargetBranch="pc-port", UpdaterTargetRemote="fork")
  updater.params = FakeParams(UpdaterTargetBranch="pc-port", UpdaterTargetRemote="fork")

  updater.fetch_update()

  lines = phases.read_text().splitlines()
  assert any("--phase pull" in line and "--branch pc-port" in line and "--remote fork" in line for line in lines)
  assert any("--phase build" in line for line in lines)
  assert updater.params["UpdaterState"] == "restart required"
  assert updater.params["UpdateAvailable"] is False
  assert updater._pc_restart_required is True
  assert updater.update_ready is True


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_fetch_failure_is_reported(tmp_path, monkeypatch):
  import openpilot.system.updated.updated as updated_mod

  script = tmp_path / "pc_update.sh"
  script.write_text('#!/bin/bash\necho "scons: build failed" >&2\nexit 3\n')
  script.chmod(0o755)
  monkeypatch.setattr(updated_mod, "PC_UPDATE_SCRIPT", str(script))

  updater = make_updater(UpdaterTargetBranch="pc-port")
  updater.params = FakeParams(UpdaterTargetBranch="pc-port")

  with pytest.raises(RuntimeError, match="pc_update pull failed"):
    updater.fetch_update()

  assert updater._pc_restart_required is False


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_does_not_offer_an_update_from_a_previous_remote():
  # Switching the download source must not keep advertising the old source's
  # update: the download would then fail against the new remote.
  updater = make_updater(UpdaterTargetBranch="pc-port", UpdaterTargetRemote="skllmd")
  updater.branches = {"pc-port": "deadbeef"}
  updater._branches_remote = "origin"

  assert updater.update_available is False


@pytest.mark.skipif(not PC, reason="PC-only update flow")
def test_pc_offers_the_update_from_the_current_remote():
  updater = make_updater(UpdaterTargetBranch="pc-port", UpdaterTargetRemote="skllmd")
  updater.branches = {"pc-port": "deadbeef"}
  updater._branches_remote = "skllmd"

  assert updater.update_available is True


def test_check_for_update_drops_the_old_branch_list_when_unreachable(monkeypatch):
  import subprocess
  import openpilot.system.updated.updated as updated_mod

  def fake_run(cmd, cwd=None):
    raise subprocess.CalledProcessError(1, cmd)

  monkeypatch.setattr(updated_mod, "run", fake_run)
  monkeypatch.setattr(updated_mod, "PC", False)

  updater = make_updater(UpdaterTargetRemote="gitea")
  updater.branches = {"pc-port": "deadbeef"}
  updater._branches_remote = "skllmd"

  updater.check_for_update()

  assert updater.branches == {}
  assert updater._branches_remote is None
  assert updater.update_available is False


def test_check_for_update_remembers_which_remote_the_branches_came_from(monkeypatch):
  import openpilot.system.updated.updated as updated_mod

  def fake_run(cmd, cwd=None):
    if cmd[:2] == ["git", "ls-remote"]:
      if "--heads" in cmd:
        return "deadbeef\trefs/heads/pc-port\n"
      return "deadbeef\tHEAD\n"
    if cmd[:2] == ["git", "rev-parse"] and "--abbrev-ref" in cmd:
      return "pc-port\n"
    if cmd[:2] == ["git", "rev-parse"]:
      return "deadbeef\n"
    return ""

  monkeypatch.setattr(updated_mod, "run", fake_run)

  updater = make_updater(UpdaterTargetBranch="pc-port", UpdaterTargetRemote="gitea")
  updater.branches = {}
  updater._branches_remote = None

  updater.check_for_update()

  assert updater._branches_remote == "gitea"
  assert updater.branches["pc-port"] == "deadbeef"
