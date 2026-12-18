#!/bin/bash
# usage: mc_arm.sh <arm> <binary> [extra motioncorr flags...]
# One process, all 24 tutorial movies, GPU 1 (CUDA_VISIBLE_DEVICES=1), CPUs 24-47.
set -u
W=/mnt/clathrin/alex-research-20261218/wave2B
T=/home/alex/MotionCorr-standalone/relion30_tutorial
arm=$1; bin=$2; shift 2
R=$W/exp/runs/$arm
rm -rf "$R"; mkdir -p "$R"; cd "$R"
ln -sfn $T/Movies Movies
cp $T/movies.star movies.star
export CUDA_VISIBLE_DEVICES=1 CUDA_DEVICE_ORDER=PCI_BUS_ID
start=$(date +%s.%N)
flock /tmp/motioncorr-gpu1-correctness.lock taskset -c 24-47 "$bin" --i movies.star --o MotionCorr \
  --use_own --gpu 0 --j 8 --dose_weighting --dose_per_frame 1.277 --patch_x 5 --patch_y 5 --bfactor 150 \
  --gainref $T/Movies/gain.mrc "$@" > run.log 2>&1
rc=$?
end=$(date +%s.%N)
n=$(ls MotionCorr/Movies/*_frameImage.mrc 2>/dev/null | wc -l)
echo "arm=$arm rc=$rc movies=$n wall_s=$(echo "$end - $start" | bc) gpu_uuid=$(nvidia-smi -i 1 --query-gpu=uuid --format=csv,noheader) binary_sha256=$(sha256sum $bin | cut -c1-64) flags=$*" > RUN_RC.txt
cat RUN_RC.txt
