#!/bin/bash
# Downstream stages of driver.sh: projects, CTFFIND, extraction, reconstruction, post-processing.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
S=$W/src/docs/research/empirical_dw_cubic_20261218/scripts
ARMS="${ARMS:-baseline cubic emp emp_pool cubic_emp cubic_emp_pool}"
source $S/relion_env.sh
echo "DOWNSTREAM_START $(date -u +%FT%TZ)"
if [ "${SKIP_EXTRACT:-0}" != 1 ]; then
  /home/alex/.mc-venv/bin/python3 $S/setup_proj.py $ARMS
  ( for a in $ARMS; do echo $a; done ) | xargs -P 3 -I{} $S/ctffind_extract.sh {}
fi
/home/alex/.mc-venv/bin/python3 $S/plan_rec.py $ARMS || exit 1
echo "REC_START $(date -u +%FT%TZ)"
taskset -c 24-47 nice -n 5 xargs -P 22 -I{} -d '\n' bash -c '{}' < $W/exp/jobs_reconstruct.txt
echo "REC_DONE $(date -u +%FT%TZ) maps=$(ls $W/exp/rec/*/*.mrc | wc -l)"
/home/alex/.mc-venv/bin/python3 $S/plan_pp.py $ARMS || exit 1
taskset -c 24-47 nice -n 5 xargs -P 22 -I{} -d '\n' bash -c '{}' < $W/exp/jobs_postprocess.txt
echo "PP_DONE $(date -u +%FT%TZ) n=$(ls $W/exp/pp/*/*/postprocess.star | wc -l)"
