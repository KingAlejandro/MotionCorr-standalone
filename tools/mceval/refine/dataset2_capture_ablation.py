"""Reproduce the retained movie-0 capture ablation, not a benchmark arm.

Restore movie 0's hash-verified TIFF and run dataset2_diagnose first with the
pinned unfixed engine. Run ablate on GPU 1 under its correctness lock/taskset;
ctf uses the stock CTFFIND image on CPUs 72-119. These are the numerical steps
used for capture_group_probe.json, capture_coherence.json and ctf_causal.json.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import numpy as np
from .dataset2_download import ROOT,quiet_wait
from .dataset2_prepare import prepare_movie,ANGPIX
from .dataset2_storage import wait_for_budget
from .common import read_star_loop,write_mrc_2d,sha256_file


def ablate():
    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    from research.nextgen_mc import stage0_global as stage0,pipeline
    movie=json.loads((ROOT/'movies.json').read_text())[0]
    raw=ROOT/'raw'/movie['file']
    expected=json.loads(raw.with_name(raw.name+'.json').read_text())['sha256']
    if not raw.exists() or sha256_file(raw)!=expected:raise RuntimeError('Restore the original movie-0 TIFF first')
    backend=get_cuda_backend(0)
    if backend is None:raise RuntimeError('Native CUDA backend required')
    quiet_wait();wait_for_budget(1.9e9);stack=prepare_movie(movie,None)
    pool=backend.create_ingest_pool(n_threads=4);pool.set_direct_mrc(True)
    session=backend.create_resident_session();original=pipeline.run_stage0_global
    original_solve=stage0._solve_pairwise_irls_huber;coherence=[];group_size=1
    def capture_solve(**kwargs):
        u=original_solve(**kwargs);pairs=np.asarray(kwargs['pairs']);delta=kwargs['deltas']
        residual=np.linalg.norm(u[pairs[:,1]]-u[pairs[:,0]]-delta,axis=1)
        nodes=[float(np.median(residual[np.any(pairs==i,axis=1)])) for i in range(kwargs['n_frames'])]
        coherence.append(dict(factor=group_size,median=float(np.median(residual)),
                              q90=float(np.quantile(residual,.9)),node_max=max(nodes),node_medians=nodes))
        return u
    try:
        session.load_host_movie(pool.read_sync(stack,slot_idx=0),clean_hot=True)
        downsampled=session.downsample_frames(None,4);n=len(downsampled);outputs=[]
        stage0._solve_pairwise_irls_huber=capture_solve
        for group_size in (1,2,4,8,16):
            quiet_wait();starts=np.arange(0,n,group_size);stops=np.minimum(n,starts+group_size)
            frames=np.stack([downsampled[a:b].mean(0) for a,b in zip(starts,stops)])
            weights=(stops-starts).astype(float);weights/=weights.sum()
            u,_=stage0._pairwise_pyramid_level(frames,4,ANGPIX,weights,band=6,ds_frames=frames)
            outputs.append(dict(factor=group_size,ngroups=len(frames),range=np.ptp(u,axis=0).tolist(),shifts=u.tolist()))
        stage0._solve_pairwise_irls_huber=original_solve
        (ROOT/'capture_group_probe.json').write_text(json.dumps(outputs,indent=2)+'\n')
        (ROOT/'capture_coherence.json').write_text(json.dumps(coherence,indent=2)+'\n')
        star=next((ROOT/'diagnose/movie00/v1').rglob(movie['stem']+'.star'))
        columns,rows=read_star_loop(star,'global_shift')
        track=np.array([[float(row[columns.index('_rlnMicrographShiftX')]),float(row[columns.index('_rlnMicrographShiftY')])] for row in rows])
        if len(track)!=n:raise RuntimeError('v1/native frame-count mismatch')
        starts=np.arange(0,n,16);centers=(starts+np.minimum(n,starts+16)-1)*.5
        grouped=np.asarray(outputs[-1]['shifts'])
        pooled=np.column_stack([np.interp(np.arange(n),centers,grouped[:,d]) for d in (0,1)])
        # v1 stores applied corrections; v2 Stage 0 stores forward displacement.
        for label,initial in [('v1_seed',-track),('group16_seed',pooled)]:
            quiet_wait();initial=initial-np.sum(np.full((n,1),1/n)*initial,axis=0)
            def forced(**kwargs):return stage0.Stage0Result(initial.copy(),initial.copy(),4,0,0)
            pipeline.run_stage0_global=forced
            stats=session.get_defect_stats();mask=session.get_defect_coords() if stats['n_total'] else None
            result=pipeline.run_motion_correction_on_session(session,ANGPIX,300,69/76,
                config=pipeline.MotionCorrConfig(),defect_mask=mask)
            output=ROOT/'diagnose/movie00'/label;output.mkdir(exist_ok=True)
            (output/'result.json').write_text(json.dumps(result.summary_dict(),indent=2)+'\n')
            write_mrc_2d(output/'DW.mrc',result.stage3.micrograph_dw,ANGPIX)
            write_mrc_2d(output/'noDW.mrc',result.stage3.micrograph_nodw,ANGPIX)
    finally:
        pipeline.run_stage0_global=original;stage0._solve_pairwise_irls_huber=original_solve
        session.close();pool.close();stack.unlink(missing_ok=True)


def ctf():
    movie=json.loads((ROOT/'movies.json').read_text())[0]
    files={label:ROOT/'diagnose/movie00'/label/'noDW.mrc' for label in ('v2_default','v2_skip_defect','v1_seed','group16_seed')}
    files['v1']=ROOT/'arms/v1'/(movie['stem']+'_noDW.mrc')
    output=ROOT/'diagnose/ctf';output.mkdir(exist_ok=True)
    sif='/home/alex/relion-container-tests/sifs/relion-5.1.0-cuda12.8-sm80-full-plus-tomo-r2.sif'
    def run(item):
        label,path=item;quiet_wait();target=output/(label+'.ctf')
        stdin='\n'.join([str(path),str(target),'.7988','300','2.7','.1','512','30','5','2000','15000','500','no','no','yes','100','no','no','no'])+'\n'
        command=['taskset','-c','72-119','apptainer','exec','--cleanenv','--bind',str(ROOT)+':'+str(ROOT),sif,'/usr/local/bin/ctffind']
        with (output/(label+'.log')).open('w') as log:subprocess.run(command,input=stdin,text=True,stdout=log,stderr=subprocess.STDOUT,check=True)
        row=[line for line in target.with_suffix('.txt').read_text().splitlines() if line and not line.startswith('#')][-1].split()
        return label,dict(defocusU=float(row[1]),defocusV=float(row[2]),CC=float(row[5]),maxres_A=float(row[6]))
    with ThreadPoolExecutor(max_workers=4) as pool:records=dict(pool.map(run,files.items()))
    (ROOT/'diagnose/ctf_causal.json').write_text(json.dumps(records,indent=2)+'\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['ablate','ctf'],required=True)
    {'ablate':ablate,'ctf':ctf}[parser.parse_args().mode]()
