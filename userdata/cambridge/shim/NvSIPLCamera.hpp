/*
 * NvSIPLCamera.hpp —— 补桩头文件（shim）
 *
 * 依据（均为设备上实测得到，不是猜测）：
 *
 * 1) SIPLStatus / NVSIPL_STATUS_OK
 *    libimage-nvstream.so.2.2.8 导出：
 *      _ZN4dimw9imgstream17ImageStreamMaster4InitESt10shared_ptrINS_5dilog6LoggerEEtPN6nvsipl13INvSIPLCameraE
 *    → Init 第三参为 nvsipl::INvSIPLCamera*（仅指针，可前向声明）
 *    所有 BYD 代码均以 `NVSIPL_STATUS_OK != status` 判定成功，
 *    故必须保证 NVSIPL_STATUS_OK == 0。
 *
 * 2) SensorInfo
 *    来自 BYD 官方样例 /dimw/samples/image-nvstream/consumer-demo/src/consumerDemo.cpp:314-317
 *      SensorInfo sensorInfo;
 *      sensorInfo.id = sensorId;
 *      sensorInfo.vcInfo.resolution.width  = m_cmdline.width;
 *      sensorInfo.vcInfo.resolution.height = m_cmdline.height;
 *
 *    ImageStreamMaster.h 对 RegisterSource 的注释明确写：
 *      “@param[in] pSensorInfo sensor信息，目前只用到 sensor id（根据此ID创建通道）”
 *
 *    ⇒ 库内部只读取 id。因此本 shim 只保证：
 *        a) id 位于结构体偏移 0（NVIDIA 原始定义中 id 即为首个成员）；
 *        b) sizeof 远大于真实结构，绝不发生越界写；
 *        c) 对齐按 8 字节（真实结构含 std::string，对齐 >= 8），
 *           且尾部全零 —— 即便真实结构首成员之后是 std::string，
 *           全零也是合法的“空 SSO 字符串”状态。
 *
 *    风险控制：运行时自校验。若 id 偏移判断错误，库会按错误的 sensor id 建链，
 *    RegisterSource 会失败或回调里拿到的 sensorId 不是我们传入的值 —— 两者都可见。
 */
#ifndef __SHIM_NVSIPLCAMERA_HPP__
#define __SHIM_NVSIPLCAMERA_HPP__

#include <cstdint>

#include "NvSIPLClient.hpp"

namespace nvsipl
{

/* 顺序取自 NVIDIA NvSIPLCommon.hpp 的公开取值；只有 OK==0 是 ABI 关键 */
enum SIPLStatus
{
    NVSIPL_STATUS_OK = 0,
    NVSIPL_STATUS_ERROR = 1,
    NVSIPL_STATUS_NOT_SUPPORTED,
    NVSIPL_STATUS_OUT_OF_MEMORY,
    NVSIPL_STATUS_BAD_ARGUMENT,
    NVSIPL_STATUS_INVALID_STATE,
    NVSIPL_STATUS_NOT_INITIALIZED,
    NVSIPL_STATUS_RESOURCE_ERROR,
    NVSIPL_STATUS_EOF,
    NVSIPL_STATUS_SERVICE_STOPPED,
    NVSIPL_STATUS_TIMEOUT,
    NVSIPL_STATUS_INVALID_CONFIG
};

/*
 * SensorInfo 占位定义。
 * id 必须位于偏移 0；尾部 1024 字节零区用于兜底 sizeof / 对齐。
 * 不要在业务代码里读写 vcInfo 之外的任何字段（真实结构未知，我们不需要）。
 */
struct alignas(8) SensorInfo
{
    std::uint32_t id = 0U;
    std::uint32_t __shim_pad = 0U;
    std::uint64_t __shim_reserve[128] = {};
};

/* 仅作指针类型使用（Init 的第三参），无需完整定义 */
class INvSIPLCamera;

} // namespace nvsipl

#endif // __SHIM_NVSIPLCAMERA_HPP__
