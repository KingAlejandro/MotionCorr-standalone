#!/usr/bin/env bash
# Shared container settings for RELION 5.x + CTFFIND 4.1.14 on 4GPUs.
# Set RELION_CONTAINER_IMAGE to override the SIF path.

export RELION_CONTAINER_IMAGE="${RELION_CONTAINER_IMAGE:-/mnt/clathrin/alex-research-20261219/relion-accel/relion-accel.sif}"
export RELION_BASE="${RELION_BASE:-/home/alex/relion-container-tests}"
export EVAL_SCRATCH="${EVAL_SCRATCH:-/mnt/clathrin/alex-research-20261219/evalRefine}"
export APPTAINER_TMPDIR="${APPTAINER_TMPDIR:-${EVAL_SCRATCH}/tmp}"
export EVAL_GPU_INDEX="${EVAL_GPU_INDEX:-3}"

mkdir -p "${APPTAINER_TMPDIR}"

relion_exec() {
  apptainer exec --cleanenv --nv \
    --bind "${RELION_BASE}:${RELION_BASE}" \
    --bind "${EVAL_SCRATCH}:${EVAL_SCRATCH}" \
    --env "CUDA_VISIBLE_DEVICES=${EVAL_GPU_INDEX}" \
    --env "CUDA_DEVICE_ORDER=PCI_BUS_ID" \
    --env "TORCH_HOME=${RELION_BASE}/cache/torch" \
    --env "XDG_CACHE_HOME=${RELION_BASE}/cache/xdg" \
    --env "MPLCONFIGDIR=${RELION_BASE}/cache/matplotlib" \
    --env "HOME=${RELION_BASE}/cache/home" \
    --env "TMPDIR=${RELION_BASE}/tmp/alex/manual" \
    "${RELION_CONTAINER_IMAGE}" "$@"
}
