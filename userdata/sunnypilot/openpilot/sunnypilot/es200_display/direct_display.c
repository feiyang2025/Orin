/* DRIVE OS 6.x isolated H264 worker, 1600x600 RGBA only. No access to control messages. */
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <nvscibuf.h>
#include <nvscisync.h>
typedef void *Ctx;
#define API(f,...) extern int NvMediaIEP##f(__VA_ARGS__)
API(RegisterNvSciBufObj,Ctx,NvSciBufObj);
API(UnregisterNvSciBufObj,Ctx,NvSciBufObj);
API(FillNvSciSyncAttrList,Ctx,NvSciSyncAttrList,int);
API(RegisterNvSciSyncObj,Ctx,int,NvSciSyncObj);
API(UnregisterNvSciSyncObj,Ctx,NvSciSyncObj);
API(FillNvSciBufAttrList,int,NvSciBufAttrList);
API(SetNvSciSyncObjforEOF,Ctx,NvSciSyncObj);
API(SetConfiguration,Ctx,void*);
API(FeedFrame,Ctx,NvSciBufObj,void*,int);
API(BitsAvailable,Ctx,uint32_t*,int,uint32_t);
API(GetBits,Ctx,uint32_t*,uint32_t,void*,void*);
#define C(f) do{int e=(f);if(e){fprintf(stderr,"%s failed %x\n",#f,e);exit(1);}}while(0)
#define KV(k,v) {k,&v,sizeof(v)}
#define D(f,...) extern int NvMedia2D##f(__VA_ARGS__)
D(Create,Ctx*,void*);
D(Destroy,Ctx);
D(FillNvSciBufAttrList,Ctx,NvSciBufAttrList);
D(RegisterNvSciBufObj,Ctx,NvSciBufObj);
D(UnregisterNvSciBufObj,Ctx,NvSciBufObj);
D(FillNvSciSyncAttrList,Ctx,NvSciSyncAttrList,int);
D(RegisterNvSciSyncObj,Ctx,int,NvSciSyncObj);
D(UnregisterNvSciSyncObj,Ctx,NvSciSyncObj);
D(GetComposeParameters,Ctx,uint32_t*);
D(SetSrcNvSciBufObj,Ctx,uint32_t,uint32_t,NvSciBufObj);
D(SetDstNvSciBufObj,Ctx,uint32_t,NvSciBufObj);
D(SetNvSciSyncObjforEOF,Ctx,uint32_t,NvSciSyncObj);
D(Compose,Ctx,uint32_t,void*);
D(GetEOFNvSciSyncFence,Ctx,void*,NvSciSyncFence*);

Ctx vic;
Ctx ctx;
NvSciBufModule bm;
NvSciBufObj rgba(uint32_t w,uint32_t h){
 NvSciBufAttrList a,r,conf=NULL;
 C(NvSciBufAttrListCreate(bm,&a));
 C(NvMedia2DFillNvSciBufAttrList(vic,a));
 bool cpu=true;
 NvSciBufType type=NvSciBufType_Image;
 NvSciBufAttrKeyValuePair ty=KV(NvSciBufGeneralAttrKey_Types,type);
 C(NvSciBufAttrListSetAttrs(a,&ty,1));
 uint32_t count=1;
 NvSciBufAttrValImageLayoutType layout=NvSciBufImage_PitchLinearType;
 NvSciBufAttrValColorFmt fmt=NvSciColor_A8B8G8R8;
 NvSciBufAttrValImageScanType scan=NvSciBufScan_ProgressiveType;
 NvSciBufAttrKeyValuePair kv[]={
 KV(NvSciBufGeneralAttrKey_NeedCpuAccess,cpu),KV(NvSciBufImageAttrKey_Layout,layout),
 KV(NvSciBufImageAttrKey_PlaneCount,count),KV(NvSciBufImageAttrKey_PlaneColorFormat,fmt),
 KV(NvSciBufImageAttrKey_PlaneWidth,w),KV(NvSciBufImageAttrKey_PlaneHeight,h),KV(NvSciBufImageAttrKey_ScanType,scan)};
 for(int i=0;i<7;i++){int err=NvSciBufAttrListSetAttrs(a,kv+i,1);if(err){fprintf(stderr,"attr %d err %x\n",i,err);exit(1);}}
 C(NvSciBufAttrListReconcile(&a,1,&r,&conf));
 NvSciBufObj obj;
 C(NvSciBufObjAlloc(r,&obj));C(NvMedia2DRegisterNvSciBufObj(vic,obj));
 NvSciBufAttrListFree(a);NvSciBufAttrListFree(r);
 return obj;
}

NvSciBufObj image(uint32_t w,uint32_t h){
 NvSciBufAttrList a,r,conf=NULL;
 C(NvSciBufAttrListCreate(bm,&a));
 C(NvMediaIEPFillNvSciBufAttrList(0,a));
 NvSciBufAttrList va;
 C(NvSciBufAttrListCreate(bm,&va));
 C(NvMedia2DFillNvSciBufAttrList(vic,va));
 bool cpu=false;
 NvSciBufType type=NvSciBufType_Image;
 NvSciBufAttrKeyValuePair ty=KV(NvSciBufGeneralAttrKey_Types,type);
 C(NvSciBufAttrListSetAttrs(a,&ty,1));
 uint32_t count=2, widths[2]={w,w/2}, heights[2]={h,h/2};
 NvSciBufAttrValImageLayoutType layout=NvSciBufImage_BlockLinearType;
 NvSciBufAttrValColorFmt fmt[2]={NvSciColor_Y8,NvSciColor_V8U8};
 NvSciBufAttrValImageScanType scan=NvSciBufScan_ProgressiveType;
 NvSciBufAttrKeyValuePair kv[]={
 KV(NvSciBufGeneralAttrKey_NeedCpuAccess,cpu),KV(NvSciBufImageAttrKey_Layout,layout),
 KV(NvSciBufImageAttrKey_PlaneCount,count),KV(NvSciBufImageAttrKey_PlaneColorFormat,fmt),
 KV(NvSciBufImageAttrKey_PlaneWidth,widths),KV(NvSciBufImageAttrKey_PlaneHeight,heights),KV(NvSciBufImageAttrKey_ScanType,scan)};
 for(int i=0;i<7;i++){int err=NvSciBufAttrListSetAttrs(a,kv+i,1);if(err){fprintf(stderr,"attr %d err %x\n",i,err);exit(1);}}
 C(NvSciBufAttrListSetAttrs(va,&ty,1));
 NvSciBufAttrList attrs[]={a,va};
 C(NvSciBufAttrListReconcile(attrs,2,&r,&conf));
 NvSciBufAttrListFree(va);
 NvSciBufObj obj;
 C(NvSciBufObjAlloc(r,&obj));C(NvMediaIEPRegisterNvSciBufObj(ctx,obj));
 NvSciBufAttrListFree(a);NvSciBufAttrListFree(r);
 return obj;
}
#include <nvscibuf.h>
#include <stdio.h>
#include <stdbool.h>
#include <stdint.h>
extern void *NvMediaIEPCreateEx(int, const void*,NvSciBufSurfSampleType,NvSciBufSurfBPC,uint8_t,int);
extern void NvMediaIEPDestroy(void*);
struct Init {
 uint16_t width,res0,height,res1;
 bool limited;
 uint32_t num,den;
 uint8_t profile;
 bool extended;
 uint32_t extprofile;
 uint8_t level,references;
 uint8_t optional[512];
};
/* Local ABI declarations use only the documented mandatory fields. Refuse
 * other NvMedia versions before passing any configuration structures. */
API(GetVersion,void*);
D(GetVersion,void*);
int run_display(int kbps, int (*draw)(void*,int),int (*consume)(void*,int)){
 uint32_t ver_iep[16]={0},ver_vic[16]={0};
 C(NvMediaIEPGetVersion(ver_iep));
 C(NvMedia2DGetVersion(ver_vic));
 if(ver_iep[0]!=0x00020001 || ver_vic[0]!=8)return 4;
 uint8_t *base=malloc(7840000);
 if(!base || kbps<500 || kbps>20000)return 2;
 const struct Init init={.width=1600,.height=600,.num=20,.den=1,.profile=66,.level=40,.references=1};
 void *enc=NvMediaIEPCreateEx(0,&init,NvSciSurfSampleType_420,NvSciSurfBPC_8,4,0);

 if(!enc)return 2;
 ctx=enc;
 C(NvSciBufModuleOpen(&bm));
 C(NvMedia2DCreate(&vic,NULL));
 NvSciBufObj source=rgba(1600,600);
 NvSciBufObj in=image(1600,600);
 C(NvMedia2DRegisterNvSciBufObj(vic,in));
 NvSciSyncModule sm;NvSciSyncCpuWaitContext wc;
 C(NvSciSyncModuleOpen(&sm));C(NvSciSyncCpuWaitContextAlloc(sm,&wc));
 NvSciSyncAttrList lists[2],r,conf=NULL;
 C(NvSciSyncAttrListCreate(sm,&lists[0]));C(NvSciSyncAttrListCreate(sm,&lists[1]));
 C(NvMediaIEPFillNvSciSyncAttrList(ctx,lists[0],0));
 bool cpu=true;uint64_t perm=NvSciSyncAccessPerm_WaitOnly;
 NvSciSyncAttrKeyValuePair kv[]={KV(NvSciSyncAttrKey_NeedCpuAccess,cpu),KV(NvSciSyncAttrKey_RequiredPerm,perm)};
 C(NvSciSyncAttrListSetAttrs(lists[1],kv,2));
 C(NvSciSyncAttrListReconcile(lists,2,&r,&conf));
 NvSciSyncObj sync;C(NvSciSyncObjAlloc(r,&sync));C(NvMediaIEPRegisterNvSciSyncObj(ctx,1,sync));

 /* CBR, 20-frame GOP, no B frames, remaining optional fields disabled. */
 NvSciSyncAttrList vlist[2],vr,vconf=NULL;
 C(NvSciSyncAttrListCreate(sm,&vlist[0]));C(NvSciSyncAttrListCreate(sm,&vlist[1]));
 C(NvMedia2DFillNvSciSyncAttrList(vic,vlist[0],0));
 
 C(NvSciSyncAttrListSetAttrs(vlist[1],kv,2));
 C(NvSciSyncAttrListReconcile(vlist,2,&vr,&vconf));
 NvSciSyncObj done;C(NvSciSyncObjAlloc(vr,&done));C(NvMedia2DRegisterNvSciSyncObj(vic,1,done));

 struct {uint32_t features,gop,rc_mode,bframes,bitrate,reserved[251];} cfg={0,20,0,0,kbps*1000,{0}};
 C(NvMediaIEPSetConfiguration(ctx,&cfg));
 C(NvMediaIEPSetNvSciSyncObjforEOF(ctx,sync));
 
 
 uint32_t pic[256]={4};
 struct {uint8_t* p;uint32_t bytes,capacity;} bits={base+3840000,0,4000000};

 void *ptr=NULL;
 C(NvSciBufObjGetCpuPtr(source,&ptr));
 NvSciBufAttrList props;
 C(NvSciBufObjGetAttrList(source,&props));
 NvSciBufAttrKeyValuePair pitch={.key=NvSciBufImageAttrKey_PlanePitch};
 C(NvSciBufAttrListGetAttrs(props,&pitch,1));
 if (*(uint32_t*)pitch.value !=6400) return 7;
 for(uint32_t i=0;;i=1){
  int command=draw(ptr,i);
  if(command<0)break;
 uint32_t params;uint64_t result[64]={0};
 C(NvMedia2DGetComposeParameters(vic,&params));
 C(NvMedia2DSetSrcNvSciBufObj(vic,params,0,source));
 C(NvMedia2DSetDstNvSciBufObj(vic,params,in));
 C(NvMedia2DSetNvSciSyncObjforEOF(vic,params,done));
 C(NvMedia2DCompose(vic,params,result));
 NvSciSyncFence fence=NvSciSyncFenceInitializer;
 C(NvMedia2DGetEOFNvSciSyncFence(vic,result,&fence));
 C(NvSciSyncFenceWait(&fence,wc,1000000));NvSciSyncFenceClear(&fence);

  pic[0]=(command?4:1);
  C(NvMediaIEPFeedFrame(ctx,in,pic,0));
  uint32_t len=0;
  C(NvMediaIEPBitsAvailable(ctx,&len,1,1000));
  bits.bytes=0;
  C(NvMediaIEPGetBits(ctx,&len,1,&bits,NULL));
  if(!len||len>4000000)return 3;
  if(consume(bits.p,len))break;
 }

 draw(ptr,-1);
 C(NvMedia2DUnregisterNvSciSyncObj(vic,done));NvSciSyncObjFree(done);
 NvSciSyncAttrListFree(vr);NvSciSyncAttrListFree(vlist[0]);NvSciSyncAttrListFree(vlist[1]);
 C(NvMedia2DUnregisterNvSciBufObj(vic,in));C(NvMedia2DUnregisterNvSciBufObj(vic,source));NvSciBufObjFree(source);
 C(NvMedia2DDestroy(vic));
 C(NvMediaIEPUnregisterNvSciSyncObj(ctx,sync));NvSciSyncObjFree(sync);
 NvSciSyncAttrListFree(r);NvSciSyncAttrListFree(lists[0]);NvSciSyncAttrListFree(lists[1]);
 NvSciSyncCpuWaitContextFree(wc);NvSciSyncModuleClose(sm);
 C(NvMediaIEPUnregisterNvSciBufObj(ctx,in));NvSciBufObjFree(in);
 NvMediaIEPDestroy(ctx);NvSciBufModuleClose(bm);free(base);
 return 0;
}