#!/usr/bin/env python3
"""Powered device-free simultaneous-RSS and ownership controls using a /proc fixture."""
from pathlib import Path
import tempfile
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools/multi_gpu'))
from tree_rss import OwnedTreeSampler


def require(ok,message):
    if not ok:raise AssertionError(message)


def put(proc,pid,ppid,start,rss):
    d=proc/str(pid);d.mkdir(exist_ok=True)
    fields=['R',str(ppid),str(pid if ppid==1 else 10),'10']+['0']*18
    fields[19]=str(start)
    (d/'stat').write_text(f'{pid} (process (name)) '+ ' '.join(fields))
    (d/'status').write_text(f'VmRSS:\t{rss} kB\nVmHWM:\t999999 kB\n')
    exe=d/'exe'
    if not exe.is_symlink():exe.symlink_to('/bin/owned-test')
    (d/'smaps_rollup').write_text(f'Pss: {rss//2} kB\n')


def main():
    with tempfile.TemporaryDirectory(prefix='tree-rss-controls-') as td:
        proc=Path(td)
        put(proc,10,1,100,50);put(proc,11,10,101,1000);put(proc,20,1,200,99999)
        s=OwnedTreeSampler(proc=proc);s.watch(10)
        first=s.snapshot();s.samples.append(first)
        require(first['rss_sum_kib']==1050,'owned child omitted or unrelated process admitted')
        require({p['pid'] for p in first['processes']}=={10,11},'ownership not exact')
        require(first['pss_sum_kib']==525,'PSS units/aggregation incorrect')
        put(proc,10,1,100,1000);put(proc,11,10,101,50)
        second=s.snapshot();s.samples.append(second)
        require(second['rss_sum_kib']==1050,'sequential peaks incorrectly summed')
        require(s.report()['peak_simultaneous_sum_rss_kib']==1050,'summed independent HWM instead of instantaneous RSS')
        print('PASS owned parent/child and non-overlapping peaks, unrelated high-RSS process excluded')
        put(proc,11,1,101,2000)
        require(s.snapshot()['rss_sum_kib']==3000,'known child lost across reparenting')
        put(proc,11,1,999,99999)
        require(s.snapshot()['rss_sum_kib']==1000,'reused unrelated PID admitted')
        print('PASS reparented owned child retained, PID reuse excluded')
        (proc/'10/status').write_text('Name: owned\n')
        bad=s.snapshot();s.samples.append(bad);s.errors.extend(bad['errors'])
        require(bad['rss_sum_kib'] is None and bad['errors'],'missing RSS became zero or success')
        require(s.report()['status']=='INCOMPLETE','sampling failure hidden')
        missing=OwnedTreeSampler(proc=proc/'missing');missing.watch(10)
        require(missing.report()['status']=='UNAVAILABLE' and missing.report()['peak_simultaneous_sum_rss_kib'] is None,
                'no /proc became zero or pass')
        print('PASS unavailable/error readings remain explicit')
        broken=OwnedTreeSampler(proc=proc)
        def fail():raise RuntimeError('powered sampler death')
        broken.snapshot=fail;broken.start();broken.join(timeout=2)
        require(not broken.is_alive() and broken.report()['status']=='INCOMPLETE','thread death became PASS')
        print('PASS sampler death is fail-closed evidence')

        # Bounded task/*/children walk control: ignores unrelated processes,
        # follows owned children, preserves reparented known child, rejects
        # recycled PID, and falls back cleanly when task/children is absent.
        walk_proc=proc/'walk';walk_proc.mkdir()
        put(walk_proc,10,1,100,50);put(walk_proc,11,10,101,1000)
        (walk_proc/'10/task/10').mkdir(parents=True)
        (walk_proc/'10/task/10/children').write_text('11\n')
        (walk_proc/'11/task/11').mkdir(parents=True)
        (walk_proc/'11/task/11/children').write_text('')
        # Unrelated process whose stat is intentionally unreadable/broken to
        # prove the bounded walk never touches it.
        (walk_proc/'999').mkdir()
        (walk_proc/'999/stat').write_text('corrupt-unrelated')
        ws=OwnedTreeSampler(proc=walk_proc);ws._use_children_walk=True;ws.watch(10)
        reads=[]
        orig_stat=ws.stat
        def spy_stat(pid):
            reads.append(pid)
            return orig_stat(pid)
        ws.stat=spy_stat
        snap=ws.snapshot()
        require(snap['rss_sum_kib']==1050 and {p['pid'] for p in snap['processes']}=={10,11},str(snap))
        require(999 not in reads,'bounded walk scanned unrelated host PID')
        require(ws._use_children_walk,'bounded walk unexpectedly disabled itself')
        # Reparented known child stays tracked; recycled PID is rejected
        put(walk_proc,11,1,101,2000)
        (walk_proc/'10/task/10/children').write_text('')
        snap2=ws.snapshot()
        require(snap2['rss_sum_kib']==2050,str(snap2))
        put(walk_proc,11,1,999,99999)
        snap3=ws.snapshot()
        require(snap3['rss_sum_kib']==50,str(snap3))
        # Missing task/children on a live process triggers safe full-scan fallback
        (walk_proc/'10/task/10/children').unlink()
        (walk_proc/'999/stat').unlink()
        snap4=ws.snapshot()
        require(snap4['rss_sum_kib']==50 and not ws._use_children_walk,str(snap4))
        print('PASS bounded task/children walk skips unrelated PIDs and falls back safely')
    return 0

if __name__=='__main__':raise SystemExit(main())
