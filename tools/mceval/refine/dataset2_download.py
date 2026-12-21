"""Download a coordinate-bearing K3 subset with an explicit byte cap."""
import concurrent.futures
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote
from .common import read_star_loop, sha256_file

ROOT = Path('/mnt/clathrin/alex-research-20261219/dataset2')
QUIET = ROOT.parent / 'eff2x/QUIET_REQUEST'
BASE = 'https://ftp.ebi.ac.uk/empiar/world_availability/10579/data/'

def quiet_wait():
    while QUIET.exists():
        time.sleep(10)

def fetch(url, dest):
    quiet_wait()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    tmp = dest.with_suffix(dest.suffix + '.part')
    # A read error can arrive after hundreds of MB. Retry from the current
    # prefix rather than discarding it on each curl-internal retry. Publication
    # stays atomic; raw movies are checked against their original SHA-256 by
    # the producer/prefetcher before they can enter an arm.
    for attempt in range(7):
        quiet_wait()
        command=['curl','-4','-fSL','--no-progress-meter','--connect-timeout','10',
                 '--max-time','900','--max-filesize','600000000']
        offset=tmp.stat().st_size if tmp.exists() else 0
        if offset:command+=['--continue-at',str(offset)]
        command += [url,'-o',str(tmp)]
        code=subprocess.run(command).returncode
        if code==0:
            tmp.replace(dest)
            return
        if code in (33,36) and offset:
            # A server that refuses ranges needs a fresh transfer.
            tmp.unlink(missing_ok=True)
        if code==23 or attempt==6:raise subprocess.CalledProcessError(code,command)
        time.sleep(min(2**attempt,20))

def normal(name):
    return Path(name).stem.replace('.', '_')

def main():
    assets = ROOT / 'assets'
    fetch('https://ftp.ebi.ac.uk/pub/databases/emdb/structures/EMD-30686/map/emd_30686.map.gz', assets/'reference.map.gz')
    fetch(BASE+'run_data.star', assets/'particles.star')
    fetch(BASE+'apoF_set3_noEF_gain.mrc', assets/'gain.mrc')
    fetch(BASE+'dataset_details_apoF_set3_noEF.txt', assets/'dataset10579.txt')
    fetch(BASE+'0706.apoF.1_set3_noEF/', assets/'index10579.html')
    cols, rows = read_star_loop(assets/'particles.star', 'particles')
    mi = cols.index('_rlnMicrographName')
    counts = {}
    for row in rows:
        stem = Path(row[mi]).stem
        counts[stem] = counts.get(stem, 0) + 1
    names = re.findall(r'href="([^"/]+\.tif)"', (assets/'index10579.html').read_text())
    matches = sorted((n for n in names if normal(n) in counts and '_314-' in n), key=normal)[:64]
    if len(matches) != 64:
        raise RuntimeError(f'Only {len(matches)} coordinate-bearing movies')
    # 400 MB/file is above this entry's observed ~300 MB; hard cap download at 60 GB.
    if len(matches)*400_000_000 + 1_000_000_000 > 60_000_000_000:
        raise RuntimeError('Download budget exceeded')
    manifest = [{'file': n, 'stem': normal(n), 'n_particles': counts[normal(n)],
                 'url': BASE+'0706.apoF.1_set3_noEF/'+quote(n)} for n in matches]
    (ROOT/'movies.json').write_text(json.dumps(manifest, indent=2)+'\n')
    def download(m):
        p = ROOT/'raw'/m['file']
        fetch(m['url'], p)
        if p.stat().st_size > 400_000_000:
            raise RuntimeError('Movie exceeds byte budget')
        info = {**m, 'bytes': p.stat().st_size, 'sha256': sha256_file(p)}
        (ROOT/'raw'/(m['file']+'.json')).write_text(json.dumps(info)+'\n')
        print('downloaded', m['file'], info['bytes'], flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(download, manifest))
    print('DOWNLOAD COMPLETE', sum(m['n_particles'] for m in manifest), flush=True)

if __name__ == '__main__':
    main()
