/*
 * nvscistream.h —— 空桩头文件（shim）
 *
 * 设备上确认缺失：
 *   find /usr/include -name nvscistream.h   → 无结果
 *   但 libnvscistream.so（运行库）存在，libimage-nvstream.so 的 NEEDED 里有 nvscistream
 *
 * 为什么可以用空桩：
 *   ImageStreamMaster.h 只对它做 #include，其类声明的成员/方法签名里
 *   没有出现任何 NvSciStream* 类型（已逐行核对 197 行头文件）：
 *     成员为 NvSciSyncModule / NvSciBufModule（来自 nvscisync.h / nvscibuf.h），
 *     回调为 std::function<int32_t(uint32_t, const NvSciBufObj&, uint8_t*)>。
 *   本工程不直接调用 NvSciStream API，故无需任何声明。
 */
#ifndef __SHIM_NVSCISTREAM_H__
#define __SHIM_NVSCISTREAM_H__

/* intentionally empty —— see comment above */

#endif // __SHIM_NVSCISTREAM_H__
