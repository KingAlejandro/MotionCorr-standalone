#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NVCC="${NVCC:-/usr/local/cuda/bin/nvcc}"
ARCH="${CUDA_ARCH:-sm_80}"
OUT="${1:-${SCRIPT_DIR}/libnextgen_mc_cuda.so}"

"$NVCC" -O3 -arch="$ARCH" -Xcompiler -fPIC -shared \
    "${SCRIPT_DIR}/nextgen_mc_cuda.cu" \
    -lcufft -o "$OUT"
echo "Built $OUT"
