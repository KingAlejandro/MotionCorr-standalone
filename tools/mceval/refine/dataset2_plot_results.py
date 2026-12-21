"""Export the paired K3 comparisons from the final, unmodified result receipts."""
import argparse
import json
from pathlib import Path
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from .metrics import t_critical_975


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--fair',type=Path,required=True)
    parser.add_argument('--ledger',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    fair=json.loads(args.fair.read_text());ledger=json.loads(args.ledger.read_text())
    if fair['reference_arm']!='v1_grouped':raise ValueError('Expected the diagnostic-selected reference')
    seeds=sorted(fair['per_seed'],key=int)
    primary=[fair['per_seed'][s]['rho'] for s in seeds]
    secondary=fair['default_settings_comparison']['rho_by_seed']['values']
    colors=['#225ea8','#e6550d','#238b45']
    fig,axes=plt.subplots(1,2,figsize=(10,4.7),layout='constrained')
    ax=axes[0]
    for x,values in enumerate([primary,secondary]):
        n=len(values);half=t_critical_975(n-1)*np.std(values,ddof=1)/np.sqrt(n)
        ax.errorbar(x,np.mean(values),yerr=half,fmt='D',color='black',capsize=6,
                    markersize=5,label='Mean and 95% seed CI' if x==0 else None,zorder=2)
        for j,(seed,value,color) in enumerate(zip(seeds,values,colors)):
            ax.scatter(x+(j-1)*.06,value,color=color,s=36,zorder=3,
                       label=f'Seed {seed}' if x==0 else None)
    ax.axhline(1,color='.5',linestyle='--',linewidth=1)
    ax.set_xticks([0,1],['vs grouped v1\n(primary)','vs default v1\n(secondary)'])
    ax.set_xlim(-.4,1.4);ax.set_ylabel('Fixed v2 / v1 SSNR ratio, 8–2.5 Å')
    ax.set_title('Paired refinement quality');ax.legend(fontsize=8,loc='best')
    ax=axes[1];arms=['v1','v1_grouped','v2_capture_fix']
    for seed,color in zip(seeds,colors):
        values=[ledger['primary']['per_seed'][a][seed]['d143_A'] for a in arms]
        ax.plot(range(3),values,'o-',color=color,label=f'Seed {seed}',linewidth=1.2,markersize=5)
    ax.set_xticks(range(3),['Default v1','Grouped v1','Fixed v2'])
    ax.set_ylabel('Gold-standard d₀.₁₄₃ (Å; lower is better)')
    ax.set_title('Same particles and shared mask')
    for ax in axes:
        ax.spines[['top','right']].set_visible(False)
        ax.grid(axis='y',alpha=.2)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    fig.savefig(args.output,dpi=180)

if __name__=='__main__':main()
