#ifndef MOTIONCORR_EMPIRICAL_DOSE_H_
#define MOTIONCORR_EMPIRICAL_DOSE_H_

// Reference-free empirical dose weighting (--empirical_dw).
//
// For aligned Fourier frames F_f and their sum R, the cross-frame power
//     C_f(shell) = sum_{k in shell} Re[F_f(k) conj(R(k) - F_f(k))]
// excludes F_f's own noise, so for independent per-frame noise its expectation
// is P(shell) a_f (A - a_f), where a_f is the frame's signal amplitude transfer,
// A = sum_g a_g and P is the (CTF-modulated) signal power common to all frames.
//
// The per-frame transfer is modelled relative to Grant & Grigorieff (2015):
//     a_f(k) = exp(-D_f / Ne(k)) * exp(lns_f) * exp(-dB_f k^2 / 4)
// so (lns_f, dB_f) = (0, 0) reproduces the existing weights exactly. P(shell) is
// profiled out per shell (variable projection), so the fit needs no reference
// and is insensitive to the CTF. Two directions (a common lns or dB shift) are
// unidentifiable and also cancel in the normalised weights; the Gaussian prior
// centres them at zero. Its widths are set by empirical Bayes: the marginal
// likelihood of the unregularised estimates, theta_hat ~ N(0, D(tau) + Sigma)
// with the full sampling covariance Sigma, is maximised over (tau_lns, tau_dB),
// so data that follow GG shrink to GG and real deviations are kept.
//
// Weights are w_f(k) = a_f(k) (equal per-frame noise, as in GG), normalised by
// sqrt(sum_f w_f(k)^2) exactly as the existing dose weighting.

#include <cmath>
#include <string>
#include <vector>
#include "src/multidim_array.h"
#include "src/complex.h"

#ifdef __CUDACC__
#define MC_EMPDW_HD __host__ __device__
#else
#define MC_EMPDW_HD
#endif

namespace empdw {

struct ShellStats {
	int n_frames = 0;
	int n_shells = 0;
	int nx = 0, ny = 0;        // real-space frame size the stats came from
	double apix = 0;           // pixel size of the Fourier frames (A)
	int n_movies = 0;
	std::vector<double> k_sum;  // per shell, multiplicity-weighted sum of |k| (1/A)
	std::vector<double> count;  // per shell, multiplicity-weighted pixel count
	std::vector<double> C, V;   // [frame * n_shells + shell]

	double kmax() const { return 0.5 / apix; }
	double kMean(int s) const { return count[s] > 0 ? k_sum[s] / count[s] : 0.0; }
};

const int kDefaultShells = 128;

// Shell geometry depends only on (nx, ny, apix, n_shells); C and V are zeroed.
void initShellGeometry(ShellStats &st, int nx, int ny, int n_frames, double apix, int n_shells = kDefaultShells);

// Shell of the half-plane pixel (x, ly), or n_shells beyond Nyquist. The CUDA
// kernel evaluates the same expression with round-to-nearest intrinsics.
inline int shellIndex(int x, int ly, int nx, int ny, int n_shells) {
	const double fx = (double)x / (double)nx;
	const double fy = (double)ly / (double)ny;
	const double fx2 = fx * fx;
	const double fy2 = fy * fy;
	const double q = fx2 + fy2;
	const double r = std::sqrt(q) * (2.0 * n_shells);
	const int s = (int)r;
	return s < n_shells ? s : n_shells;
}

// Deterministic CPU accumulation (fixed row blocks, independent of n_threads).
// R is summed in float in frame order, as on the device.
void accumulateCrossPower(const std::vector<MultidimArray<fComplex> > &F, ShellStats &st, int n_threads);

// Adds `s` into `total` (dataset pooling). Fails when geometry or frames differ.
bool addStats(ShellStats &total, const ShellStats &s, std::string &why);

struct FitOptions {
	double lowres_A = 30.0;      // shells with resolution coarser than this are ignored
	double tau_lns_min = 0.005;  // empirical-Bayes floors
	double tau_dB_min = 0.5;     // A^2
	int n_threads = 1;           // Jacobian columns in parallel; result independent of it
};

struct Fit {
	bool ok = false;               // false: identity (pure GG) weights
	std::string message;
	int n_frames = 0;
	int n_movies = 0;
	int n_shells_used = 0;
	std::vector<double> log_scale, delta_B;        // centred; delta_B in A^2
	std::vector<double> se_log_scale, se_delta_B;
	double tau_log_scale = 0, tau_delta_B = 0;
	double chi2_gg = 0, chi2_fit = 0;              // data term at GG and at the fit
	int dof = 0;
	double residual_scale = 1;                     // sqrt(max(1, chi2/dof))
	int iterations = 0;                            // LM iterations, both passes
};

Fit identityFit(int n_frames);

// Grant & Grigorieff (2015) amplitude exponent -D/Ne for resolution dinv (1/A),
// with the same constants as MotioncorrRunner::doseWeighting.
// Shared by the CPU and CUDA paths.
MC_EMPDW_HD inline double ggLogWeight(double dose, double dinv) {
	if (dinv <= 0) return 0.0;
	const double Ne = (0.245 * pow(dinv, -1.665) + 2.81) * 2;
	return -dose / Ne;
}

MC_EMPDW_HD inline double logWeight(double dose, double dinv, double lns, double dB) {
	return ggLogWeight(dose, dinv) + lns - dB * dinv * dinv * 0.25;
}

Fit fitShellStats(const ShellStats &st, const std::vector<double> &doses, const FitOptions &opt);

// Applies the empirical weights in place (CPU). Same frequency grid and
// normalisation as MotioncorrRunner::doseWeighting.
void applyWeights(std::vector<MultidimArray<fComplex> > &F, const std::vector<double> &doses,
                  double apix, const Fit &fit, int n_threads);

// Sidecar STAR (not a RELION label set): per-frame fit and per-shell statistics.
void writeStar(const std::string &path, const ShellStats &st, const std::vector<double> &doses,
               const Fit &fit, bool pooled_fit_applied);
bool readStar(const std::string &path, ShellStats &st, std::vector<double> &doses, std::string &why);

// Normalised weight of each frame at resolution dinv, for logging.
std::vector<double> normalisedWeights(const std::vector<double> &doses, const Fit &fit, double dinv);

} // namespace empdw

#endif // MOTIONCORR_EMPIRICAL_DOSE_H_
