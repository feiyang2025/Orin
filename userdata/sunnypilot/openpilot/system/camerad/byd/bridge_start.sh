#!/bin/sh
export LD_LIBRARY_PATH=/dimw/lib
# 桥启动前置：确保 tmpfs 与 DDS 泵触发器在跑，然后 exec 桥本体
# 2026-12-08 MemPool 12 fix:
#   - opsubtest uses Depth=1 profile (opsubtest_lightdds_profile.xml) & stdout->/dev/null (no eMMC flush stalls)
#   - yuvsave tmpfs capped at 4M (fstream hits ENOSPC->failbit on frame 1 and becomes a no-op, saving 60 MiB RAM)
mkdir -p /userdata/cambridge/yuvsave
if ! mountpoint -q /userdata/cambridge/yuvsave; then
  mount -t tmpfs -o size=4M tmpfs /userdata/cambridge/yuvsave
fi
if ! pgrep -f "opsubtest -y" > /dev/null; then
  rm -f /userdata/cambridge/yuvsave/*.yuv 2>/dev/null || true
  mount -o remount,size=4M /userdata/cambridge/yuvsave 2>/dev/null || true
  cd /userdata/cambridge/yuvsave
  LIGHTDDS_PROFILE=/userdata/cambridge/opsubtest_lightdds_profile.xml \
    nohup /userdata/cambridge/opsubtest -y -s > /dev/null 2>&1 &
fi
sleep 2
exec /userdata/cambridge/opbridge >> /userdata/cambridge/opbridge.log 2>&1
