"""Optional two-plane upload for the Orin TensorRT warp. One owner per capture loop."""

import ctypes as c
import logging
import numpy as np

V, S = c.c_void_p, c.c_size_t
SIZE = 1920 * 1080 * 3 // 2


def check(rc):
  if rc:
    raise RuntimeError(f"CUDA driver status {rc}")


class CameraDMA:
  def __init__(self, model, device, clients):
    self.clients = clients  # hold both VisionIPC mappings through last unregister
    self.dev = device
    self.api = c.CDLL("libcuda.so.1")
    self.ring = set()
    self.disabled = False
    self.dev.synchronize()
    self.context = self.current()
    self.base = V(model.input_device._buffer()._buf).value
    self.offset = model.frames.ctypes.data - model.packed_input.ctypes.data
    if (
      model.input_device._buffer().nbytes != model.packed_input.nbytes
      or model.vision_input_names != ("img", "big_img")
      or not self.base
      or not self.context
      or model.frames.shape != (2, SIZE)
      or not model.frames.flags.c_contiguous
      or self.offset + 2 * SIZE != model.packed_input.nbytes
      or self.offset < 72
      or model.npy["tfm"].ctypes.data != model.packed_input.ctypes.data
      or model.npy["tfm"].nbytes != 72
    ):
      raise ValueError("unsupported packed layout")

  def current(self):
    ctx = V()
    check(self.api.cuCtxGetCurrent(c.byref(ctx)))
    return ctx.value

  def close(self):
    self.disabled = True
    if not self.ring:
      self.clients = ()
      return
    errors = []
    check(self.api.cuCtxPushCurrent_v2(V(self.context)))
    try:
      for p in tuple(self.ring):
        try:
          check(self.api.cuMemHostUnregister(V(p)))
        except RuntimeError as exc:
          errors.append(exc)
        else:
          self.ring.remove(p)
    finally:
      check(self.api.cuCtxPopCurrent_v2(c.byref(V())))
    if errors:
      raise ExceptionGroup("camera unregister failed", errors)
    self.clients = ()

  def upload(self, model, bufs):
    if self.disabled:
      return False
    self.dev.synchronize()
    pointers = []
    try:
      if self.current() != self.context or V(model.input_device._buffer()._buf).value != self.base:
        raise RuntimeError("warp context or allocation changed")
      for name in ("img", "big_img"):
        data = np.frombuffer(bufs[name].data, dtype=np.uint8)
        p = data.ctypes.data
        if data.size != SIZE or not p:
          raise ValueError("unexpected NV12 layout")
        if p not in self.ring:
          if len(self.ring) >= 32:
            raise RuntimeError("camera allocation changed")
          check(self.api.cuMemHostRegister_v2(V(p), S(SIZE), 2))
          self.ring.add(p)
        pointers.append(p)
      check(self.api.cuMemcpyHtoD_v2(V(self.base), V(model.npy["tfm"].ctypes.data), S(72)))
      for i, p in enumerate(pointers):
        check(self.api.cuMemcpyHtoDAsync_v2(V(self.base + self.offset + i * SIZE), V(p), S(SIZE), None))
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
      # Drain any successfully submitted transfer before overwriting BOTH planes.
      # Never continue inference on a failed stream synchronization.
      if self.current() == self.context:
        check(self.api.cuStreamSynchronize(None))
      self.close()
      logging.warning("Camera DMA disabled, retrying frame with packed copy: %s", exc)
      return False
    check(self.api.cuStreamSynchronize(None))
    if not getattr(self, "active", False):
      self.active = True
      logging.warning("Orin camera DMA active")
    return True
