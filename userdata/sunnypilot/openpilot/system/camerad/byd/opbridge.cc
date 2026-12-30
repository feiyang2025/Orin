// opbridge.cpp — BYD imageCodec(YuvMsg/iceoryx) → openpilot VisionIPC 桥
// 订阅 BYD 前向双目 YUV；将长焦(30°)映射到 ROAD，将广角(120°)映射到 WIDE_ROAD。
// narrow 同时映射到 DRIVER 以兼容当前没有独立舱内相机的配置。
// YuvMsg 线格式（iceoryx chunk 用户载荷，实测逆向）:
//   [0]u32 sensorId [4]u32 pad [8]u64 frameCount [16]u64 Tsof [24]u64 Teof
//   [32]u64 TSC [40]u64 Texp [48]f32 exposure[4] [64]f32 gain[4] [80]u64 sensorStatus
//   [88]u32 height [92]u32 width [96]u32 data_size [100] NV12 data[data_size]
//
// Task B (2026-12-08): Use hardware 31.25 MHz ARM64 CNTVCT_EL0 YuvMsg.TSC [32]u64
// mapped directly to Linux CLOCK_MONOTONIC via bracketed (cntvct_el0, CLOCK_MONOTONIC)
// anchor, eliminating the legacy hardcoded 15 ms ISP/codec/iceoryx delay assumption
// and preserving sub-microsecond hardware FSYNC sync between ROAD and WIDE_ROAD.
//
// 2026-12-14 移植到本仓库(cuda-master) cereal/msgq 命名, 与旧 /userdata/openpilot 版语义等价:
//   ROAD(长焦 30°)  -> VISION_STREAM_NARROW_ROAD(0) + narrowRoadCameraState
//   WIDE_ROAD(广角 120°)-> VISION_STREAM_WIDE_ROAD(2) + wideRoadCameraState
//   DRIVER 兼容位    -> VISION_STREAM_CABIN(1)(同样喂 narrow)
// 旧二进制链的是已被删除的 /userdata/openpilot 的 libvisionipc.a/libmsgq.a, 与本工作区 msgq
// 段布局不兼容(消费者 msgq_msg_recv size 断言崩溃), 必须随本仓库一起重编。

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cstdint>
#include <ctime>
#include <unistd.h>
#include <signal.h>
#include <string>

#include "iceoryx_posh/popo/untyped_subscriber.hpp"
#include "iceoryx_posh/popo/subscriber_options.hpp"
#include "iceoryx_posh/runtime/posh_runtime.hpp"

#include "msgq/visionipc/visionbuf.h"
#include "msgq/visionipc/visionipc_server.h"
#include "cereal/visionstream.h"
#include "cereal/messaging/messaging.h"

static volatile sig_atomic_t g_exit = 0;
static void on_sig(int) { g_exit = 1; }

static const size_t HDR = 100;
static inline uint32_t rd_u32(const uint8_t* p, size_t off) {
  uint32_t v; memcpy(&v, p + off, 4); return v;
}
static inline uint64_t rd_u64(const uint8_t* p, size_t off) {
  uint64_t v; memcpy(&v, p + off, 8); return v;
}

static inline uint64_t read_cntvct_el0() {
  uint64_t v = 0;
  asm volatile("isb; mrs %0, cntvct_el0" : "=r"(v));
  return v;
}

static inline uint64_t read_cntfrq_el0() {
  uint64_t v = 0;
  asm volatile("mrs %0, cntfrq_el0" : "=r"(v));
  return v;
}

static inline uint64_t tsc_ticks_to_ns(uint64_t ticks, uint64_t freq) {
  return (uint64_t)(((__uint128_t)ticks * 1000000000ULL) / freq);
}

struct FrameMeta {
  uint32_t sensorId;
  uint64_t frameCount, tsof, teof, tsc;
  uint32_t width, height, dataSize;
};

static int64_t g_byd_mono_offset_ns = 0;
static bool g_byd_mono_offset_init = false;

static uint64_t vendor_to_mono_ns(uint64_t raw, bool update_anchor = false) {
  // Legacy fallback if YuvMsg.TSC is absent or out-of-range.
  if (raw > 100000000000000ULL) {
    timespec mono{};
    clock_gettime(CLOCK_MONOTONIC, &mono);
    const int64_t monotonic_ns = (int64_t)mono.tv_sec * 1000000000LL + mono.tv_nsec;
    const int64_t raw_ns = (int64_t)(raw * 1000ULL);
    if (update_anchor || !g_byd_mono_offset_init) {
      const int64_t target_mono = monotonic_ns > 15000000LL ? (monotonic_ns - 15000000LL) : monotonic_ns;
      const int64_t sample_offset = raw_ns - target_mono;
      const int64_t err = g_byd_mono_offset_init ? ((raw_ns - g_byd_mono_offset_ns) - target_mono) : 0;
      if (!g_byd_mono_offset_init || err > 500000000LL || err < -500000000LL) {
        g_byd_mono_offset_ns = sample_offset;
        g_byd_mono_offset_init = true;
      } else {
        g_byd_mono_offset_ns += (sample_offset - g_byd_mono_offset_ns) / 100LL;
      }
    }
    const int64_t converted = raw_ns - g_byd_mono_offset_ns;
    return converted > 0 ? (uint64_t)converted : 0;
  }
  return raw;
}

static uint64_t g_cntfrq = 0;
static int64_t g_tsc_mono_offset_ns = 0;
static bool g_tsc_mono_offset_init = false;
static int64_t g_tsc_offset_last_sync_ns = 0;
static uint64_t g_tsc_fallback_cnt = 0;
static uint64_t g_sync_tsc0 = 0;
static bool g_sync_tsc0_init = false;

// Map hardware 31.25 MHz FSYNC TSC to a shared 30 Hz slot index so ROAD and WIDE_ROAD
// always drop the exact same 1-of-3 frame and assign identical sequential 20 Hz frameIds
// regardless of imageCodec startup frameCount offsets.
static bool should_keep_synced_20hz(const FrameMeta& m, uint32_t& out_frame_id) {
  if (g_cntfrq == 0) {
    g_cntfrq = read_cntfrq_el0();
    if (g_cntfrq == 0) g_cntfrq = 31250000ULL;
  }
  if (m.tsc > 0) {
    // 30 Hz nominal period in CNTVCT ticks (~1,041,667 ticks @ 31.25 MHz)
    const uint64_t period_ticks = (g_cntfrq + 15ULL) / 30ULL;
    const uint64_t half_period = period_ticks / 2ULL;
    if (!g_sync_tsc0_init) {
      g_sync_tsc0 = m.tsc;
      g_sync_tsc0_init = true;
    } else if (m.tsc < g_sync_tsc0 && (g_sync_tsc0 - m.tsc) < half_period) {
      // Paired twin frame arrived a few microseconds earlier than first anchor
      g_sync_tsc0 = m.tsc;
    } else if (m.tsc < g_sync_tsc0) {
      // Unexpected backwards jump; re-anchor
      g_sync_tsc0 = m.tsc;
    }
    const uint64_t delta = m.tsc - g_sync_tsc0;
    const uint64_t sync_idx = (delta + half_period) / period_ticks;
    if ((sync_idx % 3ULL) == 2ULL) return false;
    out_frame_id = (uint32_t)(sync_idx - (sync_idx / 3ULL) + 1ULL);
    return true;
  }
  if ((m.frameCount % 3ULL) == 2ULL) return false;
  out_frame_id = 0;
  return true;
}

static void update_tsc_mono_offset(int64_t& out_now_mono_ns, uint64_t& out_now_tsc) {
  if (g_cntfrq == 0) {
    g_cntfrq = read_cntfrq_el0();
    if (g_cntfrq == 0) g_cntfrq = 31250000ULL;
  }
  uint64_t best_span = ~0ULL;
  uint64_t best_c_mid = 0;
  int64_t best_mono_ns = 0;
  for (int i = 0; i < 4; ++i) {
    const uint64_t c1 = read_cntvct_el0();
    timespec mono{};
    clock_gettime(CLOCK_MONOTONIC, &mono);
    const uint64_t c2 = read_cntvct_el0();
    const uint64_t span = (c2 >= c1) ? (c2 - c1) : ~0ULL;
    if (span < best_span) {
      best_span = span;
      best_c_mid = c1 + (span >> 1);
      best_mono_ns = (int64_t)mono.tv_sec * 1000000000LL + mono.tv_nsec;
      if (span <= 64) break;
    }
  }
  out_now_mono_ns = best_mono_ns;
  out_now_tsc = best_c_mid;

  if (!g_tsc_mono_offset_init || (best_mono_ns - g_tsc_offset_last_sync_ns) >= 1000000000LL) {
    const int64_t tsc_now_ns = (int64_t)tsc_ticks_to_ns(best_c_mid, g_cntfrq);
    const int64_t sample_offset = best_mono_ns - tsc_now_ns;
    if (!g_tsc_mono_offset_init) {
      g_tsc_mono_offset_ns = sample_offset;
      g_tsc_mono_offset_init = true;
      printf("[bridge] HW TSC timestamping active: cntfrq=%lu Hz, mono-tsc offset=%lld ns (bracket=%lu ticks)\n",
             (unsigned long)g_cntfrq, (long long)g_tsc_mono_offset_ns, (unsigned long)best_span);
      fflush(stdout);
    } else {
      const int64_t diff = sample_offset - g_tsc_mono_offset_ns;
      if (diff > 5000000LL || diff < -5000000LL) {
        g_tsc_mono_offset_ns = sample_offset;
      } else {
        g_tsc_mono_offset_ns += diff / 8LL;
      }
    }
    g_tsc_offset_last_sync_ns = best_mono_ns;
  }
}

static void resolve_frame_timestamps_ns(const FrameMeta& m, uint64_t& out_tsof_ns, uint64_t& out_teof_ns,
                                        double& out_delay_eof_ms, double& out_readout_ms) {
  int64_t now_mono_ns = 0;
  uint64_t now_tsc = 0;
  update_tsc_mono_offset(now_mono_ns, now_tsc);

  if (m.tsc > 0 && now_tsc >= m.tsc) {
    const uint64_t age_ns = tsc_ticks_to_ns(now_tsc - m.tsc, g_cntfrq);
    if (age_ns <= 200000000ULL) {
      const int64_t teof_mono = (int64_t)tsc_ticks_to_ns(m.tsc, g_cntfrq) + g_tsc_mono_offset_ns;
      if (teof_mono > 0) {
        uint64_t readout_ns = 31770000ULL;
        if (m.teof > m.tsof && (m.teof - m.tsof) < 100000ULL) {
          readout_ns = (m.teof - m.tsof) * 1000ULL;
        }
        out_teof_ns = (uint64_t)teof_mono;
        out_tsof_ns = (out_teof_ns > readout_ns) ? (out_teof_ns - readout_ns) : out_teof_ns;
        out_delay_eof_ms = (double)age_ns / 1e6;
        out_readout_ms = (double)readout_ns / 1e6;
        return;
      }
    }
  }

  g_tsc_fallback_cnt++;
  if (g_tsc_fallback_cnt == 1 || (g_tsc_fallback_cnt % 1000) == 0) {
    printf("[bridge] WARN: HW TSC fallback #%lu (m.tsc=%lu now_tsc=%lu)\n",
           (unsigned long)g_tsc_fallback_cnt, (unsigned long)m.tsc, (unsigned long)now_tsc);
    fflush(stdout);
  }
  out_tsof_ns = vendor_to_mono_ns(m.tsof, false);
  out_teof_ns = vendor_to_mono_ns(m.teof, true);
  out_delay_eof_ms = (now_mono_ns > (int64_t)out_teof_ns) ? ((double)(now_mono_ns - (int64_t)out_teof_ns) / 1e6) : -1.0;
  out_readout_ms = (out_teof_ns > out_tsof_ns) ? ((double)(out_teof_ns - out_tsof_ns) / 1e6) : 0.0;
}

static void publish_camera_state(PubMaster& pm, const char* service, uint32_t out_frame_id,
                                 uint64_t tsof_ns, uint64_t teof_ns) {
  MessageBuilder msg;
  auto event = msg.initEvent(true);
  cereal::FrameData::Builder state =
      strcmp(service, "narrowRoadCameraState") == 0 ? event.initNarrowRoadCameraState() : event.initWideRoadCameraState();
  state.setFrameId(out_frame_id);
  state.setFrameIdSensor(out_frame_id);
  state.setTimestampSof(tsof_ns);
  state.setTimestampEof(teof_ns);
  state.setSensor(cereal::FrameData::ImageSensor::UNKNOWN);
  pm.send(service, msg);
}

static bool parse_yuv(const uint8_t* payload, size_t plen, FrameMeta& m, const uint8_t*& data) {
  if (plen < HDR) return false;
  m.sensorId   = rd_u32(payload, 0);
  m.frameCount = rd_u64(payload, 8);
  m.tsof       = rd_u64(payload, 16);
  m.teof       = rd_u64(payload, 24);
  m.tsc        = rd_u64(payload, 32);
  m.height     = rd_u32(payload, 88);
  m.width      = rd_u32(payload, 92);
  m.dataSize   = rd_u32(payload, 96);
  if (m.width == 0 || m.height == 0) return false;
  if (m.dataSize != m.width * m.height * 3 / 2) {
    printf("[bridge] bad dataSize %u (w=%u h=%u)\n", m.dataSize, m.width, m.height);
    return false;
  }
  if (plen < HDR + m.dataSize) {
    printf("[bridge] chunk too small: plen=%zu need=%u\n", plen, m.dataSize);
    return false;
  }
  data = payload + HDR;
  return true;
}

static void write_heartbeat(uint64_t cntW, uint64_t cntN) {
  timespec ts{};
  clock_gettime(CLOCK_MONOTONIC, &ts);
  FILE* f = fopen("/run/opbridge_heartbeat.tmp", "w");
  if (!f) return;
  fprintf(f, "%lu %lu %ld\n", (unsigned long)cntW, (unsigned long)cntN, (long)ts.tv_sec);
  fclose(f);
  rename("/run/opbridge_heartbeat.tmp", "/run/opbridge_heartbeat");
}

int main(int argc, char** argv) {
  signal(SIGINT, on_sig);
  signal(SIGTERM, on_sig);

  printf("[bridge] init iceoryx runtime 'opbridge'\n");
  iox::runtime::PoshRuntime::initRuntime("opbridge");

  iox::popo::SubscriberOptions opts;
  opts.queueCapacity = 2;
  opts.historyRequest = 0U;
  opts.queueFullPolicy = iox::popo::QueueFullPolicy::DISCARD_OLDEST_DATA;
  opts.nodeName = "opbridge";
  printf("[bridge] iceoryx SubscriberOptions: queueCapacity=%lu historyRequest=%lu policy=DISCARD_OLDEST_DATA (early-release + drain-to-latest)\n",
         (unsigned long)opts.queueCapacity, (unsigned long)opts.historyRequest);

  iox::popo::UntypedSubscriber subW({"DDS_DI", "DiData::YuvMsg",
      "/dios/dimw/mediaProcess/imageCodec/cameraFrontWide"}, opts);
  iox::popo::UntypedSubscriber subN({"DDS_DI", "DiData::YuvMsg",
      "/dios/dimw/mediaProcess/imageCodec/cameraFrontNarrow"}, opts);
  printf("[bridge] subscribers ok\n");

  const char* feed_cabin_env = getenv("OPBRIDGE_FEED_CABIN");
  const bool feed_cabin = (feed_cabin_env != nullptr && atoi(feed_cabin_env) != 0);

  VisionIpcServer server("camerad");
  server.create_buffers(VISION_STREAM_NARROW_ROAD, 8, 1920, 1080);
  server.create_buffers(VISION_STREAM_WIDE_ROAD, 8, 1920, 1080);
  server.create_buffers(VISION_STREAM_CABIN, feed_cabin ? 4 : 2, 1920, 1080);
  server.start_listener();
  printf("[bridge] VisionIpcServer('camerad') started: NARROW_ROAD(8)+WIDE_ROAD(8)+CABIN(%d,feed=%d) 1920x1080 NV12\n",
         feed_cabin ? 4 : 2, feed_cabin ? 1 : 0);
  PubMaster pm({"narrowRoadCameraState", "wideRoadCameraState"});
  printf("[bridge] publishing narrowRoadCameraState and wideRoadCameraState\n");
  fflush(stdout);

  uint64_t cntW = 0, cntN = 0, badW = 0, badN = 0, dropW = 0, dropN = 0;
  uint64_t lastHbTotal = 0;
  while (!g_exit) {

    // Drain wide subscriber queue to latest valid frame; release all iceoryx chunks
    // immediately after memcpy (never hold MemPool 12 chunks across IPC or log I/O).
    const void* keepW = nullptr;
    FrameMeta keepW_m{};
    const uint8_t* keepW_data = nullptr;
    uint32_t keepW_fid = 0;
    while (auto rw = subW.take()) {
      const void* up = rw.value();
      auto* hdr = iox::mepoo::ChunkHeader::fromUserPayload(up);
      FrameMeta m{}; const uint8_t* data = nullptr;
      uint32_t fid = 0;
      if (!parse_yuv((const uint8_t*)up, hdr->userPayloadSize(), m, data)) {
        subW.release(up);
        badW++;
      } else if (should_keep_synced_20hz(m, fid)) {
        if (keepW) { subW.release(keepW); dropW++; }
        keepW = up; keepW_m = m; keepW_data = data; keepW_fid = fid;
      } else {
        subW.release(up);
        dropW++;
      }
    }
    if (keepW) {
      VisionBuf* buf = server.get_buffer(VISION_STREAM_WIDE_ROAD);
      bool copied = false;
      if (buf && keepW_m.dataSize <= buf->len) {
        memcpy(buf->addr, keepW_data, keepW_m.dataSize);
        copied = true;
      }
      subW.release(keepW);
      if (copied) {
        const uint32_t out_frame_id = keepW_fid ? keepW_fid : (uint32_t)(cntW + 1);
        uint64_t tsof_ns = 0, teof_ns = 0;
        double delay_eof_ms = 0.0, readout_ms = 0.0;
        resolve_frame_timestamps_ns(keepW_m, tsof_ns, teof_ns, delay_eof_ms, readout_ms);
        VisionIpcBufExtra extra{ out_frame_id, tsof_ns, teof_ns, true };
        server.send(buf, &extra, false);
        publish_camera_state(pm, "wideRoadCameraState", out_frame_id, tsof_ns, teof_ns);
        cntW++;
        if (cntW % 100 == 1) {
          printf("[bridge] WIDE_ROAD #%lu frame=%lu delay_eof=%.2fms readout=%.2fms\n",
                 (unsigned long)cntW, (unsigned long)keepW_m.frameCount, delay_eof_ms, readout_ms);
          fflush(stdout);
        }
      }
    }

    // Drain narrow subscriber queue to latest valid frame; release immediately after memcpy.
    const void* keepN = nullptr;
    FrameMeta keepN_m{};
    const uint8_t* keepN_data = nullptr;
    uint32_t keepN_fid = 0;
    while (auto rn = subN.take()) {
      const void* up = rn.value();
      auto* hdr = iox::mepoo::ChunkHeader::fromUserPayload(up);
      FrameMeta m{}; const uint8_t* data = nullptr;
      uint32_t fid = 0;
      if (!parse_yuv((const uint8_t*)up, hdr->userPayloadSize(), m, data)) {
        subN.release(up);
        badN++;
      } else if (should_keep_synced_20hz(m, fid)) {
        if (keepN) { subN.release(keepN); dropN++; }
        keepN = up; keepN_m = m; keepN_data = data; keepN_fid = fid;
      } else {
        subN.release(up);
        dropN++;
      }
    }
    if (keepN) {
      VisionBuf* road = server.get_buffer(VISION_STREAM_NARROW_ROAD);
      bool copiedRoad = false;
      if (road && keepN_m.dataSize <= road->len) {
        memcpy(road->addr, keepN_data, keepN_m.dataSize);
        copiedRoad = true;
      }
      VisionBuf* driver = feed_cabin ? server.get_buffer(VISION_STREAM_CABIN) : nullptr;
      bool copiedDriver = false;
      if (driver && keepN_m.dataSize <= driver->len) {
        memcpy(driver->addr, keepN_data, keepN_m.dataSize);
        copiedDriver = true;
      }
      subN.release(keepN);
      if (copiedRoad || copiedDriver) {
        const uint32_t out_frame_id = keepN_fid ? keepN_fid : (uint32_t)(cntN + 1);
        uint64_t tsof_ns = 0, teof_ns = 0;
        double delay_eof_ms = 0.0, readout_ms = 0.0;
        resolve_frame_timestamps_ns(keepN_m, tsof_ns, teof_ns, delay_eof_ms, readout_ms);
        VisionIpcBufExtra extra{ out_frame_id, tsof_ns, teof_ns, true };
        if (copiedRoad) server.send(road, &extra, false);
        if (copiedDriver) server.send(driver, &extra, false);
        publish_camera_state(pm, "narrowRoadCameraState", out_frame_id, tsof_ns, teof_ns);
        cntN++;
        if (cntN % 100 == 1) {
          printf("[bridge] ROAD #%lu frame=%lu delay_eof=%.2fms readout=%.2fms\n",
                 (unsigned long)cntN, (unsigned long)keepN_m.frameCount, delay_eof_ms, readout_ms);
          fflush(stdout);
        }
      }
    }
    if (cntW > 0 && cntN > 0 && (cntW + cntN) - lastHbTotal >= 20) {
      lastHbTotal = cntW + cntN;
      write_heartbeat(cntW, cntN);
    }
    usleep(3000);
  }

  printf("[bridge] exit: W=%lu(bad %lu drop %lu) N=%lu(bad %lu drop %lu) tsc_fallback=%lu\n",
         (unsigned long)cntW, (unsigned long)badW, (unsigned long)dropW,
         (unsigned long)cntN, (unsigned long)badN, (unsigned long)dropN,
         (unsigned long)g_tsc_fallback_cnt);
  return 0;
}