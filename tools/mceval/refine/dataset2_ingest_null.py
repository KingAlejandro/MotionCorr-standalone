"""Check TIFF/MRC row-order equivalence through each actual engine."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import numpy as np
import tifffile
from .common import read_mrc_2d
from .dataset2_download import ROOT, quiet_wait
from .dataset2_produce import V1, V2

def main():
    work=ROOT/'ingest_null';work.mkdir(exist_ok=True)
    source=next((ROOT/'work').glob('*.mrcs'))
    with source.open('rb') as f:
        hdr=bytearray(f.read(1024));nx,ny,nz,mode=struct.unpack_from('<4i',hdr)
        a=np.fromfile(f,dtype='<f4',count=5*nx*ny).reshape(5,ny,nx)
    struct.pack_into('<i',hdr,8,5)
    with (work/'probe.mrcs').open('wb') as f:f.write(hdr);a.tofile(f)
    tifffile.imwrite(work/'probe.tif',a[:,::-1],photometric='minisblack')
    env=os.environ.copy();env.update(CUDA_VISIBLE_DEVICES='1',CUDA_DEVICE_ORDER='PCI_BUS_ID',PYTHONPATH=str(V2),OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    results={}
    for engine in ('v1','v2'):
        arrays=[]
        for fmt in ('mrcs','tif'):
            quiet_wait();out=engine+'_'+fmt
            star=work/'movies.star'
            star.write_text('data_optics\n\nloop_\n_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\ngroup1 1 .7988 300 2.7 .1\n\ndata_movies\n\nloop_\n_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\nprobe.'+fmt+' 1\n')
            shared=['--i','movies.star','--o',out,'--dose_per_frame',str(69/76),'--save_noDW','--dose_weighting']
            cmd=([sys.executable,'-m','research.nextgen_mc.cli',*shared,'--angpix','.7988','--voltage','300'] if engine=='v2' else [str(V1),*shared,'--use_own','--gpu','0','--j','8','--patch_x','5','--patch_y','5','--bfactor','150','--skip_report_pdf'])
            with (work/(out+'.log')).open('w') as f:
                subprocess.run(['taskset','-c','24-47','flock','/tmp/motioncorr-gpu1-correctness.lock',*cmd],cwd=work,env=env,stdout=f,stderr=subprocess.STDOUT,check=True)
            p=work/out/('probe_DW.mrc' if engine=='v2' else 'probe.mrc')
            arrays.append(read_mrc_2d(p)[0])
        x,y=arrays;x=x-x.mean();y=y-y.mean()
        error=float(np.linalg.norm(x-y)/np.linalg.norm(x))
        results[engine]=dict(relative_RMSE=error,pass_gate=error<=1e-4)
    (ROOT/'ingest_null.json').write_text(json.dumps(results,indent=2)+'\n')
    print(results,flush=True)
    if not all(r['pass_gate'] for r in results.values()):raise RuntimeError('TIFF/MRC null failed')

if __name__=='__main__':main()
