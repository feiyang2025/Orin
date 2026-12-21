"""Isolated 1600x600 TS worker. Receive layout commands and return compressed frames only."""
import ctypes as c
import fcntl
import hashlib
import select
import os, mmap, json, subprocess
import time
import sys
import socket
import struct
import traceback
from pathlib import Path
import threading

ROOT = Path(__file__).resolve().parent
runtime="/userdata/display_gpu_v1/render"
skia=Path(runtime)/"node_modules/@napi-rs/canvas-linux-arm64-gnu/skia.linux-arm64-gnu.node"

def supports_direct_canvas():
  # The private allocator is scoped to this pinned Node + Skia child.
  # Unknown ABIs retain the previous delta transport.
  try:
    if (os.getenv("HUD_DIRECT","1")=="0" or os.uname().machine!="aarch64" or
        os.confstr("CS_GNU_LIBC_VERSION")!="glibc 2.31"):return False
    pinned={
      ROOT/"canvas_direct.node":"8fcc42eb299c1f8899db5a767fc1c03ddc8a9466c839335a1a31fd605277d7fa",
      Path(runtime)/"bin/node":"8eeefcacdf48f58541a651016e604055d14a992e39df98636b76495bc7244395",
      skia:"c3e4d0f97840c2fec0550cb3b85328b6cbe3f489e470d21c4089412e6dfee7e7",
      Path(runtime)/"node_modules/@napi-rs/canvas/index.js":"c7ce5cd89e3647d747a9ca9f28d1362e4da79561336fb49bf49e78eba9850333",
      Path(runtime)/"node_modules/@napi-rs/canvas/js-binding.js":"b9849c13b0368608c13cbbf431524c3a2e69bcea314bb719d6e52725232fcb67",
    }
    for path,expected in pinned.items():
      with path.open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest()!=expected:return False
    return True
  except (OSError,ValueError):
    return False

# Hash once per viewing session in parallel with imports and CUDA setup.
# Join before starting Node. A failed check leaves delta as the default.
direct_canvas=False
def check_runtime():
  global direct_canvas
  direct_canvas=supports_direct_canvas()
checker=threading.Thread(target=check_runtime,name="hud-runtime-check")
checker.start()

from openpilot.sunnypilot.carrot_web import settings, i18n
import numpy as np
import cv2

from openpilot.sunnypilot.es200_display import sources, compositor

V,I,S=c.c_void_p,c.c_int,c.c_size_t
def ok(code):
 if code:raise RuntimeError(code)
cuda=c.CDLL('libcuda.so.1')
rtc=c.CDLL('/usr/local/cuda/lib64/libnvrtc.so.11.2')
ok(cuda.cuInit(0))
ctx=V()
ok(cuda.cuDevicePrimaryCtxRetain(c.byref(ctx),0))
ok(cuda.cuCtxSetCurrent(ctx))
prog=V()
src=(ROOT/"direct_display.cu").read_bytes()
ok(rtc.nvrtcCreateProgram(c.byref(prog),src,b"overlay.cu",0,None,None))
opts=(c.c_char_p*1)(b"--gpu-architecture=compute_87")
if rtc.nvrtcCompileProgram(prog,1,opts):
  length=S()
  rtc.nvrtcGetProgramLogSize(prog,c.byref(length))
  err=c.create_string_buffer(length.value)
  rtc.nvrtcGetProgramLog(prog,err)
  raise RuntimeError(err.value.decode(errors="replace"))
size=S()
ok(rtc.nvrtcGetPTXSize(prog,c.byref(size)))
ptx=c.create_string_buffer(size.value)
ok(rtc.nvrtcGetPTX(prog,ptx))
mod,fun=V(),V()
ok(cuda.cuModuleLoadData(c.byref(mod),ptx))
ok(cuda.cuModuleGetFunction(c.byref(fun),mod,b'blend'))
cv2.setNumThreads(4)

stream=V()
least,highest=I(),I()
ok(cuda.cuCtxGetStreamPriorityRange(c.byref(least),c.byref(highest)))
ok(cuda.cuStreamCreateWithPriority(c.byref(stream),1,least))
n=1600*600
host,b=V(),V()
from .gpu_tiles import TileAtlas, MAP_BYTES
text_offset=n*4+4096+MAP_BYTES
overlay_bytes=text_offset+4096+2*320*224*4
fd=os.memfd_create("display-overlay",os.MFD_CLOEXEC|os.MFD_ALLOW_SEALING)
os.ftruncate(fd,overlay_bytes)
# Linux fcntl constants are missing from this Python build. Keep writes
# enabled, but freeze the extent before either process maps the buffer.
fcntl.fcntl(fd,getattr(fcntl,"F_ADD_SEALS",1033),0x07)  # SEAL | SHRINK | GROW
shared=mmap.mmap(fd,overlay_bytes)
hud=np.frombuffer(shared,dtype=np.uint8,count=n*4)
arrows=memoryview(shared)[n*4:n*4+4096]
host.value=hud.ctypes.data
ok(cuda.cuMemHostRegister_v2(host,S(overlay_bytes),2))
ok(cuda.cuMemHostGetDevicePointer_v2(c.byref(b),host,0))
def renderer(direct):
  env=dict(os.environ,NODE_PATH=runtime+"/node_modules",HUD_DIRECT="0")
  for key in ("LD_PRELOAD","NODE_OPTIONS","NAPI_RS_NATIVE_LIBRARY_PATH","NAPI_RS_FORCE_WASI"):
    env.pop(key,None)
  if direct:
    env.update(HUD_DIRECT="1", LD_PRELOAD=str(ROOT/"canvas_direct.node"),HUD_SKIA_PATH=str(skia))
  proc=subprocess.Popen([runtime+"/bin/node",str(ROOT/"shared_hud.cjs"),str(fd),str(text_offset)],
    env=env,pass_fds=(fd,),user="nvidia",group="nvidia",extra_groups=[],stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=0)
  os.set_blocking(proc.stdin.fileno(),False)
  os.set_blocking(proc.stdout.fileno(),False)
  return proc

def stop_renderer(proc):
  proc.kill()
  proc.stdin.close()
  proc.stdout.close()
  proc.wait(timeout=.25)

def exchange(proc,payload,timeout):
  # One absolute deadline covers the entire write, header and arrow body.
  # A wedged Skia child must not strand the worker on a full pipe.
  end=time.monotonic()+timeout
  def transfer(pipe,data,write=False):
    view=memoryview(data)
    while view:
      left=end-time.monotonic()
      if left<=0:raise TimeoutError("HUD renderer stalled")
      n=pipe.write(view) if write else pipe.readinto(view)
      if n is None:
        select.select([] if write else [pipe],[pipe] if write else [],[],left)
        continue
      if not n:raise EOFError("short HUD response")
      view=view[n:]
  transfer(proc.stdin,payload,True)
  header=bytearray(20)
  transfer(proc.stdout,header)
  *view,count=struct.unpack("<4fI",header)
  if count>40 or not np.isfinite(view).all() or min(view[2:])<=0:
    raise ValueError("invalid HUD response")
  if count:transfer(proc.stdout,arrows[:32*count])
  return view,count

checker.join()
node=renderer(direct_canvas)
node_started=False
cfg_at=0.
language=None
ring={}
a,d=V(),V()
comp=compositor.DisplayCompositor()
atlas=TileAtlas(comp._map,shared,n*4+4096)
cam=sources.VisionIpcSource()
cam.gpu_input=True
sock=socket.socket(fileno=int(sys.argv[1]))
f=sock.makefile("rb")
lib=c.CDLL(str(ROOT/"direct_display.so"))
callback=c.CFUNCTYPE(I,V,I)
lib.run_display.argtypes=[I,callback,callback]
map_key=None
map_at=0.
frame=None
ready=False
draw_ms=0.
pressure=0
last_event=0
slow=0

def layers(pkt,layout,ratio,clock):
  global map_key,map_at,cfg_at,cfg,language
  rect=compositor.compute_layout(layout,ratio,1600,600)
  ox,_,ow,_=rect.op_rect
  now=time.monotonic()
  if now-cfg_at>.5:
    cfg=settings.WebSettings().get()
    cfg_at=now
  t=pkt.telemetry
  obj=dict(w=ow,clock=bool(clock),state=t["_hudState"],model=t["_hudModel"],turn=t.get("arTurn"),
           skin=cfg.get("skin"),show=cfg.get("showHud",True))
  if language!=cfg.get("language"):
    language=cfg["language"]
    obj["messages"]=i18n.catalog(language)["messages"]
  global node,direct_canvas,node_started
  while True:
    try:
      payload=json.dumps(obj,separators=(",",":")).encode()+b"\n"
      view,count=exchange(node,payload,.15 if node_started else .7)
      node_started=True
      break
    except (OSError,EOFError,ValueError) as err:
      if not direct_canvas:raise
      stop_renderer(node)
      direct_canvas=False
      print("Direct Canvas unavailable, using HUD delta:",err,file=sys.stderr,flush=True)
      node=renderer(False)
      node_started=False
      obj["messages"]=i18n.catalog(language)["messages"]
  roi=hud[:ow*2400].reshape(600,ow,4)
  if clock:
    ms=int((time.time()-(time.monotonic()-pkt.timestamp))*1000)
    clock=time.strftime("%H:%M:%S",time.gmtime(ms//1000+8*3600))+f".{ms%1000:03d}"
    cv2.rectangle(roi,(12,555),(235,591),(8,15,24,255),-1)
    cv2.putText(roi,clock,(22,582),0,.85,(255,255,255,255),2,cv2.LINE_AA)
  now=time.monotonic()
  key=(rect.map_rect,pkt.telemetry.get("gpsValid"))
  if rect.map_rect:
    mx,my,mw,mh=rect.map_rect
    if key!=map_key or now-map_at >= (.5 if pressure>=2 else .1):
      atlas.update(mw,pkt.telemetry)
      map_at=now
  map_key=key
  return ox,ow,*view,count

def watch():
  global last_event,pressure
  event=cam._store.raw("modelV2")
  if event is None or event.logMonoTime==last_event:
    return
  last_event=event.logMonoTime
  if not 0<=time.monotonic_ns()-last_event<500000000:
    return
  model=event.modelV2
  late=model.modelExecutionTime>.045 or model.frameDropPerc>5
  pressure=max(0,pressure+(1 if late else -1))
  if pressure>=6:
    sock.sendall(struct.pack("<IdqqBfBd",0,0,0,0,0,0,pressure,0))

@callback
def draw(ptr,i):
  global ready,frame,draw_ms,slow,begin
  try:
    if i<0:
      if ready:ok(cuda.cuMemHostUnregister(V(ptr)))
      return 0
    if not ready:
      ok(cuda.cuMemHostRegister_v2(V(ptr),S(n*4),2))
      ready=True
      ok(cuda.cuMemHostGetDevicePointer_v2(c.byref(d),V(ptr),0))
    msg=f.read(4)
    if len(msg)!=4:return -1
    force,mode,ratio,clock=msg
    pkt=cam.read(.18)
    if pkt is None:raise TimeoutError("no camera frame")
    watch()
    if pressure>=6:return -1
    begin=time.monotonic()
    geometry=layers(pkt,("op_left","op_right","fullscreen")[mode],ratio,clock)
    # VisionIPC uses four slots. Cold fonts or a delta restart may outlive
    # one slot. Reacquire both the image and its overlay before CUDA reads it.
    if time.monotonic()-pkt.timestamp>.16:
      pkt=cam.read(.18)
      if pkt is None:raise TimeoutError("no fresh camera frame")
      geometry=layers(pkt,("op_left","op_right","fullscreen")[mode],ratio,clock)
      if time.monotonic()-pkt.timestamp>.16:raise TimeoutError("stale camera frame")
    frame=pkt
    raw=pkt.rgb
    if raw.ctypes.data not in ring:
      if len(ring)>=16:raise RuntimeError("camera buffer set changed")
      base=V(raw.ctypes.data)
      ok(cuda.cuMemHostRegister_v2(base,S(raw.size),2))
      dev=V()
      ok(cuda.cuMemHostGetDevicePointer_v2(c.byref(dev),base,0))
      ring[base.value]=dev.value
    a.value=ring[raw.ctypes.data]
    args=[a,b,d,I(n),I(geometry[0]),I(geometry[1])]+[c.c_float(v) for v in geometry[2:6]]+[I(geometry[6])]
    params=(V*len(args))(*[c.addressof(v) for v in args])
    ok(cuda.cuLaunchKernel(fun,(n+255)//256,1,1,256,1,1,0,stream,params,None))
    ok(cuda.cuStreamSynchronize(stream))
    draw_ms=(time.monotonic()-begin)*1000
    slow=max(0,slow+(1 if draw_ms>30 else -1))
    if slow>=5:raise RuntimeError("slow compositor")
    return int(force or not i)
  except Exception:
    traceback.print_exc()
    return -1

@callback
def consume(ptr,size):
  try:
    t=frame.telemetry
    model=t.get("modelFrameId")
    sock.sendall(struct.pack("<IdqqBfBd",size,frame.timestamp,frame.frame_id,-1 if model is None else model,
                             int(t["cameraMode"]=="wide"),draw_ms,pressure,begin))
    # The encoder owns this packet until the synchronous callback returns.
    sock.sendall(memoryview((c.c_ubyte*size).from_address(ptr)).cast("B"))
    return 0
  except Exception:
    traceback.print_exc()
    return 1

try:
  cam.open()
  ok(lib.run_display(int(sys.argv[2]),draw,consume))
finally:
  comp._map.close()
  for addr in ring:cuda.cuMemHostUnregister(V(addr))
  cam.close()
  cuda.cuStreamDestroy_v2(stream)
  cuda.cuMemHostUnregister(host)
  stop_renderer(node)
  os.close(fd)
  cuda.cuModuleUnload(mod)
  rtc.nvrtcDestroyProgram(c.byref(prog))
  f.close()
  sock.close()
