#include "camera.h"

#include <cstdlib>

extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/imgutils.h>
#include <libswscale/swscale.h>
#include <libavutil/opt.h>
}

#include <libavutil/dict.h>
#include <immintrin.h>

#include "common/yuv.h"

#define COUNT_VIDEOS (60*7)


// 相机侧冻结检测 (画面签名 / 停滞看门狗 / exit(-3)) 已整体移除: 它只产生
// [FREEZE] 日志和进程自杀, 而实测证明掉帧是相机/USB 的常态抖动, 看门狗在
// 风暴期只会反复杀进程重启, 反而加重卡顿。真掉线由 selfdrived 的
// cameraMalfunction (alive) 兜底。

// The frame geometry openpilot is built around for this camera:
// DEVICE_CAMERAS[("pc","unknown")].narrow_road in common/transformations/camera.py.
// modeld samples the frame in exactly those pixel coordinates and only ships a
// perspective warp compiled for them, calibd reports them, and the browser HUD draws on
// top of them -- so the frames camerad publishes have to be that size no matter which
// mode the webcam offers. Ordinary 16:9 modes (1280x720, 1920x1080, 2560x1440,
// 3840x2160) are wider than the 1928:1208 frame the pipeline assumes, so normalising
// them crops the sides off. Stretching them into it instead leaves the pixels
// non-square, which is what slides the model overlay off the road and makes the horizon
// read as tilted. CAM_FRAME_WIDTH/CAM_FRAME_HEIGHT override it for another config.
static const int kAssumedFrameW = 1928;
static const int kAssumedFrameH = 1208;

static int env_int_or(const char *key, int def) {
  const char *v = getenv(key);
  return (v && atoi(v) > 0) ? atoi(v) : def;
}

struct CropRect { int x, y, w, h; };

// Biggest window of the wanted aspect that fits in src_w x src_h, centred. Offsets and
// sizes stay even so the 4:2:0 chroma planes remain aligned with the luma plane.
static CropRect crop_for(int src_w, int src_h, int want_w, int want_h) {
  int w = src_w, h = src_h;
  if ((int64_t)w * want_h > (int64_t)h * want_w) {
    // too wide: trim the sides (round, or a 16:9 frame ends up 0.1% off the aspect)
    w = (int)(((int64_t)src_h * want_w + want_h / 2) / want_h);
  } else {
    // too tall: trim top and bottom
    h = (int)(((int64_t)src_w * want_h + want_w / 2) / want_w);
  }
  // even sizes only: the 4:2:0 chroma planes have to stay aligned with the luma plane
  w = std::min(w, src_w) & ~1;
  h = std::min(h, src_h) & ~1;
  return CropRect{((src_w - w) / 2) & ~1, ((src_h - h) / 2) & ~1, w, h};
}

// decode_jpeg output NV12
bool decode_jpeg(const void* mjpeg_data, size_t mjpeg_size, std::vector<uint8_t>& yuv, std::vector<uint8_t>& nv12, int& width, int& height, tjhandle handle) {
    if (!handle) {
        std::cerr << "Invalid JPEG handle" << std::endl;
        return false;
    }

    int jpegSubsamp = 0;
    if (tjDecompressHeader2(handle, (unsigned char*)mjpeg_data, mjpeg_size, &width, &height, &jpegSubsamp) < 0) {
        std::cerr << "Failed to read JPEG header: " << tjGetErrorStr2(handle) << std::endl;
        return false;
    }

    if (width <= 0 || height <= 0) {
        std::cerr << "Invalid JPEG dimensions: " << width << "x" << height << std::endl;
        return false;
    }

    if (!handle || !mjpeg_data || mjpeg_size == 0) {
        std::cerr << "Failed to mjpeg_data JPEG error" << std::endl;
        return false;
    }

    int y_size = width * height;
    if (jpegSubsamp == TJSAMP_422) {
        // printf("TJSAMP_422 \n");
         // 计算大小
        int uv_size = (jpegSubsamp == TJSAMP_422) ? (width / 2) * height : (width / 2) * (height / 2);

        // 分配缓冲区
        unsigned char *yuv422 = yuv.data(); // YUV422 平面
        unsigned char *nv = nv12.data();     // NV12 缓冲区
        uint8_t *y_ptr = nv;
        uint8_t *uv_ptr = nv + y_size;
        uint8_t *u_plane = yuv422 + y_size;
        uint8_t *v_plane = u_plane + uv_size;

        // 解码 JPEG 到 YUV422 平面
        unsigned char *planes[3] = { yuv422, u_plane, v_plane };
        int strides[3] = { width, width / 2, width / 2 };
        if (tjDecompressToYUVPlanes(handle, (unsigned char*)mjpeg_data, mjpeg_size, planes, width, strides, height, 0) != 0) {
            printf("Error decoding JPEG to YUV planes: %s\n", tjGetErrorStr2(handle));
            return false;
        }

        // 复制 Y 平面
        memcpy(y_ptr, yuv422, y_size);

        // 转换 U 和 V 到 NV12 UV 平面（4:2:2 到 4:2:0）
        int nv12_uv_size = (width / 2) * (height / 2);
        for (int i = 0; i < nv12_uv_size - 15; i += 16) {
            int src_idx = (i / (width / 2)) * 2 * (width / 2) + (i % (width / 2)); // 取偶数行
            __m128i u = _mm_loadu_si128((__m128i*)(u_plane + src_idx));
            __m128i v = _mm_loadu_si128((__m128i*)(v_plane + src_idx));
            __m128i uv_lo = _mm_unpacklo_epi8(u, v);
            __m128i uv_hi = _mm_unpackhi_epi8(u, v);
            _mm_storeu_si128((__m128i*)(uv_ptr + 2 * i), uv_lo);
            _mm_storeu_si128((__m128i*)(uv_ptr + 2 * i + 16), uv_hi);
        }
        // 处理剩余像素
        for (int i = (nv12_uv_size / 16) * 16; i < nv12_uv_size; i++) {
            int src_idx = (i / (width / 2)) * 2 * (width / 2) + (i % (width / 2));
            uv_ptr[2 * i] = u_plane[src_idx];
            uv_ptr[2 * i + 1] = v_plane[src_idx];
        }
    } else {
        printf("tjDecompressToYUV2 \n");
        // 直接解码到 YUV420P（接近 NV12）
        if (tjDecompressToYUV2(handle, (unsigned char*)mjpeg_data, mjpeg_size, yuv.data(), width, 1, height, TJFLAG_ACCURATEDCT ) < 0) {//TJFLAG_FASTDCT| TJFLAG_FASTUPSAMPLE
            std::cerr << "Failed to decompress JPEG: " << tjGetErrorStr2(handle) << std::endl;
            nv12.resize(0);
            return false;
        }

        if (nv12.size() == 0) {
            int uv_size = width * height / 2;
            std::cerr << "start alloc " << y_size + uv_size << std::endl;
            nv12.resize(y_size + uv_size);
        }

        const uint8_t* u_ptr = yuv.data() + y_size;
        const uint8_t* v_ptr = u_ptr + (y_size / 4);
        uint8_t* uv_ptr = nv12.data() + y_size;

         memcpy(nv12.data(), yuv.data(), y_size);
        int uv_size = y_size / 4;

         for (int i = 0; i < uv_size; i += 16) {
             __m128i u = _mm_loadu_si128((__m128i*)(u_ptr + i)); // 加载 16 个 U
             __m128i v = _mm_loadu_si128((__m128i*)(v_ptr + i)); // 加载 16 个 V
             __m128i uv_lo = _mm_unpacklo_epi8(u, v);  // [U0,V0,...,U7,V7]
             __m128i uv_hi = _mm_unpackhi_epi8(u, v);  // [U8,V8,...,U15,V15]
             _mm_storeu_si128((__m128i*)(uv_ptr + 2 * i), uv_lo);
             _mm_storeu_si128((__m128i*)(uv_ptr + 2 * i + 16), uv_hi);
         }

        for (size_t i = (uv_size / 16) * 16; i < uv_size; ++i) {
            uv_ptr[2 * i] = u_ptr[i];
            uv_ptr[2 * i + 1] = v_ptr[i];
        }
    }

    return true;
}

// Convert packed YUYV 4:2:2 (V4L2_PIX_FMT_YUYV, Y0 U0 Y1 V0 ...) to NV12 (4:2:0).
// Chroma is sampled from even rows only (4:2:2 -> 4:2:0 vertical subsampling).
bool camera::yuyv_to_nv12(const void* data, std::vector<uint8_t>& nv12, int& width, int& height) {
    if (data == nullptr) {
        std::cerr << "yuyv_to_nv12: null data" << std::endl;
        return false;
    }
    // The mode the device granted, not the one we asked for: V4L2 answers S_FMT with
    // the nearest mode it has, and this is what the buffer it hands back is filled with.
    width = m_cap_width;
    height = m_cap_height;
    const int y_size = m_cap_width * m_cap_height;
    const int uv_size = y_size / 2;
    nv12.resize(y_size + uv_size);

    const uint8_t* src = static_cast<const uint8_t*>(data);
    uint8_t* dst = nv12.data();

    // Y plane: take every 2nd byte (positions 0,2,4,...) with a SSE2 gather.
    const __m128i keep_lo = _mm_set1_epi16(0x00ff);
    int i = 0;
    for (; i + 15 < y_size; i += 16) {
        __m128i a = _mm_loadu_si128((const __m128i*)(src + 2 * i));
        __m128i b = _mm_loadu_si128((const __m128i*)(src + 2 * i + 16));
        __m128i y = _mm_packus_epi16(_mm_and_si128(a, keep_lo), _mm_and_si128(b, keep_lo));
        _mm_storeu_si128((__m128i*)(dst + i), y);
    }
    for (; i < y_size; ++i) {
        dst[i] = src[2 * i];
    }

    // UV plane: interleave U,V from even rows, half width.
    const int half_w = m_cap_width / 2;
    const int half_h = m_cap_height / 2;
    uint8_t* uv = dst + y_size;
    for (int row = 0; row < half_h; ++row) {
        const uint8_t* p = src + (2 * row) * m_cap_width * 2;
        for (int col = 0; col < half_w; ++col) {
            uv[2 * (row * half_w + col)] = p[4 * col + 1];      // U
            uv[2 * (row * half_w + col) + 1] = p[4 * col + 3];  // V
        }
    }

    return true;
}

camera::camera(const char* device, const char* type, int width, int height, int fps, const std::string& output_prefix)
      : m_device(device), m_type(type), m_width(width), m_height(height),
      m_fps(fps), m_output_prefix(output_prefix),m_pm(NULL),
      m_use_yuyv(false), m_current_exposure(0) {

    // Until S_FMT answers, assume the device keeps the mode we asked for.
    m_cap_width = width;
    m_cap_height = height;
    m_pub_width = env_int_or("CAM_FRAME_WIDTH", kAssumedFrameW);
    m_pub_height = env_int_or("CAM_FRAME_HEIGHT", kAssumedFrameH);
    // NV12 consumers (modeld's warp, the encoders) split the chroma planes in half, so
    // an odd publish size would silently drop a row/column of chroma.
    if ((m_pub_width & 1) || (m_pub_height & 1)) {
        std::cerr << "[CAM] " << m_type << " CAM_FRAME_WIDTH/HEIGHT must be even, using "
                  << (m_pub_width & ~1) << "x" << (m_pub_height & ~1) << std::endl;
        m_pub_width &= ~1;
        m_pub_height &= ~1;
    }

    // 默认 auto:优先试原生 YUYV,帧率不达标时 init_cam 自动回退 MJPEG。
    // CAM_PIX_FMT=mjpeg 强制 MJPEG;yuyv/auto/未设置 均走 YUYV + 回退。
    const char* pix_fmt = getenv("CAM_PIX_FMT");
    m_use_yuyv = !pix_fmt || strcmp(pix_fmt, "mjpeg") != 0;
    const char* cam_mode = m_use_yuyv ? "YUYV (auto, fallback MJPEG)" : "MJPEG (forced)";
    std::cout << "[CAM] " << m_type << " pixel_mode=" << cam_mode << std::endl;

    if (m_type == "narrowRoadCameraState") {
        m_pm = new PubMaster({"narrowRoadCameraState"});
        m_type_vision = VISION_STREAM_NARROW_ROAD;
        m_param_suffix = "";
    } else if (m_type == "cabinCameraState") {
        m_pm = new PubMaster({"cabinCameraState"});
        m_type_vision = VISION_STREAM_CABIN;
        m_param_suffix = "";
    } else {
        m_pm = new PubMaster({"wideRoadCameraState"});
        m_type_vision = VISION_STREAM_WIDE_ROAD;
        m_param_suffix = "Wide";
    }
}

camera::~camera() {
    if (m_sws) {
        sws_freeContext(static_cast<struct SwsContext *>(m_sws));
        m_sws = nullptr;
    }
    if (m_pm) {
        delete m_pm;
        m_pm = nullptr;
    }
}

// open camera
int camera::open_camera(const char* device) {
    m_fd = open(device, O_RDWR);

    if (m_fd == -1) {
        std::cerr << "Failed to open device: " << device << std::endl;
        return -1;
    }

    return m_fd;
}

// set camera format
bool camera::set_camera_format(int fd, int width, int height, uint32_t pixel_format) {
    v4l2_format format = {};
    format.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    format.fmt.pix.width = width;
    format.fmt.pix.height = height;
    format.fmt.pix.pixelformat = pixel_format;
    format.fmt.pix.field = V4L2_FIELD_ANY;

    if (ioctl(fd, VIDIOC_S_FMT, &format) == -1) {
        std::cerr << "Failed to set format" << std::endl;
        return false;
    }
    if (format.fmt.pix.pixelformat != pixel_format) {
        std::cerr << "The camera does not support the requested format." << std::endl;
        return false;
    }

    // S_FMT answers with the nearest mode the device has, so the request is only a
    // request: a webcam asked for 4K on a 1080p sensor hands back 1920x1080, and every
    // buffer, decoder scratch and geometry below has to follow what it actually gave
    // us, not what we asked for.
    m_cap_width = format.fmt.pix.width;
    m_cap_height = format.fmt.pix.height;
    if (m_cap_width != width || m_cap_height != height) {
        std::cout << "[CAM] " << m_type << " asked for " << width << "x" << height
                  << ", device granted " << m_cap_width << "x" << m_cap_height << std::endl;
    }
    return true;
}

// set fps
bool camera::set_frame_rate(int fd, int fps) {
    v4l2_streamparm parm = {};
    parm.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (ioctl(fd, VIDIOC_G_PARM, &parm) == -1) {
        std::cerr << "Failed to get param" << std::endl;
        return false;
    }
    if (!(parm.parm.capture.capability & V4L2_CAP_TIMEPERFRAME)) {
        std::cerr << "Failed to set fps" << std::endl;
        return false;
    }
    parm.parm.capture.timeperframe.numerator = 1;
    parm.parm.capture.timeperframe.denominator = fps;
    if (ioctl(fd, VIDIOC_S_PARM, &parm) == -1) {
        std::cerr << "Failed to set fps as " << fps << " FPS" << std::endl;
        return false;
    }
    if (ioctl(fd, VIDIOC_G_PARM, &parm) != -1) {
        int set_fps = parm.parm.capture.timeperframe.denominator / parm.parm.capture.timeperframe.numerator;
        std::cout << "current " << set_fps << " FPS" << std::endl;
    }

    return true;
}

// UI 相机参数页 (设置 → 相机) 的 params 键 → V4L2 控制。名字和 Python
// webcamerad (system/camerad/webcam/camera.py) 与 Qt 面板 (settings.cc) 保持一致,
// 后缀 road="" / wide="Wide" 也一致。
struct CamCtrlMap { const char *param; unsigned int id; };
static const CamCtrlMap CAM_CTRL_MAP[] = {
  {"CameraBrightness",          V4L2_CID_BRIGHTNESS},
  {"CameraContrast",            V4L2_CID_CONTRAST},
  {"CameraSaturation",          V4L2_CID_SATURATION},
  {"CameraHue",                 V4L2_CID_HUE},
  {"CameraGamma",               V4L2_CID_GAMMA},
  {"CameraGain",                V4L2_CID_GAIN},
  {"CameraSharpness",           V4L2_CID_SHARPNESS},
  {"CameraBacklightCompensation", V4L2_CID_BACKLIGHT_COMPENSATION},
  {"CameraPowerLineFrequency",  V4L2_CID_POWER_LINE_FREQUENCY},
  {"CameraAutoExposure",        V4L2_CID_EXPOSURE_AUTO},
  {"CameraExposureTime",        V4L2_CID_EXPOSURE_ABSOLUTE},
  {"CameraWhiteBalanceAuto",    V4L2_CID_AUTO_WHITE_BALANCE},
};

// 设备身份: 换了相机型号 (或换了 USB 口) 就会变, 用来决定要不要重新回填默认值
static std::string v4l2_device_identity(int fd) {
  v4l2_capability cap = {};
  if (ioctl(fd, VIDIOC_QUERYCAP, &cap) != 0) return "";
  char buf[384];
  snprintf(buf, sizeof(buf), "%s|%s|%s", cap.card, cap.driver, cap.bus_info);
  return std::string(buf);
}

// 这台相机的手动调节是否打开 (UI: 总开关 + 单相机开关)
bool camera::manual_params_enabled(Params &params) {
  const std::string enable_key = "CameraParamEnable" + (m_param_suffix.empty() ? "Main" : m_param_suffix);
  return params.getBool("CameraParamEnable") && params.getBool(enable_key);
}

// 把 Camera* params 回填成**这台相机自己的当前值** (UI 显示和下发的基准)。
//  - 手动调节关闭: params 只是"相机当前值"的镜像, 一律覆盖 —— 手动设过的数据被清掉,
//    下次打开手动就从相机默认值开始, 换型号也不会全白/全黑
//  - 手动调节打开: 只在设备身份变了 (换相机/首次) 时全部覆盖, 否则只补空值,
//    不动你手动调过的值
void camera::seed_param_defaults(int fd) {
  Params params;
  const std::string id = v4l2_device_identity(fd);
  if (id.empty()) {
    std::cerr << "[CAM] " << m_type << " QUERYCAP failed, camera params not seeded" << std::endl;
    return;
  }

  const std::string id_key = "CameraDeviceID" + m_param_suffix;
  const std::string stored = params.get(id_key);
  const bool manual = manual_params_enabled(params);
  const bool reseed = (stored != id) || !manual;

  int seeded = 0, missing = 0;
  for (const auto &m : CAM_CTRL_MAP) {
    const std::string key = std::string(m.param) + m_param_suffix;
    v4l2_queryctrl q = {};
    q.id = m.id;
    if (ioctl(fd, VIDIOC_QUERYCTRL, &q) != 0) {
      missing++;
      continue;  // 这台相机没有这个控制, 不写 params, UI 也不该下发
    }
    if (!reseed && !params.get(key).empty()) continue;
    // 用相机**当前值** (G_CTRL), 拿不到才退回驱动上报的 default —— 这样打开
    // 参数开关不会改变当前画面
    v4l2_control c = {};
    c.id = m.id;
    const int cur = (ioctl(fd, VIDIOC_G_CTRL, &c) == 0) ? c.value : q.default_value;
    params.put(key, std::to_string(cur));
    seeded++;
  }

  // 帧率不在 QUERYCTRL 里, 用当前协商到的 m_fps 回填
  const std::string fps_key = "CameraFramerate" + m_param_suffix;
  if (reseed || params.get(fps_key).empty()) params.put(fps_key, std::to_string(m_fps));

  params.put(id_key, id);
  std::cout << "[CAM] " << m_type << " seeded camera params from device [" << id << "]: "
            << (stored != id ? "new device" : (manual ? "manual on, filled missing only" : "manual off, mirrored device values"))
            << ", " << seeded << " controls written, " << missing << " unsupported" << std::endl;
}

// 下发一个控制: 按 QUERYCTRL 的 min/max 夹取 (存着别的型号的越界值也不会把画面
// 打爆), 只下发变化项, 并把实际生效值写回 params —— UI 显示的就是相机真正接受的值
bool camera::set_v4l2_ctrl(int fd, Params &params, unsigned int id, const std::string &key, int val,
                           const char *label) {
  v4l2_queryctrl q = {};
  q.id = id;
  if (ioctl(fd, VIDIOC_QUERYCTRL, &q) != 0) return false;  // 该相机不支持这个控制

  const int clamped = std::min(std::max(val, (int)q.minimum), (int)q.maximum);
  if (clamped != val) {
    std::cout << "[CAM] " << m_type << " " << key << "=" << val << " out of range, clamped to "
              << clamped << " (" << q.minimum << ".." << q.maximum << ")" << std::endl;
    val = clamped;
  }

  if (auto it = m_last_ctrl_val.find(key); it != m_last_ctrl_val.end() && it->second == val) return true;

  // 控制当前不可写: 例如 AE 开着的时候 exposure_time_absolute 是 inactive,
  // 写它内核直接返回 EACCES。这种情况要说清楚原因, 不要只丢一个 errno。
  auto report_fail = [&](const char *reason) {
    const std::string sig = std::to_string(val) + ":" + reason;
    auto it = m_ctrl_fail.find(key);
    if (it != m_ctrl_fail.end() && it->second == sig) return;  // 同样的失败不重复刷
    m_ctrl_fail[key] = sig;
    std::cerr << "[CAM] " << m_type << " failed to set " << key << "=" << val << " (" << reason << ")"
              << (label ? label : "") << std::endl;
  };
  if (q.flags & V4L2_CTRL_FLAG_INACTIVE) {
    report_fail("control inactive - 这台相机的自动曝光占着它, 先换 auto_exposure 模式才写得动");
    return false;
  }

  v4l2_control c = {};
  c.id = id;
  c.value = val;
  if (ioctl(fd, VIDIOC_S_CTRL, &c) != 0) {
    char buf[128];
    snprintf(buf, sizeof(buf), "%s", strerror(errno));
    report_fail(buf);
    return false;
  }
  // 写成功了才回写 params: UI 显示的就是相机真正接受的当前值
  if (params.get(key) != std::to_string(val)) params.put(key, std::to_string(val));
  if (m_ctrl_fail.erase(key) > 0) {
    std::cout << "[CAM] " << m_type << " " << key << "=" << val << " accepted after earlier failures" << std::endl;
  }
  m_last_ctrl_val[key] = val;
  std::cout << "[CAM] " << m_type << " set " << key << "=" << val << (label ? label : "") << std::endl;

  // EXPOSURE_ABSOLUTE 单位是 100us: 曝光超过一个帧周期 (20fps -> 500) 时多数 UVC sensor
  // 会按整帧降速。这台 imx577 要看请求帧率 (完整矩阵见 query_ae 注释): 60fps 档是夹曝光
  // 不丢帧, 30fps 档会掉 (50ms 曝光 -> 23.6fps), 20fps 档基本不掉。所以只提示, 结论看实测。
  if (id == V4L2_CID_EXPOSURE_ABSOLUTE && m_fps > 0 && val > (10000 / m_fps)) {
    std::cout << "[CAM] " << m_type << " exposure " << val * 100 << "us > frame period "
              << 1000000 / m_fps << "us: at this rate the camera either clamps the exposure or "
              << "drops whole frames (max " << 10000 / val << " fps) - check the measured fps"
              << std::endl;
  }
  return true;
}

// 挑一个"能让 exposure_time_absolute 写得进去"的 auto_exposure 模式。
// 各厂家编号不一样, 不能假设 0=Manual: 实测 LRCP imx577 的菜单只有两项
//   1: Manual Mode        -> exposure_time_absolute 可写
//   3: Aperture Priority  -> exposure_time_absolute 是 inactive (写它返回 EACCES)
// 写 0/2 直接 EINVAL。所以按 VIDIOC_QUERYMENU 的实际能力探测, 优先菜单里名字含
// "Manual" 的取值; 结果缓存, 只有它被相机改回去 (又变 inactive) 才重新探测。
// 一个都不行时把相机恢复成探测前的模式, 别把它留在半路。
int camera::pick_exposure_mode(int fd) {
  // 已经选过而且现在还可用 -> 直接用
  if (m_ae_manual_mode >= 0) {
    v4l2_queryctrl qc = {};
    qc.id = V4L2_CID_EXPOSURE_ABSOLUTE;
    if (ioctl(fd, VIDIOC_QUERYCTRL, &qc) == 0 && !(qc.flags & V4L2_CTRL_FLAG_INACTIVE)) return m_ae_manual_mode;
    m_ae_manual_mode = -1;
  }

  std::vector<int> candidates;
  v4l2_queryctrl qa = {};
  qa.id = V4L2_CID_EXPOSURE_AUTO;
  if (ioctl(fd, VIDIOC_QUERYCTRL, &qa) == 0) {
    v4l2_querymenu qm = {};
    qm.id = V4L2_CID_EXPOSURE_AUTO;
    for (int v = qa.minimum; v <= qa.maximum; v++) {
      qm.index = v;
      if (ioctl(fd, VIDIOC_QUERYMENU, &qm) != 0) continue;
      if (strstr((const char *)qm.name, "anual") != nullptr) { candidates.push_back(v); break; }
    }
  }
  int want_mode = 0;
  const char *mm = getenv("CAM_EXPOSURE_LOCK_MODE");
  if (mm) want_mode = atoi(mm);
  for (int v : {want_mode, 1, 0, 2}) {
    if (std::find(candidates.begin(), candidates.end(), v) == candidates.end()) candidates.push_back(v);
  }

  v4l2_control orig = {};
  orig.id = V4L2_CID_EXPOSURE_AUTO;
  const bool have_orig = (ioctl(fd, VIDIOC_G_CTRL, &orig) == 0);

  for (int cand : candidates) {
    v4l2_control c = {};
    c.id = V4L2_CID_EXPOSURE_AUTO;
    c.value = cand;
    if (ioctl(fd, VIDIOC_S_CTRL, &c) != 0) continue;
    v4l2_queryctrl q2 = {};
    q2.id = V4L2_CID_EXPOSURE_ABSOLUTE;
    if (ioctl(fd, VIDIOC_QUERYCTRL, &q2) != 0) continue;
    if (q2.flags & V4L2_CTRL_FLAG_INACTIVE) continue;   // 这个模式下曝光时间仍然只读
    m_ae_manual_mode = cand;
    return cand;
  }

  if (have_orig) {
    v4l2_control r = {};
    r.id = V4L2_CID_EXPOSURE_AUTO;
    r.value = orig.value;
    ioctl(fd, VIDIOC_S_CTRL, &r);
  }
  return -1;
}

// 手动调节 (CameraParamEnable + CameraParamEnableMain/Wide) 下发 params。
// 曝光锁定 (CameraExposureLock) 已移除: 台架实测 (query_ae 台架 B) 表明 678 双摄
// 并发共用一个 UVC 控制器时, 锁算出的 45ms 长曝光把 wide 掉帧从 0% 推到 4.16%;
// 关锁用短曝光 (156=15.6ms) 两路 0 掉帧。"帧周期 90%" 这个 margin 假设在双摄
// 场景不成立, 与其留一个会放大掉帧的开关, 不如删掉。老 params 里残留的
// CameraExposureLock 读到也忽略, 不再有任何行为。
void camera::apply_param_controls(int fd) {
  Params params;
  const bool manual = manual_params_enabled(params);
  if (!manual) return;

  // 想写曝光时间就得先把 auto_exposure 切到能让它可写的模式:
  // 相机在 mode 3 时 exposure_time_absolute 是 inactive, 写它返回 EACCES
  if (!params.get("CameraExposureTime" + m_param_suffix).empty()) pick_exposure_mode(fd);
  for (const auto &m : CAM_CTRL_MAP) {
    const std::string key = std::string(m.param) + m_param_suffix;
    const std::string raw = params.get(key);
    if (raw.empty()) continue;
    set_v4l2_ctrl(fd, params, m.id, key, atoi(raw.c_str()), nullptr);
  }
}

bool camera::set_exposure(int fd, int value) {
    v4l2_control ctrl = {};
    // 注意是 V4L2_CID_EXPOSURE_AUTO (控制 ID), 不是 V4L2_EXPOSURE_AUTO (取值常量)
    ctrl.id = V4L2_CID_EXPOSURE_AUTO;
    ctrl.value = V4L2_EXPOSURE_MANUAL;
    if (ioctl(fd, VIDIOC_S_CTRL, &ctrl) == -1) {
        std::cerr << "Failed to set exposure" << std::endl;
//        return false;
    }

    ctrl.id = V4L2_CID_EXPOSURE_ABSOLUTE;
    ctrl.value = value;
    if (ioctl(fd, VIDIOC_S_CTRL, &ctrl) == -1){
        std::cerr << "Failed to set exposure time" << std::endl;
        return false;
    }

    ctrl.id = V4L2_CID_GAIN;
    ctrl.value = 64;
    if (ioctl(fd, VIDIOC_S_CTRL, &ctrl) == -1){
        std::cerr << "Failed to set gain" << std::endl;
        return false;
    }

    return true;
}

// init buffer
bool camera::init_buffer(int fd) {
    if (!init_mmap(fd, m_buffers, m_buffer_sizes)) {
        close(fd);
        return false;
    }
    return true;
}

// init mmap
bool camera::init_mmap(int fd, std::vector<void*>& buffers, std::vector<size_t>& buffer_sizes) {
    v4l2_requestbuffers req = {};
    req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    req.memory = V4L2_MEMORY_MMAP;
    req.count = 4;

    if (ioctl(fd, VIDIOC_REQBUFS, &req) == -1) {
        std::cerr << "Failed to request buff" << std::endl;
        return false;
    }
    // The driver may grant fewer buffers than requested; never queue more than that.
    m_buf_count = req.count;

    buffers.resize(req.count);
    buffer_sizes.resize(req.count);

    for (size_t i = 0; i < req.count; ++i) {
        v4l2_buffer buf = {};
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = i;

        if (ioctl(fd, VIDIOC_QUERYBUF, &buf) == -1) {
            std::cerr << "Query buffer failed." << std::endl;
            return false;
        }

        buffers[i] = mmap(NULL, buf.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, buf.m.offset);
        if (buffers[i] == MAP_FAILED) {
            std::cerr << "map buffer failed." << std::endl;
            return false;
        }
        buffer_sizes[i] = buf.length;
    }
    return true;
}

// start capture
bool camera::start_capture(int fd) {
    for (size_t i = 0; i < m_buf_count; ++i) {
        v4l2_buffer buf = {};
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = i;
        if (ioctl(fd, VIDIOC_QBUF, &buf) == -1) {
            std::cerr << "Queue buffer failed." << std::endl;
            return false;
        }
    }
    v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (ioctl(fd, VIDIOC_STREAMON, &type) == -1) {
        std::cerr << "capture failed." << std::endl;
        return false;
    }
    return true;
}

bool camera::read_frame(std::vector<void*>& buffers, std::vector<size_t>& buffer_sizes, void*& out_data, size_t& out_size) {
    v4l2_buffer buf = {};
    buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    buf.memory = V4L2_MEMORY_MMAP;
    if (ioctl(m_fd, VIDIOC_DQBUF, &buf) == -1) {
        std::cerr << "Dequeue buffer failed. " << m_fd << std::endl;
        usleep(10);
        return false;
    }
    out_data = buffers[buf.index];
    out_size = buf.bytesused;
    if (ioctl(m_fd, VIDIOC_QBUF, &buf) == -1) {
        std::cerr << "Failed to requeue the buffer." << std::endl;
        return false;
    }

    return true;
}

// Repack tightly packed NV12 (width*height*3/2, what V4L2 decoders give us)
// into the Venus-padded layout openpilot consumers expect: Y rows are `stride`
// apart and the UV plane starts at stride*y_height. The crop window is taken out
// of the source frame while repacking, so cropping and padding stay one pass.
static void nv12_packed_to_aligned(const uint8_t *src, int src_w, int src_h,
                                   int crop_x, int crop_y, int crop_w, int crop_h,
                                   uint8_t *dst, size_t stride, size_t y_height) {
  const uint8_t *src_y = src + (size_t)crop_y * src_w + crop_x;
  const uint8_t *src_uv = src + (size_t)src_w * (size_t)src_h + (size_t)(crop_y / 2) * src_w + crop_x;
  uint8_t *dst_y = dst;
  uint8_t *dst_uv = dst + stride * y_height;
  for (int r = 0; r < crop_h; ++r) {
    memcpy(dst_y + (size_t)r * stride, src_y + (size_t)r * src_w, crop_w);
  }
  for (int r = 0; r < crop_h / 2; ++r) {
    memcpy(dst_uv + (size_t)r * stride, src_uv + (size_t)r * src_w, crop_w);
  }
}

// Decide how the mode the device granted becomes the frame openpilot assumes, and say
// what that did to the picture. Called once after S_FMT; every frame then follows the
// same plan (normalize_frame recomputes it from the frame it is actually holding, so a
// device that changes size mid-stream still lands on the right geometry).
void camera::plan_publish_geometry(int cap_w, int cap_h) {
  m_cap_width = cap_w > 0 ? cap_w : m_width;
  m_cap_height = cap_h > 0 ? cap_h : m_height;

  const CropRect crop = crop_for(m_cap_width, m_cap_height, m_pub_width, m_pub_height);
  const bool cropped = crop.w != m_cap_width || crop.h != m_cap_height;
  const bool rescaled = crop.w != m_pub_width || crop.h != m_pub_height;
  std::cout << "[CAM] " << m_type << " capture " << m_cap_width << "x" << m_cap_height
            << " -> frame " << m_pub_width << "x" << m_pub_height
            << (cropped ? " (centre crop " : " (")
            << crop.w << "x" << crop.h;
  if (cropped) std::cout << " @" << crop.x << "," << crop.y << ")";
  if (rescaled) {
    std::cout << (crop.w > m_pub_width ? " + downscale" : " + upscale");
  }
  if (m_cap_width != m_width || m_cap_height != m_height) {
    std::cout << " [requested " << m_width << "x" << m_height << "]";
  }
  std::cout << std::endl;
}

void camera::normalize_frame(const uint8_t *src, int src_w, int src_h,
                             uint8_t *dst, size_t stride, size_t y_height) {
  if (src_w <= 0 || src_h <= 0 || m_pub_width <= 0 || m_pub_height <= 0) return;

  const CropRect crop = crop_for(src_w, src_h, m_pub_width, m_pub_height);
  if (crop.w == m_pub_width && crop.h == m_pub_height) {
    // Already the right aspect at the right size: crop into place, no resampling.
    nv12_packed_to_aligned(src, src_w, src_h, crop.x, crop.y, crop.w, crop.h, dst, stride, y_height);
    return;
  }

  // Otherwise crop first and resample the crop to the assumed size. swscale takes the
  // crop straight out of the packed frame -- the crop is only an offset plus a narrower
  // window against the full row stride -- so nothing is copied twice.
  if (m_sws == nullptr || m_sws_crop_w != crop.w || m_sws_crop_h != crop.h || m_sws_src_w != src_w) {
    if (m_sws) sws_freeContext(static_cast<struct SwsContext *>(m_sws));
    // Area averaging keeps a downscale from aliasing; bilinear is the better trade when
    // a small sensor mode has to be blown up to the assumed size.
    const int flags = (crop.w >= m_pub_width) ? SWS_AREA : SWS_BILINEAR;
    m_sws = sws_getContext(crop.w, crop.h, AV_PIX_FMT_NV12,
                           m_pub_width, m_pub_height, AV_PIX_FMT_YUV420P, flags, NULL, NULL, NULL);
    m_sws_crop_w = crop.w;
    m_sws_crop_h = crop.h;
    m_sws_src_w = src_w;
    m_i420_buf.resize((size_t)m_pub_width * m_pub_height * 3 / 2);
    if (m_sws == nullptr) {
      std::cerr << "[CAM] " << m_type << " could not resample " << crop.w << "x" << crop.h
                << " to " << m_pub_width << "x" << m_pub_height << std::endl;
      return;
    }
  }

  uint8_t *iy = m_i420_buf.data();
  uint8_t *iu = iy + (size_t)m_pub_width * m_pub_height;
  uint8_t *iv = iu + (size_t)(m_pub_width / 2) * (m_pub_height / 2);
  const uint8_t *slices[2] = {src + (size_t)crop.y * src_w + crop.x,
                              src + (size_t)src_w * src_h + (size_t)(crop.y / 2) * src_w + crop.x};
  const int src_stride[2] = {src_w, src_w};
  uint8_t *dst_planes[3] = {iy, iu, iv};
  const int dst_stride[3] = {m_pub_width, m_pub_width / 2, m_pub_width / 2};
  if (sws_scale(static_cast<struct SwsContext *>(m_sws), slices, src_stride, 0, crop.h,
                dst_planes, dst_stride) < 0) {
    std::cerr << "[CAM] " << m_type << " resample failed: " << std::endl;
    return;
  }

  // Semi-planar out, straight into the padded VisionIPC layout.
  yuv::i420_to_nv12(iy, m_pub_width, iu, m_pub_width / 2, iv, m_pub_width / 2,
                    dst, (int)stride, dst + stride * y_height, (int)stride,
                    m_pub_width, m_pub_height);
}

// reading loop from camera
void camera::reading_loop(int fd) {
    auto start = nanos_since_boot();
    int count = 0;
    int count_empty = 0;
    if (!m_use_yuyv) {
        m_jpeg_handle = tjInitDecompress();
    }

    // Same geometry as camerad.cc allocates and modeld's nv12_info expects -- that is
    // the *publish* geometry (what the webcam mode was normalised to), not the mode the
    // device was asked for.
    const size_t pub_stride = (size_t)((m_pub_width + 127) / 128) * 128;
    const size_t pub_y_height = (size_t)((m_pub_height + 31) / 32) * 32;
    const size_t pub_uv_height = (size_t)(((m_pub_height / 2) + 15) / 16) * 16;
    const size_t aligned_size = pub_stride * (pub_y_height + pub_uv_height);
    m_yuv_data.resize(aligned_size);

    // Scratch for the frame as the device delivers it. Sized from what the capture
    // actually produces: V4L2 answers S_FMT with the nearest mode it has, and an MJPEG
    // frame carries its own size in its header.
    std::vector<uint8_t> yuv420_data;
    std::vector<uint8_t> nv12_data;
    auto ensure_scratch = [&yuv420_data, &nv12_data](int w, int h) {
      const size_t yz = (size_t)w * (size_t)h;
      // turbojpeg's planar output wants 2 bytes/px (4:2:2 has full-height chroma).
      if (yuv420_data.size() < yz * 2) yuv420_data.resize(yz * 2);
      if (nv12_data.size() < yz + yz / 2) nv12_data.resize(yz + yz / 2);
    };
    ensure_scratch(m_cap_width, m_cap_height);

    int logged_src_w = 0, logged_src_h = 0;

    while (!m_do_exit) {
        void* mjpeg_data = nullptr;
        size_t mjpeg_size = 0;

        if (!read_frame(m_buffers, m_buffer_sizes, mjpeg_data, mjpeg_size)) {
            continue;
        }

        auto frame_sof = nanos_since_boot();
        int yuv_width, yuv_height;

        bool conv_ok;
        if (m_use_yuyv) {
            conv_ok = yuyv_to_nv12(mjpeg_data, nv12_data, yuv_width, yuv_height);
        } else {
            // Some cameras answer S_FMT with one mode and deliver frames of another
            // size, so read the header before decoding: the scratch above has to be
            // big enough for what decode_jpeg is about to write into it.
            int jpeg_w = 0, jpeg_h = 0, jpeg_subsamp = 0;
            if (tjDecompressHeader2(m_jpeg_handle, (unsigned char *)mjpeg_data, mjpeg_size,
                                    &jpeg_w, &jpeg_h, &jpeg_subsamp) >= 0 && jpeg_w > 0 && jpeg_h > 0) {
                ensure_scratch(jpeg_w, jpeg_h);
            }
            conv_ok = decode_jpeg(mjpeg_data, mjpeg_size, yuv420_data, nv12_data, yuv_width, yuv_height, m_jpeg_handle);
        }

        if (!conv_ok) {
            std::cerr << "convert frame failed." << std::endl;
            count_empty++;
            printf("%s count empty=%d mjpeg_size=%ld \n", m_type.c_str(), count_empty, mjpeg_size);
            if (count_empty > 30) {
                exit(-2);
            }

            continue;
        }
        count_empty = 0;

        if (yuv_width != logged_src_w || yuv_height != logged_src_h) {
            std::cout << "[CAM] " << m_type << " capture " << yuv_width << "x" << yuv_height
                      << " -> frame " << m_pub_width << "x" << m_pub_height << std::endl;
            logged_src_w = yuv_width;
            logged_src_h = yuv_height;
        }

        // update m_yuv_data
        {
            std::lock_guard<std::mutex> lk(m_mutex);
            m_frame_sof = frame_sof;
            if (aligned_size != m_yuv_data.size())
            {
                std::cerr << "m_yuv_data.resize. " << std::endl;
                m_yuv_data.resize(aligned_size);
            }

            normalize_frame(nv12_data.data(), yuv_width, yuv_height,
                            m_yuv_data.data(), pub_stride, pub_y_height);

            m_frame_eof = nanos_since_boot();
            m_seq++;  // 帧序号: send_yuv 靠它判断是否有比上次发布更新的帧
        }

        count ++;
        auto tm = nanos_since_boot() - start;
        if (tm/(1000*1000) >= 1000) {
            printf("%s fps = %d\n", m_type.c_str(), count);
            m_measured_fps = count * (1e9 / (double)tm);
            // 每秒读一次 AE: 曝光/增益/协商帧率, 和上面的实测帧率对一起看
            query_ae(m_fd, nv12_data, yuv_width, yuv_height);
            count = 0;
            start = nanos_since_boot();
        }

        if (m_output_prefix != "" && !m_use_yuyv) {
            std::vector<uint8_t> mjpeg_data_copy(mjpeg_size);
            memcpy(mjpeg_data_copy.data(), mjpeg_data, mjpeg_size);
            m_frame_queue.push(std::move(mjpeg_data_copy));
        }

        usleep(100);
    }
}

// 本路是否有一帧比上次发布的更新 (capture 线程出新帧了)。
// 用与 send_yuv 相同的 m_seq/m_last_pub_seq 判定, 但**不消费**它 ——
// 真正的消费仍发生在 send_yuv 里。锁步用它决定"本路本轮能不能 arrive"。
bool camera::has_new_frame() {
  std::lock_guard<std::mutex> lk(m_mutex);
  return m_seq != m_last_pub_seq;
}

// 供 camerad 注入锁步同步实例
void camera::set_frame_sync(std::shared_ptr<FrameSync> fs) {
  m_frame_sync = std::move(fs);
}

// 向共享 barrier 报到。没注入 sync (单路) 时自增一个本地 id 直接返回。
uint32_t camera::frame_sync_arrive(std::chrono::milliseconds timeout) {
  if (!m_frame_sync) return m_local_frame_id++;
  return m_frame_sync->arrive(timeout);
}

// Send yuv。返回是否真的发布了一帧 (有新帧)。锁步发布线程据此记账。
bool camera::send_yuv(uint32_t frame_id, VisionIpcServer &vipc_server) {
  auto cur_yuv_buf = vipc_server.get_buffer(m_type_vision);
  cur_yuv_buf->set_frame_id(frame_id);

  uint64_t snap_eof = 0;
  uint64_t snap_seq = 0;
  {
    static int count_err = 0;
    std::lock_guard<std::mutex> lk(m_mutex);
    // 60fps 丢旧保新 (与 Python webcamerad 同构): 锁内取 capture 线程的
    // 真实 EOF 时钟与帧序号快照。**只发布比上次更新的帧**: capture 没出新帧
    // (相机掉帧/被 AE 丢帧) 时直接跳过本轮, 不重复发布旧画面 —— 这保证
    // modeld 侧 conflate 永远读到新帧、下游看到的 timestampEof 不会因重复
    // 发布而停滞。
    snap_eof = m_frame_eof;
    snap_seq = m_seq;
    if (snap_seq == m_last_pub_seq) {
      // 无新帧 (capture 落后于发布节奏), 跳过本轮。
      return false;
    }
    if (!m_yuv_data.empty()) {
        memcpy(cur_yuv_buf->addr, m_yuv_data.data(), m_yuv_data.size());
        count_err = 0;
    } else {
        std::cerr << "Error: send_yuv, m_yuv_data.empty() " << m_type << std::endl;
        count_err++;
        if (count_err > 30)
          exit(-2);
        return false;
    }
    m_last_pub_seq = snap_seq;
  }

  // 与 python webcamerad 保持一致: 用 frame_id 派生统一时间戳,
  // 避免各相机线程 nanos_since_boot() 基准不一致导致 modeld 帧同步死等
  // (60fps 支持后仍保留该语义: sof 仍由 frame_id 派生, 与发布节奏对齐)
  auto timestamp_sof = (uint64_t)frame_id * 50000000ULL; // 50ms/frame in ns
  VisionIpcBufExtra extra = {frame_id, timestamp_sof, snap_eof, true};
  vipc_server.send(cur_yuv_buf, &extra, false);

  MessageBuilder msg;
  // AE 遥测: 复用 FrameData 已有字段, 不改 schema。integLines 这里放的是
  // EXPOSURE_ABSOLUTE (100us 单位), 配合 measuredGreyFraction 就能在 rlog 里
  // 把"掉帧"和"夜间曝光顶到帧周期上限"直接对齐。
  auto fill_ae = [&](auto &cam_s) {
    if (m_ae_exposure >= 0) cam_s.setIntegLines(m_ae_exposure);
    if (m_ae_gain >= 0) cam_s.setGain((float)m_ae_gain);
    if (m_ae_exposure >= 0 && m_ae_exp_max > m_ae_exp_min) {
      cam_s.setExposureValPercent(100.0f * (m_ae_exposure - m_ae_exp_min) / (m_ae_exp_max - m_ae_exp_min));
    }
    if (m_y_avg >= 0) cam_s.setMeasuredGreyFraction((float)(m_y_avg / 255.0));
  };

  if (VISION_STREAM_NARROW_ROAD == m_type_vision) {
    auto cam_s = msg.initEvent().initNarrowRoadCameraState();
    cam_s.setFrameId(frame_id);
    // 真实时钟 (CLOCK_MONOTONIC 纳秒): 下游用它判断画面新鲜度;
    // sof = eof - 相机周期。
    if (snap_eof > 0) {
      cam_s.setTimestampEof(snap_eof);
      cam_s.setTimestampSof(snap_eof - (uint64_t)(1e9 / std::max(m_fps, 1)));
    }
    fill_ae(cam_s);
    std::vector<float> data = {1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0};
    cam_s.setTransform(kj::ArrayPtr<const float>(data.data(), data.size()));
  } else if (VISION_STREAM_WIDE_ROAD == m_type_vision) {
    auto cam_s = msg.initEvent().initWideRoadCameraState();
    cam_s.setFrameId(frame_id);
    if (snap_eof > 0) {
      cam_s.setTimestampEof(snap_eof);
      cam_s.setTimestampSof(snap_eof - (uint64_t)(1e9 / std::max(m_fps, 1)));
    }
    fill_ae(cam_s);
    std::vector<float> data = {1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0};
    cam_s.setTransform(kj::ArrayPtr<const float>(data.data(), data.size()));
  }else {
    auto cam_s = msg.initEvent().initCabinCameraState();
    cam_s.setFrameId(frame_id);
    fill_ae(cam_s);
    std::vector<float> data = {1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0};
    cam_s.setTransform(kj::ArrayPtr<const float>(data.data(), data.size()));
  }

  assert(m_pm != NULL);
  m_pm->send(m_type.c_str(), msg);
  return true;
}

void camera::saving_loop() {
    if (m_output_prefix == "") {
        return;
    }

    auto last_switch_time = std::chrono::steady_clock::now();
    int frame_count = 0;

    AVFormatContext* fmt_ctx = nullptr;
    AVPacket* pkt = nullptr;
    AVStream* stream = nullptr;
    AVCodecContext* codec_ctx = nullptr;

    // Initialize FFmpeg
    auto init_ffmpeg = [&](const std::string& filename) {
        // Clean up existing context
        if (fmt_ctx) {
            av_write_trailer(fmt_ctx);
            avio_closep(&fmt_ctx->pb);
            avformat_free_context(fmt_ctx);
            fmt_ctx = nullptr;
        }
        if (codec_ctx) {
            avcodec_free_context(&codec_ctx);
        }

        // Create output format context (using MP4 container)
        if (avformat_alloc_output_context2(&fmt_ctx, nullptr, "mp4", filename.c_str()) < 0) {
            std::cerr << "Failed to create " << filename << " file" << std::endl;
            return false;
        }

        // Find MJPEG encoder
        const AVCodec* codec = avcodec_find_encoder(AV_CODEC_ID_MJPEG);
        if (!codec) {
            std::cerr << "MJPEG encoder not found" << std::endl;
            return false;
        }

        // Create stream
        stream = avformat_new_stream(fmt_ctx, nullptr);
        if (!stream) {
            std::cerr << "Failed to create stream" << std::endl;
            return false;
        }

        // Create codec context
        codec_ctx = avcodec_alloc_context3(codec);
        if (!codec_ctx) {
            std::cerr << "Failed to allocate codec context" << std::endl;
            return false;
        }

        // Configure codec parameters. The recorded frames are the raw MJPEG frames off
        // the device, so the stream header has to carry the mode it granted us.
        codec_ctx->width = m_cap_width;
        codec_ctx->height = m_cap_height;
        codec_ctx->time_base = {1, 30}; // 30 FPS
        codec_ctx->pix_fmt = AV_PIX_FMT_YUVJ420P; // MJPEG uses YUVJ420P
        codec_ctx->framerate = {30, 1}; // Explicitly set framerate

        // Set JPEG quality
        AVDictionary* opts = nullptr;
        av_dict_set(&opts, "q:v", "1", 0); // JPEG quality (1-31, 5 is high compression with good quality)

        // Open encoder
        if (avcodec_open2(codec_ctx, codec, &opts) < 0) {
            std::cerr << "Failed to open MJPEG encoder" << std::endl;
            av_dict_free(&opts);
            avcodec_free_context(&codec_ctx);
            return false;
        }
        av_dict_free(&opts);

        // Set stream parameters
        stream->codecpar->codec_id = AV_CODEC_ID_MJPEG;
        stream->codecpar->codec_type = AVMEDIA_TYPE_VIDEO;
        stream->codecpar->width = m_cap_width;
        stream->codecpar->height = m_cap_height;
        stream->time_base = {1, 30};
        stream->r_frame_rate = {30, 1}; // Explicitly set stream framerate

        // Open output file
        if (avio_open(&fmt_ctx->pb, filename.c_str(), AVIO_FLAG_WRITE) < 0) {
            std::cerr << "Failed to create file " << filename << std::endl;
            avcodec_free_context(&codec_ctx);
            return false;
        }

        // Write file header
        if (avformat_write_header(fmt_ctx, nullptr) < 0) {
            std::cerr << "Failed to write header for " << filename << std::endl;
            avcodec_free_context(&codec_ctx);
            return false;
        }

        std::cout << "Successfully initialized FFmpeg for " << filename << std::endl;
        return true;
    };

    // Delete old video files
    auto manage_video_files = [&]() {
        const char* folder = m_output_prefix.c_str();
        DIR* dir = opendir(folder);
        if (!dir) {
            std::cerr << "Failed to open directory" << std::endl;
            return;
        }

        std::vector<std::pair<std::string, time_t>> files;
        struct dirent* entry;
        while ((entry = readdir(dir)) != nullptr) {
            std::string fname = entry->d_name;
            if (fname != "." && fname != "..") {
                std::string full_path = folder + fname;
                struct stat file_stat;
                if (stat(full_path.c_str(), &file_stat) != 0) {
                    std::cerr << "Failed to stat " << full_path << ": " << strerror(errno) << std::endl;
                    continue;
                }
                files.emplace_back(full_path, file_stat.st_mtime);
            }
        }
        closedir(dir);

        if (files.size() > COUNT_VIDEOS) {
            std::sort(files.begin(), files.end(),
              [](const auto& a, const auto& b) {
                  return a.second < b.second;
              });

            while (files.size() > COUNT_VIDEOS) {
                const std::string& oldest_file = files.front().first;
                if (remove(oldest_file.c_str()) == 0) {
                    std::cout << "Deleted old video file: " << oldest_file << std::endl;
                } else {
                    std::cerr << "Failed to delete " << oldest_file << ": " << strerror(errno) << std::endl;
                    auto ite = files.begin()+1;
                    if (files.end() != ite) {
                       remove(ite->first.c_str());
                       break;
                    }
                }
                files.erase(files.begin());
            }
        }
    };

    // Initialize packet
    pkt = av_packet_alloc();
    if (!pkt) {
        std::cerr << "Failed to allocate packet" << std::endl;
        return;
    }

    // Initialize video file
    auto now = std::chrono::system_clock::now();
    std::time_t tt = std::chrono::system_clock::to_time_t(now);
    std::tm* tm = std::localtime(&tt);
    char filename[50];
    snprintf(filename, sizeof(filename), "%s%s_%04d%02d%02d_%02d%02d.mp4",
             m_output_prefix.c_str(), m_type.c_str(), tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
             tm->tm_hour, tm->tm_min);
    if (!init_ffmpeg(filename)) {
        av_packet_free(&pkt);
        return;
    }

    // Start file management thread
    std::thread file_manager([&]() {
        while (!m_do_exit) {
            manage_video_files();
            std::this_thread::sleep_for(std::chrono::seconds(10)); // Run every 10 seconds
        }
    });
    file_manager.detach();

    const std::chrono::milliseconds frame_duration(1000 / 30); // 30 FPS
    auto next_frame_time = std::chrono::steady_clock::now();

    while (!m_do_exit) {
        // Fetch MJPEG data
        std::vector<uint8_t> mjpeg_data_copy;
        if (!m_frame_queue.pop(mjpeg_data_copy)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            continue;
        }

        auto current_time = std::chrono::steady_clock::now();
        auto elapsed = std::chrono::duration_cast<std::chrono::seconds>(current_time - last_switch_time).count();
        if (elapsed >= 60) {
            if (frame_count % 30 == 0) { // Log every second
                std::cout << "After " << frame_count << " frames, creating new video" << std::endl;
            }
            now = std::chrono::system_clock::now();
            tt = std::chrono::system_clock::to_time_t(now);
            tm = std::localtime(&tt);
            snprintf(filename, sizeof(filename), "%s%s_%04d%02d%02d_%02d%02d.mp4",
                     m_output_prefix.c_str(), m_type.c_str(), tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
                     tm->tm_hour, tm->tm_min);
            if (!init_ffmpeg(filename)) {
                break;
            }
            last_switch_time = current_time;
            frame_count = 0;
        }

        // Write MJPEG frame
        av_packet_unref(pkt);
        pkt->data = mjpeg_data_copy.data();
        pkt->size = mjpeg_data_copy.size();
        pkt->stream_index = stream->index;
        pkt->pts = av_rescale_q(frame_count, {1, 30}, stream->time_base);
        pkt->dts = pkt->pts;

        if (av_interleaved_write_frame(fmt_ctx, pkt) < 0) {
            std::cerr << "Failed to write frame" << std::endl;
            break;
        }
        frame_count++;

        next_frame_time += frame_duration;
        std::this_thread::sleep_until(next_frame_time);
    }

    // Clean up resources
    av_write_trailer(fmt_ctx);
    av_packet_free(&pkt);
    avio_closep(&fmt_ctx->pb);
    avcodec_free_context(&codec_ctx);
    avformat_free_context(fmt_ctx);
}

// close camera
void camera::close_camera() {
    v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    ioctl(m_fd, VIDIOC_STREAMOFF, &type);
    for (size_t i = 0; i < m_buffers.size(); ++i) {
        munmap(m_buffers[i], m_buffer_sizes[i]);
    }

    close(m_fd);
}

bool camera::supports_framerate(int fd, uint32_t pixel_format, int w, int h, double min_fps) {
    // Walk VIDIOC_ENUM_FRAMEINTERVALS to find the highest fps the device
    // advertises for this pixel format at this resolution. Pure capability
    // query — no streaming, no warm-up, completes in <1ms.
    double max_fps = 0.0;
    for (int index = 0; index < 64; ++index) {
        struct v4l2_frmivalenum frmival = {};
        frmival.index = index;
        frmival.pixel_format = pixel_format;
        frmival.width = w;
        frmival.height = h;

        if (ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, &frmival) != 0) {
            if (index == 0) {
                // Driver doesn't report frame intervals; fall back to allowing YUYV.
                std::cout << "[CAM] " << m_type << " no frame-interval info (ENUM_FRAMEINTERVALS unsupported)" << std::endl;
                return true;
            }
            break;
        }

        double fps = 0.0;
        switch (frmival.type) {
            case V4L2_FRMIVAL_TYPE_DISCRETE:
                fps = frmival.discrete.denominator / (double)frmival.discrete.numerator;
                break;
            case V4L2_FRMIVAL_TYPE_STEPWISE:
            case V4L2_FRMIVAL_TYPE_CONTINUOUS:
                fps = frmival.stepwise.max.denominator / (double)frmival.stepwise.max.numerator;
                break;
            default:
                break;
        }
        if (fps > max_fps) max_fps = fps;
        if (frmival.type == V4L2_FRMIVAL_TYPE_CONTINUOUS) break;  // range described by one entry
    }

    printf("[CAM] %s advertised max %.1f fps for format %u at %dx%d\n",
           m_type.c_str(), max_fps, pixel_format, w, h);
    // ~min_fps target: allow a 10% tolerance so a borderline 20.0fps stream isn't rejected.
    return max_fps >= min_fps * 0.9;
}

bool camera::init_cam() {
  int fd = open_camera(m_device);
    if (fd < 0) {
        return false;
    }

    // Auto-fallback: if the device doesn't advertise ~min_fps for YUYV at this
    // resolution (e.g. 4K YUYV tops out at 15fps), go straight to MJPEG.
    // Pure capability query (ENUM_FRAMEINTERVALS) — decided BEFORE setting the
    // format, so a YUYV stream is never opened when it can't be sustained
    // (dual-cam USB2 isochronous bandwidth would make the second open fail).
    if (m_use_yuyv) {
        double min_fps = 20.0;
        const char* min_fps_env = getenv("CAM_PIX_FMT_MIN_FPS");
        if (min_fps_env) {
            min_fps = atof(min_fps_env);
        }
        if (!supports_framerate(fd, V4L2_PIX_FMT_YUYV, m_width, m_height, min_fps)) {
            std::cout << "[CAM] " << m_type << " YUYV max fps < " << min_fps << " at "
                      << m_width << "x" << m_height << ", falling back to MJPEG" << std::endl;
            m_use_yuyv = false;
        }
    }

    uint32_t pix_fmt = m_use_yuyv ? V4L2_PIX_FMT_YUYV : V4L2_PIX_FMT_MJPEG;
    if (!set_camera_format(fd, m_width, m_height, pix_fmt)) {
        close_camera();
        return false;
    }

    // Now that the device has told us the mode it granted, work out the frame we hand
    // to openpilot (crop + resample to the geometry its consumers assume).
    plan_publish_geometry(m_cap_width, m_cap_height);

    // 先把 params 回填成这台相机自己的当前值, 再下发 —— 顺序反了就会把上一台
    // 相机的参数打到新相机上 (全白/全黑)。
    seed_param_defaults(fd);

    // UI 上的帧率 (标签里标了"需重启生效"): 开关打开时用 params 的值, 否则用 env/默认值
    {
        Params params;
        const std::string en = "CameraParamEnable" + (m_param_suffix.empty() ? "Main" : m_param_suffix);
        if (params.getBool("CameraParamEnable") && params.getBool(en)) {
            const std::string raw = params.get("CameraFramerate" + m_param_suffix);
            if (!raw.empty()) {
                const int want = atoi(raw.c_str());
                if (want >= 1 && want != m_fps) {
                    std::cout << "[CAM] " << m_type << " framerate from params: " << m_fps << " -> " << want << std::endl;
                    m_fps = want;
                }
            }
        }
    }

    if (!set_frame_rate(fd, m_fps)) {
        close_camera();
        return false;
    }

    apply_param_controls(fd);

    if (!init_buffer(fd)) {
        close_camera();
        return false;
    }

    if (!start_capture(fd)) {
        close_camera();
        return false;
    }

    return true;
}

bool camera::run() {
    init_cam();

    // reading_loop
    std::vector<std::thread> threads;
    threads.emplace_back(&camera::reading_loop, this, std::ref(m_fd));
    threads.emplace_back(&camera::saving_loop, this);
    // UI 上改相机参数后不用重启相机进程: 每 2s 比对一次 params 并下发 (只下发变化项)
    {
        Params p0;
        m_manual_was_enabled = manual_params_enabled(p0);
    }
    threads.emplace_back([this]() {
        Params params;
        while (!m_do_exit) {
            std::this_thread::sleep_for(std::chrono::seconds(2));
            if (m_do_exit || m_fd < 0) break;
            // 手动调节从"开"切到"关": 手动设过的数据作废, params 回到相机当前值,
            // 下次打开手动就从默认值开始
            const bool manual = manual_params_enabled(params);
            if (m_manual_was_enabled && !manual) {
                std::cout << "[CAM] " << m_type << " manual params off -> restoring device values" << std::endl;
                m_last_ctrl_val.clear();
                seed_param_defaults(m_fd);
            }
            m_manual_was_enabled = manual;
            apply_param_controls(m_fd);
        }
    });
    for (auto& t : threads) {
      t.detach();
    }

    return true;
}

double camera::calculate_y_average (std::vector<uint8_t> &yuv_data, int width, int height) {
    const uint8_t * y_ptr = yuv_data.data();
    int y_size = width*height;
    double sum = 0.0;
    for (int i=0; i < y_size; i+=5) {
        sum += y_ptr[i];
        sum += y_ptr[i+1];
        sum += y_ptr[i+2];
        sum += y_ptr[i+3];
        sum += y_ptr[i+4];
    }

    return sum/y_size;
}

// 读相机 AE 状态。夜间自动曝光把曝光时间拉到一个帧周期以上时, UVC sensor
// 只能按整帧降速 (20fps -> 10fps -> 6.7fps), 现象就是 frameId 跳号 + 间隔
// 呈帧周期整数倍。这里把曝光/增益/协商帧率/画面亮度读出来, 既打日志也发布
// 到 FrameData 已有的 integLines/gain/exposureValPercent/measuredGreyFraction,
// 让 rlog 里可以直接把"掉帧"和"曝光顶到上限"对齐。
void camera::query_ae(int fd, std::vector<uint8_t> &nv12, int width, int height) {
  v4l2_control ctrl = {};

  ctrl.id = V4L2_CID_EXPOSURE_AUTO;
  m_ae_mode = (ioctl(fd, VIDIOC_G_CTRL, &ctrl) == 0) ? ctrl.value : -1;

  ctrl.id = V4L2_CID_EXPOSURE_ABSOLUTE;
  m_ae_exposure = (ioctl(fd, VIDIOC_G_CTRL, &ctrl) == 0) ? ctrl.value : -1;

  if (m_ae_exp_max == 0) {
    v4l2_queryctrl q = {};
    q.id = V4L2_CID_EXPOSURE_ABSOLUTE;
    if (ioctl(fd, VIDIOC_QUERYCTRL, &q) == 0) {
      m_ae_exp_min = q.minimum;
      m_ae_exp_max = q.maximum;
    }
  }

  ctrl.id = V4L2_CID_GAIN;
  m_ae_gain = (ioctl(fd, VIDIOC_G_CTRL, &ctrl) == 0) ? ctrl.value : -1;

  v4l2_streamparm parm = {};
  parm.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  if (ioctl(fd, VIDIOC_G_PARM, &parm) == 0 && parm.parm.capture.timeperframe.numerator > 0) {
    m_ae_real_fps = (double)parm.parm.capture.timeperframe.denominator /
                    parm.parm.capture.timeperframe.numerator;
  }

  m_y_avg = calculate_y_average(nv12, width, height);

  // EXPOSURE_ABSOLUTE 单位是 100us。
  //
  // ── 台架 A: LRCP imx577 (uvcvideo), 请求帧率 x 曝光矩阵 ──────────────────
  //   请求 20fps (周期 50ms) : 曝光 10/30/50/100ms -> 19.09/19.09/19.09/18.73 fps
  //                            亮度 5.2/19.7/81.7/100.6  -> 曝光真能超过帧周期
  //   请求 30fps (周期 33ms) : 曝光 10/30/50/100ms -> 28.71/28.71/23.56/18.91 fps
  //                            -> 曝光超过帧周期就开始用帧率换曝光, 这档最差
  //   请求 60fps (周期 16.7ms): 曝光 10/30/50/100ms -> 60.00/59.88/59.88/59.88 fps
  //                            亮度 10.0/18.6/18.6/17.7 -> >=30ms 全平, 曝光被夹在帧周期
  //   577 结论: 60fps 档夹曝光不丢帧, 30fps 档丢帧, 20fps 档基本不丢;
  //   曝光实际天花板约 53ms。mode 3 (Aperture Priority) 下曝光停在最后写入值,
  //   没有可用 AE。测量坑: --set-fmt-video 会把帧率重置回 60, 必须
  //   set-fmt -> set-parm -> 起流; fps 读数 ~8s 才收敛, 短流均值全是爬坡假象。
  //
  // ── 台架 B: DECXIN imx678 (车上同款, uvcvideo) 10/9 复现 ────────────────
  //   单摄 20fps 长流 120s: 0 掉帧; Manual 可写/readback 精确/gain 恒 140;
  //   20fps 锁 95ms (远超帧周期) 依然 20.00fps -> 无 577 的 ~53ms 天花板。
  //   双摄并发 (road=video0 wide=video2 同一 UVC 控制器) 全管线 replay_lexus.sh,
  //   掉帧判据 = 发布间隔 >=75ms, 只改曝光一个变量的对照:
  //     曝光 156 (15.6ms): road 0.21%  wide 0.00%   <- 关锁基线
  //     曝光 450 (45.0ms): road 1.16%  wide 4.16%   <- 锁开 (0.9x 帧周期)
  //     再关锁 156:       road ~0%    wide 0.00%   <- 立刻干净
  //   678 结论: 长曝光 (>=45ms) 在双摄并发下显著推高掉帧, 且集中在 wide 路
  //   (同控制器带宽/中断竞争随曝光增大而恶化); 单摄时长曝光无害。
  //   今早车上 wide 掉 5.67% 时曝光=156 (低值), 与台架同曝基线 (0.00%) 差出
  //   的部分仍指向上车环境的 wide USB 链路 (待换口实验区分跟口还是跟模组)。
  //   黑圈: 该模组镜头像场不匹配, 画面 ~34% 暗区 -> 全屏灰度偏低 (台架 0.143
  //   vs road 0.609), AE 不迭代所以不会因此推长曝光; 未来锁曝光查表要按画面
  //   中心区域定目标亮度, 别用全屏平均。
  //
  // 所以"曝光超过帧周期就一定掉帧"不能一概而论: 577 看档位, 678 看并发路数。
  const double exp_ms = (m_ae_exposure > 0) ? m_ae_exposure * 0.1 : -1.0;
  const double period_ms = 1000.0 / std::max(m_fps, 1);
  const bool under = (m_measured_fps > 0 && m_ae_real_fps > 0 && (m_measured_fps + 1.0) < m_ae_real_fps);
  m_ae_low_streak = under ? m_ae_low_streak + 1 : 0;
  // 启动后第一个采样必然偏低 (解码器初始化、首帧), 连续两次以上才算真的欠帧
  if (m_ae_low_streak >= 2 && m_ae_low_streak % 3 == 2) {
    fprintf(stderr, "[AE] %s: negotiated %.1ffps but only delivering %.1ffps "
                    "(ae_mode=%d exposure=%d gain=%d y_avg=%.1f) - camera under-delivering\n",
            m_type.c_str(), m_ae_real_fps, m_measured_fps, m_ae_mode, m_ae_exposure, m_ae_gain, m_y_avg);
  } else if (!under && exp_ms > period_ms) {
    std::cout << "[AE] " << m_type << ": exposure_absolute=" << m_ae_exposure << " (" << exp_ms
              << "ms) > frame period " << period_ms << "ms, but still delivering "
              << m_measured_fps << "fps (negotiated " << m_ae_real_fps << "fps, ae_mode=" << m_ae_mode
              << ", gain=" << m_ae_gain << ", y_avg=" << m_y_avg
              << ") - this control does not gate frame timing on this device" << std::endl;
  }
}

void camera::adjust_exposure(int fd, int min, int max) {
    return;
    double y_avg = calculate_y_average(m_yuv_data, m_width, m_height);
    int step = 1;

    if (y_avg < 85.0) {
        m_current_exposure += step;
        if (m_current_exposure > max) {
            m_current_exposure -= step;
        }
        set_exposure(fd, m_current_exposure);
    } else if (y_avg > 150.0) {
        m_current_exposure -= step;
        if (m_current_exposure < min) {
            m_current_exposure += step;
        }
        set_exposure(fd, m_current_exposure);
    }
}
