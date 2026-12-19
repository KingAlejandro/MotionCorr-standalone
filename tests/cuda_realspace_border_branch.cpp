// #259: the CUDA local warp must take the same border branch as the CPU when the
// source coordinate ix - x_fitted lies within a float step of nx-1 (or ny-1).
//
// The production kernel is launched through cudaRealSpaceInterpolation with a
// ThirdOrderPolynomialModel: frame 0 is all zero (its model shift is zero) and
// frame 1 carries the test image, so the output is the warped test image. The
// oracle is the CPU arithmetic of realSpaceInterpolation_ThirdOrderPolynomial_withoutsum
// entirely in double (normalised coordinates, polynomial, floor, bounds test,
// nearest-pixel fallback, bilinear), evaluated from the full double coefficients.
// The border policy is the CPU's; only the arithmetic precision is under test.
//
// Three narrowing conversions each have a case that fails without its fix:
//   - the coordinate subtraction ix - x_fitted (tiny shifts at nx-1),
//   - the frame coefficients passed to the kernel (a shift of 3 - 1e-9), and
//   - the evaluation of the normalised coordinates and the polynomial itself
//     (spatial terms that cancel to +-1e-9 at the last column / row; the size is not a
//     power of two because (nx-1)/nx is exact in float when nx is).
//
// Interior pixels are not compared at double precision: the kernel keeps its float
// interpolation weights (frozen by the dose-weighting oracles), so the pixel tolerance
// is the branch threshold in realspace_border_validation.h.
//
// --expect-mismatch is for the compiled mutants: the run passes only if some
// non-control case differs from the oracle. Control cases must always match.
#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/micrograph_model.h"
#include "realspace_border_validation.h"
#include <cmath>
#include <cstring>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
struct Case {
    std::string name;
    int nx, ny;
    int image; // 0: I = y, 1: I = x, 2: constant 7
    // Frame-1 polynomial coefficient triples are zero except the first of each, so the
    // value of C_i at z = 1 is xc[i] / yc[i] (x_C0..x_C5 of the kernel).
    double xc[6], yc[6];
    bool control;
};

float pixel(int image, int x, int y) {
    return image == 0 ? (float)y : image == 1 ? (float)x : 7.0f;
}

Case makeCase(const char *name, int nx, int ny, int image, bool control = false) {
    Case c{name, nx, ny, image, {0, 0, 0, 0, 0, 0}, {0, 0, 0, 0, 0, 0}, control};
    return c;
}

// CPU branch logic of the polynomial warp for one pixel, all in double.
double cpuValue(const Case &c, const std::vector<float> &img, int ix, int iy, bool *interpolated) {
    const double x = (double)ix / c.nx - 0.5, y = (double)iy / c.ny - 0.5;
    const double xf = c.xc[0] + (c.xc[1] + c.xc[2] * x) * x + (c.xc[3] + c.xc[4] * y + c.xc[5] * x) * y;
    const double yf = c.yc[0] + (c.yc[1] + c.yc[2] * x) * x + (c.yc[3] + c.yc[4] * y + c.yc[5] * x) * y;
    const double xt = ix - xf, yt = iy - yf;
    int x0 = (int)std::floor(xt), y0 = (int)std::floor(yt);
    const int x1 = x0 + 1, y1 = y0 + 1;
    bool valid = true;
    if (x0 < 0 || x1 < 0) { x0 = 0; valid = false; }
    if (y0 < 0 || y1 < 0) { y0 = 0; valid = false; }
    if (x1 >= c.nx || x0 >= c.nx - 1) { x0 = c.nx - 1; valid = false; }
    if (y1 >= c.ny || y0 >= c.ny - 1) { y0 = c.ny - 1; valid = false; }
    *interpolated = valid;
    if (!valid) return img[(size_t)y0 * c.nx + x0];
    const double fx = xt - x0, fy = yt - y0;
    const double d00 = img[(size_t)y0 * c.nx + x0], d01 = img[(size_t)y0 * c.nx + x1];
    const double d10 = img[(size_t)y1 * c.nx + x0], d11 = img[(size_t)y1 * c.nx + x1];
    const double dx0 = d00 + fx * (d01 - d00), dx1 = d10 + fx * (d11 - d10);
    return dx0 + fy * (dx1 - dx0);
}

// Returns the number of pixels differing from the oracle by more than a branch
// error (>= 0.05; the bilinear rounding of the float kernel is ~1e-3 at most).
long runCase(const Case &c, std::vector<std::string> &report) {
    std::vector<Image<float> > frames(2);
    for (auto &f : frames) f().initZeros(c.ny, c.nx);
    std::vector<float> img((size_t)c.nx * c.ny);
    for (int y = 0; y < c.ny; y++)
        for (int x = 0; x < c.nx; x++) {
            img[(size_t)y * c.nx + x] = pixel(c.image, x, y);
            frames[1]()(y, x) = img[(size_t)y * c.nx + x];
        }

    ThirdOrderPolynomialModel model;
    model.coeffX.initZeros(ThirdOrderPolynomialModel::NUM_COEFFS_PER_DIM);
    model.coeffY.initZeros(ThirdOrderPolynomialModel::NUM_COEFFS_PER_DIM);
    for (int i = 0; i < 6; i++) { // frame 1 (z = 1): C_i = coeff(3 i)
        model.coeffX(3 * i) = c.xc[i];
        model.coeffY(3 * i) = c.yc[i];
    }

    Image<float> sum;
    sum().initZeros(c.ny, c.nx);
    std::ostringstream log;
    if (!cudaRealSpaceInterpolation(sum, nullptr, nullptr, frames, &model, 0, log))
        throw std::runtime_error(c.name + ": cudaRealSpaceInterpolation failed");

    long bad = 0;
    double worst = 0.0;
    int bx = -1, by = -1;
    double want_at_worst = 0.0;
    for (int y = 0; y < c.ny; y++)
        for (int x = 0; x < c.nx; x++) {
            bool interpolated;
            const double want = cpuValue(c, img, x, y, &interpolated);
            (void)interpolated;
            double err;
            if (realspace_border_test::pixelDiffers((double)sum()(y, x), want, c.name.c_str(), x, y, err)) {
                bad++;
                if (err > worst) { worst = err; bx = x; by = y; want_at_worst = want; }
            }
        }
    std::ostringstream line;
    line << c.name << ": " << bad << " pixels differ from the CPU-branch oracle";
    if (bad) line << " (worst " << worst << " at x=" << bx << " y=" << by << ", got " << sum()(by, bx)
                  << " want " << want_at_worst << ")";
    report.push_back(line.str());
    return bad;
}
} // namespace

int main(int argc, char **argv) try {
    bool expect_mismatch = false;
    for (int i = 1; i < argc; i++)
        if (!std::strcmp(argv[i], "--expect-mismatch")) expect_mismatch = true;
    if (cudaSetDevice(0) != cudaSuccess || cudaFree(nullptr) != cudaSuccess) {
        std::cerr << "CUDA device 0 is required for this test\n";
        return 1;
    }

    const double tiny = 1e-5;
    std::vector<Case> cases;
    // Last column: x_fitted = 1e-5, x_target = nx-1-1e-5 rounds to nx-1 in float. y ramp, y shift 0.5.
    { Case c = makeCase("last column", 4096, 64, 0); c.xc[0] = tiny; c.yc[0] = 0.5; cases.push_back(c); }
    // The same on the last row, x/y exchanged.
    { Case c = makeCase("last row", 64, 4096, 1); c.xc[0] = 0.5; c.yc[0] = tiny; cases.push_back(c); }
    // Interior output pixel (nx-4) whose source lands within 1e-5 of nx-1 through a large negative shift.
    { Case c = makeCase("interior output, edge source (x)", 4096, 64, 0); c.xc[0] = -3.0 + tiny; c.yc[0] = 0.5; cases.push_back(c); }
    { Case c = makeCase("interior output, edge source (y)", 64, 4096, 1); c.xc[0] = 0.5; c.yc[0] = -3.0 + tiny; cases.push_back(c); }
    // Corner: both axes sub-ULP at once.
    { Case c = makeCase("corner", 4096, 4096, 0); c.xc[0] = tiny; c.yc[0] = tiny; cases.push_back(c); }
    // Frame coefficient narrowing: a shift of -3 + 1e-9 is -3 as a float, so the narrowed
    // coefficient puts the source of pixel nx-4 exactly on nx-1 (border fallback) where the
    // double coefficient interpolates (#259, residual after the double branch decision).
    { Case c = makeCase("coefficient 1e-9 off an integer (x)", 4096, 64, 0); c.xc[0] = -3.0 + 1e-9; c.yc[0] = 0.5; cases.push_back(c); }
    { Case c = makeCase("coefficient 1e-9 off an integer (y)", 64, 4096, 1); c.xc[0] = 0.5; c.yc[0] = -3.0 + 1e-9; cases.push_back(c); }
    // Polynomial evaluation: the spatial term cancels the constant at the last column / row
    // to +-1e-9, so the sign (and the branch) survives only in double arithmetic. Several slopes
    // and both signs, because a single-precision evaluation lands on either side of zero.
    for (double slope : {0.75, 1.3, -2.1, 3.7, -0.37}) {
        for (double sign : {+1.0, -1.0}) {
            std::ostringstream nm;
            nm << "spatial cancel x, slope " << slope << (sign > 0 ? " +1e-9" : " -1e-9");
            Case c = makeCase("", 3838, 64, 0); // not a power of two: (nx-1)/nx is inexact in float
            c.name = nm.str();
            const double xe = (double)(c.nx - 1) / c.nx - 0.5;
            c.xc[1] = slope;
            c.xc[0] = -slope * xe + sign * 1e-9;
            c.yc[0] = 0.5;
            cases.push_back(c);
            std::ostringstream nm2;
            nm2 << "spatial cancel y, slope " << slope << (sign > 0 ? " +1e-9" : " -1e-9");
            Case d = makeCase("", 64, 3838, 1);
            d.name = nm2.str();
            const double ye = (double)(d.ny - 1) / d.ny - 0.5;
            d.yc[3] = slope; // y_C3 multiplies y
            d.yc[0] = -slope * ye + sign * 1e-9;
            d.xc[0] = 0.5;
            cases.push_back(d);
        }
    }
    // Controls: a constant image cannot show the branch; ordinary shifts take the same branch either way.
    { Case c = makeCase("control: constant image", 4096, 64, 2, true); c.xc[0] = tiny; c.yc[0] = 0.5; cases.push_back(c); }
    { Case c = makeCase("control: interior shifts", 4096, 64, 0, true); c.xc[0] = 0.3; c.yc[0] = 0.5; cases.push_back(c); }
    { Case c = makeCase("control: smooth spatial field", 4096, 64, 0, true);
      c.xc[1] = 0.75; c.xc[0] = 0.21; c.yc[0] = 0.5; c.yc[3] = 0.4; cases.push_back(c); }

    int failed_cases = 0, control_failures = 0;
    for (const Case &c : cases) {
        std::vector<std::string> report;
        const long bad = runCase(c, report);
        for (const auto &l : report) std::cout << l << "\n";
        if (bad) {
            if (c.control) ++control_failures; else ++failed_cases;
        }
    }
    if (control_failures) {
        std::cout << "FAIL: " << control_failures << " control case(s) differ from the oracle\n";
        return 1;
    }
    if (expect_mismatch) {
        std::cout << (failed_cases ? "RAN: " : "FAIL: mutant not detected; ") << failed_cases
                  << " case(s) differ from the oracle\n";
        return failed_cases ? 0 : 1;
    }
    if (failed_cases) {
        std::cout << "FAIL: " << failed_cases << " case(s) differ from the CPU branch\n";
        return 1;
    }
    std::cout << "PASS: " << cases.size() << " cases match the CPU branch decision\n";
    return 0;
} catch (const std::exception &exc) {
    std::cerr << "FAIL: " << exc.what() << '\n';
    return 1;
}
