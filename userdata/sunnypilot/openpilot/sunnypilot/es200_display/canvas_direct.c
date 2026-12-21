// Private glibc Node renderer only. No process-wide configuration.
// Reserve exactly one Skia raster allocation on the requesting JS thread.
#define _GNU_SOURCE
#include <stdint.h>
#include <stddef.h>
#include <stdatomic.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
extern void *__libc_malloc(size_t), *__libc_calloc(size_t,size_t), *__libc_realloc(void*,size_t);
extern void __libc_free(void*);
#define MAIN (1600*600*4)
#define TILE (320*224*4)
#define LABEL (MAIN+4096+65536+20*256*256*3+4096)
#define TOTAL (LABEL+2*TILE)
static _Atomic(unsigned char *) base;
static int owner=-1;
static dev_t device;
static ino_t inode;
static const size_t offset[]={0,LABEL,LABEL+TILE};
static _Atomic size_t live[3];
static _Thread_local int armed;
static _Thread_local size_t wanted;
static size_t (*usable)(void*);
__attribute__((constructor)) static void init(void){usable=dlsym(RTLD_NEXT,"malloc_usable_size");}
static int slot(void *p){
 unsigned char *start=atomic_load(&base);
 if(!start || (uintptr_t)p-(uintptr_t)start>=TOTAL)return -1;
 for(int i=0;i<3;i++)if(p==start+offset[i])return i;
 return -1;
}
static void *take(size_t n){
 if(!armed || n!=wanted)return NULL;
 int i=armed-1;armed=0;
 size_t zero=0;
 if(!atomic_compare_exchange_strong(&live[i],&zero,n))return NULL;
 return memset(base+offset[i],0,n);
}
void *malloc(size_t n){void *p=take(n);return p?p:__libc_malloc(n);}
void *calloc(size_t a,size_t b){
 size_t n;
 if(__builtin_mul_overflow(a,b,&n)){errno=ENOMEM;return NULL;}
 void *p=take(n);return p?p:__libc_calloc(a,b);
}
void free(void *p){
 int i=slot(p);
 if(i<0)__libc_free(p);else atomic_store(&live[i],0);
}
size_t malloc_usable_size(void *p){
 int i=slot(p);
 return i<0?(usable?usable(p):0):atomic_load(&live[i]);
}
void *realloc(void *p,size_t n){
 int i=slot(p);
 if(i<0)return __libc_realloc(p,n);
 if(!n){free(p);return NULL;}
 void *q=__libc_malloc(n);
 if(q){size_t old=atomic_load(&live[i]);memcpy(q,p,n<old?n:old);free(p);}
 return q;
}
typedef void *E,*V;
extern int napi_get_cb_info(E,V,size_t*,V*,V*,void**);
extern int napi_get_value_int32(E,V,int32_t*);
extern int napi_get_buffer_info(E,V,void**,size_t*);
extern int napi_create_function(E,const char*,size_t,V(*)(E,V),void*,V*);
extern int napi_create_uint32(E,uint32_t,V*);
static V control(E e,V info){
 V args[4],v;size_t count=4,n=0;void *p=NULL;
 int fd,i,len;int result=0;
 armed=0;
 if(napi_get_cb_info(e,info,&count,args,NULL,NULL)||count<3||
    napi_get_value_int32(e,args[0],&fd)||napi_get_value_int32(e,args[1],&i)||
    napi_get_value_int32(e,args[2],&len)||i<0||i>2||len<=0||
    (i?len!=TILE:(len<640*2400||len>MAIN||len%2400)))goto done;
 // Only an arm request may establish a mapping. The parent seals the
 // extent before sending the fd. Never resize or unmap a live Skia bitmap.
 if(count==3){
  struct stat st;
  const int required=F_SEAL_GROW|F_SEAL_SHRINK;
  int seals=fcntl(fd,F_GET_SEALS);
  if(seals<0 || (seals&required)!=required || fstat(fd,&st) ||
     st.st_size!=TOTAL || !S_ISREG(st.st_mode))goto done;
  if(!base){
   void *m=mmap(NULL,TOTAL,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
   if(m==MAP_FAILED)goto done;
   owner=fd;device=st.st_dev;inode=st.st_ino;
   base=m;
  }
  if(fd!=owner || device!=st.st_dev || inode!=st.st_ino || atomic_load(&live[i]))goto done;
  // No N-API calls while armed: even a temporary allocation of the
  // requested size on the JS thread could consume the reservation.
  if(napi_create_uint32(e,1,&v))return NULL;
  wanted=len;armed=i+1;
  return v;
 }else if(fd==owner && base && !napi_get_buffer_info(e,args[3],&p,&n)){
  result=slot(p)==i && n==(size_t)len && n==atomic_load(&live[i]);
 }
done:
 return napi_create_uint32(e,result,&v)?NULL:v;
}
V napi_register_module_v1(E e,V exports){
 V fn;return napi_create_function(e,"raster",6,control,NULL,&fn)?NULL:fn;
}
