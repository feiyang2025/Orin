#!/usr/bin/env python3
import sys
import os
import re
import datetime
import subprocess
import shutil
import signal
import fcntl
import threading
from collections import defaultdict
from pathlib import Path

from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.time_helpers import system_time_valid
from openpilot.common.markdown import parse_markdown
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert
from openpilot.common.hardware import PC, AGNOS, HARDWARE
from openpilot.common.version import get_build_metadata, SP_BRANCH_MIGRATIONS

LOCK_FILE = os.getenv("UPDATER_LOCK_FILE", "/tmp/safe_staging_overlay.lock")
STAGING_ROOT = os.getenv("UPDATER_STAGING_ROOT", "/data/safe_staging")

OVERLAY_UPPER = os.path.join(STAGING_ROOT, "upper")
OVERLAY_METADATA = os.path.join(STAGING_ROOT, "metadata")
OVERLAY_MERGED = os.path.join(STAGING_ROOT, "merged")
FINALIZED = os.path.join(STAGING_ROOT, "finalized")

OVERLAY_INIT = Path(os.path.join(BASEDIR, ".overlay_init"))

# PC-only: pull + LFS + submodules + deps, then rebuild, run only on an explicit
# "Download" click. See tools/pc_update.sh for the safety rules.
PC_UPDATE_SCRIPT = os.path.join(BASEDIR, "tools", "pc_update.sh")

# do not allow to engage after this many hours onroad and this many routes
HOURS_NO_CONNECTIVITY_MAX = 27
ROUTES_NO_CONNECTIVITY_MAX = 84
# send an offroad prompt after this many hours onroad and this many routes
HOURS_NO_CONNECTIVITY_PROMPT = 23
ROUTES_NO_CONNECTIVITY_PROMPT = 80


class UserRequest:
  NONE = 0
  CHECK = 1
  FETCH = 2

class WaitTimeHelper:
  def __init__(self):
    self.ready_event = threading.Event()
    self.user_request = UserRequest.NONE
    signal.signal(signal.SIGHUP, self.update_now)
    signal.signal(signal.SIGUSR1, self.check_now)

  def update_now(self, signum: int, frame) -> None:
    cloudlog.info("caught SIGHUP, attempting to downloading update")
    self.user_request = UserRequest.FETCH
    self.ready_event.set()

  def check_now(self, signum: int, frame) -> None:
    cloudlog.info("caught SIGUSR1, checking for updates")
    self.user_request = UserRequest.CHECK
    self.ready_event.set()

  def sleep(self, t: float) -> None:
    self.ready_event.wait(timeout=t)

def write_time_to_param(params, param) -> None:
  t = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
  params.put(param, t, block=True)

def read_time_from_param(params, param) -> datetime.datetime | None:
  t = params.get(param)
  if isinstance(t, datetime.datetime):
    return t
  return None

def run(cmd: list[str], cwd: str | None = None) -> str:
  return subprocess.check_output(cmd, cwd=cwd, stderr=subprocess.STDOUT, encoding='utf8')


def set_consistent_flag(consistent: bool) -> None:
  os.sync()
  consistent_file = Path(os.path.join(FINALIZED, ".overlay_consistent"))
  if consistent:
    consistent_file.touch()
  elif not consistent:
    consistent_file.unlink(missing_ok=True)
  os.sync()

def parse_release_notes(basedir: str) -> bytes:
  try:
    with open(os.path.join(basedir, "CHANGELOG.md"), "rb") as f:
      r = f.read().split(b'\n\n', 1)[0]  # Slice latest release notes
    try:
      return bytes(parse_markdown(r.decode("utf-8")), encoding="utf-8")
    except Exception:
      return r + b"\n"
  except FileNotFoundError:
    pass
  except Exception:
    cloudlog.exception("failed to parse release notes")
  return b""

def setup_git_options(cwd: str) -> None:
  # We sync FS object atimes (which NEOS doesn't use) and mtimes, but ctimes
  # are outside user control. Make sure Git is set up to ignore system ctimes,
  # because they change when we make hard links during finalize. Otherwise,
  # there is a lot of unnecessary churn. This appears to be a common need on
  # OSX as well: https://www.git-tower.com/blog/make-git-rebase-safe-on-osx/

  # We are using copytree to copy the directory, which also changes
  # inode numbers. Ignore those changes too.

  # Set protocol to the new version (default after git 2.26) to reduce data
  # usage on git fetch --dry-run from about 400KB to 18KB.
  git_cfg = [
    ("core.trustctime", "false"),
    ("core.checkStat", "minimal"),
    ("protocol.version", "2"),
    ("gc.auto", "0"),
    ("gc.autoDetach", "false"),
  ]
  for option, value in git_cfg:
    run(["git", "config", option, value], cwd)


def dismount_overlay() -> None:
  if os.path.ismount(OVERLAY_MERGED):
    cloudlog.info("unmounting existing overlay")
    run(["sudo", "umount", "-l", OVERLAY_MERGED])


def init_overlay() -> None:

  # The overlay staging area is only used on devices. On PC the updater works
  # directly on the git checkout, so there is nothing to mount.
  if PC:
    return

  # Re-create the overlay if BASEDIR/.git has changed since we created the overlay
  if OVERLAY_INIT.is_file() and os.path.ismount(OVERLAY_MERGED):
    git_dir_path = os.path.join(BASEDIR, ".git")
    new_files = run(["find", git_dir_path, "-newer", str(OVERLAY_INIT)])
    if not len(new_files.splitlines()):
      # A valid overlay already exists
      return
    else:
      cloudlog.info(".git directory changed, recreating overlay")

  cloudlog.info("preparing new safe staging area")

  params = Params()
  params.put_bool("UpdateAvailable", False, block=True)
  set_consistent_flag(False)
  dismount_overlay()
  run(["sudo", "rm", "-rf", STAGING_ROOT])
  if os.path.isdir(STAGING_ROOT):
    shutil.rmtree(STAGING_ROOT)

  for dirname in [STAGING_ROOT, OVERLAY_UPPER, OVERLAY_METADATA, OVERLAY_MERGED]:
    os.mkdir(dirname, 0o755)

  if os.lstat(BASEDIR).st_dev != os.lstat(OVERLAY_MERGED).st_dev:
    raise RuntimeError("base and overlay merge directories are on different filesystems; not valid for overlay FS!")

  # Leave a timestamped canary in BASEDIR to check at startup. The device clock
  # should be correct by the time we get here. If the init file disappears, or
  # critical mtimes in BASEDIR are newer than .overlay_init, continue.sh can
  # assume that BASEDIR has used for local development or otherwise modified,
  # and skips the update activation attempt.
  consistent_file = Path(os.path.join(BASEDIR, ".overlay_consistent"))
  if consistent_file.is_file():
    consistent_file.unlink()
  OVERLAY_INIT.touch()

  os.sync()
  overlay_opts = f"lowerdir={BASEDIR},upperdir={OVERLAY_UPPER},workdir={OVERLAY_METADATA}"

  mount_cmd = ["mount", "-t", "overlay", "-o", overlay_opts, "none", OVERLAY_MERGED]
  run(["sudo"] + mount_cmd)
  run(["sudo", "chmod", "755", os.path.join(OVERLAY_METADATA, "work")])

  git_diff = run(["git", "diff", "--submodule=diff"], OVERLAY_MERGED)
  params.put("GitDiff", git_diff, block=True)
  cloudlog.info(f"git diff output:\n{git_diff}")


def finalize_update() -> None:
  # PC updates are switched in by restarting the process after the build, so
  # there is no overlay to finalize.
  if PC:
    return

  """Take the current OverlayFS merged view and finalize a copy outside of
  OverlayFS, ready to be swapped-in at BASEDIR. Copy using shutil.copytree"""

  # Remove the update ready flag and any old updates
  cloudlog.info("creating finalized version of the overlay")
  set_consistent_flag(False)

  # Copy the merged overlay view and set the update ready flag
  if os.path.exists(FINALIZED):
    shutil.rmtree(FINALIZED)
  shutil.copytree(OVERLAY_MERGED, FINALIZED, symlinks=True)

  run(["git", "reset", "--hard"], FINALIZED)
  run(["git", "submodule", "foreach", "--recursive", "git", "reset", "--hard"], FINALIZED)

  set_consistent_flag(True)
  cloudlog.info("done finalizing overlay")


def handle_agnos_update() -> None:
  from openpilot.common.hardware.comma.agnos import flash_agnos_update, get_target_slot_number

  cur_version = HARDWARE.get_os_version()
  updated_version = run(["bash", "-c", r"unset AGNOS_VERSION && source launch_env.sh && \
                          echo -n $AGNOS_VERSION"], OVERLAY_MERGED).strip()

  cloudlog.info(f"AGNOS version check: {cur_version} vs {updated_version}")
  if cur_version == updated_version:
    return

  # prevent an openpilot getting swapped in with a mismatched or partially downloaded agnos
  set_consistent_flag(False)

  cloudlog.info(f"Beginning background installation for AGNOS {updated_version}")

  manifest_path = os.path.join(OVERLAY_MERGED, "openpilot/system/hardware/comma/agnos.json")
  if not os.path.isfile(manifest_path):  # releases before the openpilot/ move
    manifest_path = os.path.join(OVERLAY_MERGED, "system/hardware/tici/agnos.json")
  target_slot_number = get_target_slot_number()
  flash_agnos_update(manifest_path, target_slot_number, cloudlog)


class Updater:
  def __init__(self):
    self.params = Params()
    self.branches = defaultdict(str)
    # Which remote `self.branches` was read from. Without this, switching to a
    # dead/typo'd remote in the Software panel kept advertising the update of
    # the previous remote (the check fails before refreshing the list), and the
    # Download button then failed immediately.
    self._branches_remote: str | None = None
    self._has_internet: bool = False
    # PC only: set once the git update has been pulled *and* built, so the UI
    # can ask for a restart without offering a second download.
    self._pc_restart_required: bool = False

  @property
  def has_internet(self) -> bool:
    return self._has_internet

  @property
  def target_remote(self) -> str:
    # The Software panel lets the user pick any of the configured git remotes,
    # so updates are not hard-wired to `origin` any more.
    remote: str | None = self.params.get("UpdaterTargetRemote")
    return remote or "origin"

  @property
  def target_branch(self) -> str:
    b: str | None = self.params.get("UpdaterTargetBranch")
    if b is None:
      b = self.get_branch(BASEDIR)
    b = SP_BRANCH_MIGRATIONS.get((HARDWARE.get_device_type(), b), b)
    return b

  def is_ancestor(self, parent: str, child: str, cwd: str) -> bool:
    try:
      run(["git", "merge-base", "--is-ancestor", parent, child], cwd)
      return True
    except subprocess.CalledProcessError:
      return False

  @property
  def update_ready(self) -> bool:
    if PC:
      # Only after the pull *and* the build succeeded; a bare fetch must not
      # advertise an install that cannot work yet.
      return self._pc_restart_required
    consistent_file = Path(os.path.join(FINALIZED, ".overlay_consistent"))
    if consistent_file.is_file():
      hash_mismatch = self.get_commit_hash(BASEDIR) != self.branches[self.target_branch]
      branch_mismatch = self.get_branch(BASEDIR) != self.target_branch
      on_target_branch = self.get_branch(FINALIZED) == self.target_branch
      return ((hash_mismatch or branch_mismatch) and on_target_branch)
    return False

  @property
  def update_available(self) -> bool:
    if self._branches_remote != self.target_remote:
      # The branch list belongs to another remote, or no check has succeeded
      # since the remote was switched. Never advertise an update we cannot
      # actually fetch.
      return False
    if PC:
      if len(self.branches) == 0:
        return False
      cur_hash = self.get_commit_hash(BASEDIR)
      remote_hash = self.branches.get(self.target_branch)
      if not remote_hash:
        return False
      if cur_hash == remote_hash:
        return False
      # If current HEAD already contains the remote commit, we're up-to-date or ahead
      if self.is_ancestor(remote_hash, cur_hash, BASEDIR):
        return False
      branch_mismatch = self.get_branch(BASEDIR) != self.target_branch
      return branch_mismatch or True
    if os.path.isdir(OVERLAY_MERGED) and len(self.branches) > 0:
      hash_mismatch = self.get_commit_hash(OVERLAY_MERGED) != self.branches[self.target_branch]
      branch_mismatch = self.get_branch(OVERLAY_MERGED) != self.target_branch
      return hash_mismatch or branch_mismatch
    return False

  def get_branch(self, path: str) -> str:
    return run(["git", "rev-parse", "--abbrev-ref", "HEAD"], path).rstrip()

  def get_commit_hash(self, path: str = OVERLAY_MERGED) -> str:
    return run(["git", "rev-parse", "HEAD"], path).rstrip()

  def set_params(self, update_success: bool, failed_count: int, exception: str | None) -> None:
    self.params.put("UpdateFailedCount", failed_count, block=True)
    self.params.put("UpdaterTargetBranch", self.target_branch, block=True)

    self.params.put_bool("UpdaterFetchAvailable", self.update_available, block=True)
    if len(self.branches):
      self.params.put("UpdaterAvailableBranches", ','.join(self.branches.keys()), block=True)

    last_uptime_onroad = self.params.get("UptimeOnroad", return_default=True)
    last_route_count = self.params.get("RouteCount", return_default=True)
    if update_success:
      write_time_to_param(self.params, "LastUpdateTime")
      self.params.put("LastUpdateUptimeOnroad", last_uptime_onroad, block=True)
      self.params.put("LastUpdateRouteCount", last_route_count, block=True)
    else:
      last_uptime_onroad = self.params.get("LastUpdateUptimeOnroad", return_default=True)
      last_route_count = self.params.get("LastUpdateRouteCount", return_default=True)

    if exception is None:
      self.params.remove("LastUpdateException")
    else:
      self.params.put("LastUpdateException", exception, block=True)

    # Write out current and new version info
    def get_description(basedir: str) -> str:
      if not os.path.exists(basedir):
        return ""

      version = ""
      branch = ""
      commit = ""
      commit_date = ""
      try:
        branch = self.get_branch(basedir)
        commit = self.get_commit_hash(basedir)[:7]
        with open(os.path.join(basedir, "openpilot", "sunnypilot", "common", "version.h")) as f:
          version = f.read().split('"')[1]

        commit_unix_ts = run(["git", "show", "-s", "--format=%ct", "HEAD"], basedir).rstrip()
        dt = datetime.datetime.fromtimestamp(int(commit_unix_ts))
        commit_date = dt.strftime("%b %d")
      except Exception:
        cloudlog.exception("updater.get_description")
      return f"{version} / {branch} / {commit} / {commit_date}"
    self.params.put("UpdaterCurrentDescription", get_description(BASEDIR), block=True)
    self.params.put("UpdaterCurrentReleaseNotes", parse_release_notes(BASEDIR), block=True)
    new_dir = BASEDIR if PC else FINALIZED
    self.params.put("UpdaterNewDescription", get_description(new_dir), block=True)
    self.params.put("UpdaterNewReleaseNotes", parse_release_notes(new_dir), block=True)
    self.params.put_bool("UpdateAvailable", self.update_ready, block=True)

    # A finished PC build must keep prompting for a restart: the main loop
    # resets UpdaterState to idle after every attempt.
    if PC and self._pc_restart_required:
      self.params.put("UpdaterState", "restart required", block=True)

    # Handle user prompt
    for alert in ("Offroad_UpdateFailed", "Offroad_ConnectivityNeeded", "Offroad_ConnectivityNeededPrompt"):
      set_offroad_alert(alert, False)

    dt_uptime_onroad = (self.params.get("UptimeOnroad", return_default=True) - last_uptime_onroad) / (60*60)
    dt_route_count = (self.params.get("RouteCount", return_default=True) - last_route_count)
    build_metadata = get_build_metadata()
    if failed_count > 15 and exception is not None and self.has_internet:
      if build_metadata.tested_channel:
        extra_text = "Ensure the software is correctly installed. Uninstall and re-install if this error persists."
      else:
        extra_text = exception
      set_offroad_alert("Offroad_UpdateFailed", True, extra_text=extra_text)
    elif failed_count > 0:
      if dt_uptime_onroad > HOURS_NO_CONNECTIVITY_MAX and dt_route_count > ROUTES_NO_CONNECTIVITY_MAX:
        set_offroad_alert("Offroad_ConnectivityNeeded", True)
      elif dt_uptime_onroad > HOURS_NO_CONNECTIVITY_PROMPT and dt_route_count > ROUTES_NO_CONNECTIVITY_PROMPT:
        remaining = max(round(HOURS_NO_CONNECTIVITY_MAX - dt_uptime_onroad), 1)
        set_offroad_alert("Offroad_ConnectivityNeededPrompt", True, extra_text=f"{remaining} hour{'' if remaining == 1 else 's'}")

  def check_for_update(self) -> None:
    cloudlog.info("checking for updates")

    git_dir = BASEDIR if PC else OVERLAY_MERGED

    excluded_branches = ('release2', 'release2-staging')
    remote = self.target_remote

    # Drop the previous remote's branch list up front: if the newly selected
    # remote cannot be reached, the UI must not keep showing its old update.
    self.branches.clear()
    self._branches_remote = None

    try:
      run(["git", "ls-remote", remote, "HEAD"], git_dir)
      self._has_internet = True
    except subprocess.CalledProcessError:
      self._has_internet = False

    if not self._has_internet:
      cloudlog.warning(f"cannot reach remote {remote!r}")
      if PC:
        # Surface the real reason in the Software panel instead of silently
        # keeping the previous "update available" state.
        raise RuntimeError(f"cannot reach update remote {remote!r}")
      return

    setup_git_options(git_dir)
    output = run(["git", "ls-remote", "--heads", remote], git_dir)

    self.branches.clear()
    for line in output.split('\n'):
      ls_remotes_re = r'(?P<commit_sha>\b[0-9a-f]{5,40}\b)(\s+)(refs\/heads\/)(?P<branch_name>.*$)'
      x = re.fullmatch(ls_remotes_re, line.strip())
      if x is not None and x.group('branch_name') not in excluded_branches:
        self.branches[x.group('branch_name')] = x.group('commit_sha')
    self._branches_remote = remote

    cur_branch = self.get_branch(git_dir)
    cur_commit = self.get_commit_hash(git_dir)
    new_branch = self.target_branch
    new_commit = self.branches.get(new_branch)
    if new_commit is None:
      cloudlog.warning(f"target branch {new_branch!r} not found on {remote}")
      return
    if (cur_branch, cur_commit) != (new_branch, new_commit):
      cloudlog.info(f"update available, {cur_branch} ({str(cur_commit)[:7]}) -> {new_branch} ({str(new_commit)[:7]})")
    else:
      cloudlog.info(f"up to date on {cur_branch} ({str(cur_commit)[:7]})")

  def _run_pc_update_phase(self, phase: str, branch: str, remote: str) -> None:
    """Run one phase of tools/pc_update.sh, streaming its output to the log."""
    cmd = ["bash", PC_UPDATE_SCRIPT, "--phase", phase, "--branch", branch, "--remote", remote]
    if not os.path.isfile(PC_UPDATE_SCRIPT):
      raise RuntimeError(f"PC updater script missing: {PC_UPDATE_SCRIPT}")

    cloudlog.info("running %s", " ".join(cmd))
    tail: list[str] = []
    proc = subprocess.Popen(cmd, cwd=BASEDIR, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    assert proc.stdout is not None
    with proc.stdout:
      for raw in proc.stdout:
        line = raw.rstrip()
        if not line:
          continue
        tail = (tail + [line])[-40:]
        cloudlog.info("pc_update: %s", line)
    rc = proc.wait()
    if rc != 0:
      raise RuntimeError(f"pc_update {phase} failed (exit {rc}):\n" + "\n".join(tail))

  def fetch_update(self) -> None:
    cloudlog.info("attempting git fetch")

    if PC:
      # PC dev checkout: the updater only writes here after the user clicked
      # "Download" (the caller enforces that). Unlike the overlay path, there is
      # no staging copy, so the working tree itself is updated in place by
      # tools/pc_update.sh, which stashes/restores local tracked changes like a
      # manual `git pull` and never deletes untracked files.
      branch = self.target_branch
      remote = self.target_remote

      self.params.put("UpdaterState", "downloading...", block=True)
      self.params.put_bool("UpdateAvailable", False, block=True)
      self.params.put_bool("UpdaterFetchAvailable", False, block=True)

      self._run_pc_update_phase("pull", branch, remote)

      self.params.put("UpdaterState", "building...", block=True)
      self._run_pc_update_phase("build", branch, remote)

      self._pc_restart_required = True
      write_time_to_param(self.params, "UpdaterLastFetchTime")
      self.params.put("UpdaterState", "restart required", block=True)
      cloudlog.info("PC update finished; restart required to run the new build")
      return

    cloudlog.info("attempting git fetch inside staging overlay")

    self.params.put("UpdaterState", "downloading...", block=True)

    # TODO: cleanly interrupt this and invalidate old update
    set_consistent_flag(False)
    self.params.put_bool("UpdateAvailable", False, block=True)

    setup_git_options(OVERLAY_MERGED)

    run(["git", "config", "--replace-all", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"], OVERLAY_MERGED)

    branch = self.target_branch
    git_fetch_output = run(["git", "fetch", "origin", branch], OVERLAY_MERGED)
    cloudlog.info("git fetch success: %s", git_fetch_output)

    cloudlog.info("git reset in progress")
    # Check out without running the installed LFS client, the new checkout installs its own below
    nolfs = ["-c", "filter.lfs.process=", "-c", "filter.lfs.required=false", "-c", "core.hooksPath=/dev/null"]
    cmds = [
      ["git", *nolfs, "checkout", "--force", "--no-recurse-submodules", "-B", branch, "FETCH_HEAD"],
      ["git", "branch", "--set-upstream-to", f"origin/{branch}"],
      ["git", *nolfs, "reset", "--hard"],
      ["git", "clean", "-xdff"],
      ["git", "submodule", "sync"],
      ["git", "submodule", "update", "--init", "--recursive"],
      ["git", "submodule", "foreach", "--recursive", "git", "reset", "--hard"],
    ]
    r = [run(cmd, OVERLAY_MERGED) for cmd in cmds]
    cloudlog.info("git reset success: %s", '\n'.join(r))

    # Only checkouts with LFS files need a client, so release updates don't depend on git-lfs
    if run(["git", "ls-files", ":(attr:filter=lfs)"], OVERLAY_MERGED):
      lfs = os.path.join(OVERLAY_MERGED, "tools/lfs.sh")
      run([lfs, "pull"] if os.path.isfile(lfs) else ["git", "lfs", "pull"], OVERLAY_MERGED)

    # TODO: show agnos download progress
    if AGNOS:
      handle_agnos_update()

    # Create the finalized, ready-to-swap update
    self.params.put("UpdaterState", "finalizing update...", block=True)
    finalize_update()
    cloudlog.info("finalize success!")


def main() -> None:
  params = Params()

  # Devices keep the original behavior: DisableUpdates means the updater does
  # not run at all.
  if not PC and params.get_bool("DisableUpdates"):
    cloudlog.warning("updates are disabled by the DisableUpdates param")
    sys.exit(0)

  # PC: default auto-updates off to protect the development checkout. A manual
  # "Download" click is still allowed (see _main_impl).
  if PC and not params.get("DisableUpdates"):
    params.put_bool("DisableUpdates", True)

  if PC:
    _main_impl(params)
  else:
    with open(LOCK_FILE, 'w') as ov_lock_fd:
      try:
        fcntl.flock(ov_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except OSError as e:
        raise RuntimeError("couldn't get overlay lock; is another instance running?") from e
      _main_impl(params)


def _main_impl(params: Params) -> None:
  # Set low io priority
  try:
    os.nice(10)
  except OSError:
    pass

  # Check if we just performed an update
  if not PC and Path(os.path.join(STAGING_ROOT, "old_openpilot")).is_dir():
    cloudlog.event("update installed")

  if not params.get("InstallDate"):
    t = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    params.put("InstallDate", t, block=True)

  updater = Updater()
  update_failed_count = 0 # TODO: Load from param?
  wait_helper = WaitTimeHelper()

  # invalidate old finalized update
  if not PC:
    set_consistent_flag(False)
  else:
    # On PC, clear stale update flags on startup
    params.put_bool("UpdateAvailable", False)
    params.put_bool("UpdaterFetchAvailable", False)

  # set initial state
  params.put("UpdaterState", "idle", block=True)

  # Run the update loop
  first_run = True
  while True:
    wait_helper.ready_event.clear()

    # Attempt an update
    exception = None
    try:
      # TODO: reuse overlay from previous updated instance if it looks clean
      init_overlay()

      # ensure we have some params written soon after startup
      updater.set_params(False, update_failed_count, exception)

      if not system_time_valid() or first_run:
        first_run = False
        wait_helper.sleep(60)
        continue

      update_failed_count += 1

      # skip everything if auto-updates are disabled. On devices
      # DisableUpdates takes absolute precedence: even a SIGHUP user-request
      # must not run any update operation against the overlay. On PC the
      # read-only ls-remote still runs so the branch picker stays populated,
      # and an explicit Download click is allowed (see below): only the
      # automatic path is disabled.
      updates_disabled = params.get_bool("DisableUpdates")
      if updates_disabled and not PC:
        cloudlog.info("skipping update, updates disabled by user")
        update_failed_count = 0
        wait_helper.user_request = UserRequest.NONE
        wait_helper.sleep(5*60)
        continue

      # check for update
      params.put("UpdaterState", "checking...", block=True)
      updater.check_for_update()

      # download update
      last_fetch = read_time_from_param(params, "UpdaterLastFetchTime")
      timed_out = last_fetch is None or (datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - last_fetch > datetime.timedelta(days=3))
      user_requested_fetch = wait_helper.user_request == UserRequest.FETCH
      if PC:
        # Protect the dev checkout: never pull/build unless the user
        # explicitly clicked Download. Checking for updates stays read-only.
        if not user_requested_fetch:
          cloudlog.info("PC: skipping fetch (no explicit download request)")
        else:
          updater.fetch_update()
          write_time_to_param(params, "UpdaterLastFetchTime")
      elif updates_disabled:
        cloudlog.info("skipping fetch, updates disabled by user")
      elif params.get_bool("NetworkMetered") and not timed_out and not user_requested_fetch:
        cloudlog.info("skipping fetch, connection metered")
      elif wait_helper.user_request == UserRequest.CHECK:
        cloudlog.info("skipping fetch, only checking")
      else:
        updater.fetch_update()
        write_time_to_param(params, "UpdaterLastFetchTime")
      update_failed_count = 0
    except subprocess.CalledProcessError as e:
      cloudlog.event(
        "update process failed",
        cmd=e.cmd,
        output=e.output,
        returncode=e.returncode
      )
      exception = f"command failed: {e.cmd}\n{e.output}"
      OVERLAY_INIT.unlink(missing_ok=True)
    except Exception as e:
      cloudlog.exception("uncaught updated exception, shouldn't happen")
      exception = str(e)
      OVERLAY_INIT.unlink(missing_ok=True)

    try:
      params.put("UpdaterState", "idle", block=True)
      update_successful = (update_failed_count == 0)
      updater.set_params(update_successful, update_failed_count, exception)
    except Exception:
      cloudlog.exception("uncaught updated exception while setting params, shouldn't happen")

    # infrequent attempts if we successfully updated recently
    wait_helper.user_request = UserRequest.NONE
    wait_helper.sleep(5*60 if update_failed_count > 0 else 1.5*60*60)


if __name__ == "__main__":
  main()
