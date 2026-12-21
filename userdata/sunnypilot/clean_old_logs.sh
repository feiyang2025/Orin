#!/bin/bash
# 按保留天数清理 openpilot 日志(路线目录: rlog/qlog/录像, 以及崩溃日志和缓存)。
#
# openpilot 自带的 deleter 只在磁盘剩余空间不够时才删日志,PC 上长期开着、
# 或者同时跑起几个 manager 时,日志会一路堆到几十 GB,所以这里按时间兜底。
#
# 用法:
#   ./clean_old_logs.sh                 # 删掉 15 天前的日志
#   ./clean_old_logs.sh 7               # 删掉 7 天前的日志
#   ./clean_old_logs.sh --dry-run       # 只统计会删掉什么, 不真删
#   ./clean_old_logs.sh --verbose       # 逐个列出要删的条目
#   ./clean_old_logs.sh --install-cron  # 装成每天 04:10 的定时任务
#
# 环境变量:
#   LOG_RETENTION_DAYS  保留天数, 默认 15
#   LOG_DIRS            要清理的目录列表, 默认覆盖仓库内 .comma 和 ~/.comma 下的日志
set -u

SCRIPT="$(readlink -f "$0")"
REPO_DIR="$(dirname "$SCRIPT")"

RETENTION_DAYS="${LOG_RETENTION_DAYS:-15}"
DRY_RUN=0
VERBOSE=0
INSTALL_CRON=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run|-n) DRY_RUN=1 ;;
    --verbose|-v) VERBOSE=1 ;;
    --install-cron) INSTALL_CRON=1 ;;
    --help|-h) sed -n '2,15p' "$SCRIPT"; exit 0 ;;
    ''|*[!0-9]*) echo "未知参数: $1" >&2; exit 2 ;;
    *) RETENTION_DAYS="$1" ;;
  esac
  shift
done

human() {
  numfmt --to=iec --suffix=B "$1" 2>/dev/null || echo "${1}B"
}

if [ "$INSTALL_CRON" = 1 ]; then
  mkdir -p "$HOME/.comma/log"
  CRON_LINE="10 4 * * * $SCRIPT >> $HOME/.comma/log/clean_old_logs.log 2>&1"
  { crontab -l 2>/dev/null | grep -v -F "clean_old_logs.sh"; echo "$CRON_LINE"; } | crontab -
  echo "已安装定时清理 (每天 04:10):"
  crontab -l | grep -F "clean_old_logs.sh"
  exit 0
fi

# 仓库内的 .comma 是 replay_lexus.sh 用 LOG_ROOT 指过去的日志目录,
# ~/.comma 是 PC 上 openpilot 默认写入的地方。
DEFAULT_LOG_DIRS="$REPO_DIR/.comma $HOME/.comma/media/0/realdata $HOME/.comma/log $HOME/.comma/cache $HOME/.comma/stats $HOME/.comma/community"
LOG_DIRS="${LOG_DIRS:-$DEFAULT_LOG_DIRS}"

# 目录或文件只要还在写, mtime 就一直更新, 所以按 mtime 判断就够了, 正在录的路线不会被误删。
FIND_AGE="+$((RETENTION_DAYS - 1))"

# deleter 用 user.preserve 标记用户收藏的路段, 这里同样跳过。
has_preserve() {
  command -v getfattr >/dev/null 2>&1 || return 1
  [ "$(getfattr -n user.preserve --only-values "$1" 2>/dev/null)" = "1" ]
}

total_freed=0
total_removed=0
for root in $LOG_DIRS; do
  [ -d "$root" ] || continue
  root_freed=0
  root_count=0
  root_skipped=0
  while IFS= read -r -d '' entry; do
    size="$(du -sb "$entry" 2>/dev/null | cut -f1)"
    size="${size:-0}"
    if [ -d "$entry" ] && has_preserve "$entry"; then
      root_skipped=$((root_skipped + 1))
      [ "$VERBOSE" = 1 ] && echo "保留(标记 preserve): $entry"
      continue
    fi
    [ "$VERBOSE" = 1 ] && echo "$([ "$DRY_RUN" = 1 ] && echo 将删除 || echo 已删除): $entry ($(human "$size"))"
    if [ "$DRY_RUN" = 1 ]; then
      root_count=$((root_count + 1))
    elif ! rm -rf -- "$entry"; then
      echo "删除失败: $entry" >&2
      continue
    else
      root_count=$((root_count + 1))
    fi
    root_freed=$((root_freed + size))
  done < <(find "$root" -mindepth 1 -maxdepth 1 -mtime "$FIND_AGE" -print0 2>/dev/null)

  total_freed=$((total_freed + root_freed))
  total_removed=$((total_removed + root_count))
  if [ "$root_count" != 0 ] || [ "$root_skipped" != 0 ]; then
    action=$([ "$DRY_RUN" = 1 ] && echo "待删除" || echo "已删除")
    echo "$root: $action $root_count 项, $(human "$root_freed")$([ "$root_skipped" != 0 ] && echo ", 跳过 preserve $root_skipped 项")"
  fi
done

if [ "$DRY_RUN" = 1 ]; then
  echo "$(date '+%F %T') 保留 ${RETENTION_DAYS} 天内的日志: 待删除 ${total_removed} 项, 预计释放 $(human "$total_freed") (dry-run, 没有真正删除)"
else
  echo "$(date '+%F %T') 保留 ${RETENTION_DAYS} 天内的日志: 已删除 ${total_removed} 项, 释放 $(human "$total_freed")"
fi
