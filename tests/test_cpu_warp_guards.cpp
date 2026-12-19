// Host regression for the non-finite / out-of-int-range guard in the CPU
// real-space warp. Drives the production methods of MotioncorrRunner (through
// the friend accessor also used by test_cpu_unweighted_stream.cpp), not a
// retyped copy of their arithmetic.
//
// A non-finite or out-of-int-range source coordinate must take the border
// fallback instead of an undefined (int)floor(). Without the guard the result
// depends on the host: arm64 turns NaN into 0 and interpolates with a NaN
// weight (NaN pixels); x86 turns anything out of range into INT_MIN (always the
// left edge) and a huge positive coordinate lands on the wrong side.
#include "src/motioncorr_runner.h"
#include "src/warp_floor.h"

#include <cmath>
#include <iostream>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

struct MotioncorrRunnerTestAccess {
    static void materialize(MotioncorrRunner &r, std::vector<Image<float>> &out,
                            std::vector<Image<float>> &frames, MotionModel *model,
                            std::ostream &log, int offset) {
        r.realSpaceInterpolation_withoutsum(out, frames, model, log, offset);
    }
    static void direct(MotioncorrRunner &r, Image<float> &sum,
                       std::vector<Image<float>> &frames, MotionModel *model,
                       std::ostream &log) {
        r.realSpaceInterpolation(sum, frames, model, log);
    }
};

namespace {
void require(bool ok, const std::string &message) {
    if (!ok) throw std::runtime_error(message);
}

constexpr int NX = 8, NY = 8;

float pixel(int y, int x) { return 10.0f * y + x + 1.0f; }

std::vector<Image<float>> makeFrame() {
    std::vector<Image<float>> frames(1);
    frames[0]().reshape(NY, NX);
    for (int y = 0; y < NY; ++y)
        for (int x = 0; x < NX; ++x) frames[0]()(y, x) = pixel(y, x);
    return frames;
}

void testFloorToInt() {
    const double inf = std::numeric_limits<double>::infinity();
    const double nan = std::numeric_limits<double>::quiet_NaN();
    require(mc_warp::floorToInt(2.5) == 2 && mc_warp::floorToInt(-0.5) == -1 &&
            mc_warp::floorToInt(-3.0) == -3 && mc_warp::floorToInt(4094.999999) == 4094,
            "floorToInt differs from floor on ordinary values");
    // Saturated values stay far enough from INT_MAX that x0 + 1 cannot overflow.
    const int lo = -(1 << 30), hi = 1 << 30;
    require(mc_warp::floorToInt(nan) == lo, "NaN must take the left border fallback");
    require(mc_warp::floorToInt(-inf) == lo && mc_warp::floorToInt(-1e300) == lo, "-inf / -huge");
    require(mc_warp::floorToInt(inf) == hi && mc_warp::floorToInt(1e300) == hi, "+inf / +huge");
}

// A non-finite or huge shift in one coefficient, evaluated at model frame 1.
void testNonFinite(const char *name, double cx, double cy, int expect_x_edge, int expect_y_edge) {
    ThirdOrderPolynomialModel model;
    model.coeffX.initZeros(18); model.coeffY.initZeros(18);
    model.coeffX(0) = cx; model.coeffY(0) = cy;
    MotioncorrRunner runner; runner.n_threads = 1;
    auto frames = makeFrame();
    std::vector<Image<float>> aligned(1);
    aligned[0]().initZeros(frames[0]());
    std::ostringstream log;
    MotioncorrRunnerTestAccess::materialize(runner, aligned, frames, &model, log, 1);
    for (int y = 0; y < NY; ++y)
        for (int x = 0; x < NX; ++x) {
            // -1: unshifted axis; 0 / NX-1 (NY-1): the edge pixel the fallback reads.
            const int sx = expect_x_edge < 0 ? x : expect_x_edge;
            const int sy = expect_y_edge < 0 ? y : expect_y_edge;
            const float got = aligned[0]()(y, x), want = pixel(sy, sx);
            require(got == want, std::string(name) + ": pixel (" + std::to_string(y) + "," +
                    std::to_string(x) + ") is " + std::to_string(got) + ", want " + std::to_string(want));
        }
}
} // namespace

int main() try {
    testFloorToInt();
    const double nan = std::numeric_limits<double>::quiet_NaN();
    const double inf = std::numeric_limits<double>::infinity();
    // The source coordinate is ix - shift: NaN and a huge positive shift put it before the
    // first column, a huge negative shift past the last. Same for rows.
    testNonFinite("NaN x shift", nan, 0.0, 0, -1);
    testNonFinite("+inf x shift", inf, 0.0, 0, -1);
    testNonFinite("+1e300 x shift", 1e300, 0.0, 0, -1);
    testNonFinite("-1e300 x shift", -1e300, 0.0, NX - 1, -1);
    testNonFinite("-inf x shift", -inf, 0.0, NX - 1, -1);
    testNonFinite("NaN y shift", 0.0, nan, -1, 0);
    testNonFinite("+1e300 y shift", 0.0, 1e300, -1, 0);
    testNonFinite("-1e300 y shift", 0.0, -1e300, -1, NY - 1);
    std::cout << "PASS cpu warp guards\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << "FAIL: " << e.what() << "\n";
    return 1;
}
