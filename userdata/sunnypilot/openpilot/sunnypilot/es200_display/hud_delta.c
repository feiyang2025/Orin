// Minimal Node-API declarations for the target's private ARM64 Node runtime.
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
typedef void *env_t,*value_t,*info_t;
typedef value_t (*fun_t)(env_t,info_t);
extern int napi_get_cb_info(env_t,info_t,size_t*,value_t*,value_t*,void**);
extern int napi_get_buffer_info(env_t,value_t,void**,size_t*);
extern int napi_get_value_int32(env_t,value_t,int32_t*);
extern int napi_create_function(env_t,const char*,size_t,fun_t,void*,value_t*);
extern int napi_create_uint32(env_t,uint32_t,value_t*);
extern int napi_throw_error(env_t,const char*,const char*);

#define CAP (1600*600*4)
// One renderer process per display session. The parent consumes only after
// the frame header arrives; it sends the next request after cudaStreamSynchronize.
static value_t update(env_t env,info_t info){
 static unsigned char *dst;
 static int owner=-1;
 static size_t capacity=0;
 int32_t fd,start=0;
 value_t argv[3],result;
 size_t argc=3,n;
 void *data;
 if(napi_get_cb_info(env,info,&argc,argv,NULL,NULL)||(argc!=2&&argc!=3)||
    (argc==3 && (napi_get_value_int32(env,argv[2],&start)||start<0))||
    napi_get_value_int32(env,argv[0],&fd)||fd<0||
    napi_get_buffer_info(env,argv[1],&data,&n)||!data||n>CAP||!n)goto bad;
 if(!dst){
  struct stat st;
  if(fstat(fd,&st)||st.st_size<CAP||st.st_size>16*1024*1024)goto bad;
  capacity=st.st_size;
  void *map=mmap(NULL,capacity,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
  if(map==MAP_FAILED)goto bad;
  dst=map;owner=fd;
 }
 if(fd!=owner||(size_t)start+n>capacity)goto bad;
 unsigned char *src=data;
 uint32_t bytes=0;
 for(size_t off=0;off<n;off+=256){
  size_t len=n-off<256?n-off:256;
  if(memcmp(dst+start+off,src+off,len)){
   // Skip unchanged 16-byte groups before testing individual RGBA pixels.
   size_t j=0;
   for(;j+16<=len;j+=16){
    unsigned char *to=dst+start+off+j,*from=src+off+j;
    if(!memcmp(to,from,16))continue;
    for(size_t k=0;k<16;k+=4){
     uint32_t a,b;
     memcpy(&a,from+k,4);
     memcpy(&b,to+k,4);
     if(a!=b){memcpy(to+k,&a,4);bytes+=4;}
    }
   }
   for(;j<len;j++){
    if(dst[start+off+j]!=src[off+j]){
     dst[start+off+j]=src[off+j];bytes++;
    }
   }
  }
 }
 if(!napi_create_uint32(env,bytes,&result))return result;
bad:
 napi_throw_error(env,NULL,"HUD shared buffer update failed");
 return NULL;
}
__attribute__((visibility("default"))) value_t napi_register_module_v1(env_t env,value_t exports){
 value_t function;
 return napi_create_function(env,"update",6,update,NULL,&function)?NULL:function;
}
