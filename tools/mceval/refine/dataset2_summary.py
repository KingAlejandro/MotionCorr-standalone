"""Compact diagnostics and phase-randomisation receipts for the K3 run."""
import json
import argparse
from pathlib import Path
import re
import numpy as np
from .dataset2_download import ROOT
from .metrics import parse_postprocess_star, band_mean_fsc, paired_seed_stats

COLUMNS={
    'corrected':'_rlnFourierShellCorrelationCorrected',
    'unmasked':'_rlnFourierShellCorrelationUnmaskedMaps',
    'masked':'_rlnFourierShellCorrelationMaskedMaps',
    'phase_randomised':'_rlnCorrectedFourierShellCorrelationPhaseRandomizedMaskedMaps',
}

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--v2-arm',default='v2')
    parser.add_argument('--include-grouped',action='store_true');args=parser.parse_args()
    out={'engine_diagnostics':{},'timing':{},'phase_check':{}}
    movies=json.loads((ROOT/'movies.json').read_text())
    for arm in ('v1','v1_rerun','v2'):
        records=[json.loads((ROOT/'logs'/(m['stem']+'.json')).read_text()) for m in movies]
        walls=[next(x['wall_s'] for x in rec if x['arm']==arm) for rec in records]
        out['timing'][arm]={**paired_seed_stats(walls),'median_s':float(np.median(walls)),'total_s':sum(walls),
            'description':'CLI wall per pre-corrected movie; excludes common conversion; shared host'}
        logs=[(ROOT/'logs'/arm/(m['stem']+'.log')).read_text() for m in movies]
        if arm=='v2':
            iters=[int(re.search(r'iters=(\d+)',s)[1]) for s in logs]
            b=[float(re.search(r'B_mot=([\d.eE+-]+)',s)[1]) for s in logs]
            out['engine_diagnostics'][arm]=dict(n=len(logs),iteration_limit_count=sum(x==80 for x in iters),
                B_mot_A2=paired_seed_stats(b),tile_spread_warning_count=sum('intra-tile displacement spread' in s for s in logs))
        else:
            out['engine_diagnostics'][arm]=dict(n=len(logs),local_fit_fallback_count=sum('too few valid local trajectories' in s for s in logs))
    if args.v2_arm!='v2':
        arm=args.v2_arm
        records=[json.loads((ROOT/'arms'/arm/(m['stem']+'.json')).read_text()) for m in movies]
        walls=[r['wall_s'] for r in records]
        out['timing'][arm]={**paired_seed_stats(walls),'median_s':float(np.median(walls)),'total_s':sum(walls),
            'description':'CLI wall per pre-corrected movie; excludes common conversion; shared host; UUID monitor enabled'}
        summaries=[r['summary'] for r in records]
        out['engine_diagnostics'][arm]=dict(n=len(records),
            pooling_trigger_count=sum(r['stage0_temporal_group_size']>1 for r in summaries),
            pooling_groups={str(g):sum(r['stage0_temporal_group_size']==g for r in summaries) for g in (1,2,4,8,16)},
            iteration_limit_count=sum(r['stage2_iters']==80 for r in summaries),
            converged_count=sum(r['stage2_converged'] for r in summaries))
    if args.include_grouped:
        records=[json.loads((ROOT/'arms/v1_grouped'/(m['stem']+'.json')).read_text()) for m in movies]
        walls=[r['wall_s'] for r in records]
        out['timing']['v1_grouped']={**paired_seed_stats(walls),'median_s':float(np.median(walls)),
            'total_s':sum(walls),'description':'CLI wall; excludes common conversion; GPU3 CPUs72-119; shared host'}
        out['engine_diagnostics']['v1_grouped']=dict(n=len(records),group_frames=records[0]['group_frames'],
            local_fit_fallback_count=sum(not r['valid_local_fit'] for r in records))
    phase_arms=['v1','v1_rerun',args.v2_arm,'v1_noise05','v1_noise20']
    if args.include_grouped:phase_arms.append('v1_grouped')
    for label,band in {'8_5A':(8,5),'5_3p5A':(5,3.5),'4_2p8A':(4,2.8),'3_2p5A':(3,2.5)}.items():
        row={}
        for arm in phase_arms:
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
