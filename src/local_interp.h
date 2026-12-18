#ifndef MOTIONCORR_LOCAL_INTERP_H_
#define MOTIONCORR_LOCAL_INTERP_H_

// Keys (1981) cubic convolution with a = -0.5 (Catmull-Rom), shared by the CPU
// local warp and the CUDA kernel so both evaluate the same taps and weights.
// Weights for the four taps x0-1, x0, x0+1, x0+2 at fractional offset t in [0,1).
// They sum to 1 exactly in exact arithmetic and reproduce quadratics.

#ifdef __CUDACC__
#define MC_LOCAL_INTERP_HD __host__ __device__
#else
#define MC_LOCAL_INTERP_HD
#endif

MC_LOCAL_INTERP_HD inline void keysCubicWeights(double t, double w[4]) {
	const double t2 = t * t, t3 = t2 * t;
	w[0] = -0.5 * t3 + t2 - 0.5 * t;
	w[1] = 1.5 * t3 - 2.5 * t2 + 1.0;
	w[2] = -1.5 * t3 + 2.0 * t2 + 0.5 * t;
	w[3] = 0.5 * t3 - 0.5 * t2;
}

MC_LOCAL_INTERP_HD inline int localInterpClamp(int i, int n) {
	return i < 0 ? 0 : (i >= n ? n - 1 : i);
}

// Cubic sample of a row-major float image at (x0 + fx, y0 + fy). The caller has
// already applied the bilinear validity test (0 <= x0 <= nx-2, 0 <= y0 <= ny-2),
// so only the outer taps x0-1, x0+2 (and y) can leave the image; they are
// clamped per axis to the edge pixel.
MC_LOCAL_INTERP_HD inline double keysCubicSample(const float *img, int nx, int ny,
                                                 int x0, int y0, double fx, double fy) {
	double wx[4], wy[4];
	keysCubicWeights(fx, wx);
	keysCubicWeights(fy, wy);
	int xs[4], ys[4];
	for (int i = 0; i < 4; i++) {
		xs[i] = localInterpClamp(x0 - 1 + i, nx);
		ys[i] = localInterpClamp(y0 - 1 + i, ny);
	}
	double val = 0.0;
	for (int j = 0; j < 4; j++) {
		const float *row = img + (size_t)ys[j] * nx;
		const double r = wx[0] * row[xs[0]] + wx[1] * row[xs[1]] + wx[2] * row[xs[2]] + wx[3] * row[xs[3]];
		val += wy[j] * r;
	}
	return val;
}

#undef MC_LOCAL_INTERP_HD

#endif // MOTIONCORR_LOCAL_INTERP_H_
