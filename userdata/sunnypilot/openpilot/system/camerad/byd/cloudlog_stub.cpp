// cloudlog_stub.cpp — VisionIPC 库的日志依赖桩（C++ 链接，非 extern "C"）
#include <cstdarg>
#include <cstdio>

void cloudlog_e(int lvl, const char* func, int line, const char* file, const char* fmt, ...) {
  (void)lvl; (void)func; (void)line; (void)file; (void)fmt;
}
void cloudlog_w(int lvl, const char* func, int line, const char* file, const char* fmt, ...) {
  (void)lvl; (void)func; (void)line; (void)file; (void)fmt;
}
void cloudlog_d(int lvl, const char* func, int line, const char* file, const char* fmt, ...) {
  (void)lvl; (void)func; (void)line; (void)file; (void)fmt;
}
void cloudlog(int lvl, const char* func, int line, const char* file, const char* fmt, ...) {
  (void)lvl; (void)func; (void)line; (void)file; (void)fmt;
}
