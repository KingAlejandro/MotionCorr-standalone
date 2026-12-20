"""Plot the complete paired-seed polishing comparison."""
from pathlib import Path
import json
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
S=Path('/mnt/clathrin/alex-research-20261219/polish')
r=json.loads((S/'results.json').read_text())
assert r['complete'], 'Do not plot an incomplete seed census'
keys=['v2/v1','v2_polish/v1_polish','v1_polish/v1','v2_polish/v2']
labels=['v2 / v1, before polishing','v2 / v1, after polishing','v1: polished / before','v2: polished / before']
fig,ax=plt.subplots(figsize=(7.2,3.1),layout='constrained')
colors=['#646b73','#136f89','#8065a2','#af653d']
for i,(key,color) in enumerate(zip(keys,colors)):
 stat=r['comparisons'][key]['summary'];assert stat['n']==3
 vals=stat['values']
 ax.scatter(vals,np.array([i-.10,i,i+.10]),s=20,color=color,alpha=.55,zorder=3)
 ax.errorbar(stat['mean'],i,xerr=stat['sd'],fmt='o',color=color,capsize=4,lw=1.8,ms=6,zorder=4)
 ax.annotate(f"{stat['mean']:.3f} ± {stat['sd']:.3f}",(stat['mean']+stat['sd'],i),xytext=(10,0),textcoords='offset points',va='center',fontsize=10,color=color)
ax.axvline(1,color='#999999',lw=1,ls='--')
ax.set_yticks(range(4),labels,fontsize=10)
ax.set_ylim(3.55,-.55)
lo=min(1.,min(r['comparisons'][k]['summary']['min'] for k in keys))
hi=max(r['comparisons'][k]['summary']['max'] for k in keys)
span=max(.1,hi-lo)
ax.set_xlim(lo-.05*span,hi+.65*span)
ax.set_xlabel('Half-map SSNR ratio ρ · mean ± SD, three paired seeds',fontsize=10)
ax.tick_params(axis='y',length=0,pad=9)
ax.spines[['top','right','left']].set_visible(False)
ax.grid(axis='x',alpha=.15)
fig.savefig(S/'summary.png',dpi=180)
fig.savefig(S/'summary.svg')
