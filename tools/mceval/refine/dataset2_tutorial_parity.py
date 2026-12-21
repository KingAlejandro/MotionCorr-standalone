"""Repeat unfixed/fixed CLI defaults against the retained tutorial reference."""
import json
import os
from pathlib import Path
import subprocess
import sys
from .dataset2_download import ROOT,quiet_wait
from .dataset2_validate_capture import relrmse,save
from .common import read_mrc_2d


def main():
    tutorial=Path('/home/alex/MotionCorr-standalone/relion30_tutorial')
    output=ROOT/'capture_validation/tutorial';output.mkdir(parents=True,exist_ok=True)
    baseline=ROOT.parent/'evalRefine/arms/v2_candidate3'
    receipts=[]
    for name,engine in [('unfixed',ROOT/'v2'),('fixed',ROOT/'candidate')]:
        quiet_wait();dest=output/name
        env=os.environ.copy();env['PYTHONPATH']=str(engine)
        cmd=[sys.executable,'-m','research.nextgen_mc.cli','--i',str(tutorial/'movies.star'),
             '--o',str(dest),'--gainref',str(tutorial/'Movies/gain.mrc'),'--angpix','.885',
             '--voltage','200','--dose_per_frame','1.277','--dose_weighting','--save_noDW']
        with (output/(name+'.log')).open('w') as log:
            subprocess.run(cmd,env=env,cwd=engine,stdout=log,stderr=subprocess.STDOUT,check=True)
        summary=json.loads((dest/'run_summary.json').read_text())
        images=[]
        for record in summary:
            stem=Path(record['movie']).stem if 'movie' in record else None
            # Summary naming differs between CLI revisions: image filenames are canonical.
        for image in sorted(dest.glob('*_DW.mrc')):
            stem=image.name[:-7]
            for suffix,src,ref in [('DW',image,baseline/(stem+'.mrc')),
                                   ('noDW',dest/(stem+'.mrc'),baseline/(stem+'_noDW.mrc'))]:
                assert ref.exists(),ref
                a=read_mrc_2d(src)[0]; b=read_mrc_2d(ref)[0]
                images.append(dict(stem=stem,kind=suffix,relRMSE=relrmse(a,b)))
        assert len(images)==48,len(images)
        receipts.append(dict(engine=name,images=images,triggers=sum(r.get('stage0_temporal_group_size',1)>1 for r in summary),
                             movies=len(summary),maximum_relRMSE=max(r['relRMSE'] for r in images),
                             passed=all(r['relRMSE']<=3e-5 for r in images)))
        save(output/'parity.json',receipts)
        print(name,'max',receipts[-1]['maximum_relRMSE'],'triggers',receipts[-1]['triggers'],'pass',receipts[-1]['passed'],flush=True)
    # Candidate-vs-unfixed repeat provides the directly matched run-to-run floor.
    for image in receipts[1]['images']:
        stem=image['stem'];filename=stem+('_DW.mrc' if image['kind']=='DW' else '.mrc')
        image['relRMSE_vs_unfixed_repeat']=relrmse(read_mrc_2d(output/'fixed'/filename)[0],read_mrc_2d(output/'unfixed'/filename)[0])
    save(output/'parity.json',receipts)

if __name__=='__main__':main()
