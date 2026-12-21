// Same HUD source as /index.html. Write premultiplied RGBA into a shared memfd.
delete process.env.LD_PRELOAD;
const fs = require("node:fs"), path = require("node:path");
const {createCanvas, GlobalFonts, loadImage} = require("@napi-rs/canvas");
const base = "/userdata/sunnypilot/openpilot";
const web = base + "/sunnypilot/carrot_web/web";
const fd = Number(process.argv[2]);
let update;
const direct=process.env.HUD_DIRECT==="1";
if (direct && !require.cache[process.env.HUD_SKIA_PATH]) throw Error("unexpected Skia binding");
const textOffset=Number(process.argv[3]);
if (!Number.isInteger(fd) || fd<3 || textOffset!==1600*600*4+4096+65536+20*256*256*3 ||
    fs.fstatSync(fd).size!==textOffset+4096+2*320*224*4) throw Error("invalid HUD layout");
const raster=direct ? require("./canvas_direct.node") : null;
function surface(slot,w,h,existing) {
  if (!Number.isInteger(w) || (slot===0 ? w<640 || w>1600 || h!==600 : w!==320 || h!==224))
    throw Error("invalid HUD surface");
  if(existing) existing.width=1; // Release the old Skia surface before reusing its slot.
  if(direct && !raster(fd,slot,w*h*4))throw Error("busy HUD raster");
  const canvas=existing || createCanvas(w,h);
  if(existing) existing.width=w;
  if(direct && !raster(fd,slot,w*h*4,canvas.data()))throw Error("Canvas storage incompatible");
  return canvas;
}
try { if(!direct) update=require("./hud_delta.node"); }
catch (e) { console.error("HUD delta unavailable",e.message); }
let transfers=0, written=0;
function paint(buffer,offset,slot) {
  if(direct) {
    if(!raster(fd,slot,buffer.length,buffer)) throw Error("Canvas storage changed");
    return;
  }
  if (update) {
    try { written+=update(fd,buffer,offset); return; }
    catch(e) { update=null; console.error(e.message); }
  }
  if(fs.writeSync(fd,buffer,0,buffer.length,offset)!==buffer.length)throw Error("short HUD write");
  written+=buffer.length;
}
global.window = globalThis;
global.document = {documentElement:{dataset:{}}, getElementById:id=>id==="videoClip"?{style:{}}:null};
global.localStorage = {getItem:()=>null};
global.Image = class {};
require(fs.existsSync(__dirname+"/web/hud.js") ? "./web/hud.js" : web+"/hud.js");
const fonts = base+"/selfdrive/assets/fonts/";
for (const weight of ["Regular","Medium","SemiBold","Bold","ExtraBold"])
  GlobalFonts.registerFromPath(fonts+"Inter-"+weight+".ttf","Inter");
GlobalFonts.registerFromPath(fonts+"NotoSansCJKsc-Regular.otf","Carrot CJK");
GlobalFonts.registerFromPath(fonts+"unifont.otf","Symbols");
const symbols = ["","↰","↱","↖","↗","↙","↘","↶","↑","↖","↗","↖","居中","↗","↖","↗","↖","居中","↗","入环","⚑"];
async function run() {
  const canvas = surface(0,960,600);
  canvas.getBoundingClientRect = ()=>({width:canvas.width,height:600});
  const h = OnroadHud.create(canvas,{videoWidth:1920,videoHeight:1080,style:{}});
  for (const [key,icon] of Object.entries(h.icons)) {
    const dir = icon.src.endsWith(".svg") ? web+"/assets" :
      /green_light|lead_depart/.test(icon.src) ? base+"/sunnypilot/selfdrive/assets/images" : base+"/selfdrive/assets/icons_mici/onroad";
    h.icons[key] = await loadImage(dir+"/"+path.basename(icon.src));
  }
  // The shared HUD decides visibility, perspective and orientation. Only the
  // rasterization of moving chevrons is delegated to the display GPU.
  // Cache the stock readouts at their original pixel positions. Let the GPU
  // composite them. Preserve painter order for alerts and other skins.
  const textHeader=Buffer.alloc(4);
  let spritesEnabled=false, mask=0, revision=0;
  const stride=320*224*4;
  for (const [index,name] of ["drawCurrentSpeed","drawSetSpeed"].entries()) {
    const draw=h[name].bind(h), sprite=surface(index+1,320,224), ctx=sprite.getContext("2d");
    let previous=null;
    h[name]=(ui,skin,status)=>{
      if (!spritesEnabled) return draw(ui,skin,status);
      const left=index===0?canvas.width/2-160:0;
      const key=JSON.stringify([canvas.width,revision,ui.isMetric,index===0?Math.round(ui.speed):
        [ui.cruiseSet,ui.setSpeed,ui.setSpeedAssist,status]]);
      if (previous!==key) {
        const saved=h.ctx;
        ctx.setTransform(1,0,0,1,0,0);
        ctx.clearRect(0,0,320,224);
        ctx.translate(-left,0);
        h.ctx=ctx;
        try { draw(ui,skin,status); } finally { h.ctx=saved; }
        paint(sprite.data(),textOffset+4096+index*stride,index+1);
        previous=key;
      }
      mask|=1<<index;
    };
  }
  const header = Buffer.alloc(20+40*32);
  let count=0, cacheKey=null, painted=-Infinity;
  h.drawArFlowChevrons=(left,right,turn,rainbow,lifted)=>{
    for (const a of h.displayArrows(left,right,lifted)) {
      if (count>=40) break;
      const values=[a.mx,a.my,a.ux,a.uy,a.half,a.fade*h.arArrowOpacity,a.lift?3+a.lift:turn?1:rainbow?2:0,h.k];
      if (!values.every(Number.isFinite)) continue;
      values.forEach((v,i)=>header.writeFloatLE(v,20+count*32+4*i));
      count++;
    }
  };
  for await (const line of require("node:readline").createInterface({input:process.stdin})) {
    const {w,state,model,turn,skin,messages,show,clock} = JSON.parse(line);
    if (messages) window.carrotTranslate = s=>messages[s] || s;
    document.documentElement.dataset.skin = skin;
    if (canvas.width!==w) surface(0,w,600,canvas);
    h.setState(show ? state : null);
    h.setModel(model);
    h.setNavHint(turn ? {valid:true, guideAction:turn[0],symbol:turn[0]==="exit"?"出环":symbols[turn[0]],
      distM:turn[1],expires:performance.now()+500} : null);
    const now=performance.now()/1000;
    h.dt=Math.min(.1,Math.max(.001,now-h.now));
    h.now=now;
    h.fps=h.fps?h.fps*.95+.05/h.dt:1/h.dt;
    h.frame++;
    count=0;
    // Reuse only idle stock dashboards without a model or animated warning.
    const ui=state?.hud;
    const idle=!clock && !Object.values(ui?.e2e||{}).some(Boolean) && now>h.e2eUntil && skin==="sunnypilot" && !state.onroad && !ui?.onroad && !model?.ok && !turn &&
      !ui?.enabled && !ui?.active && !ui?.alert?.text1 && !ui?.alert?.text2 &&
      !Object.values(ui?.turnSignals||{}).some(Boolean) && !ui?.obstacles?.length;
    const key=idle ? JSON.stringify([w,skin,show,ui,model?.frame]) : null;
    if (key!==null && key===cacheKey && now-painted<.25 && !messages) {
      header.writeUInt32LE(0,16);
      process.stdout.write(header.subarray(0,20));
      continue;
    }
    cacheKey=key;
    painted=now;
    if (messages) revision++;
    mask=0;
    spritesEnabled=skin==="sunnypilot" && w>=800 && !ui?.alert?.text1 && !ui?.alert?.text2 &&
      (!ui?.alert?.size || ui.alert.size==="none") && !ui?.obstacles?.length &&
      !Object.values(ui?.turnSignals||{}).some(Boolean) && !ui?.roadName &&
      !Object.values(ui?.e2e||{}).some(Boolean) && now>h.e2eUntil;
    h.draw();
    textHeader.writeUInt32LE(mask);
    if(fs.writeSync(fd,textHeader,0,4,textOffset)!==4)throw Error("short text header");
    const rgba=canvas.data();
    if (rgba.length!==4*w*600) throw Error("invalid canvas");
    paint(rgba,0,0);
    if (++transfers%100===0 && process.env.DISPLAY_PROFILE==="1")
      console.error("HUD bytes",written/transfers,rgba.length);
    [h.tx,h.ty,1920/(h.zoom*h.frameW),1080/(h.zoom*h.frameH)].forEach((v,i)=>header.writeFloatLE(v,i*4));
    header.writeUInt32LE(count,16);
    process.stdout.write(header.subarray(0,20+32*count));
  }
}
run().catch(e=>{console.error(e);process.exit(1)});
