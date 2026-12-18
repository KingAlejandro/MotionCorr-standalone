#include "src/empirical_dose.h"

#include <algorithm>
#include <cstdio>
#include <fstream>
#include <iomanip>
#include <limits>
#include <sstream>
#include <stdexcept>

namespace empdw {

void initShellGeometry(ShellStats &st, int nx, int ny, int n_frames, double apix, int n_shells) {
	st.n_frames = n_frames;
	st.n_shells = n_shells;
	st.nx = nx;
	st.ny = ny;
	st.apix = apix;
	st.n_movies = 1;
	st.k_sum.assign(n_shells, 0.0);
	st.count.assign(n_shells, 0.0);
	st.C.assign((size_t)n_frames * n_shells, 0.0);
	st.V.assign((size_t)n_frames * n_shells, 0.0);
	const int nfx = nx / 2 + 1;
	for (int y = 0; y < ny; y++) {
		const int ly = y > ny / 2 ? y - ny : y;
		for (int x = 0; x < nfx; x++) {
			const int s = shellIndex(x, ly, nx, ny, n_shells);
			if (s >= n_shells) continue;
			// Interior half-plane columns stand for themselves and their mirror.
			const double mult = (x == 0 || x == nfx - 1) ? 1.0 : 2.0;
			const double fx = (double)x / nx, fy = (double)ly / ny;
			st.count[s] += mult;
			st.k_sum[s] += mult * std::sqrt(fx * fx + fy * fy) / apix;
		}
	}
}

void accumulateCrossPower(const std::vector<MultidimArray<fComplex> > &F, ShellStats &st, int n_threads) {
	const int n_frames = F.size();
	if (n_frames == 0) return;
	const int nfx = XSIZE(F[0]), ny = YSIZE(F[0]);
	const int nx = st.nx, ns = st.n_shells;
	if (nfx != nx / 2 + 1 || ny != st.ny || n_frames != st.n_frames)
		throw std::runtime_error("empirical DW: frame geometry does not match the shell statistics");
	// Fixed row blocks summed in block order: the result does not depend on --j.
	const int n_blocks = std::min(ny, 64);
	std::vector<double> part((size_t)n_blocks * n_frames * ns * 2, 0.0);
	#pragma omp parallel for num_threads(n_threads) schedule(static)
	for (int b = 0; b < n_blocks; b++) {
		double *acc = part.data() + (size_t)b * n_frames * ns * 2;
		const int y_begin = (int)((long long)ny * b / n_blocks);
		const int y_end = (int)((long long)ny * (b + 1) / n_blocks);
		for (int y = y_begin; y < y_end; y++) {
			const int ly = y > ny / 2 ? y - ny : y;
			for (int x = 0; x < nfx; x++) {
				const int s = shellIndex(x, ly, nx, ny, ns);
				if (s >= ns) continue;
				const double mult = (x == 0 || x == nfx - 1) ? 1.0 : 2.0;
				float rr = 0.f, ri = 0.f;
				for (int f = 0; f < n_frames; f++) {
					const fComplex v = DIRECT_A2D_ELEM(F[f], y, x);
					rr += v.real;
					ri += v.imag;
				}
				for (int f = 0; f < n_frames; f++) {
					const fComplex v = DIRECT_A2D_ELEM(F[f], y, x);
					const double fr = v.real, fi = v.imag;
					const double c = mult * (fr * ((double)rr - fr) + fi * ((double)ri - fi));
					acc[((size_t)f * ns + s) * 2] += c;
					acc[((size_t)f * ns + s) * 2 + 1] += c * c;
				}
			}
		}
	}
	for (int b = 0; b < n_blocks; b++) {
		const double *acc = part.data() + (size_t)b * n_frames * ns * 2;
		for (int f = 0; f < n_frames; f++)
			for (int s = 0; s < ns; s++) {
				st.C[(size_t)f * ns + s] += acc[((size_t)f * ns + s) * 2];
				st.V[(size_t)f * ns + s] += acc[((size_t)f * ns + s) * 2 + 1];
			}
	}
}

bool addStats(ShellStats &total, const ShellStats &s, std::string &why) {
	if (total.n_frames == 0) { total = s; return true; }
	if (s.n_frames != total.n_frames) { why = "frame counts differ"; return false; }
	if (s.n_shells != total.n_shells) { why = "shell counts differ"; return false; }
	if (std::abs(s.apix - total.apix) > 1e-6 * total.apix) { why = "pixel sizes differ"; return false; }
	for (int i = 0; i < s.n_shells; i++) {
		total.k_sum[i] += s.k_sum[i];
		total.count[i] += s.count[i];
	}
	for (size_t i = 0; i < s.C.size(); i++) {
		total.C[i] += s.C[i];
		total.V[i] += s.V[i];
	}
	total.n_movies += s.n_movies;
	return true;
}

Fit identityFit(int n_frames) {
	Fit f;
	f.ok = false;
	f.n_frames = n_frames;
	f.log_scale.assign(n_frames, 0.0);
	f.delta_B.assign(n_frames, 0.0);
	f.se_log_scale.assign(n_frames, 0.0);
	f.se_delta_B.assign(n_frames, 0.0);
	return f;
}

namespace {

// Internal parameterisation: theta = [lns_0..lns_{n-1}, b_0..b_{n-1}], b = dB / kBScale,
// so both blocks are O(1) for the finite-difference Jacobian.
const double kBScale = 100.0;

struct Problem {
	int n = 0;                       // frames
	std::vector<int> shells;         // shells in the fitting band
	std::vector<double> logg;        // [i * n + f] GG log weight at the shell mean k
	std::vector<double> k2q;         // [i] k^2 / 4 * kBScale
	std::vector<double> C, isd;      // [i * n + f] data and 1/sqrt(V)
	size_t nres() const { return shells.size() * (size_t)n; }
};

// Variable-projection residuals: P(shell) is the weighted LS optimum for the
// current theta, so only theta is searched. Returns the data chi^2.
double residuals(const Problem &p, const std::vector<double> &theta, std::vector<double> &r) {
	const int n = p.n;
	r.resize(p.nres());
	std::vector<double> a(n), m(n);
	double chi2 = 0;
	for (size_t i = 0; i < p.shells.size(); i++) {
		double A = 0;
		for (int f = 0; f < n; f++) {
			a[f] = std::exp(p.logg[i * n + f] + theta[f] - theta[n + f] * p.k2q[i]);
			A += a[f];
		}
		double num = 0, den = 0;
		for (int f = 0; f < n; f++) {
			m[f] = a[f] * (A - a[f]);
			const double w = p.isd[i * n + f] * p.isd[i * n + f];
			num += p.C[i * n + f] * m[f] * w;
			den += m[f] * m[f] * w;
		}
		const double P = den > 0 ? num / den : 0.0;
		for (int f = 0; f < n; f++) {
			const double v = (p.C[i * n + f] - P * m[f]) * p.isd[i * n + f];
			r[i * n + f] = v;
			chi2 += v * v;
		}
	}
	return chi2;
}

// In-place Cholesky solve of the SPD system M x = b. Returns false if not SPD.
bool choleskySolve(std::vector<double> M, int n, std::vector<double> &b) {
	for (int j = 0; j < n; j++) {
		double d = M[j * n + j];
		for (int k = 0; k < j; k++) d -= M[j * n + k] * M[j * n + k];
		if (!(d > 0)) return false;
		d = std::sqrt(d);
		M[j * n + j] = d;
		for (int i = j + 1; i < n; i++) {
			double s = M[i * n + j];
			for (int k = 0; k < j; k++) s -= M[i * n + k] * M[j * n + k];
			M[i * n + j] = s / d;
		}
	}
	for (int i = 0; i < n; i++) {
		double s = b[i];
		for (int k = 0; k < i; k++) s -= M[i * n + k] * b[k];
		b[i] = s / M[i * n + i];
	}
	for (int i = n - 1; i >= 0; i--) {
		double s = b[i];
		for (int k = i + 1; k < n; k++) s -= M[k * n + i] * b[k];
		b[i] = s / M[i * n + i];
	}
	return true;
}

bool invertSpd(const std::vector<double> &M, int n, std::vector<double> &inv) {
	inv.assign((size_t)n * n, 0.0);
	for (int c = 0; c < n; c++) {
		std::vector<double> e(n, 0.0);
		e[c] = 1.0;
		if (!choleskySolve(M, n, e)) return false;
		for (int r = 0; r < n; r++) inv[r * n + c] = e[r];
	}
	return true;
}

struct MapResult {
	bool ok = false;
	std::vector<double> theta;
	std::vector<double> cov;  // posterior covariance of theta (scaled)
	double chi2 = 0;
	double scale2 = 1;
	int iterations = 0;
};

// Forward-difference Jacobian, stored column-major (Jc[j * nr + i]), and the
// Gauss-Newton normal matrix JtJ and gradient Jt r. Columns are independent, so
// the result does not depend on the thread count.
void normalEquations(const Problem &p, const std::vector<double> &theta, const std::vector<double> &r,
                     double h, int n_threads, std::vector<double> &Jc, std::vector<double> &H,
                     std::vector<double> &g) {
	const int np = theta.size();
	const size_t nr = p.nres();
	Jc.resize((size_t)np * nr);
	H.assign((size_t)np * np, 0.0);
	g.assign(np, 0.0);
	#pragma omp parallel num_threads(n_threads)
	{
		std::vector<double> t, r2;
		#pragma omp for schedule(static)
		for (int j = 0; j < np; j++) {
			t = theta;
			t[j] += h;
			residuals(p, t, r2);
			double *col = Jc.data() + (size_t)j * nr;
			for (size_t i = 0; i < nr; i++) col[i] = (r2[i] - r[i]) / h;
		}
		#pragma omp for schedule(dynamic)
		for (int a = 0; a < np; a++) {
			const double *ca = Jc.data() + (size_t)a * nr;
			double s = 0;
			for (size_t i = 0; i < nr; i++) s += ca[i] * r[i];
			g[a] = s;
			for (int b = a; b < np; b++) {
				const double *cb = Jc.data() + (size_t)b * nr;
				double hs = 0;
				for (size_t i = 0; i < nr; i++) hs += ca[i] * cb[i];
				H[(size_t)a * np + b] = H[(size_t)b * np + a] = hs;
			}
		}
	}
}

// Levenberg-Marquardt MAP fit with independent Gaussian priors on each block.
MapResult fitMap(const Problem &p, double tau_lns, double tau_b, int n_threads) {
	const int n = p.n, np = 2 * n;
	const size_t nr = p.nres();
	MapResult out;
	std::vector<double> prec(np);
	for (int j = 0; j < n; j++) { prec[j] = 1.0 / (tau_lns * tau_lns); prec[n + j] = 1.0 / (tau_b * tau_b); }
	std::vector<double> theta(np, 0.0), r, J, H(np * np), g(np);
	auto penalised = [&](const std::vector<double> &t, std::vector<double> &rr) {
		double c = residuals(p, t, rr);
		for (int j = 0; j < np; j++) c += prec[j] * t[j] * t[j];
		return c;
	};
	double cost = penalised(theta, r);
	double lambda = 1e-3;
	const double h = 1e-6;
	for (int it = 0; it < 200; it++) {
		out.iterations = it + 1;
		normalEquations(p, theta, r, h, n_threads, J, H, g);
		for (int a = 0; a < np; a++) {
			g[a] += prec[a] * theta[a];
			H[a * np + a] += prec[a];
		}
		bool accepted = false;
		double step = 0;
		while (lambda < 1e12) {
			std::vector<double> M = H, d(np);
			for (int a = 0; a < np; a++) { M[a * np + a] *= (1.0 + lambda); d[a] = -g[a]; }
			if (choleskySolve(M, np, d)) {
				std::vector<double> t(np);
				for (int a = 0; a < np; a++) t[a] = theta[a] + d[a];
				std::vector<double> rt;
				const double ct = penalised(t, rt);
				if (std::isfinite(ct) && ct <= cost) {
					step = 0;
					for (int a = 0; a < np; a++) step = std::max(step, std::abs(d[a]));
					const double rel = (cost - ct) / std::max(cost, 1e-300);
					theta = t; r = rt; cost = ct;
					lambda = std::max(lambda / 3.0, 1e-9);
					accepted = true;
					// Converged far below the standard errors (SE(lns) ~1e-2, SE(b) ~1e-2).
					if (step < 1e-6 || rel < 1e-10) it = 1 << 20;
					break;
				}
			}
			lambda *= 4.0;
		}
		if (!accepted) break;  // no descent direction left: at the optimum to working precision
	}
	out.chi2 = residuals(p, theta, r);
	const int dof = (int)nr - (np - 2);
	out.scale2 = dof > 0 ? std::max(1.0, out.chi2 / dof) : 1.0;
	// Posterior covariance at the optimum (Gauss-Newton Hessian, no damping).
	normalEquations(p, theta, r, h, n_threads, J, H, g);
	for (int a = 0; a < np; a++) H[a * np + a] += prec[a];
	if (!invertSpd(H, np, out.cov)) return out;
	for (double &c : out.cov) c *= out.scale2;
	out.theta = theta;
	out.ok = true;
	for (double t : theta) if (!std::isfinite(t)) out.ok = false;
	return out;
}

// Centre each block and return the centred values and their variances.
void centred(const MapResult &m, int n, int block, std::vector<double> &val, std::vector<double> &var) {
	const int np = 2 * n, o = block * n;
	val.assign(n, 0.0);
	var.assign(n, 0.0);
	double mean = 0;
	for (int f = 0; f < n; f++) mean += m.theta[o + f];
	mean /= n;
	double tot = 0;
	std::vector<double> rowsum(n, 0.0);
	for (int f = 0; f < n; f++)
		for (int g = 0; g < n; g++) {
			rowsum[f] += m.cov[(o + f) * np + o + g];
			tot += m.cov[(o + f) * np + o + g];
		}
	for (int f = 0; f < n; f++) {
		val[f] = m.theta[o + f] - mean;
		var[f] = std::max(0.0, m.cov[(o + f) * np + o + f] - 2.0 * rowsum[f] / n + tot / ((double)n * n));
	}
}

// Empirical-Bayes prior widths: maximise the marginal likelihood of the
// unregularised estimates, theta_hat ~ N(0, D(tau) + Sigma), over a log grid.
// D is diagonal (tau_lns^2 on the lns block, tau_b^2 on the b block) and Sigma
// the full sampling covariance, so the strong lns/dB and cross-frame
// correlations are respected and frames with little high-frequency signal carry
// little weight. The two gauge directions have sampling variance ~tau_flat^2
// and a zero estimate, so they barely depend on tau.
void marginalTaus(const MapResult &ml, int n, double lo_s, double hi_s, double lo_b, double hi_b,
                  double &tau_s, double &tau_b) {
	const int np = 2 * n, steps = 40;
	double best = -std::numeric_limits<double>::infinity();
	tau_s = lo_s;
	tau_b = lo_b;
	for (int i = 0; i <= steps; i++) {
		const double ts = lo_s * std::pow(hi_s / lo_s, (double)i / steps);
		for (int j = 0; j <= steps; j++) {
			const double tb = lo_b * std::pow(hi_b / lo_b, (double)j / steps);
			std::vector<double> M = ml.cov;
			for (int a = 0; a < n; a++) { M[a * np + a] += ts * ts; M[(n + a) * np + n + a] += tb * tb; }
			// Cholesky in place for log det and the quadratic form.
			bool spd = true;
			double logdet = 0;
			for (int c = 0; c < np && spd; c++) {
				double d = M[c * np + c];
				for (int k = 0; k < c; k++) d -= M[c * np + k] * M[c * np + k];
				if (!(d > 0)) { spd = false; break; }
				d = std::sqrt(d);
				M[c * np + c] = d;
				logdet += 2 * std::log(d);
				for (int r = c + 1; r < np; r++) {
					double v = M[r * np + c];
					for (int k = 0; k < c; k++) v -= M[r * np + k] * M[c * np + k];
					M[r * np + c] = v / d;
				}
			}
			if (!spd) continue;
			std::vector<double> z(ml.theta);
			for (int r = 0; r < np; r++) {
				double v = z[r];
				for (int k = 0; k < r; k++) v -= M[r * np + k] * z[k];
				z[r] = v / M[r * np + r];
			}
			double q = 0;
			for (double v : z) q += v * v;
			const double ll = -0.5 * (logdet + q);
			if (ll > best) { best = ll; tau_s = ts; tau_b = tb; }
		}
	}
}

} // namespace

Fit fitShellStats(const ShellStats &st, const std::vector<double> &doses, const FitOptions &opt) {
	const int n = st.n_frames;
	Fit fit = identityFit(n);
	fit.n_movies = st.n_movies;
	if (n < 2) { fit.message = "fewer than two frames: cross-frame power is undefined"; return fit; }
	if ((int)doses.size() != n) { fit.message = "dose vector does not match the frame count"; return fit; }

	Problem p;
	p.n = n;
	const double kmin = opt.lowres_A > 0 ? 1.0 / opt.lowres_A : 0.0;
	for (int s = 0; s < st.n_shells; s++) {
		const double k = st.kMean(s);
		if (st.count[s] <= 0 || k < kmin || k > st.kmax()) continue;
		bool usable = true;
		for (int f = 0; f < n; f++)
			if (!(st.V[(size_t)f * st.n_shells + s] > 0) || !std::isfinite(st.C[(size_t)f * st.n_shells + s])) usable = false;
		if (!usable) continue;
		p.shells.push_back(s);
		p.k2q.push_back(k * k * 0.25 * kBScale);
		for (int f = 0; f < n; f++) {
			p.logg.push_back(ggLogWeight(doses[f], k));
			p.C.push_back(st.C[(size_t)f * st.n_shells + s]);
			p.isd.push_back(1.0 / std::sqrt(st.V[(size_t)f * st.n_shells + s]));
		}
	}
	fit.n_shells_used = p.shells.size();
	if (p.shells.size() < 8) { fit.message = "fewer than 8 usable shells in the fitting band"; return fit; }

	std::vector<double> r;
	fit.chi2_gg = residuals(p, std::vector<double>(2 * n, 0.0), r);

	// Pass 1: near-flat priors (they only fix the two gauge directions).
	const double tau_flat = 10.0;
	MapResult ml = fitMap(p, tau_flat, tau_flat, opt.n_threads);
	if (!ml.ok) { fit.message = "unregularised fit failed"; return fit; }
	double tau_lns = 0, tau_b = 0;
	marginalTaus(ml, n, opt.tau_lns_min, 1.0, opt.tau_dB_min / kBScale, 3.0, tau_lns, tau_b);
	std::vector<double> v0, s0, v1, s1;

	// Pass 2: MAP with the empirical-Bayes prior widths.
	MapResult map = fitMap(p, tau_lns, tau_b, opt.n_threads);
	if (!map.ok) { fit.message = "regularised fit failed"; return fit; }
	centred(map, n, 0, v0, s0);
	centred(map, n, 1, v1, s1);
	for (int f = 0; f < n; f++) {
		fit.log_scale[f] = v0[f];
		fit.se_log_scale[f] = std::sqrt(s0[f]);
		fit.delta_B[f] = v1[f] * kBScale;
		fit.se_delta_B[f] = std::sqrt(s1[f]) * kBScale;
	}
	fit.tau_log_scale = tau_lns;
	fit.tau_delta_B = tau_b * kBScale;
	fit.chi2_fit = map.chi2;
	fit.dof = (int)p.nres() - (2 * n - 2);
	fit.residual_scale = std::sqrt(map.scale2);
	fit.iterations = ml.iterations + map.iterations;
	fit.ok = true;
	fit.message = "ok";
	return fit;
}

void applyWeights(std::vector<MultidimArray<fComplex> > &F, const std::vector<double> &doses,
                  double apix, const Fit &fit, int n_threads) {
	const int n_frames = F.size();
	if (n_frames == 0) return;
	const int nfx = XSIZE(F[0]), nfy = YSIZE(F[0]);
	const int nfy_half = nfy / 2;
	const double nfy2 = (double)nfy * nfy;
	const double nfx2 = (double)(nfx - 1) * (nfx - 1) * 4;
	#pragma omp parallel num_threads(n_threads)
	{
		std::vector<double> w(n_frames);
		#pragma omp for
		for (int y = 0; y < nfy; y++) {
			const int ly = y > nfy_half ? y - nfy : y;
			const double ly2 = (double)ly * ly / nfy2;
			for (int x = 0; x < nfx; x++) {
				const double dinv = std::sqrt(ly2 + (double)x * x / nfx2) / apix;
				double sum2 = 0;
				for (int f = 0; f < n_frames; f++) {
					w[f] = std::exp(logWeight(doses[f], dinv, fit.log_scale[f], fit.delta_B[f]));
					sum2 += w[f] * w[f];
				}
				const double norm = std::sqrt(sum2);
				for (int f = 0; f < n_frames; f++) {
					fComplex &v = DIRECT_A2D_ELEM(F[f], y, x);
					const float s = (float)(w[f] / norm);
					v.real *= s;
					v.imag *= s;
				}
			}
		}
	}
}

std::vector<double> normalisedWeights(const std::vector<double> &doses, const Fit &fit, double dinv) {
	const int n = doses.size();
	std::vector<double> w(n);
	double s2 = 0;
	for (int f = 0; f < n; f++) {
		w[f] = std::exp(logWeight(doses[f], dinv, fit.log_scale[f], fit.delta_B[f]));
		s2 += w[f] * w[f];
	}
	for (double &v : w) v /= std::sqrt(s2);
	return w;
}

void writeStar(const std::string &path, const ShellStats &st, const std::vector<double> &doses,
               const Fit &fit, bool pooled_fit_applied) {
	std::ofstream o(path);
	if (!o) throw std::runtime_error("empirical DW: cannot write " + path);
	o << std::setprecision(17);
	o << "# MotionCorr empirical dose-weighting statistics, format 1\n"
	  << "# a_f(k) = GG_f(k) * exp(lns_f) * exp(-dB_f k^2/4); weights normalised by sqrt(sum_f a_f^2)\n\n"
	  << "data_general\n\n"
	  << "_mcEmpDwNFrames " << st.n_frames << "\n"
	  << "_mcEmpDwNShells " << st.n_shells << "\n"
	  << "_mcEmpDwImageSizeX " << st.nx << "\n"
	  << "_mcEmpDwImageSizeY " << st.ny << "\n"
	  << "_mcEmpDwPixelSize " << st.apix << "\n"
	  << "_mcEmpDwStatsMovies " << st.n_movies << "\n"
	  << "_mcEmpDwFitOk " << (fit.ok ? 1 : 0) << "\n"
	  << "_mcEmpDwFitMessage \"" << fit.message << "\"\n"
	  << "_mcEmpDwFitMovies " << fit.n_movies << "\n"
	  << "_mcEmpDwPooledFitApplied " << (pooled_fit_applied ? 1 : 0) << "\n"
	  << "_mcEmpDwShellsUsed " << fit.n_shells_used << "\n"
	  << "_mcEmpDwTauLogScale " << fit.tau_log_scale << "\n"
	  << "_mcEmpDwTauDeltaB " << fit.tau_delta_B << "\n"
	  << "_mcEmpDwChi2GG " << fit.chi2_gg << "\n"
	  << "_mcEmpDwChi2Fit " << fit.chi2_fit << "\n"
	  << "_mcEmpDwDof " << fit.dof << "\n\n";
	const double probes[3] = {1.0 / 8.0, 1.0 / 4.0, 1.0 / 3.0};
	std::vector<std::vector<double> > we, wg;
	const Fit gg = identityFit(st.n_frames);
	for (double k : probes) { we.push_back(normalisedWeights(doses, fit, k)); wg.push_back(normalisedWeights(doses, gg, k)); }
	o << "data_frames\n\nloop_\n"
	  << "_mcEmpDwFrame #1\n_mcEmpDwDose #2\n_mcEmpDwLogScale #3\n_mcEmpDwLogScaleSE #4\n"
	  << "_mcEmpDwDeltaB #5\n_mcEmpDwDeltaBSE #6\n"
	  << "_mcEmpDwWeight8A #7\n_mcEmpDwWeightGG8A #8\n_mcEmpDwWeight4A #9\n_mcEmpDwWeightGG4A #10\n"
	  << "_mcEmpDwWeight3A #11\n_mcEmpDwWeightGG3A #12\n";
	for (int f = 0; f < st.n_frames; f++) {
		o << f + 1 << " " << doses[f] << " " << fit.log_scale[f] << " " << fit.se_log_scale[f] << " "
		  << fit.delta_B[f] << " " << fit.se_delta_B[f];
		for (int i = 0; i < 3; i++) o << " " << we[i][f] << " " << wg[i][f];
		o << "\n";
	}
	o << "\ndata_shells\n\nloop_\n_mcEmpDwShell #1\n_mcEmpDwShellCount #2\n_mcEmpDwShellKSum #3\n\n";
	for (int s = 0; s < st.n_shells; s++) o << s << " " << st.count[s] << " " << st.k_sum[s] << "\n";
	o << "\ndata_cross_power\n\nloop_\n_mcEmpDwFrame #1\n_mcEmpDwShell #2\n_mcEmpDwCrossPower #3\n_mcEmpDwCrossPowerVar #4\n";
	for (int f = 0; f < st.n_frames; f++)
		for (int s = 0; s < st.n_shells; s++)
			o << f + 1 << " " << s << " " << st.C[(size_t)f * st.n_shells + s] << " " << st.V[(size_t)f * st.n_shells + s] << "\n";
	if (!o) throw std::runtime_error("empirical DW: failed while writing " + path);
}

bool readStar(const std::string &path, ShellStats &st, std::vector<double> &doses, std::string &why) {
	std::ifstream in(path);
	if (!in) { why = "cannot open " + path; return false; }
	std::string line, block;
	int nf = -1, ns = -1, nx = 0, ny = 0, movies = 1;
	double apix = 0;
	std::vector<std::string> rows_frames, rows_shells, rows_cp;
	while (std::getline(in, line)) {
		if (line.empty() || line[0] == '#') continue;
		if (line.compare(0, 5, "data_") == 0) { block = line; continue; }
		if (line.compare(0, 5, "loop_") == 0 || line[0] == '_') {
			if (block == "data_general") {
				std::istringstream ss(line);
				std::string key, val;
				ss >> key >> val;
				if (key == "_mcEmpDwNFrames") nf = std::stoi(val);
				else if (key == "_mcEmpDwNShells") ns = std::stoi(val);
				else if (key == "_mcEmpDwImageSizeX") nx = std::stoi(val);
				else if (key == "_mcEmpDwImageSizeY") ny = std::stoi(val);
				else if (key == "_mcEmpDwPixelSize") apix = std::stod(val);
				else if (key == "_mcEmpDwStatsMovies") movies = std::stoi(val);
			}
			continue;
		}
		if (block == "data_frames") rows_frames.push_back(line);
		else if (block == "data_shells") rows_shells.push_back(line);
		else if (block == "data_cross_power") rows_cp.push_back(line);
	}
	if (nf <= 0 || ns <= 0 || apix <= 0) { why = "missing general fields in " + path; return false; }
	if ((int)rows_frames.size() != nf || (int)rows_shells.size() != ns || (int)rows_cp.size() != nf * ns) {
		why = "truncated tables in " + path;
		return false;
	}
	st.n_frames = nf; st.n_shells = ns; st.nx = nx; st.ny = ny; st.apix = apix; st.n_movies = movies;
	st.k_sum.assign(ns, 0.0); st.count.assign(ns, 0.0);
	st.C.assign((size_t)nf * ns, 0.0); st.V.assign((size_t)nf * ns, 0.0);
	doses.assign(nf, 0.0);
	for (const std::string &r : rows_frames) {
		std::istringstream ss(r);
		int f; double d;
		ss >> f >> d;
		if (!ss || f < 1 || f > nf) { why = "bad frame row in " + path; return false; }
		doses[f - 1] = d;
	}
	for (const std::string &r : rows_shells) {
		std::istringstream ss(r);
		int s; double c, k;
		ss >> s >> c >> k;
		if (!ss || s < 0 || s >= ns) { why = "bad shell row in " + path; return false; }
		st.count[s] = c; st.k_sum[s] = k;
	}
	for (const std::string &r : rows_cp) {
		std::istringstream ss(r);
		int f, s; double c, v;
		ss >> f >> s >> c >> v;
		if (!ss || f < 1 || f > nf || s < 0 || s >= ns) { why = "bad cross-power row in " + path; return false; }
		st.C[(size_t)(f - 1) * ns + s] = c;
		st.V[(size_t)(f - 1) * ns + s] = v;
	}
	return true;
}

} // namespace empdw
