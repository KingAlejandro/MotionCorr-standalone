"""Tutorial polishing evaluation; fixed reference halves and exact particle sampling."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os,sys,json,time,shutil,threading
S=Path('/mnt/clathrin/alex-research-20261219/polish'); E=S.parent/'evalRefine'; T=Path('/home/alex/MotionCorr-standalone/relion30_tutorial'); sif=S.parent/'relion-accel/relion-accel.sif'
sys.path[:0]=[str(S/'repo'),str(E)]
from tools.mceval.refine import run_eval as ev
from tools.mceval.refine.common import read_star_loop,write_star_table
from research.nextgen_mc.relion_io import write_corrected_micrographs_star
os.environ['RELION_CONTAINER_IMAGE']=str(sif)
os.environ['RELION_CONTAINER_RUN_ARGS']='--env CUDA_VISIBLE_DEVICES=2 --env CUDA_DEVICE_ORDER=PCI_BUS_ID'
os.environ['CUDA_VISIBLE_DEVICES']='2'
os.environ['OMP_NUM_THREADS']='12'
realcmd=ev._apptainer_cmd
realrun=ev._run_in_container
receipts=[]; receipt_lock=threading.Lock()
def bound(*a,**k):
 cmd=realcmd(*a,**k);cmd[2:2]=['--bind','/mnt/clathrin:/mnt/clathrin'];return cmd
ev._apptainer_cmd=bound
def quiet():
 while (S.parent/'eff2x/QUIET_REQUEST').exists():time.sleep(10)
def run(*a,**k):
 quiet();r=realrun(*a,**k)
 with receipt_lock:
  receipts.append(dict(args=str(a),kwargs=str(k),rc=r[0],wall_s=r[1]))
  (S/'commands_exact.json').write_text(json.dumps(receipts,indent=2))
 return r
ev._run_in_container=run

def prepare(arm,src):
 proj=S/'proj'/arm;proj.mkdir(parents=True)
 orig=E/'proj'/src
 for p in orig.iterdir():
  if p.name.startswith(('Refine_seed','PostProcess_seed','LOMO')) or p.name=='Extract_arm':continue
  (proj/p.name).symlink_to(p)
 (proj/'Movies').symlink_to(T/'Movies');(proj/'InputRefine').symlink_to(orig/'Refine_seed101')
 (proj/'input_postprocess.star').write_text((orig/'PostProcess_seed101/postprocess.star').read_text().replace('Refine_seed101/','InputRefine/'))
 shutil.copyfile(orig/'Refine_seed101/run_data.star',proj/'input_particles.star')
 entries=[]
 for mp in sorted((E/'arms'/src).glob('*_noDW.mrc')):
  stem=mp.name[:-9]
  meta=S/('v1_mc/MotionCorr/Movies' if arm=='v1' else 'v2_mc_200')/f'{stem}.star'
  assert meta.exists(),meta
  entries.append(dict(micrograph_dw=f'MotionCorr/job002/Movies/{stem}.mrc',micrograph_nodw=f'MotionCorr/job002/Movies/{stem}_noDW.mrc',metadata_star=str(meta),accum_total_A=0,accum_early_A=0,accum_late_A=0))
 assert len(entries)==24
 write_corrected_micrographs_star(proj/'corr_mics.star',entries,.885,200)

def polish(arm):
 proj=S/'proj'/arm
 cmd=['relion_motion_refine','--i','input_particles.star','--f','input_postprocess.star','--corr_mic','corr_mics.star','--o','Polish/','--s_vel','0.5','--s_div','5000','--s_acc','2','--angpix_ref','1.24453125','--combine_frames','--j','12']
 rc,dt=run(S,proj,cmd,S/'logs'/f'{arm}_polish_exact.log',sif=sif,cpu_range='48-71',env_extra={'CUDA_VISIBLE_DEVICES':'2','CUDA_DEVICE_ORDER':'PCI_BUS_ID'})
 assert rc==0,(arm,rc)
 assert len(read_star_loop(proj/'Polish/shiny.star','particles')[1])==4452
 oc,orr=read_star_loop(proj/'Polish/shiny.star','optics')
 assert abs(float(orr[0][oc.index('_rlnImagePixelSize')])-ev.EXTRACTED_ANGPIX)<5e-7
 print('POLISH_DONE',arm,dt,flush=True)

def clean_particles(source,dest,halves=None):
 oc,orr=read_star_loop(source,'optics');pc,pr=read_star_loop(source,'particles')
 drop={'_rlnAngleRot','_rlnAngleTilt','_rlnAnglePsi','_rlnOriginXAngst','_rlnOriginYAngst','_rlnNormCorrection','_rlnClassNumber','_rlnLogLikeliContribution','_rlnMaxValueProbDistribution','_rlnNrOfSignificantSamples'}
 keep=[i for i,c in enumerate(pc) if c not in drop]
 newcols=[pc[i] for i in keep];newrows=[[r[i] for i in keep] for r in pr]
 if halves is not None:
  newcols.append('_rlnRandomSubset')
  for r,nr in zip(pr,newrows):nr.append(halves[r[pc.index('_rlnImageName')]])
 dest.write_text(write_star_table('optics',oc,orr)+'\n'+write_star_table('particles',newcols,newrows))

for arm,src in [('v1','v1'),('v2','v2_candidate3')]:prepare(arm,src)
with ThreadPoolExecutor(max_workers=2) as pool:
 jobs=[pool.submit(polish,a) for a in ['v1','v2']]
 for job in jobs:job.result()
for arm in ['v1','v2']:
 proj=S/'proj'/arm
 ev.run_extract(S,arm,cpu_range='48-71',sif=sif)
 cols,rows=read_star_loop(proj/'input_particles.star','particles')
 halves={r[cols.index('_rlnImageName')]:r[cols.index('_rlnRandomSubset')] for r in rows}
 clean_particles(proj/'Extract_arm/particles.star',proj/'Extract_arm/particles.star',halves)
 shiny=S/'proj'/f'{arm}_polish';shiny.mkdir()
 for name in ['Class3D','MaskCreate','mtf_k2_200kV.star','MotionCorr','Polish']:(shiny/name).symlink_to(proj/name)
 (shiny/'Extract_arm').mkdir()
 clean_particles(proj/'Polish/shiny.star',shiny/'Extract_arm/particles.star')
 with ThreadPoolExecutor(max_workers=2) as pool:
  for seed in [101,202,303]:
   jobs=[pool.submit(ev.run_refine_seed,S,a,seed,gpu_index=2,cpu_range='48-71',threads=4,sif=sif,lock_file=S/f'{a}_seed{seed}.lock') for a in [arm,f'{arm}_polish']]
   for job in jobs:job.result()
print('ALL_DONE',flush=True)
