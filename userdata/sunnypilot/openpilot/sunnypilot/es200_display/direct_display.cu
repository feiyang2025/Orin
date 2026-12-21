__device__ int clamp8(int v){return max(0,min(v,255));}
__device__ int pixel(const unsigned char *im,int x,int y,int j){
 int k=1920*1080+1920*(y/2)+(x&~1);
 int Y=max(0,int(im[y*1920+x])-16)*1220542,U=int(im[k])-128,V=int(im[k+1])-128;
 return clamp8((Y+(j==0?1673527*V:j==1?-409993*U-852492*V:2116026*U)+524288)>>20);
}
extern "C" __global__ void blend(const unsigned char* im,const unsigned char* hud,unsigned char* dst,int n,int ox,int ow,float tx,float ty,float sx,float sy,int count){
 int i=blockIdx.x*blockDim.x+threadIdx.x;
 if(i>=n)return;
 int x=i%1600-ox,y=i/1600;
 if(x<0 || x>=ow){
  int mw=1600-ow, mx=ox?x+ox:x-ow;
  const unsigned char *atlas=hud+4*n+4096;
  const int *meta=(const int*)atlas;
  int tx=mx+meta[0],ty=y+meta[1],slot=meta[4+(ty>>8)*5+(tx>>8)];
  int px=mx-mw/2+20,py=y-280;
  int glyph=(px>=0 && px<40 && py>=0 && py<40)?py*40+px:-1;
  if(mx>=mw-126 && mx<mw-6 && y>=10 && y<42)glyph=1600+(y-10)*120+mx-mw+126;
  bool grid=!meta[3] && (!(mx%48)||!(y%48));
  for(int j=0;j<3;j++){
   int p=grid?(j==0?32:j==1?44:58):(j==0?20:j==1?27:36);
   if(slot>=0 && slot<20)p=atlas[65536+3*(slot*65536+(ty&255)*256+(tx&255))+j];
   if(glyph>=0){
    const unsigned char* icon=atlas+128+4*(meta[2]*5440+glyph);
    p=min(255,int(icon[j])+(p*(255-icon[3])+127)/255);
   }
   dst[4*i+j]=p;
  }
  dst[4*i+3]=255;return;
 }
 float fx=(x+.5f-tx)*sx-.5f,fy=(y+.5f-ty)*sy-.5f;
 bool camera=x>=0 && x<ow && fx>=-.5f && fy>=-.5f && fx<1919.5f && fy<1079.5f;
 int u=max(0,min(1918,int(fx))),v=max(0,min(1078,int(fy)));
 fx=fminf(1.f,fmaxf(0.f,fx-u));fy=fminf(1.f,fmaxf(0.f,fy-v));
 int idx=y*ow+x;
 // The last 4 KiB contain bounded, screen-space chevron commands.
 // Rasterize in registers so cached HUD pixels remain immutable.
 float opacity=0,red=0,green=0,blue=0;
 if(count && camera && hud[4*idx+3]<210){
  const float* cmd=(const float*)(hud+4*n);
  for(int k=0;k<count;k++,cmd+=8){
   float dx=x+.5f-cmd[0],dy=y+.5f-cmd[1],h=cmd[4];
   if(fabsf(dy)>1.95f*h || fabsf(dx)>1.6f*h)continue;
   float u=fabsf(dy*cmd[2]-dx*cmd[3]),v=-(dx*cmd[2]+dy*cmd[3]);
   float lift=fmaxf(0.f,cmd[6]-3.f);
   if(lift==0.f && hud[4*idx+3]>=160)continue;
   if(lift>0.f){
    float sy=(dy-54.f*cmd[7]*lift)/.30f;
    float shade=.38f*cmd[5]*lift*fmaxf(0.f,1.f-sqrtf(dx*dx+sy*sy)/h);
    if(shade>opacity){opacity=shade;red=255;green=211;blue=80;}
    v+=.6875f*h*lift;
   }
   float back=.36f+.35875f*lift, thick=.32f+.33625f*lift;
   float sd=fmaxf(fmaxf(back/.92f*u-v,v-thick*h-back*u),u-.92f*h-.08f*(v-back*h)/thick);
   float radius=fmaxf(1.f,fminf(.23f*h,16.f*cmd[7]));
   if(sd>radius*2.f)continue;
   float coverage=fminf(1.f,fmaxf(0.f,1.f-sd));
   float glow=.45f*__expf(-sd*sd/(radius*radius));
   float alpha=cmd[5]*(coverage+(1.f-coverage)*glow);
   if(alpha<=opacity)continue;
   opacity=alpha;
   float t=fminf(1.f,fmaxf(0.f,v/((back+thick)*h)));
   if(cmd[6]==1.f || lift>0.f){red=255-11*t;green=237-53*t;blue=154-104*t;}
   else if(cmd[6]==2.f){red=255-31*t;green=255-13*t;blue=255-t;}
   else{red=255-138*t;green=255-12*t;blue=255-29*t;}
  }
 }
 const unsigned char *text=hud+4*n+4096+65536+20*256*256*3;
 const unsigned char *label=0;
 if(y<224){
  int mask=text[0],lx=x-ow/2+160;
  if((mask&1) && lx>=0 && lx<320)label=text+4096+4*(y*320+lx);
  else if((mask&2) && x<200)label=text+4096+4*((224+y)*320+x);
 }
 for(int j=0;j<3;j++){
  int p=0;
  if(camera){
   float t=pixel(im,u,v,j)*(1-fx)+pixel(im,u+1,v,j)*fx;
   float b=pixel(im,u,v+1,j)*(1-fx)+pixel(im,u+1,v+1,j)*fx;
   p=int(t*(1-fy)+b*fy+.5f);
  }
  int lo=hud[4*idx+j];
  int trans=255-int(hud[4*idx+3]);
  int bg=min(255,lo+(p*trans+127)/255);
  float fg=j==0?red:j==1?green:blue;
  int out=clamp8(int(bg+opacity*(fg-bg)+.5f));
  if(label)out=min(255,int(label[j])+(out*(255-label[3])+127)/255);
  dst[4*i+j]=out;
 }
 dst[4*i+3]=255;
}