"""Next-generation direct Fourier-domain likelihood motion correction prototype.

Architecture:
- Stage 0: Coarse-to-fine robust global capture (4x/2x pyramid + banded pairwise
  phase correlation + IRLS Huber + direct Fourier refinement).
- Stage 1: Data-derived cross-frame power spectrum, empirical SSNR, Fisher
  weights, high-pass filtering, and regularized fixed-pattern estimation.
- Stage 2: Direct coupled leave-one-out Fourier-domain likelihood optimization
  over low-rank relaxation-mode spatio-temporal displacement fields with exact
  analytic gradients, Fisher scoring, IRLS robustness, Empirical Bayes
  regularization, and Laplace Hessian uncertainty (B_mot map).
- Stage 3: Single-pass tiled Fourier-exact warping with blur-aware anisotropic
  BLUE/Wiener frame combination and temporal coverage mask.
"""

from .pipeline import MotionCorrConfig, MotionCorrResult, run_motion_correction

__all__ = ["MotionCorrConfig", "MotionCorrResult", "run_motion_correction"]
