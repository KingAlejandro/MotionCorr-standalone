"""Exercise the effective detector gain, including a persisted, transformed EPU TIFF."""
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test-data" / "formats"))
import encoders as enc


def write_gain(path, pixels, extra_page=False):
    writer = enc.TiffWriter(path)
    strips = enc.tiff_segments(pixels, np.float32, 1, 1, 64)
    writer.write_page(2048, 2048, strips, 32, 3, 1, rows_per_strip=64)
    if extra_page:
        second = enc.tiff_segments(np.zeros_like(pixels), np.float32, 1, 1, 64)
        writer.write_page(2048, 2048, second, 32, 3, 1, rows_per_strip=64)
    writer.close()


def check(binary, root, name, expected, rot, flip, up=1):
    result = subprocess.run([binary, "effective_eer_gain", "movie.eer", name,
                             str(rot), str(flip), str(up)], cwd=root, check=True,
                            stdout=subprocess.PIPE, text=True)
    actual = np.fromfile(root / "effective.bin", np.float32).reshape((2048 * up,) * 2)
    target = np.rot90(expected, -rot)
    if flip:
        target = np.flip(target, axis=flip - 1)
    for y in range(up):
        for x in range(up):
            np.testing.assert_array_equal(actual[y::up, x::up], target,
                                          err_msg=f"{name} rot={rot} flip={flip} up={up}")
    return result.stdout.strip().splitlines()[-1]


def run_batch(binary, root, mixed, pixels):
    # The real movie loop must switch references in both directions.
    if mixed:
        frames = np.zeros((3, 2048, 2048), np.float32)
        frames[:, 78, 32] = 1
        (root / "regular.mrcs").write_bytes(enc.mrc_bytes(frames, 2))
    enc.write_eer(root / "detector.eer", [(np.array([999]), np.array([0]))] * 3, 2048, 65001)
    movies = ["detector.eer"]
    if mixed:
        (root / "another.eer").write_bytes((root / "detector.eer").read_bytes())
        movies.extend(["regular.mrcs", "another.eer"])
    (root / "movies.star").write_text("""data_optics

loop_
_rlnOpticsGroupName #1
_rlnOpticsGroup #2
_rlnMicrographOriginalPixelSize #3
_rlnVoltage #4
_rlnSphericalAberration #5
_rlnAmplitudeContrast #6
opticsGroup1 1 1.0 300.0 2.7 0.1

data_movies

loop_
_rlnMicrographMovieName #1
_rlnOpticsGroup #2
""" + "".join(f"{movie} 1\n" for movie in movies))
    out = "mixed" if mixed else "eer"
    result = subprocess.run([binary, "--i", "movies.star", "--o", out, "--use_own",
                             "--gainref", "input.gain", "--gain_rot", "1", "--eer_grouping", "1",
                             "--eer_upsampling", "1", "--bin_factor", "4", "--j", "2",
                             "--skip_defect", "--skip_logfile"], cwd=root, capture_output=True,
                            text=True, umask=0o027)
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    assert (root / out / "gain.mrc").exists() == mixed
    assert (root / out / "eer_gain.gain").stat().st_mode & 0o777 == 0o640
    if mixed:
        regular = np.fromfile(root / out / "gain.mrc", dtype="<f4", offset=1024)
        np.testing.assert_array_equal(regular.reshape(pixels.shape), np.rot90(np.flipud(pixels), -1))
    for movie in movies:
        star = root / out / Path(movie).with_suffix(".star")
        gain = "eer_gain.gain" if movie.endswith(".eer") else "gain.mrc"
        ref, = [s.split()[1] for s in star.read_text().splitlines()
                if s.strip().startswith("_rlnMicrographGainName")]
        assert (root / ref).samefile(root / out / gain), (movie, ref)


def main(binary, program):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        enc.write_eer(root / "movie.eer", [(np.array([501]), np.array([0]))], 2048, 65001)
        pixels = np.ones((2048, 2048), np.float32)
        pixels[0, 0], pixels[-1, 0], pixels[0, -1], pixels[-1, -1] = 0.5, 2, 1.5, 4
        pixels[17, 31] = 0
        write_gain(root / "input.gain", pixels, extra_page=True)
        run_batch(program, root, True, pixels)
        run_batch(program, root, False, pixels)
        for rot in range(4):
            for flip in range(3):
                check(binary, root, "input.gain", pixels, rot, flip)
        saved = check(binary, root, "input.gain", pixels, 1, 2, 2)
        check(binary, root, saved, np.fliplr(np.rot90(pixels, -1)), 0, 0)
        pixels.fill(2)
        write_gain(root / "constant.gain", pixels, extra_page=True)
        check(binary, root, "constant.gain", pixels, 1, 1)
        # Mean 2.0, reciprocal count-style correction, no TIFF Y reversal.
        pixels[0, 0], pixels[23, 45] = 1, 3
        (root / "counts.mrc").write_bytes(enc.mrc_bytes(pixels[None], 2))
        check(binary, root, "counts.mrc", 2 / pixels, 3, 1)
        print("Effective EER gain, all orientations, upsampling, reload and count control passed")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
