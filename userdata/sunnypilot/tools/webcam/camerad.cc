#include "camera.h"
#include "camerad.h"

#include <vector>

#define USE_ROADCAMERASTATE
#define USE_WIDEROADCAMERASTATE
static int env_int(const char *key, int def) {
  const char *v = getenv(key); return v ? atoi(v) : def;
}
#define CAM_WIDTH env_int("ROAD_CAM_WIDTH", 1920)
#define CAM_HEIGHT env_int("ROAD_CAM_HEIGHT", 1080)
#define CAM_FPS env_int("ROAD_CAM_FRAMERATE", 20)

const char *PATH_VIDEOS = ""; // Save record videos.

int mac();

// 检查是否为视频设备文件
int is_video_device(const char *name) {
    return strncmp(name, "video", 5) == 0;
}

// 获取视频设备信息
const char * query_device(const char *device_path, char *result) {
    int fd = open(device_path, O_RDWR | O_NONBLOCK);
    if (fd < 0) {
        fprintf(stderr, "无法打开设备 %s: %s\n", device_path, strerror(errno));
        return "";
    }

    struct v4l2_capability cap;
    if (ioctl(fd, VIDIOC_QUERYCAP, &cap) < 0) {
        fprintf(stderr, "无法查询设备 %s 的能力: %s\n", device_path, strerror(errno));
        close(fd);
        return "";
    }
    close(fd);

    snprintf(result, 255, "%s", cap.bus_info);
    return (const char*)result;
}
/*
const char *get_device(const char *addr, char *device)
{
     DIR *dir;
    struct dirent *entry;
    char device_path[500] = {0};

    dir = opendir("/dev");
    if (!dir) {
        fprintf(stderr, "无法打开 /dev 目录: %s\n", strerror(errno));
        return "";
    }

    while ((entry = readdir(dir)) != NULL) {
        if (is_video_device(entry->d_name)) {
            if (strlen(entry->d_name) > (255 - 5)) {
                fprintf(stderr, "警告: 设备名 %s 过长，跳过\n", entry->d_name);
                continue;
            }

            static int falg = strlen("video");
            int n = atoi(&entry->d_name[falg]);
            // printf("device name:%s %d\n", entry->d_name, n);
            snprintf(device_path, sizeof(device_path), "/dev/%s", entry->d_name);
            char buf[256] = {0};
            query_device(device_path, buf);
            printf("%s\n", buf);

            if (0==strcmp(addr, buf) && n%2==0)
            {
                printf("ok\n");
                snprintf(device, 510, "%s", device_path);
                return (const char*)device;
            }

        }
    }

    closedir(dir);
    return "";
}
*/
void camerad::camera_runner() {
  VisionIpcServer vipc_server("camerad");

  // openpilot's modeld builds its warp around the Venus-padded NV12 layout
  // (stride/y_height/uv_height from nv12_info), not a tightly packed frame.
  // Allocate the VisionIPC buffers the same way and repack in camera.cc so the
  // producer matches what every consumer already expects.
  auto align_up = [](size_t v, size_t a) { return (v + a - 1) / a * a; };
  for (camera *cam : m_cameras) {
    // Publish geometry, not the webcam's mode: camera.cc centre-crops and resamples
    // whatever the device offered to the frame size openpilot's consumers are built
    // around, and that is the buffer every one of them gets handed.
    const size_t w = cam->pub_width();
    const size_t h = cam->pub_height();
    const size_t stride = align_up(w, 128);
    const size_t y_height = align_up(h, 32);
    const size_t uv_height = align_up(h / 2, 16);
    vipc_server.create_buffers_with_sizes(cam->get_stream_type(), 20, w, h,
                                          stride * (y_height + uv_height), stride, stride * y_height);
  }
  vipc_server.start_listener();

  // 锁步帧同步 (借自原版 openpilot): 双摄共用一个 FrameSync。发布不再由定时器
  // 单独推进, 改成"两路都抓到新帧"才凑齐一轮、领同一个 frame_id 同时发布。
  // 每路各跑一个发布线程, 在 barrier 处对齐 —— 与原版"每相机线程 read 后
  // wait_and_get_id" 同构。超时 = 帧周期, 防止一路卡死让另一路永久等待。
  const int n_cams = (int)m_cameras.size();
  const int fps = std::max(CAM_FPS, 1);
  auto frame_sync = std::make_shared<FrameSync>();
  frame_sync->num_cameras = n_cams;
  for (camera *cam : m_cameras) {
    cam->set_frame_sync(frame_sync);
  }
  const std::chrono::milliseconds lock_timeout(fps > 0 ? 1000 / fps : 50);
  std::cout << "[CAMERAD] frame lockstep sync across " << n_cams
            << " camera(s), per-round wait <= " << lock_timeout.count() << "ms" << std::endl;

  // 每路一个发布线程: 自旋等本路新帧 -> 到齐 barrier -> send_yuv(同一 id)。
  std::vector<std::thread> pub_threads;
  std::atomic<bool> stop_pub{false};
  for (camera *cam : m_cameras) {
    pub_threads.emplace_back([cam, frame_sync, lock_timeout, fps, &vipc_server, &stop_pub]() {
      RateKeeper rk(cam->type().c_str(), fps);
      while (!stop_pub) {
        // 本路没新帧就先等 capture 追上来 (短自旋), 有帧再进 barrier。
        if (!cam->has_new_frame()) {
          std::this_thread::sleep_for(std::chrono::milliseconds(2));
          continue;
        }
        // 到 barrier 报到, 等另一路。凑齐返回同一 id, 超时/退出返回 -1。
        uint32_t sid = cam->frame_sync_arrive(lock_timeout);
        if (sid == (uint32_t)-1) {
          // 本轮没凑齐 (另一路迟到/掉帧) -> 整轮不发布, 下一拍重来。
          // 与原版语义一致: wide 吞帧那一拍两路一起停, 不跳号。
          rk.keepTime();
          continue;
        }
        cam->send_yuv(sid + 1, vipc_server);
        rk.keepTime();
      }
    });
  }

  // 主循环等退出信号
  while (!m_do_exit) {
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
  }
  stop_pub = true;
  frame_sync->shutdown();
  for (auto &t : pub_threads) {
    if (t.joinable()) t.join();
  }
}

void camerad::run() {
  //if (mac() != 0) {
    // return;
  //}

  // 从环境变量读取摄像头设备路径:
  //   ROAD_CAM  / WIDE_CAM  -> "/dev/video<index>" (与 Python webcamerad 一致)
  //   ROAD_CAM_PATH / WIDE_CAM_PATH -> 绝对路径 (如 /dev/camera_road)
  // 未设置 WIDE_CAM/WIDE_CAM_PATH 时只启用 road 相机
  const char *road_cam_env = getenv("ROAD_CAM");
  const char *road_cam_path_env = getenv("ROAD_CAM_PATH");
  const char *wide_cam_env = getenv("WIDE_CAM");
  const char *wide_cam_path_env = getenv("WIDE_CAM_PATH");
  bool wide_enabled = (wide_cam_env && strlen(wide_cam_env) > 0) ||
                      (wide_cam_path_env && strlen(wide_cam_path_env) > 0);


#ifdef USE_ROADCAMERASTATE
  char device_path0[512] = {0};
#endif
#ifdef USE_WIDEROADCAMERASTATE
  char device_path1[512] = {0};
#endif
  //get_device("usb-0000:03:00.4-3", device_path0);
  // get_device("usb-0000:04:00.3-2", device_path0);
  //std::cout << device_path0 <<  std::endl;
  //get_device("usb-0000:03:00.3-4", device_path1);
  //std::cout << device_path1 <<  std::endl;

#ifdef USE_ROADCAMERASTATE
  if (road_cam_path_env && strlen(road_cam_path_env) > 0) {
    strncpy(device_path0, road_cam_path_env, sizeof(device_path0) - 1);
  } else if (road_cam_env && strlen(road_cam_env) > 0) {
    snprintf(device_path0, sizeof(device_path0), "/dev/video%s", road_cam_env);
  }
  if (strlen(device_path0) == 0)
  {
      //std::cerr << "Error finding video " << "usb-0000:04:00.3-2.2" << std::endl;
      strcpy(device_path0, "/dev/video0");
      // return;
  }
  std::cout << "[CAMERAD] ROAD device: " << device_path0 << std::endl;
#endif

#ifdef USE_WIDEROADCAMERASTATE
  if (wide_cam_path_env && strlen(wide_cam_path_env) > 0) {
    strncpy(device_path1, wide_cam_path_env, sizeof(device_path1) - 1);
  } else if (wide_cam_env && strlen(wide_cam_env) > 0) {
    snprintf(device_path1, sizeof(device_path1), "/dev/video%s", wide_cam_env);
  }
  if (!wide_enabled) {
    std::cout << "[CAMERAD] WIDE camera disabled (WIDE_CAM not set)" << std::endl;
  }
  std::cout << "[CAMERAD] WIDE device: " << device_path1 << std::endl;
#endif

#ifdef USE_ROADCAMERASTATE
  const char* device0 = device_path0;//"/dev/video0";
  int width = CAM_WIDTH;
  int height = CAM_HEIGHT;
  std::string output_prefix = PATH_VIDEOS; // PC has a large hard drive capacity, so you can use it as a dashcam.
  camera *cam_road = new camera(device0, "narrowRoadCameraState", width, height, CAM_FPS, output_prefix);
  m_cameras.push_back(cam_road);
#endif

#ifdef USE_WIDEROADCAMERASTATE
  const char* device1 = device_path1; //"/dev/video2";
  width = CAM_WIDTH;
  height = CAM_HEIGHT;
  if ((wide_cam_env && strlen(wide_cam_env) > 0) || (wide_cam_path_env && strlen(wide_cam_path_env) > 0)) {
    camera *cam_wide = new camera(device1, "wideRoadCameraState", width, height,  CAM_FPS, output_prefix);
    m_cameras.push_back(cam_wide);
  } else {
    std::cout << "[CAMERAD] WIDE camera disabled (WIDE_CAM/WIDE_CAM_PATH not set)" << std::endl;
  }
#endif

  for (camera *cam : m_cameras) {
      cam->run();
  }

  std::thread th_cam(&camerad::camera_runner, this);
  th_cam.join();
}

/*
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <net/if.h>

int mac() {
  struct ifreq ifr;
  int _fd = socket(AF_INET, SOCK_DGRAM, 0);

  //strcpy(ifr.ifr_name, "eno1");
  strcpy(ifr.ifr_name, "enp2s0");
  if (ioctl(_fd, SIOCGIFHWADDR, &ifr) == -1) {
      perror("Failed to get");
      close(_fd);
      return 1;
  }

  unsigned char *mac = (unsigned char *)ifr.ifr_hwaddr.sa_data;
  char tmp_mac[64] = {0};
  sprintf(tmp_mac , "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  printf("%s ",tmp_mac);
  if (strcmp("00e04d681709", tmp_mac)==0 ||
  strcmp("001696ed01ed", tmp_mac)==0 ||
  strcmp("00e04d681709", tmp_mac)==0 ||
  strcmp("00f1f5363e64", tmp_mac)==0) {
    close(_fd);

    return 0;
  }

  //printf("%s\n", tmp_mac);
  printf("Too bad...");
  close(_fd);
  //tmp_mac[4] = '\0';
  //printf("%s\n", tmp_mac);
  return 1;
}
*/
