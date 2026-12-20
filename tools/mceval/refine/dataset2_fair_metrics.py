"""Paired quality contrast against the grouped baseline; controls stay separate."""
from pathlib import Path
from .metrics import parse_postprocess_star,compute_rho,extract_endpoints,paired_seed_stats,jackknife_stats,t_critical_975


def compare(scratch,candidate,reference,seeds,movie_ids,reader=parse_postprocess_star,band=(8,2.5)):
    if len(seeds)<3 or len(set(seeds))!=len(seeds):raise ValueError('At least three paired distinct seeds are required')
    scratch=Path(scratch)
    def pp(arm,relative):return reader(scratch/'proj'/arm/relative/'postprocess.star')
    def rho(a,b):
        value=compute_rho(a,b,band_A=band)
        if value is None:raise ValueError('Insufficient valid SSNR shells')
        return value
    values=[];per_seed={};deltas={}
    for seed in seeds:
        a=pp(candidate,f'PostProcess_seed{seed}');b=pp(reference,f'PostProcess_seed{seed}')
        ae,be=extract_endpoints(a),extract_endpoints(b);value=rho(a,b);values.append(value)
        per_seed[str(seed)]=dict(rho=value,candidate=ae,reference=be)
        for key in ae:deltas.setdefault(key,[]).append(ae[key]-be[key])
    a=pp(candidate,'LOMO_seed101/pp_all24');b=pp(reference,'LOMO_seed101/pp_all24')
    full=rho(a,b);folds=[];endpoint_folds={};ae,be=extract_endpoints(a),extract_endpoints(b)
    for movie in movie_ids:
        af=pp(candidate,f'LOMO_seed101/pp_lomo_{movie}');bf=pp(reference,f'LOMO_seed101/pp_lomo_{movie}')
        folds.append(rho(af,bf));afe,bfe=extract_endpoints(af),extract_endpoints(bf)
        for key in afe:endpoint_folds.setdefault(key,[]).append(afe[key]-bfe[key])
    seed_stats=paired_seed_stats(values)
    half_width=t_critical_975(seed_stats['n']-1)*seed_stats['se']
    return dict(candidate=candidate,reference_arm=reference,band_A=list(band),per_seed=per_seed,
                rho_by_seed=seed_stats,rho_seed_ci95=[seed_stats['mean']-half_width,seed_stats['mean']+half_width],
                delta_by_seed={k:paired_seed_stats(v) for k,v in deltas.items()},
                rho_lomo=jackknife_stats(full,folds,null_value=1),
                delta_lomo={k:jackknife_stats(ae[k]-be[k],v,null_value=0) for k,v in endpoint_folds.items()})
