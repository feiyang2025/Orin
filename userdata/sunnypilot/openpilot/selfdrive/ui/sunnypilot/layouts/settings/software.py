"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import subprocess
import time

from openpilot.selfdrive.ui.layouts.settings.software import SoftwareLayout
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.common.hardware import HARDWARE
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog
from openpilot.system.ui.widgets.list_view import text_item
from openpilot.system.ui.widgets.option_dialog import MultiOptionDialog

from openpilot.system.ui.sunnypilot.widgets.list_view import toggle_item_sp, button_item_sp
from openpilot.system.ui.sunnypilot.widgets.tree_dialog import TreeOptionDialog, TreeNode, TreeFolder


DESCRIPTIONS = {
  'disable_updates_offroad': tr_noop(
    "When enabled, automatic software updates will be off.<br><b>This requires a reboot to take effect.</b>"
  ),
  'disable_updates_onroad': tr_noop(
    "Please enable \"Always Offroad\" mode or turn off the vehicle to adjust these toggles."
  )
}


class SoftwareLayoutSP(SoftwareLayout):
  def __init__(self):
    super().__init__()
    self._git_commit_item = text_item(lambda: tr("Git Commit"), "")
    self._scroller.add_widget(self._git_commit_item)

    self._git_remote_btn = button_item_sp(
      lambda: tr("Git Remote"),
      lambda: tr("SWITCH"),
      description=lambda: tr("Switch the git remote to pull updates from"),
      callback=self._on_select_remote,
    )
    self._scroller.add_widget(self._git_remote_btn)
    self._remote_dialog: MultiOptionDialog | None = None

    self.disable_updates_toggle = toggle_item_sp(
      lambda: tr("Disable Updates"),
      description="",
      initial_state=ui_state.params.get_bool("DisableUpdates"),
      callback=self._on_disable_updates_toggled,
    )
    self._scroller.add_widget(self.disable_updates_toggle)

  def _on_select_remote(self):
    if ui_state.is_onroad():
      return

    remotes = subprocess.run(["git", "remote"], capture_output=True, text=True).stdout.strip().split("\n")
    remotes = [r for r in remotes if r]

    if not remotes:
      return

    display_names = []
    remote_urls = {}
    for name in remotes:
      url = subprocess.run(["git", "remote", "get-url", name], capture_output=True, text=True).stdout.strip()
      remote_urls[name] = url
      display_names.append(f"{name}  ({url})")

    def _on_remote_selected(result):
      if result == DialogResult.CONFIRM and self._remote_dialog is not None and self._remote_dialog.selection:
        selection = self._remote_dialog.selection
        selected_name = selection.split("  (")[0].strip()
        if selected_name in remote_urls:
          # Same mechanism as the Qt panel: persist the remote *name* for the
          # updater and leave origin's URL untouched. Rewriting origin here used
          # to make the displayed source and the one the updater actually used
          # disagree after switching panels.
          ui_state.params.put("UpdaterTargetRemote", selected_name, block=True)
          self._git_remote_btn.action_item.set_value(selected_name)
          subprocess.run(["pkill", "-SIGUSR1", "-f", "openpilot.system.updated.updated"], check=False)
      self._remote_dialog = None

    self._remote_dialog = MultiOptionDialog(tr("Select a remote"), display_names, "", callback=_on_remote_selected)
    gui_app.push_widget(self._remote_dialog)

  def _handle_reboot(self, result):
    if result == DialogResult.CONFIRM:
      ui_state.params.put_bool("DisableUpdates", self.disable_updates_toggle.action_item.get_state())
      ui_state.params.put_bool("DoReboot", True)
    else:
      self.disable_updates_toggle.action_item.set_state(ui_state.params.get_bool("DisableUpdates"))

  def _on_disable_updates_toggled(self, enabled):
    dialog = ConfirmDialog(tr("System reboot required for changes to take effect. Reboot now?"), tr("Reboot"), callback=self._handle_reboot)
    gui_app.push_widget(dialog)

  def _on_select_branch(self):
    current_git_branch = ui_state.params.get("GitBranch") or ""
    branches_str = ui_state.params.get("UpdaterAvailableBranches") or ""
    branches = [b for b in branches_str.split(",") if b]
    current_target = ui_state.params.get("UpdaterTargetBranch") or ""
    top_level_branches = [current_git_branch, "release-mici", "release-tizi", "staging", "dev", "master"]

    if HARDWARE.get_device_type() == "tici":
      top_level_branches = ["release-tici", "staging-tici"]
      branches = [b for b in branches if b.endswith("-tici")]

    top_level_nodes = [TreeNode(b, {'display_name': b}) for b in top_level_branches if b in branches]
    remaining_branches = [b for b in branches if b not in top_level_branches]
    prebuilt_nodes = [TreeNode(b, {'display_name': b}) for b in remaining_branches if b.endswith("-prebuilt")]
    non_prebuilt_nodes = [TreeNode(b, {'display_name': b}) for b in remaining_branches if not b.endswith("-prebuilt")]

    folders = [
      TreeFolder("", top_level_nodes),
      TreeFolder(tr("Prebuilt Branches"), prebuilt_nodes),
      TreeFolder(tr("Non-Prebuilt Branches"), non_prebuilt_nodes),
    ]

    def _on_branch_selected(result):
      if result == DialogResult.CONFIRM and isinstance(self._branch_dialog, TreeOptionDialog):
        selection = self._branch_dialog.selection_ref
        if selection:
          ui_state.params.put("UpdaterTargetBranch", selection)
          self._branch_btn.action_item.set_value(selection)
          self._download_btn.action_item.set_enabled(False)
          self._waiting_for_updater = True
          self._waiting_start_ts = time.monotonic()
          subprocess.run(["pkill", "-SIGUSR1", "-f", "openpilot.system.updated.updated"], check=False)
      self._branch_dialog = None

    self._branch_dialog = TreeOptionDialog(tr("Select a branch"), folders, current_target, "",
                                           on_exit=_on_branch_selected)

    gui_app.push_widget(self._branch_dialog)

  def _update_state(self):
    super()._update_state()
    show_advanced = ui_state.params.get_bool("ShowAdvancedControls")
    self.disable_updates_toggle.action_item.set_enabled(ui_state.is_offroad())
    self.disable_updates_toggle.set_visible(show_advanced)

    # Show the real updater error (pc_update.sh tail / fetch failure) instead of
    # only "failed to check for update".
    failed_count = ui_state.params.get("UpdateFailedCount") or 0
    last_error = (ui_state.params.get("LastUpdateException") or "").strip()
    if failed_count > 0 and last_error:
      self._download_btn.set_description(last_error.splitlines()[0][:400])
    else:
      self._download_btn.set_description("")

    commit = ui_state.params.get("GitCommit") or ""
    branch = ui_state.params.get("GitBranch") or ""
    if commit:
      self._git_commit_item.action_item.set_text(f"{branch} @ {commit[:10]}")
    else:
      self._git_commit_item.action_item.set_text("")

    git_remote = (ui_state.params.get("UpdaterTargetRemote") or
                  ui_state.params.get("GitRemote") or "origin")
    self._git_remote_btn.action_item.set_value(git_remote or tr("unknown"))

    disable_updates_desc = tr(DESCRIPTIONS["disable_updates_offroad"] if ui_state.is_offroad() else DESCRIPTIONS["disable_updates_onroad"])
    self.disable_updates_toggle.set_description(disable_updates_desc)
