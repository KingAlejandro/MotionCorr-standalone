#!/bin/bash
# Full Wave 2B experiment on 4GPUs (GPU 1, CPUs 24-47, scratch under wave2B).
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
S=$W/src/docs/research/empirical_dw_cubic_20261218/scripts
NEW=$W/build/motioncorr
RC2=/mnt/clathrin/alex-research-20261218/trackB/build-rc2/motioncorr
POOL="$W/exp/runs/emp/MotionCorr/Movies/*_empdw.star"
ARMS="baseline cubic emp emp_pool cubic_emp cubic_emp_pool"
mkdir -p $W/exp/logs
echo "DRIVER_START $(date -u +%FT%TZ) src=$(git -C $W/src rev-parse HEAD)"
# 1. Motion correction, every arm (stage times in each movie log).
$S/mc_arm.sh rc2 $RC2
$S/mc_arm.sh baseline $NEW
$S/mc_arm.sh cubic $NEW --local_interp cubic
$S/mc_arm.sh emp $NEW --empirical_dw
$S/mc_arm.sh emp_pool $NEW --empirical_dw_pool "$POOL"
$S/mc_arm.sh cubic_emp $NEW --local_interp cubic --empirical_dw
$S/mc_arm.sh cubic_emp_pool $NEW --local_interp cubic --empirical_dw_pool "$POOL"
# 2. Paired wall-clock timing: 3 rotations of 4 arms after a warm-up run.
$S/mc_arm.sh timing_warmup $NEW > /dev/null
for rep in 1 2 3; do
  case $rep in 1) order="baseline cubic emp cubic_emp";; 2) order="cubic_emp emp cubic baseline";; 3) order="emp baseline cubic_emp cubic";; esac
  for a in $order; do
    case $a in baseline) f="";; cubic) f="--local_interp cubic";; emp) f="--empirical_dw";; cubic_emp) f="--local_interp cubic --empirical_dw";; esac
    $S/mc_arm.sh timing_${a}_r$rep $NEW $f
  done
done
# 3. Downstream RELION 5 substrate.
/home/alex/.mc-venv/bin/python3 $S/setup_proj.py $ARMS
( for a in $ARMS; do echo $a; done ) | xargs -P 3 -I{} $S/ctffind_extract.sh {}
/home/alex/.mc-venv/bin/python3 $S/plan_rec.py $ARMS
echo "REC_START $(date -u +%FT%TZ)"
taskset -c 24-47 nice -n 5 xargs -P 22 -I{} -d '\n' bash -c '{}' < $W/exp/jobs_reconstruct.txt
echo "REC_DONE $(date -u +%FT%TZ) maps=$(ls $W/exp/rec/*/*.mrc | wc -l)"
/home/alex/.mc-venv/bin/python3 $S/plan_pp.py $ARMS
taskset -c 24-47 nice -n 5 xargs -P 22 -I{} -d '\n' bash -c '{}' < $W/exp/jobs_postprocess.txt
echo "PP_DONE $(date -u +%FT%TZ) n=$(ls $W/exp/pp/*/*/postprocess.star | wc -l)"
echo DRIVER_DONE
