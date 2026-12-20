#!/usr/bin/env python3
"""Unit tests for pure modules in tools/mceval/refine."""

from __future__ import annotations

import json
import math
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.mceval.refine.common import (
    MOVIE_STEMS,
    mrc_payload_sha256,
    read_mrc_2d,
    read_star_loop,
    rewrite_ctf_micrograph_suffix,
    strip_v1_priors_and_aberrations,
    validate_arm_dir,
    write_mrc_2d,
    write_provenance,
)
from tools.mceval.refine.metrics import (
    band_mean_fsc,
    compute_rho,
    evaluate_controls,
    extract_endpoints,
    fsc_at_res,
    jackknife_stats,
    paired_seed_stats,
    parse_postprocess_star,
    ssnr_from_fsc,
)


def _fake_pp(res_A: np.ndarray, fsc: np.ndarray, final_res: float = 3.1, bfac: float = -40.0) -> dict:
    return {
        "general": {
            "_rlnFinalResolution": str(final_res),
            "_rlnBfactorUsedForSharpening": str(bfac),
        },
        "fsc": {
            "_rlnAngstromResolution": res_A,
            "_rlnFourierShellCorrelationCorrected": fsc,
        },
    }


def _write_fake_pp_star(path: Path, res_A: np.ndarray, fsc: np.ndarray, final_res: float, bfac: float) -> None:
    lines = [
        "data_general",
        f"_rlnFinalResolution {final_res:.6f}",
        f"_rlnBfactorUsedForSharpening {bfac:.6f}",
        "",
        "data_fsc",
        "loop_",
        "_rlnSpectralIndex #1",
        "_rlnResolution #2",
        "_rlnAngstromResolution #3",
        "_rlnFourierShellCorrelationCorrected #4",
    ]
    for i, (d, f) in enumerate(zip(res_A, fsc)):
        inv_d = 0.0 if not np.isfinite(d) else 1.0 / d
        lines.append(f"{i} {inv_d:.6f} {d:.6f} {f:.6f}")
    path.write_text("\n".join(lines) + "\n")


class TestMetrics(unittest.TestCase):
    def test_ssnr_identity(self) -> None:
        self.assertAlmostEqual(float(ssnr_from_fsc(np.array([0.5]))[0]), 2.0)
        self.assertAlmostEqual(float(ssnr_from_fsc(np.array([0.0]))[0]), 0.0)
        # Clip guard prevents division by zero at FSC=1.0
        self.assertTrue(np.isfinite(ssnr_from_fsc(np.array([1.0]))[0]))

    def test_compute_rho_exact_ratio_and_floor_filter(self) -> None:
        res_A = np.linspace(12.0, 2.5, 40)
        # Ref FSC crosses below 0.143 below 3.5 A; those shells must be excluded.
        f_ref = np.where(res_A >= 3.5, 0.5, 0.05)
        s_ref = ssnr_from_fsc(f_ref)
        # Scale SSNR by 1.25 inside valid shells and 0.1 outside to catch missing floor filter.
        s_arm = np.where(res_A >= 3.5, 1.25 * s_ref, 0.1 * s_ref)
        f_arm = s_arm / (2.0 + s_arm)
        rho_val = compute_rho(_fake_pp(res_A, f_arm), _fake_pp(res_A, f_ref))
        self.assertIsNotNone(rho_val)
        assert rho_val is not None
        self.assertAlmostEqual(rho_val, 1.25, places=6)

    def test_compute_rho_returns_none_with_too_few_shells(self) -> None:
        res_A = np.linspace(12.0, 2.5, 10)
        f = np.full_like(res_A, 0.5)
        self.assertIsNone(compute_rho(_fake_pp(res_A, f), _fake_pp(res_A, f), min_shells=10))

    def test_parse_postprocess_star_and_bands(self) -> None:
        res_A = np.array([math.inf, 10.0, 7.0, 6.0, 5.0, 4.0, 3.5, 3.0, 2.8, 2.5])
        fsc = np.array([1.0, 0.95, 0.80, 0.70, 0.60, 0.40, 0.30, 0.20, 0.10, 0.02])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "postprocess.star"
            _write_fake_pp_star(p, res_A, fsc, final_res=2.9123, bfac=-55.5)
            pp = parse_postprocess_star(p)
        ep = extract_endpoints(pp)
        self.assertAlmostEqual(ep["d143_A"], 2.9123, places=4)
        self.assertAlmostEqual(ep["bfactor_A2"], -55.5, places=4)
        # 8-5 A includes shells 7.0, 6.0, 5.0 -> mean(0.80, 0.70, 0.60) = 0.70
        self.assertAlmostEqual(band_mean_fsc(pp, 8.0, 5.0), 0.70, places=6)
        # 4-2.8 A includes 4.0, 3.5, 3.0, 2.8 -> mean(0.40, 0.30, 0.20, 0.10) = 0.25
        self.assertAlmostEqual(band_mean_fsc(pp, 4.0, 2.8), 0.25, places=6)
        self.assertAlmostEqual(fsc_at_res(pp, 4.0), 0.40, places=6)

    def test_jackknife_stats_exact_formula(self) -> None:
        folds = [1.0, 2.0, 3.0, 4.0]
        # mean=2.5, sum((x-mean)^2)=5.0, se=sqrt(3/4 * 5.0)=sqrt(3.75)
        st = jackknife_stats(2.5, folds, null_value=1.0)
        expected_se = math.sqrt(3.75)
        self.assertAlmostEqual(st["jackknife_se"], expected_se, places=9)
        self.assertAlmostEqual(st["z"], (2.5 - 1.0) / expected_se, places=9)
        self.assertEqual(st["n"], 4)
        # Reject constant-NaN fold
        with self.assertRaises(ValueError):
            jackknife_stats(1.0, [1.0, float("nan"), 1.0])

    def test_paired_seed_stats(self) -> None:
        st = paired_seed_stats([1.0, 2.0, 3.0])
        self.assertAlmostEqual(st["mean"], 2.0)
        self.assertAlmostEqual(st["sd"], 1.0)
        self.assertAlmostEqual(st["se"], 1.0 / math.sqrt(3.0))

    def test_evaluate_controls_passes_and_fails(self) -> None:
        good = {
            "v1_rerun": {"rho_lomo": {"value": 1.001, "jackknife_se": 0.002}},
            "v1_noise20": {"rho_lomo": {"value": 0.88, "jackknife_se": 0.01}},
            "v1_noise05": {"rho_lomo": {"value": 0.96, "jackknife_se": 0.015}},
        }
        res_good = evaluate_controls(good)
        self.assertTrue(res_good["all_required_pass"])
        self.assertTrue(res_good["controls"]["v1_rerun"]["pass"])
        self.assertTrue(res_good["controls"]["v1_noise20"]["pass"])

        bad_rerun = dict(good)
        bad_rerun["v1_rerun"] = {"rho_lomo": {"value": 1.01, "jackknife_se": 0.002}}
        self.assertFalse(evaluate_controls(bad_rerun)["all_required_pass"])

        bad_noise = dict(good)
        bad_noise["v1_noise20"] = {"rho_lomo": {"value": 0.99, "jackknife_se": 0.01}}
        self.assertFalse(evaluate_controls(bad_noise)["all_required_pass"])


class TestCommonAndContract(unittest.TestCase):
    def test_mrc_payload_hash_ignores_header_timestamp(self) -> None:
        data = np.arange(12, dtype=np.float32).reshape(3, 4)
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.mrc"
            p2 = Path(td) / "b.mrc"
            write_mrc_2d(p1, data, angpix=0.885)
            write_mrc_2d(p2, data, angpix=0.885)
            # Mutate a label/timestamp byte inside the 1024-byte header only.
            raw = bytearray(p2.read_bytes())
            raw[224] = ord("X")
            p2.write_bytes(raw)
            self.assertEqual(mrc_payload_sha256(p1), mrc_payload_sha256(p2))
            # Mutate a single payload float; hash must change.
            data2 = data.copy()
            data2[0, 0] = 999.0
            write_mrc_2d(p2, data2, angpix=0.885)
            self.assertNotEqual(mrc_payload_sha256(p1), mrc_payload_sha256(p2))
            arr, apix, _ = read_mrc_2d(p1)
            np.testing.assert_array_equal(arr, data)
            self.assertAlmostEqual(apix, 0.885, places=5)

    def test_strip_v1_priors_and_aberrations(self) -> None:
        star_text = """
# version 30001

data_optics

loop_
_rlnOpticsGroupName #1
_rlnOpticsGroup #2
_rlnImagePixelSize #3
_rlnBeamTiltX #4
_rlnOddZernike #5
_rlnMagMat00 #6
opticsGroup1 1 1.244835 0.025 [1,2,3] 1.002

data_particles

loop_
_rlnCoordinateX #1
_rlnCoordinateY #2
_rlnAutopickFigureOfMerit #3
_rlnMicrographName #4
_rlnOpticsGroup #5
_rlnAngleRot #6
_rlnOriginXAngst #7
_rlnDefocusU #8
100.0 200.0 1.5 MotionCorr/job002/Movies/20170629_00021_frameImage.mrc 1 45.0 3.2 10000.0
"""
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "in.star"
            out = Path(td) / "out.star"
            inp.write_text(star_text)
            n = strip_v1_priors_and_aberrations(inp, out, pixel_size_out=1.244531)
            self.assertEqual(n, 1)
            opt_cols, opt_rows = read_star_loop(out, "optics")
            self.assertNotIn("_rlnBeamTiltX", opt_cols)
            self.assertNotIn("_rlnOddZernike", opt_cols)
            self.assertNotIn("_rlnMagMat00", opt_cols)
            self.assertEqual(opt_rows[0][opt_cols.index("_rlnImagePixelSize")], "1.244531")
            p_cols, _ = read_star_loop(out, "particles")
            self.assertNotIn("_rlnAngleRot", p_cols)
            self.assertNotIn("_rlnOriginXAngst", p_cols)
            self.assertNotIn("_rlnDefocusU", p_cols)
            self.assertIn("_rlnCoordinateX", p_cols)
            self.assertIn("_rlnMicrographName", p_cols)

    def test_rewrite_ctf_micrograph_suffix(self) -> None:
        ctf_text = """
data_optics
loop_
_rlnOpticsGroup #1
1

data_micrographs
loop_
_rlnMicrographName #1
_rlnDefocusU #2
MotionCorr/job002/Movies/20170629_00021_frameImage_noDW.mrc 10000.0
"""
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "ctf_in.star"
            out = Path(td) / "ctf_out.star"
            inp.write_text(ctf_text)
            n = rewrite_ctf_micrograph_suffix(inp, out)
            self.assertEqual(n, 1)
            _, rows = read_star_loop(out, "micrographs")
            self.assertEqual(rows[0][0], "MotionCorr/job002/Movies/20170629_00021_frameImage.mrc")

    def test_validate_arm_dir_detects_missing_and_corruption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            arm_dir = Path(td) / "arm"
            arm_dir.mkdir()
            img = np.zeros((4, 4), dtype=np.float32)
            for stem in MOVIE_STEMS:
                write_mrc_2d(arm_dir / f"{stem}.mrc", img, angpix=0.885)
                write_mrc_2d(arm_dir / f"{stem}_noDW.mrc", img, angpix=0.885)
            write_provenance(
                arm_dir,
                {
                    "arm": "test_arm",
                    "engine": "dummy",
                    "commit": "deadbeef",
                    "binary_sha256": "0" * 64,
                    "command": "dummy",
                    "exit_codes": {"dummy": 0},
                    "gpu_uuid": "cpu-only",
                },
            )
            prov = validate_arm_dir(arm_dir, verify_hashes=True)
            self.assertEqual(prov["arm"], "test_arm")
            # Corrupt one micrograph payload -> hash check must fail.
            bad = np.ones((4, 4), dtype=np.float32)
            write_mrc_2d(arm_dir / f"{MOVIE_STEMS[0]}.mrc", bad, angpix=0.885)
            with self.assertRaises(ValueError):
                validate_arm_dir(arm_dir, verify_hashes=True)
            # Remove one file -> existence check must fail.
            (arm_dir / f"{MOVIE_STEMS[1]}_noDW.mrc").unlink()
            with self.assertRaises(FileNotFoundError):
                validate_arm_dir(arm_dir)



class TestAnalyzeCensus(unittest.TestCase):
    def test_analyze_fails_closed_on_missing_requested_seed(self) -> None:
        from tools.mceval.refine.run_eval import analyze_results

        with tempfile.TemporaryDirectory() as td:
            scratch = Path(td)
            for arm, seed in (("v1", 101), ("v1", 202), ("nextgen", 101)):
                d = scratch / "proj" / arm / f"PostProcess_seed{seed}"
                d.mkdir(parents=True)
                (d / "postprocess.star").write_text("")
            with self.assertRaisesRegex(RuntimeError, r"nextgen/seed202"):
                analyze_results(
                    scratch, ["v1", "nextgen"], "v1",
                    {"v1": [101, 202], "nextgen": [101, 202]}, 101,
                    scratch / "out.json", scratch / "out.md",
                )

if __name__ == "__main__":
    unittest.main()
