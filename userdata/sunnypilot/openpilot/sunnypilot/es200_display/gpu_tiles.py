"""Fixed GPU-visible tile slots. Only refresh a slot when its decoded tile changes."""
import numpy as np

TILE_BYTES=256*256*3
MAP_BYTES=20*TILE_BYTES+65536

class TileAtlas:
  def __init__(self, backend, shared, offset):
    self.backend = backend
    self.meta = np.ndarray((24,),np.int32,shared,offset)
    self.tiles = np.ndarray((20,256,256,3),np.uint8,shared,offset+65536)
    self.slots = list(self.tiles)
    self.keys = [None]*20
    # <=20 visible tiles. Keep one extra viewport for newly decoded tiles.
    backend._max_tiles = 40
    # Cache antialiased icon and GPS label, including translucent backgrounds.
    sprites = np.ndarray((2,5440,4),np.uint8,shared,offset+128)
    for state in range(2):
      images=[]
      for level in (0,255):
        frame=np.full((144,320,3),level,np.uint8)
        backend.markers(frame,320,144,bool(state))
        images.append(np.concatenate([frame[52:92,140:180].reshape(-1,3),frame[10:42,194:314].reshape(-1,3)]))
      black,white=images
      sprites[state,:,:3]=black
      sprites[state,:,3]=255-(white[:,0]-black[:,0])

  def update(self,width,state):
    z,n,cx,cy,gps=self.backend.tile_view(state)
    left=round(cx-width/2)
    top=round(cy-300)
    self.meta.fill(-1)
    self.meta[:4]=[left%256,top%256,int(gps),0]
    for j in range((top%256+599)//256+1):
      for i in range((left%256+width-1)//256+1):
        x,y=left//256+i,top//256+j
        if not (0<=x<n and 0<=y<n):continue
        key=(z,x,y)
        tile=self.backend._request_tile(key)
        if tile is None:continue
        idx=(y%4)*5+x%5
        if self.slots[idx] is not tile:
          self.backend.share_slot(key,self.keys[idx],tile,self.slots[idx])
          self.keys[idx]=key
        self.meta[4+j*5+i]=idx
        self.meta[3]=1
