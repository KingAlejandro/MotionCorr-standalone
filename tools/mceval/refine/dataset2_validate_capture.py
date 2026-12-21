"""Stage-resolved capture validation. Run from candidate with --mode/--split.

The frozen DEV/TEST census is never scored here. If a trigger fires, score DEV
before making the single authorised fourth TEST evaluation (see eval_dataset2).
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import subprocess
import numpy as np
from .dataset2_download import ROOT, quiet_wait
from .dataset2_prepare import prepare_movie, ANGPIX
from .dataset2_diagnose import run_v2
from .common import read_mrc_2d, sha256_file

BASE = ROOT.parent
PYTHON = '/home/alex/miniforge3/envs/cil/bin/python3'


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + '\n')


def original_stage0():
    spec = importlib.util.spec_from_file_location('dataset2_unfixed_stage0', ROOT/'v2/research/nextgen_mc/stage0_global.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def relrmse(a, b):
    return float(np.linalg.norm(a.astype(np.float64)-b)/np.linalg.norm(b))


def diagnose():
    movies = json.loads((ROOT/'movies.json').read_text())
    for i in (0, 3, 63):
        quiet_wait()
        stack = prepare_movie(movies[i], None)
        folder = ROOT/'diagnose_fixed'/f'movie{i:02d}'
        run_v2(stack, folder, False)
        stack.unlink()


def ctf():
    """Same CTFFIND inputs as the retained causal ablation, on fixed probes."""
    from concurrent.futures import ThreadPoolExecutor
    sif='/home/alex/relion-container-tests/sifs/relion-5.1.0-cuda12.8-sm80-full-plus-tomo-r2.sif'
    output=ROOT/'diagnose_fixed/ctf';output.mkdir(exist_ok=True)
    def run(index):
        quiet_wait();source=ROOT/'diagnose_fixed'/f'movie{index:02d}/noDW.mrc'
        target=output/f'movie{index:02d}.ctf'
        stdin='\n'.join([str(source),str(target),'.7988','300','2.7','.1','512','30','5','2000','15000','500','no','no','yes','100','no','no','no'])+'\n'
        command=['taskset','-c','72-119','apptainer','exec','--cleanenv','--env','OMP_NUM_THREADS=8',
                 '--bind',str(ROOT)+':'+str(ROOT),sif,'/usr/local/bin/ctffind']
        with (output/f'movie{index:02d}.log').open('w') as log:
            subprocess.run(command,input=stdin,text=True,stdout=log,stderr=subprocess.STDOUT,check=True)
        row=[x for x in target.with_suffix('.txt').read_text().splitlines() if x and not x.startswith('#')][-1].split()
        return dict(movie=index,CC=float(row[5]),maxres_A=float(row[6]))
    with ThreadPoolExecutor(max_workers=3) as pool:records=list(pool.map(run,[0,3,63]))
    save(ROOT/'diagnose_fixed/ctf.json',records);print('FIXED_CTF',records,flush=True)


def census(split):
    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    from research.nextgen_mc.io import load_movie, write_mrc_2d
    from research.nextgen_mc.pipeline import MotionCorrConfig, run_motion_correction
    import research.nextgen_mc.pipeline as pipeline
    from tools.mceval.truth.metrics import interior_lattice
    manifest = BASE/'evalTruth/repo/tools/mceval/truth'/f'manifest_{split}.json'
    fixtures = Path('/mnt/clathrin/alex-research-20261218/trackD/fixtures_realistic') if split=='dev' else BASE/'evalTruth/test_fixtures'
    output = ROOT/'capture_validation'/split
    output.mkdir(parents=True, exist_ok=True)
    backend = get_cuda_backend(0)
    unfixed = original_stage0()
    capture = pipeline.run_stage0_global
    records = []
    for item in json.loads(manifest.read_text())['movies']:
        quiet_wait()
        recipe = item['recipe']
        folder = output/item['id']; folder.mkdir(exist_ok=True)
        receipt = folder/'capture.json'
        if receipt.exists():
            records.append(json.loads(receipt.read_text())); continue
        movie = load_movie(fixtures/item['relpath']/item['movie_file'],
                           pixel_size=recipe['pixel_size'], voltage=recipe['voltage'],
                           dose_per_frame=recipe['dose'], skip_defect=item['skip_defect'], use_native=True)
        cfg = MotionCorrConfig(use_dose_envelope_in_align=False, do_dose_weighting=False,
                               use_velocity_blur=False, use_uncertainty_envelope=False,
                               defect_mode='none' if item['skip_defect'] else 'mask_inpaint')
        stage = {}
        def check_capture(**kwargs):
            result = capture(**kwargs)
            stage.update(group=result.temporal_group_size, residual_px=result.pairwise_residual_px)
            if result.temporal_group_size==1:
                repeat = unfixed.run_stage0_global(**kwargs)
                stage['coarse_exact'] = bool(np.array_equal(result.coarse_shifts, repeat.coarse_shifts))
                stage['fine_max_abs_difference_px'] = float(np.max(np.abs(result.shifts-repeat.shifts)))
            return result
        pipeline.run_stage0_global = check_capture
        try:
            result = run_motion_correction(movie, cfg, cuda_backend=backend)
        finally:
            pipeline.run_stage0_global = capture
        xx, yy = interior_lattice(recipe['nx'], recipe['ny'], n=129, margin=32)
        np.savez(folder/'field.npz', field_applied_px=result.eval_field(xx.ravel(), yy.ravel(), gauge='frame0', convention='applied'), x=xx.ravel(), y=yy.ravel())
        write_mrc_2d(folder/'sum.mrc', result.stage3.micrograph_nodw, pixel_size=recipe['pixel_size'])
        baseline = BASE/'final_truth'/split/item['id']/'sum.mrc'
        stage.update(id=item['id'], source_manifest=str(manifest), manifest_sha256=sha256_file(manifest),
                     payload_relRMSE_vs_final=relrmse(result.stage3.micrograph_nodw, read_mrc_2d(baseline)[0]),
                     summary=result.summary_dict())
        save(receipt, stage); records.append(stage)
        save(output/'summary.json', records)
        print(split, item['id'], 'group', stage['group'], 'relRMSE',stage['payload_relRMSE_vs_final'], flush=True)
        del result, movie
    save(output/'summary.json', records)
    print('CENSUS_COMPLETE',split,'triggers',sum(r['group']>1 for r in records),'/',len(records),flush=True)


def truth():
    from tools.mceval.truth.motion_specs import build_expectation, generate_movie, displacement
    from research.nextgen_mc.cuda.wrapper import get_cuda_backend
    import research.nextgen_mc.stage0_global as stage0
    folder = ROOT/'capture_validation/matched_truth'; folder.mkdir(parents=True, exist_ok=True)
    recipe = dict(schema='mceval-truth-movie/1',condition='dataset2_matched_geometry', nx=2880,ny=2046,frames=76,
                  dose=69/76,pedestal=69/76,scale=1,texture_rms=.01,oversample=2,pixel_size=ANGPIX,voltage=300,
                  motion='inmodel',scene_seed=8123,noise_seed=9123,control=None,poisson_control=True,margin=32,defects=None)
    save(folder/'recipe.json',recipe)
    expectation = folder/'expectation.npy'
    quiet_wait()
    build_expectation(recipe, expectation)
    generate_movie(recipe, expectation, folder)
    expectation.unlink()
    backend = get_cuda_backend(0); pool=backend.create_ingest_pool(n_threads=4); pool.set_direct_mrc(True)
    session=backend.create_resident_session()
    try:
        session.load_host_movie(pool.read_sync(folder/'movie.mrcs',slot_idx=0),clean_hot=False)
        truth=np.array([displacement(recipe,t,1440.,1023.) for t in range(76)]); truth-=truth.mean(0)
        records=[]
        for name, module in [('unfixed',original_stage0()),('fixed',stage0)]:
            quiet_wait(); start=time.monotonic()
            result=module.run_stage0_global(None,pixel_size=ANGPIX,cuda_backend=session)
            records.append(dict(engine=name,group=getattr(result,'temporal_group_size',1),
                                rms_px=float(np.sqrt(np.mean(np.sum((result.shifts-truth)**2,axis=1)))),
                                max_px=float(np.max(np.linalg.norm(result.shifts-truth,axis=1))),
                                seconds=time.monotonic()-start, shifts=result.shifts.tolist()))
            print('TRUTH',name,records[-1]['rms_px'],records[-1]['group'],flush=True)
        save(folder/'results.json',records)
    finally:
        session.close();pool.close()
    (folder/'movie.mrcs').unlink()


def main():
    p=argparse.ArgumentParser();p.add_argument('--mode',choices=['diagnose','census','truth','ctf'],required=True)
    p.add_argument('--split',choices=['dev','test'],default='dev');a=p.parse_args()
    {'diagnose':diagnose,'census':lambda:census(a.split),'truth':truth,'ctf':ctf}[a.mode]()

if __name__=='__main__':main()
