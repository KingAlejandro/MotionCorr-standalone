"""Own-workspace cleanup receipts and shared-disk admission for extra arms."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time
from .dataset2_download import ROOT,quiet_wait
from .common import sha256_file


def workspace_bytes():
    total=0
    for p in ROOT.rglob('*'):
        try:
            if p.is_file() and not p.is_symlink():total+=p.stat().st_size
        except FileNotFoundError:pass
    return total


def projected_workspace_bytes(used,additional,transient,reserve):
    """Count allocated maps once, reserving only their still-unwritten peak."""
    return used+additional+max(0,reserve-transient)


def lomo_map_bytes():
    total=0;active=False
    for folder in (ROOT/'proj').glob('*/LOMO_seed101'):
        if not (folder/'lomo_meta.json').exists():active=True
        files=list(folder.glob('*_half*_class001_unfil.mrc'))+list(folder.glob('pp_lomo_*/postprocess*.mrc'))
        for path in files:
            try:total+=path.stat().st_size
            except FileNotFoundError:pass
    return total,active


def wait_for_budget(additional_bytes,headroom_gb=10):
    """Keep 15 GB globally and reserve the remaining bounded LOMO map peak."""
    while True:
        quiet_wait()
        df=subprocess.check_output(['df','-B1',str(ROOT)],text=True)
        free=shutil.disk_usage(ROOT).free;used=workspace_bytes()
        transient,active=lomo_map_bytes()
        # One 65-reconstruction-pair census plus 12 concurrent postprocess
        # outputs is <11GB at the fixed 256^3 protocol. Completed maps already
        # appear in `used`, so reserve only the remaining peak, not 11GB twice.
        future=11e9 if headroom_gb and (active or not (ROOT/'results.json').exists()) else 0
        remaining=max(0,future-transient)
        projected=projected_workspace_bytes(used,additional_bytes,transient,future)
        ok=free-additional_bytes-remaining>=15e9 and projected<=55e9
        record=dict(utc=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
                    df=df,free_bytes=free,workspace_bytes=used,additional_bytes=additional_bytes,
                    global_reserve_bytes=15e9,workspace_hard_cap_bytes=55e9,
                    allocated_lomo_map_bytes=transient,reserved_lomo_peak_bytes=future,
                    projected_global_free_bytes=free-additional_bytes-remaining,
                    projected_workspace_bytes=projected,admitted=ok)
        with (ROOT/'disk_checks_grouped.jsonl').open('a') as file:file.write(json.dumps(record)+'\n')
        if ok:return
        print('DISK_WAIT',record,flush=True);time.sleep(10)


def cleanup_validation():
    parity=json.loads((ROOT/'capture_validation/tutorial/parity.json').read_text())
    if len(parity)!=2 or not all(x['passed'] for x in parity):raise RuntimeError('Tutorial parity incomplete')
    paths=[]
    for label in ['unfixed','fixed']:
        paths+=list((ROOT/'capture_validation/tutorial'/label).glob('*.mrc'))
    for split,n in [('dev',24),('test',36)]:
        rows=json.loads((ROOT/'capture_validation'/split/'summary.json').read_text())
        if len(rows)!=n or any(x['group']!=1 or not x['coarse_exact'] or x['fine_max_abs_difference_px']!=0 for x in rows):
            raise RuntimeError('Capture census is not complete/unchanged')
        for movie in (ROOT/'capture_validation'/split).iterdir():
            if movie.is_dir():paths += [movie/'sum.mrc',movie/'field.npz']
    receipt=ROOT/'validation_payload_cleanup.json'
    records=json.loads(receipt.read_text()) if receipt.exists() else []
    for path in paths:
        if not path.exists() or path.is_symlink():continue
        quiet_wait()
        record=dict(path=str(path),bytes=path.stat().st_size,sha256=sha256_file(path),
                    reason='Completed parity/census; original reference outputs untouched')
        records.append(record);receipt.write_text(json.dumps(records,indent=2)+'\n')
        path.unlink()
    print('CLEANED_VALIDATION_GB',sum(x['bytes'] for x in records)/1e9,flush=True)


def cleanup_failed_iteration_maps():
    """Keep failed-start STARs/logs and map hashes; release obsolete iteration arrays."""
    receipt=ROOT/'failed_start_map_cleanup.json';records=json.loads(receipt.read_text()) if receipt.exists() else []
    for folder in (ROOT/'proj/v1').glob('Refine_seed*_ini50_partial'):
        for path in folder.glob('run_it*.mrc'):
            quiet_wait()
            records.append(dict(path=str(path),bytes=path.stat().st_size,sha256=sha256_file(path),
                                reason='Superseded 50A-start iteration map; failure STARs/logs retained'))
            receipt.write_text(json.dumps(records,indent=2)+'\n');path.unlink()
    print('CLEANED_FAILED_START_GB',sum(x['bytes'] for x in records)/1e9,flush=True)


def archive_partial_lomo():
    source=ROOT/'proj/v1/LOMO_seed101';archive=ROOT/'proj/v1/LOMO_seed101_workers12_partial'
    if source.exists():
        if archive.exists():raise RuntimeError('Partial LOMO archive already exists')
        source.rename(archive)
        logs=ROOT/'logs/v1/LOMO_seed101'
        if logs.exists():logs.rename(ROOT/'logs/v1/LOMO_seed101_workers12_partial')
    receipt=ROOT/'lomo_partial_map_cleanup.json';records=json.loads(receipt.read_text()) if receipt.exists() else []
    for path in archive.rglob('*.mrc'):
        quiet_wait()
        records.append(dict(path=str(path),bytes=path.stat().st_size,sha256=sha256_file(path),
                            reason='Unscored interrupted 12-worker LOMO; rerun all maps at36workers'))
        receipt.write_text(json.dumps(records,indent=2)+'\n');path.unlink()
    print('CLEANED_PARTIAL_LOMO_GB',sum(x['bytes'] for x in records)/1e9,flush=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('--cleanup-validation',action='store_true')
    p.add_argument('--cleanup-failed-iteration-maps',action='store_true')
    p.add_argument('--archive-partial-lomo',action='store_true');a=p.parse_args()
    if a.cleanup_validation:cleanup_validation()
    if a.cleanup_failed_iteration_maps:cleanup_failed_iteration_maps()
    if a.archive_partial_lomo:archive_partial_lomo()
    print('WORKSPACE_GB',workspace_bytes()/1e9,'FREE_GB',shutil.disk_usage(ROOT).free/1e9,flush=True)

if __name__=='__main__':main()
