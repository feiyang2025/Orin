/*
 * NvSIPLClient.hpp  —— 补桩头文件（shim）
 *
 * 为什么需要：
 *   量产镜像是运行态镜像，NvSIPL 开发头文件被整体裁剪。
 *   实测证据：
 *     - /usr/include/nvcam、/usr/include/nvmedia 是悬空符号链接（find 无法进入）
 *     - find / -xdev -name NvSIPLClient.hpp → 无结果
 *     - /opt/nvidia 下只剩 camcfg 与 isp，没有 drive-linux/include
 *   而 BYD 的 ImageStreamMaster.h / ImageStreamCommon.hpp / CNvstreamProfiler.hpp
 *   会传递包含 NvSIPLClient.hpp。
 *
 * 本文件只声明 ABI 上真正被用到的部分：
 *   - nvsipl::INvSIPLClient::INvSIPLBuffer        —— 仅作指针类型
 *   - nvsipl::INvSIPLClient::ConsumerDesc::OutputType
 *        —— 作为 ProducerConfig / CNvstreamProfiler 的成员类型，必须是完整类型
 *
 * 不声明任何成员函数/数据成员：我们从不构造或访问这两个类。
 */
#ifndef __SHIM_NVSIPLCLIENT_HPP__
#define __SHIM_NVSIPLCLIENT_HPP__

#include <cstdint>

namespace nvsipl
{

class INvSIPLClient
{
public:
    /*
     * 输出类型枚举。真实定义在 NVIDIA 的 NvSIPLClient.hpp 中。
     * 说明：本工程不使用 Producer 侧，也不读取该字段的值，
     *       仅需该类型存在且可复制，因此具体枚举值不影响 ABI
     *       （枚举成员顺序亦不影响，因为不参与任何序列化/比较）。
     */
    class ConsumerDesc
    {
    public:
        enum class OutputType : std::uint8_t
        {
            YUV_UINT8 = 0,
            YUV_FLOAT16,
            RAW_BLOB_UINT8,
            NUM_OUTPUT_TYPES
        };
    };

    /* 仅作指针类型使用，无需完整定义 */
    class INvSIPLBuffer;
};

} // namespace nvsipl

#endif // __SHIM_NVSIPLCLIENT_HPP__
