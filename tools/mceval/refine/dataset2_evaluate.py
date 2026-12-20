"""Detached paired-seed K3 evaluation, using the existing benchmark runner."""
import concurrent.futures
import json
import os
from pathlib import Path
import time
from . import run_eval
from .common import sha256_file
from .dataset2_download import ROOT, QUIET, quiet_wait

ARMS=['v1','v1_rerun','v2','v1_noise05','v1_noise20']

def main():
    os.environ['MCEVAL_QUIET_REQUEST']=str(QUIET)
    image=Path(os.environ['RELION_CONTAINER_IMAGE'])
    expected='96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7'
    if sha256_file(image)!=expected:raise RuntimeError('Unexpected RELION 5.x accelerated build')
    while not all((ROOT/'arms'/arm/'provenance.json').exists() for arm in ARMS):
        time.sleep(10)
    for arm in ARMS:
        quiet_wait()
        run_eval.setup_project(ROOT,arm,ROOT/'arms'/arm)
        if not (ROOT/'proj'/arm/'CtfFind_arm/micrographs_ctf_DW.star').exists():
            run_eval.run_ctffind(ROOT,arm,cpu_range='72-119',ctf_threads=12,sif=run_eval.DEFAULT_STOCK_SIF)
        if not (ROOT/'proj'/arm/'Extract_arm/particles.star').exists():
            run_eval.run_extract(ROOT,arm,cpu_range='72-119',sif=image)
    failures=[]
    def lane(gpu,seeds,cpus):
        for seed in seeds:
            for arm in ARMS:
                quiet_wait()
                try:
                    run_eval.run_refine_seed(ROOT,arm,seed,gpu_index=gpu,
                        lock_file=Path(f'/tmp/motioncorr-gpu{gpu}-correctness.lock'),cpu_range=cpus,threads=6,sif=image)
                except Exception as error:
                    failures.append(dict(arm=arm,seed=seed,error=str(error)))
                    print('REFINEMENT FAILED',arm,seed,str(error),flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        jobs=[pool.submit(lane,3,[101,303],'72-119'),pool.submit(lane,1,[202],'24-47')]
        for job in jobs:job.result()
    (ROOT/'refinement_failures.json').write_text(json.dumps(failures,indent=2)+'\n')
    for arm in ARMS:
        if not (ROOT/'proj'/arm/'PostProcess_seed101/postprocess.star').exists():
            continue
        quiet_wait()
        run_eval.run_lomo_for_arm(ROOT,arm,'Refine_seed101/run_data.star','LOMO_seed101',
            cpu_range='72-119',workers=12,sif=image)
    run_eval.analyze_results(ROOT,ARMS,'v1',{arm:[101,202,303] for arm in ARMS},101,
        ROOT/'results.json',ROOT/'scoreboard.md',relion_sif_sha256=expected)
    print('EVALUATION COMPLETE',flush=True)

if __name__=='__main__':main()
