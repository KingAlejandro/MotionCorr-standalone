// --empirical_dw: shell statistics, fit and weights (src/empirical_dose.h).
//
// Synthetic aligned Fourier frames F_f = a_f(k) S(k) + N_f(k) with complex
// Gaussian signal and unit white noise; a_f is known, so the SSNR of any
// weighting is computed exactly: SSNR(k) ~ (sum_f w_f a_f)^2 / sum_f w_f^2.
//
//  zero harm : a_f = Grant-Grigorieff exactly. The fit must lose < 0.25% SSNR
//              at 8, 4 and 3 A (an unshrunk fit of the same data must not).
//  recovery  : early frames blurred (+80 A^2) and late frames decaying more
//              slowly than GG. The fit must recover the dB ordering and gain
//              > 5% SSNR over GG at 3-4 A.
//  plumbing  : statistics are bit-identical for 1 and 4 threads; the STAR
//              sidecar round-trips exactly; pooling two movies shrinks the SE;
//              identity weights reproduce MotioncorrRunner::doseWeighting.
#include "src/motioncorr_runner.h"
#include "src/empirical_dose.h"
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <random>
#include <stdexcept>
#include <vector>

struct MotioncorrRunnerTestAccess {
    static void gg(MotioncorrRunner &r, std::vector<MultidimArray<fComplex>> &F,
                   std::vector<RFLOAT> doses, RFLOAT apix) {
        r.doseWeighting(F, doses, apix);
    }
};

static int failures = 0;
static void check(bool ok, const char *what) {
    std::printf("%s: %s\n", ok ? "PASS" : "FAIL", what);
    if (!ok) failures++;
}

// Platform-independent Gaussian (Box-Muller on raw mt19937_64 output).
struct Gauss {
    std::mt19937_64 eng;
    explicit Gauss(uint64_t seed) : eng(seed) {}
    double uniform() { return ((eng() >> 11) + 0.5) * (1.0 / 9007199254740992.0); }
    void pair(double &a, double &b) {
        const double r = std::sqrt(-2.0 * std::log(uniform())), t = 2 * M_PI * uniform();
        a = r * std::cos(t);
        b = r * std::sin(t);
    }
};

const int NX = 384, NY = 384, NF = 24;
const double APIX = 1.0;

static std::vector<double> doseSeries() {
    std::vector<double> d(NF);
    for (int f = 0; f < NF; f++) d[f] = 1.6 * (f + 1);
    return d;
}

static double kOf(int x, int ly) {
    const double fx = (double)x / NX, fy = (double)ly / NY;
    return std::sqrt(fx * fx + fy * fy) / APIX;
}

// True transfer of frame f at k.
static double truth(const std::vector<double> &doses, const std::vector<double> &dB, int f, double k) {
    return std::exp(empdw::logWeight(doses[f], k, 0.0, dB[f]));
}

static std::vector<MultidimArray<fComplex>> synth(const std::vector<double> &doses,
                                                   const std::vector<double> &dB, uint64_t seed) {
    const int nfx = NX / 2 + 1;
    std::vector<MultidimArray<fComplex>> F(NF);
    for (auto &a : F) a.initZeros(NY, nfx);
    Gauss g(seed);
    for (int y = 0; y < NY; y++) {
        const int ly = y > NY / 2 ? y - NY : y;
        for (int x = 0; x < nfx; x++) {
            const double k = kOf(x, ly);
            const double P = 0.6 * std::exp(-40.0 * k * k / 4.0);
            double sr, si;
            g.pair(sr, si);
            sr *= std::sqrt(P / 2);
            si *= std::sqrt(P / 2);
            for (int f = 0; f < NF; f++) {
                double nr, ni;
                g.pair(nr, ni);
                const double a = truth(doses, dB, f, k);
                DIRECT_A2D_ELEM(F[f], y, x) = fComplex((float)(a * sr + nr * std::sqrt(0.5)),
                                                       (float)(a * si + ni * std::sqrt(0.5)));
            }
        }
    }
    return F;
}

static double ssnr(const std::vector<double> &doses, const std::vector<double> &dB,
                   const std::vector<double> &w, double k) {
    double num = 0, den = 0;
    for (int f = 0; f < NF; f++) { num += w[f] * truth(doses, dB, f, k); den += w[f] * w[f]; }
    return num * num / den;
}

static empdw::Fit fitOf(const std::vector<MultidimArray<fComplex>> &F, const std::vector<double> &doses,
                        empdw::ShellStats &st, int threads) {
    empdw::initShellGeometry(st, NX, NY, NF, APIX);
    empdw::accumulateCrossPower(F, st, threads);
    empdw::FitOptions opt;
    return empdw::fitShellStats(st, doses, opt);
}

int main() {
    try {
        const std::vector<double> doses = doseSeries();
        const empdw::Fit gg = empdw::identityFit(NF);
        const double probes[3] = {1.0 / 8, 1.0 / 4, 1.0 / 3};

        // Zero harm on exact GG damage.
        {
            const std::vector<double> dB0(NF, 0.0);
            auto F = synth(doses, dB0, 11);
            empdw::ShellStats st;
            const empdw::Fit fit = fitOf(F, doses, st, 4);
            std::printf("  GG data: ok=%d tau(lns)=%.4g tau(dB)=%.4g shells=%d\n", fit.ok, fit.tau_log_scale,
                        fit.tau_delta_B, fit.n_shells_used);
            // Worst SSNR loss over the probes, and the worst weight deviation at
            // 8 A among frames carrying at least 10% of frame 1's weight.
            auto harm = [&](const empdw::Fit &f, double &w8) {
                double worst = 0;
                w8 = 0;
                for (double k : probes) {
                    const auto we = empdw::normalisedWeights(doses, f, k);
                    const auto wg = empdw::normalisedWeights(doses, gg, k);
                    if (k == probes[0])
                        for (int i = 0; i < NF; i++)
                            if (wg[i] > 0.1 * wg[0]) w8 = std::max(w8, std::abs(we[i] / wg[i] - 1));
                    worst = std::max(worst, 1 - ssnr(doses, dB0, we, k) / ssnr(doses, dB0, wg, k));
                }
                return worst;
            };
            double w8 = 0, w8_flat = 0;
            const double loss = harm(fit, w8);
            // Negative control: the same data without shrinkage (prior floors at
            // the flat width) must exceed the bound, so the bound can fail.
            empdw::FitOptions flat;
            flat.tau_lns_min = 0.99;
            flat.tau_dB_min = 299.0;
            const double loss_flat = harm(empdw::fitShellStats(st, doses, flat), w8_flat);
            std::printf("  GG data: SSNR loss %.2e (no shrinkage %.2e), weight deviation at 8 A %.4f\n",
                        loss, loss_flat, w8);
            check(fit.ok, "fit succeeds on GG data");
            check(loss < 2.5e-3, "SSNR loss vs GG < 0.25% at 8, 4 and 3 A");
            check(w8 < 0.02, "weights within 2% of GG at 8 A");
            check(loss_flat > 2.5e-3, "control: an unshrunk fit exceeds the 0.25% bound");

            // Identity weights reproduce the runner's GG dose weighting.
            auto A = F, B = F;
            MotioncorrRunner r;
            r.n_threads = 2;
            MotioncorrRunnerTestAccess::gg(r, A, std::vector<RFLOAT>(doses.begin(), doses.end()), APIX);
            empdw::applyWeights(B, doses, APIX, gg, 2);
            double worst = 0, scale = 0;
            for (int f = 0; f < NF; f++)
                for (size_t i = 0; i < A[f].nzyxdim; i++) {
                    const fComplex a = A[f].data[i], b = B[f].data[i];
                    worst = std::max(worst, (double)std::abs(a.real - b.real) + std::abs(a.imag - b.imag));
                    scale = std::max(scale, (double)std::abs(a.real) + std::abs(a.imag));
                }
            std::printf("  identity vs doseWeighting: max |diff| %.3g of max |value| %.3g\n", worst, scale);
            check(worst <= 1e-6 * scale, "identity empirical weights equal GG dose weighting");
        }

        // Recovery: blurred early frames, slower late decay.
        {
            std::vector<double> dB(NF);
            for (int f = 0; f < NF; f++) dB[f] = f < 4 ? 80.0 : -40.0 * (f - 4) / (NF - 5);
            auto F = synth(doses, dB, 23);
            empdw::ShellStats st;
            const empdw::Fit fit = fitOf(F, doses, st, 4);
            std::printf("  blur data: ok=%d tau(lns)=%.4g tau(dB)=%.4g\n", fit.ok, fit.tau_log_scale, fit.tau_delta_B);
            std::printf("  frame  true dB(centred)  fitted dB  se\n");
            double mean = 0;
            for (double v : dB) mean += v / NF;
            for (int f : {0, 3, 4, 10, 23})
                std::printf("  %5d  %8.2f  %8.2f  %6.2f\n", f + 1, dB[f] - mean, fit.delta_B[f], fit.se_delta_B[f]);
            const double true_gap = dB[0] - dB[NF - 1], fit_gap = fit.delta_B[0] - fit.delta_B[NF - 1];
            check(fit.ok, "fit succeeds on blurred data");
            check(std::abs(fit_gap - true_gap) < 0.25 * true_gap, "dB(frame 1) - dB(frame 24) recovered within 25%");
            double gain_min = 1e9;
            for (double k : {1.0 / 4, 1.0 / 3.5, 1.0 / 3}) {
                const double g = ssnr(doses, dB, empdw::normalisedWeights(doses, fit, k), k) /
                                 ssnr(doses, dB, empdw::normalisedWeights(doses, gg, k), k);
                std::printf("  SSNR(empirical)/SSNR(GG) at %.2f A: %.4f\n", 1 / k, g);
                gain_min = std::min(gain_min, g);
            }
            check(gain_min > 1.05, "empirical weights gain > 5% SSNR over GG at 3-4 A");

            // Determinism across thread counts.
            empdw::ShellStats s1, s4;
            empdw::initShellGeometry(s1, NX, NY, NF, APIX);
            empdw::initShellGeometry(s4, NX, NY, NF, APIX);
            empdw::accumulateCrossPower(F, s1, 1);
            empdw::accumulateCrossPower(F, s4, 4);
            check(std::memcmp(s1.C.data(), s4.C.data(), s1.C.size() * 8) == 0 &&
                  std::memcmp(s1.V.data(), s4.V.data(), s1.V.size() * 8) == 0,
                  "statistics are bit-identical for 1 and 4 threads");

            // STAR round trip.
            const std::string path = "empirical_dose_roundtrip_empdw.star";
            empdw::writeStar(path, st, doses, fit, false);
            empdw::ShellStats back;
            std::vector<double> dback;
            std::string why;
            const bool read_ok = empdw::readStar(path, back, dback, why);
            check(read_ok && back.C == st.C && back.V == st.V && back.count == st.count &&
                  back.k_sum == st.k_sum && dback == doses && back.apix == st.apix,
                  "sidecar STAR round-trips the statistics exactly");
            std::remove(path.c_str());

            // Pooling two independent movies.
            auto F2 = synth(doses, dB, 37);
            empdw::ShellStats st2, pooled;
            fitOf(F2, doses, st2, 4);
            check(empdw::addStats(pooled, st, why) && empdw::addStats(pooled, st2, why) && pooled.n_movies == 2,
                  "two movies pool");
            const empdw::Fit pf = empdw::fitShellStats(pooled, doses, empdw::FitOptions());
            double r = 0;
            for (int f = 0; f < NF; f++) r += pf.se_delta_B[f] / std::max(1e-12, fit.se_delta_B[f]) / NF;
            std::printf("  pooled/single SE(dB) ratio %.3f\n", r);
            check(pf.ok && r < 0.85, "pooling shrinks the dB standard error");
            empdw::ShellStats wrong;
            empdw::initShellGeometry(wrong, NX, NY, NF - 1, APIX);
            check(!empdw::addStats(pooled, wrong, why), "pooling refuses a different frame count");
        }

        // Degenerate input falls back to GG.
        {
            empdw::ShellStats st;
            empdw::initShellGeometry(st, 64, 64, 1, APIX);
            const empdw::Fit f = empdw::fitShellStats(st, std::vector<double>(1, 1.6), empdw::FitOptions());
            check(!f.ok && f.log_scale.size() == 1 && f.log_scale[0] == 0 && f.delta_B[0] == 0,
                  "one frame: identity (GG) fit");
        }
    } catch (const std::exception &e) {
        std::printf("FAIL: exception %s\n", e.what());
        return 1;
    }
    std::printf("%s\n", failures ? "EMPIRICAL_DOSE FAILED" : "EMPIRICAL_DOSE OK");
    return failures ? 1 : 0;
}
