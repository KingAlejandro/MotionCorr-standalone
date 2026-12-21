"""Small, stage-resolved investigation of the unfixed K3 correction failure."""
import json
import os
from pathlib import Path
import subprocess
import sys
import numpy as np
import tifffile
from .dataset2_download import ROOT,fetch,quiet_wait
from .dataset2_prepare import prepare_movie,bin_frame,ANGPIX
from .common import read_mrc_2d,write_mrc_2d


def run_v2(stack,folder,skip_defect):
    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    from research.nextgen_mc.pipeline import MotionCorrConfig,run_motion_correction_on_session
    backend=get_cuda_backend(0)
    pool=backend.create_ingest_pool(n_threads=4);pool.set_direct_mrc(True)
    session=backend.create_resident_session()
    cfg=MotionCorrConfig(defect_mode='none' if skip_defect else 'mask_inpaint')
    folder.mkdir(parents=True,exist_ok=True)
    try:
        hm=pool.read_sync(stack,first_frame=1,last_frame=-1,slot_idx=0)
        hot=session.load_host_movie(hm,apply_gain=False,clean_hot=not skip_defect)
        stats=session.get_defect_stats() if not skip_defect else None
        mask=session.get_defect_coords() if stats and stats['n_total'] else None
        # Compare the actual native GPU input with the common MRC payload.
        native=session.get_frames_f32()
        expected=np.memmap(stack,dtype='<f4',mode='r',offset=1024,shape=(76,2046,2880))
        input_receipt=dict(shape=list(native.shape),dtype=str(native.dtype),angpix=ANGPIX,
             dose_per_frame=69/76,mean=float(native.mean()),frame0_mean=float(native[0].mean()),
             first4_sum_correlation=float(np.corrcoef(native[:4].sum(0).ravel(),expected[:4].sum(0).ravel())[0,1]),
             first4_relative_RMSE=float(np.linalg.norm(native[:4]-expected[:4])/np.linalg.norm(expected[:4])))
        np.save(folder/'first4_sum.npy',native[:4].sum(0))
        del native,expected
        original=session.stage0_pairwise_resident
        def capture(**kwargs):
            result=original(**kwargs)
            np.savez(folder/'stage0_pairs.npz',pair_i=kwargs['pair_i'],pair_j=kwargs['pair_j'],
                     dx=result[0],dy=result[1],psr=result[2],ds=kwargs['ds'])
            return result
        session.stage0_pairwise_resident=capture
        res=run_motion_correction_on_session(session,pixel_size=ANGPIX,voltage=300,
                   dose_per_frame=69/76,config=cfg,defect_mask=mask)
        np.savez(folder/'trajectories.npz',coarse=res.stage0.coarse_shifts,
                 stage0=res.stage0.shifts,final=res.basis.eval_global(res.stage2.theta))
        rec=res.summary_dict();rec.update(input=input_receipt,hot_pixel_count=hot,defect_stats=stats)
        (folder/'result.json').write_text(json.dumps(rec,indent=2)+'\n')
        for name,a in [('DW',res.stage3.micrograph_dw),('noDW',res.stage3.micrograph_nodw)]:
            write_mrc_2d(folder/(name+'.mrc'),a,ANGPIX)
        print(folder.name,'stage0 range',np.ptp(res.stage0.shifts,axis=0).tolist(),
              'coarse range',np.ptp(res.stage0.coarse_shifts,axis=0).tolist(),
              'final drift',rec['total_global_drift_px'],'defects',stats,flush=True)
    finally:
        session.close();pool.close()


def main():
    movies=json.loads((ROOT/'movies.json').read_text())
    diagnostic=ROOT/'diagnose';diagnostic.mkdir(exist_ok=True)
    gain=read_mrc_2d(ROOT/'assets/oriented_gain.mrc')[0]
    for index in (0,3,63):
        m=movies[index];quiet_wait();fetch(m['url'],ROOT/'raw'/m['file'])
        stack=prepare_movie(m,gain)
        work=diagnostic/f'movie{index:02d}';work.mkdir(exist_ok=True)
        with tifffile.TiffFile(ROOT/'raw'/m['file']) as t:
            source=sum(bin_frame(t.pages[z].asarray(maxworkers=1)[::-1],gain) for z in range(4))
            metadata=dict(raw_shape=list(t.pages[0].shape),frames=len(t.pages),raw_dtype=str(t.pages[0].dtype),
                          compression=str(t.pages[0].compression),source_raw_angpix=.1997,
                          common_spatial_bin=4,effective_angpix=ANGPIX)
        np.save(work/'canonical_first4.npy',source)
        (work/'input_metadata.json').write_text(json.dumps(metadata,indent=2)+'\n')
        star=work/'movie.star'
        star.write_text('data_optics\n\nloop_\n_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\ngroup1 1 .7988 300 2.7 .1\n\ndata_movies\n\nloop_\n_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n'+str(stack)+' 1\n')
        quiet_wait()
        binary='/mnt/clathrin/alex-research-20261218/trackD/build-v1-cuda/motioncorr'
        cmd=[binary,'--i',str(star),'--o','v1','--use_own','--gpu','0','--j','8',
             '--dose_per_frame',str(69/76),'--dose_weighting','--save_noDW','--patch_x','5','--patch_y','5','--bfactor','150','--skip_report_pdf']
        with (work/'v1.log').open('w') as f:subprocess.run(cmd,cwd=work,check=True,stdout=f,stderr=subprocess.STDOUT)
        for skip in (False,True):
            quiet_wait();run_v2(stack,work/('v2_skip_defect' if skip else 'v2_default'),skip)
        stack.unlink()
    print('DIAGNOSIS PROBES COMPLETE',flush=True)

if __name__=='__main__':main()
