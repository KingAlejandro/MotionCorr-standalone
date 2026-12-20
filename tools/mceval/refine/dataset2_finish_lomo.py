"""Complete the original calibration ledger with more allocated CPU cores."""
import json
import os
from pathlib import Path
from . import run_eval
from .common import sha256_file
from .dataset2_download import ROOT,QUIET,quiet_wait
from .dataset2_storage import wait_for_budget
from .protocol import load_protocol


def main():
    os.environ['MCEVAL_QUIET_REQUEST']=str(QUIET);quiet_wait()
    image=Path(os.environ['RELION_CONTAINER_IMAGE'])
    digest='96753831916890d2ab689390d12b0ae17341585af3b1cf58e8e09ea70b4117f7'
    if sha256_file(image)!=digest:raise RuntimeError('Unexpected RELION 5.x accelerated build')
    arms=['v1','v1_rerun','v2_capture_fix','v1_noise05','v1_noise20'];protocol=load_protocol(ROOT)
    for arm in arms:
        for seed in [101,202,303]:
            if not (ROOT/'proj'/arm/f'Refine_seed{seed}/refine_meta.json').exists():
                raise RuntimeError(f'Incomplete calibration refinement {arm}/{seed}')
        folder=ROOT/'proj'/arm/'LOMO_seed101';receipt=folder/'lomo_meta.json'
        if receipt.exists():
            meta=json.loads(receipt.read_text())
            if meta['n_movies']!=64 or meta['sif_sha256']!=digest:raise RuntimeError('LOMO cache mismatch')
            if len(list(folder.glob('pp_*/postprocess.star')))!=65:raise RuntimeError('Incomplete LOMO receipt')
            continue
        wait_for_budget(11e9,headroom_gb=0)
        result=run_eval.run_lomo_for_arm(ROOT,arm,'Refine_seed101/run_data.star','LOMO_seed101',
                                        cpu_range='24-47,72-119',workers=36,sif=image)
        meta={**result,'n_movies':64,'workers':36,'cpu_range':'24-47,72-119','sif_sha256':digest,
              'protocol_sha256':sha256_file(ROOT/'protocol.json'),
              'data_star_sha256':sha256_file(ROOT/'proj'/arm/'Refine_seed101/run_data.star')}
        receipt.write_text(json.dumps(meta,indent=2)+'\n')
    run_eval.analyze_results(ROOT,arms,'v1',{a:[101,202,303] for a in arms},101,
                            ROOT/'results.json',ROOT/'scoreboard.md',relion_sif_sha256=digest)
    print('EVALUATION_COMPLETE',flush=True)

if __name__=='__main__':main()
