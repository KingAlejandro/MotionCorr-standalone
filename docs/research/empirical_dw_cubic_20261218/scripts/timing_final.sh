#!/bin/bash
# Paired GPU wall-clock timing with the final binary: warm-up, then 3 rotations
# of 5 arms on GPU 1 / CPUs 24-47. Run when no other wave2B work uses CPUs 24-47.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
S=$W/src/docs/research/empirical_dw_cubic_20261218/scripts
B=$W/build-final/motioncorr
POOL="$W/exp/runs/final_emp/MotionCorr/Movies/*_empdw.star"
flags() { case $1 in baseline) echo "";; cubic) echo "--local_interp cubic";; emp) echo "--empirical_dw";;
          cubic_emp) echo "--local_interp cubic --empirical_dw";; emp_pool) echo "--empirical_dw_pool";; esac; }
run() { if [ $1 = emp_pool ]; then $S/mc_arm.sh timingF_$1_r$2 $B --empirical_dw_pool "$POOL"; else $S/mc_arm.sh timingF_$1_r$2 $B $(flags $1); fi; }
$S/mc_arm.sh timingF_warmup $B > /dev/null
for rep in 1 2 3; do
  case $rep in 1) order="baseline cubic emp cubic_emp emp_pool";; 2) order="emp_pool cubic_emp emp cubic baseline";;
               3) order="emp baseline emp_pool cubic cubic_emp";; esac
  for a in $order; do run $a $rep; done
done
echo TIMING_DONE
