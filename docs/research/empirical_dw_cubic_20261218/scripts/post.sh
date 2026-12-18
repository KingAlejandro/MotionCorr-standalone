#!/bin/bash
# After driver_downstream.sh: final-binary timing, final-head CTest, CPU end-to-end runs.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
S=$W/src/docs/research/empirical_dw_cubic_20261218/scripts
until grep -q PP_DONE $W/downstream2.log; do sleep 20; done
$S/timing_final.sh
( export CUDA_VISIBLE_DEVICES=1 CUDA_DEVICE_ORDER=PCI_BUS_ID TMPDIR=$W/tmp; cd $W/build-final
  echo "ctest-final head $(git -C ../src-final rev-parse HEAD)"
  flock /tmp/motioncorr-gpu1-correctness.lock taskset -c 24-47 ctest -j 8 --output-on-failure --timeout 1800 > ../ctest_final.log 2>&1
  echo "CTEST_FINAL_RC=$?" )
$S/cpu_parity.sh
echo POST_DONE
