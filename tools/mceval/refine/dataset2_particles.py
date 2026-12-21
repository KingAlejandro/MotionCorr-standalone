"""Verify the shared particle census and paired half assignments on actual STARs."""
import hashlib
import argparse
import json
from .common import read_star_loop
from .dataset2_download import ROOT

ARMS=('v1','v1_rerun','v2','v1_noise05','v1_noise20')

def identities(path,include_half=False):
    cols,rows=read_star_loop(path,'particles')
    keys=['_rlnMicrographName','_rlnCoordinateX','_rlnCoordinateY','_rlnImageName']
    if include_half:keys.append('_rlnRandomSubset')
    indices=[cols.index(k) for k in keys]
    return [tuple(row[i] for i in indices) for row in rows]

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--v2-arm',default='v2');args=parser.parse_args()
    arms=[args.v2_arm if arm=='v2' else arm for arm in ARMS]
    extracted={arm:identities(ROOT/'proj'/arm/'Extract_arm/particles.star') for arm in arms}
    expected=extracted['v1']
    if len(expected)!=3365 or any(rows!=expected for rows in extracted.values()):
        raise RuntimeError('Extracted particle identity/order mismatch')
    out=dict(n_particles=len(expected),unique_identities=len(set(expected)),
             extraction_identity_sha256=hashlib.sha256(json.dumps(expected).encode()).hexdigest(),
             all_extraction_orders_equal=True,paired_halves={})
    for seed in (101,202,303):
        paths={arm:ROOT/'proj'/arm/f'Refine_seed{seed}/run_data.star' for arm in arms}
        if not all(path.exists() for path in paths.values()):
            out['paired_halves'][str(seed)]='pending'
            continue
        rows={arm:identities(path,True) for arm,path in paths.items()}
        # RELION may sort particles during refinement. Pair by identity, not row.
        maps={arm:{row[:-1]:row[-1] for row in data} for arm,data in rows.items()}
        if any(data!=maps['v1'] for data in maps.values()):
            raise RuntimeError(f'Half assignment mismatch for seed {seed}')
        out['paired_halves'][str(seed)]='equal'
    (ROOT/'particle_census.json').write_text(json.dumps(out,indent=2)+'\n')
    print(json.dumps(out,indent=2))

if __name__=='__main__':main()
