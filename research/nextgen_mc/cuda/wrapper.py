"""ctypes wrapper for libnextgen_mc_cuda.so (GPU kernels + native C++ movie ingest)."""

from __future__ import annotations

import atexit
import ctypes
import os
from pathlib import Path
from typing import Dict, Literal, Optional, Tuple

import numpy as np

from ..basis import DisplacementBasis
from ..stage1_weights import TileGeometry, equivalent_300kv_doses, grant_grigorieff_amp
from ..stage3_reconstruct import (
    Stage3Result,
    _build_recon_tile_plan,
    _recon_tile_stride,
    compute_coverage_mask,
)

_c_float_p = ctypes.POINTER(ctypes.c_float)
_c_double_p = ctypes.POINTER(ctypes.c_double)
_c_int_p = ctypes.POINTER(ctypes.c_int)

NGMC_DTYPE_UINT8 = 0
NGMC_DTYPE_UINT16 = 1
NGMC_DTYPE_INT8 = 2
NGMC_DTYPE_INT16 = 3
NGMC_DTYPE_FLOAT32 = 4

_NGMC_DTYPE_TO_NP = {
    NGMC_DTYPE_UINT8: np.dtype(np.uint8),
    NGMC_DTYPE_UINT16: np.dtype(np.uint16),
    NGMC_DTYPE_INT8: np.dtype(np.int8),
    NGMC_DTYPE_INT16: np.dtype(np.int16),
    NGMC_DTYPE_FLOAT32: np.dtype(np.float32),
}

# Sentinel indicating fixed-pattern b_map is kept resident on GPU in MovieSession.
_RESIDENT_BMAP = np.empty((0, 0), dtype=np.float32)


class NgmcHostMovie(ctypes.Structure):
    """C ABI descriptor for a movie decoded into a NativeIngestPool staging slot."""

    _fields_ = [
        ("data", ctypes.c_void_p),
        ("n_frames", ctypes.c_int),
        ("ny", ctypes.c_int),
        ("nx", ctypes.c_int),
        ("dtype", ctypes.c_int),
        ("slot_idx", ctypes.c_int),
        ("is_pinned", ctypes.c_int),
        ("n_bytes", ctypes.c_size_t),
        ("pixel_size", ctypes.c_double),
        ("direct_fd", ctypes.c_int),
        ("direct_off", ctypes.c_int64),
        ("error_msg", ctypes.c_char * 256),
    ]

    def as_numpy_view(self) -> np.ndarray:
        """Zero-copy NumPy view into the staging slot (valid until slot is reused)."""
        dt = _NGMC_DTYPE_TO_NP[int(self.dtype)]
        n_elem = int(self.n_frames) * int(self.ny) * int(self.nx)
        buf = (ctypes.c_byte * int(self.n_bytes)).from_address(int(self.data))
        return np.frombuffer(buf, dtype=dt, count=n_elem).reshape(
            (int(self.n_frames), int(self.ny), int(self.nx))
        )


class NativeIngestPool:
    """2-slot pinned host staging pool with 1-movie background C++ TIFF/MRC prefetcher."""

    def __init__(self, backend: "CudaBackend", n_threads: int = 0) -> None:
        self.backend = backend
        self.ptr = backend.lib.ngmc_ingest_pool_create(int(n_threads))
        if not self.ptr:
            raise RuntimeError("ngmc_ingest_pool_create failed")

    def close(self) -> None:
        if self.ptr:
            self.backend.lib.ngmc_ingest_pool_destroy(ctypes.c_void_p(self.ptr))
            self.ptr = 0

    def __enter__(self) -> "NativeIngestPool":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def read_sync(
        self,
        path: Path,
        first_frame: int = 1,
        last_frame: int = -1,
        slot_idx: int = 0,
    ) -> NgmcHostMovie:
        out = NgmcHostMovie()
        rc = self.backend.lib.ngmc_ingest_read_sync(
            ctypes.c_void_p(self.ptr),
            os.fsencode(str(path)),
            int(first_frame),
            int(last_frame),
            int(slot_idx),
            ctypes.byref(out),
        )
        if rc != 0:
            msg = out.error_msg.decode("utf-8", errors="replace")
            raise RuntimeError(f"ngmc_ingest_read_sync({path}) failed rc={rc}: {msg}")
        return out

    def prefetch_start(
        self,
        path: Path,
        first_frame: int = 1,
        last_frame: int = -1,
        slot_idx: int = 0,
    ) -> None:
        rc = self.backend.lib.ngmc_ingest_prefetch_start(
            ctypes.c_void_p(self.ptr),
            os.fsencode(str(path)),
            int(first_frame),
            int(last_frame),
            int(slot_idx),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_ingest_prefetch_start({path}) failed rc={rc}")

    def prefetch_wait(self) -> NgmcHostMovie:
        out = NgmcHostMovie()
        rc = self.backend.lib.ngmc_ingest_prefetch_wait(
            ctypes.c_void_p(self.ptr),
            ctypes.byref(out),
        )
        if rc != 0:
            msg = out.error_msg.decode("utf-8", errors="replace")
            raise RuntimeError(f"ngmc_ingest_prefetch_wait failed rc={rc}: {msg}")
        return out

    def prefetch_cancel(self) -> None:
        if self.ptr:
            self.backend.lib.ngmc_ingest_prefetch_cancel(ctypes.c_void_p(self.ptr))

    def pin_slot(self, slot_idx: int) -> bool:
        rc = self.backend.lib.ngmc_ingest_pin_slot(ctypes.c_void_p(self.ptr), int(slot_idx))
        return rc == 0

    def set_direct_mrc(self, enable: bool) -> None:
        self.backend.lib.ngmc_ingest_set_direct_mrc(ctypes.c_void_p(self.ptr), 1 if enable else 0)


class CudaBackend:
    """Thin ctypes interface to libnextgen_mc_cuda.so."""

    def __init__(self, lib_path: Path, device_id: int = 0) -> None:
        self.lib_path = Path(lib_path)
        self.lib = ctypes.CDLL(str(self.lib_path))
        self._configure_signatures()
        rc = self.lib.ngmc_set_device(int(device_id))
        if rc != 0:
            raise RuntimeError(f"ngmc_set_device({device_id}) failed with rc={rc}")
        self.device_id = int(device_id)
        self._pooled_session: Optional[MovieSession] = None
        self._pooled_in_use: bool = False
        self._shared_ingest_pool: Optional[NativeIngestPool] = None

    def _configure_signatures(self) -> None:
        self.lib.ngmc_set_device.argtypes = [ctypes.c_int]
        self.lib.ngmc_set_device.restype = ctypes.c_int

        self.lib.ngmc_stage0_pairwise_cuda.argtypes = [
            _c_float_p, _c_float_p, _c_double_p, _c_int_p, _c_int_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_double, ctypes.c_float, ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_stage0_pairwise_cuda.restype = ctypes.c_int

        self.lib.ngmc_fixed_pattern_cuda.argtypes = [
            _c_float_p, _c_double_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_float, _c_float_p,
        ]
        self.lib.ngmc_fixed_pattern_cuda.restype = ctypes.c_int

        self.lib.ngmc_extract_tile_spectra_cuda.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_int_p, _c_int_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p,
        ]
        self.lib.ngmc_extract_tile_spectra_cuda.restype = ctypes.c_int

        self.lib.ngmc_stage2_create.argtypes = [
            _c_float_p, _c_float_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_stage2_create.restype = ctypes.c_void_p

        self.lib.ngmc_stage2_eval.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_stage2_eval.restype = ctypes.c_int

        self.lib.ngmc_stage2_destroy.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_stage2_destroy.restype = None

        self.lib.ngmc_stage3_reconstruct_cuda.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_stage3_reconstruct_cuda.restype = ctypes.c_int

        # Resident MovieGPUSession API
        self.lib.ngmc_session_create.argtypes = [
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_create.restype = ctypes.c_void_p

        self.lib.ngmc_session_create_empty.argtypes = []
        self.lib.ngmc_session_create_empty.restype = ctypes.c_void_p

        self.lib.ngmc_session_destroy.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_session_destroy.restype = None

        self.lib.ngmc_session_set_gain.argtypes = [
            ctypes.c_void_p, _c_float_p, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_set_gain.restype = ctypes.c_int

        self.lib.ngmc_session_load_raw.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_float, _c_int_p,
        ]
        self.lib.ngmc_session_load_raw.restype = ctypes.c_int

        self.lib.ngmc_session_load_fd.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_float, _c_int_p,
        ]
        self.lib.ngmc_session_load_fd.restype = ctypes.c_int

        self.lib.ngmc_session_begin_async_load.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_begin_async_load.restype = ctypes.c_int

        self.lib.ngmc_session_begin_async_load_fd.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_begin_async_load_fd.restype = ctypes.c_int

        self.lib.ngmc_ingest_set_direct_mrc.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.ngmc_ingest_set_direct_mrc.restype = None

        self.lib.ngmc_session_finish_async_load.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_float, ctypes.c_float, _c_int_p,
        ]
        self.lib.ngmc_session_finish_async_load.restype = ctypes.c_int

        self.lib.ngmc_session_get_frames_f32.argtypes = [ctypes.c_void_p, _c_float_p]
        self.lib.ngmc_session_get_frames_f32.restype = ctypes.c_int

        self.lib.ngmc_session_get_defect_stats.argtypes = [ctypes.c_void_p, _c_int_p]
        self.lib.ngmc_session_get_defect_stats.restype = ctypes.c_int

        self.lib.ngmc_session_get_defect_coords.argtypes = [ctypes.c_void_p, _c_int_p]
        self.lib.ngmc_session_get_defect_coords.restype = ctypes.c_int

        self.lib.ngmc_session_get_defect_mask.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint8)]
        self.lib.ngmc_session_get_defect_mask.restype = ctypes.c_int

        self.lib.ngmc_session_downsample.argtypes = [
            ctypes.c_void_p, ctypes.c_int, _c_float_p,
        ]
        self.lib.ngmc_session_downsample.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_pairwise.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_double,
            _c_int_p, _c_int_p, ctypes.c_int, _c_double_p, ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p, _c_int_p, _c_int_p,
        ]
        self.lib.ngmc_session_stage0_pairwise.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_pairwise_ex.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_double,
            _c_int_p, _c_int_p, ctypes.c_int, _c_double_p, ctypes.c_int,
            ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p,
            _c_int_p, _c_int_p, _c_int_p, _c_int_p,
        ]
        self.lib.ngmc_session_stage0_pairwise_ex.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_pairwise_pooled.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_double,
            _c_int_p, _c_int_p, ctypes.c_int, ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage0_pairwise_pooled.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_fine_prepare.argtypes = [
            ctypes.c_void_p, ctypes.c_int,
            _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage0_fine_prepare.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_fine_set_weights.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage0_fine_set_weights.restype = ctypes.c_int

        self.lib.ngmc_session_stage0_fine_eval.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage0_fine_eval.restype = ctypes.c_int

        self.lib.ngmc_session_stage1_prepare_ds2.argtypes = [
            ctypes.c_void_p, _c_int_p, _c_int_p,
        ]
        self.lib.ngmc_session_stage1_prepare_ds2.restype = ctypes.c_int

        self.lib.ngmc_session_fixed_pattern.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_float_p, ctypes.c_float, _c_float_p,
        ]
        self.lib.ngmc_session_fixed_pattern.restype = ctypes.c_int

        self.lib.ngmc_session_fixed_pattern_resident.argtypes = [
            ctypes.c_void_p, _c_double_p, ctypes.c_float, _c_float_p, _c_double_p,
        ]
        self.lib.ngmc_session_fixed_pattern_resident.restype = ctypes.c_int

        self.lib.ngmc_session_fixed_pattern_ex.argtypes = [
            ctypes.c_void_p, _c_double_p, ctypes.c_float,
            ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_double_p,
        ]
        self.lib.ngmc_session_fixed_pattern_ex.restype = ctypes.c_int

        self.lib.ngmc_session_stage1_tiles_and_power.argtypes = [
            ctypes.c_void_p, _c_float_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, _c_float_p,
            _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_float_p, _c_double_p,
            _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage1_tiles_and_power.restype = ctypes.c_int

        self.lib.ngmc_session_stage1_tiles_and_power_ex.argtypes = [
            ctypes.c_void_p, ctypes.c_int, _c_float_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, _c_float_p,
            _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_float_p, _c_double_p,
            _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage1_tiles_and_power_ex.restype = ctypes.c_int

        self.lib.ngmc_session_stage1_tiles_and_power_v2.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, _c_float_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, _c_float_p,
            _c_int_p, ctypes.c_int, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_float_p, _c_double_p,
            _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage1_tiles_and_power_v2.restype = ctypes.c_int

        self.lib.ngmc_session_set_weights.argtypes = [ctypes.c_void_p, _c_float_p]
        self.lib.ngmc_session_set_weights.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_eval.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_eval.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_set_basis.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p, _c_double_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_stage2_set_basis.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_set_rho.argtypes = [
            ctypes.c_void_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_set_rho.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_eval_theta.argtypes = [
            ctypes.c_void_p, _c_double_p, ctypes.c_int,
            _c_double_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_eval_theta.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_eval_obj_theta.argtypes = [
            ctypes.c_void_p, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_eval_obj_theta.restype = ctypes.c_int

        self.lib.ngmc_session_stage2_finish_grad_theta.argtypes = [
            ctypes.c_void_p, ctypes.c_int, _c_double_p, _c_double_p,
        ]
        self.lib.ngmc_session_stage2_finish_grad_theta.restype = ctypes.c_int

        self.lib.ngmc_session_set_stage3_hdose.argtypes = [
            ctypes.c_void_p, _c_float_p, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_session_set_stage3_hdose.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_set_output_mask.argtypes = [
            ctypes.c_void_p, ctypes.c_int,
        ]
        self.lib.ngmc_session_stage3_set_output_mask.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_reconstruct.argtypes = [
            ctypes.c_void_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_reconstruct.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_reconstruct_ex.argtypes = [
            ctypes.c_void_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, _c_float_p, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_reconstruct_ex.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_reconstruct_pinned.argtypes = [
            ctypes.c_void_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(_c_float_p), ctypes.POINTER(_c_float_p), ctypes.POINTER(_c_float_p),
            _c_float_p, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_reconstruct_pinned.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_reconstruct_pinned_ex.argtypes = [
            ctypes.c_void_p,
            _c_int_p, _c_int_p, ctypes.c_int,
            _c_float_p, _c_float_p, _c_int_p, _c_float_p, _c_float_p, _c_float_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _c_float_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(_c_float_p), ctypes.POINTER(_c_float_p), ctypes.POINTER(_c_float_p),
            _c_float_p, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_reconstruct_pinned_ex.restype = ctypes.c_int

        self.lib.ngmc_session_stage3_wait_d2h.argtypes = [
            ctypes.c_void_p, _c_float_p, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_stage3_wait_d2h.restype = ctypes.c_int

        self.lib.ngmc_session_release_gpu.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_session_release_gpu.restype = None

        self.lib.ngmc_session_coverage_mask.argtypes = [
            ctypes.c_void_p, _c_float_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, _c_float_p, _c_float_p,
        ]
        self.lib.ngmc_session_coverage_mask.restype = ctypes.c_int

        # Native C++ ingest & MRC writer API
        self.lib.ngmc_ingest_pool_create.argtypes = [ctypes.c_int]
        self.lib.ngmc_ingest_pool_create.restype = ctypes.c_void_p

        self.lib.ngmc_ingest_pool_destroy.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_ingest_pool_destroy.restype = None

        self.lib.ngmc_ingest_read_sync.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.POINTER(NgmcHostMovie),
        ]
        self.lib.ngmc_ingest_read_sync.restype = ctypes.c_int

        self.lib.ngmc_ingest_prefetch_start.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.lib.ngmc_ingest_prefetch_start.restype = ctypes.c_int

        self.lib.ngmc_ingest_prefetch_wait.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(NgmcHostMovie),
        ]
        self.lib.ngmc_ingest_prefetch_wait.restype = ctypes.c_int

        self.lib.ngmc_ingest_prefetch_cancel.argtypes = [ctypes.c_void_p]
        self.lib.ngmc_ingest_prefetch_cancel.restype = None

        self.lib.ngmc_ingest_pin_slot.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.ngmc_ingest_pin_slot.restype = ctypes.c_int

        self.lib.ngmc_write_mrc_2d.argtypes = [
            ctypes.c_char_p, _c_float_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_float, ctypes.c_int,
            ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        self.lib.ngmc_write_mrc_2d.restype = ctypes.c_int

    def create_ingest_pool(self, n_threads: int = 0) -> NativeIngestPool:
        return NativeIngestPool(self, n_threads=n_threads)

    def get_shared_ingest_pool(self, n_threads: int = 0) -> NativeIngestPool:
        if self._shared_ingest_pool is None:
            self._shared_ingest_pool = NativeIngestPool(self, n_threads=n_threads)
        return self._shared_ingest_pool

    def write_mrc_2d_fast(
        self,
        path: Path,
        image: np.ndarray,
        pixel_size: float = 1.0,
        stats: Optional[Tuple[float, float, float, float]] = None,
    ) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        img = np.ascontiguousarray(image, dtype=np.float32)
        if img.ndim != 2:
            raise ValueError(f"write_mrc_2d_fast expects 2D image, got shape {img.shape}")
        ny, nx = img.shape
        if stats is not None:
            has_stats = 1
            dmin, dmax, dmean, rms = (float(stats[0]), float(stats[1]), float(stats[2]), float(stats[3]))
        else:
            has_stats = 0
            dmin = dmax = dmean = rms = 0.0
        rc = self.lib.ngmc_write_mrc_2d(
            os.fsencode(str(path)),
            img.ctypes.data_as(_c_float_p),
            int(ny), int(nx), float(pixel_size),
            has_stats, dmin, dmax, dmean, rms,
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_write_mrc_2d({path}) failed rc={rc}")

    def stage0_pairwise(
        self,
        win_frames: np.ndarray,
        bp: np.ndarray,
        pair_i: np.ndarray,
        pair_j: np.ndarray,
        ds: float,
        eps_white: float,
        init_shifts: Optional[np.ndarray] = None,
        r_search: int = 0,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        wf = np.ascontiguousarray(win_frames, dtype=np.float32)
        bp_c = np.ascontiguousarray(bp, dtype=np.float32)
        pi = np.ascontiguousarray(pair_i, dtype=np.int32)
        pj = np.ascontiguousarray(pair_j, dtype=np.int32)
        n_frames, ny, nx = wf.shape
        n_pairs = len(pi)
        dx = np.empty(n_pairs, dtype=np.float64)
        dy = np.empty(n_pairs, dtype=np.float64)
        psr = np.empty(n_pairs, dtype=np.float64)

        sh_ptr = _c_double_p()
        sh_arr = None
        if init_shifts is not None:
            sh_arr = np.ascontiguousarray(init_shifts, dtype=np.float64)
            sh_ptr = sh_arr.ctypes.data_as(_c_double_p)

        rc = self.lib.ngmc_stage0_pairwise_cuda(
            wf.ctypes.data_as(_c_float_p),
            bp_c.ctypes.data_as(_c_float_p),
            sh_ptr,
            pi.ctypes.data_as(_c_int_p),
            pj.ctypes.data_as(_c_int_p),
            n_frames, ny, nx, n_pairs,
            float(ds), float(eps_white), int(r_search),
            dx.ctypes.data_as(_c_double_p),
            dy.ctypes.data_as(_c_double_p),
            psr.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage0_pairwise_cuda failed with rc={rc}")
        return dx, dy, psr

    def estimate_fixed_pattern(
        self,
        frames: np.ndarray,
        global_shifts: np.ndarray,
        wiener_thresh: float = 2.5,
    ) -> Tuple[np.ndarray, float]:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, ny, nx = fr.shape
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)
        shift_span = float(max(np.ptp(sh[:, 0]), np.ptp(sh[:, 1])))
        if shift_span < 0.25 or n_frames < 3:
            return np.zeros((ny, nx), dtype=np.float32), 0.0
        means = np.ascontiguousarray(
            fr.mean(axis=(1, 2), dtype=np.float64), dtype=np.float32
        )
        b_map = np.empty((ny, nx), dtype=np.float32)
        rc = self.lib.ngmc_fixed_pattern_cuda(
            fr.ctypes.data_as(_c_float_p),
            sh.ctypes.data_as(_c_double_p),
            means.ctypes.data_as(_c_float_p),
            n_frames, ny, nx,
            float(wiener_thresh),
            b_map.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_fixed_pattern_cuda failed with rc={rc}")
        frame_std = float(np.std(fr[0], dtype=np.float64)) + 1e-12
        rel_rms = float(np.sqrt(np.mean(b_map.astype(np.float64) ** 2))) / frame_std
        return b_map, rel_rms

    def extract_tile_spectra(
        self,
        frames: np.ndarray,
        geom: TileGeometry,
        k_max: float,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, H, W = fr.shape
        th, tw = geom.tile_h, geom.tile_w
        ky_full = np.fft.fftfreq(th)
        kx_full = np.fft.rfftfreq(tw)
        ky_idx = np.ascontiguousarray(np.nonzero(np.abs(ky_full) <= k_max)[0], dtype=np.int32)
        kx_idx = np.ascontiguousarray(np.nonzero(kx_full <= k_max)[0], dtype=np.int32)
        nky, nkx = len(ky_idx), len(kx_idx)
        n_tiles = len(geom.y0s)

        y0s = np.ascontiguousarray(geom.y0s, dtype=np.int32)
        x0s = np.ascontiguousarray(geom.x0s, dtype=np.int32)
        win = np.ascontiguousarray(geom.window, dtype=np.float32)
        out = np.empty((n_tiles, n_frames, nky, nkx), dtype=np.complex64)

        rc = self.lib.ngmc_extract_tile_spectra_cuda(
            fr.ctypes.data_as(_c_float_p),
            n_frames, H, W,
            y0s.ctypes.data_as(_c_int_p),
            x0s.ctypes.data_as(_c_int_p),
            n_tiles, th, tw,
            win.ctypes.data_as(_c_float_p),
            ky_idx.ctypes.data_as(_c_int_p), nky,
            kx_idx.ctypes.data_as(_c_int_p), nkx,
            out.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_extract_tile_spectra_cuda failed with rc={rc}")
        return out, kx_full[kx_idx], ky_full[ky_idx]

    def create_stage2_context(
        self,
        F_tiles: np.ndarray,
        kx: np.ndarray,
        ky: np.ndarray,
        dose_amp: np.ndarray,
        W_eff: np.ndarray,
    ) -> Tuple[int, int, int]:
        F_c = np.ascontiguousarray(F_tiles, dtype=np.complex64)
        n_tiles, n_frames, nky, nkx = F_c.shape
        kx2d = np.broadcast_to(kx[None, :], (nky, nkx))
        ky2d = np.broadcast_to(ky[:, None], (nky, nkx))
        kx_f = np.ascontiguousarray(kx2d.ravel(), dtype=np.float32)
        ky_f = np.ascontiguousarray(ky2d.ravel(), dtype=np.float32)
        a_f = np.ascontiguousarray(dose_amp.reshape(n_frames, -1), dtype=np.float32)
        w_f = np.ascontiguousarray(W_eff.ravel(), dtype=np.float32)

        ptr = self.lib.ngmc_stage2_create(
            F_c.ctypes.data_as(_c_float_p),
            kx_f.ctypes.data_as(_c_float_p),
            ky_f.ctypes.data_as(_c_float_p),
            a_f.ctypes.data_as(_c_float_p),
            w_f.ctypes.data_as(_c_float_p),
            n_tiles, n_frames, nky, nkx,
        )
        if not ptr:
            raise RuntimeError("ngmc_stage2_create returned NULL")
        return (ptr, n_tiles, n_frames)

    def eval_stage2(
        self,
        ctx: Tuple[int, int, int],
        u_wt: np.ndarray,
        rho_wt: np.ndarray,
    ) -> Tuple[float, np.ndarray, np.ndarray]:
        ptr, n_tiles, n_frames = ctx
        u_c = np.ascontiguousarray(u_wt, dtype=np.float64)
        r_c = np.ascontiguousarray(rho_wt, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad_u = np.empty((n_tiles, n_frames, 2), dtype=np.float64)
        scores = np.empty((n_tiles, n_frames), dtype=np.float64)
        rc = self.lib.ngmc_stage2_eval(
            ctypes.c_void_p(ptr),
            u_c.ctypes.data_as(_c_double_p),
            r_c.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
            grad_u.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage2_eval failed with rc={rc}")
        return float(obj.value), grad_u, scores

    def destroy_stage2_context(self, ctx: Tuple[int, int, int]) -> None:
        ptr, _, _ = ctx
        if ptr:
            self.lib.ngmc_stage2_destroy(ctypes.c_void_p(ptr))

    def reconstruct_single_pass(
        self,
        frames: np.ndarray,
        basis: DisplacementBasis,
        theta: np.ndarray,
        Sigma_theta: Optional[np.ndarray],
        pixel_size: float = 0.885,
        voltage: float = 300.0,
        dose_per_frame: float = 1.0,
        pre_exposure: float = 0.0,
        do_dose_weighting: bool = True,
        use_velocity_blur: bool = True,
        use_uncertainty_envelope: bool = True,
        gauge: Literal["centroid", "frame0"] = "centroid",
        fft_size: int = 256,
        pad: int = 32,
        blend: int = 0,
        compute_nodw: bool = True,
        compute_dw: bool = True,
    ) -> Stage3Result:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, ny, nx = fr.shape
        c0y_arr, c0x_arr, syn_win, fft_size, pad = _build_recon_tile_plan(
            ny, nx, fft_size=fft_size, pad=pad, blend=blend
        )
        hann_w = fft_size - 2 * pad
        stride = _recon_tile_stride(fft_size, pad, blend)
        n_tiles = len(c0y_arr)

        centers_x = c0x_arr.astype(np.float64) + 0.5 * hann_w
        centers_y = c0y_arr.astype(np.float64) + 0.5 * hann_w

        u_wn = basis.eval_field(theta, centers_x, centers_y, gauge=gauge).transpose(1, 0, 2)
        v_wn = basis.eval_velocities(theta, centers_x, centers_y).transpose(1, 0, 2)
        u_int = np.ascontiguousarray(np.rint(u_wn), dtype=np.int32)
        u_frac = np.ascontiguousarray(u_wn - u_int.astype(np.float64), dtype=np.float32)
        vel = np.ascontiguousarray(v_wn, dtype=np.float32)

        if use_uncertainty_envelope and Sigma_theta is not None:
            cov_nw = basis.point_displacement_covariance(
                Sigma_theta, centers_x, centers_y, gauge=gauge
            )
            cov3 = np.stack(
                [cov_nw[:, :, 0, 0], cov_nw[:, :, 0, 1], cov_nw[:, :, 1, 1]], axis=-1
            ).transpose(1, 0, 2)
            cov3 = np.ascontiguousarray(cov3, dtype=np.float32)
            use_unc_flag = 1
        else:
            cov3 = np.zeros((n_tiles, n_frames, 3), dtype=np.float32)
            use_unc_flag = 0

        ky = np.fft.fftfreq(fft_size)[:, None]
        kx = np.fft.rfftfreq(fft_size)[None, :]
        k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
        if do_dose_weighting and dose_per_frame > 0.0:
            doses_300 = equivalent_300kv_doses(
                n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
            )
            H_dose = np.ascontiguousarray(
                grant_grigorieff_amp(k_inv_ang, doses_300), dtype=np.float32
            )
        else:
            H_dose = np.ones((n_frames, fft_size, fft_size // 2 + 1), dtype=np.float32)

        out_nodw = np.empty((ny, nx), dtype=np.float32)
        out_dw = np.empty((ny, nx), dtype=np.float32)

        rc = self.lib.ngmc_stage3_reconstruct_cuda(
            fr.ctypes.data_as(_c_float_p),
            n_frames, ny, nx,
            np.ascontiguousarray(c0y_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            np.ascontiguousarray(c0x_arr, dtype=np.int32).ctypes.data_as(_c_int_p),
            n_tiles,
            np.ascontiguousarray(syn_win, dtype=np.float32).ctypes.data_as(_c_float_p),
            H_dose.ctypes.data_as(_c_float_p),
            u_int.ctypes.data_as(_c_int_p),
            u_frac.ctypes.data_as(_c_float_p),
            vel.ctypes.data_as(_c_float_p),
            cov3.ctypes.data_as(_c_float_p),
            fft_size, pad, 1 if use_velocity_blur else 0, use_unc_flag,
            out_nodw.ctypes.data_as(_c_float_p),
            out_dw.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_stage3_reconstruct_cuda failed with rc={rc}")

        cov_mask = compute_coverage_mask(basis, theta, gauge=gauge)
        return Stage3Result(
            micrograph_dw=out_dw if compute_dw else None,
            micrograph_nodw=out_nodw if compute_nodw else None,
            coverage_mask=cov_mask,
            tile_fft_size=fft_size,
            tile_stride=stride,
            n_tiles=n_tiles,
        )

    # ------------------------------------------------------------------
    # Resident MovieSession management (reusable across movies!)
    # ------------------------------------------------------------------
    def create_resident_session(
        self, use_pinned_output_ring: bool = False, async_stage3_d2h: bool = False
    ) -> "MovieSession":
        """Create a persistent GPU session reused across multiple movies."""
        return MovieSession(
            self,
            frames=None,
            pooled=False,
            use_pinned_output_ring=use_pinned_output_ring,
            async_stage3_d2h=async_stage3_d2h,
        )

    def open_session(self, frames: np.ndarray) -> "MovieSession":
        """Lease the backend's resident session (or open a fresh one if busy) and load frames."""
        if not self._pooled_in_use:
            if self._pooled_session is None:
                self._pooled_session = MovieSession(self, frames=None, pooled=True)
            self._pooled_in_use = True
            try:
                self._pooled_session.load_frames_f32(frames)
            except Exception:
                self._pooled_in_use = False
                raise
            return self._pooled_session
        return MovieSession(self, frames=frames, pooled=False)

    def release_resources(self) -> None:
        if self._pooled_session is not None:
            self._pooled_session.destroy()
            self._pooled_session = None
            self._pooled_in_use = False
        if self._shared_ingest_pool is not None:
            self._shared_ingest_pool.close()
            self._shared_ingest_pool = None


class MovieSession:
    """Persistent GPU-resident movie session avoiding per-movie allocs, plan rebuilds, and PCIe round-trips."""

    def __init__(
        self,
        backend: CudaBackend,
        frames: Optional[np.ndarray] = None,
        pooled: bool = False,
        use_pinned_output_ring: bool = False,
        async_stage3_d2h: bool = False,
    ) -> None:
        self.backend = backend
        self._pooled = pooled
        self.use_pinned_output_ring = use_pinned_output_ring
        self.async_stage3_d2h = bool(async_stage3_d2h and use_pinned_output_ring)
        self.ptr = backend.lib.ngmc_session_create_empty()
        if not self.ptr:
            raise RuntimeError("ngmc_session_create_empty failed")
        self.n_frames = 0
        self.ny = 0
        self.nx = 0
        self.n_tiles = 0
        self._hdose_key: Optional[tuple] = None
        self._s3_plan_key: Optional[tuple] = None
        self._s3_plan_cache: Optional[tuple] = None
        self._s3_plan_basis = None  # keeps id(basis) in _s3_plan_key unique
        self._last_stage3_stats: Dict[str, Tuple[float, float, float, float]] = {}
        if frames is not None:
            self.load_frames_f32(frames)

    def release_gpu(self) -> None:
        if self.ptr:
            self.backend.lib.ngmc_session_release_gpu(ctypes.c_void_p(self.ptr))

    def wait_stage3_d2h(self) -> Dict[str, Tuple[float, float, float, float]]:
        stats_nodw = np.empty(4, dtype=np.float32)
        stats_dw = np.empty(4, dtype=np.float32)
        stats_cov = np.empty(4, dtype=np.float32)
        rc = self.backend.lib.ngmc_session_stage3_wait_d2h(
            ctypes.c_void_p(self.ptr),
            stats_nodw.ctypes.data_as(_c_float_p),
            stats_dw.ctypes.data_as(_c_float_p),
            stats_cov.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage3_wait_d2h failed: rc={rc}")
        st = {
            "nodw": (float(stats_nodw[0]), float(stats_nodw[1]), float(stats_nodw[2]), float(stats_nodw[3])),
            "dw": (float(stats_dw[0]), float(stats_dw[1]), float(stats_dw[2]), float(stats_dw[3])),
            "cov": (float(stats_cov[0]), float(stats_cov[1]), float(stats_cov[2]), float(stats_cov[3])),
        }
        self._last_stage3_stats = st
        return st

    def destroy(self) -> None:
        if self.ptr:
            self.backend.lib.ngmc_session_destroy(ctypes.c_void_p(self.ptr))
            self.ptr = 0

    def close(self) -> None:
        if self._pooled:
            self.backend._pooled_in_use = False
        else:
            self.destroy()

    def __enter__(self) -> "MovieSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def set_gain(self, gain: Optional[np.ndarray]) -> None:
        if gain is None:
            rc = self.backend.lib.ngmc_session_set_gain(
                ctypes.c_void_p(self.ptr), _c_float_p(), 0, 0
            )
        else:
            g = np.ascontiguousarray(gain, dtype=np.float32)
            if g.ndim != 2:
                raise ValueError(f"Expected 2D gain, got shape {g.shape}")
            rc = self.backend.lib.ngmc_session_set_gain(
                ctypes.c_void_p(self.ptr),
                g.ctypes.data_as(_c_float_p),
                int(g.shape[0]),
                int(g.shape[1]),
            )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_set_gain failed rc={rc}")

    def load_frames_f32(
        self,
        frames: np.ndarray,
        apply_gain: bool = False,
        clean_hot: bool = False,
        sigma_thresh: float = 6.0,
        max_fraction: float = 0.01,
    ) -> int:
        fr = np.ascontiguousarray(frames, dtype=np.float32)
        n_frames, ny, nx = fr.shape
        n_hot = ctypes.c_int(0)
        rc = self.backend.lib.ngmc_session_load_raw(
            ctypes.c_void_p(self.ptr),
            ctypes.c_void_p(fr.ctypes.data),
            NGMC_DTYPE_FLOAT32,
            int(n_frames), int(ny), int(nx),
            1 if apply_gain else 0,
            1 if clean_hot else 0,
            float(sigma_thresh),
            float(max_fraction),
            ctypes.byref(n_hot),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_load_raw(f32) failed rc={rc}")
        self.n_frames, self.ny, self.nx = int(n_frames), int(ny), int(nx)
        return int(n_hot.value)

    def load_host_movie(
        self,
        hm: NgmcHostMovie,
        apply_gain: bool = False,
        clean_hot: bool = False,
        sigma_thresh: float = 6.0,
        max_fraction: float = 0.01,
    ) -> int:
        n_hot = ctypes.c_int(0)
        if int(hm.direct_fd) >= 0:
            rc = self.backend.lib.ngmc_session_load_fd(
                ctypes.c_void_p(self.ptr),
                int(hm.direct_fd),
                int(hm.direct_off),
                int(hm.dtype),
                int(hm.n_frames), int(hm.ny), int(hm.nx),
                1 if apply_gain else 0,
                1 if clean_hot else 0,
                float(sigma_thresh),
                float(max_fraction),
                ctypes.byref(n_hot),
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_load_fd failed rc={rc}")
        else:
            rc = self.backend.lib.ngmc_session_load_raw(
                ctypes.c_void_p(self.ptr),
                ctypes.c_void_p(hm.data),
                int(hm.dtype),
                int(hm.n_frames), int(hm.ny), int(hm.nx),
                1 if apply_gain else 0,
                1 if clean_hot else 0,
                float(sigma_thresh),
                float(max_fraction),
                ctypes.byref(n_hot),
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_load_raw failed rc={rc}")
        self.n_frames, self.ny, self.nx = int(hm.n_frames), int(hm.ny), int(hm.nx)
        return int(n_hot.value)

    def begin_async_load_host_movie(
        self,
        hm: NgmcHostMovie,
        apply_gain: bool = False,
    ) -> None:
        self._pending_async_shape = (int(hm.n_frames), int(hm.ny), int(hm.nx))
        if int(hm.direct_fd) >= 0:
            rc = self.backend.lib.ngmc_session_begin_async_load_fd(
                ctypes.c_void_p(self.ptr),
                int(hm.direct_fd),
                int(hm.direct_off),
                int(hm.dtype),
                int(hm.n_frames), int(hm.ny), int(hm.nx),
                1 if apply_gain else 0,
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_begin_async_load_fd failed rc={rc}")
        else:
            rc = self.backend.lib.ngmc_session_begin_async_load(
                ctypes.c_void_p(self.ptr),
                ctypes.c_void_p(hm.data),
                int(hm.dtype),
                int(hm.n_frames), int(hm.ny), int(hm.nx),
                1 if apply_gain else 0,
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_begin_async_load failed rc={rc}")

    def finish_async_load_host_movie(
        self,
        clean_hot: bool = False,
        sigma_thresh: float = 6.0,
        max_fraction: float = 0.01,
    ) -> int:
        n_hot = ctypes.c_int(0)
        rc = self.backend.lib.ngmc_session_finish_async_load(
            ctypes.c_void_p(self.ptr),
            1 if clean_hot else 0,
            float(sigma_thresh),
            float(max_fraction),
            ctypes.byref(n_hot),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_finish_async_load failed rc={rc}")
        self.n_frames, self.ny, self.nx = self._pending_async_shape
        return int(n_hot.value)

    def get_frames_f32(self) -> np.ndarray:
        out = np.empty((self.n_frames, self.ny, self.nx), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_get_frames_f32(
            ctypes.c_void_p(self.ptr), out.ctypes.data_as(_c_float_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_get_frames_f32 failed rc={rc}")
        return out

    def get_defect_stats(self) -> dict[str, int]:
        arr = np.zeros(6, dtype=np.int32)
        rc = self.backend.lib.ngmc_session_get_defect_stats(
            ctypes.c_void_p(self.ptr), arr.ctypes.data_as(_c_int_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_get_defect_stats failed rc={rc}")
        return {
            "n_gain_zero": int(arr[0]),
            "n_all_zero": int(arr[1]),
            "n_hot_cold": int(arr[2]),
            "overflow_all_zero": int(arr[3]),
            "overflow_hot_cold": int(arr[4]),
            "n_total": int(arr[5]),
        }

    def get_defect_coords(self) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        st = self.get_defect_stats()
        n = st["n_total"]
        if n <= 0:
            return None
        buf = np.empty((n, 2), dtype=np.int32)
        rc = self.backend.lib.ngmc_session_get_defect_coords(
            ctypes.c_void_p(self.ptr), buf.ctypes.data_as(_c_int_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_get_defect_coords failed rc={rc}")
        return buf[:, 0], buf[:, 1]

    def get_defect_mask(self) -> Optional[np.ndarray]:
        st = self.get_defect_stats()
        if st["n_total"] <= 0:
            return None
        mask = np.empty((self.ny, self.nx), dtype=np.uint8)
        rc = self.backend.lib.ngmc_session_get_defect_mask(
            ctypes.c_void_p(self.ptr),
            mask.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_get_defect_mask failed rc={rc}")
        return mask.astype(bool, copy=False)

    def stage0_pairwise(self, *args, **kwargs):
        return self.backend.stage0_pairwise(*args, **kwargs)

    def stage0_pairwise_resident(
        self,
        ds: int,
        pixel_size: float,
        pair_i: np.ndarray,
        pair_j: np.ndarray,
        init_shifts: Optional[np.ndarray] = None,
        r_search: int = 0,
        smooth_pad: bool = False,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, int, int]:
        pi = np.ascontiguousarray(pair_i, dtype=np.int32)
        pj = np.ascontiguousarray(pair_j, dtype=np.int32)
        n_pairs = len(pi)
        dx = np.empty(n_pairs, dtype=np.float64)
        dy = np.empty(n_pairs, dtype=np.float64)
        psr = np.empty(n_pairs, dtype=np.float64)
        ny_d = ctypes.c_int(0)
        nx_d = ctypes.c_int(0)
        ny_fft = ctypes.c_int(0)
        nx_fft = ctypes.c_int(0)

        sh_ptr = _c_double_p()
        sh_arr = None
        if init_shifts is not None:
            sh_arr = np.ascontiguousarray(init_shifts, dtype=np.float64)
            sh_ptr = sh_arr.ctypes.data_as(_c_double_p)

        rc = self.backend.lib.ngmc_session_stage0_pairwise_ex(
            ctypes.c_void_p(self.ptr),
            int(ds), float(pixel_size),
            pi.ctypes.data_as(_c_int_p),
            pj.ctypes.data_as(_c_int_p),
            n_pairs,
            sh_ptr, int(r_search),
            1 if smooth_pad else 0,
            dx.ctypes.data_as(_c_double_p),
            dy.ctypes.data_as(_c_double_p),
            psr.ctypes.data_as(_c_double_p),
            ctypes.byref(ny_d),
            ctypes.byref(nx_d),
            ctypes.byref(ny_fft),
            ctypes.byref(nx_fft),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage0_pairwise_ex failed rc={rc}")
        self._s0_fft_shape = (int(ny_fft.value), int(nx_fft.value))
        return dx, dy, psr, int(ny_d.value), int(nx_d.value)

    def stage0_pairwise_pooled(
        self,
        group_size: int,
        pixel_size: float,
        pairs: Sequence[Tuple[int, int]],
        r_search: int = 0,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_pairs = len(pairs)
        pi = np.ascontiguousarray([p[0] for p in pairs], dtype=np.int32)
        pj = np.ascontiguousarray([p[1] for p in pairs], dtype=np.int32)
        dx = np.empty(n_pairs, dtype=np.float64)
        dy = np.empty(n_pairs, dtype=np.float64)
        psr = np.empty(n_pairs, dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage0_pairwise_pooled(
            ctypes.c_void_p(self.ptr),
            int(group_size), float(pixel_size),
            pi.ctypes.data_as(_c_int_p),
            pj.ctypes.data_as(_c_int_p),
            n_pairs, int(r_search),
            dx.ctypes.data_as(_c_double_p),
            dy.ctypes.data_as(_c_double_p),
            psr.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage0_pairwise_pooled failed rc={rc}")
        return dx, dy, psr

    def stage0_fine_prepare(
        self,
        do_extra_ds2: bool,
        ky_idx: np.ndarray,
        kx_idx: np.ndarray,
        kx_flat: np.ndarray,
        ky_flat: np.ndarray,
        u_init: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray]:
        kyi = np.ascontiguousarray(ky_idx, dtype=np.int32)
        kxi = np.ascontiguousarray(kx_idx, dtype=np.int32)
        kxf = np.ascontiguousarray(kx_flat, dtype=np.float32)
        kyf = np.ascontiguousarray(ky_flat, dtype=np.float32)
        u0 = np.ascontiguousarray(u_init, dtype=np.float64)
        n_k = len(kyi) * len(kxi)
        S_cross = np.empty(n_k, dtype=np.float64)
        N_pow = np.empty(n_k, dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage0_fine_prepare(
            ctypes.c_void_p(self.ptr),
            1 if do_extra_ds2 else 0,
            kyi.ctypes.data_as(_c_int_p), len(kyi),
            kxi.ctypes.data_as(_c_int_p), len(kxi),
            kxf.ctypes.data_as(_c_float_p),
            kyf.ctypes.data_as(_c_float_p),
            u0.ctypes.data_as(_c_double_p),
            S_cross.ctypes.data_as(_c_double_p),
            N_pow.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage0_fine_prepare failed rc={rc}")
        return S_cross, N_pow

    def stage0_fine_set_weights(
        self,
        W_eff: np.ndarray,
        W_kx: np.ndarray,
        W_ky: np.ndarray,
    ) -> None:
        we = np.ascontiguousarray(W_eff.ravel(), dtype=np.float64)
        wkx = np.ascontiguousarray(W_kx.ravel(), dtype=np.float32)
        wky = np.ascontiguousarray(W_ky.ravel(), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_stage0_fine_set_weights(
            ctypes.c_void_p(self.ptr),
            we.ctypes.data_as(_c_double_p),
            wkx.ctypes.data_as(_c_float_p),
            wky.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage0_fine_set_weights failed rc={rc}")

    def stage0_fine_eval(self, u: np.ndarray) -> Tuple[float, np.ndarray]:
        uc = np.ascontiguousarray(u, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad = np.empty((self.n_frames, 2), dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage0_fine_eval(
            ctypes.c_void_p(self.ptr),
            uc.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
            grad.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage0_fine_eval failed rc={rc}")
        return float(obj.value), grad

    def downsample_frames(self, frames: Optional[np.ndarray], ds: int) -> np.ndarray:
        ny_d = (self.ny // ds) & ~1
        nx_d = (self.nx // ds) & ~1
        if ny_d < 2:
            ny_d = self.ny // ds
        if nx_d < 2:
            nx_d = self.nx // ds
        out = np.empty((self.n_frames, ny_d, nx_d), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_downsample(
            ctypes.c_void_p(self.ptr), int(ds), out.ctypes.data_as(_c_float_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_downsample failed: rc={rc}")
        return out

    def stage1_prepare_ds2(self) -> Tuple[int, int]:
        h2 = ctypes.c_int(0)
        w2 = ctypes.c_int(0)
        rc = self.backend.lib.ngmc_session_stage1_prepare_ds2(
            ctypes.c_void_p(self.ptr), ctypes.byref(h2), ctypes.byref(w2)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage1_prepare_ds2 failed: rc={rc}")
        return int(h2.value), int(w2.value)

    def estimate_fixed_pattern(
        self,
        frames: Optional[np.ndarray],
        global_shifts: np.ndarray,
        wiener_thresh: float = 2.5,
        return_host: bool = False,
        use_ds2: bool = False,
        smooth_pad: bool = False,
    ) -> Tuple[np.ndarray, float]:
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)
        shift_span = float(max(np.ptp(sh[:, 0]), np.ptp(sh[:, 1])))
        out_ny = (self.ny // 2) if use_ds2 else self.ny
        out_nx = (self.nx // 2) if use_ds2 else self.nx
        if shift_span < 0.25 or self.n_frames < 3:
            return (np.zeros((out_ny, out_nx), dtype=np.float32) if return_host else _RESIDENT_BMAP), 0.0
        rel_rms = ctypes.c_double(0.0)
        b_map = np.empty((out_ny, out_nx), dtype=np.float32) if return_host else None
        b_ptr = b_map.ctypes.data_as(_c_float_p) if b_map is not None else _c_float_p()
        rc = self.backend.lib.ngmc_session_fixed_pattern_ex(
            ctypes.c_void_p(self.ptr),
            sh.ctypes.data_as(_c_double_p),
            float(wiener_thresh),
            1 if use_ds2 else 0,
            1 if smooth_pad else 0,
            b_ptr,
            ctypes.byref(rel_rms),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_fixed_pattern_ex failed: rc={rc}")
        return (b_map if b_map is not None else _RESIDENT_BMAP), float(rel_rms.value)

    def stage1_tiles_and_power(
        self,
        geom: TileGeometry,
        k_max: float,
        dose_amp_fn,
        global_shifts: np.ndarray,
        b_map: Optional[np.ndarray] = None,
        use_ds2: bool = False,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        decim = 2 if use_ds2 else 1
        th, tw = geom.tile_h, geom.tile_w
        ky_full = np.fft.fftfreq(th) / float(decim)
        kx_full = np.fft.rfftfreq(tw) / float(decim)
        ky_idx = np.ascontiguousarray(np.nonzero(np.abs(ky_full) <= k_max)[0], dtype=np.int32)
        kx_idx = np.ascontiguousarray(np.nonzero(kx_full <= k_max)[0], dtype=np.int32)
        kx = kx_full[kx_idx]
        ky = ky_full[ky_idx]
        nky, nkx = len(ky), len(kx)
        n_tiles = len(geom.y0s)
        self.n_tiles = n_tiles

        dose_amp = np.ascontiguousarray(dose_amp_fn(kx, ky), dtype=np.float32)
        kx2d = np.ascontiguousarray(np.broadcast_to(kx[None, :], (nky, nkx)).ravel(), dtype=np.float32)
        ky2d = np.ascontiguousarray(np.broadcast_to(ky[:, None], (nky, nkx)).ravel(), dtype=np.float32)
        sh = np.ascontiguousarray(global_shifts, dtype=np.float64)

        use_resident = 0
        b_ptr = _c_float_p()
        b_arr = None
        if b_map is _RESIDENT_BMAP:
            use_resident = 1
        elif b_map is not None:
            b_arr = np.ascontiguousarray(b_map, dtype=np.float32)
            b_ptr = b_arr.ctypes.data_as(_c_float_p)

        S_raw = np.empty((nky, nkx), dtype=np.float64)
        P_raw = np.empty((nky, nkx), dtype=np.float64)

        rc = self.backend.lib.ngmc_session_stage1_tiles_and_power_v2(
            ctypes.c_void_p(self.ptr),
            1 if use_ds2 else 0,
            use_resident,
            b_ptr,
            np.ascontiguousarray(geom.y0s, dtype=np.int32).ctypes.data_as(_c_int_p),
            np.ascontiguousarray(geom.x0s, dtype=np.int32).ctypes.data_as(_c_int_p),
            n_tiles, th, tw,
            np.ascontiguousarray(geom.window, dtype=np.float32).ctypes.data_as(_c_float_p),
            ky_idx.ctypes.data_as(_c_int_p), nky,
            kx_idx.ctypes.data_as(_c_int_p), nkx,
            kx2d.ctypes.data_as(_c_float_p),
            ky2d.ctypes.data_as(_c_float_p),
            dose_amp.reshape(self.n_frames, -1).ctypes.data_as(_c_float_p),
            sh.ctypes.data_as(_c_double_p),
            S_raw.ctypes.data_as(_c_double_p),
            P_raw.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage1_tiles_and_power_v2 failed: rc={rc}")
        return kx, ky, dose_amp, S_raw, P_raw

    def create_stage2_context(self, F_tiles, kx, ky, dose_amp, W_eff):
        w_f = np.ascontiguousarray(W_eff.ravel(), dtype=np.float32)
        rc = self.backend.lib.ngmc_session_set_weights(
            ctypes.c_void_p(self.ptr), w_f.ctypes.data_as(_c_float_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_set_weights failed: rc={rc}")
        return ("session", self.n_tiles, self.n_frames)

    def eval_stage2(self, ctx, u_wt: np.ndarray, rho_wt: np.ndarray):
        _, n_tiles, n_frames = ctx
        u_c = np.ascontiguousarray(u_wt, dtype=np.float64)
        r_c = np.ascontiguousarray(rho_wt, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad_u = np.empty((n_tiles, n_frames, 2), dtype=np.float64)
        scores = np.empty((n_tiles, n_frames), dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage2_eval(
            ctypes.c_void_p(self.ptr),
            u_c.ctypes.data_as(_c_double_p),
            r_c.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
            grad_u.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_eval failed: rc={rc}")
        return float(obj.value), grad_u, scores

    def destroy_stage2_context(self, ctx) -> None:
        pass  # Resident inside MovieSession

    def stage2_set_basis(
        self,
        Q_global: np.ndarray,
        Psi: np.ndarray,
        Phi_s: np.ndarray,
    ) -> None:
        Q_c = np.ascontiguousarray(Q_global, dtype=np.float64)
        Psi_c = np.ascontiguousarray(Psi, dtype=np.float64)
        Phi_c = np.ascontiguousarray(Phi_s, dtype=np.float64)
        ng = int(Q_c.shape[1])
        Ms = int(Phi_c.shape[1]) if Phi_c.ndim == 2 else 0
        Rt = int(Psi_c.shape[1]) if Psi_c.ndim == 2 else 0
        rc = self.backend.lib.ngmc_session_stage2_set_basis(
            ctypes.c_void_p(self.ptr),
            Q_c.ctypes.data_as(_c_double_p),
            Psi_c.ctypes.data_as(_c_double_p) if Psi_c.size > 0 else _c_double_p(),
            Phi_c.ctypes.data_as(_c_double_p) if Phi_c.size > 0 else _c_double_p(),
            ng, Ms, Rt,
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_set_basis failed: rc={rc}")
        self._s2_n_params = 2 * (ng + Ms * Rt)
        self._s2_grad_buf = np.empty(self._s2_n_params, dtype=np.float64)

    def stage2_set_rho(self, rho_wt: np.ndarray) -> None:
        r_c = np.ascontiguousarray(rho_wt, dtype=np.float64)
        rc = self.backend.lib.ngmc_session_stage2_set_rho(
            ctypes.c_void_p(self.ptr), r_c.ctypes.data_as(_c_double_p)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_set_rho failed: rc={rc}")

    def stage2_eval_theta(
        self,
        theta: np.ndarray,
        need_scores: bool = False,
    ) -> Tuple[float, np.ndarray, Optional[np.ndarray]]:
        th_c = np.ascontiguousarray(theta, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        grad_theta = np.empty(self._s2_n_params, dtype=np.float64)
        scores = np.empty((self.n_tiles, self.n_frames), dtype=np.float64) if need_scores else None
        rc = self.backend.lib.ngmc_session_stage2_eval_theta(
            ctypes.c_void_p(self.ptr),
            th_c.ctypes.data_as(_c_double_p),
            1 if need_scores else 0,
            ctypes.byref(obj),
            grad_theta.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p) if scores is not None else _c_double_p(),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_eval_theta failed: rc={rc}")
        return float(obj.value), grad_theta, scores

    def stage2_eval_obj_theta(self, theta: np.ndarray) -> float:
        th_c = np.ascontiguousarray(theta, dtype=np.float64)
        obj = ctypes.c_double(0.0)
        rc = self.backend.lib.ngmc_session_stage2_eval_obj_theta(
            ctypes.c_void_p(self.ptr),
            th_c.ctypes.data_as(_c_double_p),
            ctypes.byref(obj),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_eval_obj_theta failed: rc={rc}")
        return float(obj.value)

    def stage2_finish_grad_theta(
        self, need_scores: bool = False
    ) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        grad_theta = np.empty(self._s2_n_params, dtype=np.float64)
        scores = np.empty((self.n_tiles, self.n_frames), dtype=np.float64) if need_scores else None
        rc = self.backend.lib.ngmc_session_stage2_finish_grad_theta(
            ctypes.c_void_p(self.ptr),
            1 if need_scores else 0,
            grad_theta.ctypes.data_as(_c_double_p),
            scores.ctypes.data_as(_c_double_p) if scores is not None else _c_double_p(),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage2_finish_grad_theta failed: rc={rc}")
        return grad_theta, scores

    def compute_coverage_mask_gpu(
        self,
        basis: DisplacementBasis,
        theta: np.ndarray,
        gauge: Literal["centroid", "frame0"] = "centroid",
    ) -> Tuple[np.ndarray, Tuple[float, float, float, float]]:
        ny, nx = basis.ny, basis.nx
        gx = min(65, nx)
        gy = min(65, ny)
        xs = np.linspace(0.0, nx - 1.0, gx)
        ys = np.linspace(0.0, ny - 1.0, gy)
        xx, yy = np.meshgrid(xs, ys, indexing="xy")
        u_grid = basis.eval_field(theta, xx.ravel(), yy.ravel(), gauge=gauge).reshape(
            basis.n_frames, gy, gx, 2
        )
        max_ux = int(np.ceil(float(np.max(np.abs(u_grid[..., 0]))))) + 2
        max_uy = int(np.ceil(float(np.max(np.abs(u_grid[..., 1]))))) + 2
        ug32 = np.ascontiguousarray(u_grid, dtype=np.float32)
        cov = np.empty((ny, nx), dtype=np.float32)
        stats4 = np.empty(4, dtype=np.float32)
        rc = self.backend.lib.ngmc_session_coverage_mask(
            ctypes.c_void_p(self.ptr),
            ug32.ctypes.data_as(_c_float_p),
            int(gy), int(gx),
            min(ny, max(0, max_uy)), min(nx, max(0, max_ux)),
            cov.ctypes.data_as(_c_float_p),
            stats4.ctypes.data_as(_c_float_p),
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_coverage_mask failed: rc={rc}")
        return cov, (float(stats4[0]), float(stats4[1]), float(stats4[2]), float(stats4[3]))

    def reconstruct_single_pass(
        self,
        frames: Optional[np.ndarray],
        basis: DisplacementBasis,
        theta: np.ndarray,
        Sigma_theta: Optional[np.ndarray],
        pixel_size: float = 0.885,
        voltage: float = 300.0,
        dose_per_frame: float = 1.0,
        pre_exposure: float = 0.0,
        do_dose_weighting: bool = True,
        use_velocity_blur: bool = True,
        use_uncertainty_envelope: bool = True,
        gauge: Literal["centroid", "frame0"] = "centroid",
        fft_size: int = 256,
        pad: int = 32,
        blend: int = 0,
        compute_nodw: bool = True,
        compute_dw: bool = True,
    ) -> Stage3Result:
        plan_key = (id(basis), self.ny, self.nx, int(fft_size), int(pad), int(blend))
        if plan_key != self._s3_plan_key or self._s3_plan_basis is not basis:
            c0y_arr, c0x_arr, syn_win, fft_size_eff, pad_eff = _build_recon_tile_plan(
                self.ny, self.nx, fft_size=fft_size, pad=pad, blend=blend
            )
            c0y_i32 = np.ascontiguousarray(c0y_arr, dtype=np.int32)
            c0x_i32 = np.ascontiguousarray(c0x_arr, dtype=np.int32)
            syn_f32 = np.ascontiguousarray(syn_win, dtype=np.float32)
            hann_w = fft_size_eff - 2 * pad_eff
            centers_x = c0x_arr.astype(np.float64) + 0.5 * hann_w
            centers_y = c0y_arr.astype(np.float64) + 0.5 * hann_w
            Phi_centers = basis.eval_spatial(centers_x, centers_y)
            gx = min(65, self.nx)
            gy = min(65, self.ny)
            xs = np.linspace(0.0, self.nx - 1.0, gx)
            ys = np.linspace(0.0, self.ny - 1.0, gy)
            xx, yy = np.meshgrid(xs, ys, indexing="xy")
            Phi_cov65 = basis.eval_spatial(xx.ravel(), yy.ravel())
            self._s3_plan_key = plan_key
            self._s3_plan_basis = basis
            self._s3_plan_cache = (
                c0y_i32, c0x_i32, syn_f32, fft_size_eff, pad_eff,
                centers_x, centers_y, Phi_centers, Phi_cov65, gy, gx,
            )
        (
            c0y_i32, c0x_i32, syn_f32, fft_size, pad,
            centers_x, centers_y, Phi_centers, Phi_cov65, gy, gx,
        ) = self._s3_plan_cache
        stride = _recon_tile_stride(fft_size, pad, blend)
        n_tiles = len(c0y_i32)

        u_wn = basis.eval_field_with_phi(theta, Phi_centers, gauge=gauge).transpose(1, 0, 2)
        u_int = np.ascontiguousarray(np.rint(u_wn), dtype=np.int32)
        u_frac = np.ascontiguousarray(u_wn - u_int.astype(np.float64), dtype=np.float32)
        if use_velocity_blur:
            v_wn = basis.eval_velocities(theta, centers_x, centers_y).transpose(1, 0, 2)
            vel = np.ascontiguousarray(v_wn, dtype=np.float32)
            vel_ptr = vel.ctypes.data_as(_c_float_p)
        else:
            vel = None
            vel_ptr = _c_float_p()

        if use_uncertainty_envelope and Sigma_theta is not None:
            cov_nw = basis.point_displacement_covariance(
                Sigma_theta, centers_x, centers_y, gauge=gauge
            )
            cov3 = np.stack(
                [cov_nw[:, :, 0, 0], cov_nw[:, :, 0, 1], cov_nw[:, :, 1, 1]], axis=-1
            ).transpose(1, 0, 2)
            cov3 = np.ascontiguousarray(cov3, dtype=np.float32)
            cov3_ptr = cov3.ctypes.data_as(_c_float_p)
            use_unc_flag = 1
        else:
            cov3 = None
            cov3_ptr = _c_float_p()
            use_unc_flag = 0

        # Cache H_dose on GPU across movies with identical dose/optics/fft_size!
        hdose_key = (
            self.n_frames, int(fft_size), bool(do_dose_weighting),
            round(float(pixel_size), 9), round(float(voltage), 6),
            round(float(dose_per_frame), 9), round(float(pre_exposure), 9),
        )
        if hdose_key != self._hdose_key:
            ky = np.fft.fftfreq(fft_size)[:, None]
            kx = np.fft.rfftfreq(fft_size)[None, :]
            k_inv_ang = np.hypot(kx, ky) / max(1e-6, float(pixel_size))
            if do_dose_weighting and dose_per_frame > 0.0:
                doses_300 = equivalent_300kv_doses(
                    self.n_frames, dose_per_frame, voltage, pre_exposure=pre_exposure, midpoint=False
                )
                H_dose = np.ascontiguousarray(
                    grant_grigorieff_amp(k_inv_ang, doses_300), dtype=np.float32
                )
            else:
                H_dose = np.ones((self.n_frames, fft_size, fft_size // 2 + 1), dtype=np.float32)
            rc = self.backend.lib.ngmc_session_set_stage3_hdose(
                ctypes.c_void_p(self.ptr),
                H_dose.ctypes.data_as(_c_float_p),
                int(self.n_frames),
                int(fft_size),
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_set_stage3_hdose failed: rc={rc}")
            self._hdose_key = hdose_key

        output_mask = (1 if compute_nodw else 0) | (2 if compute_dw else 0)
        if output_mask == 0:
            output_mask = 3
            compute_nodw = True
            compute_dw = True
        rc = self.backend.lib.ngmc_session_stage3_set_output_mask(
            ctypes.c_void_p(self.ptr), int(output_mask)
        )
        if rc != 0:
            raise RuntimeError(f"ngmc_session_stage3_set_output_mask failed: rc={rc}")

        stats_nodw = np.zeros(4, dtype=np.float32)
        stats_dw = np.zeros(4, dtype=np.float32)

        if self.use_pinned_output_ring:
            u_grid = basis.eval_field_with_phi(theta, Phi_cov65, gauge=gauge).reshape(
                basis.n_frames, gy, gx, 2
            )
            max_ux = int(np.ceil(float(np.max(np.abs(u_grid[..., 0]))))) + 2
            max_uy = int(np.ceil(float(np.max(np.abs(u_grid[..., 1]))))) + 2
            ug32 = np.ascontiguousarray(u_grid, dtype=np.float32)
            p_nodw = _c_float_p()
            p_dw = _c_float_p()
            p_cov = _c_float_p()
            stats_cov_arr = np.zeros(4, dtype=np.float32)

            rc = self.backend.lib.ngmc_session_stage3_reconstruct_pinned_ex(
                ctypes.c_void_p(self.ptr),
                c0y_i32.ctypes.data_as(_c_int_p),
                c0x_i32.ctypes.data_as(_c_int_p),
                n_tiles,
                syn_f32.ctypes.data_as(_c_float_p),
                _c_float_p(),
                u_int.ctypes.data_as(_c_int_p),
                u_frac.ctypes.data_as(_c_float_p),
                vel_ptr,
                cov3_ptr,
                fft_size, pad, 1 if use_velocity_blur else 0, use_unc_flag,
                ug32.ctypes.data_as(_c_float_p), int(gy), int(gx),
                min(self.ny, max(0, max_uy)), min(self.nx, max(0, max_ux)),
                1 if self.async_stage3_d2h else 0,
                ctypes.byref(p_nodw), ctypes.byref(p_dw), ctypes.byref(p_cov),
                stats_nodw.ctypes.data_as(_c_float_p),
                stats_dw.ctypes.data_as(_c_float_p),
                stats_cov_arr.ctypes.data_as(_c_float_p),
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_stage3_reconstruct_pinned_ex failed: rc={rc}")

            n_pix = self.ny * self.nx
            out_nodw = (
                np.ctypeslib.as_array(p_nodw, shape=(n_pix,)).reshape((self.ny, self.nx))
                if compute_nodw else None
            )
            out_dw = (
                np.ctypeslib.as_array(p_dw, shape=(n_pix,)).reshape((self.ny, self.nx))
                if compute_dw else None
            )
            cov_mask = np.ctypeslib.as_array(p_cov, shape=(n_pix,)).reshape((self.ny, self.nx))
            stats_cov = (float(stats_cov_arr[0]), float(stats_cov_arr[1]), float(stats_cov_arr[2]), float(stats_cov_arr[3]))
        else:
            out_nodw = np.empty((self.ny, self.nx), dtype=np.float32) if compute_nodw else None
            out_dw = np.empty((self.ny, self.nx), dtype=np.float32) if compute_dw else None
            rc = self.backend.lib.ngmc_session_stage3_reconstruct_ex(
                ctypes.c_void_p(self.ptr),
                c0y_i32.ctypes.data_as(_c_int_p),
                c0x_i32.ctypes.data_as(_c_int_p),
                n_tiles,
                syn_f32.ctypes.data_as(_c_float_p),
                _c_float_p(),  # reuse cached d_s3_H_dose
                u_int.ctypes.data_as(_c_int_p),
                u_frac.ctypes.data_as(_c_float_p),
                vel_ptr,
                cov3_ptr,
                fft_size, pad, 1 if use_velocity_blur else 0, use_unc_flag,
                out_nodw.ctypes.data_as(_c_float_p) if out_nodw is not None else _c_float_p(),
                out_dw.ctypes.data_as(_c_float_p) if out_dw is not None else _c_float_p(),
                stats_nodw.ctypes.data_as(_c_float_p) if compute_nodw else _c_float_p(),
                stats_dw.ctypes.data_as(_c_float_p) if compute_dw else _c_float_p(),
            )
            if rc != 0:
                raise RuntimeError(f"ngmc_session_stage3_reconstruct_ex failed: rc={rc}")
            cov_mask, stats_cov = self.compute_coverage_mask_gpu(basis, theta, gauge=gauge)
        self._last_stage3_stats = {
            "nodw": (float(stats_nodw[0]), float(stats_nodw[1]), float(stats_nodw[2]), float(stats_nodw[3])) if compute_nodw else None,
            "dw": (float(stats_dw[0]), float(stats_dw[1]), float(stats_dw[2]), float(stats_dw[3])) if compute_dw else None,
            "cov": stats_cov,
        }
        res = Stage3Result(
            micrograph_dw=out_dw,
            micrograph_nodw=out_nodw,
            coverage_mask=cov_mask,
            tile_fft_size=fft_size,
            tile_stride=stride,
            n_tiles=n_tiles,
        )
        return res


_CACHED_BACKENDS: dict[Tuple[str, int], CudaBackend] = {}


def _cleanup_cached_backends() -> None:
    for b in list(_CACHED_BACKENDS.values()):
        try:
            b.release_resources()
        except Exception:
            pass
    _CACHED_BACKENDS.clear()


atexit.register(_cleanup_cached_backends)


def get_cuda_backend(device_id: int = 0) -> Optional[CudaBackend]:
    """Load and cache the CUDA backend if libnextgen_mc_cuda.so exists."""
    env_lib = os.environ.get("NEXTGEN_MC_CUDA_LIB")
    candidates = []
    if env_lib:
        candidates.append(Path(env_lib))
    candidates.append(Path(__file__).resolve().parent / "libnextgen_mc_cuda.so")

    for p in candidates:
        if p.exists():
            key = (str(p.resolve()), int(device_id))
            if key not in _CACHED_BACKENDS:
                _CACHED_BACKENDS[key] = CudaBackend(p, device_id=device_id)
            return _CACHED_BACKENDS[key]
    return None
