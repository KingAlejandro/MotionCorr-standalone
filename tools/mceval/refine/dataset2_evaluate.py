"""Detached paired-seed K3 evaluation, using the existing benchmark runner."""
import concurrent.futures
import argparse
import fcntl
import json
import os
from pathlib import Path
import time
from . import run_eval
from .common import sha256_file
from .dataset2_download import ROOT, QUIET, quiet_wait

ARMS=['v1','v1_rerun','v2','v1_noise05','v1_noise20']

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--v2-arm',default='v2',help='Versioned candidate arm; v2 retains the unfixed experiment')
    args=parser.parse_args()
    arms=[args.v2_arm if a=='v2' else a for a in ARMS]
    os.environ['MCEVAL_QUIET_REQUEST']=str(QUIET)
    image=Path(os.environ['RELION_CONTAINER_IMAGE'])
    expected='96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7'
    if sha256_file(image)!=expected:raise RuntimeError('Unexpected RELION 5.x accelerated build')
    while not all((ROOT/'arms'/arm/'provenance.json').exists() for arm in arms):
        time.sleep(10)
    for arm in arms:
        quiet_wait()
        run_eval.setup_project(ROOT,arm,ROOT/'arms'/arm)
        if not (ROOT/'proj'/arm/'CtfFind_arm/micrographs_ctf_DW.star').exists():
            run_eval.run_ctffind(ROOT,arm,cpu_range='72-119',ctf_threads=12,sif=run_eval.DEFAULT_STOCK_SIF)
        if not (ROOT/'proj'/arm/'Extract_arm/particles.star').exists():
            run_eval.run_extract(ROOT,arm,cpu_range='72-119',sif=image)
    failures=[]
    def run_one(gpu,seed,arm,cpus,lock_file):
        quiet_wait()
        completed=ROOT/'proj'/arm/f'Refine_seed{seed}'/'refine_meta.json'
        postprocessed=ROOT/'proj'/arm/f'PostProcess_seed{seed}'/'postprocess.star'
        if completed.exists() and postprocessed.exists():
            meta=json.loads(completed.read_text())
            if (meta['arm'],meta['seed'],meta['gpu_index'],meta['ini_high']) != (arm,seed,gpu,20):
                raise RuntimeError(f'Cached refinement has a different protocol: {completed}')
            print('RESUME verified completed run',arm,seed,flush=True)
            return
        try:
            run_eval.run_refine_seed(ROOT,arm,seed,gpu_index=gpu,
                lock_file=lock_file,cpu_range=cpus,threads=6,sif=image)
        except Exception as error:
            failures.append(dict(arm=arm,seed=seed,error=str(error)))
            print('REFINEMENT FAILED',arm,seed,str(error),flush=True)
    def gpu1():
        for arm in arms:
            run_one(1,202,arm,'24-47',Path('/tmp/motioncorr-gpu1-correctness.lock'))
    def gpu3():
        # Own the existing exclusive device lock across both jobs. Private job
        # locks avoid nesting the same flock while this pool caps concurrency.
        with open('/tmp/motioncorr-gpu3-correctness.lock','a') as device_lock:
            fcntl.flock(device_lock,fcntl.LOCK_EX)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                jobs=[pool.submit(run_one,3,seed,arm,'72-119',
                    Path(f'/tmp/motioncorr-dataset2-gpu3-{arm}-{seed}.lock'))
                    for arm in arms for seed in (101,303)]
                for job in jobs:job.result()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        jobs=[pool.submit(gpu3),pool.submit(gpu1)]
        for job in jobs:job.result()
    (ROOT/'refinement_failures.json').write_text(json.dumps(failures,indent=2)+'\n')
    for arm in arms:
        if not (ROOT/'proj'/arm/'PostProcess_seed101/postprocess.star').exists():
            continue
        quiet_wait()
        run_eval.run_lomo_for_arm(ROOT,arm,'Refine_seed101/run_data.star','LOMO_seed101',
            cpu_range='72-119',workers=12,sif=image)
    run_eval.analyze_results(ROOT,arms,'v1',{arm:[101,202,303] for arm in arms},101,
        ROOT/'results.json',ROOT/'scoreboard.md',relion_sif_sha256=expected)
    print('EVALUATION COMPLETE',flush=True)

if __name__=='__main__':main()
