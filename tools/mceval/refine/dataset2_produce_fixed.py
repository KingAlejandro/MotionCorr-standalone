"""Versioned fixed-v2 rerun; retained unfixed arms are never overwritten."""
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from .common import sha256_file,write_provenance
from .dataset2_download import ROOT,fetch,quiet_wait
from .dataset2_prepare import prepare_movie,ANGPIX


def main():
    validation=ROOT/'capture_validation'
    parity=json.loads((validation/'tutorial/parity.json').read_text())
    fixed=next(r for r in parity if r['engine']=='fixed')
    if not fixed['passed'] or fixed['movies']!=24:
        raise RuntimeError('Strict tutorial 48-payload parity gate has not passed')
    for split,n in [('dev',24),('test',36)]:
        rows=json.loads((validation/split/'summary.json').read_text())
        if len(rows)!=n:raise RuntimeError(f'Incomplete {split} capture census')
        if any(r['group']>1 for r in rows) and not (validation/'fourth_test_evaluation.json').exists():
            raise RuntimeError('Census trigger requires DEV then the authorised fourth TEST evaluation')
    if 'FAILED' in (ROOT/'capture_tests_native.log').read_text() or 'skipped=' in (ROOT/'capture_tests_native.log').read_text():
        raise RuntimeError('Native engine tests must pass without skips')
    engine=ROOT/'candidate';arm='v2_capture_fix';dest=ROOT/'arms'/arm;dest.mkdir(exist_ok=True)
    source=json.loads((ROOT/'candidate_engine_manifest.json').read_text())
    fingerprint=hashlib.sha256(json.dumps(source['python_sha256'],sort_keys=True).encode()).hexdigest()
    movies=json.loads((ROOT/'movies.json').read_text());records=[]
    env=os.environ.copy();env['PYTHONPATH']=str(engine)
    for index,movie in enumerate(movies):
        receipt=dest/(movie['stem']+'.json')
        if receipt.exists():
            cached=json.loads(receipt.read_text())
            if cached['engine_fingerprint']!=fingerprint:raise RuntimeError('Refusing a mixed-revision arm')
            records.append(cached);continue
        quiet_wait();raw=ROOT/'raw'/movie['file']
        while not raw.exists():
            try:fetch(movie['url'],raw)
            except subprocess.CalledProcessError as error:
                if error.returncode not in (5,6,7,18,28,35,52,55,56):raise
                print('NETWORK_RETRY',index,error.returncode,flush=True)
                quiet_wait();time.sleep(10)
        original=json.loads((raw.with_name(raw.name+'.json')).read_text())
        if sha256_file(raw)!=original['sha256']:raise RuntimeError('Raw input changed')
        quiet_wait();stack=prepare_movie(movie,None)
        output=ROOT/'work/fixed_cli';output.mkdir(exist_ok=True)
        cmd=[sys.executable,'-m','research.nextgen_mc.cli','--i',str(stack),'--o',str(output),
             '--dose_per_frame',str(69/76),'--angpix',str(ANGPIX),'--voltage','300',
             '--dose_weighting','--save_noDW']
        quiet_wait();log=ROOT/'logs'/arm/(movie['stem']+'.log');log.parent.mkdir(parents=True,exist_ok=True)
        start=time.monotonic()
        with log.open('w') as file:
            process=subprocess.Popen(cmd,cwd=engine,env=env,stdout=file,stderr=subprocess.STDOUT)
            observed=[]
            while process.poll() is None and not observed:
                time.sleep(.2)
                query=subprocess.check_output(['nvidia-smi','--query-compute-apps=pid,gpu_uuid','--format=csv,noheader'],text=True)
                observed=[line.strip() for line in query.splitlines() if line.split(',')[0].strip()==str(process.pid)]
            code=process.wait()
            if code:raise subprocess.CalledProcessError(code,cmd)
            if not observed or any('GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d' not in row for row in observed):
                raise RuntimeError(f'Native GPU execution/UUID not verified: {observed}')
        seconds=time.monotonic()-start
        summaries=json.loads((output/'run_summary.json').read_text());assert len(summaries)==1
        record=dict(index=index,stem=movie['stem'],wall_s=seconds,command=cmd,summary=summaries[0],
                    input_sha256=original['sha256'],engine_fingerprint=fingerprint,
                    gpu_observations=observed,cpu_affinity=sorted(os.sched_getaffinity(0)))
        shutil.copyfile(output/(movie['stem']+'_DW.mrc'),dest/(movie['stem']+'.mrc'))
        shutil.copyfile(output/(movie['stem']+'.mrc'),dest/(movie['stem']+'_noDW.mrc'))
        receipt.write_text(json.dumps(record,indent=2)+'\n');records.append(record)
        shutil.rmtree(output);stack.unlink()
        if index not in (0,3,63):raw.unlink()
        print(index,arm,'group',record['summary']['stage0_temporal_group_size'],'wall',round(seconds,3),flush=True)
    meta=dict(arm=arm,engine='nextgen_mc with adaptive Stage 0 temporal pooling',
              commit=source['commit'],source_manifest=source,
              binary_sha256=sha256_file(engine/'research/nextgen_mc/cuda/libnextgen_mc_cuda.so'),
              wall_s=sum(r['wall_s'] for r in records),exit_codes=[0]*len(records),
              triggers=sum(r['summary']['stage0_temporal_group_size']>1 for r in records),
              command=[r['command'] for r in records],gpu_uuid='GPU-cd5b9f86-26e6-0a03-bdd2-effcfa0fe42d',
              preprocessing='identical frozen common gain/Y reversal/4x4 pixel summation; .7988 A/px')
    write_provenance(dest,meta,movie_stems=[m['stem'] for m in movies])
    print('FIXED_PRODUCTION_COMPLETE',meta['triggers'],'/',len(records),flush=True)

if __name__=='__main__':main()
