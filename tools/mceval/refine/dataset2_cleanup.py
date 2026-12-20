"""Release owned downloaded TIFFs only after all correction/control arms exist."""
import json
from .dataset2_download import ROOT, quiet_wait
from .common import sha256_file, validate_arm_dir

def main():
    quiet_wait()
    movies=json.loads((ROOT/'movies.json').read_text())
    stems=[m['stem'] for m in movies]
    for arm in ('v1','v1_rerun','v2','v1_noise05','v1_noise20'):
        validate_arm_dir(ROOT/'arms'/arm,verify_hashes=True,movie_stems=stems)
    receipt=[]
    # Keep movie 0 as a compact real-data preprocessing/ingest fixture.
    for movie in movies[1:]:
        path=ROOT/'raw'/movie['file']
        if not path.exists():continue
        recorded=json.loads((ROOT/'raw'/(movie['file']+'.json')).read_text())
        if path.stat().st_size!=recorded['bytes'] or sha256_file(path)!=recorded['sha256']:
            raise RuntimeError(f'Refusing cleanup of unverified input: {path}')
        path.unlink()
        receipt.append(dict(file=movie['file'],sha256=recorded['sha256'],bytes=recorded['bytes']))
    (ROOT/'raw_cleanup.json').write_text(json.dumps(dict(removed=receipt,freed_bytes=sum(x['bytes'] for x in receipt)),indent=2)+'\n')
    print('Freed downloaded TIFF bytes:',sum(x['bytes'] for x in receipt),flush=True)

if __name__=='__main__':main()
