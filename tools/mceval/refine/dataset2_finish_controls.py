"""Finish GPU-3 control seeds while the versioned candidate is produced on GPU 1."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
from . import run_eval
from .dataset2_download import ROOT,QUIET,quiet_wait
from .common import sha256_file


def main():
    os.environ['MCEVAL_QUIET_REQUEST']=str(QUIET)
    image=Path(os.environ['RELION_CONTAINER_IMAGE'])
    if sha256_file(image)!='96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7':
        raise RuntimeError('Unexpected RELION 5.x accelerated build')
    jobs=[('v1',303),('v1_rerun',303),('v1_noise05',101),('v1_noise05',303),('v1_noise20',101),('v1_noise20',303)]
    def run(item):
        arm,seed=item;quiet_wait()
        meta=ROOT/'proj'/arm/f'Refine_seed{seed}/refine_meta.json'
        if meta.exists():
            record=json.loads(meta.read_text())
            if (record['arm'],record['seed'],record['gpu_index'],record['ini_high'])!=(arm,seed,3,20):
                raise RuntimeError('Mismatched cached control')
            return
        run_eval.run_refine_seed(ROOT,arm,seed,gpu_index=3,cpu_range='72-119',threads=6,
                                sif=image,lock_file=Path(f'/tmp/motioncorr-dataset2-gpu3-{arm}-{seed}.lock'))
    quiet_wait()
    with open('/tmp/motioncorr-gpu3-correctness.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(run,jobs))
    print('CONTROL_SEEDS_COMPLETE',flush=True)

if __name__=='__main__':main()
