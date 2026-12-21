#ifndef CAMERA_HHH_
#define CAMERA_HHH_

#include <linux/videodev2.h>
#include <atomic>
#include <memory>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <unistd.h>
#include <cstring>
#include <iostream>
#include <vector>
#include <thread>
#include <chrono>
#include <turbojpeg.h>
#include <dirent.h>
#include <algorithm>
#include <queue>
#include <mutex>
#include <map>
#include <condition_variable>

#include <assert.h>
#include "common/timing.h"
#include "common/util.h"
#include "common/params.h"
#include "cereal/services.h"
#include "cereal/visionstream.h"
#include "cereal/messaging/messaging.h"
#include "msgq/visionipc/visionipc_server.h"
#include "common/ratekeeper.h"


// 锁步帧同步 (借自原版 openpilot camerad_thread.cc 的 FrameSync)。
// 双摄共用一个实例: 每路相机在发布线程抓到新帧后 arrive() 报到, 等 num_cameras
// 路全部到齐才推进一轮并领同一个 frame_id。
//
// 为什么是"发布线程报到"而不是"捕获线程报到":
// 我们的捕获 (reading_loop) 是纯生产者, 一帧到就存 m_seq++; 如果捕获线程直接
// 参与 barrier, 会与相机出帧节拍绑定, wide 出帧抖动会立刻传出去。改成发布线程
// (camera_runner) 在 send_yuv 前检查"本路是否有未消费的新帧", 有就 arrive ——
// 语义等价于原版"抓到就等齐再发", 但报到时机贴合我们的生产者/发布分离结构。
//
// 语义结果:
//  - 两路都有新帧 -> 立刻凑齐, 同 id 同拍发布 (正常)
//  - wide 那拍没新帧 (掉帧) -> road 在 barrier 等 wide 的下一帧, wide 一到
//    就凑齐发布 -> road 被拖最多一帧, 但 wide 不 skip 不跳号
//  - wide 长时间不来 -> 靠 wait_for 超时兜底, 见 camera_runner (不会永久死等)
struct FrameSync {
  std::mutex mutex;
  std::condition_variable cv;
  int arrived = 0;
  int num_cameras = 0;
  uint64_t generation = 0;
  bool done = false;   // 进程退出时置位, 唤醒所有等待者避免死等

  // 发布线程抓到本路新帧后调用, 阻塞直到本轮 num_cameras 路全部到齐
  // (或超时 / 进程退出)。
  //   timeout: 最多等这么久。返回本轮共享 frame_id; 若超时或退出, 返回 (uint32_t)-1。
  //   超时语义: 到齐超时说明有路迟迟不来 -> 调用方决定 skip 还是发布旧帧。
  uint32_t arrive(std::chrono::milliseconds timeout) {
    std::unique_lock<std::mutex> lock(mutex);
    if (num_cameras <= 1) {
      return (uint32_t)generation++;
    }
    // 本轮已被别的拍凑齐过 (generation 已推进) 而我们迟到的报到不能重复计数:
    // 记录进入时的 my_gen, 凑齐那路由最后一个线程推进 generation 并通知。
    // 超时用绝对期限, 保证多个等待者按同一 deadline 醒来。
    auto deadline = std::chrono::steady_clock::now() + timeout;
    uint64_t my_gen = generation;
    arrived++;
    if (arrived == num_cameras) {
      uint32_t id = (uint32_t)generation;
      generation++;
      arrived = 0;
      cv.notify_all();
      return id;
    }
    // 等最后一个到的线程推进 generation (或超时/退出)
    if (!cv.wait_until(lock, deadline, [&] { return generation > my_gen || done; })) {
      // 超时: 没凑齐, 撤回本次报到 (下一拍重新计)
      arrived--;
      return (uint32_t)-1;
    }
    if (done) return (uint32_t)-1;
    return (uint32_t)my_gen;
  }

  void shutdown() {
    std::unique_lock<std::mutex> lock(mutex);
    done = true;
    cv.notify_all();
  }
};

class FrameQueue {
public:
    void push(const std::vector<uint8_t>& frame) {
        std::lock_guard<std::mutex> lock(mutex_);
        queue_.push(frame);
        if (queue_.size() > 100) {
            queue_.pop();
        }
    }

    bool pop(std::vector<uint8_t>& frame) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (queue_.empty()) {
            return false;
        }
        frame = std::move(queue_.front());
        queue_.pop();
        return true;
    }

    bool empty() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return queue_.empty();
    }

private:
    std::queue<std::vector<uint8_t>> queue_;
    mutable std::mutex mutex_;
};

struct FrameInfo {
    uint64_t timestamp_sof;
    bool ready;
};

class camera {
public:
  camera(const char* device, const char* type, int width, int height, int fps, const std::string& output_prefix);

  ~camera();

protected:
  // Open camera
  int open_camera(const char* device);

  bool set_camera_format(int fd, int width, int height, uint32_t pixel_format);

  bool set_frame_rate(int fd, int fps);

  bool set_exposure(int fd, int value);

  bool init_buffer(int fd);

  bool init_mmap(int fd, std::vector<void*>& buffers, std::vector<size_t>& buffer_sizes);

  bool start_capture(int fd);

  void reading_loop(int fd);

  // Save videos.
  void saving_loop();

  void close_camera();

private:
  double calculate_y_average (std::vector<uint8_t> &yuv_data, int width, int height);

  // 读相机 AE 状态 (曝光模式/曝光时间/增益/协商帧率/画面亮度) 并判定是否
  // 曝光时间已经超过一个帧周期 —— 超过就意味着 sensor 必须整帧降速。
  void query_ae(int fd, std::vector<uint8_t> &nv12, int width, int height);

  void adjust_exposure(int fd, int min, int max);

public:
  std::string get_vision_type () { return m_type; }
  VisionStreamType get_stream_type() { return m_type_vision; }
  const std::string &type() const { return m_type; }
  int width() {return m_width;}
  int height() {return m_height;}
  // Size the device actually granted (VIDIOC_S_FMT may answer with another mode).
  int cap_width() const { return m_cap_width; }
  int cap_height() const { return m_cap_height; }
  // Frame geometry handed out on VisionIPC: the size openpilot's consumers assume
  // (see kAssumedFrame*), not the size the webcam happened to offer.
  int pub_width() const { return m_pub_width; }
  int pub_height() const { return m_pub_height; }

  bool init_cam();

  bool run();

  bool read_frame(std::vector<void*>& buffers, std::vector<size_t>& buffer_sizes, void*& out_data, size_t& out_size);

  // Convert packed YUYV 4:2:2 -> NV12 (4:2:0). Used when CAM_PIX_FMT=yuyv.
  bool yuyv_to_nv12(const void* data, std::vector<uint8_t>& nv12, int& width, int& height);

  // Query the device's advertised max fps for a pixel format at w×h via
  // VIDIOC_ENUM_FRAMEINTERVALS (no streaming). Used for YUYV -> MJPEG auto-fallback.
  bool supports_framerate(int fd, uint32_t pixel_format, int w, int h, double min_fps);

  // Work out how the capture mode we got is turned into the frame geometry openpilot
  // assumes (centre crop + resample) and log the result.
  void plan_publish_geometry(int cap_w, int cap_h);

  // Crop + resample a tightly packed NV12 frame from the capture into dst, which is
  // the aligned NV12 layout VisionIPC/consumers expect, at the publish geometry.
  void normalize_frame(const uint8_t *src, int src_w, int src_h,
                       uint8_t *dst, size_t stride, size_t y_height);

  // Send yuv buffer. 返回是否真的发布了一帧 (有新帧)。
  bool send_yuv(uint32_t frame_id, VisionIpcServer &vipc_server);

  // 锁步帧同步: 本路是否有未发布的新帧 (不消费); 注入共享的 FrameSync。
  bool has_new_frame();
  void set_frame_sync(std::shared_ptr<FrameSync> fs);
  // 向共享 barrier 报到 (供 camera_runner 驱动锁步); 内部转发到 m_frame_sync->arrive。
  // 没注入 sync 时直接返回一个自增 id (单路模式)。
  uint32_t frame_sync_arrive(std::chrono::milliseconds timeout);

private:
  const char* m_device;            // device . /dev/video0
  const std::string m_type;        // "narrowRoadCameraState"
  VisionStreamType m_type_vision;  // VISION_STREAM_NARROW_ROAD
  int m_width;
  int m_height;
  // m_width/m_height are the mode we asked the device for. m_cap_* is the mode it
  // actually granted, and m_pub_* the frame we hand to openpilot: the size its
  // consumers are built around (see plan_publish_geometry in camera.cc).
  int m_cap_width;
  int m_cap_height;
  int m_pub_width;
  int m_pub_height;
  // Cached resampler for the capture -> publish step. SwsContext*, left opaque here
  // so this header doesn't drag the ffmpeg headers into every webcam source file.
  void *m_sws = nullptr;
  int m_sws_crop_w = 0, m_sws_crop_h = 0, m_sws_src_w = 0;
  std::vector<uint8_t> m_i420_buf;
  int m_fps;
  int m_fd;
  bool m_use_yuyv;            // CAM_PIX_FMT=yuyv -> native YUYV 4:2:2 capture
  std::string m_output_prefix;    // Path for recording videos.

  tjhandle m_jpeg_handle;
  std::vector<void*> m_buffers;
  std::vector<size_t> m_buffer_sizes;
  uint32_t m_buf_count = 0;   // buffers actually granted by VIDIOC_REQBUFS
  std::vector<uint8_t> m_yuv_data;
  // 必须显式初始化: 这两个值直接进 timestampEof 和停滞看门狗,
  // 留垃圾值会让启动阶段误报"画面冻结", 还会把垃圾时间戳发布出去
  uint64_t m_frame_sof = 0;
  uint64_t m_frame_eof = 0;
  uint64_t m_seq = 0;           // 帧序号, capture 线程每帧 +1 (丢旧保新判定用)
  uint64_t m_last_pub_seq = 0;  // send_yuv 最近发布的帧序号

  // AE 遥测: 夜间自动曝光把曝光时间拉到一个帧周期以上时, UVC sensor 只能按
  // 整帧降速 (20fps -> 10fps -> 6.7fps), 表现为 frameId 跳号 + 间隔成整数倍。
  // 读出来发布到 FrameData 已有的 integLines/gain/exposureValPercent 字段。
  int m_ae_mode = -1;        // V4L2_EXPOSURE_AUTO / MANUAL / SHUTTER_PRIORITY
  int m_ae_exposure = -1;    // EXPOSURE_ABSOLUTE, 单位 100us
  int m_ae_gain = -1;        // V4L2_CID_GAIN
  int m_ae_exp_min = 0;      // EXPOSURE_ABSOLUTE 控制量程 (算百分比用)
  int m_ae_exp_max = 0;
  double m_ae_real_fps = 0;  // VIDIOC_G_PARM 协商到的实际节拍
  double m_measured_fps = 0; // capture 循环实测的出帧率 (和协商值对比用)
  int m_ae_low_streak = 0;   // 连续多少个采样实测低于协商值 (滤掉启动那一秒)
  double m_y_avg = -1;       // 画面平均亮度 (0-255), 判断"是不是真的暗"

  // UI 相机参数页 (Camera* params) 的落地:
  //  - m_param_suffix: road -> "", wide -> "Wide" (和 UI/Python 侧同一套键名)
  //  - 启动时把 params 回填成**这台相机自己的当前值**, 换型号不会全白/全黑
  //  - 下发前按 VIDIOC_QUERYCTRL 的 min/max 夹取, 越界值不会把画面打爆
  std::string m_param_suffix;
  std::map<std::string, int> m_last_ctrl_val;
  // pick_exposure_mode 的缓存: 这台相机能让 exposure_time_absolute 可写的
  // auto_exposure 模式; 缓存失效 (又变 inactive) 才重探
  int m_ae_manual_mode = -1;
  // 写入失败去重: 控制名 -> "值:errno", 只有变化时才打印
  std::map<std::string, std::string> m_ctrl_fail;
  bool m_manual_was_enabled = false;
  bool manual_params_enabled(Params &params);
  void seed_param_defaults(int fd);
  bool set_v4l2_ctrl(int fd, Params &params, unsigned int id, const std::string &key, int val, const char *label);
  int pick_exposure_mode(int fd);
  void apply_param_controls(int fd);
  PubMaster *m_pm;


  static std::map<VisionStreamType, FrameInfo> m_shared_frame_info;
  static std::mutex m_shared_frame_mutex;
  static std::condition_variable m_frame_ready_cv; // sync read

  FrameQueue m_frame_queue;       // queue for recording.
  std::mutex m_mutex;
  ExitHandler m_do_exit;
  // 锁步帧同步: 由 camerad 注入, 双摄共享同一实例。nullptr 表示不参与锁步
  // (单路相机或外部没传), send_yuv 退回原定时器行为。
  std::shared_ptr<FrameSync> m_frame_sync;
  uint32_t m_local_frame_id = 1;  // 单路模式下的自增 id

  int m_current_exposure;
};

#endif
