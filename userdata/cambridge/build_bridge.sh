#!/bin/sh
# Build opbridge with openpilot camera-state publishing support.
TC=/userdata/toolchain
cd /userdata/cambridge || exit 1
sed -i 's/\r$//' opbridge.cpp cloudlog_stub.cpp
export PATH=$TC/usr/bin:$PATH
export LD_LIBRARY_PATH=$TC/usr/lib/aarch64-linux-gnu:$TC/usr/lib
{
clang++-10 --sysroot=$TC -std=c++17 -O2 -g0 \
  -I/dimw/include/iceoryx/v2.0.1 \
  -I/userdata/openpilot/msgq_repo \
  -I/userdata/openpilot/openpilot \
  -I/userdata/openpilot/openpilot/cereal/gen/cpp \
  -I/applog/openpilot-deps/venv/lib/python3.12/site-packages/capnproto/install/include \
  opbridge.cpp cloudlog_stub.cpp \
  /userdata/openpilot/openpilot/cereal/messaging/socketmaster.o \
  -o opbridge \
  /userdata/openpilot/msgq_repo/libvisionipc.a \
  /userdata/openpilot/msgq_repo/libmsgq.a \
  /userdata/openpilot/openpilot/cereal/libcereal.a \
  /userdata/openpilot/openpilot/common/libcommon.a \
  -L/applog/openpilot-deps/venv/lib/python3.12/site-packages/capnproto/install/lib -lcapnp -lkj \
  -L/dimw/lib -liceoryx_posh -liceoryx_hoofs -liceoryx_platform \
  -lpthread -lrt -ldl \
  -Wl,-rpath,/dimw/lib -Wl,--allow-shlib-undefined
echo "RC=$?"
} > /userdata/cambridge/bridge_build.log 2>&1
cat /userdata/cambridge/bridge_build.log
