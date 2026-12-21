import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[4] / "tools" / "pc_update.sh"


def git(cwd, *args, check=True):
  return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def run_update(cwd, *args, expect=0):
  env = dict(os.environ, PC_UPDATE_ROOT=str(cwd))
  proc = subprocess.run(["bash", str(SCRIPT), *args], cwd=cwd, env=env,
                        capture_output=True, text=True)
  assert proc.returncode == expect, proc.stdout + proc.stderr
  return proc


def make_repo(tmp_path):
  origin = tmp_path / "origin.git"
  git(tmp_path, "init", "--bare", "-b", "main", str(origin))

  work = tmp_path / "work"
  git(tmp_path, "clone", str(origin), str(work))
  git(work, "config", "user.email", "test@example.com")
  git(work, "config", "user.name", "test")
  (work / "f.txt").write_text("one")
  git(work, "add", "f.txt")
  git(work, "commit", "-m", "one")
  git(work, "push", "-u", "origin", "main")
  return origin, work


def push_commit(tmp_path, origin, text, branch="main"):
  other = tmp_path / ("other-" + text)
  git(tmp_path, "clone", str(origin), str(other))
  git(other, "config", "user.email", "test@example.com")
  git(other, "config", "user.name", "test")
  (other / "f.txt").write_text(text)
  git(other, "commit", "-am", text)
  git(other, "push", "origin", f"HEAD:{branch}")
  return git(other, "rev-parse", "HEAD").stdout.strip()


def test_pull_fast_forwards_and_tracks_the_configured_remote(tmp_path):
  origin, work = make_repo(tmp_path)
  new_head = push_commit(tmp_path, origin, "two")

  assert (work / "f.txt").read_text() == "one"
  run_update(work, "--phase", "pull", "--branch", "main", "--remote", "origin")

  assert (work / "f.txt").read_text() == "two"
  assert git(work, "rev-parse", "HEAD").stdout.strip() == new_head


def test_pull_switches_to_the_selected_branch(tmp_path):
  origin, work = make_repo(tmp_path)
  git(work, "checkout", "-b", "dev")
  git(work, "push", "-u", "origin", "dev")
  git(work, "checkout", "main")
  dev_head = push_commit(tmp_path, origin, "dev", branch="dev")

  run_update(work, "--phase", "pull", "--branch", "dev", "--remote", "origin")

  assert git(work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "dev"
  assert git(work, "rev-parse", "HEAD").stdout.strip() == dev_head


def test_pull_keeps_local_modifications_when_they_do_not_conflict(tmp_path):
  origin, work = make_repo(tmp_path)

  # Upstream adds a different file; the local edit is on f.txt only.
  other = tmp_path / "other-add"
  git(tmp_path, "clone", str(origin), str(other))
  git(other, "config", "user.email", "test@example.com")
  git(other, "config", "user.name", "test")
  (other / "g.txt").write_text("from remote")
  git(other, "add", "g.txt")
  git(other, "commit", "-m", "add g.txt")
  git(other, "push", "origin", "main")

  (work / "f.txt").write_text("local edit")

  proc = run_update(work, "--phase", "pull", "--branch", "main", "--remote", "origin")

  assert "stashing them" in proc.stdout
  assert "restored local changes" in proc.stdout
  assert (work / "f.txt").read_text() == "local edit"
  assert (work / "g.txt").read_text() == "from remote"
  assert git(work, "status", "--porcelain", "--untracked-files=no").stdout.strip() == "M f.txt"
  assert git(work, "stash", "list").stdout.strip() == ""


def test_pull_updates_cleanly_when_local_edits_conflict(tmp_path):
  origin, work = make_repo(tmp_path)
  push_commit(tmp_path, origin, "remote edit")
  (work / "f.txt").write_text("local edit")

  proc = run_update(work, "--phase", "pull", "--branch", "main", "--remote", "origin")

  # The update itself wins, and the local edit stays recoverable in the stash
  # instead of leaving conflict markers in the tree.
  assert (work / "f.txt").read_text() == "remote edit"
  assert "kept in the stash" in proc.stdout
  assert git(work, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
  assert "pc-update-autostash" in git(work, "stash", "list").stdout


def test_pull_recovers_a_diverged_branch_by_merging(tmp_path):
  origin, work = make_repo(tmp_path)
  (work / "local.txt").write_text("local commit")
  git(work, "add", "local.txt")
  git(work, "commit", "-m", "local commit")
  local_head = git(work, "rev-parse", "HEAD").stdout.strip()
  remote_head = push_commit(tmp_path, origin, "remote commit")

  proc = run_update(work, "--phase", "pull", "--branch", "main", "--remote", "origin")

  assert "cannot fast-forward; merging" in proc.stdout
  # Same as `git pull`: both sides are kept, no commit is thrown away.
  git(work, "merge-base", "--is-ancestor", local_head, "HEAD")
  git(work, "merge-base", "--is-ancestor", remote_head, "HEAD")
  assert (work / "f.txt").read_text() == "remote commit"
  assert (work / "local.txt").read_text() == "local commit"
  assert git(work, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""


def test_pull_refuses_to_overwrite_untracked_files(tmp_path):
  origin, work = make_repo(tmp_path)
  other = tmp_path / "other"
  git(tmp_path, "clone", str(origin), str(other))
  git(other, "config", "user.email", "test@example.com")
  git(other, "config", "user.name", "test")
  (other / "new.txt").write_text("from remote")
  git(other, "add", "new.txt")
  git(other, "commit", "-m", "add new.txt")
  git(other, "push", "origin", "main")

  (work / "new.txt").write_text("my local untracked file")
  old_head = git(work, "rev-parse", "HEAD").stdout.strip()

  proc = run_update(work, "--phase", "pull", "--branch", "main", "--remote", "origin", expect=1)

  assert "merge with origin/main failed" in proc.stderr + proc.stdout
  assert (work / "new.txt").read_text() == "my local untracked file"
  assert git(work, "rev-parse", "HEAD").stdout.strip() == old_head
  assert git(work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def add_fake_op_sh(work):
  """Stand-in for tools/op.sh that records how the build phase called it."""
  tools = work / "tools"
  tools.mkdir(exist_ok=True)
  op = tools / "op.sh"
  op.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/op_args.txt"\n')
  op.chmod(0o755)
  return tools / "op_args.txt"


def test_build_uses_tools_op_sh(tmp_path):
  _origin, work = make_repo(tmp_path)
  args_file = add_fake_op_sh(work)

  proc = run_update(work, "--phase", "build")

  assert "building via tools/op.sh build" in proc.stdout
  args = args_file.read_text().split()
  assert args[0] == "build"
  assert any(a.startswith("-j") for a in args)


def test_all_pulls_and_builds_in_one_invocation(tmp_path):
  origin, work = make_repo(tmp_path)
  args_file = add_fake_op_sh(work)
  new_head = push_commit(tmp_path, origin, "two")

  proc = run_update(work, "--phase", "all", "--branch", "main", "--remote", "origin")

  # One click == pull + submodules/LFS + build, without a second invocation.
  assert (work / "f.txt").read_text() == "two"
  assert git(work, "rev-parse", "HEAD").stdout.strip() == new_head
  assert "updating submodules" in proc.stdout
  assert "pulling git-lfs objects" in proc.stdout or "no git-lfs objects" in proc.stdout
  assert args_file.read_text().split()[0] == "build"


def test_unknown_remote_is_rejected_before_fetching(tmp_path):
  _origin, work = make_repo(tmp_path)

  proc = run_update(work, "--phase", "pull", "--branch", "main", "--remote", "nope", expect=1)

  assert "unknown git remote" in proc.stderr + proc.stdout
