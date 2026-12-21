#!/usr/bin/env python3
"""TensorRT inference daemon for local driving models on the Orin X domain GPU.

Contract (consumed by selfdrive.modeld.<key>_trt_runner.GenericTensorRTPolicyRunner):

- SHM   : one /dev/shm file sized to hold every engine binding at a fixed,
          256-byte aligned offset.  The client maps the same file, writes the
          input bindings, and reads the output bindings back after each run.
- META  : JSON at TRT_META describing {"shm", "total", "sock", "bindings"} with
          one {name, dtype, shape, offset} entry per engine binding.  dtype is
          the TensorRT enum name (FLOAT/HALF/INT8/UINT8/INT32/BOOL), matched by
          the client through str(dtype).split(".")[-1].
- SOCK  : unix stream socket, single-threaded, one client at a time:
      S -> b"S0"                  state buffers live host-side (in the shm);
                                  the client writes state_* and reads next_state_*
      Z -> b"K" + 8 zero bytes    memset every state_* device buffer
      R -> b"K" + 8 zero bytes    H2D all inputs, execute_v2, D2H all outputs
    Any other byte drops the connection.

Runs under /usr/bin/python3 (3.8) with no numpy/pycuda: device memory is managed
through libcuda via ctypes and the CPU side is plain mmap/bytes.
"""
from __future__ import annotations

import ctypes
import json
import mmap
import os
import signal
import socket
import sys
import time
import traceback

import tensorrt as trt

TRT_PLAN = os.environ.get("TRT_PLAN", "/userdata/openpilot/jet-models/engine/n16/plan.engine")
TRT_SHM = os.environ.get("TRT_SHM", "/dev/shm/op_trt_n16_data")
TRT_META = os.environ.get("TRT_META", "/dev/shm/op_trt_n16_meta.json")
TRT_SOCK = os.environ.get("TRT_SOCK", "/dev/shm/op_trt_n16.sock")

ALIGN = 256                   # binding offsets / total size alignment (bytes)
STATE_PREFIX = "state_"       # Z command clears every binding with this prefix
ACCEPT_TIMEOUT_S = 1.0        # listen poll interval so SIGTERM is honoured
CONN_TIMEOUT_S = 1.0          # per-recv timeout while a client is attached
ACK = b"K" + b"\x00" * 8      # 9-byte reply for Z and R commands
FRAME_LOG_EVERY = 300         # periodic throughput log


DTYPE_NAMES = {
    trt.DataType.FLOAT: "FLOAT",
    trt.DataType.HALF: "HALF",
    trt.DataType.INT8: "INT8",
    trt.DataType.INT32: "INT32",
    trt.DataType.UINT8: "UINT8",
    trt.DataType.BOOL: "BOOL",
}
ITEM_SIZES = {
    trt.DataType.FLOAT: 4,
    trt.DataType.HALF: 2,
    trt.DataType.INT8: 1,
    trt.DataType.INT32: 4,
    trt.DataType.UINT8: 1,
    trt.DataType.BOOL: 1,
}


def log(msg):
    print("[trt-daemon] %s" % msg, flush=True)


def _volume(shape):
    """Number of elements in a binding shape (scalar shape [] counts as 1)."""
    n = 1
    for d in shape:
        n *= int(d)
    return n


def _align(x):
    return (x + ALIGN - 1) // ALIGN * ALIGN


class CudaRuntime:
    """Minimal libcuda wrapper (ctypes): primary context + plain memory copies."""

    def __init__(self, device_id=0):
        self.lib = ctypes.CDLL("libcuda.so.1")
        lib = self.lib
        lib.cuInit.argtypes = [ctypes.c_int]
        lib.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
        lib.cuDevicePrimaryCtxRetain.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
        lib.cuCtxSetCurrent.argtypes = [ctypes.c_void_p]
        lib.cuMemAlloc_v2.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
        lib.cuMemFree_v2.argtypes = [ctypes.c_void_p]
        lib.cuMemcpyHtoD_v2.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        lib.cuMemcpyDtoH_v2.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        lib.cuMemsetD8_v2.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_size_t]

        self._check(lib.cuInit(0), "cuInit")
        dev = ctypes.c_int(device_id)
        self._check(lib.cuDeviceGet(ctypes.byref(dev), device_id), "cuDeviceGet")
        self.device = dev.value
        self.ctx = ctypes.c_void_p()
        self._check(lib.cuDevicePrimaryCtxRetain(ctypes.byref(self.ctx), self.device),
                    "cuDevicePrimaryCtxRetain")
        self._check(lib.cuCtxSetCurrent(self.ctx), "cuCtxSetCurrent")
        log("cuda ready: device=%d, primary context retained" % self.device)

    def _check(self, rc, what):
        if int(rc) != 0:
            raise RuntimeError("CUDA call %s failed with rc=%d" % (what, int(rc)))

    def mem_alloc(self, nbytes):
        # NOTE: the legacy (non-_v2) driver API symbols are dead on CUDA 4+;
        # only the _v2 ABI works here (legacy cuMemAlloc returns rc=201).
        ptr = ctypes.c_void_p()
        self._check(self.lib.cuMemAlloc_v2(ctypes.byref(ptr), ctypes.c_size_t(nbytes)),
                    "cuMemAlloc_v2(%d)" % nbytes)
        return int(ptr.value)

    def mem_free(self, ptr):
        if ptr:
            try:
                self.lib.cuMemFree_v2(ctypes.c_void_p(ptr))
            except Exception:
                pass

    def memcpy_h2d(self, dev_ptr, host_addr, nbytes):
        self._check(self.lib.cuMemcpyHtoD_v2(ctypes.c_void_p(dev_ptr),
                                             ctypes.c_void_p(host_addr),
                                             ctypes.c_size_t(nbytes)), "cuMemcpyHtoD_v2")

    def memcpy_d2h(self, host_addr, dev_ptr, nbytes):
        self._check(self.lib.cuMemcpyDtoH_v2(ctypes.c_void_p(host_addr),
                                             ctypes.c_void_p(dev_ptr),
                                             ctypes.c_size_t(nbytes)), "cuMemcpyDtoH_v2")

    def memset8(self, dev_ptr, nbytes, value=0):
        self._check(self.lib.cuMemsetD8_v2(ctypes.c_void_p(dev_ptr), ctypes.c_ubyte(value),
                                           ctypes.c_size_t(nbytes)), "cuMemsetD8_v2")


class TrtDaemon:
    """Loads the plan, exposes bindings over /dev/shm, serves the RPC loop."""

    def __init__(self):
        self.running = True
        self.cuda = None
        self.engine = None
        self.context = None
        self.entries = []         # per-binding dicts (name/dtype/shape/offset/nbytes/...)
        self.dev_ptrs = []        # device pointer per binding index
        self.bindings = []        # device pointer list for execute_v2
        self.input_idx = []
        self.output_idx = []
        self.state_idx = []
        self.mm = None
        self.host_anchor = None   # keeps the mmap->host address mapping alive
        self.host_base = 0
        self.frames = 0
        self._t_first = None

    # ---------- engine ----------
    def _load_engine(self):
        size_mb = os.path.getsize(TRT_PLAN) // (1024 * 1024)
        log("loading plan: %s (%d MB), this can take 30-60 s" % (TRT_PLAN, size_mb))
        t0 = time.time()
        logger = trt.Logger(trt.Logger.WARNING)
        runtime = trt.Runtime(logger)
        with open(TRT_PLAN, "rb") as f:
            engine = runtime.deserialize_cuda_engine(f.read())
        if engine is None:
            raise RuntimeError("failed to deserialize engine %s" % TRT_PLAN)
        log("engine loaded in %.1f s, num_bindings=%d" % (time.time() - t0, engine.num_bindings))
        return engine

    # ---------- shm + meta ----------
    def _setup_shm(self, engine):
        entries = []
        offset = 0
        for i in range(engine.num_bindings):
            name = engine.get_binding_name(i)
            shape = [int(d) for d in engine.get_binding_shape(i)]
            dtype = engine.get_binding_dtype(i)
            offset = _align(offset)
            entries.append({
                "name": name,
                "dtype": DTYPE_NAMES[dtype],
                "shape": shape,
                "offset": offset,
                "nbytes": _volume(shape) * ITEM_SIZES[dtype],
                "is_input": bool(engine.binding_is_input(i)),
            })
            offset += entries[-1]["nbytes"]
        total = _align(offset)
        log("shm layout: %d bindings, total=%d bytes" % (len(entries), total))
        for e in entries:
            log("  %-34s %-6s in=%d shape=%s off=%d" %
                (e["name"], e["dtype"], e["is_input"], e["shape"], e["offset"]))

        # create /dev/shm file and map it
        fd = os.open(TRT_SHM, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        os.ftruncate(fd, total)
        self.mm = mmap.mmap(fd, total, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        os.close(fd)
        self.mm[:] = b"\x00" * total          # inputs start clean (unmaintained
        self.host_anchor = ctypes.c_char.from_buffer(self.mm, 0)
        self.host_base = ctypes.addressof(self.host_anchor)

        # meta json (atomic write; clients may read it any moment after this)
        meta = {
            "shm": TRT_SHM,
            "total": total,
            "sock": TRT_SOCK,
            "plan": TRT_PLAN,
            "bindings": [{k: e[k] for k in ("name", "dtype", "shape", "offset")}
                         for e in entries],
        }
        tmp = TRT_META + ".tmp"
        with open(tmp, "w") as f:
            json.dump(meta, f)
        os.replace(tmp, TRT_META)
        os.chmod(TRT_META, 0o644)
        log("meta written: %s" % TRT_META)
        return entries, total

    # ---------- device buffers ----------
    def _alloc_device(self, entries):
        self.dev_ptrs = [self.cuda.mem_alloc(e["nbytes"]) for e in entries]
        self.bindings = list(self.dev_ptrs)
        self.input_idx = [i for i, e in enumerate(entries) if e["is_input"]]
        self.output_idx = [i for i, e in enumerate(entries) if not e["is_input"]]
        self.state_idx = [i for i, e in enumerate(entries)
                          if e["name"].startswith(STATE_PREFIX)]
        # start clean: inputs and recurrent state must never carry garbage
        for i in range(len(entries)):
            self.cuda.memset8(self.dev_ptrs[i], entries[i]["nbytes"], 0)
        log("device buffers allocated and zeroed: %d bindings, %d inputs, %d outputs" %
            (len(entries), len(self.input_idx), len(self.output_idx)))

    def _zero_state_device(self):
        for i in self.state_idx:
            self.cuda.memset8(self.dev_ptrs[i], self.entries[i]["nbytes"], 0)

    # ---------- inference ----------
    def _run_frame(self):
        for i in self.input_idx:
            e = self.entries[i]
            self.cuda.memcpy_h2d(self.dev_ptrs[i], self.host_base + e["offset"], e["nbytes"])
        if not self.context.execute_v2(self.bindings):
            raise RuntimeError("TensorRT execute_v2 failed")
        for i in self.output_idx:
            e = self.entries[i]
            self.cuda.memcpy_d2h(self.host_base + e["offset"], self.dev_ptrs[i], e["nbytes"])
        now = time.time()
        if self.frames == 0:
            self._t_first = now
            log("first inference done in %.3f s" % (now - self._t_start))
        self.frames += 1
        if self.frames % FRAME_LOG_EVERY == 0:
            dt = (now - self._t_first) / self.frames
            log("frame %d, avg %.1f ms/frame" % (self.frames, dt * 1000.0))

    # ---------- rpc ----------
    def _serve_conn(self, conn):
        while self.running:
            try:
                cmd = conn.recv(1)
            except socket.timeout:
                continue
            if not cmd:
                return
            if cmd == b"S":
                conn.sendall(b"S0")           # host-side state mode
            elif cmd == b"Z":
                self._zero_state_device()
                conn.sendall(ACK)
            elif cmd == b"R":
                self._run_frame()
                conn.sendall(ACK)
            else:
                log("unknown command %r; dropping connection" % cmd)
                return

    def serve(self):
        if os.path.exists(TRT_SOCK):
            os.unlink(TRT_SOCK)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(TRT_SOCK)
        os.chmod(TRT_SOCK, 0o666)
        srv.listen(1)
        srv.settimeout(ACCEPT_TIMEOUT_S)
        log("listening on %s" % TRT_SOCK)
        try:
            while self.running:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                log("client connected")
                conn.settimeout(CONN_TIMEOUT_S)
                try:
                    self._serve_conn(conn)
                except Exception as exc:
                    log("connection error: %r" % (exc,))
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                log("client disconnected")
        finally:
            srv.close()
            if os.path.exists(TRT_SOCK):
                os.unlink(TRT_SOCK)
            log("socket removed")

    # ---------- lifecycle ----------
    def start(self):
        self._t_start = time.time()
        self.engine = self._load_engine()
        self.cuda = CudaRuntime(0)
        self.context = self.engine.create_execution_context()
        if self.context is None:
            raise RuntimeError("failed to create execution context")
        self.entries, _total = self._setup_shm(self.engine)
        self._alloc_device(self.entries)
        log("ready, serving requests")
        self.serve()

    def cleanup(self):
        for ptr in self.dev_ptrs:
            if self.cuda is not None:
                self.cuda.mem_free(ptr)
        self.dev_ptrs = []
        self.bindings = []
        if self.mm is not None:
            try:
                self.mm.close()
            except Exception:
                pass
        # keep shm + meta files on disk; only the sock gates client readiness
        log("cleanup done")


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    daemon = TrtDaemon()
    _ACTIVE_DAEMON[0] = daemon
    try:
        daemon.start()
        return 0
    except Exception:
        log("fatal error:")
        traceback.print_exc()
        return 1
    finally:
        daemon.cleanup()


def _on_signal(signum, _frame):
    log("signal %d received, shutting down" % signum)
    # the serve loop polls .running between accepts/recvs
    if _ACTIVE_DAEMON[0] is not None:
        _ACTIVE_DAEMON[0].running = False


_ACTIVE_DAEMON = [None]

if __name__ == "__main__":
    sys.exit(main())
