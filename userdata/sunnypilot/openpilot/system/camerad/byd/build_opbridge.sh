#!/bin/sh
# Build opbridge against THIS workspace's static libs. The bridge links msgq/cereal objects
# directly, so it MUST be rebuilt whenever those are rebuilt: the segment layout of msgq is
# not versioned across the link, and a stale bridge makes every consumer die in
# msgq_msg_recv's size assertion (learned the hard way on 2026-12-14).
#
# Usage (on the device):  sh build_opbridge.sh [out]
set -u
WP=${OPENPILOT_ROOT:-/userdata/sunnypilot}
TC=${TOOLCHAIN:-/userdata/toolchain}
VENV=${UV_PROJECT_ENVIRONMENT:-/applog/sunnypilot/.venv}
CAPNP=$VENV/lib/python3.12/site-packages/capnproto/install
OUT=${1:-/userdata/cambridge/opbridge_ws}
HERE=$(cd "$(dirname "$0")" && pwd)

export PATH=$TC/usr/bin:$PATH
export LD_LIBRARY_PATH=$TC/usr/lib/aarch64-linux-gnu:$TC/usr/lib

clang++-10 --sysroot=$TC -std=c++17 -O2 -g0 \
  -I/dimw/include/iceoryx/v2.0.1 \
  -I$WP -I$WP/msgq_repo \
  -I$WP/openpilot \
  -I$WP/openpilot/cereal/gen/cpp \
  -I$CAPNP/include \
  "$HERE/opbridge.cc" "$HERE/cloudlog_stub.cpp" \
  $WP/openpilot/cereal/messaging/socketmaster.o \
  -o "$OUT" \
  $WP/msgq_repo/libvisionipc.a \
  $WP/msgq_repo/libmsgq.a \
  $WP/openpilot/cereal/libcereal.a \
  $WP/openpilot/common/libcommon.a \
  -L$CAPNP/lib -lcapnp -lkj \
  -L/dimw/lib -liceoryx_posh -liceoryx_hoofs -liceoryx_platform \
  -lpthread -lrt -ldl \
  -Wl,-rpath,/dimw/lib -Wl,--allow-shlib-undefined
rc=$?
echo "RC=$rc -> $OUT"
exit $rc
