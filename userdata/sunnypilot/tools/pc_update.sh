#!/usr/bin/env bash
# PC git updater: pull a configured branch from a configured git remote, then
# refresh git-lfs objects, submodules and Python dependencies, and rebuild.
#
# Run by openpilot.system.updated (only after the user clicks "Download" in the
# Software panel). One click runs both phases in order:
#
#   --phase pull  : git pull of the selected branch/remote, git-lfs objects,
#                   submodules (recursive, with their own LFS) and Python deps
#   --phase build : tools/op.sh build (scons -u)
#   --phase all   : both, in one invocation
#
# It can also be run by hand for debugging:
#
#   tools/pc_update.sh --phase pull  --branch pc-port --remote origin
#   tools/pc_update.sh --phase build
#   tools/pc_update.sh --phase all   --branch pc-port --remote origin
#
# Safety rules:
#   * never runs `git clean` and never deletes untracked files
#   * local tracked changes are stashed before the update and restored after it
#     (if re-applying them conflicts, they stay recoverable in `git stash list`)
#   * fast-forwards when possible, otherwise merges like `git pull` so local
#     commits are preserved (untracked files are never clobbered)
set -euo pipefail

ROOT="${PC_UPDATE_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT"

PHASE="all"
BRANCH=""
REMOTE="origin"
JOBS="${PC_UPDATE_JOBS:-$(nproc 2>/dev/null || echo 4)}"

usage() {
  sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --phase) PHASE="${2:?--phase needs a value}"; shift 2 ;;
    --branch) BRANCH="${2:?--branch needs a value}"; shift 2 ;;
    --remote) REMOTE="${2:?--remote needs a value}"; shift 2 ;;
    --jobs) JOBS="${2:?--jobs needs a value}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[pc_update] ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done

log() { echo "[pc_update] $*"; }
die() { echo "[pc_update] ERROR: $*" >&2; exit 1; }

[[ -d .git ]] || die "not a git checkout: $ROOT"
git rev-parse --git-dir >/dev/null 2>&1 || die "not a git checkout: $ROOT"

if [[ -z "$BRANCH" ]]; then
  BRANCH="$(git rev-parse --abbrev-ref HEAD)"
fi
[[ "$BRANCH" != "HEAD" ]] || die "detached HEAD; pass --branch"

git remote get-url "$REMOTE" >/dev/null 2>&1 || die "unknown git remote: $REMOTE"

STASH_REF=""

# A manual `git pull` happily runs with local edits in the tree, while refusing
# here made the in-app Download button fail instantly on machines that carry a
# few uncommitted tweaks. Stash the superproject's tracked changes, update, then
# put them back: this matches what the user expects from the button and the
# changes are always recoverable from `git stash list` if re-applying conflicts.
prepare_worktree() {
  local dirty
  dirty="$(git status --porcelain --untracked-files=no --ignore-submodules=all)"
  if [[ -n "$dirty" ]]; then
    echo "$dirty" >&2
    local msg="pc-update-autostash-$(date +%Y%m%d-%H%M%S)-$$"
    log "local tracked changes found; stashing them as $msg"
    git stash push -m "$msg" >/dev/null
    if git rev-parse --verify -q refs/stash >/dev/null; then
      STASH_REF="stash@{0}"
    fi
  fi
}

restore_worktree() {
  [[ -n "$STASH_REF" ]] || return 0
  local ref="$STASH_REF"
  STASH_REF=""
  if ! git rev-parse --verify -q "$ref" >/dev/null; then
    return 0
  fi
  if git stash apply "$ref" >/dev/null 2>&1; then
    git stash drop "$ref" >/dev/null 2>&1 || true
    log "restored local changes from $ref"
  else
    # A conflict would leave markers in the freshly updated tree. Reset the
    # tracked files back to the clean update state; the user's changes are
    # still safe in the stash.
    git reset --hard HEAD >/dev/null 2>&1 || true
    log "WARNING: could not re-apply local changes automatically; the update is clean and"
    log "         the changes are kept in the stash ($ref). Restore with: git stash pop $ref"
  fi
}

has_lfs_files() {
  command -v git-lfs >/dev/null 2>&1 || return 1
  [[ -n "$(git lfs ls-files 2>/dev/null)" ]]
}

do_pull() {
  log "pull: git pull -> git lfs pull -> submodule update (recursive) -> python deps"
  prepare_worktree
  trap restore_worktree EXIT

  local old_head
  old_head="$(git rev-parse HEAD)"

  log "fetching $REMOTE/$BRANCH"
  if ! git fetch --prune "$REMOTE" "$BRANCH"; then
    die "git fetch $REMOTE $BRANCH failed; verify the remote URL/credentials and that branch '$BRANCH' exists on '$REMOTE'"
  fi

  if [[ "$(git rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]]; then
    log "switching to branch $BRANCH"
    if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
      git checkout "$BRANCH"
    else
      git checkout -B "$BRANCH" FETCH_HEAD
      git branch --set-upstream-to="$REMOTE/$BRANCH" "$BRANCH" >/dev/null 2>&1 || true
    fi
  fi

  if ! git merge --ff-only FETCH_HEAD >/dev/null 2>&1; then
    # Local commits (or a rewritten upstream) prevent a fast-forward. A manual
    # `git pull` would merge in this situation, so do the same instead of
    # throwing the branch away and checking out FETCH_HEAD (which can also fail
    # when untracked files collide with the incoming commit).
    log "cannot fast-forward; merging $REMOTE/$BRANCH (local commits are preserved)"
    local merge_output
    if ! merge_output="$(git merge --no-edit FETCH_HEAD 2>&1)"; then
      echo "$merge_output" >&2
      git merge --abort >/dev/null 2>&1 || true
      die "merge with $REMOTE/$BRANCH failed: resolve the conflicts above (or move untracked files listed there); the local changes are restored before exit"
    fi
  fi
  log "HEAD $(git rev-parse --short=10 HEAD)"

  if has_lfs_files; then
    log "pulling git-lfs objects"
    git lfs pull
  else
    log "no git-lfs objects (or git-lfs is not installed); skipping"
  fi

  log "updating submodules"
  git submodule sync --recursive
  git submodule update --init --recursive --jobs "$JOBS"
  if command -v git-lfs >/dev/null 2>&1; then
    git submodule foreach --recursive 'git lfs pull >/dev/null 2>&1 || true'
  fi

  local changed_deps=""
  if [[ -f pyproject.toml ]]; then
    changed_deps="$(git diff --name-only "$old_head" HEAD -- \
      pyproject.toml uv.lock tools/setup_dependencies.sh 2>/dev/null || true)"
  fi
  if [[ -f pyproject.toml ]] && [[ -n "$changed_deps" || ! -x .venv/bin/python ]]; then
    log "Python dependencies changed; syncing"
    if [[ -x .venv/bin/python ]] && command -v uv >/dev/null 2>&1; then
      uv sync --frozen --all-extras
    else
      ./tools/setup_dependencies.sh
    fi
  else
    log "Python dependencies unchanged; skipping"
  fi

  restore_worktree
}

do_build() {
  # Use the same entry point as a manual build (`op build`) so the in-app update
  # produces exactly what the developer would get by hand: venv activation and
  # scons -u. Fall back to a bare scons for old checkouts that predate
  # tools/op.sh.
  if [[ -x tools/op.sh ]]; then
    log "building via tools/op.sh build -j$JOBS"
    tools/op.sh build -j"$JOBS"
  else
    local scons_bin="scons"
    if [[ -x .venv/bin/scons ]]; then
      scons_bin=".venv/bin/scons"
    fi
    command -v "$scons_bin" >/dev/null 2>&1 || die "scons not found and tools/op.sh is missing (activate .venv or install scons)"
    log "tools/op.sh not found; building with $scons_bin -j$JOBS"
    "$scons_bin" -u -j"$JOBS"
  fi
  log "build finished"
}

case "$PHASE" in
  pull) do_pull ;;
  build) do_build ;;
  all) do_pull; do_build ;;
  *) die "unknown phase: $PHASE (expected pull, build or all)" ;;
esac
