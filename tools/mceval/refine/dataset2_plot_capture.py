"""Render the retained movie-0 diagnostic using identical filter/contrast.

Fetch v1.mrc, v2_unfixed.mrc and v2_fixed.mrc to --input-dir first.
"""
import argparse
from pathlib import Path
import numpy as np
from scipy.ndimage import gaussian_filter
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from tools.mceval.refine.common import read_mrc_2d
parser=argparse.ArgumentParser();parser.add_argument('--input-dir',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
p=args.input_dir;labels=['v1','v2_unfixed','v2_fixed']
images=[]
for label in labels:
 a=read_mrc_2d(p/(label+'.mrc'))[0]
 a=gaussian_filter(a,3)-gaussian_filter(a,50)
 images.append(a[512:1536,928:1952])
lo,hi=np.quantile(images[0],[.01,.99])
fig,axes=plt.subplots(1,3,figsize=(12,4.8))
for ax,a,title in zip(axes,images,['v1 | CTF CC 0.136, fit 3.52 Å','Unfixed v2 | CC 0.023, fit 717 Å','Fixed v2 | CC 0.159, fit 3.31 Å']):
 ax.imshow(a,cmap='gray',vmin=lo,vmax=hi);ax.set_title(title,fontsize=10);ax.axis('off')
fig.suptitle('EMPIAR-10579 movie 0: same central crop, noDW, same filter and contrast')
fig.subplots_adjust(bottom=.12,top=.86,wspace=.03)
fig.text(.5,.03,'Gaussian 3–50 px spatial band; 1024 × 1024-pixel crop; limits = v1 1st–99th percentiles',ha='center',fontsize=9)
fig.savefig(args.output,dpi=180)
