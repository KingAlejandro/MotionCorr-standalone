"""Add the diagnostic-selected v1 baseline to the existing paired experiment."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import time
from . import run_eval
from .common import sha256_file
from .dataset2_download import ROOT,QUIET,quiet_wait
from .dataset2_particles import identities
from .dataset2_storage import wait_for_budget

SIF_SHA='96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7'


def save(path,data):path.write_text(json.dumps(data,indent=2)+'\n')


def main():
    os.environ['MCEVAL_QUIET_REQUEST']=str(QUIET)
    image=Path(os.environ['RELION_CONTAINER_IMAGE'])
    quiet_wait()
    if sha256_file(image)!=SIF_SHA:raise RuntimeError('Unexpected RELION 5.x accelerated build')
    while not (ROOT/'arms/v1_grouped/provenance.json').exists():time.sleep(10)
    choice=json.loads((ROOT/'grouping_choice.json').read_text())
    quiet_wait();run_eval.setup_project(ROOT,'v1_grouped',ROOT/'arms/v1_grouped')
    project=ROOT/'proj/v1_grouped'
    if not (project/'CtfFind_arm/micrographs_ctf_DW.star').exists():
        run_eval.run_ctffind(ROOT,'v1_grouped',cpu_range='72-119',ctf_threads=12,sif=run_eval.DEFAULT_STOCK_SIF)
    if not (project/'Extract_arm/particles.star').exists():
        run_eval.run_extract(ROOT,'v1_grouped',cpu_range='72-119',sif=image)
    extracted=identities(project/'Extract_arm/particles.star')
    if extracted!=identities(ROOT/'proj/v1/Extract_arm/particles.star') or len(extracted)!=3365:
        raise RuntimeError('Grouped extraction identity/order mismatch')
    # Avoid simultaneous LOMO map censuses and keep the 55 GB scratch bound.
    while not (ROOT/'results.json').exists():time.sleep(10)
    # Three simultaneous refinements retain iteration maps until completion;
    # reserve their observed scale plus final backprojection/postprocess buffers.
    wait_for_budget(14e9,headroom_gb=0)
    def run(seed,gpu,cpus,lock):
        quiet_wait();meta=project/f'Refine_seed{seed}/refine_meta.json'
        if meta.exists():
            a=json.loads(meta.read_text())
            if (a['arm'],a['seed'],a['gpu_index'],a['ini_high'])!=('v1_grouped',seed,gpu,20):raise RuntimeError('Grouped cached protocol mismatch')
            return
        run_eval.run_refine_seed(ROOT,'v1_grouped',seed,gpu_index=gpu,cpu_range=cpus,
                                lock_file=lock,threads=6,sif=image)
    def gpu3():
        with open('/tmp/motioncorr-gpu3-correctness.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(run,s,3,'72-119',Path(f'/tmp/motioncorr-dataset2-grouped-{s}.lock')) for s in [101,303]]
                for f in futures:f.result()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(gpu3),pool.submit(run,202,1,'24-47',Path('/tmp/motioncorr-gpu1-correctness.lock'))]
        for f in futures:f.result()
    half_receipt={}
    for seed in [101,202,303]:
        maps=[]
        for arm in ['v1_grouped','v2_capture_fix']:
            rows=identities(ROOT/'proj'/arm/f'Refine_seed{seed}/run_data.star',True)
            maps.append({row[:-1]:row[-1] for row in rows})
        if maps[0]!=maps[1]:raise RuntimeError(f'Grouped paired-half mismatch {seed}')
        half_receipt[str(seed)]='equal'
    save(ROOT/'grouped_particle_census.json',dict(n_particles=3365,extraction_order_equal=True,paired_halves=half_receipt))
    receipt=project/'LOMO_seed101/lomo_meta.json'
    if receipt.exists():
        meta=json.loads(receipt.read_text())
        if meta['n_movies']!=64 or meta['sif_sha256']!=SIF_SHA:raise RuntimeError('Grouped LOMO cache mismatch')
        if len(list(receipt.parent.glob('pp_*/postprocess.star')))!=65:raise RuntimeError('Incomplete grouped LOMO receipt')
    else:
        wait_for_budget(11e9,headroom_gb=0)
        result=run_eval.run_lomo_for_arm(ROOT,'v1_grouped','Refine_seed101/run_data.star','LOMO_seed101',
                                 cpu_range='24-47,72-119',workers=36,sif=image)
        save(receipt,{**result,'n_movies':64,'workers':36,'cpu_range':'24-47,72-119','sif_sha256':SIF_SHA,
                      'protocol_sha256':sha256_file(ROOT/'protocol.json'),
                      'data_star_sha256':sha256_file(project/'Refine_seed101/run_data.star')})
    # Keep calibration controls relative to their actual unperturbed v1 source.
    # The six-arm ledger uses v1; the primary fair contrast has an explicit,
    # separate grouped reference and never overwrites a control verdict.
    arms=['v1','v1_rerun','v2_capture_fix','v1_noise05','v1_noise20','v1_grouped']
    ledger=run_eval.analyze_results(ROOT,arms,'v1',{a:[101,202,303] for a in arms},101,
        ROOT/'results_with_grouped.json',ROOT/'scoreboard_with_grouped.md',relion_sif_sha256=SIF_SHA)
    from .dataset2_fair_metrics import compare
    from .protocol import load_protocol
    fair=compare(ROOT,'v2_capture_fix','v1_grouped',[101,202,303],load_protocol(ROOT).movie_ids)
    fair['grouping_selection']=choice
    fair['calibration_controls_reference_arm']='v1'
    fair['calibration_controls']=ledger['controls']
    fair['default_settings_comparison']=ledger['primary']['paired_vs_ref']['v2_capture_fix']
    fair['particle_census']=json.loads((ROOT/'grouped_particle_census.json').read_text())
    save(ROOT/'fair_results.json',fair)
    print('FAIR_EVALUATION_COMPLETE',fair['rho_by_seed'],flush=True)

if __name__=='__main__':main()
