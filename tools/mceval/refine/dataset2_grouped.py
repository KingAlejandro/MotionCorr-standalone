"""Choose v1 frame grouping from its own diagnostics, then make a fair arm.

Selection never reads a CTF or 3D endpoint. Test groups 3 and 4 on fixed movies
0, 3 and 63; maximise valid-local-fit fraction, breaking ties toward group 3.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from .common import sha256_file,mrc_payload_sha256,write_provenance
from .dataset2_download import ROOT,quiet_wait,fetch
from .dataset2_prepare import prepare_movie,ANGPIX
from .dataset2_storage import wait_for_budget

V1=Path('/mnt/clathrin/alex-research-20261218/trackD/build-v1-cuda/motioncorr')
V1_COMMIT='031ccc93cc26c00cbb01c69e751c9f618b533774'
V1_SHA='71090596112cbcc7730d0d633b0dc1d09f5c26facdc63d4fcde7c3e265a97cf7'
GPU_UUID='GPU-b2cb2c39-8524-17fb-73a8-80cd61dbf83d'


def save(path,data):path.write_text(json.dumps(data,indent=2)+'\n')


def workspace(folder,movie,stack):
    folder.mkdir(parents=True,exist_ok=True);(folder/'Movies').mkdir(exist_ok=True)
    link=folder/'Movies'/(movie['stem']+'.mrcs')
    if not link.exists():link.symlink_to(stack)
    optics='data_optics\n\nloop_\n_rlnOpticsGroupName #1\n_rlnOpticsGroup #2\n_rlnMicrographOriginalPixelSize #3\n_rlnVoltage #4\n_rlnSphericalAberration #5\n_rlnAmplitudeContrast #6\ngroup1 1 .7988 300 2.7 .1\n\ndata_movies\n\nloop_\n_rlnMicrographMovieName #1\n_rlnOpticsGroup #2\n'
    (folder/'movie.star').write_text(optics+'Movies/'+link.name+' 1\n')


def run(folder,movie,group,label):
    quiet_wait()
    command=[str(V1),'--i','movie.star','--o',label,'--use_own','--gpu','0','--j','8',
             '--group_frames',str(group),'--dose_per_frame',str(69/76),'--dose_weighting',
             '--save_noDW','--patch_x','5','--patch_y','5','--bfactor','150','--skip_report_pdf']
    log=folder/(label+'.log');start=time.monotonic()
    with log.open('w') as file:
        process=subprocess.Popen(command,cwd=folder,stdout=file,stderr=subprocess.STDOUT)
        observed=[]
        while process.poll() is None and not observed:
            time.sleep(.1)
            query=subprocess.check_output(['nvidia-smi','--query-compute-apps=pid,gpu_uuid','--format=csv,noheader'],text=True)
            observed=[s.strip() for s in query.splitlines() if s.split(',')[0].strip()==str(process.pid)]
        code=process.wait()
    if code:raise subprocess.CalledProcessError(code,command)
    if not observed or any(GPU_UUID not in row for row in observed):raise RuntimeError(f'Wrong/unverified GPU: {observed}')
    record=dict(group_frames=group,command=command,wall_s=time.monotonic()-start,gpu_observations=observed,
                cpu_affinity=sorted(os.sched_getaffinity(0)),valid_local_fit='too few valid local trajectories' not in log.read_text(),log=str(log))
    return record,folder/label/'Movies'/(movie['stem']+'.mrc'),folder/label/'Movies'/(movie['stem']+'_noDW.mrc')


def probe(indices=(0,3,63),extend=False):
    if sha256_file(V1)!=V1_SHA:raise RuntimeError('v1 executable changed')
    movies=json.loads((ROOT/'movies.json').read_text());records=[]
    if extend:
        original=json.loads((ROOT/'grouping_choice.json').read_text())
        save(ROOT/'grouping_choice_initial3.json',original)
        records=original['records']
    for index in indices:
        movie=movies[index];quiet_wait();wait_for_budget(2.3e9)
        raw=ROOT/'raw'/movie['file']
        while not raw.exists():
            try:fetch(movie['url'],raw)
            except subprocess.CalledProcessError as error:
                if error.returncode not in (5,6,7,18,28,35,52,55,56):raise
                time.sleep(10);wait_for_budget(2.3e9)
        if sha256_file(raw)!=json.loads(raw.with_name(raw.name+'.json').read_text())['sha256']:
            raise RuntimeError('Probe raw input changed')
        stack=prepare_movie(movie,None);folder=ROOT/'grouping_probe'/f'movie{index:02d}';workspace(folder,movie,stack)
        for group in [3,4]:
            record,_,_=run(folder,movie,group,f'g{group}');record.update(index=index,stem=movie['stem']);records.append(record)
            print('GROUP_PROBE',index,group,record['valid_local_fit'],flush=True)
        stack.unlink()
    counts={g:sum(r['valid_local_fit'] for r in records if r['group_frames']==g) for g in [3,4]}
    selected=max([3,4],key=lambda g:(counts[g],-g))
    probe_indices=sorted({r['index'] for r in records})
    result=dict(selection_rule='maximise valid local fits on diagnostic probe; tie: smaller group',
                selection_inputs='v1 local-trajectory diagnostics only; no CTF or 3D endpoints',
                selected_group=selected,valid_local_counts=counts,n_probe_movies=len(probe_indices),probe_indices=probe_indices,records=records,
                binary_sha256=V1_SHA,v1_commit=V1_COMMIT,manifest_sha256=sha256_file(ROOT/'movies.json'),
                utc=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    save(ROOT/'grouping_choice.json',result);print('GROUP_SELECTED',selected,counts,flush=True)


def produce():
    choice=json.loads((ROOT/'grouping_choice.json').read_text());group=choice['selected_group']
    if sha256_file(V1)!=V1_SHA:raise RuntimeError('v1 executable changed')
    dest=ROOT/'arms/v1_grouped';dest.mkdir(exist_ok=True)
    movies=json.loads((ROOT/'movies.json').read_text());records=[]
    for index,movie in enumerate(movies):
        receipt=dest/(movie['stem']+'.json')
        if receipt.exists():
            record=json.loads(receipt.read_text())
            if record['group_frames']!=group or record['binary_sha256']!=V1_SHA:raise RuntimeError('Mixed grouped arm')
            records.append(record);continue
        raw=ROOT/'raw'/movie['file'];wait_for_budget(2.3e9)
        while not raw.exists():
            try:fetch(movie['url'],raw)
            except subprocess.CalledProcessError as error:
                if error.returncode not in (5,6,7,18,28,35,52,55,56):raise
                print('GROUP_NETWORK_RETRY',index,error.returncode,flush=True);time.sleep(10);wait_for_budget(2.3e9)
        original=json.loads(raw.with_name(raw.name+'.json').read_text())
        if sha256_file(raw)!=original['sha256']:raise RuntimeError('Grouped raw input changed')
        wait_for_budget(1.9e9);stack=prepare_movie(movie,None)
        folder=ROOT/'grouped_work';workspace(folder,movie,stack)
        record,dw,nodw=run(folder,movie,group,'v1_grouped')
        for src,suffix in [(dw,'.mrc'),(nodw,'_noDW.mrc')]:shutil.copyfile(src,dest/(movie['stem']+suffix))
        record.update(index=index,stem=movie['stem'],input_sha256=original['sha256'],binary_sha256=V1_SHA,
                      dw_payload_sha256=mrc_payload_sha256(dest/(movie['stem']+'.mrc')),
                      nodw_payload_sha256=mrc_payload_sha256(dest/(movie['stem']+'_noDW.mrc')))
        # Retain the execution log before releasing native/expanded intermediates.
        target=ROOT/'logs/v1_grouped';target.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(folder/'v1_grouped.log',target/(movie['stem']+'.log'))
        record['log']=str(target/(movie['stem']+'.log'))
        save(receipt,record);records.append(record)
        shutil.rmtree(folder);stack.unlink();raw.unlink()
        print('GROUPED_ARM',index,'valid_local',record['valid_local_fit'],flush=True)
    meta=dict(arm='v1_grouped',engine='MotionCorr v1 with diagnostic-selected frame grouping',commit=V1_COMMIT,
              binary_sha256=V1_SHA,command=[r['command'] for r in records],exit_codes=[0]*64,gpu_uuid=GPU_UUID,
              group_frames=group,selection=choice,wall_s=sum(r['wall_s'] for r in records),
              local_fit_fallback_count=sum(not r['valid_local_fit'] for r in records),
              preprocessing='same frozen gain/Y reversal/4x4 pixel summation as all other arms')
    write_provenance(dest,meta,movie_stems=[m['stem'] for m in movies])
    print('GROUPED_PRODUCTION_COMPLETE','group',group,'fallback',meta['local_fit_fallback_count'],'/64',flush=True)


def main():
    os.environ['CUDA_VISIBLE_DEVICES']='3';os.environ['CUDA_DEVICE_ORDER']='PCI_BUS_ID'
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['probe','produce'],required=True)
    parser.add_argument('--indices',type=int,nargs='+',default=[0,3,63]);parser.add_argument('--extend',action='store_true');a=parser.parse_args()
    quiet_wait()
    if a.mode=='probe':probe(a.indices,a.extend)
    else:produce()

if __name__=='__main__':main()
