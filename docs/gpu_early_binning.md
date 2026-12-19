# GPU-resident early binning

`--bin_factor` other than 1 turns on early binning, which was the one default that kept
`CudaMovieSession` out of the movie: the forward FFT and the Fourier crop ran on the CPU.
A CUDA run with `--bin_factor 2` now keeps the whole resident route (compact or nvCOMP
ingest, device gain and sum, device defect statistics, batched local alignment, device
dose weighting). `--no_early_binning` is unchanged.

## What the session does

`CudaMovieSession(nx, ny, n_frames, device, log, bin_nx, bin_ny)` with nonzero `bin_*`:

1. Ingest, gain, sum and defect repair run at the movie's own size `nx x ny`.
2. `computeGlobalForwardFFT()` transforms each frame at `nx x ny` (R2C) into the one-frame
   `d_inverse_tile`, then `cropScaleFourierKernel` copies it into that frame's slot of the
   binned spectrum in `d_Fframes` and applies the same `1/(nx*ny)` float scale as the
   unbinned transform. The index map is `cropInFourierSpace()` (src/fftw.h): the low
   half of the output rows come from the top of the input, the rest from its bottom;
   columns are a plain prefix. Only one raw spectrum exists at a time.
3. Only when every frame succeeded does the session switch `nx`, `ny`, `nfx` to the binned
   size. From then on it is an ordinary session at that size: global alignment, the
   inverse FFT (a plan at the binned size), patch alignment and dose weighting are unchanged
   code. A failure leaves the raw geometry and the raw real-space movie intact, so the
   runner's existing preserve-and-fall-back path still applies.
4. Until the binned inverse FFT rewrites `d_Iframes`, the real-space movie is marked
   invalid (it is still the raw movie), so nothing can read it at the wrong size.

`bin_nx`/`bin_ny` must be even, at least 2 and no larger than the movie, as on the CPU. The
runner computes them with the same truncation as the early-binning block. Odd binned sizes
do not create a binned session and still fail where they always did, after preprocessing.

## Memory

`d_Fframes` is allocated for the binned spectrum, with a floor of three raw frames (capped at
the unbinned size) because the nvCOMP ingest borrows it as scratch and takes the largest
chunk that fits. For 24 frames of 3708 x 3836 that is 341.7 MB instead of 1366.2 MB.
`d_Iframes` still holds the raw float movie until the inverse FFT, so the whole-process
peak falls by less than the spectrum buffer's 4x (measured in the PR). `d_Iframes` is
reused at the binned size rather than reallocated, so the free memory after the forward FFT
does not grow. Local-alignment admission (`admitLocalAlignment`) is asked about the binned
patch size and the binned B-factor scaling.

Binned sessions participate in worker-lifetime geometry retention: the pool key includes
`(bin_nx, bin_ny)`, so consecutive movies with the same raw and binned dimensions reuse
their device frame buffers, R2C/C2R plans, shared work area and inverse tile without
re-allocating or re-planning (~11 ms/movie saved on the tutorial workload). Changing the
binned dimensions evicts the prior entry before allocating the replacement.

## Global inverse FFT

`computeGlobalInverseFFT()` is skipped when `need_real_space_before_dw` is false (no patch
alignment, no unweighted sum): its result is read by nothing, and dose weighting borrows
`d_Iframes` as scratch without reading it. The CPU path already had this elision.
