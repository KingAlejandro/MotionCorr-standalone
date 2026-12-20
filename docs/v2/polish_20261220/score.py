from pathlib import Path
import sys,json,hashlib
import numpy as np
S=Path('/mnt/clathrin/alex-research-20261219/polish');sys.path.insert(0,str(S.parent/'evalRefine'))
from tools.mceval.refine.metrics import parse_postprocess_star,compute_rho,paired_seed_stats,extract_endpoints
seeds=[101,202,303];arms=['v1','v1_polish','v2','v2_polish'];result={"seeds":seeds,"gpu_uuid":"GPU-063e5232-7fc5-f1e6-7a0d-260577c4e598","cpu_range":"48-71","polishing_parameters":{"s_vel":.5,"s_div":5000,"s_acc":2,"training":"UNRUN; documented defaults"},"runs":{}}
pp={}
for arm in arms:
 result['runs'][arm]={}
 for seed in seeds:
  p=S/'proj'/arm/f'PostProcess_seed{seed}/postprocess.star'
  if not p.exists(): continue
  meta=S/'proj'/arm/f'Refine_seed{seed}/refine_meta.json'
  if not meta.exists(): continue
  data=parse_postprocess_star(p);pp[arm,seed]=data
  result['runs'][arm][seed]={'metadata':json.loads(meta.read_text()),'endpoints':extract_endpoints(data),'fsc':{k:v.tolist() for k,v in data['fsc'].items()},'postprocess_sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
result['comparisons']={}
for arm,ref in [('v2','v1'),('v2_polish','v1_polish'),('v1_polish','v1'),('v2_polish','v2')]:
 vals={seed:compute_rho(pp[arm,seed],pp[ref,seed]) for seed in seeds if (arm,seed) in pp and (ref,seed) in pp}
 if vals:
  assert all(v is not None for v in vals.values())
  result['comparisons'][arm+'/'+ref]={'by_seed':vals,'summary':paired_seed_stats(list(vals.values())),'complete':len(vals)==len(seeds)}
result['complete']=len(pp)==len(arms)*len(seeds)
result['resource_annotations']=json.loads((S/'resource_annotations.json').read_text())
for seed in [202,303]:
 masks=S/f'cpu_masks_seed{seed}.json'
 if masks.exists():
  observed=json.loads(masks.read_text())
  assert len(observed)==6 and all(x['cpu_mask']=='48-71' and '--bind-to none' in x['launcher'] for x in observed)
  for arm in ['v2','v2_polish']:
   result['resource_annotations'][f'{arm}/seed{seed}']=dict(mpi_binding='none',observed_rank_cpu_masks='48-71 (all ranks)',clean_resource_pass=True,evidence=masks.name)
result['clean_resource_pass']=False  # first eight runs used default Open MPI binding
result['timing_scope']='Operational shared-host times; not a clean CPU-allocation performance comparison.'
result['inference_scope']='Three paired refinement seeds, conditioned on one seed101 polishing reference split; identical half assignments retained across all arms.'

(S/'results.json').write_text(json.dumps(result,indent=2));print(json.dumps(result['comparisons'],indent=2));print('COMPLETE',result['complete'])
