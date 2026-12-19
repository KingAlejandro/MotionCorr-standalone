#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NVCC="${NVCC:-/usr/local/cuda/bin/nvcc}"
ARCH="${CUDA_ARCH:-sm_80}"
OUT="${1:-${SCRIPT_DIR}/libnextgen_mc_cuda.so}"

EXTRA_FLAGS=()
EXTRA_LIBS=(-lcufft -ltiff -lpthread)

if [ "${NGMC_USE_LIBDEFLATE:-1}" != "0" ] && \
   ( [ -f /usr/include/libdeflate.h ] || [ -f /usr/local/include/libdeflate.h ] ); then
    EXTRA_FLAGS+=(-DNGMC_HAVE_LIBDEFLATE)
    EXTRA_LIBS+=(-ldeflate)
fi

"$NVCC" -O3 -std=c++17 -arch="$ARCH" -Xcompiler "-fPIC -O3" -shared \
    "${EXTRA_FLAGS[@]}" \
    "${SCRIPT_DIR}/nextgen_mc_cuda.cu" \
    "${SCRIPT_DIR}/native_ingest.cpp" \
    "${EXTRA_LIBS[@]}" -o "$OUT"
echo "Built $OUT"
