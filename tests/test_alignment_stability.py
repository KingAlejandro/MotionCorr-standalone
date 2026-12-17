"""One-iteration CCF control. A constant offset must not erase a resolved shift."""
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test-data" / "formats"))
import encoders as enc
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test-data"))
import generate_motion_diagnostics as diagnostics


def run(binary, directory, movie, options, bfactor=40):
    directory.mkdir()
    (directory / "movie.mrcs").write_bytes(enc.mrc_bytes(movie, 2))
    result = subprocess.run([binary, "--i", "movie.mrcs", "--o", "out", "--angpix", "1",
                             "--voltage", "300", "--use_own", "--skip_defect", "--skip_logfile",
                             "--max_iter", "1", "--bfactor", str(bfactor), "--ccf_downsample", "1",
                             "--j", "2", *options], cwd=directory, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    output = directory / "out"
    log = (output / "movie.log").read_text()
    warning = "WARNING: global alignment did not converge for movie.mrcs"
    assert (warning in log) == (warning in result.stderr), "inconsistent convergence warning"
    assert (output / "movie.mrc").is_file() and (output / "corrected_micrographs.star").is_file()
    table = (output / "movie.star").read_text().split("data_global_shift")[1].split("data_")[0]
    shifts = np.array([line.split()[1:3] for line in table.splitlines()
                       if line.strip() and line.split()[0].isdigit()], dtype=float)
    assert shifts.shape == (len(movie), 2)
    return shifts, warning in log


def main(binary, options):
    frames = np.zeros((6, 512, 512), dtype=np.float32)
    for i, frame in enumerate(frames):
        frame[48::96, 40 + 2 * i::96] = 1
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        reference, first_warning = run(binary, root / "base", frames, options)
        offset, second_warning = run(binary, root / "offset", frames + 2048, options)
        # Compare identical displacements, not the unconverged first step against truth.
        assert abs(reference[-1, 0]) > 5, "uninformative reference"
        np.testing.assert_allclose(offset, reference, rtol=0, atol=2e-5)
        assert first_warning and second_warning, "unreported nonconvergence"
        stationary, warning = run(binary, root / "stationary", np.repeat(frames[:1], 6, axis=0), options)
        assert not warning, "spurious warning for a converged movie"
        np.testing.assert_allclose(stationary, 0, rtol=0, atol=2e-5)

        # #289 vel0-N9. The first and last leave-one-out CCFs are the
        # same map translated by (-9, 18), with two equal peaks. The
        # first signed raster peak must win on both. This checks the
        # initial update, not the truth displacement after convergence.
        recipe = diagnostics.recipe("zero")
        base = diagnostics.signal(recipe, diagnostics.grid(recipe)).astype(np.float32)
        translated = np.stack([np.roll(base, (-2 * i, i), axis=(0, 1)) for i in range(9)])
        for bfactor in (40, 150):
            shifts, _ = run(binary, root / f"ties-{bfactor}", translated, options, bfactor)
            np.testing.assert_allclose(shifts[-1], [-9, 18], rtol=0, atol=0.001)
            if bfactor == 150:
                # Frame 4 has a unique peak at zero. Its relative shift
                # distinguishes the earlier (5, -10) anchor from (4, -8).
                assert shifts[4, 0] < -4.5 and shifts[4, 1] > 9, shifts[4]


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2:])
