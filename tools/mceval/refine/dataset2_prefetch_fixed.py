"""Bounded eight-movie download lookahead for the versioned K3 rerun.

Use distinct temporary paths so a simultaneous foreground fetch cannot corrupt
its .part file. Every payload is checked against the original retained hash.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import fcntl
import argparse
import time
import subprocess
from .dataset2_download import ROOT,fetch,quiet_wait
from .common import sha256_file


def _prefetch(arm_name,window):
    movies=json.loads((ROOT/'movies.json').read_text());arm=ROOT/'arms'/arm_name
    def done(m):return (arm/(m['stem']+'.json')).exists()
    def download(m):
        raw=ROOT/'raw'/m['file']
        if raw.exists() or done(m):return
        quiet_wait();temporary=raw.with_name(raw.name+'.prefetch-cache')
        partial=temporary.with_suffix(temporary.suffix+'.part')
        # Recover a prefix retained by an earlier interrupted prefetch process.
        older=list(raw.parent.glob(raw.name+'.prefetch-*.part'))
        older=[p for p in older if p!=partial]
        if older and not partial.exists():max(older,key=lambda p:p.stat().st_size).replace(partial)
        try:
            fetch(m['url'],temporary)
        except subprocess.CalledProcessError as error:
            if error.returncode not in (5,6,7,18,28,35,52,55,56):raise
            # Optional lookahead must not stop because a foreground fetch won
            # the race, or because a transient network failure needs more time.
            print('PREFETCH_RETRY',m['stem'],error.returncode,flush=True)
            return
        expected=json.loads(raw.with_name(raw.name+'.json').read_text())['sha256']
        if sha256_file(temporary)!=expected:raise RuntimeError('Prefetch payload changed')
        if raw.exists() or done(m):temporary.unlink()
        else:temporary.replace(raw)
        print('PREFETCH',m['stem'],flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        while not all(done(m) for m in movies):
            pending=[i for i,m in enumerate(movies) if not done(m)]
            first=pending[0]
            batch=movies[first:min(first+window,len(movies))]
            if arm_name!='v2_capture_fix':
                from .dataset2_storage import wait_for_budget
                incoming=sum(400_000_000 for m in batch if not (ROOT/'raw'/m['file']).exists() and not done(m))
                wait_for_budget(incoming+2.3e9)
            list(pool.map(download,batch))
            time.sleep(5)
    print('PREFETCH_COMPLETE',flush=True)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--arm',default='v2_capture_fix')
    parser.add_argument('--window',type=int,default=8);args=parser.parse_args()
    with open('/tmp/motioncorr-dataset2-prefetch.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        _prefetch(args.arm,args.window)

if __name__=='__main__':main()
