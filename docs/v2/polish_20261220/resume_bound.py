"""Resume after the quiet window, disabling Open MPI socket binding."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os,sys,json,time,threading
S=Path('/mnt/clathrin/alex-research-20261219/polish');E=S.parent/'evalRefine';sif=S.parent/'relion-accel/relion-accel.sif'
sys.path.insert(0,str(E))
from tools.mceval.refine import run_eval as ev
from tools.mceval.refine.metrics import parse_postprocess_star,extract_endpoints
os.environ['RELION_CONTAINER_IMAGE']=str(sif)
os.environ['RELION_CONTAINER_RUN_ARGS']='--env CUDA_VISIBLE_DEVICES=2 --env CUDA_DEVICE_ORDER=PCI_BUS_ID'
realcmd=ev._apptainer_cmd;realrun=ev._run_in_container
receipts=json.loads((S/'commands_exact.json').read_text());lock=threading.Lock()
def bound(scratch,inner_cmd,**kwargs):
 if inner_cmd[0]=='mpirun':inner_cmd=[inner_cmd[0],'--bind-to','none',*inner_cmd[1:]]
 cmd=realcmd(scratch,inner_cmd,**kwargs);cmd[2:2]=['--bind','/mnt/clathrin:/mnt/clathrin'];return cmd
ev._apptainer_cmd=bound
def run(*a,**k):
 while (S.parent/'eff2x/QUIET_REQUEST').exists():time.sleep(10)
 r=realrun(*a,**k)
 with lock:
  receipts.append(dict(args=str(a),kwargs=str(k),rc=r[0],wall_s=r[1],mpi_binding='none' if a[2][0]=='mpirun' else 'not MPI'))
  (S/'commands_bound.json').write_text(json.dumps(receipts,indent=2))
 return r
ev._run_in_container=run
# Eight refinements finished before this change. Do not silently upgrade their
# resource evidence; all used default Open MPI binding and remain scientifically paired.
annotations={}
for arm in ['v1','v1_polish','v2','v2_polish']:
 for seed in ([101,202,303] if arm.startswith('v1') else [101]):
  annotations[f'{arm}/seed{seed}']=dict(mpi_binding='default',requested_outer_cpu_range='48-71',rank_cpu_masks='not captured; default binding may override taskset',clean_resource_pass=False,science_gpu_uuid='GPU-063e5232-7fc5-f1e6-7a0d-260577c4e598')
(S/'resource_annotations.json').write_text(json.dumps(annotations,indent=2))
for arm in ['v2','v2_polish']:
 seed=101;proj=S/'proj'/arm
 if (proj/'Refine_seed101/refine_meta.json').exists():
  print('EXISTING_COMPLETE',arm,101,flush=True);continue
 ppdir=proj/'PostProcess_seed101';ppdir.mkdir(exist_ok=True)
 cmd=['relion_postprocess','--i','Refine_seed101/run_half1_class001_unfil.mrc','--o','PostProcess_seed101/postprocess','--mask',ev.DEFAULT_MASK,'--angpix',f'{ev.EXTRACTED_ANGPIX:.6f}','--mtf',ev.DEFAULT_MTF,'--mtf_angpix',f'{ev.TUTORIAL_ANGPIX:.6f}','--auto_bfac','--autob_lowres','10']
 rc,dt=run(S,proj,cmd,S/'logs'/arm/'postprocess_seed101.log',sif=sif,cpu_range='48-71')
 assert rc==0,(arm,rc)
 for p in (proj/'Refine_seed101').glob('run_it*.mrc'):p.unlink()
 for p in (proj/'Refine_seed101').glob('run_it*_data.star'):p.unlink()
 rec=next(x for x in receipts if '/'+arm+'/refine_seed101.log' in x['args'])
 meta=dict(arm=arm,seed=101,gpu_index=2,gpu_uuid='GPU-063e5232-7fc5-f1e6-7a0d-260577c4e598',cpu_range='48-71',threads=4,ini_high=50.,pad=2,refine_rc=0,refine_wall_s=rec['wall_s'],postprocess_rc=rc,postprocess_wall_s=dt,mpi_binding='default',clean_resource_pass=False)
 (proj/'Refine_seed101/refine_meta.json').write_text(json.dumps(meta,indent=2))
 print('FINALIZED',arm,101,extract_endpoints(parse_postprocess_star(ppdir/'postprocess.star')),flush=True)
with ThreadPoolExecutor(max_workers=2) as pool:
 for seed in [202,303]:
  jobs=[pool.submit(ev.run_refine_seed,S,arm,seed,gpu_index=2,cpu_range='48-71',threads=4,sif=sif,lock_file=S/f'{arm}_seed{seed}.lock') for arm in ['v2','v2_polish']]
  for job in jobs:job.result()
print('ALL_DONE',flush=True)
