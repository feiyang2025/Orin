#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <iomanip>
#include <iostream>
#include <memory>
#include <mutex>
#include <thread>
#include "ImuAccess/imu_access.h"
#include "gnss.hpp"
#include "lightddscom/lightddscom.hpp"

static std::atomic<bool> running{true};
static std::mutex output_mutex;
static void stop_handler(int) { running.store(false); }

static void emit_imu(const imu_info &d) {
  std::lock_guard<std::mutex> lock(output_mutex);
  std::cout << std::dec << std::setprecision(15) << "I," << d.timestamp << ','
            << d.gyro_x << ',' << d.gyro_y << ',' << d.gyro_z << ','
            << d.accel_x << ',' << d.accel_y << ',' << d.accel_z << ','
            << static_cast<unsigned>(d.status) << ','
            << static_cast<unsigned>(d.time_sync_status) << ',' << d.counter
            << std::endl;
}

static void emit_gnss(const Gnss::GnssDataDet &d) {
  const auto &n = d.nav_info();
  std::lock_guard<std::mutex> lock(output_mutex);
  std::cout << std::dec << std::setprecision(15) << "G," << d.header().timestamp() << ','
            << static_cast<unsigned>(n.quality()) << ','
            << static_cast<unsigned>(n.sat_num()) << ',' << n.lon() << ','
            << n.lat() << ',' << n.hae() << ',' << n.speed() << ','
            << n.heading() << ',' << n.e_acc() << ',' << n.n_acc() << ','
            << n.u_acc() << ',' << n.vel_e() << ',' << n.vel_n() << ','
            << n.vel_u() << ',' << n.h_dop() << ',' << n.v_dop() << ','
            << n.p_dop() << ',' << n.diff_age() << ','
            << static_cast<unsigned>(n.station_id()) << std::endl;
}

int main() {
  std::signal(SIGINT, stop_handler);
  std::signal(SIGTERM, stop_handler);
  if (imu_init(emit_imu) != 0) {
    std::cerr << "imu_init failed" << std::endl;
    return 2;
  }
  const std::string topic{"/idc/sensor/gnss/detection"};
  auto sub = std::make_shared<lightddscom::Subscriber<Gnss::GnssDataDet>>(topic, 1);
  if (!sub) {
    std::cerr << "GNSS subscriber creation failed" << std::endl;
    return 3;
  }
  sub->regSampleHandler(emit_gnss);
  while (running.load()) std::this_thread::sleep_for(std::chrono::milliseconds(200));
  return 0;
}
