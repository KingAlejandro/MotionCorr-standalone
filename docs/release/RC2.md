# MotionCorr standalone v0.1.0-rc2

This is a source prerelease for testing on copies of your data. Keep earlier results separately and use a fresh output directory. For production work, continue using your validated workflow.

## Changes since RC1

- On macOS, the existing report workers can render EPS files concurrently. On a 96-row synthetic test, median report generation took 0.99 seconds versus 2.14 seconds with RC1. This timing covers aggregation alone. Concurrent Ghostscript processes can increase peak memory use. Linux reporting is unchanged.
- Native 4K EER decoding for 7+4 data now clears each 128 KiB band immediately before accumulating counts. The four-GPU checks found matching image payloads and normalised STAR files. Host load varied and another job overlapped the final timing, so the speed benefit remains unconfirmed.

## Other changes since RC0

- Linux CUDA builds accept a list of GPU ordinals. Each GPU gets its own worker. Movies stay intact, and the final STAR retains input order. The CLI distributes multiple optics groups across workers. Cost-based scheduling is an opt-in Python experiment.
- EER, MRC and TIFF reads have been optimised, including an 8-bit LZW path with libtiff fallback. CUDA can retry non-converged patches on the device.
- CPU and CUDA now remove the constant correlation offset and apply a shared rule to nearly equal reflected peaks. Expect some different shifts and pixels from RC0 and RELION. Motion STAR coefficients retain more precision.
- A global non-convergence warning can accompany a successful exit and published output. Inspect the movie log before using the result.
- Rotated or flipped EPU gains for EER use detector file rows and retain multiplicative values. Check orientation against your acquisition setup. Manufacturer-reference validation is outstanding. Reprocess affected movies in a fresh directory.

## Try the supplied movie

Install the [build dependencies](../../README.md#build), including Ghostscript for reports. From the extracted source root, run

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DCUDA=OFF -DBUILD_TESTING=OFF
cmake --build build --parallel 4
./build/motioncorr --i test-data/synthetic/synthetic_movie.tiff --o RC2-test \
  --use_own --j 4 --angpix 1 --voltage 300 --dose_weighting \
  --dose_per_frame 1 --patch_x 3 --patch_y 3 --bfactor 150
```

Look for `RC2-test/corrected_micrographs.star`, `RC2-test/logfile.pdf` and `RC2-test/test-data/synthetic/synthetic_movie.mrc`. The example parameters describe this fixture. Use your microscope settings for real data. Relative movie names in a STAR file resolve from the working directory.

## Try multiple GPUs

For Linux with the CUDA toolkit and A100 GPUs, build from the source root with the example below. Adapt architecture 80 to your GPU. Run the last command from your RELION project root, substituting the executable path and your movie STAR.

```sh
cmake -S . -B build-cuda -DCMAKE_BUILD_TYPE=Release -DCUDA=ON \
  -DCMAKE_CUDA_ARCHITECTURES=80 -DBUILD_TESTING=OFF
cmake --build build-cuda --parallel 4
./build-cuda/motioncorr --i movies.star --o RC2-gpu --use_own --gpu 0:1 --j 8
```

Use two visible full GPUs, at least two movies, Python 3, nvidia-smi and Ghostscript. Allow eight CPU threads per worker here. Keep the motioncorr-tools directory beside the binary. Check the exit status and `dataset_ready` in `RC2-gpu.workers/dataset_status.json`. Keep the final output directory intact, including any transformed gains under `_workers`. For one GPU use `--gpu 0`.

## Limits and feedback

CUDA local alignment remains experimental. In the [earlier stability study](../post_rc0/v1_stability/release.md), all 228 CPU/CUDA comparisons met the 0.020 Å motion-field diagnostic, while 29 missed the image criterion. A nine-frame control also missed the accuracy target on both backends. That study predates the performance changes here. Downstream scientific equivalence remains unverified.

Please [report problems](https://github.com/KingAlejandro/MotionCorr-standalone/issues/new) with the release tag, operating system, CPU or GPU model, input format, command and first warning or error. Remove private paths and sample identifiers. The executable's version string identifies the upstream RELION version, so include the standalone tag separately.
