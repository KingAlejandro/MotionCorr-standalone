"""Produce paired K3 arms, retaining one expanded movie at a time."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import numpy as np
from .common import read_mrc_2d, write_mrc_2d, write_provenance, sha256_file
from .dataset2_download import ROOT, quiet_wait
from .dataset2_prepare import orientation, prepare_movie, ANGPIX

V1=Path('/mnt/clathrin/alex-research-20261218/trackD/build-v1-cuda/motioncorr')
V2=ROOT/'v2'
GPU=1

def main():
    movies=json.loads((ROOT/'movies.json').read_text())
    gain=orientation()
    env=os.environ.copy()
    env.update(CUDA_VISIBLE_DEVICES='1',CUDA_DEVICE_ORDER='PCI_BUS_ID',OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1',PYTHONPATH=str(V2))
    metadata={}
    for arm in ('v1','v1_rerun','v2'):
        p=ROOT/'arms'/arm;p.mkdir(parents=True,exist_ok=True)
        metadata[arm]=dict(arm=arm,engine=arm,commit='79e233a6' if arm=='v2' else '031ccc93',
            binary_sha256=sha256_file(V2/'research/nextgen_mc/cuda/libnextgen_mc_cuda.so' if arm=='v2' else V1),
            command=[],exit_codes=[],wall_s=0,gpu_uuid='GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d',
            preprocessing='common gain multiply, TIFF flip y, 4x4 pixel sum; 0.7988 A/px')
    for i,m in enumerate(movies):
        src=ROOT/'raw'/m['file']
        while not src.exists():time.sleep(10)
        quiet_wait()
        print('PREPARE',i,m['stem'],flush=True)
        t=time.monotonic();stack=prepare_movie(m,gain);prep_s=time.monotonic()-t
        work=ROOT/'work';(work/'Movies').mkdir(exist_ok=True)
        linked=work/'Movies'/(m['stem']+'.mrcs')
        if linked.is_symlink():linked.unlink()
        linked.symlink_to(stack)
        optics='data_optics\n\nloop_\n_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\ngroup1 1 0.7988 300 2.7 0.1\n\ndata_movies\n\nloop_\n_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n'
        (work/'movie.star').write_text(optics+'Movies/'+linked.name+' 1\n')
        records=[]
        for arm in (('v1','v1_rerun','v2') if i%2==0 else ('v2','v1_rerun','v1')):
            quiet_wait()
            out=work/arm
            if out.exists():shutil.rmtree(out)
            shared=['--i','movie.star','--o',arm,'--dose_per_frame',str(69/76),'--dose_weighting','--save_noDW']
            cmd=([sys.executable,'-m','research.nextgen_mc.cli',*shared,'--angpix',str(ANGPIX),'--voltage','300'] if arm=='v2' else [str(V1),*shared,'--use_own','--gpu','0','--j','8','--patch_x','5','--patch_y','5','--bfactor','150','--skip_report_pdf'])
            cmd=['taskset','-c','24-47','flock','/tmp/motioncorr-gpu1-correctness.lock',*cmd]
            log=ROOT/'logs'/arm/(m['stem']+'.log');log.parent.mkdir(parents=True,exist_ok=True)
            t=time.monotonic()
            with log.open('w') as f:rc=subprocess.run(cmd,cwd=work,env=env,stdout=f,stderr=subprocess.STDOUT).returncode
            wall=time.monotonic()-t
            if rc:raise RuntimeError(f'{arm} rc={rc}: {log}')
            stem=m['stem'];dst=ROOT/'arms'/arm
            if arm=='v2':dw=out/(stem+'_DW.mrc');nd=out/(stem+'.mrc')
            else:dw=out/'Movies'/(stem+'.mrc');nd=out/'Movies'/(stem+'_noDW.mrc')
            shutil.copyfile(dw,dst/(stem+'.mrc'));shutil.copyfile(nd,dst/(stem+'_noDW.mrc'))
            metadata[arm]['command'].append(cmd);metadata[arm]['exit_codes'].append(rc);metadata[arm]['wall_s']+=wall
            records.append(dict(arm=arm,wall_s=wall,preprocess_s=prep_s,command=cmd))
            shutil.rmtree(out)
            print('ARM',i,arm,round(wall,3),flush=True)
        (ROOT/'logs'/(m['stem']+'.json')).write_text(json.dumps(records,indent=2)+'\n')
        stack.unlink();linked.unlink()
    stems=[m['stem'] for m in movies]
    for arm,meta in metadata.items():write_provenance(ROOT/'arms'/arm,meta,movie_stems=stems)
    for pct in (5,20):
        arm=f'v1_noise{pct:02d}';dst=ROOT/'arms'/arm;dst.mkdir(exist_ok=True)
        for stem in stems:
            quiet_wait()
            for suffix in ('.mrc','_noDW.mrc'):
                src=ROOT/'arms/v1'/(stem+suffix)
                a,px,_=read_mrc_2d(src)
                rng=np.random.default_rng(int.from_bytes(hashlib.sha256((arm+stem+suffix).encode()).digest()[:8],'little'))
                noise=rng.normal(0,np.sqrt(np.var(a)*pct/100),a.shape).astype(np.float32)
                write_mrc_2d(dst/src.name,a+noise,px)
        write_provenance(dst,{**metadata['v1'],'arm':arm,'engine':'Gaussian noise control','noise_variance_fraction':pct/100},movie_stems=stems)
    print('PRODUCTION COMPLETE',flush=True)

if __name__=='__main__':main()
