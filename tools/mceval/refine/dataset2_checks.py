"""Real-input preprocessing parity and deposited-coordinate orientation probe."""
import json,time,struct,sys,subprocess
from pathlib import Path
import numpy as np,tifffile
from scipy.ndimage import map_coordinates
from .dataset2_prepare import bin_frame
from .common import read_mrc_2d,read_star_loop
r=Path('/mnt/clathrin/alex-research-20261219/dataset2')
m=json.loads((r/'movies.json').read_text())[0]
p=r/'verify.mrcs'
subprocess.run([str(r/'bin_k3'),str(r/'raw'/m['file']),str(r/'assets/oriented_gain.mrc'),str(p)],check=True)
g,_,_=read_mrc_2d(r/'assets/oriented_gain.mrc')
a=np.memmap(p,dtype='<f4',mode='r',offset=1024,shape=(76,2046,2880))
checks=[]
with tifffile.TiffFile(r/'raw'/m['file']) as t:
 for z in (0,37,75):
  x=bin_frame(t.pages[z].asarray(maxworkers=1)[::-1],g)
  y=a[z];err=float(np.linalg.norm(x-y)/np.linalg.norm(x));checks.append(dict(frame=z,relative_RMSE=err,max_abs=float(np.max(np.abs(x-y)))))
(r/'preprocess_parity.json').write_text(json.dumps(checks,indent=2)+'\n');print('PREPROCESS',checks,flush=True)
del a
p.unlink()
assert all(x['relative_RMSE'] <= 1e-6 for x in checks)
while not (r/'arms/v1'/(m['stem']+'.mrc')).exists():time.sleep(1)
im,_,_=read_mrc_2d(r/'arms/v1'/(m['stem']+'.mrc'))
c,rows=read_star_loop(r/'assets/coords.star','particles')
xy=np.array([[float(row[0]),float(row[1])] for row in rows if m['stem'] in row[2]])
q=np.arange(-120,121);yy,xx=np.meshgrid(q,q,indexing='ij');rr=np.hypot(xx,yy)
profile={}
for label,flip in [('deposited',False),('y_reflected',True)]:
 avg=np.zeros_like(rr)
 for x,y in xy:
  if flip:y=im.shape[0]-1-y
  avg+=map_coordinates(im,[yy+y,xx+x],order=1,mode='reflect')/len(xy)
 ring=avg[(rr>48)&(rr<78)].mean();bg=avg[(rr>90)&(rr<115)].mean()
 profile[label]=dict(ring_minus_background=float(ring-bg),pixel_sd=float(im.std()),n=len(xy))
(r/'coordinate_orientation.json').write_text(json.dumps(profile,indent=2)+'\n');print('COORDINATES',profile)
