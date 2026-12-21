from pathlib import Path
import json,os,sys
S=Path('/mnt/clathrin/alex-research-20261219/polish');sid=sys.argv[1];seed=sys.argv[2];rows=[]
for d in Path('/proc').iterdir():
 if not d.name.isdigit():continue
 try:
  stat=(d/'stat').read_text().split(') ',1)[1].split()
  if stat[3]!=sid:continue
  cmd=(d/'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
  if not cmd.startswith('relion_refine_mpi ') or f'--random_seed {seed} ' not in cmd:continue
  mask=next(x.split(':',1)[1].strip() for x in (d/'status').read_text().splitlines() if x.startswith('Cpus_allowed_list:'))
  launcher=(Path('/proc')/stat[1]/'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
  rows.append(dict(pid=int(d.name),cpu_mask=mask,cwd=os.readlink(d/'cwd'),command=cmd,launcher=launcher,seed=int(seed)))
 except (FileNotFoundError,ProcessLookupError):pass
assert len(rows)==6,(len(rows),'ranks not yet present')
assert all(r['cpu_mask']=='48-71' for r in rows),rows
assert all('--bind-to none' in r['launcher'] for r in rows),rows
(S/f'cpu_masks_seed{seed}.json').write_text(json.dumps(rows,indent=2));print([(r['pid'],r['cpu_mask'],r['cwd']) for r in rows])
