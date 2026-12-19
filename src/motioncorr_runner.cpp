/***************************************************************************
 *
 * Author: "Sjors H.W. Scheres"
 * MRC Laboratory of Molecular Biology
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * This complete copyright notice must be included in any revised version of the
 * source code. Additional authorship citations may be added, but existing
 * author citations must be preserved.
 ***************************************************************************/
#include <omp.h>
#include <cmath>
#include <exception>
#include <limits>
#include <climits>
#include <cctype>
#include <stdexcept>
#include <thread>
#include <unistd.h>
#include <fcntl.h>
#include <filesystem>
#include <set>
#include <atomic>
#include <sstream>
#include <cstdio>
#include <memory>
#include "src/motion_engine_v2.h"

// Process-wide, so a generation minted by one runner can never collide with a
// generation minted by another runner on the same worker thread. Starts at 1;
// 0 is reserved for "no identity resolved".
static std::atomic<unsigned long long> s_global_gain_generation{1};

#include "src/motioncorr_runner.h"
#include "src/ccf_peak.h"
#include "src/local_interp.h"
#include "src/warp_floor.h"
#include "src/cpu_dose_symmetry_mode.h"
#include "src/native_movie_staging.h"
#include "src/defect_neighbours.h"
#ifdef _CUDA_ENABLED
#include "src/acc/cuda/cuda_mem_utils.h"
#include "src/acc/cuda/cuda_alignpatch.h"
#include "src/acc/cuda/cuda_realspace_dw.h"
#include "src/acc/cuda/cuda_fft_prep.h"
#include "src/acc/cuda/cuda_error_class.h"
#include "src/acc/cuda/cuda_failure_state.h"
#include "src/acc/cuda/cuda_scoped_resources.h"
// REPORT_ERROR_STR expands to a std::stringstream, and this file's only use of it is
// in the CUDA-guarded patch block below. Keeping the include inside the guard too
// preserves the invariant that a CPU-only build sees no change from this port except
// a friend declaration that emits no code. Measured on cpu64: base and port produce
// identical MRC pixels, STAR and EPS; only a wall-time line differs.
#include <sstream>
#include <cstdio>
#include <memory>
#elif _HIP_ENABLED
#include "src/acc/hip/hip_mem_utils.h"
#endif
#include "src/micrograph_model.h"
#include "src/matrix2d.h"
#include "src/matrix1d.h"
#include <src/jaz/single_particle/img_proc/image_op.h>
#include <src/jaz/single_particle/new_ft.h>
#include "src/funcs.h"
#include "src/renderEER.h"
#include "src/stage_profile.h"
#include "src/frame_buffer_pool.h"

//#define TIMING
#ifdef TIMING
	#define RCTIC(label) (MCtimer.tic(label))
	#define RCTOC(label) (MCtimer.toc(label))

	Timer MCtimer;
	int TIMING_READ_GAIN = MCtimer.setNew("read gain");
	int TIMING_READ_MOVIE = MCtimer.setNew("read movie");
	int TIMING_GAIN_AND_SUM = MCtimer.setNew("apply gain and initial sum");
	int TIMING_DETECT_HOT = MCtimer.setNew("detect hot pixels");
	int TIMING_FIX_DEFECT = MCtimer.setNew("fix defects");
	int TIMING_GLOBAL_FFT = MCtimer.setNew("global FFT");
	int TIMING_POWER_SPECTRUM = MCtimer.setNew("power spectrum");
	int TIMING_POWER_SPECTRUM_SUM = MCtimer.setNew("power - sum");
	int TIMING_POWER_SPECTRUM_SQUARE = MCtimer.setNew("power - square");
	int TIMING_POWER_SPECTRUM_CROP = MCtimer.setNew("power - crop");
	int TIMING_POWER_SPECTRUM_RESIZE = MCtimer.setNew("power - resize");
	int TIMING_GLOBAL_ALIGNMENT = MCtimer.setNew("global alignment");
	int TIMING_GLOBAL_IFFT = MCtimer.setNew("global iFFT");
	int TIMING_PREP_PATCH = MCtimer.setNew("prepare patch");
	int TIMING_CLIP_PATCH = MCtimer.setNew("prep patch - clip (in thread)");
	int TIMING_PATCH_FFT = MCtimer.setNew("prep patch - FFT (in thread)");
	int TIMING_PATCH_ALIGN = MCtimer.setNew("patch alignment");
	int TIMING_PREP_WEIGHT = MCtimer.setNew("align - prep weight");
	int TIMING_MAKE_REF = MCtimer.setNew("align - make reference");
	int TIMING_CCF_CALC = MCtimer.setNew("align - calc CCF (in thread)");
	int TIMING_CCF_IFFT = MCtimer.setNew("align - iFFT CCF (in thread)");
	int TIMING_CCF_FIND_MAX = MCtimer.setNew("align - argmax CCF (in thread)");
	int TIMING_FOURIER_SHIFT = MCtimer.setNew("align - shift in Fourier space");
	int TIMING_FIT_POLYNOMIAL = MCtimer.setNew("fit polynomial");
	int TIMING_DOSE_WEIGHTING = MCtimer.setNew("dose weighting");
	int TIMING_DW_WEIGHT = MCtimer.setNew("dw - calc weight");
	int TIMING_DW_IFFT = MCtimer.setNew("dw - iFFT");
	int TIMING_REAL_SPACE_INTERPOLATION = MCtimer.setNew("real space interpolation");
	int TIMING_BINNING = MCtimer.setNew("binning");
	int TIMING_WRITE_RESULT = MCtimer.setNew("write corrected image");
	int TIMING_SAVE_MODEL_PLOT = MCtimer.setNew("write star and shift plot");
	int TIMING_LOGFILE_PDF = MCtimer.setNew("joint star and logfile pdf");
	// Measurement-only decomposition of the output stage.
	int TIMING_W_OPEN = MCtimer.setNew("out - mrc open");
	int TIMING_W_STATS = MCtimer.setNew("out - mrc stats");
	int TIMING_W_HEADER = MCtimer.setNew("out - mrc header");
	int TIMING_W_PAYLOAD = MCtimer.setNew("out - mrc payload");
	int TIMING_W_CLOSE = MCtimer.setNew("out - mrc close");
	int TIMING_W_SCAN = MCtimer.setNew("out - joint star scan");
	int TIMING_W_HISTEPS = MCtimer.setNew("out - joint hist eps");
	int TIMING_W_GS_HEADER = MCtimer.setNew("out - gs header+batch");
	int TIMING_W_GS_BATCH = MCtimer.setNew("out - gs batch.pdf (inner)");
	int TIMING_W_GS_ALLB = MCtimer.setNew("out - gs all_batches.pdf");
	int TIMING_W_GS_LOGFILE = MCtimer.setNew("out - gs logfile.pdf");
//	int TIMING_ = MCtimer.setNew("");

#else
	// Without TIMING, the same markers become nested --profile sub-stages
	// (docs/stage_profile.md). Each costs one branch when profiling is off.
	// #label is "TIMING_<NAME>"; skip the fixed prefix by address, not by arithmetic on the literal.
	#define RCTIC(label) do { if (StageProfile::instance().enabled()) StageProfile::instance().push(&(#label)[sizeof("TIMING_") - 1]); } while (0)
	#define RCTOC(label) do { if (StageProfile::instance().enabled()) StageProfile::instance().pop(); } while (0)
#endif

void MotioncorrRunner::read(int argc, char **argv, int rank)
{
	parser.setCommandLine(argc, argv);
	int gen_section = parser.addSection("General options");
	fn_in = parser.getOption("--i", "STAR file with all input micrographs, the tomography tilt series, or a Linux wildcard with all micrographs to operate on");
	fn_out = parser.getOption("--o", "Name for the output directory", "MotionCorr");
	do_skip_logfile = parser.checkOption("--skip_logfile", "Skip generation of tracks-part of the logfile.pdf");
	do_skip_report_pdf = parser.checkOption("--skip_report_pdf", "Write the dataset STAR file but no logfile.pdf (for parallel workers whose report is built by a later --aggregate_only run)");
	n_threads = textToInteger(parser.getOption("--j", "Number of threads per movie (= process)", "1"));
	max_io_threads = textToInteger(parser.getOption("--max_io_threads", "Limit the number of IO threads.", "-1"));
	fn_profile = parser.getOption("--profile", "Write a per-movie, per-stage wall/CPU/page-fault profile to this JSON-lines file (docs/stage_profile.md). Diagnostic; products are unchanged.", "");
	const std::string device_timing_arg = parser.getOption("--profile_device_timing", "With --profile: 1 (default) also times CUDA steps with events, which adds host waits; 0 records the stage profile and NVTX ranges with production device synchronisation.", "1");
	sync_output = parser.checkOption("--sync_output", "Write output products on the main thread instead of a background writer thread (same products, same order).");
	const std::string ingest_arg = parser.getOption("--ingest", "Movie ingest path: auto (default), nvcomp, compact or float. Anything but auto fails a movie that cannot use that path, instead of silently using another.", "auto");
	fn_ingest_witness = parser.getOption("--ingest_witness", "Append one \"movie path\" line per movie to this file. Diagnostic; writes nothing when unset.", "");
	if      (ingest_arg == "auto")    ingest_mode = INGEST_AUTO;
	else if (ingest_arg == "nvcomp")  ingest_mode = INGEST_NVCOMP;
	else if (ingest_arg == "compact") ingest_mode = INGEST_COMPACT;
	else if (ingest_arg == "float")   ingest_mode = INGEST_FLOAT;
	else REPORT_ERROR("--ingest must be one of: auto, nvcomp, compact, float. Got: " + ingest_arg);
	aggregate_only = parser.checkOption("--aggregate_only", "Regenerate the full dataset STAR/report from complete per-movie outputs; never process or rewrite a movie.");
	continue_old = parser.checkOption("--only_do_unfinished", "Only run motion correction for those micrographs for which there is not yet an output micrograph.");
	do_at_most = textToInteger(parser.getOption("--do_at_most", "Only process at most this number of (unprocessed) micrographs.", "-1"));
	grouping_for_ps = textToInteger(parser.getOption("--grouping_for_ps", "Group this number of frames and write summed power spectrum. -1 == do not write", "-1"));
	ps_size = textToInteger(parser.getOption("--ps_size", "Output size of power spectrum", "512"));
	if (ps_size % 2 != 0) REPORT_ERROR("--ps_size must be an even number.");
	first_frame_sum =  textToInteger(parser.getOption("--first_frame_sum", "First movie frame used in output sum (start at 1)", "1"));
	if (first_frame_sum < 1) first_frame_sum = 1;
	last_frame_sum =  textToInteger(parser.getOption("--last_frame_sum", "Last movie frame used in output sum (0 or negative: use all)", "-1"));
	expected_frames = textToInteger(parser.getOption("--expected_frames", "Expected decoded frames per movie (-1: unchecked; per-movie STAR count overrides this fallback)", "-1"));
	if (expected_frames != -1 && expected_frames <= 0)
		REPORT_ERROR("--expected_frames must be positive or -1 (unchecked).");
	eer_grouping = textToInteger(parser.getOption("--eer_grouping", "EER grouping", "40"));
	eer_upsampling = textToInteger(parser.getOption("--eer_upsampling", "EER upsampling (1 = physical or 2 = 2x super-resolution)", "1"));

	int motioncor2_section = parser.addSection("MOTIONCOR2 options");
	do_motioncor2 = parser.checkOption("--use_motioncor2", "Use Shawn Zheng's MOTIONCOR2.");
	fn_motioncor2_exe = parser.getOption("--motioncor2_exe","Location of MOTIONCOR2 executable (or through RELION_MOTIONCOR2_EXECUTABLE environment variable)","");
	bin_factor =  textToFloat(parser.getOption("--bin_factor", "Binning factor (can be non-integer)", "1"));
	bfactor =  textToFloat(parser.getOption("--bfactor", "B-factor (in pix^2) that will be used inside MOTIONCOR2", "150"));
	fn_gain_reference = parser.getOption("--gainref","Location of MRC file with the gain reference to be applied","");
	gain_rotation = textToInteger(parser.getOption("--gain_rot", "Rotate the gain clockwise by 0, 1, 2 or 3 quarter turns before flipping. EER .gain uses detector rows (TIFF file order), other gains use RELION image coordinates.", "0"));
	gain_flip = textToInteger(parser.getOption("--gain_flip", "Flip the gain reference. This is same as MotionCor2's FlipGain. 0, 1 (flip Y == upside down) or 2 (flip X == left to right)", "0"));
	patch_x = textToInteger(parser.getOption("--patch_x", "Patching in X-direction for MOTIONCOR2", "1"));
	patch_y = textToInteger(parser.getOption("--patch_y", "Patching in Y-direction for MOTIONCOR2", "1"));
	group = textToInteger(parser.getOption("--group_frames", "Average together this many frames before calculating the beam-induced shifts", "1"));
	fn_defect = parser.getOption("--defect_file","Location of a MOTIONCOR2-style detector defect file or a defect map (1 means bad). A .txt defect file holds whitespace-separated integer quadruples (x y w h), conventionally one rectangle per line; comments, headers and a UTF-8 BOM are not supported. Blank lines are ignored, an empty file masks nothing, rectangles with width or height <= 0 are skipped, and rectangles are clipped to the image.", "");
	fn_archive = parser.getOption("--archive","Location of the directory for archiving movies in 4-byte MRC format","");
 	even_odd_split = parser.checkOption("--even_odd_split", "Generate two images summed from odd and even movie frames. Later used for denoising in tomography.");
	fn_other_motioncor2_args = parser.getOption("--other_motioncor2_args", "Additional arguments to MOTIONCOR2", "");
	gpu_ids = parser.getOption("--gpu", "Device ids. --use_motioncor2 passes the MotionCor2 list syntax through (e.g 0:1:2:3); --use_own accepts one id or, on Linux CUDA builds, a colon-separated list for STAR datasets (e.g. 0:1)", "");

	int doseweight_section = parser.addSection("Dose-weighting options");
	do_dose_weighting = parser.checkOption("--dose_weighting", "Use dose-weighting scheme");
	angpix = textToFloat(parser.getOption("--angpix", "Pixel size in Angstroms", "-1"));
	voltage = textToFloat(parser.getOption("--voltage","Voltage (in kV) for dose-weighting", "-1"));
	dose_per_frame = textToFloat(parser.getOption("--dose_per_frame", "Electron dose (in electrons/A2/frame) for dose-weighting", "1"));
	pre_exposure = textToFloat(parser.getOption("--preexposure", "Pre-exposure (in electrons/A2) for dose-weighting", "0"));

	parser.addSection("Own motion correction options");
	do_own = parser.checkOption("--use_own", "Use our own implementation of motion correction");
	if (do_own && gpu_ids.find(':') != std::string::npos && !fn_profile.empty())
		REPORT_ERROR("--profile cannot be shared by multiple GPU workers");
	// Opened here so an unwritable path fails before any processing.
	StageProfile::instance().enable(fn_profile);
	{
		// Without device timing the profile keeps its stage records and NVTX
		// ranges but the CUDA code takes its production shape: no per-step
		// event waits, so a trace's synchronisation counts match an unprofiled run.
		if (device_timing_arg != "0" && device_timing_arg != "1")
			REPORT_ERROR("--profile_device_timing must be 0 or 1. Got: " + device_timing_arg);
		if (StageProfile::instance().enabled()) {
			StageProfile::instance().setDeviceTiming(device_timing_arg == "1");
			StageProfile::instance().setNote("device_timing", device_timing_arg == "1" ? "on" : "off");
		}
	}
	write_float16  = parser.checkOption("--float16", "Write in half-precision 16 bit floating point numbers (MRC mode 12), instead of 32 bit (MRC mode 0).");
	skip_defect = parser.checkOption("--skip_defect", "Skip hot pixel detection");
	random_seed = textToInteger(parser.getOption("--seed", "Random seed for defect correction (default: 1 for reproducible runs)", "1"));
	save_noDW = parser.checkOption("--save_noDW", "Save aligned but non dose weighted micrograph");
	max_iter = textToInteger(parser.getOption("--max_iter", "Maximum number of iterations for alignment. Only valid with --use_own", "5"));
	if (max_iter != 5 && !do_own)
		REPORT_ERROR("--max_iter is valid only with --do_own");
	interpolate_shifts = parser.checkOption("--interpolate_shifts", "(EXPERIMENTAL) Interpolate shifts");
	const std::string engine_arg = parser.getOption("--motion_engine", "Motion estimation engine for --use_own: v1 (default, RELION-compatible) or v2 (isotropic CCF, large-drift capture, per-axis border clamping, cubic warp default)", "v1");
	if (engine_arg == "v1") motion_engine = MotionEngineV2::ENGINE_V1;
	else if (engine_arg == "v2") motion_engine = MotionEngineV2::ENGINE_V2;
	else REPORT_ERROR("--motion_engine must be v1 or v2. Got: " + engine_arg);
	{
		const std::string interp_arg = parser.getOption("--local_interp", "Real-space interpolation for local motion: bilinear (v1 default), cubic (Keys a=-0.5; v2 default)", "auto");
		if (interp_arg == "auto") local_interp_cubic = (motion_engine == MotionEngineV2::ENGINE_V2);
		else if (interp_arg == "bilinear") local_interp_cubic = false;
		else if (interp_arg == "cubic") local_interp_cubic = true;
		else REPORT_ERROR("--local_interp must be auto, bilinear or cubic. Got: " + interp_arg);
	}
	const std::string v2_fit_arg = parser.getOption("--v2_fit_mode", "With --motion_engine v2: local polynomial solver (ols [default], b2_ols, or huber)", "");
	if (v2_fit_arg.empty()) {
		v2_fit_mode = MotionEngineV2::FIT_OLS;
	} else {
		if (motion_engine != MotionEngineV2::ENGINE_V2)
			REPORT_ERROR("--v2_fit_mode requires --motion_engine v2.");
		if (v2_fit_arg == "ols") v2_fit_mode = MotionEngineV2::FIT_OLS;
		else if (v2_fit_arg == "b2_ols") v2_fit_mode = MotionEngineV2::FIT_B2_OLS;
		else if (v2_fit_arg == "huber") v2_fit_mode = MotionEngineV2::FIT_HUBER;
		else REPORT_ERROR("--v2_fit_mode must be ols, b2_ols or huber. Got: " + v2_fit_arg);
	}
	do_blur_weighting = parser.checkOption("--blur_weighting", "Multiply Grant-Grigorieff dose weights by directional intra-frame motion-blur sinc transfer (requires --use_own --dose_weighting)");
	const std::string blur_sign_arg = parser.getOption("--blur_sign_mode", "With --blur_weighting: positive (default, clamp sinc >= 0) or signed (allow phase inversion past first zero)", "positive");
	if (blur_sign_arg == "positive") blur_signed = false;
	else if (blur_sign_arg == "signed") blur_signed = true;
	else REPORT_ERROR("--blur_sign_mode must be positive or signed. Got: " + blur_sign_arg);
	const std::string patch_win_arg = parser.getOption("--v2_patch_window", "With --motion_engine v2: local patch edge window (none [default] or tukey [alpha=0.1])", "none");
	if (patch_win_arg == "none") v2_tukey_window = false;
	else if (patch_win_arg == "tukey") v2_tukey_window = true;
	else REPORT_ERROR("--v2_patch_window must be none or tukey. Got: " + patch_win_arg);
	ccf_downsample = textToFloat(parser.getOption("--ccf_downsample", "(EXPERT) Downsampling rate of CC map. default = 0 = automatic based on B factor", "0"));
	if (parser.checkOption("--early_binning", "Do binning before alignment to reduce memory usage. This might dampen signal near Nyquist. (ON by default)"))
		std::cerr << "Since RELION 3.1, --early_binning is on by default. Use --no_early_binning to disable it." << std::endl;

	early_binning = !parser.checkOption("--no_early_binning", "Disable --early_binning");
	if (fabs(bin_factor - 1) < 0.01)
		early_binning = false;

	if ((!do_motioncor2 && !do_own) || (do_motioncor2 && do_own))
		REPORT_ERROR("You have to choose either UCSF MotionCor2 or RELION's own implementation.");
	if (write_float16 && do_motioncor2)
		REPORT_ERROR("UCSF MotionCor2 cannot write in float16.");
	if (write_float16 && grouping_for_ps <= 0)
		REPORT_ERROR("When writing in float16, you have to write power spectra for CTFFIND.");

	dose_motionstats_cutoff = textToFloat(parser.getOption("--dose_motionstats_cutoff", "Electron dose (in electrons/A2) at which to distinguish early/late global accumulated motion in output statistics", "4."));
	if (ccf_downsample > 1) REPORT_ERROR("--ccf_downsample cannot exceed 1.");
	if (skip_defect && !do_own) REPORT_ERROR("--skip_decet is valid only for --use_own");
	if (group <= 0) REPORT_ERROR("--group_frames must be positive.");
	// The alignment window is exp(-2 B d^2) with a cut-off sqrt(-log(1e-8) / (2 B)): B <= 0
	// divides by zero or takes the square root of a negative number.
	if (do_own && !(std::isfinite(bfactor) && bfactor > 0))
		REPORT_ERROR("--bfactor must be positive and finite.");
	if (eer_grouping <= 0) REPORT_ERROR("--eer_grouping must be positive.");
	if (n_threads <= 0) REPORT_ERROR("--j must be positive.");
	if (max_io_threads == 0 || max_io_threads < -1)
		REPORT_ERROR("--max_io_threads must be positive or -1 (no limit).");
	if (ingest_mode != INGEST_AUTO && !do_own)
		REPORT_ERROR("--ingest is valid only for --use_own.");
	if (motion_engine != MotionEngineV2::ENGINE_V1 && !do_own)
		REPORT_ERROR("--motion_engine v2 is valid only with --use_own.");
	if (do_blur_weighting && (!do_own || !do_dose_weighting || motion_engine != MotionEngineV2::ENGINE_V2))
		REPORT_ERROR("--blur_weighting requires --use_own, --dose_weighting, and --motion_engine v2.");
	if (v2_tukey_window && motion_engine != MotionEngineV2::ENGINE_V2)
		REPORT_ERROR("--v2_patch_window tukey requires --motion_engine v2.");
	if (local_interp_cubic && !do_own)
		REPORT_ERROR("--local_interp cubic is valid only with --use_own.");
	// Refuse here, not per movie: on a build without the backend the per-movie
	// guard below is inside #ifdef _CUDA_ENABLED and would never be compiled, so
	// the flag would be accepted and ignored -- the same silent no-op IOParser
	// gives an unrecognised flag, which is exactly what a pinned --ingest exists
	// to rule out.
#ifndef _CUDA_ENABLED
	if (ingest_mode == INGEST_NVCOMP || ingest_mode == INGEST_COMPACT)
		REPORT_ERROR("--ingest nvcomp and --ingest compact need a CUDA build; this binary has none.");
#else
#ifndef _NVCOMP_ENABLED
	if (ingest_mode == INGEST_NVCOMP)
		REPORT_ERROR("--ingest nvcomp needs a build configured with USE_NVCOMP=ON; this one is not.");
#endif
#endif
	// Initialise verb for non-parallel execution
	verb = 1;

	// Check for errors in the command-line option
	if (parser.checkForErrors())
		REPORT_ERROR("Errors encountered on the command line (see above), exiting...");
}

void MotioncorrRunner::usage()
{
	parser.writeUsage(std::cout);
}

void MotioncorrRunner::initialise()
{
	if (fn_defect.getExtension() == "txt" && detectSerialEMDefectText(fn_defect))
	{
		std::cerr << "ERROR: The defect file seems to be a SerialEM's defect file. This format is different from the MotionCor2's format (x y w h)." << std::endl;
		std::cerr << "       You can convert it to a defect map by IMOD utilities e.g. \"clip defect -D defect.txt -f tif movie.mrc defect_map.tif\"." << std::endl;
		std::cerr << "       See explanations in the SerialEM manual." << std::endl;
		REPORT_ERROR("The defect file is in the SerialEM format, not MotionCor2's format (x y w h). See above for details.");
	}

	if (do_motioncor2)
	{
		// Get the MOTIONCOR2 executable
		if (fn_motioncor2_exe == "")
		{
			char * penv;
			penv = getenv ("RELION_MOTIONCOR2_EXECUTABLE");
			if (penv!= NULL)
				fn_motioncor2_exe = (std::string)penv;
			else
				REPORT_ERROR("ERROR: You have to specify the path to MotionCor2 as --motioncor2_exe or the RELION_MOTIONCOR2_EXECUTABLE variable");
		}

		if (fn_other_motioncor2_args.contains("RotGain") || fn_other_motioncor2_args.contains("FlipGain"))
		{
			REPORT_ERROR("You supplied -RotGain and/or -FlipGain to MotionCor2. Please use --gain_rot and--gain_flip instead.");
		}

		if (grouping_for_ps > 0)
		{
			REPORT_ERROR("Save sum of power spectra (--grouping_for_ps) is not available with UCSF MotionCor2.");
		}

		if (verb > 0 && fn_other_motioncor2_args.contains("Mag"))
		{
			std::cerr << "WARNING: You are applying anisotropic magnification correction (-Mag) in MotionCor2." << std::endl;
			std::cerr << "WARNING: The current version of Bayesian Polishing does not support anisotropic magnification correction." << std::endl;
			std::cerr << "WARNING: Thus, particles will revert to an un-corrected state when you run Bayesian Polishing." << std::endl;
		}
	}
	else if (do_own)
	{

		if (patch_x <= 0 || patch_y <= 0) {
			REPORT_ERROR("The number of patches must be a positive integer.");
		}
		if (patch_x == 2 || patch_y == 2) {
			// If patch_x == patch_y == 1, the user actually wants global alignment alone, so do not warn.
			std::cerr << "The number of patches is too small (<= 2). Patch based alignment will be skipped." << std::endl;
		}
	}
	else
	{
		REPORT_ERROR(" ERROR: You have to specify which programme to use through either --use_motioncor2 or --use_own");
	}

	if (!fn_in.isStarFile() && angpix < 0)
	{
		REPORT_ERROR("ERROR: when not providing an input STAR file, it is mandatory to provide the pixel size in Angstroms through --angpix.");
	}
	if (!fn_in.isStarFile() && voltage < 0.)
	{
		REPORT_ERROR("ERROR: when not providing an input STAR file, it is mandatory to provide the voltage in kV through --voltage.");
	}

	use_gpu = false;
	gpu_id = 0;
#if defined _CUDA_ENABLED || defined _HIP_ENABLED
	if (do_motioncor2)
	{
		if (gpu_ids.length() > 0)
			untangleDeviceIDs(gpu_ids, allThreadIDs);
		else if (verb>0)
			std::cout << "gpu-ids not specified, threads will automatically be mapped to devices (incrementally)."<< std::endl;
		HANDLE_ERROR(accGPUGetDeviceCount(&devCount));
	}
#endif
	if (do_own && gpu_ids.length() > 0)
	{
		// The device-list syntax is validated the same way in every build, so a CPU-only
		// build rejects an unsupported list for the reason it is unsupported instead of
		// reporting only the missing CUDA support.
		//
		// untangleDeviceIDs() consumes the string it is handed up to the last ':'
		// (src/args.cpp:437-443), so "0:1:2:3" comes back as "3". Parse a copy: gpu_ids
		// must still hold what the user typed when the error below quotes it.
		std::string gpu_ids_to_parse = gpu_ids;
		untangleDeviceIDs(gpu_ids_to_parse, allThreadIDs);

		// --use_own processes one movie at a time in one process with one CUDA context, and
		// the device-scoped state it relies on (src/acc/cuda/cuda_fft_prep.cu) is process
		// global, so a device list is not merely unimplemented here. Silently honouring the
		// first entry would report a multi-device run that never happened.
		size_t n_requested = 0;
		for (size_t irank = 0; irank < allThreadIDs.size(); irank++)
			n_requested += allThreadIDs[irank].size();
		if (allThreadIDs.size() != 1 || n_requested != 1)
		{
			REPORT_ERROR("ERROR: --gpu " + gpu_ids + " requests " + integerToString((int)n_requested) +
			             " device entries. Each native worker accepts one ordinal. "
			             "For a STAR dataset on Linux CUDA builds use --gpu 0:1");
		}

		const std::string &requested_id = allThreadIDs[0][0];
		if (requested_id.empty() || requested_id.find_first_not_of("0123456789") != std::string::npos)
		{
			REPORT_ERROR("ERROR: --gpu " + gpu_ids + " is not a non-negative device id. --use_own expects a "
			             "single integer, e.g. --gpu 0.");
		}

		// sscanf("%d") in textToInteger can wrap oversized digit strings to a
		// different valid device. Bound each step before multiplying or adding,
		// and reject before querying CUDA (also in a CPU-only build).
		int parsed_gpu_id = 0;
		for (char ch : requested_id)
		{
			const int digit = ch - '0';
			if (parsed_gpu_id > (INT_MAX - digit) / 10)
			{
				REPORT_ERROR("ERROR: --gpu " + gpu_ids + " is outside the supported device id range [0, " +
				             integerToString(INT_MAX) + "].");
			}
			parsed_gpu_id = parsed_gpu_id * 10 + digit;
		}

#if defined _CUDA_ENABLED
		gpu_id = parsed_gpu_id;
		HANDLE_ERROR(accGPUGetDeviceCount(&devCount));
		if (gpu_id >= devCount || gpu_id < 0) {
			REPORT_ERROR("Invalid GPU device ID " + integerToString(gpu_id) + ". Found " + integerToString(devCount) + " CUDA device(s).");
		}
		use_gpu = true;
		if (verb > 0)
			std::cout << "Using CUDA acceleration on GPU device " << gpu_id << " for global alignment." << std::endl;
#else
		REPORT_ERROR("ERROR: --gpu was specified with --use_own, but MotionCorr was built without CUDA support (-DCUDA=ON).");
#endif
	}

	// Set up which micrograph movies to process
    is_tomo = false;
	if (fn_in.isStarFile())
	{
        MetaDataTable MDin;

        // Check if this is a TomographyExperiment starfile, and if so, unpack into one large metadatatable
        if (tomogramSet.read(fn_in, 1))
        {
            is_tomo = true;
            tomogramSet.generateSingleMetaDataTable(MDin, obsModel);
        }
        else
        {
            ObservationModel::loadSafely(fn_in, obsModel, MDin, "movies", verb);
        }
        if (MDin.numberOfObjects() == 0)
        {
            REPORT_ERROR("ERROR: no input movies to work on.");
        }

        if (MDin.numberOfObjects() > 0 && !MDin.containsLabel(EMDL_MICROGRAPH_MOVIE_NAME))
			REPORT_ERROR("The input STAR file does not contain the rlnMicrographMovieName column. Are you sure you imported files as movies, not single frame images?");

		fn_micrographs.clear();
        pre_exposure_micrographs.clear();
        expected_frames_micrographs.clear();
		optics_group_micrographs.clear();
		FOR_ALL_OBJECTS_IN_METADATA_TABLE(MDin)
		{
			FileName fn_mic;
			MDin.getValue(EMDL_MICROGRAPH_MOVIE_NAME, fn_mic);
			fn_micrographs.push_back(fn_mic);

			int optics_group;
			MDin.getValue(EMDL_IMAGE_OPTICS_GROUP, optics_group);
			optics_group_micrographs.push_back(optics_group);

            RFLOAT my_pre_exposure;
            if (MDin.getValue(EMDL_MICROGRAPH_PRE_EXPOSURE, my_pre_exposure))
            {
                pre_exposure_micrographs.push_back(my_pre_exposure);
            }
            else
            {
                pre_exposure_micrographs.push_back(0.0);
            }

            // Frame indices (rlnMicrographFrameNumber) are not total counts.
            int row_count = -1;
            for (EMDLabel label : {EMDL_PARTICLE_NR_FRAMES, EMDL_TOMO_TILT_MOVIE_FRAMECOUNT})
            {
                int count;
                if (!MDin.getValue(label, count)) continue;
                if (count <= 0)
                    REPORT_ERROR("Movie " + fn_mic + ": STAR expected frame count must be positive.");
                if (row_count > 0 && row_count != count)
                    REPORT_ERROR("Movie " + fn_mic + ": conflicting STAR expected frame counts.");
                row_count = count;
            }
            // TomogramSet assigns one optics group per original global row.
            if (row_count == -1 && is_tomo)
            {
                int count;
                if (tomogramSet.globalTable.getValue(EMDL_TOMO_TILT_MOVIE_FRAMECOUNT, count, optics_group - 1))
                {
                    if (count <= 0)
                        REPORT_ERROR("Movie " + fn_mic + ": global STAR expected frame count must be positive.");
                    row_count = count;
                }
            }
            expected_frames_micrographs.push_back(row_count > 0 ? row_count : expected_frames);

		}
	}
	else
	{
		fn_in.globFiles(fn_micrographs);
		optics_group_micrographs.resize(fn_micrographs.size(), 1);
		pre_exposure_micrographs.resize(fn_micrographs.size(), 0.0);
		expected_frames_micrographs.resize(fn_micrographs.size(), expected_frames);
		obsModel.opticsMdt.clear();
		obsModel.opticsMdt.addObject();
		obsModel.opticsMdt.setValue(EMDL_IMAGE_OPTICS_GROUP, 1);
	}

	// Make sure obsModel.opticsMdt has all the necessary information
	if (!obsModel.opticsMdt.containsLabel(EMDL_CTF_VOLTAGE))
	{
		if (voltage < 0.)
		{
			REPORT_ERROR("ERROR: the input STAR file does not contain the acceleration voltage, and no voltage is given through --voltage.");
		}
		FOR_ALL_OBJECTS_IN_METADATA_TABLE(obsModel.opticsMdt)
		{
			obsModel.opticsMdt.setValue(EMDL_CTF_VOLTAGE, voltage);
		}
	}
	if (!obsModel.opticsMdt.containsLabel(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE))
	{
		if (angpix < 0.)
		{
			REPORT_ERROR("ERROR: the input STAR file does not contain the pixel size, and no pixel size is given through --angpix.");
		}
		FOR_ALL_OBJECTS_IN_METADATA_TABLE(obsModel.opticsMdt)
		{
			obsModel.opticsMdt.setValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, angpix);
		}
	}

	// Make sure fn_out ends with a slash
	if (fn_out[fn_out.length() - 1] != '/')
		fn_out += "/";

	// First backup the given list of all micrographs
	std::vector<int> expected_frames_given_all = expected_frames_micrographs;
	std::vector<int> optics_group_given_all = optics_group_micrographs;
	std::vector<RFLOAT> pre_exposure_given_all = pre_exposure_micrographs;
	std::vector<FileName> fn_mic_given_all = fn_micrographs;
	// This list contains those for the output STAR & PDF files
	fn_ori_micrographs.clear();
	optics_group_ori_micrographs.clear();
	pre_exposure_ori_micrographs.clear();
	// These are micrographs to be processed
	expected_frames_micrographs.clear();
	fn_micrographs.clear();
	optics_group_micrographs.clear();
	pre_exposure_micrographs.clear();

	if (aggregate_only)
	{
		if (do_at_most >= 0) REPORT_ERROR("--aggregate_only cannot be combined with --do_at_most.");
		if (do_skip_report_pdf) REPORT_ERROR("--aggregate_only cannot be combined with --skip_report_pdf.");
		if (fn_mic_given_all.empty()) REPORT_ERROR("--aggregate_only requires at least one movie.");
		// Complete the entire preflight before publishing anything. A missing movie
		// is an error, not permission to compute it as ordinary resume would do.
		for (size_t i = 0; i < fn_mic_given_all.size(); ++i)
		{
			if (!isMovieComplete(fn_mic_given_all[i], expected_frames_given_all[i]))
				REPORT_ERROR("Aggregate-only incomplete movie: " + fn_mic_given_all[i]);
			requireAggregateGeometry(fn_mic_given_all[i], optics_group_given_all[i]);
			if (!do_skip_logfile)
			{
				const FileName plot = fn_out + fn_mic_given_all[i].withoutExtension() + "_shifts.eps";
				std::ifstream in(plot.c_str(), std::ios::binary | std::ios::ate);
				if (!in || in.tellg() <= 0) REPORT_ERROR("Aggregate-only missing movie report: " + plot);
			}
		}
		continue_old = true;
	}

	bool warned = false;

	for (long int imic = 0; imic < fn_mic_given_all.size(); imic++)
	{
		bool ignore_this = false;
		bool process_this = true;

		if (continue_old && isMovieComplete(fn_mic_given_all[imic], expected_frames_given_all[imic]))
			process_this = false;

		if (do_at_most >= 0 && fn_micrographs.size() >= do_at_most)
		{
			if (process_this) {
				ignore_this = true;
				process_this = false;
				if (!warned)
				{
					warned = true;
					std::cout << "NOTE: processing of some micrographs will be skipped as requested by --do_at_most" << std::endl;
				}
			}
			// If this micrograph has already been processed, the result should be included in the output.
			// So ignore_this remains false.
		}

		if (process_this)
		{
			expected_frames_micrographs.push_back(expected_frames_given_all[imic]);
			fn_micrographs.push_back(fn_mic_given_all[imic]);
			optics_group_micrographs.push_back(optics_group_given_all[imic]);
			pre_exposure_micrographs.push_back(pre_exposure_given_all[imic]);
		}

		if (!ignore_this)
		{
			fn_ori_micrographs.push_back(fn_mic_given_all[imic]);
			optics_group_ori_micrographs.push_back(optics_group_given_all[imic]);
			pre_exposure_ori_micrographs.push_back(pre_exposure_given_all[imic]);
		}
	}

	// Make all output directories if necessary
	FileName prevdir="";
	for (size_t i = 0; i < fn_micrographs.size(); i++)
	{
		FileName newdir = getOutputFileNames(fn_micrographs[i]);
		if (!newdir.contains("/")) continue;
		newdir = newdir.beforeLastOf("/");

		if (newdir != prevdir)
		{
			mktree(newdir);
			prevdir = newdir;
		}
	}

	if (verb > 0)
	{
		if (do_motioncor2)
			std::cout << " Using MOTIONCOR2 executable in: " << fn_motioncor2_exe << std::endl;
		else if (do_own)
			std::cout << " Using our own implementation based on MOTIONCOR2 algorithm" << std::endl;
		std::cout << " to correct beam-induced motion for the following micrographs: " << std::endl;
		if (continue_old)
			std::cout << " (skipping all micrographs for which a corrected movie already exists) " << std::endl;
		for(unsigned  int  i = 0; i < fn_micrographs.size(); ++i)
			std::cout << "  * " << fn_micrographs[i] << std::endl;
	}

}

// Persist a real float TIFF. EERRenderer and downstream readers use .gain
// to distinguish a multiplicative detector reference from an MRC count image.
static void writeEerGain(const FileName &filename, const MultidimArray<RFLOAT> &gain)
{
	const size_t w = XSIZE(gain), h = YSIZE(gain);
	if (!w || !h || w > UINT32_MAX || h > UINT32_MAX || ZSIZE(gain) != 1 || NSIZE(gain) != 1)
		REPORT_ERROR("Invalid EER gain dimensions for " + filename);
	std::vector<float> row(w);
	// Match ordinary image permissions under the caller's umask. O_EXCL
	// also protects an existing file or symlink at the temporary path.
	const std::string temp = filename + ".tmp." + std::to_string(getpid());
	int fd = open(temp.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0666);
	if (fd < 0) REPORT_ERROR("Cannot create temporary EER gain for " + filename);
	TIFF *tif = TIFFFdOpen(fd, temp.c_str(), "w");
	if (!tif)
	{
		close(fd);
		std::remove(temp.c_str());
		REPORT_ERROR("Cannot open EER gain TIFF for " + filename);
	}
	bool ok = TIFFSetField(tif, TIFFTAG_IMAGEWIDTH, (uint32_t)w) &&
	          TIFFSetField(tif, TIFFTAG_IMAGELENGTH, (uint32_t)h) &&
	          TIFFSetField(tif, TIFFTAG_SAMPLESPERPIXEL, 1) &&
	          TIFFSetField(tif, TIFFTAG_BITSPERSAMPLE, 32) &&
	          TIFFSetField(tif, TIFFTAG_SAMPLEFORMAT, SAMPLEFORMAT_IEEEFP) &&
	          TIFFSetField(tif, TIFFTAG_PHOTOMETRIC, PHOTOMETRIC_MINISBLACK) &&
	          TIFFSetField(tif, TIFFTAG_PLANARCONFIG, PLANARCONFIG_CONTIG) &&
	          TIFFSetField(tif, TIFFTAG_ROWSPERSTRIP, 64);
	for (uint32_t y = 0; ok && y < h; ++y)
	{
		for (size_t x = 0; x < w; ++x)
			row[x] = DIRECT_A2D_ELEM(gain, y, x);
		ok = TIFFWriteScanline(tif, row.data(), y) == 1;
	}
	ok = ok && TIFFWriteDirectory(tif) && TIFFFlush(tif);
	TIFFClose(tif);
	if (!ok || std::rename(temp.c_str(), filename.c_str()) != 0)
	{
		std::remove(temp.c_str());
		REPORT_ERROR("Failed to write transformed EER gain " + filename);
	}
}

void MotioncorrRunner::prepareGainReference(bool write_gain)
{
	if (fn_gain_reference == "") return;
	if (fn_gain_reference.getExtension().find("dm") != std::string::npos)
		REPORT_ERROR("Gain reference in Digital Micrograph format is not supported in RELION. Although UCSF MotionCor2 accepts it, you cannot run Bayesian Polishing afterwards. Please convert the gain reference to MRC format by other programs, for example, dm2mrc in IMOD or e2proc2d.py in EMAN2.");

	if (gain_rotation == 0 && gain_flip == 0) return;

	const bool epu = do_own && fn_gain_reference.getExtension() == "gain";
	const bool eer = epu && std::any_of(fn_ori_micrographs.begin(), fn_ori_micrographs.end(), EERRenderer::isEER);
	const bool regular = !eer || !std::all_of(fn_ori_micrographs.begin(), fn_ori_micrographs.end(), EERRenderer::isEER);
	const FileName mrc = fn_out + "gain.mrc";
	if (eer) fn_eer_gain_reference = fn_out + "eer_gain.gain";
	auto transform = [&](bool detector, const FileName &destination) {
		Image<RFLOAT> Iin, Iout;
		// Image::read reports a short raw MRC only through a negative return (0 is success).
		// In mixed runs both outputs must use the same EPU detector page.
		const int status = eer ? Iin.read(fn_gain_reference, true, 0, false, true) : Iin.read(fn_gain_reference);
		if (status < 0)
			REPORT_ERROR("Failed to read the gain reference " + fn_gain_reference +
			             ": the file is truncated or unreadable.");

		if (detector)
			EERRenderer::restoreDetectorRows(Iin());

		if (gain_rotation == 0)
			Iout() = Iin();
		else if (gain_rotation == 1)
			ImageOp::rotate90(Iin(), Iout());
		else if (gain_rotation == 2)
			ImageOp::rotate180(Iin(), Iout());
		else if (gain_rotation == 3)
			ImageOp::rotate270(Iin(), Iout());
		else
			REPORT_ERROR("--gain_rotation must be 0, 1, 2 or 3.");

		if (gain_flip == 1)
			ImageOp::flipY(Iout(), Iin());
		else if (gain_flip == 2)
			ImageOp::flipX(Iout(), Iin());
		else if (gain_flip != 0)
			REPORT_ERROR("--gain_flip must be 0, 1 or 2");

		Image<RFLOAT> &result = gain_flip ? Iin : Iout;
		if (detector)
			writeEerGain(destination, result());
		else
			result.write(destination);
		std::cout << "Applied rotation and/or flipping to the gain reference and saved to " << destination << std::endl;
	};

	if (write_gain && eer)
	{
		if (std::filesystem::exists(fn_eer_gain_reference.c_str()) &&
		    std::filesystem::equivalent(fn_gain_reference.c_str(), fn_eer_gain_reference.c_str()))
			REPORT_ERROR("Refusing to overwrite the input EER gain: " + fn_gain_reference);
		transform(true, fn_eer_gain_reference);
	}
	if (write_gain && regular) transform(false, mrc);
	fn_gain_reference = regular ? mrc : fn_eer_gain_reference;
}

FileName MotioncorrRunner::getOutputFileNames(FileName fn_mic, bool continue_even_odd)
{
	// If there are any dots in the filename, replace them by underscores
	FileName fn_root = fn_mic.withoutExtension();

	size_t pos = 0;
	while (true)
	{
		pos = fn_root.find(".");
		if (pos == std::string::npos)
			break;
		fn_root.replace(pos, 1, "_");
	}
	if (continue_even_odd)
	{
		return fn_out + fn_root + "_EVN.mrc";
	}
	else
	{
	return fn_out + fn_root + ".mrc";
	}
}

namespace {
// Inspect only the header and file length; resume need not reread image pixels.
bool completeMrc(const FileName &filename)
{
	std::ifstream input(filename.c_str(), std::ios::binary | std::ios::ate);
	if (!input) return false;
	const std::streamoff length = input.tellg();
	Image<float>::MRChead header;
	input.seekg(0);
	if (!input.read(reinterpret_cast<char*>(&header), sizeof(header))) return false;
	Image<float> image;
	const DataType type = image.parseMRCHeader(&header, -1, false, filename);
	if (header.nx <= 0 || header.ny <= 0 || header.nz != 1 || header.nsymbt < 0 ||
	    (type != Float && type != Float16)) return false;
	const std::streamoff offset = 1024 + static_cast<std::streamoff>(header.nsymbt);
	if (length < offset) return false;
	const uint64_t pixels = static_cast<uint64_t>(header.nx) * header.ny;
	return pixels <= static_cast<uint64_t>(length - offset) / gettypesize(type);
}
}

void MotioncorrRunner::requireAggregateGeometry(const FileName &movie, int optics_group)
{
	const FileName average = getOutputFileNames(movie);
	const FileName root = average.withoutExtension();
	Micrograph saved(root + ".star");
	// STAR decimal serialization and MRC float32 sampling round independently.
	// This is a representation check, not a tolerance for scientific pixels.
	auto same = [](RFLOAT a, RFLOAT b) {
		return std::isfinite(a) && std::isfinite(b) && a > 0 && b > 0 &&
		       std::abs(a - b) <= 1e-6 * std::max(RFLOAT(1), std::max(std::abs(a), std::abs(b)));
	};
	if (!same(bin_factor, saved.getBinningFactor()))
		REPORT_ERROR("Aggregate-only incompatible binning for movie: " + movie);
	RFLOAT input_angpix = -1;
	if (is_tomo) {
		if (optics_group < 1 || optics_group > tomogramSet.globalTable.numberOfObjects() ||
		    !tomogramSet.globalTable.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, input_angpix, optics_group - 1))
			REPORT_ERROR("Aggregate-only missing declared sampling for movie: " + movie);
	} else {
		bool found = false;
		if (!obsModel.opticsMdt.containsLabel(EMDL_IMAGE_OPTICS_GROUP) &&
		    optics_group == 1 && obsModel.opticsMdt.numberOfObjects() == 1)
			found = obsModel.opticsMdt.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, input_angpix, 0);
		FOR_ALL_OBJECTS_IN_METADATA_TABLE(obsModel.opticsMdt) {
			int group;
			if (obsModel.opticsMdt.getValue(EMDL_IMAGE_OPTICS_GROUP, group) && group == optics_group) {
				if (found || !obsModel.opticsMdt.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, input_angpix))
					REPORT_ERROR("Aggregate-only ambiguous declared sampling for movie: " + movie);
				found = true;
			}
		}
		if (!found) REPORT_ERROR("Aggregate-only missing declared optics for movie: " + movie);
	}
	// initialise fills absent optics from CLI; processing then uses each
	// movie's effective optics. A contradictory raw CLI value is not authority.
	if (!same(input_angpix, saved.angpix))
		REPORT_ERROR("Aggregate-only incompatible sampling for movie: " + movie);
	const RFLOAT width = saved.getWidth() / bin_factor, height = saved.getHeight() / bin_factor;
	if (!std::isfinite(width) || !std::isfinite(height) || width < 1 || height < 1 ||
	    width > std::numeric_limits<int>::max() || height > std::numeric_limits<int>::max())
		REPORT_ERROR("Aggregate-only invalid declared geometry for movie: " + movie);
	const RFLOAT output_angpix = input_angpix * bin_factor;
	auto check = [&](const FileName &file, int nx, int ny, bool check_sampling) {
		std::ifstream in(file.c_str(), std::ios::binary);
		Image<float>::MRChead h;
		if (!in.read(reinterpret_cast<char*>(&h), sizeof(h)))
			REPORT_ERROR("Aggregate-only unreadable geometry for movie " + movie + ": " + file);
		Image<float> image;
		image.parseMRCHeader(&h, -1, false, file); // also normalizes byte order
		if (h.nx != nx || h.ny != ny || h.nz != 1 ||
		    (check_sampling && (h.mx <= 0 || h.my <= 0 ||
		     !same(h.a / h.mx, output_angpix) || !same(h.b / h.my, output_angpix))))
			REPORT_ERROR("Aggregate-only incompatible output geometry/sampling for movie " + movie + ": " + file);
	};
	check(average, int(width), int(height), true);
	if (do_dose_weighting && save_noDW) check(root + "_noDW.mrc", int(width), int(height), true);
	if (even_odd_split) {
		check(root + "_EVN.mrc", int(width), int(height), true);
		check(root + "_ODD.mrc", int(width), int(height), true);
	}
	if (grouping_for_ps > 0) check(root + "_PS.mrc", ps_size, ps_size, false);
	// Full option/input/gain identity is deliberately still Issue142. This
	// gate prevents inconsistent declared binning/sampling at this new endpoint.
}

bool MotioncorrRunner::isMovieComplete(const FileName &movie, int effective_expected_frames)
{
	const FileName average = getOutputFileNames(movie);
	const FileName root = average.withoutExtension();
	try
	{
		if (!completeMrc(average) ||
		    (do_dose_weighting && save_noDW && !completeMrc(root + "_noDW.mrc")) ||
		    (even_odd_split && (!completeMrc(root + "_EVN.mrc") || !completeMrc(root + "_ODD.mrc"))) ||
		    (grouping_for_ps > 0 && !completeMrc(root + "_PS.mrc")) ||
		    !exists(root + ".star")) return false;

		// A truncated STAR may contain the general block but lack some shifts.
		// Validate the frame indices before constructing Micrograph, which indexes them.
		MetaDataTable general, shifts;
		general.read(root + ".star", "general");
		shifts.read(root + ".star", "global_shift");
		int nframes, width, height;
		FileName saved_movie;
		if (!general.getValue(EMDL_IMAGE_SIZE_Z, nframes) || nframes <= 0 ||
		    !general.getValue(EMDL_IMAGE_SIZE_X, width) || width <= 0 ||
		    !general.getValue(EMDL_IMAGE_SIZE_Y, height) || height <= 0 ||
		    !general.getValue(EMDL_MICROGRAPH_MOVIE_NAME, saved_movie) || saved_movie != movie ||
		    shifts.numberOfObjects() != nframes ||
		    (effective_expected_frames > 0 && nframes != effective_expected_frames)) return false;
		std::vector<bool> seen(nframes, false);
		FOR_ALL_OBJECTS_IN_METADATA_TABLE(shifts)
		{
			int frame;
			RFLOAT x, y;
			if (!shifts.getValue(EMDL_MICROGRAPH_FRAME_NUMBER, frame) || frame < 1 || frame > nframes ||
			    seen[frame - 1] || !shifts.getValue(EMDL_MICROGRAPH_SHIFT_X, x) ||
			    !shifts.getValue(EMDL_MICROGRAPH_SHIFT_Y, y) || !std::isfinite(x) || !std::isfinite(y)) return false;
			seen[frame - 1] = true;
		}
		Micrograph metadata(root + ".star"); // Also require any declared local model to parse.
		return true;
	}
	catch (const RelionError &)
	{
		return false; // Incomplete products are retried by --only_do_unfinished.
	}
}

void MotioncorrRunner::run()
{
	if (aggregate_only)
	{
		// Scientific products are read from fn_out; aggregate products are first
		// written in a private sibling directory. Publish the joint STAR last, only
		// after the full report closes successfully. Ordinary resume is unchanged.
		if (is_tomo) {
			// Per-series tables may be nested, but must not replace worker products
			// or the report files generated into the same aggregate staging directory.
			std::set<std::filesystem::path> protected_paths;
			for (const auto &movie : fn_ori_micrographs) {
				const FileName root = getOutputFileNames(movie).withoutExtension();
				// .out/.err/.com and 0-Patch-Patch.log are executeMotioncor2()'s per-movie diagnostics.
				for (const char *suffix : {".mrc", ".star", ".log", "_noDW.mrc", "_DWS.mrc", "_DW.mrc",
					"_PS.mrc", "_EVN.mrc", "_ODD.mrc", "_frames.mrcs", ".out", ".err", ".com",
					"0-Patch-Patch.log"})
					protected_paths.insert(std::filesystem::path((root + suffix).c_str()).lexically_normal());
				protected_paths.insert(std::filesystem::path((fn_out + movie.withoutExtension() + "_shifts.eps").c_str()).lexically_normal());
			}
			for (const char *report : {"gain.mrc", "eer_gain.gain", "corrected_tilt_series.star", "logfile.pdf", "header.pdf", "batch.pdf", "all_batches.pdf", "batch.pdf.lst", "header.pdf.lst", "logfile.pdf.lst"})
				protected_paths.insert(std::filesystem::path((fn_out + report).c_str()).lexically_normal());
			FOR_ALL_OBJECTS_IN_METADATA_TABLE(tomogramSet.globalTable) {
				FileName reference;
				if (!tomogramSet.globalTable.getValue(EMDL_TOMO_TILT_SERIES_STARFILE, reference))
					REPORT_ERROR("Aggregate-only missing tomogram STAR reference.");
				const auto final = std::filesystem::path(getOutputFileWithNewUniqueDate(reference, fn_out).c_str()).lexically_normal();
				const auto relative = final.lexically_relative(std::filesystem::path(fn_out.c_str()).lexically_normal());
				if (protected_paths.count(final) || (!relative.has_parent_path() &&
					relative.filename().string().find("corrected_micrographs_") == 0))
					REPORT_ERROR("Aggregate-only tomogram STAR reference collides with a movie/report product: " + reference);
			}
		}
		std::string pattern = fn_out + ".aggregate-XXXXXX";
		std::vector<char> name(pattern.begin(), pattern.end()); name.push_back('\0');
		char *created = mkdtemp(name.data());
		if (!created) REPORT_ERROR("Cannot create aggregate report staging directory in " + fn_out);
		const std::filesystem::path stage(created);
		struct StageCleanup {
			std::filesystem::path path;
			bool keep = false;
			~StageCleanup() { if (!keep) { std::error_code error; std::filesystem::remove_all(path, error); } }
		} cleanup{stage};
		generateLogFilePDFAndWriteStarFiles(FileName(stage.string() + "/"));
		const std::string joint = is_tomo ? "corrected_tilt_series.star" : "corrected_micrographs.star";
		struct Publication {
			std::filesystem::path file, target, backup;
			bool old_moved = false, installed = false;
		};
		std::vector<Publication> publication;
		try {
			std::vector<std::filesystem::path> files;
			for (const auto &file : std::filesystem::recursive_directory_iterator(stage))
				if (file.is_regular_file()) files.push_back(file.path());
			// Create backups only after inventory; mkdtemp cannot alias a generated series directory.
			std::string backup_pattern = stage.string() + "/.rollback-XXXXXX";
			std::vector<char> backup_name(backup_pattern.begin(), backup_pattern.end()); backup_name.push_back('\0');
			char *backup_created = mkdtemp(backup_name.data());
			if (!backup_created) REPORT_ERROR("Cannot create aggregate rollback directory in " + stage.string());
			const std::filesystem::path backups(backup_created);
			publication.reserve(files.size());
			for (const auto &file : files) {
				const auto relative = file.lexically_relative(stage);
				publication.push_back({file, std::filesystem::path(fn_out.c_str()) / relative, backups / relative});
			}
			auto publish = [&](const std::filesystem::path &file) {
				auto item = std::find_if(publication.begin(), publication.end(),
					[&](const Publication &entry) { return entry.file == file; });
				if (item == publication.end()) REPORT_ERROR("Aggregate-only unregistered publication: " + file.string());
				std::filesystem::create_directories(item->target.parent_path());
				const auto status = std::filesystem::symlink_status(item->target);
				if (status.type() != std::filesystem::file_type::not_found) {
					if (!std::filesystem::is_regular_file(status))
						throw std::filesystem::filesystem_error("refusing non-regular aggregate target", item->target,
							std::make_error_code(std::errc::invalid_argument));
					std::filesystem::create_directories(item->backup.parent_path());
					std::filesystem::rename(item->target, item->backup);
					item->old_moved = true;
				}
				std::filesystem::rename(item->file, item->target);
				item->installed = true;
			};
			std::set<std::filesystem::path> series_files;
			if (is_tomo) {
				MetaDataTable global;
				global.read(FileName((stage / joint).string()), "global");
				FOR_ALL_OBJECTS_IN_METADATA_TABLE(global) {
					FileName reference;
					if (!global.getValue(EMDL_TOMO_TILT_SERIES_STARFILE, reference))
						REPORT_ERROR("Aggregate-only missing final tomogram STAR reference.");
					const auto relative = std::filesystem::path(reference.c_str()).lexically_normal().lexically_relative(
						std::filesystem::path(fn_out.c_str()).lexically_normal());
					if (relative.empty() || relative.is_absolute() || *relative.begin() == "..")
						REPORT_ERROR("Aggregate-only invalid final tomogram STAR reference: " + reference);
					const auto file = stage / relative;
					if (file == stage / joint || !std::filesystem::is_regular_file(file) || !series_files.insert(file).second)
						REPORT_ERROR("Aggregate-only missing or duplicate staged tomogram STAR: " + reference);
				}
				// Resolve nested references before exposing any canonical report/joint STAR.
				for (const auto &file : series_files) publish(file);
				TomogramSet published(FileName((stage / joint).string()), false);
				if (published.size() != tomogramSet.size())
					REPORT_ERROR("Aggregate-only incomplete published tomogram references.");
			}
			for (const auto &file : files)
				if (file != stage / joint && !series_files.count(file)) publish(file);
			publish(stage / joint);
		} catch (...) {
			cleanup.keep = true; // Any secondary rollback/diagnostic exception must retain recovery backups.
			const auto first_error = std::current_exception();
			std::string rollback_error;
			for (auto item = publication.rbegin(); item != publication.rend(); ++item) {
				if (item->installed) {
					std::error_code error; std::filesystem::remove(item->target, error);
					if (error && rollback_error.empty()) rollback_error = item->target.string() + ": " + error.message();
				}
				if (item->old_moved) {
					std::error_code error; std::filesystem::rename(item->backup, item->target, error);
					if (error && rollback_error.empty()) rollback_error = item->target.string() + ": " + error.message();
				}
			}
			if (rollback_error.empty()) cleanup.keep = false;
			else {
				std::cerr << "Aggregate-only rollback failed: " << rollback_error
					<< "; retained recovery staging " << stage << std::endl;
			}
			try { std::rethrow_exception(first_error); }
			catch (const std::filesystem::filesystem_error &error) {
				REPORT_ERROR("Aggregate-only publication failed: " + std::string(error.what()) +
					(rollback_error.empty() ? "" : "; rollback failed, retained staging " + stage.string()));
			}
		}
		if (verb > 0) std::cout << "Aggregate-only dataset ready in " << fn_out << std::endl;
		return;
	}
	prepareGainReference(true);
	const FileName regular_gain = fn_gain_reference;

	int barstep;
	if (verb > 0)
	{
		if (do_own)
			std::cout << " Correcting beam-induced motions using our own implementation ..." << std::endl;
		else if (do_motioncor2)
			std::cout << " Correcting beam-induced motions using Shawn Zheng's MOTIONCOR2 ..." << std::endl;
		else
			REPORT_ERROR("Bug: by now it should be clear whether to use UCSF MotionCor2 or RELION's own implementation...");

		if (!host_allocator_mode.empty())
			std::cout << " Host allocator: " << host_allocator_mode << "." << std::endl;
		init_progress_bar(fn_micrographs.size());
		barstep = XMIPP_MAX(1, fn_micrographs.size() / 60);
	}

	// One background thread writes the finished products of movie N while the
	// main thread computes movie N+1. See src/output_writer.h for the order,
	// fail-closed and memory-bound properties this relies on.
	output_writer = std::unique_ptr<OutputWriter>(new OutputWriter(!sync_output));
	StageProfile::instance().setNote("host_allocator", host_allocator_mode);
	StageProfile::instance().beginRun();

	// Indexed by movie, so the report below stays in input order however the
	// deferred write failures arrive.
	std::vector<char> movie_failed(fn_micrographs.size(), 0);
	for (long int imic = 0; imic < fn_micrographs.size(); imic++)
	{
		output_movie_index = imic;
		if (verb > 0 && imic % barstep == 0)
			progress_bar(imic);

		// Abort through the pipeline_control system
		if (pipeline_control_check_abort_job())
		{
			// exit() does not unwind, so the writer thread would be cut off
			// mid-product. Resume would reject the truncated file, but there
			// is no reason to leave one: the previous movie's writes are
			// milliseconds from done.
			if (output_writer) output_writer->drain();
			exit(RELION_EXIT_ABORTED);
		}

		if (!do_own && !do_motioncor2)
			REPORT_ERROR("Bug: by now it should be clear whether to use MotionCor2 or own implementation ...");
		bool result = false;
		// Before header parsing, so a movie that fails to open is still recorded.
		StageProfile::instance().beginMovie(imic, fn_micrographs[imic]);
		try
		{
			if (!fn_eer_gain_reference.empty())
				fn_gain_reference = EERRenderer::isEER(fn_micrographs[imic]) ? fn_eer_gain_reference : regular_gain;
			// Header parsing is also a per-movie failure, not a batch abort.
			Micrograph mic(fn_micrographs[imic], fn_gain_reference, bin_factor, eer_upsampling, eer_grouping);
			int exp_frames = (imic < (long int)expected_frames_micrographs.size()) ? expected_frames_micrographs[imic] : expected_frames;
			if (exp_frames > 0 && mic.getNframes() != exp_frames)
			{
				REPORT_ERROR("Movie " + fn_micrographs[imic] + " frame count mismatch: expected " +
				             integerToString(exp_frames) + " frames, but decoded " +
				             integerToString(mic.getNframes()) + " frames.");
			}
			mic.pre_exposure = pre_exposure + pre_exposure_micrographs[imic];
			obsModel.opticsMdt.getValue(EMDL_CTF_VOLTAGE, voltage, optics_group_micrographs[imic]-1);
			obsModel.opticsMdt.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, angpix, optics_group_micrographs[imic]-1);
			result = do_own ? executeOwnMotionCorrection(mic, exp_frames) : executeMotioncor2(mic);
			MC_STAGE("submit model and plot");
			if (result) {
				RCTIC(TIMING_SAVE_MODEL_PLOT);
				// Stamped here: run() reassigns angpix and voltage for every
				// movie, so the writer thread must not read them. The copy
				// then owns everything the two writes need -- Micrograph's
				// copy constructor clones the motion model.
				stampModel(mic);
				std::shared_ptr<Micrograph> saved = std::make_shared<Micrograph>(mic);
				const FileName fn_movie = fn_micrographs[imic];
				// Submitted after the image writes, and cancelled with them if
				// one failed: the STAR is the resume completion marker.
				submitOutput([this, saved, fn_movie]() {
					writeModel(*saved);
					plotShifts(fn_movie, *saved);
				});
				RCTOC(TIMING_SAVE_MODEL_PLOT);
			}
		}
		catch (RelionError &XE)
		{
			// Retain successful per-movie outputs, but fail the job and withhold
			// joint STAR/PDF outputs if any movie failed.
			std::cerr << XE;
			std::cerr << "Continuing with the remaining movies." << std::endl;
			result = false;
		}
		StageProfile::instance().endMovie(result);
		if (!result)
			movie_failed[imic] = 1;
		collectWriteFailures(movie_failed);
	}

	// Every product is on disk and closed after this, which the joint STAR
	// scan below depends on: it decides membership from exists(fn_avg).
	{
		StageProfile::Sample drain_start;
		if (StageProfile::instance().enabled()) drain_start = StageProfile::sampleThread();
		output_writer->drain();
		if (StageProfile::instance().enabled()) {
			const StageProfile::Sample drain_end = StageProfile::sampleThread();
			StageProfile::instance().addThreadTask("main", "final writer drain",
			    (drain_end.wall_s - drain_start.wall_s) * 1e3, (drain_end.cpu_s - drain_start.cpu_s) * 1e3,
			    drain_end.minflt - drain_start.minflt);
		}
	}
	collectWriteFailures(movie_failed);
	output_writer.reset();
	output_movie_index = -1;

	std::vector<FileName> failed_movies;
	for (long int imic = 0; imic < fn_micrographs.size(); imic++)
		if (movie_failed[imic]) failed_movies.push_back(fn_micrographs[imic]);

	if (verb > 0)
		progress_bar(fn_micrographs.size());

	if (!failed_movies.empty())
	{
		// The job fails below; the profile still gets its process record.
		StageProfile::instance().endRun((int)fn_micrographs.size());
		std::string message = "Motion correction failed for " + integerToString(failed_movies.size()) + " movie(s):";
		for (const FileName &movie : failed_movies) message += " " + movie;
		REPORT_ERROR(message + ". Successful per-movie outputs were retained; joint output was not generated.");
	}

	// Make a logfile with the shifts in pdf format and write output STAR files
	RCTIC(TIMING_LOGFILE_PDF);
	{
		StageProfile::Sample pdf_start;
		if (StageProfile::instance().enabled()) pdf_start = StageProfile::sampleThread();
		try {
			generateLogFilePDFAndWriteStarFiles();
		} catch (...) {
			StageProfile::instance().endRun((int)fn_micrographs.size());
			throw;
		}
		if (StageProfile::instance().enabled()) {
			const StageProfile::Sample pdf_end = StageProfile::sampleThread();
			StageProfile::instance().addThreadTask("main", "joint star and logfile pdf",
			    (pdf_end.wall_s - pdf_start.wall_s) * 1e3, (pdf_end.cpu_s - pdf_start.cpu_s) * 1e3,
			    pdf_end.minflt - pdf_start.minflt);
		}
	}
	RCTOC(TIMING_LOGFILE_PDF);
	StageProfile::instance().endRun((int)fn_micrographs.size());

#ifdef TIMING
        MCtimer.printTimes(false);
#endif
#ifdef TIMING_FFTW
	timer_fftw.printTimes(false);
#endif
}

bool MotioncorrRunner::executeMotioncor2(Micrograph &mic, int rank)
{
	FileName fn_mic = mic.getMovieFilename();
	FileName fn_avg = getOutputFileNames(fn_mic);

	FileName fn_out = fn_avg.withoutExtension() + ".out";
	FileName fn_log = fn_avg.withoutExtension() + ".log";
	FileName fn_err = fn_avg.withoutExtension() + ".err";
	FileName fn_cmd = fn_avg.withoutExtension() + ".com";

	std::string command = fn_motioncor2_exe + " ";

	if (fn_mic.getExtension() == "tif" || fn_mic.getExtension() == "tiff")
		command += " -InTiff " + fn_mic;
	else
		command += " -InMrc " + fn_mic;

	command += " -OutMrc " + fn_avg;
        command += " -LogFile " + fn_avg.withoutExtension();
	command += " -Bft " + floatToString(bfactor);
	command += " -PixSize " + floatToString(angpix);

	command += " -Patch " + integerToString(patch_x) + " " + integerToString(patch_y);

	if (group > 1)
		command += " -Group " + integerToString(group);

	if (fn_gain_reference != "")
		command += " -Gain " + fn_gain_reference;

	// Throw away first few frames?
	if (first_frame_sum > 1)
		command += " -Throw " + integerToString(first_frame_sum - 1);

	// Always take the first frame to be aligned as the origin of the motion
	command += " -FmRef 0";

	// Throw away last few frames?
	if (last_frame_sum > 0)
	{
		// Read in header of the movie, to see how many frames it has
		Image<RFLOAT> Ihead;
		Ihead.read(fn_mic, false, -1, false, true); // select_img -1, mmap false, is_2D true
		int n_frames = NSIZE(Ihead());

		int trunc = n_frames - last_frame_sum;
		if (trunc < 0)
			REPORT_ERROR("ERROR: movie " + fn_mic + " does not have enough frames.");
		command += " -Trunc " + integerToString(trunc);
	}

	if (bin_factor > 1)
		command += " -FtBin " + floatToString(bin_factor);

	if (do_dose_weighting)
	{
		command += " -Kv " + floatToString(voltage);
		command += " -FmDose " + floatToString(dose_per_frame);
		command += " -InitDose " + floatToString(mic.pre_exposure);
	}

	if (fn_defect != "")
	{
		if (fn_defect.getExtension() == "txt")
			command += " -DefectFile " + fn_defect;
		else
			command += " -DefectMap " + fn_defect;
	}
	
	if (even_odd_split)
	{
		command += " -SplitSum 1 ";
	}
	
	if (fn_archive != "")
		command += " -ArcDir " + fn_archive;

	if (fn_other_motioncor2_args.length() > 0)
		command += " " + fn_other_motioncor2_args;

	if ( allThreadIDs.size() == 0)
	{
		// Automated mapping
		command += " -Gpu " + integerToString(rank % devCount);
	}
	else
	{
		if (rank >= allThreadIDs.size())
			REPORT_ERROR("ERROR: not enough MPI nodes specified for the GPU IDs.");

		command += " -Gpu ";
		for (int igpu = 0; igpu < allThreadIDs[rank].size(); igpu++)
			command += allThreadIDs[rank][igpu] + " ";
	}

	command += " >> " + fn_out + " 2>> " + fn_err;

	// Save the command that was executed
	std::ofstream fh;
	fh.open(fn_cmd.c_str(), std::ios::out);
	fh << command << std::endl;
	fh.close();

	if (system(command.c_str()))
	{
		std::cerr << " WARNING: there was an error executing: " << command << std::endl;
		return false;
	}
	else
	{
		if (do_dose_weighting)
		{
			FileName fn_tmp = fn_avg.withoutExtension() + "_noDW.mrc";
			if (save_noDW) // Move .mrc to _noDW.mrc filename
			{
				if (std::rename(fn_avg.c_str(), fn_tmp.c_str()))
				{
					std::cerr << "ERROR in renaming " << fn_avg << " to " << fn_tmp << ".\n";
					std::cerr << std::strerror(errno) << std::endl;
					return false;
				}
			}
			else // or just delete it
			{
				if (std::remove(fn_avg.c_str()))
				{
					std::cerr << "ERROR in removing non-dose weighted image " << fn_avg << ".\n";
					std::cerr << std::strerror(errno) << std::endl;
					return false;
				}
			}

			fn_tmp = fn_avg.withoutExtension() + "_DWS.mrc";
			if (exists(fn_tmp))
				std::remove(fn_tmp.c_str()); // failure does not matter

			// Move _DW.mrc to .mrc filename
			fn_tmp = fn_avg.withoutExtension() + "_DW.mrc";
			if (std::rename(fn_tmp.c_str(), fn_avg.c_str()))
			{
				std::cerr << "ERROR in renaming " << fn_tmp << " to " << fn_avg << ".\n";
				std::cerr << std::strerror(errno) << std::endl;
				return false;
			}
		}

		// Also analyse the shifts
		getShiftsMotioncor2(fn_out, mic);
	}

	// Success!
	return true;
}

void MotioncorrRunner::getShiftsMotioncor2(FileName fn_log, Micrograph &mic)
{
	std::ifstream in(fn_log.data(), std::ios_base::in);
	if (in.fail())
		return;

	std::string line;

	// Start reading the ifstream at the top
	in.seekg(0);

	// Read through the shifts file
	int frame = first_frame_sum; // 1-indexed
	bool have_found_final = false;
	while (getline(in, line, '\n'))
	{
	// ignore all commented lines, just read first two lines with data
		if (line.find("Full-frame alignment shift") != std::string::npos)
		{
			have_found_final = true;
		}
		else if (have_found_final)
		{
			size_t shiftpos = line.find("shift:");
			if (shiftpos != std::string::npos)
			{
				std::vector<std::string> words;
				tokenize(line.substr(shiftpos+7), words);;
    				if (words.size() < 2)
    				{
    					std::cerr << " fn_log= " << fn_log << std::endl;
    					REPORT_ERROR("ERROR: unexpected number of words on line from MOTIONCORR logfile: " + line);
    				}
 		   		mic.setGlobalShift(frame, textToFloat(words[0]), textToFloat(words[1]));
				frame++;
			}
			else
			{
				// Stop now
				break;
			}
		}
	}

	// If no shifts were found with the version 1.5 method, attempt the version 1.6 method
	if (!have_found_final)
	{
		// Reset and start parsing for version 1.6 style data
		in.clear();
		in.seekg(0);

		while (getline(in, line))
		{
			if (line.find("Frame") != std::string::npos && line.find("x Shift") != std::string::npos)
			{
				while (getline(in, line) && !line.empty())
				{
					std::istringstream ss(line);
					float x_shift, y_shift;
					ss >> frame >> x_shift >> y_shift;
					if (ss.fail())
					{
						std::cerr << " fn_log= " << fn_log << std::endl;
						REPORT_ERROR("Error: Unexpected line format in 1.6 global shifts: " + line);
					}
					mic.setGlobalShift(frame, x_shift, y_shift);
				}
				break;
			}
		}
	}
	in.close();

	mic.first_frame = first_frame_sum;

	// Read local shifts
	FileName fn_patch = fn_log.withoutExtension() + "0-Patch-Patch.log";
	if (!exists(fn_patch)) {
		std::cerr << "warning: failed to load local shifts from MotionCor2 logfile, but this does not affect further processing: " << fn_patch << std::endl;
		return;
	}

	in.open(fn_patch.c_str(), std::ios_base::in);
	in.seekg(0);

	while (getline(in, line, '\n'))
	{
		if (line.find("#") != std::string::npos) continue;

		std::vector<std::string> words;
		tokenize(line, words);
    		if (words.size() != 7) continue;

		mic.patchZ.push_back(textToFloat(words[0]) + first_frame_sum - 1); // 1-indexed
		mic.patchX.push_back(textToFloat(words[1]));
		mic.patchY.push_back(textToFloat(words[2]));
		mic.localShiftX.push_back(textToFloat(words[3]));
		mic.localShiftY.push_back(textToFloat(words[4]));
		mic.localFitX.push_back(textToFloat(words[5]));
		mic.localFitY.push_back(textToFloat(words[6]));
	}
}

// Plot the shifts
void MotioncorrRunner::plotShifts(FileName fn_mic, Micrograph &mic)
{
	const RFLOAT SCALE = 40;
	RFLOAT shift_scale = SCALE;

	// Global shift
	FileName fn_eps = fn_out + fn_mic.withoutExtension() + "_shifts.eps";
	CPlot2D *plot2D=new CPlot2D(fn_eps);
 	plot2D->SetXAxisSize(600);
 	plot2D->SetYAxisSize(600);
	plot2D->SetDrawLegend(false);
	plot2D->SetFlipY(true);

 	CDataSet dataSet;
	dataSet.SetDrawMarker(false);
	dataSet.SetDatasetColor(0.0,0.0,1.0);
	RFLOAT xshift, yshift;

	const RFLOAT xcenter = mic.getWidth() / 2.0;
	const RFLOAT ycenter = mic.getHeight() / 2.0;
	for (int j = mic.first_frame, jlim = mic.getNframes(); j <= jlim; j++) // 1-indexed
	{
		if (mic.getShiftAt(j, 0, 0, xshift, yshift, false) == 0) {
			CDataPoint point(xcenter + shift_scale * xshift, ycenter + shift_scale * yshift);
			dataSet.AddDataPoint(point);
		}
	}
	plot2D->AddDataSet(dataSet);

	// Mark starting point
	if (mic.getShiftAt(mic.first_frame, 0, 0, xshift, yshift, false) == 0) {
		CDataSet dataSetStart;
		dataSetStart.SetDrawMarker(true);
		dataSetStart.SetMarkerSize(5);
		dataSetStart.SetDatasetColor(1.0,0.0,0.0);
		CDataPoint point2(xcenter + shift_scale * xshift, ycenter + shift_scale * yshift);
		dataSetStart.AddDataPoint(point2);
		plot2D->AddDataSet(dataSetStart);
	}

	// Local shifts
	const int n_local = mic.localShiftX.size();
	int i = 0;
	while (i < n_local) {
		CDataSet patch_start;
		patch_start.SetDrawMarker(true);
		patch_start.SetMarkerSize(5);
		patch_start.SetDatasetColor(1.0,0.0,0.0);

		CDataSet fit, obs;
		const int start = i;
		fit.SetDrawMarker(false);
		fit.SetDatasetColor(0.0,0.0,0.0);
		obs.SetDrawMarker(false);
		obs.SetDatasetColor(0.5,0.5,0.5);
//		std::cout << "New trace" << std::endl;
		while (i < n_local) {
//			std::cout << mic.patchX[i] << " " << mic.patchY[i] << " " << mic.patchZ[i] << " " << mic.localShiftX[i] << " " << mic.localShiftY[i] << std::endl;
			if ((mic.patchX[start] != mic.patchX[i]) || (mic.patchY[start] != mic.patchY[i])) {
//				std::cout << "End of a trace" << std::endl;
				break; // start again from this frame
			}
			CDataPoint p_obs(mic.patchX[start] + shift_scale * mic.localShiftX[i], mic.patchY[start] + shift_scale * mic.localShiftY[i]);
			obs.AddDataPoint(p_obs);
			CDataPoint p_fit(mic.patchX[start] + shift_scale * mic.localFitX[i], mic.patchY[start] + shift_scale * mic.localFitY[i]);
			fit.AddDataPoint(p_fit);
			if (i == start) patch_start.AddDataPoint(p_fit);
			i++;
		}
		plot2D->AddDataSet(obs);
		plot2D->AddDataSet(fit);

		plot2D->AddDataSet(patch_start);
	}

	char title[256];
	snprintf(title, 255, "X (in pixels; trajectory scaled by %.0f)", shift_scale);
	plot2D->SetXAxisTitle(title);
	title[0] = 'Y';
	plot2D->SetYAxisTitle(title);

	plot2D->OutputPostScriptPlot(fn_eps);

	delete plot2D;
}

void MotioncorrRunner::saveModel(Micrograph &mic) {
	stampModel(mic);
	writeModel(mic);
}

void MotioncorrRunner::stampModel(Micrograph &mic) {
	mic.angpix = angpix;
	mic.voltage = voltage;
	mic.dose_per_frame = dose_per_frame;
	mic.fnDefect = fn_defect;
}

void MotioncorrRunner::writeModel(Micrograph &mic) {
	FileName fn_avg = getOutputFileNames(mic.getMovieFilename());

	// Alignment uses binned-pixel displacements internally. Export a copy in
	// original pixels, matching global shifts and Micrograph::getShiftAt().
	if (do_own && early_binning && mic.model != NULL &&
	    mic.model->getModelVersion() == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL)
	{
		Micrograph exported(mic);
		ThirdOrderPolynomialModel &model = static_cast<ThirdOrderPolynomialModel&>(*exported.model);
		model.coeffX *= bin_factor;
		model.coeffY *= bin_factor;
		exported.write(fn_avg.withoutExtension() + ".star");
	}
	else
		mic.write(fn_avg.withoutExtension() + ".star");
}

void MotioncorrRunner::submitOutput(std::function<void()> task)
{
	if (!output_writer)
	{
		task();
		return;
	}
	// Opening the group here rather than at the top of the movie loop is the
	// whole point: the wait for the previous movie's products happens at the
	// first write of this movie, by which time they have had that movie's
	// entire computation to finish in.
	{
		// A wait here is the main thread blocked behind the previous movie's
		// products; --profile charges it as its own sub-stage.
		StageScope wait_scope("writer backpressure");
		output_writer->beginMovie(output_movie_index);
	}
	if (StageProfile::instance().enabled()) {
		// --sync_output runs the task inline on the main thread; label it so.
		const char *thread = output_writer->isBackground() ? "writer" : "main";
		std::function<void()> inner = std::move(task);
		task = [inner, thread]() {
			const StageProfile::Sample a = StageProfile::sampleThread();
			inner();
			const StageProfile::Sample b = StageProfile::sampleThread();
			StageProfile::instance().addThreadTask(thread, "product task",
			    (b.wall_s - a.wall_s) * 1e3, (b.cpu_s - a.cpu_s) * 1e3, b.minflt - a.minflt);
		};
	}
	output_writer->submit(std::move(task));
}

void MotioncorrRunner::submitImageWrite(Image<float> &image, const FileName &path,
                                        DataType datatype)
{
	// shared_ptr, not a captured Image: std::function requires a copyable
	// target, and copying would reintroduce the full-micrograph copy this
	// exists to avoid.
	std::shared_ptr<Image<float> > owned = std::make_shared<Image<float> >();
	owned->data.takeBufferFrom(image.data);
	owned->MDMainHeader = image.MDMainHeader;
	submitOutput([owned, path, datatype]() {
		owned->write(path, -1, false, WRITE_OVERWRITE, datatype);
		// Full-frame buffers return to the bounded pool for the next movie;
		// anything else, or a full pool, frees as before.
		FrameBufferPool::instance().release(owned->data);
	});
}

void MotioncorrRunner::collectWriteFailures(std::vector<char> &movie_failed)
{
	if (!output_writer) return;
	for (const OutputWriter::Failure &failure : output_writer->takeFailures())
	{
		// Same two lines the synchronous path prints, so the failed product
		// path and the movie are still named on stderr.
		std::cerr << failure.message;
		if (!failure.message.empty() && failure.message.back() != '\n') std::cerr << std::endl;
		std::cerr << "Continuing with the remaining movies." << std::endl;
		if (failure.movie_index >= 0 && failure.movie_index < (long int)movie_failed.size())
		{
			movie_failed[failure.movie_index] = 1;
			// The per-movie log already claims the product was written: the
			// line is emitted when the write is queued, not when it lands.
			// Record the truth in the same file rather than leaving it.
			const FileName fn_log =
				getOutputFileNames(fn_micrographs[failure.movie_index]).withoutExtension() + ".log";
			std::ofstream trailer(fn_log.c_str(), std::ios::app);
			if (trailer) trailer << "ERROR: " << failure.message << std::endl;
		}
	}
}

namespace {
void requireAggregatePdf(const FileName &filename) {
	std::ifstream input(filename.c_str(), std::ios::binary | std::ios::ate);
	const std::streamoff length = input ? static_cast<std::streamoff>(input.tellg()) : 0;
	if (length < 10) REPORT_ERROR("Aggregate-only incomplete PDF: " + filename);
	input.seekg(0); char magic[5] = {};
	input.read(magic, 5);
	if (std::string(magic, 5) != "%PDF-") REPORT_ERROR("Aggregate-only invalid PDF: " + filename);
	input.seekg(std::max<std::streamoff>(0, length - 1024));
	std::string tail((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
	if (tail.find("%%EOF") == std::string::npos) REPORT_ERROR("Aggregate-only truncated PDF: " + filename);
}
}

void MotioncorrRunner::generateLogFilePDFAndWriteStarFiles(FileName report_out)
{
	if (report_out.empty()) report_out = fn_out;

	long int barstep = XMIPP_MAX(1, fn_ori_micrographs.size() / 60);
	if (verb > 0)
	{
		std::cout << " Generating joint STAR file ... " << std::endl;
		init_progress_bar(fn_ori_micrographs.size());
	}

	// Also write out the output star files
	MDavg.clear();
	MDmov.clear();

	RCTIC(TIMING_W_SCAN);
	for (long int imic = 0; imic < fn_ori_micrographs.size(); imic++)
	{
		// For output STAR file
		FileName fn_avg = getOutputFileNames(fn_ori_micrographs[imic]);
		if (exists(fn_avg))
		{
			MDavg.addObject();
			if (do_dose_weighting && save_noDW)
			{
				FileName fn_avg_wodose = fn_avg.withoutExtension() + "_noDW.mrc";
				MDavg.setValue(EMDL_MICROGRAPH_NAME_WODOSE, fn_avg_wodose);
			}
			if (grouping_for_ps > 0)
			{
				MDavg.setValue(EMDL_CTF_POWER_SPECTRUM, fn_avg.withoutExtension() + "_PS.mrc");
			}
		if (is_tomo)
        	{
			if (even_odd_split)
			{
				FileName even_micrograph = fn_avg.withoutExtension() + "_EVN.mrc";
				FileName odd_micrograph = fn_avg.withoutExtension() + "_ODD.mrc";
				MDavg.setValue(EMDL_MICROGRAPH_EVEN, even_micrograph); 
				MDavg.setValue(EMDL_MICROGRAPH_ODD, odd_micrograph);
			}
			MDavg.setValue(EMDL_MICROGRAPH_PRE_EXPOSURE, pre_exposure_ori_micrographs[imic]);

        	}
                MDavg.setValue(EMDL_MICROGRAPH_NAME, fn_avg);
			MDavg.setValue(EMDL_MICROGRAPH_METADATA_NAME, fn_avg.withoutExtension() + ".star");
			MDavg.setValue(EMDL_IMAGE_OPTICS_GROUP, optics_group_ori_micrographs[imic]);
			FileName fn_star = fn_avg.withoutExtension() + ".star";
			if (exists(fn_star))
			{
				Micrograph mic(fn_star);
				RFLOAT cutoff_frame = (dose_motionstats_cutoff - mic.pre_exposure) / mic.dose_per_frame;
				RFLOAT sum_total = 0.;
				RFLOAT sum_early = 0.;
				RFLOAT sum_late = 0.;

				RFLOAT x = 0., y = 0., xold = 0., yold = 0.;
				for (RFLOAT frame = 1.; frame <= mic.getNframes(); frame+=1.)
				{
					if (mic.getShiftAt(frame, 0., 0., x, y, false, false) != 0)
						continue;
					if (frame >= 2.)
					{
						RFLOAT d = sqrt( (x-xold)*(x-xold) + (y-yold)*(y-yold) );
						sum_total += d;
						if (frame <= cutoff_frame)
						{
							sum_early += d;
						}
						else
						{
							sum_late += d;
						}
					}
					xold = x;
					yold = y;
				}
				MDavg.setValue(EMDL_MICROGRAPH_ACCUM_MOTION_TOTAL, sum_total);
				MDavg.setValue(EMDL_MICROGRAPH_ACCUM_MOTION_EARLY, sum_early);
				MDavg.setValue(EMDL_MICROGRAPH_ACCUM_MOTION_LATE, sum_late);
			}

		}

		if (verb > 0 && imic % 60 == 0) progress_bar(imic);

	}

    RCTOC(TIMING_W_SCAN);
    if (verb > 0) progress_bar(fn_ori_micrographs.size());

	// Write out STAR files at the end
	// In the opticsMdt, set EMDL_MICROGRAPH_PIXEL_SIZE (i.e. possibly binned pixel size) for SPA and EMDL_TOMO_TILT_SERIES_PIXEL_SIZE for STA
	// Keep EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE for MTF correction
	if (is_tomo)
    {
        FOR_ALL_OBJECTS_IN_METADATA_TABLE(tomogramSet.globalTable)
        {
            RFLOAT my_angpix;
            tomogramSet.globalTable.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, my_angpix);
            my_angpix *= bin_factor;
            tomogramSet.globalTable.setValue(EMDL_TOMO_TILT_SERIES_PIXEL_SIZE, my_angpix);
        }
        if (tomogramSet.globalTable.containsLabel(EMDL_MICROGRAPH_PIXEL_SIZE))
            tomogramSet.globalTable.deactivateLabel(EMDL_MICROGRAPH_PIXEL_SIZE);
        tomogramSet.convertBackFromSingleMetaDataTable(MDavg);
        if (aggregate_only)
            tomogramSet.write(report_out+"corrected_tilt_series.star", fn_out);
        else
            tomogramSet.write(report_out+"corrected_tilt_series.star");
        if (verb > 0 && !aggregate_only) std::cout << " Written: " << fn_out << "corrected_tilt_series.star" << std::endl;
    }
    else
    {
        FOR_ALL_OBJECTS_IN_METADATA_TABLE(obsModel.opticsMdt)
	    {
            RFLOAT my_angpix;
            obsModel.opticsMdt.getValue(EMDL_MICROGRAPH_ORIGINAL_PIXEL_SIZE, my_angpix);
            my_angpix *= bin_factor;
            obsModel.opticsMdt.setValue(EMDL_MICROGRAPH_PIXEL_SIZE, my_angpix);
    	}
        obsModel.save(MDavg, report_out + "corrected_micrographs.star", "micrographs");
        if (verb > 0 && !aggregate_only) std::cout << " Written: " << fn_out << "corrected_micrographs.star" << std::endl;
    }

	if (do_skip_report_pdf) return;

	if (verb > 0) std::cout << " Now generating logfile.pdf ... " << std::endl;

	// Now generate EPS plot with histograms and combine all EPS into a logfile.pdf
	std::vector<EMDLabel> plot_labels;
	plot_labels.push_back(EMDL_MICROGRAPH_ACCUM_MOTION_TOTAL);
	plot_labels.push_back(EMDL_MICROGRAPH_ACCUM_MOTION_EARLY);
	plot_labels.push_back(EMDL_MICROGRAPH_ACCUM_MOTION_LATE);
	FileName fn_eps, fn_eps_root = report_out + "corrected_micrographs";
	std::vector<FileName> all_fn_eps;
	RCTIC(TIMING_W_HISTEPS);
	for (int i = 0; i < plot_labels.size(); i++)
	{
		EMDLabel label = plot_labels[i];
		if (MDavg.containsLabel(label))
		{
			// Values for all micrographs
			CPlot2D *plot2Db=new CPlot2D(EMDL::label2Str(label) + " for all micrographs");
			MDavg.addToCPlot2D(plot2Db, EMDL_UNDEFINED, label, 1.);
			plot2Db->SetDrawLegend(false);
			fn_eps = fn_eps_root + "_all_" + EMDL::label2Str(label) + ".eps";
			plot2Db->OutputPostScriptPlot(fn_eps);
			all_fn_eps.push_back(fn_eps);
			delete plot2Db;
			if (MDavg.numberOfObjects() > 3)
			{
				// Histogram
				std::vector<RFLOAT> histX, histY;
				CPlot2D *plot2D=new CPlot2D("");
				MDavg.columnHistogram(label,histX,histY, 0, plot2D);
				fn_eps = fn_eps_root + "_hist_" + EMDL::label2Str(label) + ".eps";
				plot2D->OutputPostScriptPlot(fn_eps);
				all_fn_eps.push_back(fn_eps);
				delete plot2D;
			}
		}
	}
	RCTOC(TIMING_W_HISTEPS);
	if (do_skip_logfile)
	{

		// Just have the overall headers only in the output PDF file
		RCTIC(TIMING_W_GS_LOGFILE);
		joinMultipleEPSIntoSinglePDF(report_out + "logfile.pdf", all_fn_eps, aggregate_only);
		if (aggregate_only) requireAggregatePdf(report_out + "logfile.pdf");
		RCTOC(TIMING_W_GS_LOGFILE);

	}
	else
	{

		// header.pdf and batch.pdf read disjoint EPS sets and write different
		// files, so the two Ghostscript passes run at the same time. Each is a
		// separate single-threaded process; the shorter one (header) then costs
		// nothing.
		const std::vector<FileName> header_fn_eps = all_fn_eps;

		// Combine all EPS into a single logfile.pdf
		// Only loop over fn_micrographs, not fn_ori_micrographs, so only the new ones for do_at_most or only_do_unfinished
		all_fn_eps.clear();
		FileName fn_prev="";
		if (aggregate_only) {
			// Exact original order, with no directory glob admitting stale/unassigned
			// plots. Complete preflight already verified every requested movie.
			for (const FileName &movie : fn_ori_micrographs)
				all_fn_eps.push_back(fn_out + movie.withoutExtension() + "_shifts.eps");
		}
		for (long int i = 0; !aggregate_only && i < fn_micrographs.size(); i++)
		{
			if (fn_prev != fn_micrographs[i].beforeLastOf("/"))
			{
				fn_prev = fn_micrographs[i].beforeLastOf("/");
				all_fn_eps.push_back(fn_out + fn_prev+"/*.eps");
			}
		}

		// Whether an all_batches.pdf from an earlier run is going to be prepended
		// to this run's batches (--only_do_unfinished, incremental runs). Asked
		// once, before any report thread starts: the batch pass below writes
		// all_batches.pdf, so asking again afterwards always answers yes. Both
		// the logfile.pdf render choice and fn_pdfs follow from this one answer.
		const bool prior_all_batches = !aggregate_only && exists(report_out + "all_batches.pdf");

		RCTIC(TIMING_W_GS_HEADER);
		// joinMultipleEPSIntoSinglePDF reports its own failures and falls back
		// to an empty PDF, so it has no result to return; anything that does
		// escape it is captured here rather than reaching a std::thread
		// boundary, where it would be std::terminate.
		std::exception_ptr header_failure;
		std::thread header_thread([&]() {
			try { joinMultipleEPSIntoSinglePDF(report_out + "header.pdf", header_fn_eps, aggregate_only); }
			catch (...) { header_failure = std::current_exception(); }
		});
		// The batch pass below is not noexcept: joinMultipleEPSIntoSinglePDF
		// falls back to touch() when Ghostscript fails, and touch() REPORT_ERRORs
		// if the ofstream will not open. Unwinding through a still-joinable
		// std::thread is an unconditional std::terminate, so the job would abort
		// instead of reporting a failed PDF -- with every micrograph and STAR
		// already correctly written. joinable() means "not yet joined", not
		// "still running", so this is needed even when the header pass finished
		// long ago.
		struct ReportThreadJoiner {
			std::thread &t;
			~ReportThreadJoiner() { if (t.joinable()) t.join(); }
		} header_joiner{header_thread};

		// logfile.pdf is exactly header_fn_eps followed by all_fn_eps whenever
		// no all_batches.pdf from an earlier run is going to be prepended: in
		// aggregate mode fn_pdfs below never admits one, and in the normal path
		// there is none on disk. Concatenating header.pdf onto this run's
		// all_batches.pdf then makes Ghostscript re-render, as PDF, content
		// this process is already holding as EPS. Rendering it once from the
		// EPS instead, alongside the batch pass, is page-for-page identical and
		// takes the concatenation off the critical path. When an earlier
		// all_batches.pdf exists it can carry batches whose EPS this run does
		// not have, so the concatenation stays.
		const bool logfile_from_eps = !prior_all_batches;
		std::vector<FileName> logfile_fn_eps;
		std::exception_ptr logfile_failure;
		std::thread logfile_thread;
		if (logfile_from_eps)
		{
			logfile_fn_eps = header_fn_eps;
			logfile_fn_eps.insert(logfile_fn_eps.end(), all_fn_eps.begin(), all_fn_eps.end());
			logfile_thread = std::thread([&]() {
				// The concatenation this replaces ignores its result outside
				// aggregate mode and leaves no logfile.pdf when it fails, so a
				// failed render must neither fail the job there nor leave an
				// empty placeholder. Aggregate mode is strict and still throws.
				try { joinMultipleEPSIntoSinglePDF(report_out + "logfile.pdf", logfile_fn_eps, aggregate_only, false); }
				catch (const RelionError &) { if (aggregate_only) logfile_failure = std::current_exception(); }
				catch (...) { logfile_failure = std::current_exception(); }
			});
		}
		ReportThreadJoiner logfile_joiner{logfile_thread};

		RCTIC(TIMING_W_GS_BATCH);
		joinMultipleEPSIntoSinglePDF(report_out + "batch.pdf", all_fn_eps, aggregate_only);
		RCTOC(TIMING_W_GS_BATCH);

		header_thread.join();
		RCTOC(TIMING_W_GS_HEADER);
		if (logfile_thread.joinable()) logfile_thread.join();
		// The concatenation this replaces left no argument list behind, so the
		// normal path's output inventory must not gain one. Aggregate mode has
		// always kept it; publication there expects it.
		if (logfile_from_eps && !aggregate_only) std::remove((report_out + "logfile.pdf.lst").c_str());
		if (header_failure) std::rethrow_exception(header_failure);
		if (logfile_failure) std::rethrow_exception(logfile_failure);

		// Concatenate all PDFs of the batches
		std::vector<FileName> fn_pdfs;
		if (prior_all_batches) fn_pdfs.push_back(report_out + "all_batches.pdf");
		fn_pdfs.push_back(report_out + "batch.pdf");
		RCTIC(TIMING_W_GS_ALLB);
		if (!concatenatePDFfiles(report_out + "all_batches.pdf", fn_pdfs) && aggregate_only)
			REPORT_ERROR("Aggregate-only batch PDF concatenation failed.");
		RCTOC(TIMING_W_GS_ALLB);

		// Put header in front of comabined batches. When logfile.pdf was built
		// from the EPS above, re-deriving it here would only overwrite it with
		// the same pages at the price of a second render.
		RCTIC(TIMING_W_GS_LOGFILE);
		if (!logfile_from_eps)
		{
			// Same contract as the EPS-direct render: a failed logfile.pdf leaves
			// no partial or earlier file behind. Not reachable in aggregate mode.
			if (!concatenatePDFfiles(report_out + "logfile.pdf", report_out + "header.pdf", report_out + "all_batches.pdf"))
				removeRegularFileIfPresent(report_out + "logfile.pdf");
		}
		if (aggregate_only) {
			requireAggregatePdf(report_out + "header.pdf");
			requireAggregatePdf(report_out + "batch.pdf");
			requireAggregatePdf(report_out + "logfile.pdf");
		}
		RCTOC(TIMING_W_GS_LOGFILE);

	}


	if (verb > 0 && !aggregate_only)
	{
		std::cout << " Done! Written: " << fn_out << "logfile.pdf" << std::endl;
	}
}

// The text parser consumes the exact bytes that form the cache key. Keeping the
// stream parser separate avoids reopening a mutable path after checking its key.
static void fillTextDefectMask(MultidimArray<bool> &bBad,
                              const FileName &fn_defect, std::istream &f_defect);

static std::string readDefectTextSnapshot(const FileName &fn_defect)
{
	// std::filebuf on libc++ can turn a directory read error into ordinary
	// EOF. fread/ferror preserve that distinction for the snapshot reader.
	std::unique_ptr<FILE, decltype(&std::fclose)> input(
		std::fopen(fn_defect.c_str(), "rb"), &std::fclose);
	if (!input)
		REPORT_ERROR("Failed to open a defect file: " + fn_defect);
	std::string bytes;
	char buffer[8192];
	while (true) {
		const size_t count = std::fread(buffer, 1, sizeof(buffer), input.get());
		bytes.append(buffer, count);
		if (std::ferror(input.get()))
			REPORT_ERROR("Failed to read the defect file " + fn_defect + ": the path opened but could not be read.");
		if (std::feof(input.get())) break;
	}

	return bytes;
}

const MultidimArray<bool>& MotioncorrRunner::getDefectPremask(
	int nx, int ny,
	const FileName &fn_defect,
	const FileName &fn_gain_reference,
	const MultidimArray<float> &Igain,
	int n_threads
) {
	// Only the STATIC part of the mask is cached: the external defect file and
	// the gain-zero pixels. Automatically detected hot pixels are a property of
	// this movie's unaligned sum and are added by the caller to its own copy,
	// which operator= deep-copies, so they can never enter the cache.
	//
	// Text files are keyed by exact content, read once and parsed from that same
	// snapshot. Size and timestamps cannot establish content identity. Image
	// maps keep the original per-movie reader path and are not reused: those
	// readers reopen paths (and some formats have a separate header/data file).
	const bool text_defect = fn_defect != "" && fn_defect.getExtension() == "txt";
	const bool defect_identity_known = fn_defect == "" || text_defect;
	auto invalidate = [&]() {
		defect_premask_valid = false;
		defect_premask_fn = "";
		std::string().swap(defect_premask_defect_bytes);
		defect_premask_gain_fn = "";
		defect_premask_gain_gen = 0;
		defect_premask_nx = 0;
		defect_premask_ny = 0;
		defect_premask.clear();
		std::vector<int>().swap(defect_premask_indices);
	};
	std::string defect_bytes;
	try {
		if (text_defect) defect_bytes = readDefectTextSnapshot(fn_defect);
	} catch (...) {
		invalidate();
		throw;
	}

	const bool premask_hit = defect_premask_valid &&
	                         defect_identity_known &&
	                         defect_premask_fn == fn_defect &&
	                         defect_premask_defect_bytes == defect_bytes &&
	                         defect_premask_gain_fn == fn_gain_reference &&
	                         defect_premask_gain_gen == gain_cache_generation &&
	                         defect_premask_nx == nx &&
	                         defect_premask_ny == ny;
	if (!premask_hit)
	{
		// Invalidate the keys before any work, so an exception leaves no stale
		// or half-built premask advertised as valid.
		invalidate();

		MultidimArray<bool> new_premask(ny, nx);
		new_premask.initZeros();
		std::vector<int> new_indices;
		if (text_defect)
		{
			std::istringstream snapshot(defect_bytes);
			fillTextDefectMask(new_premask, fn_defect, snapshot);
		}
		else if (fn_defect != "")
		{
			fillDefectMask(new_premask, fn_defect, n_threads);
		}
		if (fn_gain_reference != "")
		{
			const bool collect_inline = (fn_defect == "");
			FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Igain)
			{
				if (DIRECT_MULTIDIM_ELEM(Igain, n) == 0)
				{
					DIRECT_MULTIDIM_ELEM(new_premask, n) = true;
					if (collect_inline) new_indices.push_back((int)n);
				}
			}
		}
		if (fn_defect != "")
		{
			FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(new_premask)
				if (DIRECT_MULTIDIM_ELEM(new_premask, n)) new_indices.push_back((int)n);
		}
		// Published only once the mask is complete; transfer ownership without
		// allocating and page-faulting a second full-frame mask.
		defect_premask.takeBufferFrom(new_premask);
		defect_premask_indices.swap(new_indices);
		defect_premask_fn = fn_defect;
		defect_premask_defect_bytes = std::move(defect_bytes);
		defect_premask_gain_fn = fn_gain_reference;
		defect_premask_gain_gen = gain_cache_generation;
		defect_premask_nx = nx;
		defect_premask_ny = ny;
		defect_premask_valid = defect_identity_known;
	}
	return defect_premask;
}

const MultidimArray<float>& MotioncorrRunner::gainReferenceFor(bool is_eer, EERRenderer &renderer,
                                                              int nx, int ny)
{
	// Miss on anything that changes what the gain array should contain. The EER
	// gain is derived from the renderer's detector geometry and the upsampling
	// factor, so it is only reusable when both match as well as the path.
	const bool hit = gain_cache_filled &&
	                 gain_cache_name == fn_gain_reference &&
	                 gain_cache_is_eer == is_eer &&
	                 gain_cache_nx == nx && gain_cache_ny == ny &&
	                 (!is_eer || gain_cache_eer_upsampling == eer_upsampling);
	if (!hit)
	{
		// Only ever refilled here, at the top of a movie, so the raw pointers
		// taken into this array further down cannot be invalidated under them.
		gain_cache_filled = false;
		if (is_eer)
			renderer.loadEERGain(fn_gain_reference, gain_cache());
		else
		{
			// A short raw MRC leaves the rest of the array unread, and the size check below
			// sees only the header, so the stale data would be multiplied into every movie.
			if (gain_cache.read(fn_gain_reference) < 0)
				REPORT_ERROR("Failed to read the gain reference " + fn_gain_reference +
				             ": the file is truncated or unreadable.");
		}
		if (XSIZE(gain_cache()) != nx || YSIZE(gain_cache()) != ny)
			REPORT_ERROR("The size of the image and the size of the gain reference do not match. Make sure the gain reference has been rotated if necessary.");
		gain_cache_name = fn_gain_reference;
		gain_cache_is_eer = is_eer;
		gain_cache_nx = nx;
		gain_cache_ny = ny;
		gain_cache_eer_upsampling = eer_upsampling;
		gain_cache_filled = true;
		gain_cache_generation = s_global_gain_generation.fetch_add(1, std::memory_order_relaxed);
	}
	return gain_cache();
}

bool MotioncorrRunner::gainIdentityResolvedFor(int nx, int ny) const
{
	return gain_cache_filled && gain_cache_generation != 0 &&
	       gain_cache_name == fn_gain_reference &&
	       gain_cache_nx == nx && gain_cache_ny == ny;
}

#ifdef _CUDA_ENABLED
// MOTIONCORR_PATCH_BATCH: unset = batched patch alignment with up to 4 patches
// per chunk (fewer if device memory is short); 0 = per-patch alignment only;
// N > 0 = at most N patches per chunk. Larger chunks made the stage only ~1 ms
// faster on the tutorial data and cost more in release and dose weighting
// (docs/batched_patch_alignment.md).
static int patchBatchCap() {
	const char *env = getenv("MOTIONCORR_PATCH_BATCH");
	if (!env) return 4;
	char *end = nullptr;
	const long value = strtol(env, &end, 10);
	if (end == env || *end != '\0' || value < 0 || value > 4096)
		REPORT_ERROR(std::string("Invalid MOTIONCORR_PATCH_BATCH: ") + env);
	return (int)value;
}
#endif

bool MotioncorrRunner::executeOwnMotionCorrection(Micrograph &mic, int effective_expected_frames) {
	timeval movie_start_time;
	gettimeofday(&movie_start_time, NULL);
	FileName fn_mic = mic.getMovieFilename();
	FileName fn_avg = getOutputFileNames(fn_mic);
	FileName fn_avg_noDW = fn_avg.withoutExtension() + "_noDW.mrc";
	FileName fn_log = fn_avg.withoutExtension() + ".log";
	FileName fn_ps = fn_avg.withoutExtension() + "_PS.mrc";
	std::ofstream logfile;
	logfile.open(fn_log);

	// EER and compressed MRC related things
	// TODO: will be refactored
	EERRenderer renderer;
	const bool isEER = EERRenderer::isEER(fn_mic);
	CompressedMRCReader compressedMRCreader;
	const bool isCompressedMRC = compressedMRCreader.isCompressedMRC(fn_mic);

	int n_io_threads = n_threads;
	logfile << "Working on " << fn_mic << " with " << n_threads << " thread(s)." << std::endl << std::endl;
	if (max_io_threads > 0 && n_io_threads > max_io_threads)
	{
		n_io_threads = max_io_threads;
		logfile << "Limitted the number of IO threads per movie to " << n_io_threads << " thread(s)." << std::endl;
	}

	Image<float> Ihead, Iref, Iref_odd, Iref_even;
	std::vector<MultidimArray<fComplex> > Fframes;
	std::vector<Image<float> > Iframes;
	// Issue #85 lane C: native sample staging for TIFF and raw MRC integer input on
	// the resident CUDA path. Holds the decoded movie in its file sample type (half
	// the bytes of Iframes for a 16-bit file, a quarter for an 8-bit one) until the
	// device has expanded it. Exactly one of these is non-empty, and only on the
	// compact route; all are empty on every other path. The signed pair is raw MRC
	// mode 1 and mode 0.
	std::vector<Image<unsigned short> > Iframes_u16;
	std::vector<Image<unsigned char> > Iframes_u8;
	std::vector<Image<short> > Iframes_s16;
	std::vector<Image<signed char> > Iframes_s8;
	// Own those frames' pixels as one mapping each; see NativeMovieStaging. Movie
	// scoped, so a throw anywhere below still returns the pages. Declared AFTER
	// the frame vectors on purpose: release() writes through the frames it bound,
	// so it has to run before those vectors are destroyed.
	NativeU16MovieStaging u16_staging;
	NativeU8MovieStaging u8_staging;
	NativeS16MovieStaging s16_staging;
	NativeS8MovieStaging s8_staging;
	std::vector<int> frames; // 0-indexed

	RFLOAT output_angpix = angpix * bin_factor;
	RFLOAT prescaling = 1;

	const int hotpixel_sigma = 6;
	const int fit_rmsd_threshold = 10; // px
	int nx, ny, nn;

	// Check image size
	if (isEER)
	{
		renderer.read(fn_mic, eer_upsampling);
		nx = renderer.getWidth(); ny = renderer.getHeight();
		nn = renderer.getNFrames() / eer_grouping; // remaining frames are truncated
	}
	else if (isCompressedMRC)
	{
		compressedMRCreader.read(fn_mic, n_io_threads);
		nx = XSIZE(compressedMRCreader.Ihead()); ny = YSIZE(compressedMRCreader.Ihead());
		nn = NSIZE(compressedMRCreader.Ihead());
	}
	else
	{
		Ihead.read(fn_mic, false, -1, false, true); // select_img -1, mmap false, is_2D true
		nx = XSIZE(Ihead()); ny = YSIZE(Ihead()); nn = NSIZE(Ihead());

	}

	if (effective_expected_frames > 0 && nn != effective_expected_frames)
	{
		REPORT_ERROR("Movie " + fn_mic + " frame count mismatch: expected " +
		             integerToString(effective_expected_frames) + " frames, but decoded " +
		             integerToString(nn) + " frames.");
	}

	// Which frame to use?
	logfile << "Movie size: X = " << nx << " Y = " << ny << " N = " << nn << std::endl;
	logfile << "Frames to be used:";
	for (int i = 0; i < nn; i++) {
		// For users, all numbers are 1-indexed. Internally they are 0-indexed.
		int frame = i + 1;
		if (frame < first_frame_sum) continue;
		if (last_frame_sum > 0 && frame > last_frame_sum) continue;
		frames.push_back(i);
		logfile << " " << frame;
	}
	logfile << std::endl;

	const int n_frames = frames.size();
	Iframes.resize(n_frames);
	Fframes.resize(n_frames);

	std::vector<RFLOAT> xshifts(n_frames), yshifts(n_frames);

	// Setup grouping
	logfile << "Frame grouping: n_frames = " << n_frames << ", requested group size = " << group << std::endl;
	const int n_groups = n_frames / group;
	if (n_groups < 3)
	{
		std::cerr << "Skipped " << fn_mic << ": too few frames (" << n_groups << " < 3) after grouping . Probably the movie is truncated or you made a mistake in frame grouping." << std::endl;
		return false;
	}
	int n_remaining = n_frames % group;
	std::vector<int> group_start(n_groups, 0), group_size(n_groups, group);
	while (n_remaining > 0) {
		for (int i = n_groups - 1; i >= 1 && n_remaining > 0; i--) {
			// Do not expand the first group, where the motion is largest.
			group_size[i]++;
			n_remaining--;
		}
	}
	for (int i = 1; i < n_groups; i++) {
		group_start[i] = group_start[i - 1] + group_size[i - 1];
	}
	logfile << " | ";
	for (int i = 0, igroup = 0; i < n_frames; i++) {
		logfile << frames[i] + 1 << " "; // make 1-indexed
		if (i == group_start[igroup] + group_size[igroup] - 1) {
			logfile << "| ";
			igroup++;
		}
	}
	logfile << std::endl;
	if (n_frames % group != 0) {
		logfile << "Some groups contain more than the requested number of frames (" << group << ") because the number of frames (" << n_frames << ") was not divisible." << std::endl;
		logfile << "If you want to ignore remaining frame(s) instead, use --last_frame_sum to discard last frame(s)." << std::endl;
	}
	logfile << "interpolate_shifts = " << interpolate_shifts << std::endl;
	if (local_interp_cubic) logfile << "local_interp = cubic" << std::endl;
	if (motion_engine == MotionEngineV2::ENGINE_V2) {
		const char *fit_name = (v2_fit_mode == MotionEngineV2::FIT_OLS) ? "ols"
			: (v2_fit_mode == MotionEngineV2::FIT_B2_OLS) ? "b2_ols" : "huber";
		logfile << "motion_engine = v2 (v2_fit_mode=" << fit_name << ")" << std::endl;
	}
	logfile << std::endl;

	// Read gain reference
	MC_STAGE("read gain");
	RCTIC(TIMING_READ_GAIN);
	// Bound to the cached array; empty when no gain was requested.
	static const MultidimArray<float> no_gain;
	const MultidimArray<float> &Igain = (fn_gain_reference != "")
	                                  ? gainReferenceFor(isEER, renderer, nx, ny)
	                                  : no_gain;
	if (fn_gain_reference != "") {
		// Checked on every movie, hit or miss. This is the only guard that the
		// gain matches this movie, and the fused gain-and-sum loop below indexes
		// it through a raw pointer, so a stale size would read out of bounds.
		if (XSIZE(Igain) != nx || YSIZE(Igain) != ny) {
			std::cerr << "fn_mic: " << fn_mic << " nx = " << nx << " ny = " << ny << " gain nx = " << XSIZE(Igain) << " gain ny = " << YSIZE(Igain) <<  std::endl;
			REPORT_ERROR("The size of the image and the size of the gain reference do not match. Make sure the gain reference has been rotated if necessary.");
		}
	}
	RCTOC(TIMING_READ_GAIN);
	MC_STAGE("session and device ingest");

	// Issue #85 lane C. Set below, once the CUDA session state is known: the
	// compact arm is only worth its host mapping when a resident session will
	// actually consume it. Declared out here because expand_compact_to_float()
	// reads it on the CPU-only path too.
	//
	// One variable rather than one bool per width: the sites below all ask "is a
	// compact movie live, and in which sample type", and two independent bools
	// would make "both set" representable and silently wrong.
	enum CompactStage { COMPACT_NONE, COMPACT_U8, COMPACT_U16, COMPACT_S8, COMPACT_S16 };
	CompactStage compact_stage = COMPACT_NONE;
	auto compactStageName = [](CompactStage stage) {
		return stage == COMPACT_U8 ? "uint8" : stage == COMPACT_U16 ? "uint16"
		     : stage == COMPACT_S8 ? "int8" : "int16";
	};

#ifdef _CUDA_ENABLED
    // Legacy early-binning/nonresident FFT preparation may retain a real-frame
    // cache. Its normal release at skip_fitting is insufficient if a patch throws.
    // Keep ownership bounded to this movie even on the final failed movie.
    struct MovieFrameCacheGuard {
        ~MovieFrameCacheGuard() { cudaReleaseCachedFrames(); }
    } movie_frame_cache_guard;
	std::unique_ptr<CudaMovieSession> movie_session;
	// A preprocessing failure may be recoverable, but releasing its resources can
	// itself expose a fatal asynchronous error. Inspect the retained state AFTER
	// release and BEFORE destroying it or materializing/re-dispatching the movie.
	auto refuse_fallback_if_fatal = [&](const CudaFailureState &failure, const char *boundary) {
		const CudaRetryDecision decision = cudaRetryDecisionFor(failure, cudaGetLastError());
		if (decision.verdict == CUDA_RETRY_FATAL) {
			const std::string origin = failure.isPoisoned()
			    ? std::string(failure.fatalStage()) + ":" + integerToString(failure.fatalLine())
			    : "pending on this thread";
			REPORT_ERROR_STR("CUDA device became unusable during " << boundary << " for " << fn_mic
			                 << ": " << cudaGetErrorString(decision.decisive)
			                 << " (recorded at " << origin << "). First failure at "
			                 << failure.firstStage() << ":" << failure.firstLine()
			                 << ". Refusing CPU fallback after a fatal device error.");
		}
	};
	auto discard_preprocessing_session = [&](const char *boundary) {
		if (!movie_session) return;
		movie_session->release();
		refuse_fallback_if_fatal(movie_session->getFailureState(), boundary);
		movie_session.reset();
	};
	// Issue #226 D1. A failed cudaMalloc checked by HANDLE_ERROR (cudaAlignPatch*,
	// and its cuFFT plan creation) throws without reading the thread's last-error
	// slot, so cudaErrorMemoryAllocation stays pending and the next movie's first
	// HANDLE_ERROR(cudaGetLastError()) reports it as that movie's own failure.
	// When this movie leaves by exception, release the session and decide from its
	// preserved state plus the pending slot, as discard_preprocessing_session does:
	// clear the slot only when the verdict is recoverable. A poisoning code is left
	// pending, exactly as before. Runs only on unwind; the healthy path is unchanged.
	struct FailedMovieCudaErrorGuard {
		std::unique_ptr<CudaMovieSession> &session;
		const int uncaught_at_entry;
		~FailedMovieCudaErrorGuard() {
			if (std::uncaught_exceptions() == uncaught_at_entry) return;
			const CudaFailureState no_session{};
			if (session) session->release();
			const CudaRetryDecision decision = cudaRetryDecisionFor(
			    session ? session->getFailureState() : no_session, cudaPeekAtLastError());
			if (decision.verdict == CUDA_RETRY_PERMITTED)
				(void)cudaGetLastError();
		}
	} failed_movie_cuda_error_guard{movie_session, std::uncaught_exceptions()};
	// GPU early binning: the resident session ingests, corrects and sums the movie at
	// its own size, then Fourier-crops every frame's spectrum to the binned size on
	// the device (CudaMovieSession::computeGlobalForwardFFT). The binned size is the
	// one the early-binning block below computes. Odd or degenerate binned sizes are
	// left to that block, which reports them after preprocessing as it always has.
	int session_bin_nx = 0, session_bin_ny = 0;
	if (use_gpu && early_binning && bin_factor > 1) {
		const int bx = (int)(nx / bin_factor), by = (int)(ny / bin_factor);
		if (bx >= 2 && by >= 2 && bx % 2 == 0 && by % 2 == 0) {
			session_bin_nx = bx;
			session_bin_ny = by;
		}
	}
	if (use_gpu && (!early_binning || session_bin_nx > 0)) {
		StageScope session_scope("session setup");
		movie_session = std::make_unique<CudaMovieSession>(nx, ny, n_frames, gpu_id, logfile,
		                                                    session_bin_nx, session_bin_ny);
		// The device gain copy may outlive this session; the generation is what
		// makes reusing it safe across movies. It is only an identity because
		// gainReferenceFor() ran earlier in this function, for this movie's
		// geometry. Assert that ordering rather than rely on line order.
		if (fn_gain_reference != "" && !gainIdentityResolvedFor(nx, ny))
			REPORT_ERROR("Gain identity was not resolved before the CUDA session was given a gain generation for "
			             + fn_mic + ". The device gain retention key would not describe this movie's gain.");
		movie_session->setGainGeneration(fn_gain_reference != "" ? gain_cache_generation : 0);
		if (!movie_session->initialize()) {
			discard_preprocessing_session("session initialization");
			logfile << "WARNING: Failed to initialize CUDA movie session, falling back to streaming pipeline." << std::endl;
		}
	}

	bool nvcomp_ingested = false;
	MovieIngestStatus ingest_status = MovieIngestStatus::NotApplicable;
	if (ingest_mode != INGEST_COMPACT && ingest_mode != INGEST_FLOAT &&
	    movie_session && !isEER && !isCompressedMRC) {
		const MultidimArray<float> *gain_ptr = (fn_gain_reference != "") ? &Igain : nullptr;
		StageScope ingest_scope("device ingest");
		ingest_status = movie_session->ingestMovie(fn_mic, frames, gain_ptr, n_io_threads);
	}
	// Each outcome gets its own response. Collapsing them into one bool is what
	// let a poisoned context and an unsupported encoding take the same path.
	switch (ingest_status) {
	case MovieIngestStatus::Success:
		nvcomp_ingested = true;
		break;
	case MovieIngestStatus::FatalDeviceFailure:
		// Do not fall back: a CPU or re-dispatched CUDA attempt after a fatal
		// device error is exactly what #115's ownership model refuses.
		discard_preprocessing_session("device movie ingestion");
		REPORT_ERROR("The CUDA context became unusable during device ingestion of " + fn_mic
		             + ". Refusing any fallback after a fatal device error.");
		break;
	case MovieIngestStatus::RecoverableFailure:
		// The attempt touched the device and failed without poisoning it. The
		// host reader below re-reads the movie from the immutable file, and
		// applyGainDefectsAndSum overwrites d_Iframes and d_Isum in full, so a
		// partially written device movie is not a hazard.
		logfile << "Device ingestion failed recoverably for " << fn_mic
		        << "; re-reading the movie with the host reader." << std::endl;
		break;
	case MovieIngestStatus::NotApplicable:
		break;
	}
	if (ingest_mode == INGEST_NVCOMP && !nvcomp_ingested)
		REPORT_ERROR("--ingest nvcomp was requested but the device ingest did not run for "
		             + fn_mic + ". Either this build has no nvCOMP, there is no resident CUDA "
		             "session, or the encoding is not one the fast path accepts. Refusing to "
		             "continue on a different path under a pinned --ingest.");

	// Composed ingest routing (#126 fast path over the #118/#125 fallback). Exactly
	// one of three paths runs for a healthy movie:
	//   eligible Deflate TIFF and nvCOMP available -> device ingest, above;
	//   otherwise eligible 8/16-bit TIFF or raw MRC -> compact host native staging;
	//   otherwise                                  -> main's float host reader.
	// Deciding the compact arm here, after the session exists, is what lets it
	// require a live session. PR125 had to approximate that with
	// use_gpu && !early_binning and then widen again when initialize() failed,
	// which bound and released a movie-sized mapping for nothing.
	//
	// The admitted types are named, not derived from a width. SShort shares
	// bitsPerSample == 16 and SChar shares bitsPerSample == 8, but both wrap
	// negatives through a different cast; the packed 4-bit K2/K3 format also
	// reports bitsPerSample == 8 while doubling the logical width, and rwTIFF
	// gives it its own UHalf type rather than UChar. Whatever LibTIFF can decode
	// into one of these two sample types is eligible here regardless of codec,
	// strip geometry or predictor -- the decode is LibTIFF's, so this route
	// inherits its codec semantics instead of reimplementing them.
	//
	// EER (#193) is rendered on the host straight into uint16 and takes the same
	// route. A pixel gets at most one count per fraction (decoded positions are
	// strictly increasing), except 4K -> 2K, where four source pixels merge into
	// one. So a group holds at most eer_grouping counts, or 4 * eer_grouping at
	// upsampling -1. Anything that could exceed uint16 stays on the float path,
	// because the renderer's ++ would wrap silently.
	const long long eer_max_count = (long long)eer_grouping * (eer_upsampling == -1 ? 4 : 1);
	const bool eer_fits_u16 = isEER && eer_max_count <= 65535;
	if (isEER && !eer_fits_u16 && ingest_mode != INGEST_FLOAT && movie_session)
		logfile << "EER grouping " << eer_grouping << " at upsampling " << eer_upsampling
		        << " can exceed 65535 counts per pixel; using the float movie." << std::endl;
	if (ingest_mode != INGEST_FLOAT &&
	    !nvcomp_ingested && movie_session && eer_fits_u16) {
		compact_stage = COMPACT_U16;
		u16_staging.bind(Iframes_u16, n_frames, ny, nx);
		logfile << "Staging this movie as native unsigned 16-bit; the integer to float "
		        << "expansion and the gain are applied on the device; host staging is one "
		        << "mapping of " << u16_staging.bytes() << " bytes for " << n_frames
		        << " x " << nx << " x " << ny << " samples, released before any float "
		        << "movie is materialized." << std::endl;
	}
	// Raw (uncompressed) MRC joins the TIFF route for the types its reader yields without a
	// float conversion: mode 6 UShort, and mode 0 / mode 1, which are SChar / SShort.
	// Those two are staged in their own signed type, so the device sign-extends
	// exactly as castPage2T does on the host. Float MRC gains nothing from staging.
	const bool compact_tif = ((FileName)fn_mic.getFileFormat()).contains("tif") &&
	                         (Ihead.dataType() == UShort || Ihead.dataType() == UChar);
	const bool compact_mrc = ((FileName)fn_mic.getFileFormat()).contains("mrc") &&
	                         (Ihead.dataType() == UShort || Ihead.dataType() == SChar ||
	                          Ihead.dataType() == SShort);
	if (ingest_mode != INGEST_FLOAT &&
	    !nvcomp_ingested && movie_session && !isEER && !isCompressedMRC &&
	    (compact_tif || compact_mrc)) {
		size_t staged_bytes = 0;
		const char *width_name = "";
		switch (Ihead.dataType()) {
		case UShort:
			compact_stage = COMPACT_U16;
			u16_staging.bind(Iframes_u16, n_frames, ny, nx);
			staged_bytes = u16_staging.bytes();
			width_name = "unsigned 16-bit";
			break;
		case SShort:
			compact_stage = COMPACT_S16;
			s16_staging.bind(Iframes_s16, n_frames, ny, nx);
			staged_bytes = s16_staging.bytes();
			width_name = "signed 16-bit";
			break;
		case SChar:
			compact_stage = COMPACT_S8;
			s8_staging.bind(Iframes_s8, n_frames, ny, nx);
			staged_bytes = s8_staging.bytes();
			width_name = "signed 8-bit";
			break;
		default:
			compact_stage = COMPACT_U8;
			u8_staging.bind(Iframes_u8, n_frames, ny, nx);
			staged_bytes = u8_staging.bytes();
			width_name = "unsigned 8-bit";
			break;
		}
		// One line, and the 16-bit wording keeps the exact prefix
		// tools/support_matrix.py filters on. A second line would make every
		// compact-staged log differ under that retained comparator for a reason
		// that is not a product difference.
		logfile << "Staging this movie as native " << width_name
		        << "; the integer to float "
		        << "expansion and the gain are applied on the device; host staging is one "
		        << "mapping of " << staged_bytes << " bytes for " << n_frames
		        << " x " << nx << " x " << ny << " samples, released before any float "
		        << "movie is materialized." << std::endl;
	}
	if (ingest_mode == INGEST_COMPACT && compact_stage == COMPACT_NONE)
		REPORT_ERROR("--ingest compact was requested but the compact native staging did not "
		             "apply to " + fn_mic + ". Either there is no resident CUDA session, or "
		             "this movie is not an unsigned 8- or 16-bit TIFF, a raw integer MRC "
		             "(mode 0, 1 or 6), or an EER whose grouped counts fit uint16. Refusing "
		             "to continue "
		             "on a different path under a pinned --ingest.");
	// #226 D3: account for the streaming global aligner's Fourier stack, CCF
	// buffers and actual cuFFT workspace before reading/widening the host movie.
	// No empirical floor or extra margin: those could refuse a completing run.
	if (use_gpu && !early_binning && !movie_session) {
		size_t required = sizeof(cufftComplex);
		for (const size_t dim : {(size_t)n_frames, (size_t)ny, (size_t)(nx / 2 + 1)}) {
			if (dim == 0 || dim > std::numeric_limits<size_t>::max() / required)
				REPORT_ERROR("Streaming Fourier stack size overflows address space for " + fn_mic);
			required *= dim;
		}
		size_t available = 0, total = 0;
		HANDLE_ERROR(cudaSetDevice(gpu_id));
		HANDLE_ERROR(cudaMemGetInfo(&available, &total));
		int wx = 0, wy = 0;
		patchSpectrumWindow(nx, ny, bfactor, ccf_downsample, wx, wy);
		const size_t window = (size_t)wy * (wx / 2 + 1);
		auto add_bytes = [&](size_t bytes) {
			if (bytes > std::numeric_limits<size_t>::max() - required)
				REPORT_ERROR("Streaming alignment workspace size overflows address space for " + fn_mic);
			required += bytes;
		};
		add_bytes((size_t)n_frames * window * sizeof(cufftComplex));
		add_bytes(window * sizeof(cufftComplex));
		add_bytes(window * sizeof(float));
		add_bytes((size_t)n_frames * wx * wy * sizeof(float));
		add_bytes((size_t)4 * n_frames * sizeof(float));
		bool planning_oom = false;
		if (required <= available) {
			CudaFailureState failure;
			mc_cuda::ScopedCufftPlan owner(&failure);
			cufftHandle plan = 0;
			cufftResult result = cufftCreate(&plan);
			if (result == CUFFT_SUCCESS) { owner.take(plan); result = cufftSetAutoAllocation(plan, 0); }
			size_t work = 0;
			int n[2] = {wy, wx};
			if (result == CUFFT_SUCCESS)
				result = cufftMakePlanMany(plan, 2, n, nullptr, 1, wy * (wx / 2 + 1),
				                           nullptr, 1, wy * wx, CUFFT_C2R, n_frames, &work);
			failure.recordCufft(result, "streaming alignment admission", __LINE__);
			// cuFFT cleanup may consume/replace the pending runtime status. Latch
			// any fatal planning error before cleanup can obscure it with an OOM.
			failure.record(cudaPeekAtLastError(), "streaming alignment admission", __LINE__);
			const cufftResult cleanup = owner.releaseAll();
			if (result == CUFFT_SUCCESS) result = cleanup;
			const CudaRetryDecision decision = cudaRetryDecisionFor(failure, cudaPeekAtLastError());
			if (decision.verdict == CUDA_RETRY_FATAL)
				REPORT_ERROR("Fatal CUDA error while planning streaming alignment for " + fn_mic);
			if (result != CUFFT_SUCCESS && result != CUFFT_ALLOC_FAILED)
				REPORT_ERROR("cuFFT failed while planning streaming alignment for " + fn_mic);
			(void)cudaGetLastError();
			planning_oom = result == CUFFT_ALLOC_FAILED;
			add_bytes(work);
			HANDLE_ERROR(cudaMemGetInfo(&available, &total));
		}
		if (required > available || planning_oom) {
			std::ostringstream message;
			message << "ERROR: Out of GPU memory for " << fn_mic
			        << ": streaming global alignment requires at least " << required
			        << " bytes; available " << available
			        << " bytes after CUDA context setup. Refusing before host preprocessing.";
            if (planning_oom) message << " cuFFT workspace planning ran out of memory.";
			logfile << message.str() << std::endl;
			std::cerr << message.str() << std::endl;
			return false;
		}
	}
#endif

	// Which path this movie actually took. Written only when asked for, to a file
	// that is not one of the products, so --ingest auto over a mixed-format set
	// can be checked to have routed every movie correctly without changing a
	// single byte any comparator reads.
	if (fn_ingest_witness != "") {
		const char *taken = "float";
#ifdef _CUDA_ENABLED
		if (nvcomp_ingested)   taken = "nvcomp";
		else if (compact_stage != COMPACT_NONE) taken = "compact";
#endif
		std::ofstream witness(fn_ingest_witness.c_str(), std::ios::app);
		if (!witness) REPORT_ERROR("Cannot open --ingest_witness file " + fn_ingest_witness);
		witness << fn_mic << " " << taken << std::endl;
	}

	// Read images
	MC_STAGE("host read movie");
	RCTIC(TIMING_READ_MOVIE);
	bool do_host_read = true;
#ifdef _CUDA_ENABLED
	if (nvcomp_ingested) do_host_read = false;
#endif
	if (do_host_read) {
		// Every reader here can REPORT_ERROR on a damaged movie, and an exception
		// that leaves an OpenMP structured block is undefined behaviour: the runtime
		// calls std::terminate, so one truncated movie used to abort the whole run
		// with SIGABRT instead of failing just that movie. Capture per frame and
		// rethrow on the serial path, where run()'s caller records the failure and
		// continues with the remaining movies.
		std::vector<std::exception_ptr> read_errors(n_frames);
		// Image<T>::read reports a short or unseekable raw MRC only through a negative
		// return (-1 seek, -2 short fread); 0 is success and TIFF always returns 0.
		// Dropping it published products built from unread frame memory. One message
		// for every destination type, so the failure does not depend on the ingest route.
		auto read_movie_frame = [&](auto &frame_image, int iframe) {
			const int err = frame_image.read(fn_mic, true, frames[iframe], false, true); // mmap false, is_2D true
			if (err < 0)
				REPORT_ERROR("Failed to read frame " + integerToString(frames[iframe]) + " (0-based) of " +
				             fn_mic + ": the movie is truncated or unreadable.");
		};
		#pragma omp parallel for num_threads(isCompressedMRC ? 1 : n_io_threads)
		for (int iframe = 0; iframe < n_frames; iframe++) {
			try {
#ifdef _CUDA_ENABLED
				if (isEER && compact_stage == COMPACT_U16)
					renderer.renderFrames(frames[iframe] * eer_grouping + 1, (frames[iframe] + 1) * eer_grouping, Iframes_u16[iframe]());
				else
#endif
				if (isEER)
					renderer.renderFrames(frames[iframe] * eer_grouping + 1, (frames[iframe] + 1) * eer_grouping, Iframes[iframe]());
				else if (isCompressedMRC)
					compressedMRCreader.readFrameInto(Iframes[iframe], frames[iframe]);
#ifdef _CUDA_ENABLED
				else if (compact_stage == COMPACT_U16)
					// Same reader, same guards, same per-row Y-flip; only the destination
					// sample type differs, and castPage2T's UShort branch is then a memcpy.
					read_movie_frame(Iframes_u16[iframe], iframe);
				else if (compact_stage == COMPACT_U8)
					// As above; castPage2T's UChar branch is the memcpy here.
					read_movie_frame(Iframes_u8[iframe], iframe);
				else if (compact_stage == COMPACT_S16)
					// MRC mode 1: castPage2T's SShort branch is the memcpy here.
					read_movie_frame(Iframes_s16[iframe], iframe);
				else if (compact_stage == COMPACT_S8)
					// MRC mode 0: castPage2T's SChar branch is the memcpy here.
					read_movie_frame(Iframes_s8[iframe], iframe);
#endif
				else
					read_movie_frame(Iframes[iframe], iframe);
			} catch (...) {
				read_errors[iframe] = std::current_exception();
			}
		}
		// Report the lowest frame index rather than whichever thread failed first,
		// so the error a user sees does not depend on the OpenMP schedule.
		for (int iframe = 0; iframe < n_frames; iframe++) {
			if (read_errors[iframe]) std::rethrow_exception(read_errors[iframe]);
		}
		if (isCompressedMRC && n_frames == nn)
			compressedMRCreader.finish();
	}
	RCTOC(TIMING_READ_MOVIE);
	MC_STAGE("allocate host sum");

	// Issue #85 lane C: every path other than the resident device one consumes float
	// frames, so a compact-staged movie has to be widened before it can reach them.
	// (float)uint8 and (float)uint16 are both exact, so the expanded frames are the
	// same bits the float reader would have produced -- this only costs the memory
	// the staging saved, and only on a path that has already lost the device.
	//
	// Frames are widened and released in ascending order so the peak stays where
	// one allocation per frame left it; see NativeMovieStaging::discardThrough.
	auto expand_compact_to_float = [&]() {
		if (compact_stage == COMPACT_NONE) return;
		const size_t num_pixels = (size_t)nx * ny;
		// The cast is through the file's own sample type, so a signed sample
		// sign-extends here exactly as castPage2T does when it widens to float.
		auto widen = [&](auto &native, auto &staging) {
			for (int iframe = 0; iframe < n_frames; iframe++) {
				Iframes[iframe]().reshape(ny, nx);
				float *dst = &DIRECT_MULTIDIM_ELEM(Iframes[iframe](), 0);
				const auto *src = &DIRECT_MULTIDIM_ELEM(native[iframe](), 0);
				#pragma omp parallel for num_threads(n_threads) schedule(static)
				for (long int pixel = 0; pixel < (long int)num_pixels; pixel++)
					dst[pixel] = (float)src[pixel];
				native[iframe].clear();
				staging.discardThrough(iframe + 1);
			}
			staging.release();
		};
		switch (compact_stage) {
		case COMPACT_U8:  widen(Iframes_u8, u8_staging);     break;
		case COMPACT_U16: widen(Iframes_u16, u16_staging);   break;
		case COMPACT_S8:  widen(Iframes_s8, s8_staging);     break;
		default:          widen(Iframes_s16, s16_staging);   break;
		}
		logfile << "Materialized native " << compactStageName(compact_stage)
		        << " frames as float for CPU fallback." << std::endl;
		compact_stage = COMPACT_NONE;
	};
	// Release the native movie once no reader can still want it in its raw form.
	// Bounding the lifetime this way matters on the degraded paths: a patch that
	// does not converge downloads the aligned float frames, and that 1.27 GiB
	// allocation should not have to sit alongside the 0.64 GiB it replaces.
	auto drop_compact_staging = [&]() {
		if (compact_stage == COMPACT_NONE) return;
		// Returning the pages matters here, not just freeing them: a non-converging
		// patch downloads the full float movie afterwards, and anything the staging
		// still holds is added to that. munmap makes the release unconditional, so
		// this no longer depends on an allocator returning arena pages.
		const CompactStage was = compact_stage;
		switch (was) {
		case COMPACT_U8:  u8_staging.release();  break;
		case COMPACT_U16: u16_staging.release(); break;
		case COMPACT_S8:  s8_staging.release();  break;
		default:          s16_staging.release(); break;
		}
		compact_stage = COMPACT_NONE;
		logfile << "Released native " << compactStageName(was)
		        << " host staging after device forward FFT." << std::endl;
	};

	// The host unaligned sum is only read by CPU paths: the CPU gain-and-sum pass,
	// host hot-pixel statistics, or the GPU statistics fallback (which downloads
	// into it). On the resident path with GPU statistics none of those run, so
	// the 57 MB buffer is materialised lazily by ensure_host_sum(). Every reader
	// below calls it first; downloadUnalignedSum() reshapes it itself.
	MultidimArray<float> Isum;
	const long int isum_pixels = (long int)nx * ny;
	auto ensure_host_sum = [&]() {
		if (Isum.data == NULL) { Isum.resize(ny, nx); Isum.initZeros(); }
	};
	// The resident CUDA preprocessing path keeps decoded frames raw on the host.
	// Its device copy is gain-corrected; host frames are materialized only if a
	// later CPU/streaming path actually needs them.
	bool host_frames_are_raw = false;
	std::vector<int> resident_bad_xs, resident_bad_ys;
	std::vector<float> resident_bad_replacements;
	auto materialize_host_frames = [&]() {
		if (!host_frames_are_raw) return;
		// A compact-staged movie is raw in the file's sample type; widen it first so
		// the gain pass below is the same in-place float multiply as ever.
		expand_compact_to_float();
		// expand_compact_to_float is a no-op once the staging has been dropped, and that
		// is only sound while no raw reader remains. Both call sites of this lambda
		// run at or before the global forward FFT, which is where the drop happens.
		// Fail here rather than run the gain pass over an unallocated array.
		if (Iframes.empty() || Iframes[0]().nzyxdim == 0)
			REPORT_ERROR("materialize_host_frames: the raw host movie is no longer available.");
		const bool apply_gain = (fn_gain_reference != "");
		#pragma omp parallel for num_threads(n_threads)
		for (long int pixel = 0; pixel < (long int)nx * ny; pixel++) {
			const float gain_val = apply_gain ? DIRECT_MULTIDIM_ELEM(Igain, pixel) : 1.0f;
			for (int iframe = 0; iframe < n_frames; iframe++)
				DIRECT_MULTIDIM_ELEM(Iframes[iframe](), pixel) *= gain_val;
		}
		// Sparse values were computed from the gain-corrected neighborhood in
		// the original raster/frame/RNG order, so they replace the corresponding
		// products after the one host gain pass.
		const size_t n_bad = resident_bad_xs.size();
		for (int iframe = 0; iframe < n_frames; iframe++)
			for (size_t idx = 0; idx < n_bad; idx++)
				DIRECT_A2D_ELEM(Iframes[iframe](), resident_bad_ys[idx], resident_bad_xs[idx]) =
					resident_bad_replacements[(size_t)iframe * n_bad + idx];
		host_frames_are_raw = false;
	};
#ifdef _CUDA_ENABLED
	// #126 arm only. After a device ingest there is no host movie at all:
	// do_host_read was false and host_frames_are_raw is false, so
	// materialize_host_frames() returns at its first line and never reaches its
	// own "no longer available" guard. A recoverable failure that discards the
	// session would therefore leave every later consumer reading zero-size
	// images -- the forward FFT copies from a null pointer, and the CPU FFT then
	// throws REPORT_ERROR out of an OpenMP region, which is std::terminate and
	// kills the whole run, not just this movie.
	//
	// So take an exact copy of the device state BEFORE release() frees it.
	// d_Iframes survives releasePreprocessingBuffers(), which frees only d_gain
	// and d_Isum, so this is also correct at the forward-FFT boundary.
	//
	// Returns false when the copy itself fails. EVERY caller must act on that:
	// a discarded return leaves the same zero-size frames the copy existed to
	// prevent, and discard_preprocessing_session only throws for a POISONING
	// code, so a copy that fails with an ordinary error would otherwise fall
	// straight through to the transform.
	auto preserve_device_movie = [&]() -> bool {
		if (!movie_session || !nvcomp_ingested) return true;   // host movie intact
		if (!Iframes.empty() && Iframes[0]().nzyxdim != 0) return true;  // already copied
		if (!movie_session->downloadRealFrames(Iframes)) {
			// downloadRealFrames reshapes then copies frame by frame, so a
			// failure part way leaves frames 0..k-1 valid, frame k allocated but
			// uninitialised and the rest zero-size. The "already copied" test
			// above inspects only Iframes[0] and would read that as a finished
			// copy. Clear it, so a partial result cannot be mistaken for a
			// complete one by this lambda or by any later emptiness check.
			for (size_t i = 0; i < Iframes.size(); i++) Iframes[i].clear();
			logfile << "WARNING: could not copy the resident movie back before releasing the "
			        << "CUDA session; this movie has no representation left to fall back on."
			        << std::endl;
			return false;
		}
		// The device frames are gain-corrected, which is what host_frames_are_raw
		// == false already tells every consumer, so no gain pass is owed. The
		// sparse replacements are applied here because the device update is
		// exactly what may have failed; re-writing the ones that did land is an
		// idempotent overwrite of the same value.
		const size_t n_bad = resident_bad_xs.size();
		if (n_bad != 0 && resident_bad_replacements.size() == n_bad * (size_t)n_frames) {
			for (int iframe = 0; iframe < n_frames; iframe++)
				for (size_t idx = 0; idx < n_bad; idx++)
					DIRECT_A2D_ELEM(Iframes[iframe](), resident_bad_ys[idx], resident_bad_xs[idx]) =
						resident_bad_replacements[(size_t)iframe * n_bad + idx];
		}
		logfile << "Recovered the movie from device memory before releasing the resident "
		        << "CUDA session." << std::endl;
		return true;
	};
#endif
	// Apply gain and build the initial sum in one pixel pass. This avoids a
	// second read of every movie frame and repeated OpenMP launch/barrier cycles.
	MC_STAGE("gain and sum");
	RCTIC(TIMING_GAIN_AND_SUM);
#ifdef _CUDA_ENABLED
	bool cuda_gain_sum_done = false;
	if (nvcomp_ingested) {
		cuda_gain_sum_done = true;
		host_frames_are_raw = false;
	} else if (movie_session) {
		const MultidimArray<float> *gain_ptr = (fn_gain_reference != "") ? &Igain : nullptr;
		// Keep the sum resident: hot-pixel statistics are computed on the device and
		// only a sparse index list returns. downloadUnalignedSum() re-supplies the host
		// copy if any exactness guard fails, or if skip_defect makes the sum dead.
		const bool gain_sum_ok =
		    compact_stage == COMPACT_U16
		    ? movie_session->applyGainDefectsAndSumU16(Iframes_u16, gain_ptr, Isum, false)
		    : compact_stage == COMPACT_U8
		    ? movie_session->applyGainDefectsAndSumU8(Iframes_u8, gain_ptr, Isum, false)
		    : compact_stage == COMPACT_S16
		    ? movie_session->applyGainDefectsAndSumS16(Iframes_s16, gain_ptr, Isum, false)
		    : compact_stage == COMPACT_S8
		    ? movie_session->applyGainDefectsAndSumS8(Iframes_s8, gain_ptr, Isum, false)
		    : movie_session->applyGainDefectsAndSum(Iframes, gain_ptr, Isum, false);
		if (gain_sum_ok) {
			cuda_gain_sum_done = true;
			host_frames_are_raw = true;
		} else {
			discard_preprocessing_session("gain and sum preprocessing");
			logfile << "WARNING: CUDA fused gain and sum failed. Falling back to CPU preprocessing." << std::endl;
			// The failed CUDA call may have partially written the sum. Start the
			// original CPU pass from raw frames and a known-zero accumulator.
			ensure_host_sum();
			Isum.initZeros();
			// The CPU pass below reads float frames in place.
			expand_compact_to_float();
		}
	}
	if (!cuda_gain_sum_done)
#endif
	{
		const bool apply_gain = (fn_gain_reference != "");
		ensure_host_sum();
		const long int n_pixels = YXSIZE(Isum);
		// Walk a tile of pixels through every frame before moving to the next
		// tile. Frame-minor traversal of the whole image touches n_frames
		// separate multi-MB buffers per pixel, so each inner step lands on a
		// different page; tiling turns that into one sequential run per frame
		// while the tile's slice of Isum and the gain stay in cache.
		//
		// Each pixel still accumulates frames 0..n_frames-1 in that order into
		// a float, so every stored sum is bit-identical to the untiled loop.
		const long int tile = 4096;
		float *const sum_ptr = &DIRECT_MULTIDIM_ELEM(Isum, 0);
		const float *const gain_ptr = apply_gain ? &DIRECT_MULTIDIM_ELEM(Igain, 0) : nullptr;
		#pragma omp parallel for num_threads(n_threads) schedule(static)
		for (long int base = 0; base < n_pixels; base += tile) {
			const long int end = XMIPP_MIN(base + tile, n_pixels);
			for (long int pixel = base; pixel < end; pixel++)
				sum_ptr[pixel] = 0.0f;
			for (int iframe = 0; iframe < n_frames; iframe++) {
				float *const frame_ptr = &DIRECT_MULTIDIM_ELEM(Iframes[iframe](), 0);
				if (apply_gain) {
					for (long int pixel = base; pixel < end; pixel++) {
						frame_ptr[pixel] *= gain_ptr[pixel];
						sum_ptr[pixel] += frame_ptr[pixel];
					}
				} else {
					for (long int pixel = base; pixel < end; pixel++)
						sum_ptr[pixel] += frame_ptr[pixel];
				}
			}
		}
	}
	RCTOC(TIMING_GAIN_AND_SUM);

	// Hot pixel
	if (!skip_defect)
	{
		MC_STAGE("hot pixels");
		RCTIC(TIMING_DETECT_HOT);
		RFLOAT mean = 0, std = 0, threshold = 0;
		// The mask is copied or zeroed before any element is read,
		// so the zero fill of the sizing constructor is skipped.
		MultidimArray<bool> bBad;
		bBad.resizeNoCp(1, ny, nx);
		adviseMovieHeap(bBad.data, bBad.nzyxdim * sizeof(bool));
		int n_bad = 0;
		const int NUM_MIN_OK = 6;
		const int D_MAX = isEER ? 4 : 2;
		bool host_sum_available = true;
#ifdef _CUDA_ENABLED
		// On the resident path the sum was deliberately left on the device.
		host_sum_available = !(movie_session && cuda_gain_sum_done);
#endif
		// Attempt 0 uses GPU statistics; attempt 1 is the original host scan, run
		// verbatim. Any exactness guard failure falls through to attempt 1.
		// The defect coordinate list is built once per attempt and consumed by
		// both the reachability scan and the replacement loop below.
		std::vector<int> bad_xs, bad_ys;
		for (int stats_attempt = 0; stats_attempt < 2; stats_attempt++)
		{
			bool used_gpu_stats = false;
			std::vector<int> gpu_hits;
#ifdef _CUDA_ENABLED
			if (stats_attempt == 0 && movie_session && cuda_gain_sum_done)
			{
				double sum1 = 0.0, sum_abs = 0.0, sum2 = 0.0;
				size_t band = 0;
				if (movie_session->reduceUnalignedSum(sum1, sum_abs))
				{
					// Same source expressions as the host path, so host rounding is unchanged.
					const RFLOAT gpu_mean = sum1 / isum_pixels;
					if (std::isfinite(gpu_mean) && movie_session->reduceUnalignedSumSqDev(gpu_mean, sum2))
					{
						const RFLOAT gpu_std = std::sqrt(sum2 / isum_pixels);
						const RFLOAT gpu_threshold = gpu_mean + hotpixel_sigma * gpu_std;
						// Bound the difference between reduction orders, including signed
						// cancellation in the mean and its second-order contribution to std.
						// For nearly constant data the latter scales as mean_abs^2/std;
						// a zero/non-finite std makes the guard fail and uses the host scan.
						// Widening the band only increases conservative host fallback.
						const double n_pix = (double)isum_pixels;
						const double u = (double)std::numeric_limits<RFLOAT>::epsilon() / 2.0;
						const double gamma_n = (n_pix * u) / (1.0 - n_pix * u);
						const double mean_abs = sum_abs / n_pix;
						const double sigma_abs = std::fabs((double)hotpixel_sigma);
						const double guard = 4.0 * gamma_n * mean_abs
						                   + 2.0 * sigma_abs * gamma_n * gpu_std
						                   + 2.0 * sigma_abs * gamma_n * gamma_n
						                     * mean_abs * mean_abs / gpu_std;
						if (std::isfinite(gpu_std) && std::isfinite(gpu_threshold) &&
						    std::isfinite(guard) && guard > 0.0 &&
						    movie_session->collectAboveThreshold(gpu_threshold, guard, gpu_hits, band))
						{
							if (band == 0)
							{
								mean = gpu_mean; std = gpu_std; used_gpu_stats = true;
							}
							else
							{
								logfile << "WARNING: " << band << " pixel(s) lie within the "
								        << "hot-pixel threshold guard band; using host statistics."
								        << std::endl;
							}
						}
					}
				}
				if (!used_gpu_stats && !host_sum_available)
				{
					if (!movie_session->downloadUnalignedSum(Isum))
					{
						logfile << "WARNING: Could not download unaligned sum for host "
						        << "hot-pixel fallback; discarding resident session." << std::endl;
						movie_session.reset();
						REPORT_ERROR("CUDA hot-pixel fallback could not retrieve the unaligned sum.");
					}
					host_sum_available = true;
				}
			}
#endif
			if (!used_gpu_stats)
			{
				ensure_host_sum();
				mean = 0; std = 0;
				#pragma omp parallel for reduction(+:mean) num_threads(n_threads)
				FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Isum) {
					mean += DIRECT_MULTIDIM_ELEM(Isum, n);
				}
				mean /=  YXSIZE(Isum);
				#pragma omp parallel for reduction(+:std) num_threads(n_threads)
				FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Isum) {
					RFLOAT d = (DIRECT_MULTIDIM_ELEM(Isum, n) - mean);
					std += d * d;
				}
				std = std::sqrt(std / YXSIZE(Isum));
			}
			threshold = mean + hotpixel_sigma * std;

			n_bad = 0;
			mic.hotpixelX.clear();
			mic.hotpixelY.clear();
			std::vector<int> new_hits;
			static const std::vector<int> empty_premask_indices;
			const bool has_static_premask = (fn_defect != "" || fn_gain_reference != "");
			if (has_static_premask)
			{
				// Deep copy: detected hot pixels are added to this movie's mask below
				// and must not reach the cached static premask.
				bBad = getDefectPremask(nx, ny, fn_defect, fn_gain_reference, Igain, n_threads);
			}
			else
			{
				// Without a defect file or gain reference, the static premask is
				// identically zero; zero bBad directly without building a second mask.
				bBad.initZeros();
			}
#ifdef DEBUG_HOTPIXELS
			if (fn_defect != "")
			{
				Image<RFLOAT> tmp(nx, ny);
				FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(tmp())
					DIRECT_MULTIDIM_ELEM(tmp(), n) = DIRECT_MULTIDIM_ELEM(bBad, n);
				tmp.write("defect.mrc");
			}
#endif

			if (used_gpu_stats)
			{
				// The host scan has no cross-index dependence, so filtering the ascending
				// device list against the pre-mask reproduces bBad, n_bad and the
				// hotpixelX/Y push order exactly.
				for (size_t h = 0; h < gpu_hits.size(); h++) {
					const long int n = (long int)gpu_hits[h];
					if (!DIRECT_MULTIDIM_ELEM(bBad, n)) {
						DIRECT_MULTIDIM_ELEM(bBad, n) = true;
						n_bad++;
						mic.hotpixelX.push_back(n % nx);
						mic.hotpixelY.push_back(n / nx);
						new_hits.push_back((int)n);
					}
				}
			}
			else
			{
				FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Isum) {
					if (DIRECT_MULTIDIM_ELEM(Isum, n) > threshold && !DIRECT_MULTIDIM_ELEM(bBad, n)) {
						DIRECT_MULTIDIM_ELEM(bBad, n) = true;
						n_bad++;
						mic.hotpixelX.push_back(n % nx);
						mic.hotpixelY.push_back(n / nx);
						new_hits.push_back((int)n);
					}
				}
			}

			// Ascending row-major, which is the order both consumers below need.
			// bBad is exactly the pre-mask plus new_hits, so merging the two sorted
			// index lists gives the list a full-frame scan would. The scan stays as
			// the path for any input the merge cannot certify.
			const std::vector<int> &premask_indices =
				has_static_premask ? defect_premask_indices : empty_premask_indices;
			if (!mc_defect::mergeBadIndices(premask_indices, new_hits, nx, bad_xs, bad_ys))
			{
				bad_xs.clear();
				bad_ys.clear();
				bad_xs.reserve(1024);
				bad_ys.reserve(1024);
				FOR_ALL_DIRECT_ELEMENTS_IN_ARRAY2D(bBad)
					if (DIRECT_A2D_ELEM(bBad, i, j)) {
						bad_xs.push_back(j);
						bad_ys.push_back(i);
					}
			}

			// Gaussian replacement consumes mean/std as well as the hot-pixel mask.
			// If it is reachable, use the original host statistics rather than
			// depending on a second floating-point error bound for RNG parameters.
			// Reachability depends only on bBad geometry, before any RNG draw.
			if (used_gpu_stats)
			{
				bool gaus_reachable = false;
				for (size_t idx = 0; idx < bad_xs.size(); idx++)
				{
					const int i = bad_ys[idx];
					const int j = bad_xs[idx];
					int n_ok = 0;
					for (int dy = -D_MAX; dy <= D_MAX && n_ok <= NUM_MIN_OK; dy++) {
						int y = i + dy;
						if (y < 0 || y >= ny) continue;
						for (int dx = -D_MAX; dx <= D_MAX; dx++) {
							int x = j + dx;
							if (x < 0 || x >= nx) continue;
							if (DIRECT_A2D_ELEM(bBad, y, x)) continue;
							n_ok++;
						}
					}
					if (n_ok <= NUM_MIN_OK) { gaus_reachable = true; break; }
				}
				if (gaus_reachable)
				{
					logfile << "WARNING: Gaussian hot-pixel replacement needs host "
					        << "statistics; using the original host scan." << std::endl;
#ifdef _CUDA_ENABLED
					if (!host_sum_available && movie_session) {
						if (!movie_session->downloadUnalignedSum(Isum)) {
							logfile << "WARNING: Could not download unaligned sum for host "
							        << "hot-pixel fallback; discarding resident session." << std::endl;
							movie_session.reset();
							REPORT_ERROR("CUDA hot-pixel fallback could not retrieve the unaligned sum.");
						}
						host_sum_available = true;
					}
#endif
					continue; // redo detection with host statistics
				}
			}
			break;
		}
		logfile << "In unaligned sum, Mean = " << mean << " Std = " << std << " Hotpixel threshold = " << threshold << std::endl;
		logfile << "Detected " << n_bad << " hot pixels to be corrected." << std::endl;
		Isum.clear();
		RCTOC(TIMING_DETECT_HOT);

		MC_STAGE("fix defects");
		RCTIC(TIMING_FIX_DEFECT);
		const RFLOAT frame_mean = mean / n_frames;
		const RFLOAT frame_std = std / n_frames;

		init_random_generator(random_seed);

		const int PBUF_SIZE = 100;
#ifdef _CUDA_ENABLED
		// The nvCOMP ingest never populates host frames, and the replacement loop
		// only ever reads one neighbour per (defect, frame). Downloading the whole
		// movie to supply them cost a fresh movie-sized host allocation plus a full
		// device-to-host copy per movie; fetch just those pixels instead.
		const bool sparse_neighbours =
			nvcomp_ingested && (Iframes.empty() || Iframes[0]().nzyxdim == 0);
		if (host_frames_are_raw || nvcomp_ingested)
			resident_bad_replacements.resize(bad_xs.size() * (size_t)n_frames);

		std::vector<int> sample_frame, sample_y, sample_x;
		if (sparse_neighbours) {
			const size_t n_samples = bad_xs.size() * (size_t)n_frames;
			sample_frame.assign(n_samples, 0);
			sample_y.assign(n_samples, -1);
			sample_x.assign(n_samples, -1);
		}
		auto bad_mask = [&bBad](int y, int x) { return DIRECT_A2D_ELEM(bBad, y, x); };
#endif
		// Same visit order as the full raster scan it replaces: bad_xs/bad_ys were
		// filled row-major, so the rand()/rnd_gaus() draw sequence is unchanged.
		for (size_t bad_idx = 0; bad_idx < bad_xs.size(); bad_idx++)
		{
			const int i = bad_ys[bad_idx];
			const int j = bad_xs[bad_idx];
//			std::cout << "Hot pixel at (" << i << ", " << j << ")" << std::endl;
#ifdef _CUDA_ENABLED
			// n_ok is a property of the mask and the bounds, never of the pixel
			// values, so on the sparse path it is computed once per defect and the
			// drawn index is resolved to a coordinate. rand() and rnd_gaus() are
			// still called on exactly the same branches in the same defect-then-frame
			// order, which is what keeps the stream and the chosen value identical.
			const int sparse_n_ok = sparse_neighbours
				? mc_defect::countValidNeighbours(bad_mask, nx, ny, i, j, D_MAX) : 0;
#endif
			for (int iframe = 0; iframe < n_frames; iframe++)
			{
#ifdef _CUDA_ENABLED
				if (sparse_neighbours) {
					const size_t k = (size_t)iframe * bad_xs.size() + bad_idx;
					if (sparse_n_ok > NUM_MIN_OK) {
						const int rank = rand() % sparse_n_ok;
						int sy = -1, sx = -1;
						if (!mc_defect::nthValidNeighbour(bad_mask, nx, ny, i, j,
						                                  D_MAX, rank, &sy, &sx)) {
							discard_preprocessing_session("sparse defect neighbour");
							REPORT_ERROR("Could not resolve a hot-pixel neighbour for sparse defect correction.");
						}
						sample_frame[k] = iframe;
						sample_y[k] = sy;
						sample_x[k] = sx;
					} else {
						resident_bad_replacements[k] = rnd_gaus(frame_mean, frame_std);
					}
					continue;
				}
#endif
				RFLOAT pbuf[PBUF_SIZE];
//				std::cout << "Frame: "<< iframe << std::endl;
				int n_ok = 0;
				for (int dy= -D_MAX; dy <= D_MAX; dy++)
				{
					int y = i + dy;
					if (y < 0 || y >= ny) continue;
					for (int dx = -D_MAX; dx <= D_MAX; dx++)
					{
						int x = j + dx;
						if (x < 0 || x >= nx) continue;
//						std::cout << " " << DIRECT_A2D_ELEM(Iframes[iframe](), y, x);
						if (DIRECT_A2D_ELEM(bBad, y, x)) continue;
//						std::cout << "o";
						// Issue #85 lane C: on a compact-staged path the raw host
						// movie lives in Iframes_{u16,u8,s16,s8}. (float) of the file's
						// own sample type is the value the float reader stored, so
						// the gain multiply below and every RNG draw that follows
						// are unchanged.
						float neighbor;
#ifdef _CUDA_ENABLED
						if (compact_stage == COMPACT_U16)
							neighbor = (float)DIRECT_A2D_ELEM(Iframes_u16[iframe](), y, x);
						else if (compact_stage == COMPACT_U8)
							neighbor = (float)DIRECT_A2D_ELEM(Iframes_u8[iframe](), y, x);
						else if (compact_stage == COMPACT_S16)
							neighbor = (float)DIRECT_A2D_ELEM(Iframes_s16[iframe](), y, x);
						else if (compact_stage == COMPACT_S8)
							neighbor = (float)DIRECT_A2D_ELEM(Iframes_s8[iframe](), y, x);
						else
#endif
							neighbor = DIRECT_A2D_ELEM(Iframes[iframe](), y, x);
#ifdef _CUDA_ENABLED
						if (host_frames_are_raw && fn_gain_reference != "")
							neighbor *= DIRECT_A2D_ELEM(Igain, y, x);
#endif
						pbuf[n_ok] = neighbor;
						n_ok++;
					}
//					std::cout << std::endl;
				}
//				std::cout << "n_ok = " << n_ok;
				float replacement;
				if (n_ok > NUM_MIN_OK)
					replacement = pbuf[rand() % n_ok];
				else
					replacement = rnd_gaus(frame_mean, frame_std);
#ifdef _CUDA_ENABLED
				if (host_frames_are_raw || nvcomp_ingested) {
					resident_bad_replacements[(size_t)iframe * bad_xs.size() + bad_idx] = replacement;
				} else
#endif
					DIRECT_A2D_ELEM(Iframes[iframe](), i, j) = replacement;
//				std::cout << " set = " << DIRECT_A2D_ELEM(Iframes[iframe](), i, j) << std::endl;
			}
		}
#ifdef _CUDA_ENABLED
		if (sparse_neighbours && !bad_xs.empty()) {
			std::vector<float> gathered;
			if (!movie_session->gatherFrameSamples(sample_frame, sample_y, sample_x, gathered)) {
				discard_preprocessing_session("sparse defect neighbour gather");
				REPORT_ERROR("Sparse hot-pixel neighbour gather failed for " + fn_mic);
			}
			for (size_t k = 0; k < gathered.size(); k++)
				if (sample_y[k] >= 0) resident_bad_replacements[k] = gathered[k];
		}
		if (movie_session && !bad_xs.empty()) {
			resident_bad_xs = bad_xs;
			resident_bad_ys = bad_ys;
			if (resident_bad_replacements.size() != bad_xs.size() * (size_t)n_frames) {
				const bool kept_prep = preserve_device_movie();
				discard_preprocessing_session("sparse defect preparation");
				if (!kept_prep)
					REPORT_ERROR("Sparse defect preparation failed for " + fn_mic + " and the "
					             "device movie could not be copied back.");
				logfile << "WARNING: Incomplete sparse CUDA defect values; discarding resident session." << std::endl;
			} else if (!movie_session->updateDefectPixels(bad_xs, bad_ys, resident_bad_replacements)) {
				const bool kept_update = preserve_device_movie();
				discard_preprocessing_session("sparse defect update");
				if (!kept_update)
					REPORT_ERROR("The sparse defect update failed for " + fn_mic + " and the "
					             "device movie could not be copied back.");
				logfile << "WARNING: CUDA defect update failed; falling back from intact raw host frames." << std::endl;
			}
		}
		if (nvcomp_ingested && !sparse_neighbours) {
			for (int iframe = 0; iframe < n_frames; iframe++) {
				Iframes[iframe].clear();
			}
		}
#endif
		RCTOC(TIMING_FIX_DEFECT);
		logfile << "Fixed hot pixels." << std::endl;
	} // !skip_defect

	MC_STAGE("release preprocessing");
#ifdef _CUDA_ENABLED
	if (movie_session && !movie_session->releasePreprocessingBuffers())
		REPORT_ERROR("CUDA preprocessing cleanup failed for " + fn_mic);
	// Preserve the pre-existing gain/sum fallback before testing local-stage
	// headroom: the neighbouring low-memory global routes must not change (#226 D2).
	if (movie_session && patch_x > 2 && patch_y > 2) {
		// Local alignment runs at the binned size on a binned session; the
		// early-binning block below has not yet changed nx, ny or prescaling.
		const int admit_nx = session_bin_nx > 0 ? session_bin_nx : nx;
		const int admit_ny = session_bin_ny > 0 ? session_bin_ny : ny;
		const RFLOAT admit_prescaling = session_bin_nx > 0 ? bin_factor : prescaling;
		const int pw = (admit_nx / patch_x) / 2 * 2;
		const int ph = (admit_ny / patch_y) / 2 * 2;
		if (!movie_session->admitLocalAlignment(pw, ph, n_groups,
		                                      bfactor / (admit_prescaling * admit_prescaling), ccf_downsample,
		                                      motion_engine == MotionEngineV2::ENGINE_V2)) {
			refuse_fallback_if_fatal(movie_session->getFailureState(), "local alignment admission");
			if (!movie_session->downloadRealFrames(Iframes))
				REPORT_ERROR("Failed to preserve corrected frames after local alignment admission decline");
			host_frames_are_raw = false;
			discard_preprocessing_session("local alignment admission");
		}
	}
#endif

//#define WRITE_FRAMES
#ifdef WRITE_FRAMES
	// Debug output
	for (int iframe = 0; iframe < n_frames; iframe++)
	{
		Iframes[iframe].write(fn_avg.withoutExtension() + "_frames.mrcs", iframe,
		                      true, (iframe == 0) ? WRITE_OVERWRITE : WRITE_APPEND);
	}
#endif

	if (early_binning) {
		nx /= bin_factor; ny /= bin_factor;
		if (nx % 2 != 0 || ny % 2 != 0) {
			// Do not adjust the size because it might lead to non-square pixels
			REPORT_ERROR("The dimensions of the image after binning must be even");
		}
		prescaling = bin_factor;
		logfile << "Image size after binning: X = " << nx << " Y = " << ny << std::endl;
	}

	// FFT
	MC_STAGE("global fft");
	RCTIC(TIMING_GLOBAL_FFT);
	bool cuda_global_fft_done = false;
#ifdef _CUDA_ENABLED
	// A discarded session (for example after a checked sparse-update failure)
	// sends the corrected host movie through the legacy CUDA or CPU FFT path.
	if (!movie_session && host_frames_are_raw)
		materialize_host_frames();
	// The #126 arm has no host movie by design, so "there is nothing to
	// materialize" is not the same as "the movie is available". Fail this one
	// movie here: run() records it, --only_do_unfinished reprocesses it, and
	// the remaining movies still run. Transforming zero-size frames instead
	// aborts the whole job.
	if (!movie_session && nvcomp_ingested &&
	    (Iframes.empty() || Iframes[0]().nzyxdim == 0))
		REPORT_ERROR("The resident CUDA session for " + fn_mic + " was discarded after a "
		             "device ingest and the movie could not be copied back, so no valid "
		             "representation remains. Failing this movie rather than transforming "
		             "empty frames.");
	// A binned session crops each frame's spectrum on the device. Without a session
	// the early-binning path crops a full-size Fourier transform on the CPU.
	if (movie_session) {
		logfile << "Computing full-frame Fourier transforms (CUDA in-VRAM)..." << std::endl;
		cuda_global_fft_done = movie_session->computeGlobalForwardFFT();
	} else if (use_gpu && !early_binning) {
		logfile << "Computing full-frame Fourier transforms (CUDA)..." << std::endl;
		cuda_global_fft_done = cudaForwardFFT2D(Iframes, Fframes, nx, ny, gpu_id, logfile);
	}
#endif
	if (cuda_global_fft_done) {
#ifdef _CUDA_ENABLED
		if (!movie_session)
#endif
		{
			for (int iframe = 0; iframe < n_frames; iframe++) {
				Iframes[iframe].clear(); // save some memory (global alignment use the most memory)
			}
		}
#ifdef _CUDA_ENABLED
		// Resident path: the device holds the transformed movie and both
		// materialize sites are behind us, so the raw host movie is dead. The
		// float path cannot do this -- its Iframes are still the fallback source
		// -- which is why main only clears them when there is no session.
		if (movie_session) drop_compact_staging();
#endif
	} else {
	#ifdef _CUDA_ENABLED
		if (movie_session) {
			// Checked, unlike the two defect-block sites: the pre-FFT guard above
			// is gated on !movie_session and has already run by the time we get
			// here, so nothing downstream would catch a failed copy. Without
			// this, a copy that fails with a non-poisoning code reaches the CPU
			// transform with zero-size frames and REPORT_ERROR leaves an OpenMP
			// region, which is std::terminate for the whole job.
			const bool recovered = preserve_device_movie();
			discard_preprocessing_session("resident forward FFT");
			if (!recovered)
				REPORT_ERROR("The resident forward FFT failed for " + fn_mic + " and the "
				             "device movie could not be copied back, so no valid "
				             "representation remains. Failing this movie rather than "
				             "transforming empty frames.");
			logfile << "WARNING: Resident CUDA forward FFT failed; materializing host frames for fallback." << std::endl;
			materialize_host_frames();
		}
	#endif
	#pragma omp parallel for num_threads(n_threads)
	for (int iframe = 0; iframe < n_frames; iframe++) {
		if (!early_binning) {
			NewFFT::FourierTransform(Iframes[iframe](), Fframes[iframe]);
		} else {
			MultidimArray<fComplex> Fframe;
			NewFFT::FourierTransform(Iframes[iframe](), Fframe);
			Fframes[iframe].reshape(ny, nx / 2 + 1);
			cropInFourierSpace(Fframe, Fframes[iframe]);
		}
		Iframes[iframe].clear(); // save some memory (global alignment use the most memory)
	}
	}
	RCTOC(TIMING_GLOBAL_FFT);

	MC_STAGE("power spectrum");
	RCTIC(TIMING_POWER_SPECTRUM);
	// Write power spectrum for CTF estimation
	if (grouping_for_ps > 0)
	{
#ifdef _CUDA_ENABLED
		if (movie_session) {
			if (!movie_session->downloadFourierFrames(Fframes)) {
				REPORT_ERROR("Failed to download Fourier frames for power spectrum estimation");
			}
		}
#endif
		const RFLOAT target_pixel_size = 1.4; // value from CTFFIND 4.1

		// NOTE: Image(X, Y) has MultidimArray(Y, X)!! X is the fast axis.
		RCTIC(TIMING_POWER_SPECTRUM_SUM);
		Image<float> PS_sum(nx, ny);
		MultidimArray<fComplex> F_ps, F_ps_small;

		// 0. Group and sum
		PS_sum().initZeros();
		PS_sum().setXmippOrigin();
		for (int iframe = 0; iframe < n_frames; iframe += grouping_for_ps)
		{
			MultidimArray<fComplex> F_sum(Fframes[iframe]);
			for (int j = 1; j < grouping_for_ps && j + iframe < n_frames; j++)
			{
				#pragma omp parallel for num_threads(n_threads)
				FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(F_sum)
					DIRECT_MULTIDIM_ELEM(F_sum, n) += DIRECT_MULTIDIM_ELEM(Fframes[j + iframe], n);
			}

			#pragma omp parallel for num_threads(n_threads)
			FOR_ALL_ELEMENTS_IN_ARRAY2D(PS_sum()) // logical 2D access, i = logical_y, j = logical_x
			{
				// F(i, j) = conj(F(-i, -j))
				if (j > 0)
					A2D_ELEM(PS_sum(), i, j) += abs(FFTW2D_ELEM(F_sum, i, j)); // accessor is (Y, X)
				else
					A2D_ELEM(PS_sum(), i, j) += abs(FFTW2D_ELEM(F_sum, -i, -j));
			}
		}
//#define DEBUG_PS
#ifdef DEBUG_PS
		std::cout << "size of Fframes: NX = " << XSIZE(Fframes[0]) << " NY = " << YSIZE(Fframes[0]) << std::endl;
		std::cout << "size of PS_sum: NX = " << XSIZE(PS_sum()) << " NY = " << YSIZE(PS_sum()) << std::endl;
#endif
		RCTOC(TIMING_POWER_SPECTRUM_SUM);

		// 1. Make it square
		RCTIC(TIMING_POWER_SPECTRUM_SQUARE);
		int ps_size_square = XMIPP_MIN(nx, ny);
		if (nx != ny)
		{
			F_ps_small.resize(ps_size_square, ps_size_square / 2 + 1);
			NewFFT::FourierTransform(PS_sum(), F_ps);
			cropInFourierSpace(F_ps, F_ps_small);
			NewFFT::inverseFourierTransform(F_ps_small, PS_sum());
#ifdef DEBUG_PS
			std::cout << "size of F_ps: NX = " << XSIZE(F_ps) << " NY = " << YSIZE(F_ps) << std::endl;
			std::cout << "size of F_ps_small: NX = " << XSIZE(F_ps_small) << " NY = " << YSIZE(F_ps_small) << std::endl;
			std::cout << "size of PS_sum in square: NX = " << XSIZE(PS_sum()) << " NY = " << YSIZE(PS_sum()) << std::endl;
			PS_sum.write("ps_test_square.mrc");
#endif
		}
		RCTOC(TIMING_POWER_SPECTRUM_SQUARE);

		// 2. Crop the center
		RCTIC(TIMING_POWER_SPECTRUM_CROP);
		RFLOAT ps_angpix = (!early_binning) ? angpix : angpix * bin_factor;
		int nx_needed = XSIZE(PS_sum());
		if (ps_angpix < target_pixel_size)
		{
			nx_needed = CEIL(ps_size_square * ps_angpix / target_pixel_size);
			nx_needed += nx_needed % 2;
			ps_angpix = XSIZE(PS_sum()) * ps_angpix / nx_needed;
		}
		Image<float> PS_sum_cropped(nx_needed, nx_needed);
		PS_sum().setXmippOrigin();
		PS_sum_cropped().setXmippOrigin();
		FOR_ALL_ELEMENTS_IN_ARRAY2D(PS_sum_cropped())
			A2D_ELEM(PS_sum_cropped(), i, j) = A2D_ELEM(PS_sum(), i, j);

#ifdef DEBUG_PS
		std::cout << "size of PS_sum_cropped: NX = " << XSIZE(PS_sum_cropped()) << " NY = " << YSIZE(PS_sum_cropped()) << std::endl;
		std::cout << "nx_needed = " << nx_needed << std::endl;
		std::cout << "ps_angpix after cropping = " << ps_angpix << std::endl;
		PS_sum_cropped.write("ps_test_cropped.mrc");
#endif
		RCTOC(TIMING_POWER_SPECTRUM_CROP);

		// 3. Downsample
		RCTIC(TIMING_POWER_SPECTRUM_RESIZE);
		F_ps_small.reshape(ps_size, ps_size / 2 + 1);
		F_ps_small.initZeros();
		NewFFT::FourierTransform(PS_sum_cropped(), F_ps);
		cropInFourierSpace(F_ps, F_ps_small);
		NewFFT::inverseFourierTransform(F_ps_small, PS_sum());
		RCTOC(TIMING_POWER_SPECTRUM_RESIZE);

		// 4. Write
		PS_sum.setSamplingRateInHeader(ps_angpix, ps_angpix);
		PS_sum.write(fn_ps);
		logfile << "Written the power spectrum for CTF estimation: " << fn_ps << std::endl;
		logfile << "The pixel size for CTF estimation: " << ps_angpix << std::endl;
	}
	RCTOC(TIMING_POWER_SPECTRUM);

	// Global alignment
	// TODO: Consider frame grouping in global alignment.
	logfile << std::endl << "Global alignment:" << std::endl;
	MC_STAGE("global alignment");
	RCTIC(TIMING_GLOBAL_ALIGNMENT);
	bool global_converged;
	const bool is_v2 = (motion_engine == MotionEngineV2::ENGINE_V2);
	if (is_v2) {
		logfile << "Motion engine: v2 (isotropic CCF + B2/IRLS + large-drift capture + per-axis border clamp)" << std::endl;
	}
#ifdef _CUDA_ENABLED
	if (movie_session) {
		// The real-space movie is dead until the inverse FFT below rewrites it,
		// so the alignment's scratch lives there (docs/vram_live_ranges.md).
		size_t arena_bytes = 0;
		void *arena = movie_session->borrowRealFramesForGlobalAlignment(arena_bytes);
		if (is_v2) {
			global_converged = cudaAlignPatchDeviceV2(movie_session->getDeviceFourierFrames(), n_frames, nx, ny, bfactor / (prescaling * prescaling), xshifts, yshifts, nullptr, max_iter, ccf_downsample, gpu_id, logfile, true, arena, arena_bytes, false, &movie_session->getFailureState());
		} else {
			global_converged = alignPatchDevice(movie_session->getDeviceFourierFrames(), n_frames, nx, ny, bfactor / (prescaling * prescaling), xshifts, yshifts, logfile, true, arena, arena_bytes);
		}
	} else
#endif
	{
		if (is_v2) {
			global_converged = alignPatchV2(Fframes, nx, ny, bfactor / (prescaling * prescaling), xshifts, yshifts, nullptr, logfile, true);
		} else {
			global_converged = alignPatch(Fframes, nx, ny, bfactor / (prescaling * prescaling), xshifts, yshifts, logfile, true);
		}
	}
	RCTOC(TIMING_GLOBAL_ALIGNMENT);
	if (!global_converged)
	{
		const std::string warning = "WARNING: global alignment did not converge for " +
			fn_mic + " after " + integerToString(max_iter) +
			(max_iter == 1 ? " iteration" : " iterations") + ". Continuing with the last estimate.";
		logfile << warning << std::endl;
		std::cerr << warning << std::endl;
	}
	MC_STAGE("allocate reconstruction");
	for (int i = 0, ilim = xshifts.size(); i < ilim; i++) {
		// Should be in the original pixel size
		mic.setGlobalShift(frames[i] + 1, xshifts[i] * prescaling, yshifts[i] * prescaling); // 1-indexed
        }

	// Iref and any requested even/odd buffers are acquired at the
	// reconstruction sites below; nothing reads them before that. The old
	// reshape+initZeros here was a dead full-frame allocation and memset per
	// movie (#162 review).

	// The real-space frames reconstructed below have exactly two readers:
	// patch clipping (do_local) and the "before dose weighting" sum further
	// down (pre_dw_sum_needed). When neither runs, nothing reads them before
	// they are replaced, so the inverse transform is dead work and eliding it
	// is bit-exact rather than an approximation.
	//
	// Both predicates are declared once, here, and used at every site that
	// depends on them. Restating either condition at its consumer lets the two
	// drift apart silently, and that is not hypothetical: the prototype in
	// PR #57 held a copy of this guard, 0f508e0 widened the original with
	// even_odd_split, and the copy did not follow. Compiling that prototype
	// predicate against current main corrupts EVN/ODD -- measured, on a
	// deliberately built control, not something that shipped -- and it does so
	// with no merge conflict, no warning and no failing test.
	// See agents/designs/issue_26_cpu_global_ifft_skip.md.
	const bool do_local = (patch_x > 2) && (patch_y > 2);
	const bool pre_dw_sum_needed = !do_dose_weighting || save_noDW || even_odd_split;
	const bool need_real_space_before_dw = do_local || pre_dw_sum_needed;

	MC_STAGE("global ifft");
	RCTIC(TIMING_GLOBAL_IFFT);
	bool cuda_global_ifft_done = false;
#ifdef _CUDA_ENABLED
	if (!need_real_space_before_dw) {
		// Same elision as the CPU loop below. The resident real-space frames stay
		// marked invalid (borrowRealFramesForGlobalAlignment), so a reader that
		// should have kept the transform is refused rather than fed scratch.
		// Without a session, the non-resident case falls through to the CPU loop,
		// which only reshapes.
		if (movie_session) {
			logfile << "Skipping the global inverse FFT: no real-space consumer before dose weighting." << std::endl;
			cuda_global_ifft_done = true;
		}
	} else if (movie_session) {
		logfile << "Reconstructing globally aligned frames (CUDA in-VRAM)..." << std::endl;
		cuda_global_ifft_done = movie_session->computeGlobalInverseFFT();
	} else if (use_gpu) {
		logfile << "Reconstructing globally aligned frames (CUDA)..." << std::endl;
		// Retain the real frames on device for local patch extraction when memory
		// permits. cudaPreparePatch falls back to the host images otherwise.
		cuda_global_ifft_done = cudaInverseFFT2D(Fframes, Iframes, nx, ny, gpu_id, logfile, true);
	}
#endif
	if (!cuda_global_ifft_done) {
#ifdef _CUDA_ENABLED
		if (movie_session) {
			// The resident inverse consumes device Fourier frames. Preserve their
			// globally aligned values for the CPU inverse fallback.
			if (!movie_session->downloadFourierFrames(Fframes))
				REPORT_ERROR("Failed to download Fourier frames after resident inverse FFT failure");
			movie_session.reset();
		}
#endif
	#pragma omp parallel for num_threads(n_threads)
	for (int iframe = 0; iframe < n_frames; iframe++) {
		Iframes[iframe]().reshape(ny, nx);
		// The reshape is kept unconditionally as the conservative choice, not
		// because anything downstream requires it: the post-dose-weighting
		// transform would resize on its own, and every site that sizes a buffer
		// from Iframes[0]() sits inside pre_dw_sum_needed, i.e. a case where
		// this transform ran. Keeping it does mean the emptiness test further
		// down cannot detect an elided buffer, so need_real_space_before_dw is
		// the only guard.
		if (need_real_space_before_dw)
			NewFFT::inverseFourierTransform(Fframes[iframe], Iframes[iframe]());
		// Unfortunately, we cannot deallocate Fframes here because of dose-weighting
	}
	}
	RCTOC(TIMING_GLOBAL_IFFT);

	// Patch based alignment
	MC_STAGE("patch alignment");
	logfile << std::endl << "Local alignments:" << std::endl;
	logfile << "Patches: X = " << patch_x << " Y = " << patch_y << std::endl;
	if (!do_local) {
		logfile << "Too few patches to do local alignments. Local alignment is skipped." << std::endl;
	}

	if (do_local) {
		const int patch_nx = nx / patch_x, patch_ny = ny / patch_y, n_patches = patch_x * patch_y;
		std::vector<RFLOAT> patch_xshifts, patch_yshifts, patch_frames, patch_xs, patch_ys;
		std::vector<double> patch_confs;
		std::vector<MultidimArray<fComplex> > Fpatches(n_groups);

#ifdef _CUDA_ENABLED
		cufftComplex *d_patch_fcomplex_buffer = nullptr;
		size_t sz_cached_patch_fcomplex = 0;
		// Movie-local scratch is borrowed by alignment. The guard owns only this
		// allocation; alignment owns its separate per-call resources.

		struct PatchFourierScratchGuard {
			cufftComplex **slot;
			~PatchFourierScratchGuard() {
				cufftComplex *owned = *slot; *slot = nullptr;
				if (owned) cudaFree(owned);
			}
		} patch_fcomplex_guard{&d_patch_fcomplex_buffer};
#endif

		// One definition of the patch bounds, for the batched pass and the loop.
		auto patch_bounds = [&](int iy, int ix, int &x_start, int &x_end, int &y_start, int &y_end) {
			x_start = ix * patch_nx; y_start = iy * patch_ny; // Inclusive
			x_end = x_start + patch_nx; y_end = y_start + patch_ny; // Exclusive
			if (x_end > nx) x_end = nx;
			if (y_end > ny) y_end = ny;
			// make patch size even
			if ((x_end - x_start) % 2 == 1) {
				if (x_end == nx) x_start++;
				else x_end--;
			}
			if ((y_end - y_start) % 2 == 1) {
				if (y_end == ny) y_start++;
				else y_end--;
			}
		};

#ifdef _CUDA_ENABLED
		// Batched resident alignment (docs/batched_patch_alignment.md). It only
		// computes; each done patch's log lines and results are consumed in patch
		// order by the loop below, which keeps the non-convergence retry and every
		// other per-patch decision unchanged. Patches it did not align take the
		// per-patch device path.
		std::vector<CudaMovieSession::PatchBatchOutcome> batched;
		if (movie_session && !(is_v2 && v2_tukey_window)) {
			std::vector<CudaMovieSession::PatchBox> boxes;
			for (int iy = 0; iy < patch_y; iy++) {
				for (int ix = 0; ix < patch_x; ix++) {
					int x_start, x_end, y_start, y_end;
					patch_bounds(iy, ix, x_start, x_end, y_start, y_end);
					boxes.push_back({x_start, y_start, x_end - x_start, y_end - y_start});
				}
			}
			RCTIC(TIMING_PATCH_ALIGN);
			movie_session->alignPatchesBatched(boxes, n_groups, group_start.data(), group_size.data(),
				bfactor / (prescaling * prescaling), max_iter, ccf_downsample, patchBatchCap(), batched, is_v2);
			RCTOC(TIMING_PATCH_ALIGN);
		}
#endif

		int ipatch = 1;
		for (int iy = 0; iy < patch_y; iy++) {
			for (int ix = 0; ix < patch_x; ix++) {
				int x_start, x_end, y_start, y_end;
				patch_bounds(iy, ix, x_start, x_end, y_start, y_end);

				int x_center = (x_start + x_end - 1) / 2, y_center = (y_start + y_end - 1) / 2;
				logfile << "Patch (" << iy + 1 << ", " << ix + 1 << "): " << ipatch << " / " << patch_x * patch_y;
				logfile << ", X range = [" << x_start << ", " << x_end << "), Y range = [" << y_start << ", " << y_end << ")";
				logfile << ", Center = (" << x_center << ", " << y_center << ")" << std::endl;
				ipatch++;

				std::vector<RFLOAT> local_xshifts(n_groups), local_yshifts(n_groups);
				std::vector<double> local_confs(n_groups, 1.0);
				const int patch_w = x_end - x_start;
				const int patch_h = y_end - y_start;
				const int patch_nfx = patch_w / 2 + 1;
				bool converged = false;

#ifdef _CUDA_ENABLED
				// Distinguishes the two ways the device attempt can decline to produce
				// shifts (issue #69): device_prep_ok == false is a resource failure
				// that happened before any shift existed, whereas prep_ok with
				// converged == false is a completed alignment reporting its
				// convergence verdict. Only the first is a fallback candidate.
				bool device_prep_ok = false;
				const CudaMovieSession::PatchBatchOutcome *batch_outcome =
					batched.empty() ? nullptr : &batched[iy * patch_x + ix];
				if (batch_outcome && batch_outcome->done) {
					// Completed on the device: the same verdict and shifts the
					// per-patch call below would have produced.
					device_prep_ok = true;
					writePatchBatchLog(logfile, batch_outcome->log);
					converged = batch_outcome->log.converged;
					local_xshifts = batch_outcome->xshifts;
					local_yshifts = batch_outcome->yshifts;
					if (is_v2 && batch_outcome->log.confidences.size() == (size_t)n_groups) {
						local_confs = batch_outcome->log.confidences;
					}
				} else if (movie_session && !(is_v2 && v2_tukey_window)) {
					RCTIC(TIMING_PREP_PATCH);
					// Only each group's CCF window is kept (cudaExtractPatchWindow).
					int window_nx = 0, window_ny = 0;
					if (is_v2) {
						v2PatchSpectrumWindow(patch_w, patch_h, bfactor / (prescaling * prescaling), ccf_downsample, window_nx, window_ny);
					} else {
						patchSpectrumWindow(patch_w, patch_h, bfactor / (prescaling * prescaling), ccf_downsample, window_nx, window_ny);
					}
					size_t sz_fpatches = (size_t)n_groups * window_ny * (window_nx / 2 + 1) * sizeof(cufftComplex);
					if (!d_patch_fcomplex_buffer || sz_cached_patch_fcomplex < sz_fpatches) {
						cufftComplex *stale = d_patch_fcomplex_buffer;
                        d_patch_fcomplex_buffer = nullptr;
                        sz_cached_patch_fcomplex = 0;
                        if (stale && cudaFree(stale) != cudaSuccess)
                            REPORT_ERROR("Failed to release patch Fourier scratch");
						const cudaError_t patch_alloc_error = cudaMalloc((void**)&d_patch_fcomplex_buffer, sz_fpatches);
                        if (cudaErrorPoisonsContext(patch_alloc_error))
                            REPORT_ERROR("Fatal CUDA allocation failure preparing patch Fourier scratch");
                        if (patch_alloc_error != cudaSuccess) {
							d_patch_fcomplex_buffer = nullptr;
							sz_cached_patch_fcomplex = 0;
						} else {
							sz_cached_patch_fcomplex = sz_fpatches;
						}
					}
					if (d_patch_fcomplex_buffer) {
						device_prep_ok = movie_session->preparePatchInVram(x_start, y_start, patch_w, patch_h, n_groups, group_start.data(), group_size.data(), d_patch_fcomplex_buffer, window_nx, window_ny);
					}
					RCTOC(TIMING_PREP_PATCH);

					if (device_prep_ok) {
						RCTIC(TIMING_PATCH_ALIGN);
						if (is_v2) {
							converged = cudaAlignPatchDeviceV2(d_patch_fcomplex_buffer, n_groups, patch_w, patch_h, bfactor / (prescaling * prescaling), local_xshifts, local_yshifts, &local_confs, max_iter, ccf_downsample, gpu_id, logfile, false, nullptr, 0, true);
						} else {
							movie_session->getPatchAlignmentWorkspace().setSpectrumWindowed(true);
							converged = cudaAlignPatchDeviceWithWorkspace(movie_session->getPatchAlignmentWorkspace(), d_patch_fcomplex_buffer, n_groups, patch_w, patch_h, bfactor / (prescaling * prescaling), local_xshifts, local_yshifts, max_iter, ccf_downsample, gpu_id, logfile, false);
						}
						RCTOC(TIMING_PATCH_ALIGN);
					}
				}
				if (movie_session && !device_prep_ok) {
					// Issue #69, corrected after review. The question here is whether a
					// retry is safe, and it must NOT be answered from a later
					// cudaGetLastError() read.
					//
					// preparePatchInVram's own error handler consumes the code: it
					// reads it, logs it, and returns false. cudaGetLastError() is the
					// host thread's last-error slot and that read resets it, so by the
					// time we get here it reports cudaSuccess. Absence of a pending
					// error is not a certificate that the context is healthy -- it only
					// means nothing has been recorded since. Treating it as one turns a
					// fatal, already-consumed failure into a permitted retry, which is
					// exactly the lost-error contract this branch was pulled up on.
					//
					// So the session preserves the status of the stage that actually
					// failed, and BOTH that and the pending slot are consulted: either
					// can independently prove the context is dead. Preferring only the
					// recorded status would reintroduce the same bug from the other
					// side, because the session keeps the FIRST failure -- a benign
					// early allocation miss would then mask a fatal fault on a later
					// patch of the same movie.
					const CudaFailureState &failure = movie_session->getFailureState();
					const cudaError_t recorded = failure.firstError();
					const cufftResult recorded_cufft = failure.firstCufftError();
					const cudaError_t pending = cudaGetLastError();
					const CudaRetryDecision decision = cudaRetryDecisionFor(failure, pending);

					if (decision.verdict == CUDA_RETRY_FATAL) {
						// Attribute to the stage that recorded the poisoning code when
						// there is one. If the verdict came from the pending slot
						// instead, no stage recorded it, and saying so is better than
						// printing the location of some earlier unrelated failure.
						std::string origin;
						if (failure.isPoisoned()) {
							origin = std::string(", recorded at ") + failure.fatalStage()
							       + ":" + integerToString(failure.fatalLine());
						} else {
							origin = ", pending on this thread; no stage recorded it";
						}
						REPORT_ERROR_STR("CUDA device context is unusable for " << fn_mic
						                 << " (patch " << iy + 1 << ", " << ix + 1 << "): "
						                 << cudaGetErrorString(decision.decisive)
						                 << origin
						                 << ". Refusing to retry alignment on a poisoned context.");
					}

					// Permitted. Say precisely what is about to happen: alignPatch()
					// dispatches cudaAlignPatch() again while use_gpu is true, so on a
					// GPU run this is a CUDA re-dispatch on the same device, NOT a CPU
					// fallback. It is only a CPU fallback when the CPU backend is
					// selected. Reporting it as a fallback would overstate the recovery
					// this branch supports.
					logfile << "WARNING: resident patch preparation did not complete for patch ("
					        << iy + 1 << ", " << ix + 1 << ")";
					if (recorded != cudaSuccess) {
						logfile << "; recorded CUDA error " << cudaGetErrorString(recorded)
						        << " at " << failure.firstStage()
						        << ":" << failure.firstLine();
					} else if (recorded_cufft != CUFFT_SUCCESS) {
						logfile << "; recorded cuFFT error code " << recorded_cufft
						        << " at " << failure.firstStage()
						        << ":" << failure.firstLine();
					} else if (pending != cudaSuccess) {
						logfile << "; pending CUDA error " << cudaGetErrorString(pending)
						        << " (no stage recorded one)";
					} else {
						logfile << "; no CUDA or cuFFT error was recorded by any stage";
					}
					logfile << ". Classified recoverable, so this patch is re-attempted through "
					        << (use_gpu ? "alignPatch(), which re-dispatches CUDA on the same "
					                      "device -- this is not a CPU fallback"
					                    : "the CPU path")
					        << "." << std::endl;
				}
				if (!converged)
#endif
				{
#ifdef _CUDA_ENABLED
					// Issue #69: restart the shift state before the second attempt.
					//
					// alignPatch() and cudaAlignPatchDevice() both *accumulate*
					// (xshifts[i] += cur_xshifts[i]) and neither reads the incoming
					// values to pre-shift its input. The caller owes them the invariant
					// that the incoming shifts already describe the supplied Fframes.
					//
					// A resident attempt that ran and did not converge leaves its
					// estimate S1 in these vectors, and applied its Fourier phase
					// shifts only to d_patch_fcomplex_buffer -- its own scratch, which
					// the next preparePatchInVram overwrites wholesale. The resident
					// real frames and the host Iframes are untouched by a patch
					// attempt. So the retry below re-extracts exactly the same
					// unshifted data and would add an independent second estimate S2
					// on top of S1, publishing roughly twice the true local shift for
					// this patch.
					//
					// Because the first attempt modified nothing else, zeroing these
					// two vectors restores everything it touched, and the retry starts
					// from the same state the first attempt started from.
					local_xshifts.assign(local_xshifts.size(), (RFLOAT)0);
					local_yshifts.assign(local_yshifts.size(), (RFLOAT)0);
					if (is_v2) local_confs.assign(local_confs.size(), 1.0);
#endif
#ifdef _CUDA_ENABLED
					// Issue #192: a completed resident attempt that did not converge
					// leaves d_Iframes valid, so the retry input is built from it
					// instead of downloading the movie. This is the spectrum
					// cudaPreparePatch makes from the downloaded frames: same group
					// sums in the same order, same R2C plan, same scaling. Only a
					// failure here (or a failed first preparation) takes the
					// download path below.
					bool resident_retry_prep_done = false;
					if (movie_session && device_prep_ok &&
					    !movie_session->admitPatchRetry(patch_w, patch_h, n_groups,
					        bfactor / (prescaling * prescaling), ccf_downsample, is_v2)) {
						refuse_fallback_if_fatal(movie_session->getFailureState(), "patch retry admission");
						// Preserve both globally aligned representations: patch preparation
						// reads the real frames; dose weighting later reads the spectra.
						if (!movie_session->downloadRealFrames(Iframes) ||
						    !movie_session->downloadFourierFrames(Fframes))
							REPORT_ERROR("Failed to preserve aligned frames after patch retry admission decline");
						host_frames_are_raw = false;
						discard_preprocessing_session("patch retry admission");
						cufftComplex *stale = d_patch_fcomplex_buffer;
						d_patch_fcomplex_buffer = nullptr;
						sz_cached_patch_fcomplex = 0;
						if (stale) HANDLE_ERROR(cudaFree(stale));
					}
					// Preserve the independent second attempt, including its full
					// spectrum and fresh workspace. Only the PCIe round trip goes away.
					mc_cuda::ScopedDeviceMemory<1> retry_owner(movie_session ? &movie_session->getFailureState() : nullptr);
					cufftComplex *retry_spectra = nullptr;
					if (movie_session && device_prep_ok) {
						RCTIC(TIMING_PREP_PATCH);
						resident_retry_prep_done = movie_session->prepareRetrySpectra(
							x_start, y_start, patch_w, patch_h, n_groups,
							group_start.data(), group_size.data(), retry_spectra, retry_owner);
						// The owner records any cleanup failure in the session.
						if (!resident_retry_prep_done) (void)retry_owner.releaseAll();
						RCTOC(TIMING_PREP_PATCH);
						if (!resident_retry_prep_done) {
							// Same rule as above: the preserved status and the pending
							// slot both decide, never the slot alone.
							const CudaRetryDecision decision = cudaRetryDecisionFor(
								movie_session->getFailureState(), cudaGetLastError());
							if (decision.verdict == CUDA_RETRY_FATAL) {
								REPORT_ERROR_STR("CUDA device context is unusable for " << fn_mic
								                 << " (patch " << iy + 1 << ", " << ix + 1 << "): "
								                 << cudaGetErrorString(decision.decisive)
								                 << ". Refusing to retry alignment on a poisoned context.");
							}
							logfile << "WARNING: resident retry preparation did not complete for patch ("
							        << iy + 1 << ", " << ix + 1 << "); classified recoverable, "
							        << "retrying from the downloaded frames." << std::endl;
						}
					}
#endif
					// Host frames are deliberately raw on the resident path. If a
					// device patch attempt falls back, download the aligned real frames
					// before either CUDA staging or CPU patch preparation reads them.
#ifdef _CUDA_ENABLED
					if (resident_retry_prep_done) {
						// Nothing reads the host frames on this retry.
					} else if (movie_session && host_frames_are_raw) {
						if (!movie_session->downloadRealFrames(Iframes))
							REPORT_ERROR("Failed to download resident real frames for patch fallback");
						host_frames_are_raw = false;
					} else if (movie_session && (Iframes.empty() || Iframes[0]().nzyxdim == 0)) {
						// The #126 arm never set host_frames_are_raw, because there is no
						// raw host movie to mark: the device ingest skipped the host read
						// entirely. Without this the gate above is false, nothing is
						// downloaded, and cudaPreparePatch/the CPU patch path read
						// XSIZE(Iframes[0]()) == 0. The unweighted-reconstruction
						// fallback below already carries exactly this arm; the patch
						// retry was missing it.
						if (!movie_session->downloadRealFrames(Iframes))
							REPORT_ERROR("Failed to download resident real frames for patch fallback");
					}
#endif
					RCTIC(TIMING_PREP_PATCH);
#ifdef _CUDA_ENABLED
					bool cuda_patch_prep_done = resident_retry_prep_done;
#else
					bool cuda_patch_prep_done = false;
#endif
#ifdef _CUDA_ENABLED
					// Issue #69, second boundary. The health check above runs BEFORE
					// this preparation, so it cannot see a fatal error raised HERE --
					// and cudaPreparePatch's own handler consumes the code and returns
					// false, clearing the last-error slot. alignPatch() below then
					// re-dispatches CUDA whenever use_gpu is set, so without this the
					// retry can land on a context this very stage just killed.
					// Peeking at the cleared slot afterwards is not sufficient; the
					// status has to be carried out of the helper.
					CudaFailureState fallback_prep_failure;
					if (use_gpu && !cuda_patch_prep_done && !(is_v2 && v2_tukey_window)) {
						cuda_patch_prep_done = cudaPreparePatch(
							Iframes, x_start, x_end, y_start, y_end,
							n_groups, group_start, group_size, Fpatches,
							gpu_id, logfile, &fallback_prep_failure
						);
						if (!cuda_patch_prep_done) {
							const CudaRetryDecision after_prep = cudaRetryDecisionFor(
								fallback_prep_failure, cudaGetLastError());
							if (after_prep.verdict == CUDA_RETRY_FATAL) {
								std::string origin;
								if (fallback_prep_failure.isPoisoned()) {
									origin = std::string(", recorded at ")
									       + fallback_prep_failure.fatalStage() + ":"
									       + integerToString(fallback_prep_failure.fatalLine());
								} else {
									origin = ", pending on this thread; no stage recorded it";
								}
								REPORT_ERROR_STR("CUDA device context is unusable after fallback patch "
								                 "preparation for " << fn_mic
								                 << " (patch " << iy + 1 << ", " << ix + 1 << "): "
								                 << cudaGetErrorString(after_prep.decisive) << origin
								                 << ". Refusing to re-dispatch alignment on a poisoned "
								                    "context; the host path would return to the same device.");
							}
							logfile << "WARNING: CUDA patch preparation declined for patch ("
							        << iy + 1 << ", " << ix + 1 << "); classified recoverable, "
							        << "continuing with host patch preparation." << std::endl;
						}
					}
#endif
					if (!cuda_patch_prep_done) {
					std::vector<MultidimArray<float> >Ipatches(n_threads);
					#pragma omp parallel for num_threads(n_threads)
					for (int igroup = 0; igroup < n_groups; igroup++) {
						const int tid = omp_get_thread_num();
						const int ph = y_end - y_start, pw = x_end - x_start;
						Ipatches[tid].reshape(ph, pw); // end is not included
						Ipatches[tid].initZeros();
						RCTIC(TIMING_CLIP_PATCH);
						for (int iframe = group_start[igroup]; iframe < group_start[igroup] + group_size[igroup]; iframe++) {
							for (int ipy = y_start; ipy < y_end; ipy++) {
								for (int ipx = x_start; ipx < x_end; ipx++) {
									DIRECT_A2D_ELEM(Ipatches[tid], ipy - y_start, ipx - x_start) += DIRECT_A2D_ELEM(Iframes[iframe](), ipy, ipx);
								}
							}
						}
						if (is_v2 && v2_tukey_window) {
							double mean_val = 0.0;
							const size_t n_pix = (size_t)ph * pw;
							for (int ipy = 0; ipy < ph; ipy++)
								for (int ipx = 0; ipx < pw; ipx++)
									mean_val += DIRECT_A2D_ELEM(Ipatches[tid], ipy, ipx);
							mean_val = n_pix > 0 ? mean_val / (double)n_pix : 0.0;
							for (int ipy = 0; ipy < ph; ipy++) {
								const double wy = MotionEngineV2::tukeyValue(ipy, ph, 0.1);
								for (int ipx = 0; ipx < pw; ipx++) {
									const double wx = MotionEngineV2::tukeyValue(ipx, pw, 0.1);
									DIRECT_A2D_ELEM(Ipatches[tid], ipy, ipx) = (float)((DIRECT_A2D_ELEM(Ipatches[tid], ipy, ipx) - mean_val) * wx * wy);
								}
							}
						}
						RCTOC(TIMING_CLIP_PATCH);

						RCTIC(TIMING_PATCH_FFT);
						NewFFT::FourierTransform(Ipatches[tid], Fpatches[igroup]);
						RCTOC(TIMING_PATCH_FFT);
					}
					}
					RCTOC(TIMING_PREP_PATCH);

					RCTIC(TIMING_PATCH_ALIGN);
#ifdef _CUDA_ENABLED
					if (resident_retry_prep_done) {
						if (is_v2) {
							converged = cudaAlignPatchDeviceV2(retry_spectra, n_groups, patch_w, patch_h,
								bfactor / (prescaling * prescaling), local_xshifts, local_yshifts,
								&local_confs, max_iter, ccf_downsample, gpu_id, logfile, false);
						} else {
							converged = cudaAlignPatchDevice(retry_spectra, n_groups, patch_w, patch_h,
								bfactor / (prescaling * prescaling), local_xshifts, local_yshifts,
								max_iter, ccf_downsample, gpu_id, logfile, false);
						}
						HANDLE_ERROR(retry_owner.releaseAll());
					} else
#endif
					{
						if (is_v2) {
							converged = alignPatchV2(Fpatches, patch_w, patch_h, bfactor / (prescaling * prescaling), local_xshifts, local_yshifts, &local_confs, logfile, false);
						} else {
							converged = alignPatch(Fpatches, patch_w, patch_h, bfactor / (prescaling * prescaling), local_xshifts, local_yshifts, logfile);
						}
					}
					RCTOC(TIMING_PATCH_ALIGN);
				}
				if (!converged) continue;

				std::vector<RFLOAT> interpolated_xshifts(n_frames), interpolated_yshifts(n_frames);
				interpolateShifts(group_start, group_size, local_xshifts, local_yshifts, n_frames, interpolated_xshifts, interpolated_yshifts);
				if (interpolate_shifts) {
					// Recenter to the first frame
					recenterShiftsToFirstFrame(interpolated_xshifts, interpolated_yshifts);
					// Store shifts
					for (int iframe = 0; iframe < n_frames; iframe++) {
						patch_xshifts.push_back(interpolated_xshifts[iframe]);
						patch_yshifts.push_back(interpolated_yshifts[iframe]);
						patch_frames.push_back(iframe);
						patch_xs.push_back(x_center);
						patch_ys.push_back(y_center);
						patch_confs.push_back(1.0);
					}
				} else { // only recenter to the center
					for (int igroup = 0; igroup < n_groups; igroup++) {
						patch_xshifts.push_back(local_xshifts[igroup] - interpolated_xshifts[0]);
						patch_yshifts.push_back(local_yshifts[igroup] - interpolated_yshifts[0]);
						RFLOAT middle_frame = is_v2
							? (RFLOAT)(group_start[igroup] + (group_size[igroup] - 1) / 2.0)
							: (RFLOAT)(group_start[igroup] + group_size[igroup] / 2.0);
						patch_frames.push_back(middle_frame);
						patch_xs.push_back(x_center);
						patch_ys.push_back(y_center);
						patch_confs.push_back(igroup < (int)local_confs.size() ? local_confs[igroup] : 1.0);
					}
				}
			}
		}
		Fpatches.clear();
#ifdef _CUDA_ENABLED
		if (d_patch_fcomplex_buffer) {
            cufftComplex *owned = d_patch_fcomplex_buffer;
            d_patch_fcomplex_buffer = nullptr;
            if (cudaFree(owned) != cudaSuccess)
                REPORT_ERROR("Failed to release patch Fourier scratch");
        }
#endif

		// Fit polynomial model
		MC_STAGE("fit polynomial");
		RCTIC(TIMING_FIT_POLYNOMIAL);
		const int n_obs = patch_frames.size();
		const int n_params = 18;

		if (n_obs <= n_params) {
			std::cerr << fn_mic << ": too few valid local trajectories to fit local motion model." << std::endl;
			mic.model = NULL;
			goto skip_fitting; // TODO: Refactor!
		}

		Matrix1D <RFLOAT> coeffX(n_params), coeffY(n_params);
		bool v2_fit_used = false;
		double v2_rms_check_x = 0.0, v2_rms_check_y = 0.0;
		if (is_v2) {
			std::vector<MotionEngineV2::LocalObsV2> v2_obs(n_obs);
			for (int i = 0; i < n_obs; i++) {
				v2_obs[i].u = patch_xs[i] / nx - 0.5;
				v2_obs[i].v = patch_ys[i] / ny - 0.5;
				v2_obs[i].z = patch_frames[i];
				v2_obs[i].x = patch_xshifts[i];
				v2_obs[i].y = patch_yshifts[i];
				v2_obs[i].conf = (i < (int)patch_confs.size()) ? patch_confs[i] : 1.0;
			}
			const auto fit_mode = static_cast<MotionEngineV2::FitMode>(v2_fit_mode);
			const char *fit_tag = (fit_mode == MotionEngineV2::FIT_OLS) ? "v2 OLS"
				: (fit_mode == MotionEngineV2::FIT_B2_OLS) ? "v2 B2+OLS" : "v2 B2+IRLS";
			const MotionEngineV2::LocalFitResultV2 fit = MotionEngineV2::fitLocalModelV2(v2_obs, n_frames, fit_mode);
			if (fit.ok) {
				for (int j = 0; j < n_params; j++) {
					VEC_ELEM(coeffX, j) = fit.coeff_x[j];
					VEC_ELEM(coeffY, j) = fit.coeff_y[j];
				}
				v2_fit_used = true;
				v2_rms_check_x = fit.rms_weighted_x * prescaling;
				v2_rms_check_y = fit.rms_weighted_y * prescaling;
				logfile << " [" << fit_tag << "] patches=" << fit.n_patches
				        << " obs=" << fit.n_obs_used
				        << " iters=" << fit.irls_iters
				        << " outliers_downweighted=" << fit.n_outliers_downweighted
				        << " ridge_cubic=" << fit.ridge_cubic
				        << " sigma=" << fit.robust_sigma_px * prescaling << " px"
				        << " rms_raw=(" << fit.rms_raw_x * prescaling << ", " << fit.rms_raw_y * prescaling << ")"
				        << " rms_nuisance=(" << fit.rms_nuisance_x * prescaling << ", " << fit.rms_nuisance_y * prescaling << ")"
				        << " rms_weighted=(" << v2_rms_check_x << ", " << v2_rms_check_y << ") px" << std::endl;
			} else {
				logfile << " [" << fit_tag << "] declined (" << fit.reason << "); falling back to global-only." << std::endl;
				std::cerr << fn_mic << ": " << fit_tag << " could not fit local motion model (" << fit.reason << "). Global trajectory alone is used." << std::endl;
				mic.model = NULL;
				goto skip_fitting;
			}
		} else {
			Matrix2D <RFLOAT> matA(n_obs, n_params);
			Matrix1D <RFLOAT> vecX(n_obs), vecY(n_obs);
			for (int i = 0; i < n_obs; i++) {
				VEC_ELEM(vecX, i) = patch_xshifts[i]; VEC_ELEM(vecY, i) = patch_yshifts[i];

				const RFLOAT x = patch_xs[i] / nx - 0.5;
				const RFLOAT y = patch_ys[i] / ny - 0.5;
				const RFLOAT z = patch_frames[i];
				const RFLOAT x2 = x * x, y2 = y * y, xy = x * y, z2 = z * z;
				const RFLOAT z3 = z2 * z;

				MAT_ELEM(matA, i, 0)  =      z;
				MAT_ELEM(matA, i, 1)  =      z2;
				MAT_ELEM(matA, i, 2)  =      z3;

				MAT_ELEM(matA, i, 3)  = x  * z;
				MAT_ELEM(matA, i, 4)  = x  * z2;
				MAT_ELEM(matA, i, 5)  = x  * z3;

				MAT_ELEM(matA, i, 6)  = x2 * z;
				MAT_ELEM(matA, i, 7)  = x2 * z2;
				MAT_ELEM(matA, i, 8)  = x2 * z3;

				MAT_ELEM(matA, i, 9)  = y  * z;
				MAT_ELEM(matA, i, 10) = y  * z2;
				MAT_ELEM(matA, i, 11) = y  * z3;

				MAT_ELEM(matA, i, 12) = y2 * z;
				MAT_ELEM(matA, i, 13) = y2 * z2;
				MAT_ELEM(matA, i, 14) = y2 * z3;

				MAT_ELEM(matA, i, 15) = xy * z;
				MAT_ELEM(matA, i, 16) = xy * z2;
				MAT_ELEM(matA, i, 17) = xy * z3;
			}

			const RFLOAT EPS = 1e-10;
			solve(matA, vecX, coeffX, EPS);
			solve(matA, vecY, coeffY, EPS);
		}

#ifdef DEBUG_OWN
		std::cout << "Polynomial fitting coefficients for X and Y:" << std::endl;
		for (int i = 0; i < n_params; i++) {
			std::cout << i << " " << coeffX(i) << " " << coeffY(i) << std::endl;
		}
#endif

		ThirdOrderPolynomialModel *model = new ThirdOrderPolynomialModel();
		model->coeffX = coeffX; model->coeffY = coeffY;

		// Validation of the model:
		// Neighbouring target pixels must refer to more-or-less neighbouring
		// source pixels.
		// Because our local model is 2nd order in the X/Y plane,
		// the difference between neighbouring pixels is linear.
		// So we need to check only four corners.
		const RFLOAT corners[4][2] = {{0, 0}, {1, 0}, {0, 1}, {1, 1}};
		const RFLOAT dx = 1.0 / nx, dy = 1.0 / ny;
		const RFLOAT MAXIMUM_TOLERANCE = 3; // px
		RFLOAT largest_delta = 0;
		for (int z = 0; z < n_frames; z++) {
			RFLOAT x1, x2, x3, y1, y2, y3;
			for (int ic = 0; ic < 4; ic++) {
				model->getShiftAt(z, corners[ic][0], corners[ic][1], x1, y1);
				model->getShiftAt(z, corners[ic][0] + dx, corners[ic][1], x2, y2);
				model->getShiftAt(z, corners[ic][0], corners[ic][1] + dy, x3, y3);

				if (largest_delta < fabs(x2 - x1)) largest_delta = fabs(x2 - x1);
				if (largest_delta < fabs(x3 - x1)) largest_delta = fabs(x3 - x1);
				if (largest_delta < fabs(y2 - y1)) largest_delta = fabs(y2 - y1);
				if (largest_delta < fabs(y3 - y1)) largest_delta = fabs(y3 - y1);
			}
//			std::cout << fn_mic << " " << z << " largest delta: " << largest_delta << std::endl;
			if (largest_delta > MAXIMUM_TOLERANCE) break;
		}
		if (largest_delta > MAXIMUM_TOLERANCE) {
			std::cerr << fn_mic << ": could not fit a reasonable local motion model (delta > " << largest_delta << "). Global trajectory alone is used." << std::endl;
			delete model;
			goto skip_fitting; // TODO: Refactor!
		}
		mic.model = model;

#ifdef DEBUG_OWN
		std::cout << "Polynomial Fitting:" << std::endl;
#endif
		RFLOAT rms_x = 0, rms_y = 0;
	        for (int i = 0; i < n_obs; i++) {
			RFLOAT x_fitted, y_fitted;
			const RFLOAT x = patch_xs[i] / nx - 0.5;
			const RFLOAT y = patch_ys[i] / ny - 0.5;
			const RFLOAT z = patch_frames[i];

			model->getShiftAt(z, x, y, x_fitted, y_fitted);
			rms_x += (patch_xshifts[i] - x_fitted) * (patch_xshifts[i] - x_fitted);
			rms_y += (patch_yshifts[i] - y_fitted) * (patch_yshifts[i] - y_fitted);

			// These shifts and RMSDs are for reporting, so should be in the original pixel size
			mic.patchX.push_back(patch_xs[i] * prescaling);
			mic.patchY.push_back(patch_ys[i] * prescaling);
			mic.patchZ.push_back(z + first_frame_sum); // 1-indexed
			mic.localShiftX.push_back(patch_xshifts[i] * prescaling);
			mic.localShiftY.push_back(patch_yshifts[i] * prescaling);
			mic.localFitX.push_back(x_fitted * prescaling);
			mic.localFitY.push_back(y_fitted * prescaling);

#ifdef DEBUG_OWN
			std::cout << " x = " << x << " y = " << y << " z = " << z;
			std::cout << ", Xobs = " << patch_xshifts[i] * prescaling << " Xfit = " << x_fitted * prescaling;
			std::cout << ", Yobs = " << patch_yshifts[i] * prescaling << " Yfit = " << y_fitted * prescaling << std::endl;
#endif
		}
		rms_x = std::sqrt(rms_x / n_obs) * prescaling; rms_y = std::sqrt(rms_y / n_obs) * prescaling;
		logfile << std::endl << "Polynomial fit RMSD: X = " << rms_x << " px Y = " << rms_y << " px" << std::endl;
		const RFLOAT check_rms_x = v2_fit_used ? v2_rms_check_x : rms_x;
		const RFLOAT check_rms_y = v2_fit_used ? v2_rms_check_y : rms_y;
		if (check_rms_x >= fit_rmsd_threshold || check_rms_y >= fit_rmsd_threshold) {
			logfile << "The polynomial motion model did not explain the observation very well." << std::endl;
			logfile << "Local correction is disabled for this micrograph." << std::endl;
			delete mic.model;
			mic.model = NULL;

			// remove fitted trajectories
			for (int i = 0, ilim = mic.localFitX.size(); i < ilim; i++) {
				mic.localFitX[i] = 0;
				mic.localFitY[i] = 0;
			}
		}
		RCTOC(TIMING_FIT_POLYNOMIAL);
	} else { // !do_local
		mic.model = NULL;
	}

skip_fitting:
	MC_STAGE("release alignment");
#ifdef _CUDA_ENABLED
	// Local alignment scratch belongs to this movie, but reconstruction no longer
	// needs it. Check late release errors before any image can be submitted.
	if (movie_session && !movie_session->releasePatchAlignmentWorkspace())
		REPORT_ERROR("CUDA patch alignment workspace cleanup failed before reconstruction; refusing movie output.");
	// The retained full-frame cache is only needed while preparing local patches.
	if (use_gpu) cudaReleaseCachedFrames();
#endif
	if (pre_dw_sum_needed) {
		MC_STAGE("unweighted sums");
		// Pooled full-frame buffers (src/frame_buffer_pool.h). CUDA overwrites
		// every pixel on D2H copy; the CPU/fallback block below zeroes before
		// accumulating. Even/odd buffers are only needed when --even_odd_split is on.
		FrameBufferPool::instance().acquire(Iref(), ny, nx);
		if (even_odd_split) {
			FrameBufferPool::instance().acquire(Iref_odd(), ny, nx);
			FrameBufferPool::instance().acquire(Iref_even(), ny, nx);
		}

#ifdef _CUDA_ENABLED
		bool cuda_unweighted_done = false;
		if (movie_session) {
			const ThirdOrderPolynomialModel *poly_model = nullptr;
			if (mic.model != nullptr && mic.model->getModelVersion() == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) {
				poly_model = dynamic_cast<const ThirdOrderPolynomialModel*>(mic.model);
			}
			Image<float> *p_even = even_odd_split ? &Iref_even : nullptr;
			Image<float> *p_odd = even_odd_split ? &Iref_odd : nullptr;
			RCTIC(TIMING_REAL_SPACE_INTERPOLATION);
			logfile << "Summing frames before dose weighting (CUDA in-VRAM)..." << std::endl;
			ReconstructionOptions sum_opts;
			sum_opts.cubic = local_interp_cubic;
			cuda_unweighted_done = is_v2
				? movie_session->reconstructUnweightedV2(Iref, p_even, p_odd, poly_model, &sum_opts)
				: movie_session->reconstructUnweighted(Iref, p_even, p_odd, poly_model, &sum_opts);
			RCTOC(TIMING_REAL_SPACE_INTERPOLATION);
			if (!cuda_unweighted_done)
				refuse_fallback_if_fatal(movie_session->getFailureState(), "resident unweighted reconstruction");
		} else if (use_gpu) {
			const ThirdOrderPolynomialModel *poly_model = nullptr;
			if (mic.model != nullptr && mic.model->getModelVersion() == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) {
				poly_model = dynamic_cast<const ThirdOrderPolynomialModel*>(mic.model);
			}
			Image<float> *p_even = even_odd_split ? &Iref_even : nullptr;
			Image<float> *p_odd = even_odd_split ? &Iref_odd : nullptr;
			RCTIC(TIMING_REAL_SPACE_INTERPOLATION);
			logfile << "Summing frames before dose weighting (CUDA)..." << std::endl;
			CudaFailureState reconstruction_failure;
			ReconstructionOptions sum_opts;
			sum_opts.cubic = local_interp_cubic;
			cuda_unweighted_done = is_v2
				? cudaRealSpaceInterpolationV2(Iref, p_even, p_odd, Iframes, poly_model, gpu_id, logfile, &reconstruction_failure, &sum_opts)
				: cudaRealSpaceInterpolation(Iref, p_even, p_odd, Iframes, poly_model, gpu_id, logfile, &reconstruction_failure, &sum_opts);
			RCTOC(TIMING_REAL_SPACE_INTERPOLATION);
			if (!cuda_unweighted_done)
				refuse_fallback_if_fatal(reconstruction_failure, "unweighted reconstruction");
		}
		if (!cuda_unweighted_done)
#endif
		{
			// A failed CUDA download can leave partial pixels in the output images.
			// Reset before accumulating the CPU fallback to avoid mixing both paths.
			Iref().initZeros();
			if (even_odd_split) {
				Iref_even().initZeros();
				Iref_odd().initZeros();
			}
#ifdef _CUDA_ENABLED
			if (movie_session && host_frames_are_raw) {
				if (!movie_session->downloadRealFrames(Iframes))
					REPORT_ERROR("Failed to download resident real frames for unweighted fallback");
				host_frames_are_raw = false;
			} else if (movie_session && (Iframes.empty() || Iframes[0]().nzyxdim == 0)) {
				if (!movie_session->downloadRealFrames(Iframes))
					REPORT_ERROR("Failed to download resident real frames for unweighted fallback");
			}
#endif
			RCTIC(TIMING_REAL_SPACE_INTERPOLATION);
			logfile << "Summing frames before dose weighting: ";
			sumUnweightedFrames(Iref, even_odd_split ? &Iref_even : nullptr,
				even_odd_split ? &Iref_odd : nullptr, Iframes, mic.model, logfile);
			logfile << " done" << std::endl;
			RCTOC(TIMING_REAL_SPACE_INTERPOLATION);
		}

		// Apply binning
		RCTIC(TIMING_BINNING);
		if (!early_binning && bin_factor != 1) {
			binNonSquareImage(Iref, bin_factor);
			if (even_odd_split) {
				binNonSquareImage(Iref_odd, bin_factor);
				binNonSquareImage(Iref_even, bin_factor);
			}
		}
		RCTOC(TIMING_BINNING);

		// Final output
		RCTIC(TIMING_WRITE_RESULT);
		// NOT pre_dw_sum_needed. This decides whether an unweighted micrograph
		// is written, and it must exclude even_odd_split: with --even_odd_split
		// --dose_weighting the unweighted sum is computed for EVN/ODD only, and
		// writing a _noDW.mrc here would add an output the run never requested.
		// Same three variables, different question -- do not unify with the
		// shared predicate above.
		if (!do_dose_weighting || save_noDW) {
			Iref.setSamplingRateInHeader(output_angpix, output_angpix);
			// Hands Iref's pixels to the writer and leaves it empty. The
			// dose-weighting branch below reallocates it from scratch
			// (reshape + initZeros), so nothing reads it in between.
			submitImageWrite(Iref, !do_dose_weighting ? fn_avg : fn_avg_noDW,
			                 write_float16 ? Float16: Float);
			logfile << "Written aligned but non-dose weighted sum to " << (!do_dose_weighting ? fn_avg : fn_avg_noDW) << std::endl;
		}
		// ODD-EVEN Output
		if (even_odd_split)
		{
		Iref_odd.setSamplingRateInHeader(output_angpix, output_angpix);
		Iref_even.setSamplingRateInHeader(output_angpix, output_angpix);

		submitImageWrite(Iref_odd, fn_avg.withoutExtension() + "_ODD.mrc", write_float16 ? Float16: Float);
		submitImageWrite(Iref_even, fn_avg.withoutExtension() + "_EVN.mrc", write_float16 ? Float16: Float);
		logfile << "Written aligned but non-dose weighted sum of odd frames to " << (fn_avg.withoutExtension() + "_ODD.mrc") << std::endl;
		logfile << "Written aligned but non-dose weighted sum of even frames to " << (fn_avg.withoutExtension() + "_EVN.mrc") << std::endl;
		}
		RCTOC(TIMING_WRITE_RESULT);
	}

	// Dose weighting
	if (do_dose_weighting) {
		MC_STAGE("dose weighting");
		RCTIC(TIMING_DOSE_WEIGHTING);
		if (std::abs(voltage - 300) > 2 && std::abs(voltage - 200) > 2 && std::abs(voltage - 100) > 2) {
			REPORT_ERROR("Sorry, dose weighting is supported only for 300, 200 or 100 kV");
		}

        logfile << "Pre-exposure: = " << mic.pre_exposure << std::endl;

		std::vector <RFLOAT> doses(n_frames);
		for (int iframe = 0; iframe < n_frames; iframe++) {
			// dose AFTER each frame.
			doses[iframe] = mic.pre_exposure + dose_per_frame * (frames[iframe] + 1);
			if (std::abs(voltage - 200) <= 2) {
				doses[iframe] /= 0.8; // 200 kV electron is more damaging.
			} else if (std::abs(voltage - 100) <= 2) {
				doses[iframe] /= 0.64; // 100 kV electron is much more damaging.
			}
		}

		// CUDA reconstructDoseWeighted overwrites every pixel on D2H copy, and
		// the CPU/fallback block below always zeroes Iref() before accumulating.
		FrameBufferPool::instance().acquire(Iref(), ny, nx);

		// Compute per-frame intra-frame velocity vectors for blur-aware anisotropic weighting.
		std::vector<double> blur_vx, blur_vy;
		if (do_blur_weighting) {
			std::vector<double> sx_d(n_frames, 0.0), sy_d(n_frames, 0.0);
			for (int i = 0; i < n_frames && i < (int)xshifts.size(); ++i) {
				sx_d[i] = (double)xshifts[i];
				sy_d[i] = (double)yshifts[i];
			}
			MotionEngineV2::computeFrameVelocities(sx_d, sy_d, blur_vx, blur_vy);
			double max_speed = 0.0;
			for (int i = 0; i < n_frames; ++i)
				max_speed = std::max(max_speed, std::hypot(blur_vx[i], blur_vy[i]));
			logfile << "Blur-aware anisotropic frame weighting enabled (mode="
			        << (blur_signed ? "signed" : "positive")
			        << ", max_speed=" << max_speed << " px/frame)" << std::endl;
		}

#ifdef _CUDA_ENABLED
		bool cuda_dw_done = false;
		if (movie_session) {
			const ThirdOrderPolynomialModel *poly_model = nullptr;
			if (mic.model != nullptr && mic.model->getModelVersion() == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) {
				poly_model = dynamic_cast<const ThirdOrderPolynomialModel*>(mic.model);
			}
			logfile << "Dose weighting and summing frames (CUDA in-VRAM)..." << std::endl;
			// Nothing reads the real-space frames after dose weighting unless the
			// pre-dose-weighting sum is needed, so DW may use them as scratch.
			ReconstructionOptions dw_opts;
			dw_opts.cubic = local_interp_cubic;
			if (is_v2) {
				cuda_dw_done = movie_session->reconstructDoseWeightedV2(Iref, doses, angpix * prescaling, poly_model,
					do_blur_weighting, do_blur_weighting ? &blur_vx : nullptr, do_blur_weighting ? &blur_vy : nullptr,
					blur_signed, !pre_dw_sum_needed, &dw_opts);
			} else {
				cuda_dw_done = movie_session->reconstructDoseWeighted(Iref, doses, angpix * prescaling, poly_model, !pre_dw_sum_needed, &dw_opts);
			}
			if (!cuda_dw_done)
				refuse_fallback_if_fatal(movie_session->getFailureState(), "resident dose-weighted reconstruction");
		} else if (use_gpu) {
			const ThirdOrderPolynomialModel *poly_model = nullptr;
			if (mic.model != nullptr && mic.model->getModelVersion() == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) {
				poly_model = dynamic_cast<const ThirdOrderPolynomialModel*>(mic.model);
			}
			logfile << "Dose weighting and summing frames (CUDA)..." << std::endl;
			CudaFailureState reconstruction_failure;
			ReconstructionOptions dw_opts;
			dw_opts.cubic = local_interp_cubic;
			if (is_v2) {
				cuda_dw_done = cudaDoseWeightAndInterpolateV2(Fframes, Iref, doses, angpix * prescaling, poly_model, gpu_id, logfile,
					do_blur_weighting, do_blur_weighting ? &blur_vx : nullptr, do_blur_weighting ? &blur_vy : nullptr,
					blur_signed, &reconstruction_failure, &dw_opts);
			} else {
				cuda_dw_done = cudaDoseWeightAndInterpolate(Fframes, Iref, doses, angpix * prescaling, poly_model, gpu_id, logfile, &reconstruction_failure, &dw_opts);
			}
			if (!cuda_dw_done)
				refuse_fallback_if_fatal(reconstruction_failure, "dose-weighted reconstruction");
		}
		if (!cuda_dw_done)
#endif
		{
			// Discard any partial CUDA result before running the CPU reconstruction.
			Iref().initZeros();
#ifdef _CUDA_ENABLED
			// A power-spectrum request may have populated Fframes before global
			// alignment. Always refresh it from the resident, aligned Fourier
			// frames before taking the CPU dose-weighting fallback.
			if (movie_session) {
				if (!movie_session->downloadFourierFrames(Fframes))
					REPORT_ERROR("Failed to download aligned Fourier frames for dose-weighting fallback");
			}
#endif
			RCTIC(TIMING_DW_WEIGHT);
			if (do_blur_weighting) {
				doseWeightingBlurAware(Fframes, doses, angpix * prescaling, blur_vx, blur_vy, blur_signed);
			} else {
				doseWeighting(Fframes, doses, angpix * prescaling);
			}
			RCTOC(TIMING_DW_WEIGHT);

			// Update real space images
			RCTIC(TIMING_DW_IFFT);
			// Fframes are not read again for this movie, so FFTW may destroy them
			// instead of transforming a full-frame copy.
			#pragma omp parallel for num_threads(n_threads)
			for (int iframe = 0; iframe < n_frames; iframe++) {
				NewFFT::inverseFourierTransform(Fframes[iframe], Iframes[iframe](), NewFFT::FwdOnly, false);
			}
			RCTOC(TIMING_DW_IFFT);

			RCTIC(TIMING_REAL_SPACE_INTERPOLATION);
			logfile << "Summing frames after dose weighting: ";
			realSpaceInterpolation(Iref, Iframes, mic.model, logfile);
			logfile << " done" << std::endl;
			RCTOC(TIMING_REAL_SPACE_INTERPOLATION);
		}
		RCTOC(TIMING_DOSE_WEIGHTING);

		// Apply binning
		RCTIC(TIMING_BINNING);
		if (!early_binning && bin_factor != 1) {
			binNonSquareImage(Iref, bin_factor);
		}
		RCTOC(TIMING_BINNING);

		// Final output
		RCTIC(TIMING_WRITE_RESULT);
                Iref.setSamplingRateInHeader(output_angpix, output_angpix);
		submitImageWrite(Iref, fn_avg, write_float16 ? Float16: Float);
		logfile << "Written aligned and dose-weighted sum to " << fn_avg << std::endl;
		RCTOC(TIMING_WRITE_RESULT);
	}

	MC_STAGE("movie teardown");
#ifdef _CUDA_ENABLED
	// The session would otherwise be destroyed implicitly on return, still inside
	// this stage but unattributed. Same order relative to the frame-cache guard
	// (declared earlier, destroyed later); release() records its own errors.
	if (movie_session) {
		StageScope release_scope("session release");
		movie_session.reset();
	}
#endif
	// Set the start frame for the local motion model.
	mic.first_frame = frames[0] + 1; // NOTE that this is 1-indexed.

	timeval movie_end_time;
	gettimeofday(&movie_end_time, NULL);
	double movie_wall_sec = (movie_end_time.tv_sec - movie_start_time.tv_sec) +
	                        (movie_end_time.tv_usec - movie_start_time.tv_usec) / 1000000.0;
	logfile << "Full movie wall time: " << std::fixed << std::setprecision(3) << movie_wall_sec << " s" << std::endl;

	return true;
}

void MotioncorrRunner::recenterShiftsToFirstFrame(std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts) {
	if (xshifts.size() != yshifts.size())
		REPORT_ERROR("Assert failed for xshifts.size() == yshifts.size() in recenterShiftsToFirstFrame");
	if (xshifts.empty()) return;

	// Save the origin BEFORE mutating the arrays. Subtracting xshifts[0] in place while
	// iterating upwards zeroes the origin on the very first iteration, so every later
	// frame would subtract zero and keep its un-recentered absolute value.
	const RFLOAT origin_x = xshifts[0];
	const RFLOAT origin_y = yshifts[0];

	for (size_t iframe = 0; iframe < xshifts.size(); iframe++) {
		xshifts[iframe] -= origin_x;
		yshifts[iframe] -= origin_y;
	}
}

void MotioncorrRunner::interpolateShifts(std::vector<int> &group_start, std::vector<int> &group_size,
                                         std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts,
                                         int n_frames,
                                         std::vector<RFLOAT> &interpolated_xshifts, std::vector<RFLOAT> &interpolated_yshifts) {
	const int n_groups = group_start.size();
	if (n_groups < 2) REPORT_ERROR("Assert failed for n_groups >= 2");
	std::vector<RFLOAT> centers(n_groups);

	// Calculate anchor points
	for (int igroup = 0; igroup < n_groups; igroup++) {
		centers[igroup] = group_start[igroup] + group_size[igroup] / 2.0;
#ifdef DEBUG_OWN
		std::cout << "igroup = " << igroup << " center " << centers[igroup] << " x " << xshifts[igroup] << " y " << yshifts[igroup] << std::endl;
#endif
	}

	// Inter-/Extra-polate
	int cur_group = 0;
	for (int iframe = 0; iframe < n_frames; iframe++) {
		if (cur_group < n_groups - 2 && iframe >= centers[cur_group + 1]) cur_group++; // don't go to the last group

		// This formula can be used for both interpolation and extrapolation
		interpolated_xshifts[iframe] = (xshifts[cur_group] * (centers[cur_group + 1] - iframe) +
		                                xshifts[cur_group + 1] * (iframe - centers[cur_group])) /
		                               (centers[cur_group + 1] - centers[cur_group]);
		interpolated_yshifts[iframe] = (yshifts[cur_group] * (centers[cur_group + 1] - iframe) +
		                                yshifts[cur_group + 1] * (iframe - centers[cur_group])) /
		                               (centers[cur_group + 1] - centers[cur_group]);
#ifdef DEBUG_OWN
		std::cout << "iframe = " << iframe << " igroup " << cur_group << " x " << interpolated_xshifts[iframe] << " y " << interpolated_yshifts[iframe] << std::endl;
#endif
	}
}

void MotioncorrRunner::sumUnweightedFrames(Image<float> &sum, Image<float> *even,
        Image<float> *odd, std::vector<Image<float> > &frames,
        MotionModel *model, std::ostream &logfile) {
    // Input pixels remain owned by frames. The view is rebound only between
    // completed interpolation calls; no worker can outlive that call.
    std::vector<Image<float> > view(1), aligned(1);
    for (int iframe = 0; iframe < static_cast<int>(frames.size()); ++iframe) {
        view[0]().alias(frames[iframe]());
        aligned[0]().initZeros(frames[iframe]());
        // Model time is the selected movie's original relative frame index,
        // not the one-element view's index zero.
        realSpaceInterpolation_withoutsum(aligned, view, model, logfile, iframe);
        #pragma omp parallel for num_threads(n_threads)
        FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(sum()) {
            DIRECT_MULTIDIM_ELEM(sum(), n) += DIRECT_MULTIDIM_ELEM(aligned[0](), n);
        }
        Image<float> *split = (iframe % 2 == 0) ? even : odd;
        if (split) {
            #pragma omp parallel for num_threads(n_threads)
            FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY((*split)()) {
                DIRECT_MULTIDIM_ELEM((*split)(), n) += DIRECT_MULTIDIM_ELEM(aligned[0](), n);
            }
        }
    }
    // aligned is released here, before dose weighting; no corrected movie
    // stack survives into the following reconstruction.
}

void MotioncorrRunner::realSpaceInterpolation_withoutsum(std::vector<Image<float> > &Ialignedframes, std::vector<Image<float> > &Iframes, MotionModel *model, std::ostream &logfile, int frame_offset) {
	int model_version = MOTION_MODEL_NULL;
	if (model != NULL) {
		model_version = model->getModelVersion();
	}

	const int n_frames = Iframes.size();
	if (model_version == MOTION_MODEL_NULL) {
		// Simple sum
		for (int iframe = 0; iframe < n_frames; iframe++) {
			logfile << "." << std::flush;

			#pragma omp parallel for num_threads(n_threads)
//			FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Isum()) {
//				DIRECT_MULTIDIM_ELEM(Isum(), n) += DIRECT_MULTIDIM_ELEM(Iframes[iframe](), n);
//			}
			FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Ialignedframes[iframe]()) {
				DIRECT_MULTIDIM_ELEM(Ialignedframes[iframe](), n) += DIRECT_MULTIDIM_ELEM(Iframes[iframe](), n);
			}
		}
	} else if (model_version == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) { // Optimised code
		ThirdOrderPolynomialModel *polynomial_model = (ThirdOrderPolynomialModel*)model;
		if (motion_engine == MotionEngineV2::ENGINE_V2)
			realSpaceInterpolation_ThirdOrderPolynomial_withoutsum_V2(Ialignedframes, Iframes, *polynomial_model, logfile, frame_offset);
		else
			realSpaceInterpolation_ThirdOrderPolynomial_withoutsum(Ialignedframes, Iframes, *polynomial_model, logfile, frame_offset);
	} else { // general code
		const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
		for (int iframe = 0; iframe < n_frames; iframe++) {
			logfile << "." << std::flush;
			const RFLOAT z = iframe + frame_offset;

			#pragma omp parallel for num_threads(n_threads)
			for (int iy = 0; iy < ny; iy++) {
				const RFLOAT y = (RFLOAT)iy / ny - 0.5;
				for (int ix = 0; ix < nx; ix++) {
					const RFLOAT x = (RFLOAT)ix / nx - 0.5;
					bool valid = true;

					RFLOAT x_fitted, y_fitted;
					model->getShiftAt(z, x, y, x_fitted, y_fitted);
					x_fitted = ix - x_fitted; y_fitted = iy - y_fitted;

					int x0 = mc_warp::floorToInt(x_fitted);
					int y0 = mc_warp::floorToInt(y_fitted);
					const int x1 = x0 + 1;
					const int y1 = y0 + 1;

					// some conditions might seem redundant but necessary when overflow happened
					if (x0 < 0 || x1 < 0) {x0 = 0; valid = false;}
					if (y0 < 0 || y1 < 0) {y0 = 0; valid = false;}
					if (x1 >= nx || x0 >= nx - 1) {x0 = nx - 1; valid = false;}
					if (y1 >= ny || y0 >= ny - 1) {y0 = ny - 1; valid = false;}
					if (!valid) {
/*						DIRECT_A2D_ELEM(Isum(), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
						if (std::isnan(DIRECT_A2D_ELEM(Isum(), iy, ix))) {
							std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
						}
*/						DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
						if (std::isnan(DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix))) {
							std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
						}

						continue;
					}

					const RFLOAT fx = x_fitted - x0;
					const RFLOAT fy = y_fitted - y0;

					const RFLOAT d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
					const RFLOAT d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
					const RFLOAT d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
					const RFLOAT d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);

					const RFLOAT dx0 = LIN_INTERP(fx, d00, d01);
					const RFLOAT dx1 = LIN_INTERP(fx, d10, d11);
					const RFLOAT val = local_interp_cubic
						? (RFLOAT)keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, fx, fy)
						: LIN_INTERP(fy, dx0, dx1);
#ifdef DEBUG_OWN
					if (std::isnan(val)) {
						std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << " d00 " << d00 << " d01 " << d01 << " d10 " << d10 << " d11 " << d11 << " dx0 " << dx0 << " dx1 " << dx1 << std::endl;
					}
#endif
					//DIRECT_A2D_ELEM(Isum(), iy, ix) += val;
					DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) += val;
				} // y
			} // x
		} // frame
	} // general model
}

void MotioncorrRunner::realSpaceInterpolation_ThirdOrderPolynomial_withoutsum(std::vector<Image<float> > &Ialignedframes, std::vector<Image<float> > &Iframes, ThirdOrderPolynomialModel &model, std::ostream &logfile, int frame_offset) {
	const int n_frames = Iframes.size();
	const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
	const Matrix1D<RFLOAT> coeffX = model.coeffX, coeffY = model.coeffY;

	for (int iframe = 0; iframe < n_frames; iframe++) {
		logfile << "." << std::flush;

		const int model_frame = iframe + frame_offset;
		const RFLOAT z = model_frame, z2 = model_frame * model_frame;
		const RFLOAT z3 = z * z2;
		// Common terms
		const RFLOAT x_C0 = coeffX(0)  * z + coeffX(1)  * z2 + coeffX(2)  * z3;
		const RFLOAT x_C1 = coeffX(3)  * z + coeffX(4)  * z2 + coeffX(5)  * z3;
		const RFLOAT x_C2 = coeffX(6)  * z + coeffX(7)  * z2 + coeffX(8)  * z3;
		const RFLOAT x_C3 = coeffX(9)  * z + coeffX(10) * z2 + coeffX(11) * z3;
		const RFLOAT x_C4 = coeffX(12) * z + coeffX(13) * z2 + coeffX(14) * z3;
		const RFLOAT x_C5 = coeffX(15) * z + coeffX(16) * z2 + coeffX(17) * z3;
		const RFLOAT y_C0 = coeffY(0)  * z + coeffY(1)  * z2 + coeffY(2)  * z3;
		const RFLOAT y_C1 = coeffY(3)  * z + coeffY(4)  * z2 + coeffY(5)  * z3;
		const RFLOAT y_C2 = coeffY(6)  * z + coeffY(7)  * z2 + coeffY(8)  * z3;
		const RFLOAT y_C3 = coeffY(9)  * z + coeffY(10) * z2 + coeffY(11) * z3;
		const RFLOAT y_C4 = coeffY(12) * z + coeffY(13) * z2 + coeffY(14) * z3;
		const RFLOAT y_C5 = coeffY(15) * z + coeffY(16) * z2 + coeffY(17) * z3;

		#pragma omp parallel for num_threads(n_threads)
		for (int iy = 0; iy < ny; iy++) {
			const RFLOAT y = (RFLOAT)iy / ny - 0.5;
			for (int ix = 0; ix < nx; ix++) {
				const RFLOAT x = (RFLOAT)ix / nx - 0.5;
				bool valid = true;

				RFLOAT x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
				RFLOAT y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;

#ifdef VALIDATE_OPTIMISED_CODE
				RFLOAT x_fitted2, y_fitted2;
				model.getShiftAt(z, x, y, x_fitted2, y_fitted2);
				if (abs(x_fitted - x_fitted2) > 1E-4 || abs(y_fitted - y_fitted2) > 1E-4) {
					std::cout << "error at " << x << ", " << y << " : " << x_fitted << " " << x_fitted2 << " " << y_fitted << " " << y_fitted2 << std::endl;
				}
#endif
				x_fitted = ix - x_fitted; y_fitted = iy - y_fitted;

				int x0 = mc_warp::floorToInt(x_fitted);
				int y0 = mc_warp::floorToInt(y_fitted);
				const int x1 = x0 + 1;
				const int y1 = y0 + 1;

				// some conditions might seem redundant but necessary when overflow happened
				if (x0 < 0 || x1 < 0) {x0 = 0; valid = false;}
				if (y0 < 0 || y1 < 0) {y0 = 0; valid = false;}
				if (x1 >= nx || x0 >= nx - 1) {x0 = nx - 1; valid = false;}
				if (y1 >= ny || y0 >= ny - 1) {y0 = ny - 1; valid = false;}
				if (!valid) {
/*					DIRECT_A2D_ELEM(Isum(), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
#ifdef DEBUG_OWN
					if (std::isnan(DIRECT_A2D_ELEM(Isum(), iy, ix))) {
						std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
					}
#endif
*/					DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
#ifdef DEBUG_OWN
					if (std::isnan(DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix))) {
						std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
					}
#endif
					continue;
				}

				const RFLOAT fx = x_fitted - x0;
				const RFLOAT fy = y_fitted - y0;

//				std::cout << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
				const RFLOAT d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
				const RFLOAT d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
				const RFLOAT d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
				const RFLOAT d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);

				const RFLOAT dx0 = LIN_INTERP(fx, d00, d01);
				const RFLOAT dx1 = LIN_INTERP(fx, d10, d11);
				const RFLOAT val = local_interp_cubic
					? (RFLOAT)keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, fx, fy)
					: LIN_INTERP(fy, dx0, dx1);
#ifdef DEBUG_OWN
				if (std::isnan(val)) {
					std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << " d00 " << d00 << " d01 " << d01 << " d10 " << d10 << " d11 " << d11 << " dx0 " << dx0 << " dx1 " << dx1 << std::endl;
				}
#endif
				//DIRECT_A2D_ELEM(Isum(), iy, ix) += val;
				DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) += val;
			}
		}
	}
}

void MotioncorrRunner::realSpaceInterpolation(Image <float> &Isum, std::vector<Image<float> > &Iframes, MotionModel *model, std::ostream &logfile) {
	int model_version = MOTION_MODEL_NULL;
	if (model != NULL) {
		model_version = model->getModelVersion();
	}

	const int n_frames = Iframes.size();
	if (model_version == MOTION_MODEL_NULL) {
		// Simple sum
		for (int iframe = 0; iframe < n_frames; iframe++) {
			logfile << "." << std::flush;

			#pragma omp parallel for num_threads(n_threads)
			FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(Isum()) {
				DIRECT_MULTIDIM_ELEM(Isum(), n) += DIRECT_MULTIDIM_ELEM(Iframes[iframe](), n);
			}
		}
	} else if (model_version == MOTION_MODEL_THIRD_ORDER_POLYNOMIAL) { // Optimised code
		ThirdOrderPolynomialModel *polynomial_model = (ThirdOrderPolynomialModel*)model;
		if (motion_engine == MotionEngineV2::ENGINE_V2)
			realSpaceInterpolation_ThirdOrderPolynomial_V2(Isum, Iframes, *polynomial_model, logfile);
		else
			realSpaceInterpolation_ThirdOrderPolynomial(Isum, Iframes, *polynomial_model, logfile);
	} else { // general code
		const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
		for (int iframe = 0; iframe < n_frames; iframe++) {
			logfile << "." << std::flush;
			const RFLOAT z = iframe;

			#pragma omp parallel for num_threads(n_threads)
			for (int iy = 0; iy < ny; iy++) {
				const RFLOAT y = (RFLOAT)iy / ny - 0.5;
				for (int ix = 0; ix < nx; ix++) {
					const RFLOAT x = (RFLOAT)ix / nx - 0.5;
					bool valid = true;

					RFLOAT x_fitted, y_fitted;
					model->getShiftAt(z, x, y, x_fitted, y_fitted);
					x_fitted = ix - x_fitted; y_fitted = iy - y_fitted;

					int x0 = mc_warp::floorToInt(x_fitted);
					int y0 = mc_warp::floorToInt(y_fitted);
					const int x1 = x0 + 1;
					const int y1 = y0 + 1;

					// some conditions might seem redundant but necessary when overflow happened
					if (x0 < 0 || x1 < 0) {x0 = 0; valid = false;}
					if (y0 < 0 || y1 < 0) {y0 = 0; valid = false;}
					if (x1 >= nx || x0 >= nx - 1) {x0 = nx - 1; valid = false;}
					if (y1 >= ny || y0 >= ny - 1) {y0 = ny - 1; valid = false;}
					if (!valid) {
						DIRECT_A2D_ELEM(Isum(), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
						if (std::isnan(DIRECT_A2D_ELEM(Isum(), iy, ix))) {
							std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
						}
						continue;
					}

					const RFLOAT fx = x_fitted - x0;
					const RFLOAT fy = y_fitted - y0;

					const RFLOAT d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
					const RFLOAT d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
					const RFLOAT d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
					const RFLOAT d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);

					const RFLOAT dx0 = LIN_INTERP(fx, d00, d01);
					const RFLOAT dx1 = LIN_INTERP(fx, d10, d11);
					const RFLOAT val = local_interp_cubic
						? (RFLOAT)keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, fx, fy)
						: LIN_INTERP(fy, dx0, dx1);
#ifdef DEBUG_OWN
					if (std::isnan(val)) {
						std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << " d00 " << d00 << " d01 " << d01 << " d10 " << d10 << " d11 " << d11 << " dx0 " << dx0 << " dx1 " << dx1 << std::endl;
					}
#endif
					DIRECT_A2D_ELEM(Isum(), iy, ix) += val;
				} // y
			} // x
		} // frame
	} // general model
}

void MotioncorrRunner::realSpaceInterpolation_ThirdOrderPolynomial(Image <float> &Isum, std::vector<Image<float> > &Iframes, ThirdOrderPolynomialModel &model, std::ostream &logfile) {
	const int n_frames = Iframes.size();
	const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
	const Matrix1D<RFLOAT> coeffX = model.coeffX, coeffY = model.coeffY;

	for (int iframe = 0; iframe < n_frames; iframe++) {
		logfile << "." << std::flush;

		const RFLOAT z = iframe, z2 = iframe * iframe;
		const RFLOAT z3 = z * z2;
		// Common terms
		const RFLOAT x_C0 = coeffX(0)  * z + coeffX(1)  * z2 + coeffX(2)  * z3;
		const RFLOAT x_C1 = coeffX(3)  * z + coeffX(4)  * z2 + coeffX(5)  * z3;
		const RFLOAT x_C2 = coeffX(6)  * z + coeffX(7)  * z2 + coeffX(8)  * z3;
		const RFLOAT x_C3 = coeffX(9)  * z + coeffX(10) * z2 + coeffX(11) * z3;
		const RFLOAT x_C4 = coeffX(12) * z + coeffX(13) * z2 + coeffX(14) * z3;
		const RFLOAT x_C5 = coeffX(15) * z + coeffX(16) * z2 + coeffX(17) * z3;
		const RFLOAT y_C0 = coeffY(0)  * z + coeffY(1)  * z2 + coeffY(2)  * z3;
		const RFLOAT y_C1 = coeffY(3)  * z + coeffY(4)  * z2 + coeffY(5)  * z3;
		const RFLOAT y_C2 = coeffY(6)  * z + coeffY(7)  * z2 + coeffY(8)  * z3;
		const RFLOAT y_C3 = coeffY(9)  * z + coeffY(10) * z2 + coeffY(11) * z3;
		const RFLOAT y_C4 = coeffY(12) * z + coeffY(13) * z2 + coeffY(14) * z3;
		const RFLOAT y_C5 = coeffY(15) * z + coeffY(16) * z2 + coeffY(17) * z3;

		#pragma omp parallel for num_threads(n_threads)
		for (int iy = 0; iy < ny; iy++) {
			const RFLOAT y = (RFLOAT)iy / ny - 0.5;
			for (int ix = 0; ix < nx; ix++) {
				const RFLOAT x = (RFLOAT)ix / nx - 0.5;
				bool valid = true;

				RFLOAT x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
				RFLOAT y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;

#ifdef VALIDATE_OPTIMISED_CODE
				RFLOAT x_fitted2, y_fitted2;
				model.getShiftAt(z, x, y, x_fitted2, y_fitted2);
				if (abs(x_fitted - x_fitted2) > 1E-4 || abs(y_fitted - y_fitted2) > 1E-4) {
					std::cout << "error at " << x << ", " << y << " : " << x_fitted << " " << x_fitted2 << " " << y_fitted << " " << y_fitted2 << std::endl;
				}
#endif
				x_fitted = ix - x_fitted; y_fitted = iy - y_fitted;

				int x0 = mc_warp::floorToInt(x_fitted);
				int y0 = mc_warp::floorToInt(y_fitted);
				const int x1 = x0 + 1;
				const int y1 = y0 + 1;

				// some conditions might seem redundant but necessary when overflow happened
				if (x0 < 0 || x1 < 0) {x0 = 0; valid = false;}
				if (y0 < 0 || y1 < 0) {y0 = 0; valid = false;}
				if (x1 >= nx || x0 >= nx - 1) {x0 = nx - 1; valid = false;}
				if (y1 >= ny || y0 >= ny - 1) {y0 = ny - 1; valid = false;}
				if (!valid) {
					DIRECT_A2D_ELEM(Isum(), iy, ix) += DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
#ifdef DEBUG_OWN
					if (std::isnan(DIRECT_A2D_ELEM(Isum(), iy, ix))) {
						std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
					}
#endif
					continue;
				}

				const RFLOAT fx = x_fitted - x0;
				const RFLOAT fy = y_fitted - y0;

//				std::cout << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << std::endl;
				const RFLOAT d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
				const RFLOAT d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
				const RFLOAT d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
				const RFLOAT d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);

				const RFLOAT dx0 = LIN_INTERP(fx, d00, d01);
				const RFLOAT dx1 = LIN_INTERP(fx, d10, d11);
				const RFLOAT val = local_interp_cubic
					? (RFLOAT)keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, fx, fy)
					: LIN_INTERP(fy, dx0, dx1);
#ifdef DEBUG_OWN
				if (std::isnan(val)) {
					std::cerr << "ix = " << ix << " xfit = " << x_fitted << " iy = " << iy << " ifit = " << y_fitted << " d00 " << d00 << " d01 " << d01 << " d10 " << d10 << " d11 " << d11 << " dx0 " << dx0 << " dx1 " << dx1 << std::endl;
				}
#endif
				DIRECT_A2D_ELEM(Isum(), iy, ix) += val;
			}
		}
	}
}

#ifdef _CUDA_ENABLED
bool MotioncorrRunner::alignPatchDevice(cufftComplex *d_Fframes, int n_frames, const int pnx, const int pny, const RFLOAT scaled_B, std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts, std::ostream &logfile, bool is_global, void *arena, size_t arena_bytes) {
	if (arena)
		return cudaAlignPatchDeviceInArena(d_Fframes, n_frames, pnx, pny, scaled_B, xshifts, yshifts, max_iter, ccf_downsample, gpu_id, logfile, arena, arena_bytes, is_global);
	return cudaAlignPatchDevice(d_Fframes, n_frames, pnx, pny, scaled_B, xshifts, yshifts, max_iter, ccf_downsample, gpu_id, logfile, is_global);
}
#endif

bool MotioncorrRunner::alignPatch(std::vector<MultidimArray<fComplex> > &Fframes, const int pnx, const int pny, const RFLOAT scaled_B, std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts, std::ostream &logfile, bool is_global) {
#ifdef _CUDA_ENABLED
	if (use_gpu) {
		return cudaAlignPatch(Fframes, pnx, pny, scaled_B, xshifts, yshifts, max_iter, ccf_downsample, gpu_id, logfile, is_global);
	}
#endif
	std::vector<Image<float> > Iccs(n_threads);
	MultidimArray<fComplex> Fref;
	std::vector<MultidimArray<fComplex> > Fccs(n_threads);
	MultidimArray<float> weight;
	std::vector<RFLOAT> cur_xshifts, cur_yshifts;
	bool converged = false;

	// Parameters TODO: make an option
	int search_range = 50; // px
	const RFLOAT tolerance = 0.5; // px
	const RFLOAT EPS = 1e-15;

	// Shifts within an iteration
	const int n_frames = xshifts.size();
	cur_xshifts.resize(n_frames);
	cur_yshifts.resize(n_frames);

	if (pny % 2 == 1 || pnx % 2 == 1) {
		REPORT_ERROR("Patch size must be even");
	}

	// Calculate the size of down-sampled CCF
	float ccf_requested_scale = ccf_downsample;
	if (ccf_downsample <= 0) {
		ccf_requested_scale = sqrt(-log(1E-8) / (2 * scaled_B)); // exp(-2 B max_dist^2) = 1E-8
	}
	int ccf_nx = findGoodSize(int(pnx * ccf_requested_scale)), ccf_ny = findGoodSize(int(pny * ccf_requested_scale));
	if (ccf_nx > pnx) ccf_nx = pnx;
	if (ccf_ny > pny) ccf_ny = pny;
	if (ccf_nx % 2 == 1) ccf_nx++;
	if (ccf_ny % 2 == 1) ccf_ny++;
	const int ccf_nfx = ccf_nx / 2 + 1, ccf_nfy = ccf_ny;
	const int ccf_nfy_half = ccf_ny / 2;
	const RFLOAT ccf_scale_x = (RFLOAT)pnx / ccf_nx;
	const RFLOAT ccf_scale_y = (RFLOAT)pny / ccf_ny;
	search_range /= (ccf_scale_x > ccf_scale_y) ? ccf_scale_x : ccf_scale_y; // account for the increase of pixel size in CCF
	if (search_range * 2 + 1 > ccf_nx) search_range = ccf_nx / 2 - 1;
	if (search_range * 2 + 1 > ccf_ny) search_range = ccf_ny / 2 - 1;

	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
	const int nfy_half = nfy / 2;

	Fref.reshape(ccf_nfy, ccf_nfx);
	for (int i = 0; i < n_threads; i++) {
		Iccs[i]().reshape(ccf_ny, ccf_nx);
		Fccs[i].reshape(Fref);
	}

#ifdef DEBUG
	std::cout << "Patch Size X = " << pnx << " Y  = " << pny << std::endl;
	std::cout << "Fframes X = " << nfx << " Y = " << nfy << std::endl;
	std::cout << "Fccf X = " << ccf_nfx << " Y = " << ccf_nfy << std::endl;
	std::cout << "CCF crop request = " << ccf_requested_scale << ", actual X = " << 1 / ccf_scale_x << " Y = " << 1 / ccf_scale_y << std::endl;
	std::cout << "CCF search range = " << search_range << std::endl;
	std::cout << "Trajectory size: " << xshifts.size() << std::endl;
#endif

	// Initialize B factor weight
	weight.reshape(Fref);
	RCTIC(TIMING_PREP_WEIGHT);
	#pragma omp parallel for num_threads(n_threads)
	for (int y = 0; y < ccf_nfy; y++) {
		const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy) : y;
		RFLOAT ly2 = ly * (RFLOAT)ly / (nfy * (RFLOAT)nfy);

		for (int x = 0; x < ccf_nfx; x++) {
			RFLOAT dist2 = ly2 + x * (RFLOAT)x / (nfx * (RFLOAT)nfx);
			DIRECT_A2D_ELEM(weight, y, x) = exp(- 2 * dist2 * scaled_B); // 2 for Fref and Fframe
		}
	}
	RCTOC(TIMING_PREP_WEIGHT);

	for (int iter = 1; iter	<= max_iter; iter++) {
		RCTIC(TIMING_MAKE_REF);
		Fref.initZeros();

		#pragma omp parallel for num_threads(n_threads)
		for (int y = 0; y < ccf_nfy; y++) {
			const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy + nfy) : y;
			for (int x = 0; x < ccf_nfx; x++) {
				for (int iframe = 0; iframe < n_frames; iframe++) {
					DIRECT_A2D_ELEM(Fref, y, x) += DIRECT_A2D_ELEM(Fframes[iframe], ly, x);
				}
			}
		}
		RCTOC(TIMING_MAKE_REF);

		#pragma omp parallel for num_threads(n_threads)
		for (int iframe = 0; iframe < n_frames; iframe++) {
			const int tid = omp_get_thread_num();

			RCTIC(TIMING_CCF_CALC);
			for (int y = 0; y < ccf_nfy; y++) {
				const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy + nfy) : y;
				for (int x = 0; x < ccf_nfx; x++) {
					DIRECT_A2D_ELEM(Fccs[tid], y, x) = (DIRECT_A2D_ELEM(Fref, y, x) - DIRECT_A2D_ELEM(Fframes[iframe], ly, x)) *
					                                    DIRECT_A2D_ELEM(Fframes[iframe], ly, x).conj() * DIRECT_A2D_ELEM(weight, y, x);
				}
			}
			// Remove only the constant correlation offset before the float inverse.
			// This preserves peak position and curvature in exact arithmetic (#262).
			DIRECT_A2D_ELEM(Fccs[tid], 0, 0) = fComplex(0, 0);
			RCTOC(TIMING_CCF_CALC);

			RCTIC(TIMING_CCF_IFFT);
			NewFFT::inverseFourierTransform(Fccs[tid], Iccs[tid]());
			RCTOC(TIMING_CCF_IFFT);

			RCTIC(TIMING_CCF_FIND_MAX);
			RFLOAT maxval = -1E30;
			int posx = 0, posy = 0;
			for (int y = -search_range; y <= search_range; y++) {
				const int iy = (y < 0) ? ccf_ny + y : y;

				for (int x = -search_range; x <= search_range; x++) {
					const int ix = (x < 0) ? ccf_nx + x : x;
					RFLOAT val = DIRECT_A2D_ELEM(Iccs[tid](), iy, ix);
//					std::cout << "(x, y) = " << x << ", " << y << ", (ix, iy) = " << ix << " , " << iy << " val = " << val << std::endl;
					if (val > maxval) {
						posx = x; posy = y;
						maxval = val;
					}
				}
			}

			// Extend raster order to reflected near-ties. RELION uses the strict maximum.
			const float *map = &DIRECT_A2D_ELEM(Iccs[tid](), 0, 0);
			const int width = 2 * search_range + 1;
			const int winner = (posy + search_range) * width + posx + search_range;
			for (int i = 0; i < winner; ++i) {
				const int x = i % width - search_range, y = i / width - search_range;
				if (mc_ccf::reflectedPeak(map, ccf_nx, ccf_ny, x, y, posx, posy, maxval)) {
					posx = x;
					posy = y;
					maxval = mc_ccf::sample(map, ccf_nx, ccf_ny, x, y);
					break;
				}
			}

			int ipx_n = posx - 1, ipx = posx, ipx_p = posx + 1, ipy_n = posy - 1, ipy = posy, ipy_p = posy + 1;
			if (ipx_n < 0) ipx_n = ccf_nx + ipx_n;
			if (ipx < 0) ipx = ccf_nx + ipx;
			if (ipx_p < 0) ipx_p = ccf_nx + ipx_p;
			if (ipy_n < 0) ipy_n = ccf_ny + ipy_n;
			if (ipy < 0) ipy = ccf_ny + ipy;
			if (ipy_p < 0) ipy_p = ccf_ny + ipy_p;

			// Quadratic interpolation by Jasenko
			RFLOAT vp, vn;
			vp = DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_p);
			vn = DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_n);
 			if (std::abs(vp + vn - 2.0 * maxval) > EPS) {
				cur_xshifts[iframe] = posx - 0.5 * (vp - vn) / (vp + vn - 2.0 * maxval);
			} else {
				cur_xshifts[iframe] = posx;
			}

			vp = DIRECT_A2D_ELEM(Iccs[tid](), ipy_p, ipx);
			vn = DIRECT_A2D_ELEM(Iccs[tid](), ipy_n, ipx);
 			if (std::abs(vp + vn - 2.0 * maxval) > EPS) {
				cur_yshifts[iframe] = posy - 0.5 * (vp - vn) / (vp + vn - 2.0 * maxval);
			} else {
				cur_yshifts[iframe] = posy;
			}
			cur_xshifts[iframe] *= ccf_scale_x;
			cur_yshifts[iframe] *= ccf_scale_y;
#ifdef DEBUG_OWN
			std::cout << "tid " << tid << " Frame " << 1 + iframe << ": raw shift x = " << posx << " y = " << posy << " cc = " << maxval << " interpolated x = " << cur_xshifts[iframe] << " y = " << cur_yshifts[iframe] << std::endl;
#endif
			RCTOC(TIMING_CCF_FIND_MAX);
		}

		// Set origin
		RFLOAT x_sumsq = 0, y_sumsq = 0;
		for (int iframe = n_frames - 1; iframe >= 0; iframe--) { // do frame 0 last!
			cur_xshifts[iframe] -= cur_xshifts[0];
			cur_yshifts[iframe] -= cur_yshifts[0];
			x_sumsq += cur_xshifts[iframe] * cur_xshifts[iframe];
			y_sumsq += cur_yshifts[iframe] * cur_yshifts[iframe];
		}
		cur_xshifts[0] = 0; cur_yshifts[0] = 0;

		for (int iframe = 0; iframe < n_frames; iframe++) {
			xshifts[iframe] += cur_xshifts[iframe];
			yshifts[iframe] += cur_yshifts[iframe];
//			std::cout << "Shift for Frame " << iframe << ": delta_x = " << cur_xshifts[iframe] << " delta_y = " << cur_yshifts[iframe] << std::endl;
		}

		// Apply shifts
		// Since the image is not necessarily square, we cannot use the method in fftw.cpp
		RCTIC(TIMING_FOURIER_SHIFT);
		#pragma omp parallel for num_threads(n_threads)
		for (int iframe = 1; iframe < n_frames; iframe++) {
			shiftNonSquareImageInFourierTransform(Fframes[iframe], -cur_xshifts[iframe] / pnx, -cur_yshifts[iframe] / pny);
		}
		RCTOC(TIMING_FOURIER_SHIFT);

		// Test convergence
		RFLOAT rmsd = std::sqrt((x_sumsq + y_sumsq) / n_frames);
		logfile << " Iteration " << iter << ": RMSD = " << rmsd << " px" << std::endl;

		if (rmsd < tolerance) {
			converged = true;
			break;
		}
	}

#ifdef DEBUG_OWN
	for (int iframe = 0; iframe < n_frames; iframe++) {
		std::cout << iframe << " " << xshifts[iframe] << " " << yshifts[iframe] << std::endl;
	}
#endif

	return converged;
}

int MotioncorrRunner::findGoodSize(int request) {
	// numbers that do not contain large prime numbers
	const int good_numbers[] = {192, 216, 256, 288, 324,
	                            384, 432, 486, 512, 576, 648,
	                            768, 800, 864, 972, 1024,
	                            1296, 1536, 1728, 1944,
	                            2048, 2304, 2592, 3072, 3200,
	                            3456, 3888, 4096, 4608, 5000, 5184,
	                            6144, 6250, 6400, 6912, 7776, 8192,
	                            9216, 10240, 12288, 12500, -1};
	//return request; // DEBUG

	for (int i = 0; good_numbers[i] != -1; i++) {
		if (good_numbers[i] < request) continue;
		else return good_numbers[i];
	}
	return request; // return as it is
}

const char *MotioncorrRunner::doseWeightingPath() {
	return MOTIONCORR_CPU_DOSE_SYMMETRY ? "symmetric" : "original";
}

#if MOTIONCORR_CPU_DOSE_SYMMETRY
// On FMA targets the compiler may contract the complex multiply/divide, and
// vectorised and scalar copies of a loop contract differently. An empty asm
// statement stops GCC and Clang from vectorising the pixel loops, which keeps
// the per-pixel code, and its exact bits (+-0, NaN signs), of the original
// loop. Without FMA no contraction is possible and the loops are unchanged.
#if defined(__FMA__) || defined(__ARM_FEATURE_FMA) || defined(__FP_FAST_FMAF)
#define DOSE_PIXEL_SCALAR() asm volatile("")
#else
#define DOSE_PIXEL_SCALAR() ((void)0)
#endif

// dose is equivalent dose at 300 kV at the END of the frame.
// This implements the model by Timothy Grant & Nikolaus Grigorieff on eLife, 2015
// doi: 10.7554/eLife.06980
void MotioncorrRunner::doseWeighting(std::vector<MultidimArray<fComplex> > &Fframes, std::vector<RFLOAT> doses, RFLOAT apix) {
	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
	const int nfy_half = nfy / 2;
	const RFLOAT nfy2 = (RFLOAT)nfy * nfy;
	const RFLOAT nfx2 = (RFLOAT)(nfx - 1) * (nfx - 1) * 4; // assuming nx is even
	const int n_frames= Fframes.size();
	const RFLOAT A = 0.245, B = -1.665, C = 2.81;
	// The dose model depends on ky squared. Rows y and nfy-y therefore
	// have bit-identical weights, but independent complex pixels. Calculate
	// each weight once; retain both original complex operations and their
	// float stores. DC and the even-height Nyquist row are processed once.
	const int independent_rows = nfy == 0 ? 0 : nfy_half + 1;

	const int tile_width = 64;
	#pragma omp parallel num_threads(n_threads)
	{
		// Frame-major weights keep both exp evaluation and application bounded.
		// Only scalars are shared between row partners; their pixels stay distinct.
		std::vector<RFLOAT> weights(static_cast<size_t>(n_frames) * tile_width);
		std::vector<RFLOAT> norms(tile_width);
		#pragma omp for
		for (int y = 0; y < independent_rows; y++) {
			const int ly = y;
			const int mirror_y = y == 0 ? 0 : nfy - y;
			const RFLOAT ly2 = (RFLOAT)ly * ly / nfy2;
			for (int begin = 0; begin < nfx; begin += tile_width) {
				const int width = std::min(tile_width, nfx - begin);
				for (int local = 0; local < width; local++) {
					const int x = begin + local;
					const RFLOAT dinv2 = ly2 + (RFLOAT)x * x / nfx2;
					const RFLOAT dinv = std::sqrt(dinv2) / apix;
					const RFLOAT Ne = (A * std::pow(dinv, B) + C) * 2;
					RFLOAT sum_weight_sq = 0;
					for (int iframe = 0; iframe < n_frames; iframe++) {
						const RFLOAT weight = std::exp(- doses[iframe] / Ne);
						if (std::isnan(weight)) {
							std::cerr << "dose = " << doses[iframe] << " Ne = " << Ne << " frm = " << iframe << " lx = " << x << " ly = " << ly << " reso = " << 1 / dinv << " weight = " << weight << (mirror_y != y ? " (also applies to mirrored row ly = -ly)" : "") << std::endl;
						}
						sum_weight_sq += weight * weight;
						weights[static_cast<size_t>(iframe) * tile_width + local] = weight;
					}
					norms[local] = std::sqrt(sum_weight_sq);
					if (std::isnan(norms[local])) {
						std::cerr << " Ne = " << Ne << " lx = " << x << " ly = " << ly << " reso = " << 1 / dinv << " sum_weight_sq NaN" << (mirror_y != y ? " (also applies to mirrored row ly = -ly)" : "") << std::endl;
						REPORT_ERROR("Shouldn't happen.");
					}
				}
				const int row_count = mirror_y == y ? 1 : 2;
				for (int row = 0; row < row_count; row++) {
					const int output_y = row == 0 ? y : mirror_y;
					for (int iframe = 0; iframe < n_frames; iframe++) {
						const size_t offset = static_cast<size_t>(iframe) * tile_width;
						// Keep separate multiply/divide passes and float stores.
						for (int local = 0; local < width; local++) {
							DIRECT_A2D_ELEM(Fframes[iframe], output_y, begin + local) *= weights[offset + local];
							DOSE_PIXEL_SCALAR();
						}
						for (int local = 0; local < width; local++) {
							DIRECT_A2D_ELEM(Fframes[iframe], output_y, begin + local) /= norms[local];
							DOSE_PIXEL_SCALAR();
						}
					}
				}
			}
		}
	}
}
#else
// dose is equivalent dose at 300 kV at the END of the frame.
// This implements the model by Timothy Grant & Nikolaus Grigorieff on eLife, 2015
// doi: 10.7554/eLife.06980
void MotioncorrRunner::doseWeighting(std::vector<MultidimArray<fComplex> > &Fframes, std::vector<RFLOAT> doses, RFLOAT apix) {
	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
	const int nfy_half = nfy / 2;
	const RFLOAT nfy2 = (RFLOAT)nfy * nfy;
	const RFLOAT nfx2 = (RFLOAT)(nfx - 1) * (nfx - 1) * 4; // assuming nx is even
	const int n_frames= Fframes.size();
	const RFLOAT A = 0.245, B = -1.665, C = 2.81;

	#pragma omp parallel for num_threads(n_threads)
	for (int y = 0; y < nfy; y++) {
		int ly = y;
		if (y > nfy_half) ly = y - nfy;

		const RFLOAT ly2 = (RFLOAT)ly * ly / nfy2;
		for (int x = 0; x < nfx; x++) {
			const RFLOAT dinv2 = ly2 + (RFLOAT)x * x / nfx2;
			const RFLOAT dinv = std::sqrt(dinv2) / apix; // d = N * apix / dist, thus dinv = dist / N / angpix
			const RFLOAT Ne = (A * std::pow(dinv, B) + C) * 2; // Eq. 3. 2 comes from Eq. 5
			RFLOAT sum_weight_sq = 0;

			for (int iframe = 0; iframe < n_frames; iframe++) {
				const RFLOAT weight = std::exp(- doses[iframe] / Ne); // Eq. 5. 0.5 is factored out to Ne.
				if (std::isnan(weight)) {
					std::cerr << "dose = " <<  doses[iframe] << " Ne = " << Ne << " frm = " << iframe << " lx = " << x << " ly = " << ly << " reso = " << 1 / dinv << " weight = " << weight << std::endl;
				}
				sum_weight_sq += weight * weight;
				DIRECT_A2D_ELEM(Fframes[iframe], y, x) *= weight;
			}

			sum_weight_sq = std::sqrt(sum_weight_sq);
			if (std::isnan(sum_weight_sq)) {
				std::cerr << " Ne = " << Ne << " lx = " << x << " ly = " << ly << " reso = " << 1 / dinv << " sum_weight_sq NaN" << std::endl;
				REPORT_ERROR("Shouldn't happen.");
			}
			for (int iframe = 0; iframe < n_frames; iframe++) {
				DIRECT_A2D_ELEM(Fframes[iframe], y, x) /= sum_weight_sq; // Eq. 9
			}
		}
	}
}
#endif

// shiftx, shifty is relative to the (real space) image size
void MotioncorrRunner::shiftNonSquareImageInFourierTransform(MultidimArray<fComplex> &frame, RFLOAT shiftx, RFLOAT shifty) {
	const int nfx = XSIZE(frame), nfy = YSIZE(frame);
	const int nfy_half = nfy / 2;
	const RFLOAT twoPI = 2 * PI;

// Reduce calls to SINCOS from nfx * nfy to nfx + nfy
#define USE_TABLE
#ifdef USE_TABLE
	std::vector<RFLOAT> sinx(nfx), cosx(nfx), siny(nfy), cosy(nfy);
	for (int y = 0; y < nfy; y++) {
		int ly = y;
		if (y > nfy_half) ly = y - nfy;

		const RFLOAT phase_y = twoPI * ly * shifty;
		#ifdef RELION_SINGLE_PRECISION
		SINCOSF(phase_y, &siny[y], &cosy[y]);
		#else
		SINCOS(phase_y, &siny[y], &cosy[y]);
		#endif
	}
	for (int x = 0; x < nfx; x++) {
		const RFLOAT phase_x = twoPI * x * shiftx;
		#ifdef RELION_SINGLE_PRECISION
		SINCOSF(phase_x, &sinx[x], &cosx[x]);
		#else
		SINCOS(phase_x, &sinx[x], &cosx[x]);
		#endif
	}
#endif

	for (int y = 0; y < nfy; y++) {
#ifndef USE_TABLE
		int ly = y;
		if (y > nfy_half) ly = y - nfy;
#endif
		for (int x = 0; x < nfx; x++) {
			RFLOAT a, b, c, d, ac, bd, ab_cd;
#ifdef USE_TABLE
			b = sinx[x] * cosy[y] + cosx[x] * siny[y];
			a = cosx[x] * cosy[y] - sinx[x] * siny[y];
#else
			RFLOAT phase_shift = twoPI * (x * shiftx + ly * shifty);
			#ifdef RELION_SINGLE_PRECISION
			SINCOSF(phase_shift, &b, &a);
			#else
			SINCOS(phase_shift, &b, &a);
			#endif
#endif
			c = DIRECT_A2D_ELEM(frame, y, x).real;
			d = DIRECT_A2D_ELEM(frame, y, x).imag;
			ac = a * c;
			bd = b * d;
			ab_cd = (a + b) * (c + d); // (ab_cd-ac-bd = ad+bc : but needs 4 multiplications)
			DIRECT_A2D_ELEM(frame, y, x) = fComplex(ac - bd, ab_cd - ac - bd);
		}
	}
}

// Iwork is overwritten
void MotioncorrRunner::binNonSquareImage(Image<float> &Iwork, RFLOAT bin_factor) {
	const int nx = XSIZE(Iwork()), ny = YSIZE(Iwork());
	int new_nx = nx / bin_factor, new_ny = ny / bin_factor;
	if (new_nx % 2 != 0 || new_ny % 2 != 0) {
		// Do not adjust the size because it might lead to non-square pixels
		REPORT_ERROR("The dimensions of the image after binning must be even");
	}
#ifdef DEBUG_OWN
	std::cout << "Binning from X = " << nx << " Y = " << ny << " to X = " << new_nx << " Y = " << new_ny << std::endl;
#endif
	MultidimArray<fComplex> Fref(ny, nx / 2 + 1), Fbinned(new_ny, new_nx / 2 + 1);
	NewFFT::FourierTransform(Iwork(), Fref);

	cropInFourierSpace(Fref, Fbinned);

	Iwork().reshape(new_ny, new_nx);
	NewFFT::inverseFourierTransform(Fbinned, Iwork());
}

bool MotioncorrRunner::detectSerialEMDefectText(FileName fn_defect)
{
	std::ifstream f_defect(fn_defect);
	if (!f_defect.is_open())
		REPORT_ERROR("Failed to open a defect file: " + fn_defect);

	std::string line;
	bool ret = false;

	while (std::getline(f_defect, line))
	{
		if (line.find("CameraSize") != std::string::npos ||
		    line.find("RotationAndFlip") != std::string::npos ||
		    line.find("K2Type") != std::string::npos ||
		    line.find("Bad") != std::string::npos)
		{
			ret = true;
			break;
		}
	}

	f_defect.close();
	return ret;
}

static void fillTextDefectMask(MultidimArray<bool> &bBad,
                              const FileName &fn_defect, std::istream &f_defect)
{
	const int ny = YSIZE(bBad), nx = XSIZE(bBad);
	// Extraction-checked parse (issue #98). The supported contract is the
	// UCSF MotionCor2 one: whitespace-separated integer quadruples only.
	// Comments, headers and a UTF-8 BOM are NOT part of that format and are
	// rejected with a specific diagnostic rather than silently mis-parsed.
	// Blank lines and surrounding whitespace are ignored; an empty file is
	// valid and masks nothing; non-positive w/h is a no-op rectangle.
	if (f_defect.peek() == 0xEF) {
		REPORT_ERROR("Defect file " + fn_defect + " begins with a UTF-8 byte order "
		             "mark. The MotionCor2 txt defect format is plain ASCII "
		             "'x y w h' records; re-save the file without a BOM.");
	}

	long long record_num = 0, line = 1;

	// Consume whitespace by hand, counting newlines, so a diagnostic can name
	// the line the offending field is actually on. Doing this before every
	// field -- not just before each record -- keeps the count exact even when
	// a record's fields straddle a line break, which this format permits.
	auto skip_ws = [&]() {
		int c;
		while ((c = f_defect.peek()) != EOF && isspace(c)) {
			if (c == '\n') line++;
			f_defect.get();
		}
	};
	// Built only on an error path; the happy path never pays for it.
	// A malformed field names its own line; a record truncated by end of
	// file names where the record started, because the whitespace skip has
	// by then already stepped past the last content line.
	auto where = [&](long long at_line) {
		return " (record " + std::to_string(record_num + 1) +
		       ", line " + std::to_string(at_line) + ") of " + fn_defect;
	};
	// A path can open and still fail to be read -- a directory whose name ends
	// .txt is the reachable case. peek() returns EOF for that too, so end of
	// input is only "clean" when the stream really did reach end of file
	// without an error. Treating a read failure as an empty file would mask
	// nothing and let the movie publish as if correction had succeeded.
	// Platforms differ in how much they expose: libstdc++ sets badbit for a
	// directory, libc++ reports an ordinary EOF and the distinction is simply
	// not observable there.
	auto fail_if_unreadable = [&]() {
		if (f_defect.bad() || !f_defect.eof()) {
			REPORT_ERROR("Failed to read the defect file " + fn_defect +
			             ": the path opened but could not be read. If it is a "
			             "directory, pass the defect file itself.");
		}
	};

	while (true) {
		skip_ws();
		if (f_defect.peek() == EOF) { fail_if_unreadable(); break; }
		const long long record_line = line;

		// Read each field as a token and convert it explicitly. Streaming
		// straight into integers cannot attribute a failure: an out-of-range
		// value sets failbit *after* consuming its digits, so a recovery read
		// would name the following field.
		static const char *const FIELD[4] = { "x", "y", "w", "h" };
		long long field[4] = { 0, 0, 0, 0 };
		for (int i = 0; i < 4; i++) {
			if (i > 0) skip_ws();
			std::string token;
			if (f_defect.peek() == EOF || !(f_defect >> token)) {
				// A read error mid-record must not be reported as truncation.
				fail_if_unreadable();
				REPORT_ERROR("Truncated defect record" + where(record_line) +
				             ": expected four integers 'x y w h', but the file ended "
				             "after " + std::to_string(i) + " of 4 fields.");
			}

			// Classify syntax before range, so a token that is both malformed
			// and huge is reported as malformed rather than out-of-range.
			size_t d = (token[0] == '+' || token[0] == '-') ? 1 : 0;
			bool integral = (d < token.size());
			for (size_t j = d; j < token.size(); j++) {
				if (!isdigit((unsigned char)token[j])) { integral = false; break; }
			}
			if (!integral) {
				REPORT_ERROR("Malformed defect record" + where(line) + ": field '" +
				             std::string(FIELD[i]) + "' is \"" + token +
				             "\", which is not an integer. The MotionCor2 txt defect "
				             "format does not support comments, headers or "
				             "non-integer fields.");
			}
			try {
				field[i] = std::stoll(token);
			} catch (const std::out_of_range &) {
				REPORT_ERROR("Out-of-range defect field" + where(line) + ": '" +
				             std::string(FIELD[i]) + "' is \"" + token +
				             "\", which does not fit in a 64-bit integer.");
			}
		}
		const long long x = field[0], y = field[1], w = field[2], h = field[3];
		++record_num;

		if (w <= 0 || h <= 0) continue;

		auto safe_add = [](long long a, long long b) -> long long {
			if (b <= 0) return a;
			if (a > LLONG_MAX - b) return LLONG_MAX;
			return a + b;
		};
		long long x0 = std::max(0LL, x);
		long long x1 = std::min((long long)nx, safe_add(x, w));
		long long y0 = std::max(0LL, y);
		long long y1 = std::min((long long)ny, safe_add(y, h));
		if (x0 >= x1 || y0 >= y1) continue;

		for (long long iy = y0; iy < y1; ++iy)
		{
			for (long long ix = x0; ix < x1; ++ix)
				DIRECT_A2D_ELEM(bBad, (int)iy, (int)ix) = true;
		}
	}

}

void MotioncorrRunner::fillDefectMask(MultidimArray<bool> &bBad, FileName fn_defect, int n_threads)
{
	const int ny = YSIZE(bBad), nx = XSIZE(bBad);

	FileName ext = fn_defect.getExtension();
	if (ext == "txt")
	{
		// UCSF MotionCor2 style defect file (x y w h)
		std::ifstream f_defect(fn_defect);
		if (!f_defect.is_open())
			REPORT_ERROR("Failed to open a defect file: " + fn_defect);

		fillTextDefectMask(bBad, fn_defect, f_defect);

		f_defect.close();
	}
	else
	{
		// Defect map
		Image<float> Idefect;
		if (Idefect.read(fn_defect) < 0)
			REPORT_ERROR("Failed to read the defect map " + fn_defect +
			             ": the file is truncated or unreadable.");
		if (ny != YSIZE(Idefect()) || nx != XSIZE(Idefect()))
			REPORT_ERROR("The size of the defect map is not the same as that of the movie.");

		#pragma omp parallel for num_threads(n_threads)
		FOR_ALL_DIRECT_ELEMENTS_IN_MULTIDIMARRAY(bBad)
		{
			if (DIRECT_MULTIDIM_ELEM(Idefect(), n) != 0)
				DIRECT_MULTIDIM_ELEM(bBad, n) = true;
		}
	}
}

// ============================================================================
// MotionCorr v2 CPU implementations (isolated from v1 above)
// ============================================================================

bool MotioncorrRunner::alignGlobalConsecutiveV2(
	std::vector<MultidimArray<fComplex> > &Fframes,
	const int pnx, const int pny, const RFLOAT scaled_B,
	std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts,
	std::ostream &logfile)
{
	const int n_frames = (int)xshifts.size();
	if (n_frames < 2) return true;
	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);

	int ccf_nx = MotionEngineV2::findGoodSize(std::min(pnx, 512));
	int ccf_ny = MotionEngineV2::findGoodSize(std::min(pny, 512));
	if (ccf_nx > pnx) ccf_nx = pnx;
	if (ccf_ny > pny) ccf_ny = pny;
	if (ccf_nx % 2 == 1) ccf_nx--;
	if (ccf_ny % 2 == 1) ccf_ny--;
	const int ccf_nfx = ccf_nx / 2 + 1, ccf_nfy = ccf_ny, ccf_nfy_half = ccf_ny / 2;
	const double ccf_scale_x = (double)pnx / (double)ccf_nx;
	const double ccf_scale_y = (double)pny / (double)ccf_ny;
	const int search_range = std::max(0, std::min(ccf_nx / 2 - 1, ccf_ny / 2 - 1));
	const double coarse_B = std::min((double)scaled_B, 250.0);

	MultidimArray<float> weight(ccf_nfy, ccf_nfx);
	for (int y = 0; y < ccf_nfy; ++y) {
		const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy) : y;
		const double ky = (double)ly / (double)pny;
		for (int x = 0; x < ccf_nfx; ++x) {
			const double kx = (double)x / (double)pnx;
			DIRECT_A2D_ELEM(weight, y, x) = (float)std::exp(-2.0 * coarse_B * (kx * kx + ky * ky));
		}
	}

	const int n_pairs = n_frames - 1;
	std::vector<double> dx(n_pairs, 0.0), dy(n_pairs, 0.0);
	std::vector<MultidimArray<fComplex> > Fccs(n_threads);
	std::vector<Image<float> > Iccs(n_threads);
	for (int t = 0; t < n_threads; ++t) {
		Fccs[t].reshape(ccf_nfy, ccf_nfx);
		Iccs[t]().reshape(ccf_ny, ccf_nx);
	}

	#pragma omp parallel for num_threads(n_threads)
	for (int p = 0; p < n_pairs; ++p) {
		const int tid = omp_get_thread_num();
		for (int y = 0; y < ccf_nfy; ++y) {
			const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy + nfy) : y;
			for (int x = 0; x < ccf_nfx; ++x) {
				DIRECT_A2D_ELEM(Fccs[tid], y, x) =
					DIRECT_A2D_ELEM(Fframes[p], ly, x) *
					DIRECT_A2D_ELEM(Fframes[p + 1], ly, x).conj() *
					DIRECT_A2D_ELEM(weight, y, x);
			}
		}
		DIRECT_A2D_ELEM(Fccs[tid], 0, 0) = fComplex(0, 0);
		NewFFT::inverseFourierTransform(Fccs[tid], Iccs[tid]());

		double maxval = -1e30;
		int posx = 0, posy = 0;
		for (int y = -search_range; y <= search_range; ++y) {
			const int iy = (y < 0) ? (ccf_ny + y) : y;
			for (int x = -search_range; x <= search_range; ++x) {
				const int ix = (x < 0) ? (ccf_nx + x) : x;
				const double val = DIRECT_A2D_ELEM(Iccs[tid](), iy, ix);
				if (val > maxval) {
					posx = x; posy = y; maxval = val;
				}
			}
		}
		const float *map = &DIRECT_A2D_ELEM(Iccs[tid](), 0, 0);
		const int width = 2 * search_range + 1;
		const int winner = (posy + search_range) * width + posx + search_range;
		for (int i = 0; i < winner; ++i) {
			const int x = i % width - search_range, y = i / width - search_range;
			if (mc_ccf::reflectedPeak(map, ccf_nx, ccf_ny, x, y, posx, posy, (float)maxval)) {
				posx = x; posy = y;
				maxval = mc_ccf::sample(map, ccf_nx, ccf_ny, x, y);
				break;
			}
		}
		const int ipx_n = (posx - 1 < 0) ? (ccf_nx + posx - 1) : (posx - 1);
		const int ipx   = (posx < 0)     ? (ccf_nx + posx)     : posx;
		const int ipx_p = (posx + 1 < 0) ? (ccf_nx + posx + 1) : (posx + 1);
		const int ipy_n = (posy - 1 < 0) ? (ccf_ny + posy - 1) : (posy - 1);
		const int ipy   = (posy < 0)     ? (ccf_ny + posy)     : posy;
		const int ipy_p = (posy + 1 < 0) ? (ccf_ny + posy + 1) : (posy + 1);
		const double sub_x = MotionEngineV2::guardedSubpixelOffset(
			DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_n), maxval, DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_p));
		const double sub_y = MotionEngineV2::guardedSubpixelOffset(
			DIRECT_A2D_ELEM(Iccs[tid](), ipy_n, ipx), maxval, DIRECT_A2D_ELEM(Iccs[tid](), ipy_p, ipx));
		dx[p] = (posx + sub_x) * ccf_scale_x;
		dy[p] = (posy + sub_y) * ccf_scale_y;
	}

	std::vector<double> cum_x(n_frames, 0.0), cum_y(n_frames, 0.0);
	for (int i = 1; i < n_frames; ++i) {
		cum_x[i] = cum_x[i - 1] + dx[i - 1];
		cum_y[i] = cum_y[i - 1] + dy[i - 1];
		xshifts[i] += cum_x[i];
		yshifts[i] += cum_y[i];
	}
	#pragma omp parallel for num_threads(n_threads)
	for (int i = 1; i < n_frames; ++i) {
		shiftNonSquareImageInFourierTransform(Fframes[i], -cum_x[i] / pnx, -cum_y[i] / pny);
	}
	logfile << " [v2] Coarse consecutive-frame capture (" << ccf_nx << "x" << ccf_ny
	        << ", total shift = (" << cum_x[n_frames - 1] << ", " << cum_y[n_frames - 1] << ") px)" << std::endl;
	return true;
}

bool MotioncorrRunner::alignPatchV2(
	std::vector<MultidimArray<fComplex> > &Fframes,
	const int pnx, const int pny, const RFLOAT scaled_B,
	std::vector<RFLOAT> &xshifts, std::vector<RFLOAT> &yshifts,
	std::vector<double> *confidences,
	std::ostream &logfile, bool is_global)
{
	if (pny % 2 == 1 || pnx % 2 == 1) REPORT_ERROR("Patch size must be even");
	const int n_frames = (int)xshifts.size();
	if (n_frames == 0) return true;
#ifdef _CUDA_ENABLED
	if (use_gpu) {
		CudaFailureState v2_failure;
		return cudaAlignPatchV2(Fframes, pnx, pny, scaled_B, xshifts, yshifts, confidences,
		                        max_iter, ccf_downsample, gpu_id, logfile, is_global, &v2_failure);
	}
#endif
	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);

	const MotionEngineV2::CcfGeometry geo =
		MotionEngineV2::isotropicCcfGeometry(pnx, pny, (double)scaled_B, (double)ccf_downsample);
	const int ccf_nx = geo.ccf_nx, ccf_ny = geo.ccf_ny, search_range = geo.search_range;
	const int ccf_nfx = ccf_nx / 2 + 1, ccf_nfy = ccf_ny, ccf_nfy_half = ccf_ny / 2;
	const RFLOAT tolerance = 0.5;

	MultidimArray<fComplex> Fref(ccf_nfy, ccf_nfx);
	MultidimArray<float> weight(ccf_nfy, ccf_nfx);
	std::vector<MultidimArray<fComplex> > Fccs(n_threads);
	std::vector<Image<float> > Iccs(n_threads);
	for (int i = 0; i < n_threads; ++i) {
		Iccs[i]().reshape(ccf_ny, ccf_nx);
		Fccs[i].reshape(ccf_nfy, ccf_nfx);
	}

	#pragma omp parallel for num_threads(n_threads)
	for (int y = 0; y < ccf_nfy; ++y) {
		const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy) : y;
		const double ky = (double)ly / (double)pny;
		for (int x = 0; x < ccf_nfx; ++x) {
			const double kx = (double)x / (double)pnx;
			DIRECT_A2D_ELEM(weight, y, x) = (float)std::exp(-2.0 * (double)scaled_B * (kx * kx + ky * ky));
		}
	}

	auto run_iters = [&](int iters, bool &hit_boundary, std::vector<double> &out_snr) -> bool {
		bool conv = false;
		hit_boundary = false;
		out_snr.assign(n_frames, 0.0);
		std::vector<RFLOAT> cur_x(n_frames, 0), cur_y(n_frames, 0);
		const int margin = (search_range > 4) ? 2 : 0;

		for (int iter = 1; iter <= iters; ++iter) {
			Fref.initZeros();
			#pragma omp parallel for num_threads(n_threads)
			for (int y = 0; y < ccf_nfy; ++y) {
				const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy + nfy) : y;
				for (int x = 0; x < ccf_nfx; ++x) {
					for (int iframe = 0; iframe < n_frames; ++iframe) {
						DIRECT_A2D_ELEM(Fref, y, x) += DIRECT_A2D_ELEM(Fframes[iframe], ly, x);
					}
				}
			}

			int iter_hit = 0;
			#pragma omp parallel for num_threads(n_threads) reduction(|:iter_hit)
			for (int iframe = 0; iframe < n_frames; ++iframe) {
				const int tid = omp_get_thread_num();
				for (int y = 0; y < ccf_nfy; ++y) {
					const int ly = (y > ccf_nfy_half) ? (y - ccf_nfy + nfy) : y;
					for (int x = 0; x < ccf_nfx; ++x) {
						DIRECT_A2D_ELEM(Fccs[tid], y, x) =
							(DIRECT_A2D_ELEM(Fref, y, x) - DIRECT_A2D_ELEM(Fframes[iframe], ly, x)) *
							DIRECT_A2D_ELEM(Fframes[iframe], ly, x).conj() *
							DIRECT_A2D_ELEM(weight, y, x);
					}
				}
				DIRECT_A2D_ELEM(Fccs[tid], 0, 0) = fComplex(0, 0);
				NewFFT::inverseFourierTransform(Fccs[tid], Iccs[tid]());

				double maxval = -1e30;
				int posx = 0, posy = 0;
				for (int y = -search_range; y <= search_range; ++y) {
					const int iy = (y < 0) ? (ccf_ny + y) : y;
					for (int x = -search_range; x <= search_range; ++x) {
						const int ix = (x < 0) ? (ccf_nx + x) : x;
						const double val = DIRECT_A2D_ELEM(Iccs[tid](), iy, ix);
						if (val > maxval) {
							posx = x; posy = y; maxval = val;
						}
					}
				}
				const float *map = &DIRECT_A2D_ELEM(Iccs[tid](), 0, 0);
				const int width = 2 * search_range + 1;
				const int winner = (posy + search_range) * width + posx + search_range;
				for (int i = 0; i < winner; ++i) {
					const int x = i % width - search_range, y = i / width - search_range;
					if (mc_ccf::reflectedPeak(map, ccf_nx, ccf_ny, x, y, posx, posy, (float)maxval)) {
						posx = x; posy = y;
						maxval = mc_ccf::sample(map, ccf_nx, ccf_ny, x, y);
						break;
					}
				}

				if (std::abs(posx) >= search_range - margin || std::abs(posy) >= search_range - margin) {
					iter_hit |= 1;
				}
				out_snr[iframe] = MotionEngineV2::computePeakSnr(map, ccf_nx, ccf_ny, search_range, posx, posy, maxval);

				const int ipx_n = (posx - 1 < 0) ? (ccf_nx + posx - 1) : (posx - 1);
				const int ipx   = (posx < 0)     ? (ccf_nx + posx)     : posx;
				const int ipx_p = (posx + 1 < 0) ? (ccf_nx + posx + 1) : (posx + 1);
				const int ipy_n = (posy - 1 < 0) ? (ccf_ny + posy - 1) : (posy - 1);
				const int ipy   = (posy < 0)     ? (ccf_ny + posy)     : posy;
				const int ipy_p = (posy + 1 < 0) ? (ccf_ny + posy + 1) : (posy + 1);

				const double sub_x = MotionEngineV2::guardedSubpixelOffset(
					DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_n), maxval, DIRECT_A2D_ELEM(Iccs[tid](), ipy, ipx_p));
				const double sub_y = MotionEngineV2::guardedSubpixelOffset(
					DIRECT_A2D_ELEM(Iccs[tid](), ipy_n, ipx), maxval, DIRECT_A2D_ELEM(Iccs[tid](), ipy_p, ipx));
				cur_x[iframe] = (RFLOAT)((posx + sub_x) * geo.ccf_scale_x);
				cur_y[iframe] = (RFLOAT)((posy + sub_y) * geo.ccf_scale_y);
			}
			if (iter_hit) hit_boundary = true;

			RFLOAT x_sumsq = 0, y_sumsq = 0;
			for (int iframe = n_frames - 1; iframe >= 0; --iframe) {
				cur_x[iframe] -= cur_x[0];
				cur_y[iframe] -= cur_y[0];
				x_sumsq += cur_x[iframe] * cur_x[iframe];
				y_sumsq += cur_y[iframe] * cur_y[iframe];
			}
			cur_x[0] = 0; cur_y[0] = 0;
			for (int iframe = 0; iframe < n_frames; ++iframe) {
				xshifts[iframe] += cur_x[iframe];
				yshifts[iframe] += cur_y[iframe];
			}
			#pragma omp parallel for num_threads(n_threads)
			for (int iframe = 1; iframe < n_frames; ++iframe) {
				shiftNonSquareImageInFourierTransform(Fframes[iframe], -cur_x[iframe] / pnx, -cur_y[iframe] / pny);
			}
			const RFLOAT rmsd = std::sqrt((x_sumsq + y_sumsq) / n_frames);
			logfile << " Iteration " << iter << ": RMSD = " << rmsd << " px" << std::endl;
			if (rmsd < tolerance) {
				conv = true;
				break;
			}
		}
		return conv;
	};

	bool hit_boundary = false;
	std::vector<double> snr;
	bool converged = run_iters(max_iter, hit_boundary, snr);

	if (is_global && (!converged || hit_boundary) && n_frames >= 2) {
		logfile << " [v2] Global alignment " << (hit_boundary ? "saturated search_range" : "did not converge")
		        << "; running coarse consecutive-frame capture + refinement." << std::endl;
		alignGlobalConsecutiveV2(Fframes, pnx, pny, scaled_B, xshifts, yshifts, logfile);
		bool hit2 = false;
		converged = run_iters(std::max(max_iter, 8), hit2, snr);
	}

	if (confidences) {
		confidences->resize(n_frames);
		for (int i = 0; i < n_frames; ++i) {
			(*confidences)[i] = MotionEngineV2::peakSnrToConfidence(snr[i]);
		}
	}
	return converged;
}

void MotioncorrRunner::doseWeightingBlurAware(
	std::vector<MultidimArray<fComplex> > &Fframes,
	std::vector<RFLOAT> doses, RFLOAT apix,
	const std::vector<double> &vel_x,
	const std::vector<double> &vel_y,
	bool blur_signed_mode)
{
	const int nfx = XSIZE(Fframes[0]), nfy = YSIZE(Fframes[0]);
	const int nfy_half = nfy / 2;
	const double nx_d = (double)(nfx - 1) * 2.0; // assuming nx is even
	const double ny_d = (double)nfy;
	const int n_frames = (int)Fframes.size();
	const double A = 0.245, B = -1.665, C = 2.81;

	#pragma omp parallel for num_threads(n_threads)
	for (int y = 0; y < nfy; ++y) {
		const int ly = (y > nfy_half) ? (y - nfy) : y;
		const double ky = (double)ly / ny_d;
		for (int x = 0; x < nfx; ++x) {
			if (x == 0 && ly == 0) {
				const double inv_n = 1.0 / std::sqrt((double)n_frames);
				for (int iframe = 0; iframe < n_frames; ++iframe) {
					DIRECT_A2D_ELEM(Fframes[iframe], y, x) *= inv_n;
				}
				continue;
			}
			const double kx = (double)x / nx_d;
			const double dinv = std::sqrt(kx * kx + ky * ky) / (double)apix;
			const double Ne = (A * std::pow(dinv, B) + C) * 2.0;
			double sum_w2 = 0.0;
			for (int iframe = 0; iframe < n_frames; ++iframe) {
				const double a = std::exp(-(double)doses[iframe] / Ne);
				double h = MotionEngineV2::blurSinc(kx * vel_x[iframe] + ky * vel_y[iframe]);
				if (!blur_signed_mode && h < 0.0) h = 0.0;
				const double w = a * h;
				sum_w2 += w * w;
				DIRECT_A2D_ELEM(Fframes[iframe], y, x) *= w;
			}
			const double norm = std::sqrt(sum_w2 + 1e-12);
			for (int iframe = 0; iframe < n_frames; ++iframe) {
				DIRECT_A2D_ELEM(Fframes[iframe], y, x) /= norm;
			}
		}
	}
}

void MotioncorrRunner::realSpaceInterpolation_ThirdOrderPolynomial_V2(
	Image<float> &Isum, std::vector<Image<float> > &Iframes,
	ThirdOrderPolynomialModel &model, std::ostream &logfile)
{
	const int n_frames = (int)Iframes.size();
	const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
	const Matrix1D<RFLOAT> coeffX = model.coeffX, coeffY = model.coeffY;

	for (int iframe = 0; iframe < n_frames; ++iframe) {
		logfile << "." << std::flush;
		const double z = (double)iframe, z2 = z * z, z3 = z * z2;
		const double x_C0 = coeffX(0)  * z + coeffX(1)  * z2 + coeffX(2)  * z3;
		const double x_C1 = coeffX(3)  * z + coeffX(4)  * z2 + coeffX(5)  * z3;
		const double x_C2 = coeffX(6)  * z + coeffX(7)  * z2 + coeffX(8)  * z3;
		const double x_C3 = coeffX(9)  * z + coeffX(10) * z2 + coeffX(11) * z3;
		const double x_C4 = coeffX(12) * z + coeffX(13) * z2 + coeffX(14) * z3;
		const double x_C5 = coeffX(15) * z + coeffX(16) * z2 + coeffX(17) * z3;
		const double y_C0 = coeffY(0)  * z + coeffY(1)  * z2 + coeffY(2)  * z3;
		const double y_C1 = coeffY(3)  * z + coeffY(4)  * z2 + coeffY(5)  * z3;
		const double y_C2 = coeffY(6)  * z + coeffY(7)  * z2 + coeffY(8)  * z3;
		const double y_C3 = coeffY(9)  * z + coeffY(10) * z2 + coeffY(11) * z3;
		const double y_C4 = coeffY(12) * z + coeffY(13) * z2 + coeffY(14) * z3;
		const double y_C5 = coeffY(15) * z + coeffY(16) * z2 + coeffY(17) * z3;

		#pragma omp parallel for num_threads(n_threads)
		for (int iy = 0; iy < ny; ++iy) {
			const double y = (double)iy / (double)ny - 0.5;
			for (int ix = 0; ix < nx; ++ix) {
				const double x = (double)ix / (double)nx - 0.5;
				const double x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
				const double y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;
				int x0, x1, y0, y1;
				float fx, fy;
				MotionEngineV2::clampBilinearCoords((double)ix - x_fitted, (double)iy - y_fitted, nx, ny, x0, x1, y0, y1, fx, fy);
				if (local_interp_cubic && nx > 1 && ny > 1) {
					const double xs = MotionEngineV2::clampSourceCoord((double)ix - x_fitted, (double)(nx - 1));
					const double ys = MotionEngineV2::clampSourceCoord((double)iy - y_fitted, (double)(ny - 1));
					const double val = keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, xs - (double)x0, ys - (double)y0);
					DIRECT_A2D_ELEM(Isum(), iy, ix) = (float)((double)DIRECT_A2D_ELEM(Isum(), iy, ix) + val);
				} else {
					const float d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
					const float d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
					const float d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
					const float d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);
					const float dx0 = d00 + (d01 - d00) * fx;
					const float dx1 = d10 + (d11 - d10) * fx;
					DIRECT_A2D_ELEM(Isum(), iy, ix) += dx0 + (dx1 - dx0) * fy;
				}
			}
		}
	}
}

void MotioncorrRunner::realSpaceInterpolation_ThirdOrderPolynomial_withoutsum_V2(
	std::vector<Image<float> > &Ialignedframes, std::vector<Image<float> > &Iframes,
	ThirdOrderPolynomialModel &model, std::ostream &logfile, int frame_offset)
{
	const int n_frames = (int)Iframes.size();
	const int nx = XSIZE(Iframes[0]()), ny = YSIZE(Iframes[0]());
	const Matrix1D<RFLOAT> coeffX = model.coeffX, coeffY = model.coeffY;

	for (int iframe = 0; iframe < n_frames; ++iframe) {
		logfile << "." << std::flush;
		const double z = (double)(iframe + frame_offset), z2 = z * z, z3 = z * z2;
		const double x_C0 = coeffX(0)  * z + coeffX(1)  * z2 + coeffX(2)  * z3;
		const double x_C1 = coeffX(3)  * z + coeffX(4)  * z2 + coeffX(5)  * z3;
		const double x_C2 = coeffX(6)  * z + coeffX(7)  * z2 + coeffX(8)  * z3;
		const double x_C3 = coeffX(9)  * z + coeffX(10) * z2 + coeffX(11) * z3;
		const double x_C4 = coeffX(12) * z + coeffX(13) * z2 + coeffX(14) * z3;
		const double x_C5 = coeffX(15) * z + coeffX(16) * z2 + coeffX(17) * z3;
		const double y_C0 = coeffY(0)  * z + coeffY(1)  * z2 + coeffY(2)  * z3;
		const double y_C1 = coeffY(3)  * z + coeffY(4)  * z2 + coeffY(5)  * z3;
		const double y_C2 = coeffY(6)  * z + coeffY(7)  * z2 + coeffY(8)  * z3;
		const double y_C3 = coeffY(9)  * z + coeffY(10) * z2 + coeffY(11) * z3;
		const double y_C4 = coeffY(12) * z + coeffY(13) * z2 + coeffY(14) * z3;
		const double y_C5 = coeffY(15) * z + coeffY(16) * z2 + coeffY(17) * z3;

		#pragma omp parallel for num_threads(n_threads)
		for (int iy = 0; iy < ny; ++iy) {
			const double y = (double)iy / (double)ny - 0.5;
			for (int ix = 0; ix < nx; ++ix) {
				const double x = (double)ix / (double)nx - 0.5;
				const double x_fitted = x_C0 + (x_C1 + x_C2 * x) * x + (x_C3 + x_C4 * y + x_C5 * x) * y;
				const double y_fitted = y_C0 + (y_C1 + y_C2 * x) * x + (y_C3 + y_C4 * y + y_C5 * x) * y;
				int x0, x1, y0, y1;
				float fx, fy;
				MotionEngineV2::clampBilinearCoords((double)ix - x_fitted, (double)iy - y_fitted, nx, ny, x0, x1, y0, y1, fx, fy);
				if (local_interp_cubic && nx > 1 && ny > 1) {
					const double xs = MotionEngineV2::clampSourceCoord((double)ix - x_fitted, (double)(nx - 1));
					const double ys = MotionEngineV2::clampSourceCoord((double)iy - y_fitted, (double)(ny - 1));
					const double val = keysCubicSample(MULTIDIM_ARRAY(Iframes[iframe]()), nx, ny, x0, y0, xs - (double)x0, ys - (double)y0);
					DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) = (float)((double)DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) + val);
				} else {
					const float d00 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x0);
					const float d01 = DIRECT_A2D_ELEM(Iframes[iframe](), y0, x1);
					const float d10 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x0);
					const float d11 = DIRECT_A2D_ELEM(Iframes[iframe](), y1, x1);
					const float dx0 = d00 + (d01 - d00) * fx;
					const float dx1 = d10 + (d11 - d10) * fx;
					DIRECT_A2D_ELEM(Ialignedframes[iframe](), iy, ix) += dx0 + (dx1 - dx0) * fy;
				}
			}
		}
	}
}
