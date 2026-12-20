"""Capture regressions for long, weak individual-frame movies."""
import unittest
import tempfile
from pathlib import Path

import numpy as np
from scipy.ndimage import gaussian_filter

from research.nextgen_mc.stage0_global import run_stage0_global
from tools.mceval.truth.motion_specs import build_expectation, generate_movie, displacement


class TestLowSNRCapture(unittest.TestCase):
    def test_weak_zero_motion_does_not_capture_noise_peaks(self):
        rng = np.random.default_rng(8123)
        scene = gaussian_filter(rng.standard_normal((512, 512)), 3)
        scene -= scene.mean()
        scene *= .04 / scene.std()
        frames = (scene + rng.standard_normal((76, 512, 512))).astype(np.float32)
        result = run_stage0_global(frames, do_fine_refine=False)
        rms = float(np.sqrt(np.mean(np.sum(result.coarse_shifts ** 2, axis=1))))
        self.assertLess(rms, .5, f"Hallucinated zero-motion trajectory: {rms:.6f} px")

    def test_low_dose_many_frame_known_motion(self):
        # Independent #319 continuous-scene/Poisson generator, with real drift
        # and local deformation. K3 frame count/dose/sampling; smaller unit grid.
        recipe = dict(schema='mceval-truth-movie/1', condition='dataset2_capture_regression',
                      nx=512, ny=512, frames=76, dose=69/76, pedestal=69/76,
                      scale=1, texture_rms=.04, oversample=2, pixel_size=.7988,
                      voltage=300, motion='inmodel', scene_seed=8123, noise_seed=9123,
                      control=None, poisson_control=True, margin=32, defects=None)
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            expectation = directory / 'expectation.npy'
            build_expectation(recipe, expectation)
            generate_movie(recipe, expectation, directory)
            frames = np.memmap(directory / 'movie.mrcs', mode='r', offset=1024,
                               dtype='<f4', shape=(76, 512, 512))
            result = run_stage0_global(frames, pixel_size=.7988)
            del frames
        truth = np.array([displacement(recipe, t, 256., 256.) for t in range(76)])
        truth -= truth.mean(axis=0)
        rms = float(np.sqrt(np.mean(np.sum((result.shifts - truth) ** 2, axis=1))))
        self.assertLess(rms, .5, f"Known-motion capture RMS: {rms:.6f} px")
        np.testing.assert_allclose(result.shifts[-1] - result.shifts[0],
                                   truth[-1] - truth[0], atol=1.5, rtol=0)


if __name__ == '__main__':
    unittest.main()
