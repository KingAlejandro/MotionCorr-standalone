"""Compact diagnostics and phase-randomisation receipts for the K3 run."""
import json
from pathlib import Path
import re
import numpy as np
from .dataset2_download import ROOT
from .metrics import parse_postprocess_star, band_mean_fsc, paired_seed_stats

COLUMNS={
    'corrected':'_rlnFourierShellCorrelationCorrected',
    'unmasked':'_rlnFourierShellCorrelationUnmaskedMaps',
    'phase_randomised':'_rlnCorrectedFourierShellCorrelationPhaseRandomizedMaskedMaps',
}

def main():
    out={'engine_diagnostics':{},'timing':{},'phase_check':{}}
    movies=json.loads((ROOT/'movies.json').read_text())
    for arm in ('v1','v1_rerun','v2'):
        records=[json.loads((ROOT/'logs'/(m['stem']+'.json')).read_text()) for m in movies]
        walls=[next(x['wall_s'] for x in rec if x['arm']==arm) for rec in records]
        out['timing'][arm]={**paired_seed_stats(walls),'total_s':sum(walls),
            'description':'CLI wall per pre-corrected movie; excludes common conversion; shared host'}
        logs=[(ROOT/'logs'/arm/(m['stem']+'.log')).read_text() for m in movies]
        if arm=='v2':
            iters=[int(re.search(r'iters=(\d+)',s)[1]) for s in logs]
            b=[float(re.search(r'B_mot=([\d.eE+-]+)',s)[1]) for s in logs]
            out['engine_diagnostics'][arm]=dict(n=len(logs),iteration_limit_count=sum(x==80 for x in iters),
                B_mot_A2=paired_seed_stats(b),tile_spread_warning_count=sum('intra-tile displacement spread' in s for s in logs))
        else:
            out['engine_diagnostics'][arm]=dict(n=len(logs),local_fit_fallback_count=sum('too few valid local trajectories' in s for s in logs))
    for label,band in {'8_5A':(8,5),'5_3p5A':(5,3.5),'4_2p8A':(4,2.8),'3_2p5A':(3,2.5)}.items():
        row={}
        for arm in ('v1','v1_rerun','v2','v1_noise05','v1_noise20'):
            samples={name:[] for name in COLUMNS}
            for seed in (101,202,303):
                p=ROOT/'proj'/arm/f'PostProcess_seed{seed}'/'postprocess.star'
                if not p.exists():continue
                data=parse_postprocess_star(p)
                for name,col in COLUMNS.items():samples[name].append(band_mean_fsc(data,*band,col=col))
            row[arm]={name:paired_seed_stats(values) for name,values in samples.items() if values}
        out['phase_check'][label]=row
    (ROOT/'diagnostics.json').write_text(json.dumps(out,indent=2)+'\n')
    print(json.dumps(out['engine_diagnostics'],indent=2))

if __name__=='__main__':main()
