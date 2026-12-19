// SPDX-License-Identifier: GPL-2.0-or-later
/***************************************************************************
 *
 * Bounded 2-slot pinned compact staging and 1-movie background prefetcher
 * for MotionCorr.
 *
 * Overlaps CPU movie decoding (Movie N+1 into compact native uint8/uint16/
 * int8/int16 staging) with GPU alignment & reconstruction (Movie N) using a
 * condition-variable sleeping thread pool (no OpenMP busy-spin contention).
 *
 * Ownership & safety invariants:
 *   - Pinned host buffers (cudaHostAlloc) are allocated, resized and freed
 *     exclusively on the main thread. Background worker threads never invoke
 *     the CUDA runtime.
 *   - At most two compact staging slots exist: one active for Movie N and one
 *     idle or being filled for Movie N+1. Slot growth is capped by
 *     MOTIONCORR_PREFETCH_MAX_MB (default 1024 MiB per slot).
 *   - Any exception during prefetch is captured in std::exception_ptr and
 *     rethrown on the main thread at Movie N+1's normal error boundary.
 *   - Destructor and cancelAndJoin() drain any in-flight work before returning.
 *
 ***************************************************************************/
#ifndef MOTIONCORR_MOVIE_PREFETCHER_H_
#define MOTIONCORR_MOVIE_PREFETCHER_H_

#include <algorithm>
#include <condition_variable>
#include <cstddef>
#include <cstdlib>
#include <exception>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <sys/mman.h>
#include <thread>
#include <vector>

#ifdef _CUDA_ENABLED
#include <cuda_runtime.h>
#endif

#include "src/error.h"
#include "src/filename.h"
#include "src/image.h"
#include "src/micrograph_model.h"
#include "src/movie_pages.h"
#include "src/renderEER.h"
#include "src/tiff_movie_reader.h"

namespace mc_prefetch {

enum class CompactKind {
	None = 0,
	U8,
	U16,
	S8,
	S16
};

// Reusable condition-variable sleeping worker pool (no busy-spin when idle).
class SleepingThreadPool {
public:
	explicit SleepingThreadPool(int max_threads) {
		const int want = max_threads > 1 ? max_threads : 1;
		try {
			for (int tid = 1; tid < want; ++tid)
				helpers_.emplace_back([this, tid] { helperLoop(tid); });
		} catch (const std::system_error &) {
			// Fewer helpers is slower, not fatal.
		}
	}

	~SleepingThreadPool() {
		{
			std::lock_guard<std::mutex> lock(m_);
			stop_ = true;
		}
		cv_work_.notify_all();
		for (auto &t : helpers_) t.join();
	}

	SleepingThreadPool(const SleepingThreadPool &) = delete;
	SleepingThreadPool &operator=(const SleepingThreadPool &) = delete;

	int maxThreads() const { return static_cast<int>(helpers_.size()) + 1; }

	bool runTeam(int requested_threads, const std::function<void(int)> &fn) {
		// Serialize concurrent callers so job_/pending_/generation_ never race.
		std::lock_guard<std::mutex> team_lock(team_m_);
		const int active = std::max(1, std::min(requested_threads, maxThreads()));
		if (active == 1) {
			try { fn(0); return true; } catch (...) { return false; }
		}
		{
			std::lock_guard<std::mutex> lock(m_);
			job_ = &fn;
			active_helpers_ = active - 1;
			pending_ = active - 1;
			failed_ = false;
			++generation_;
		}
		cv_work_.notify_all();
		bool caller_ok = true;
		try { fn(0); } catch (...) { caller_ok = false; }
		std::unique_lock<std::mutex> lock(m_);
		cv_done_.wait(lock, [this] { return pending_ == 0; });
		return caller_ok && !failed_;
	}

private:
	void helperLoop(int tid) {
		unsigned seen = 0;
		for (;;) {
			const std::function<void(int)> *job = nullptr;
			bool participate = false;
			{
				std::unique_lock<std::mutex> lock(m_);
				cv_work_.wait(lock, [&] { return stop_ || generation_ != seen; });
				if (stop_) return;
				seen = generation_;
				participate = (tid <= active_helpers_);
				job = job_;
			}
			if (!participate) continue;
			bool ok = true;
			try { (*job)(tid); } catch (...) { ok = false; }
			{
				std::lock_guard<std::mutex> lock(m_);
				if (!ok) failed_ = true;
				if (--pending_ == 0) cv_done_.notify_one();
			}
		}
	}

	std::vector<std::thread> helpers_;
	std::mutex team_m_;
	std::mutex m_;
	std::condition_variable cv_work_, cv_done_;
	const std::function<void(int)> *job_ = nullptr;
	unsigned generation_ = 0;
	int active_helpers_ = 0;
	int pending_ = 0;
	bool failed_ = false;
	bool stop_ = false;
};

// One reusable compact staging buffer. Allocated/freed strictly on the main
// thread; pinned with cudaHostAlloc on CUDA builds when requested.
class CompactStagingSlot {
public:
	CompactStagingSlot() = default;
	~CompactStagingSlot() { freeBuffer(); }
	CompactStagingSlot(const CompactStagingSlot &) = delete;
	CompactStagingSlot &operator=(const CompactStagingSlot &) = delete;

	static size_t alignedFrameStride(int nx, int ny, size_t elem_bytes) {
		const size_t pixels = static_cast<size_t>(ny) * static_cast<size_t>(nx);
		return (pixels * elem_bytes + 63u) & ~static_cast<size_t>(63u);
	}

	static bool computeBytes(int n_frames, int ny, int nx, size_t elem_bytes,
	                         size_t &stride_out, size_t &total_out) {
		if (n_frames <= 0 || ny <= 0 || nx <= 0 || elem_bytes == 0) return false;
		const size_t pixels = static_cast<size_t>(ny) * static_cast<size_t>(nx);
		if (pixels / static_cast<size_t>(ny) != static_cast<size_t>(nx)) return false;
		if (pixels > (static_cast<size_t>(-1) - 63u) / elem_bytes) return false;
		const size_t stride = (pixels * elem_bytes + 63u) & ~static_cast<size_t>(63u);
		if (stride > static_cast<size_t>(-1) / static_cast<size_t>(n_frames)) return false;
		stride_out = stride;
		total_out = stride * static_cast<size_t>(n_frames);
		return true;
	}

	// Main-thread only: map anonymous memory without MADV_HUGEPAGE (avoids
	// synchronous Linux THP compaction stalls of up to 1.9 s under fragmented
	// RAM). Registration via cudaHostRegister is deferred to ensurePinned()
	// AFTER the decode worker pool has already parallel-faulted every page,
	// eliminating serial kernel page faulting inside cudaHostRegister.
	bool ensureCapacity(size_t bytes, bool /*prefer_pinned*/) {
		if (bytes == 0) return false;
		if (base_ != nullptr && capacity_ >= bytes)
			return true;
		freeBuffer();
		void *p = ::mmap(nullptr, bytes, PROT_READ | PROT_WRITE,
		                 MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
		if (p == MAP_FAILED) return false;
		base_ = static_cast<unsigned char *>(p);
		capacity_ = bytes;
		is_pinned_ = false;
		return true;
	}

	// Main-thread only: register the already-faulted mapping with CUDA once
	// per slot lifetime for full ~24 GB/s PCIe H2D DMA.
	void ensurePinned(bool prefer_pinned) {
#ifdef _CUDA_ENABLED
		if (!prefer_pinned || base_ == nullptr || is_pinned_) return;
		const cudaError_t err = cudaHostRegister(base_, capacity_, cudaHostRegisterDefault);
		if (err == cudaSuccess) {
			is_pinned_ = true;
		} else {
			(void)cudaGetLastError();
		}
#else
		(void)prefer_pinned;
#endif
	}

	void freeBuffer() {
		if (base_ == nullptr) return;
#ifdef _CUDA_ENABLED
		if (is_pinned_) {
			(void)cudaHostUnregister(base_);
		}
#endif
		::munmap(base_, capacity_);
		base_ = nullptr;
		capacity_ = 0;
		is_pinned_ = false;
	}

	template <typename T>
	bool bind(std::vector<Image<T> > &frames, int n_frames, int ny, int nx) const {
		size_t stride = 0, total = 0;
		if (!computeBytes(n_frames, ny, nx, sizeof(T), stride, total)) return false;
		if (base_ == nullptr || total > capacity_) return false;
		const size_t pixels = static_cast<size_t>(ny) * static_cast<size_t>(nx);
		frames.resize(static_cast<size_t>(n_frames));
		for (int i = 0; i < n_frames; ++i) {
			MultidimArray<T> &a = frames[static_cast<size_t>(i)]();
			a.coreDeallocate();
			a.setDimensions(nx, ny, 1, 1);
			a.data = reinterpret_cast<T *>(base_ + static_cast<size_t>(i) * stride);
			a.destroyData = false;
			a.nzyxdimAlloc = static_cast<long int>(pixels);
		}
		return true;
	}

	template <typename T>
	void unbind(std::vector<Image<T> > &frames) const {
		for (size_t i = 0; i < frames.size(); ++i) {
			MultidimArray<T> &a = frames[i]();
			if (a.data == nullptr) continue;
			const unsigned char *q = reinterpret_cast<const unsigned char *>(a.data);
			if (base_ != nullptr && q >= base_ && q < base_ + capacity_) {
				a.data = nullptr;
				a.nzyxdimAlloc = 0;
			} else {
				a.destroyData = true;
			}
		}
		frames.clear();
	}

	size_t capacity() const { return capacity_; }
	bool isPinned() const { return is_pinned_; }

private:
	unsigned char *base_ = nullptr;
	size_t capacity_ = 0;
	bool is_pinned_ = false;
};

struct PrefetchRequest {
	long int movie_index = -1;
	FileName fn_mic;
	FileName fn_gain;
	double bin_factor = 1.0;
	int eer_upsampling = 1;
	int eer_grouping = 40;
	int first_frame_sum = 1;
	int last_frame_sum = -1;
	int group = 1;
	int expected_frames = -1;
	int n_threads = 1;
	bool skip_deflate_u16_for_nvcomp = false;
};

struct PrefetchedMovie {
	long int movie_index = -1;
	bool attempted = false;
	bool ready = false;
	bool is_eer = false;
	CompactKind kind = CompactKind::None;
	int nx = 0, ny = 0, nn = 0;
	size_t staged_bytes = 0;
	int data_type = Unknown_Type;
	std::vector<int> frames;
	std::unique_ptr<Micrograph> mic;
	std::unique_ptr<EERRenderer> eer_renderer;
	std::vector<Image<unsigned short> > frames_u16;
	std::vector<Image<unsigned char> > frames_u8;
	std::vector<Image<short> > frames_s16;
	std::vector<Image<signed char> > frames_s8;
	std::exception_ptr error;
	CompactStagingSlot *slot = nullptr;

	void reset() {
		if (slot != nullptr) {
			slot->unbind(frames_u16);
			slot->unbind(frames_u8);
			slot->unbind(frames_s16);
			slot->unbind(frames_s8);
		} else {
			frames_u16.clear();
			frames_u8.clear();
			frames_s16.clear();
			frames_s8.clear();
		}
		movie_index = -1;
		attempted = false;
		ready = false;
		is_eer = false;
		kind = CompactKind::None;
		nx = ny = nn = 0;
		staged_bytes = 0;
		data_type = Unknown_Type;
		frames.clear();
		mic.reset();
		eer_renderer.reset();
		error = nullptr;
		slot = nullptr;
	}

	~PrefetchedMovie() { reset(); }
};

// Bounded 1-movie background prefetcher with 2 reusable pinned staging slots.
class MoviePrefetcher {
public:
	static bool prefetchEnabledFromEnv() {
		const char *env = std::getenv("MOTIONCORR_MOVIE_PREFETCH");
		if (env != nullptr && env[0] == '0' && env[1] == '\0') return false;
		return true;
	}

	static size_t maxSlotBytesFromEnv() {
		const char *env = std::getenv("MOTIONCORR_PREFETCH_MAX_MB");
		if (env == nullptr || env[0] == '\0')
			return static_cast<size_t>(1024) << 20; // 1024 MiB default cap
		char *end = nullptr;
		const long long mb = std::strtoll(env, &end, 10);
		if (end == env || *end != '\0' || mb < 0)
			return static_cast<size_t>(1024) << 20;
		if (mb == 0) return 0;
		return static_cast<size_t>(mb) << 20;
	}

	MoviePrefetcher(int max_io_threads, bool enable_pinned, bool enable_bg_prefetch)
		: pool_(std::max(1, max_io_threads)),
		  pinned_(enable_pinned),
		  max_slot_bytes_(maxSlotBytesFromEnv()),
		  bg_enabled_(enable_bg_prefetch && prefetchEnabledFromEnv() && max_slot_bytes_ > 0)
	{
		if (bg_enabled_)
			coord_thread_ = std::thread(&MoviePrefetcher::coordLoop, this);
	}

	~MoviePrefetcher() {
		shutdown();
	}

	MoviePrefetcher(const MoviePrefetcher &) = delete;
	MoviePrefetcher &operator=(const MoviePrefetcher &) = delete;

	bool backgroundEnabled() const { return bg_enabled_; }
	size_t maxSlotBytes() const { return max_slot_bytes_; }

	// Active slot used by the current movie (main thread only).
	CompactStagingSlot &activeSlot() { return slots_[active_idx_]; }
	// Spare slot used for prefetching Movie N+1 (main thread only when idle).
	CompactStagingSlot &spareSlot() { return slots_[1 - active_idx_]; }

	// Ensure the active slot can hold `bytes` (main thread only).
	bool ensureActiveSlot(size_t bytes) {
		if (bytes == 0 || bytes > max_slot_bytes_) return false;
		return slots_[active_idx_].ensureCapacity(bytes, pinned_);
	}

	// Register the active slot with CUDA once it has been faulted by decoding.
	void pinActiveSlot() {
		slots_[active_idx_].ensurePinned(pinned_);
	}

	// Ensure the spare slot is pre-allocated to `bytes` before launching a
	// background prefetch (main thread only, when no prefetch is in flight).
	bool ensureSpareSlot(size_t bytes) {
		if (!bg_enabled_ || bytes == 0 || bytes > max_slot_bytes_) return false;
		waitIdle();
		return slots_[1 - active_idx_].ensureCapacity(bytes, pinned_);
	}

	// Execute a team job on the sleeping pool (avoids OpenMP spin).
	mc_tiff::TeamExecutor teamExecutor() {
		return [this](int n, const std::function<void(int)> &fn) {
			return pool_.runTeam(n, fn);
		};
	}

	// Kick off Movie N+1 prefetch into spareSlot() (main thread only).
	// Requires spareSlot() to be unused and no prefetch currently in flight.
	void startPrefetch(const PrefetchRequest &req) {
		if (!bg_enabled_) return;
		waitIdle();
		if (slots_[1 - active_idx_].capacity() == 0) return;
		pending_movie_.reset();
		pending_movie_.movie_index = req.movie_index;
		pending_movie_.slot = &slots_[1 - active_idx_];
		{
			std::lock_guard<std::mutex> lock(m_);
			req_ = req;
			has_req_ = true;
			busy_ = true;
		}
		cv_start_.notify_one();
	}

	// Wait for any in-flight prefetch. If it matches `movie_index`, swap the
	// active/spare slots and move the payload into `out`, returning true.
	bool takePrefetched(long int movie_index, PrefetchedMovie &out) {
		out.reset();
		if (!bg_enabled_) return false;
		waitIdle();
		if (!pending_movie_.attempted || pending_movie_.movie_index != movie_index) {
			pending_movie_.reset();
			return false;
		}
		if (pending_movie_.ready)
			active_idx_ = 1 - active_idx_;
		out.movie_index = pending_movie_.movie_index;
		out.attempted = pending_movie_.attempted;
		out.ready = pending_movie_.ready;
		out.is_eer = pending_movie_.is_eer;
		out.kind = pending_movie_.kind;
		out.nx = pending_movie_.nx;
		out.ny = pending_movie_.ny;
		out.nn = pending_movie_.nn;
		out.staged_bytes = pending_movie_.staged_bytes;
		out.data_type = pending_movie_.data_type;
		out.frames.swap(pending_movie_.frames);
		out.mic = std::move(pending_movie_.mic);
		out.eer_renderer = std::move(pending_movie_.eer_renderer);
		out.frames_u16.swap(pending_movie_.frames_u16);
		out.frames_u8.swap(pending_movie_.frames_u8);
		out.frames_s16.swap(pending_movie_.frames_s16);
		out.frames_s8.swap(pending_movie_.frames_s8);
		out.error = pending_movie_.error;
		out.slot = pending_movie_.slot;
		// Clear pending_movie_ without unbinding `out`'s moved vectors.
		pending_movie_.slot = nullptr;
		pending_movie_.reset();
		return true;
	}

	void waitIdle() {
		if (!bg_enabled_) return;
		std::unique_lock<std::mutex> lock(m_);
		cv_done_.wait(lock, [this] { return !has_req_ && !busy_; });
	}

	void cancelAndJoin() {
		waitIdle();
		pending_movie_.reset();
	}

	void shutdown() {
		if (coord_thread_.joinable()) {
			{
				std::lock_guard<std::mutex> lock(m_);
				stop_ = true;
			}
			cv_start_.notify_all();
			coord_thread_.join();
		}
		pending_movie_.reset();
		slots_[0].freeBuffer();
		slots_[1].freeBuffer();
	}

private:
	void coordLoop() {
		for (;;) {
			PrefetchRequest req;
			{
				std::unique_lock<std::mutex> lock(m_);
				cv_start_.wait(lock, [this] { return stop_ || has_req_; });
				if (stop_) return;
				req = req_;
				has_req_ = false;
			}
			runPrefetchJob(req, pending_movie_);
			{
				std::lock_guard<std::mutex> lock(m_);
				busy_ = false;
			}
			cv_done_.notify_all();
		}
	}

	void runPrefetchJob(const PrefetchRequest &req, PrefetchedMovie &out) {
		out.attempted = true;
		out.ready = false;
		CompactStagingSlot *slot = out.slot;
		if (!slot) return;

		try {
			// Skip compressed MRCs (sequential decompressor subprocess).
			if (CompressedMRCReader::isCompressedMRC(req.fn_mic)) return;

			out.mic = std::make_unique<Micrograph>(
				req.fn_mic, req.fn_gain, req.bin_factor, req.eer_upsampling, req.eer_grouping);
			if (req.expected_frames > 0 && out.mic->getNframes() != req.expected_frames) {
				REPORT_ERROR("Movie " + req.fn_mic + " frame count mismatch: expected " +
				             integerToString(req.expected_frames) + " frames, but decoded " +
				             integerToString(out.mic->getNframes()) + " frames.");
			}

			out.is_eer = EERRenderer::isEER(req.fn_mic);
			if (out.is_eer) {
				out.eer_renderer = std::make_unique<EERRenderer>();
				out.eer_renderer->read(req.fn_mic, req.eer_upsampling);
				out.nx = out.eer_renderer->getWidth();
				out.ny = out.eer_renderer->getHeight();
				out.nn = out.eer_renderer->getNFrames() / req.eer_grouping;
				const long long max_cnt = static_cast<long long>(req.eer_grouping) *
				                          (req.eer_upsampling == -1 ? 4 : 1);
				if (max_cnt > 65535) return; // stays on float path
				out.data_type = UShort;
				out.kind = CompactKind::U16;
			} else {
				Image<float> Ihead;
				Ihead.read(req.fn_mic, false, -1, false, true);
				out.nx = XSIZE(Ihead());
				out.ny = YSIZE(Ihead());
				out.nn = NSIZE(Ihead());
				out.data_type = Ihead.dataType();

				const FileName fmt = req.fn_mic.getFileFormat();
				const bool compact_tif = fmt.contains("tif") &&
				                         (out.data_type == UShort || out.data_type == UChar);
				const bool compact_mrc = fmt.contains("mrc") &&
				                         (out.data_type == UShort || out.data_type == SChar ||
				                          out.data_type == SShort);
				if (!compact_tif && !compact_mrc) return;
				if (req.skip_deflate_u16_for_nvcomp && compact_tif && out.data_type == UShort) {
					// When nvCOMP is compiled in, let nvCOMP handle 16-bit Deflate TIFFs.
					return;
				}
				switch (out.data_type) {
				case UShort: out.kind = CompactKind::U16; break;
				case SShort: out.kind = CompactKind::S16; break;
				case SChar:  out.kind = CompactKind::S8;  break;
				default:     out.kind = CompactKind::U8;  break;
				}
			}

			if (req.expected_frames > 0 && out.nn != req.expected_frames) {
				REPORT_ERROR("Movie " + req.fn_mic + " frame count mismatch: expected " +
				             integerToString(req.expected_frames) + " frames, but decoded " +
				             integerToString(out.nn) + " frames.");
			}

			out.frames.clear();
			for (int i = 0; i < out.nn; ++i) {
				const int frame = i + 1;
				if (frame < req.first_frame_sum) continue;
				if (req.last_frame_sum > 0 && frame > req.last_frame_sum) continue;
				out.frames.push_back(i);
			}
			const int n_frames = static_cast<int>(out.frames.size());
			if (n_frames / req.group < 3) return; // main thread handles skip message

			const size_t elem_bytes =
				(out.kind == CompactKind::U16 || out.kind == CompactKind::S16) ? 2u : 1u;
			size_t stride = 0, need_bytes = 0;
			if (!CompactStagingSlot::computeBytes(n_frames, out.ny, out.nx, elem_bytes, stride, need_bytes))
				return;
			if (need_bytes > slot->capacity())
				return; // geometry grew beyond spare slot; main thread handles inline
			out.staged_bytes = need_bytes;

			const int workers = std::max(1, req.n_threads);
			auto exec = teamExecutor();

			auto decode_typed = [&](auto &vec) -> bool {
				if (!slot->bind(vec, n_frames, out.ny, out.nx)) return false;
				if (!out.is_eer &&
				    mc_tiff::readTiffMovieFrames(req.fn_mic, out.frames, out.nx, out.ny, vec, workers, exec)) {
					return true;
				}
				// Fallback: parallel per-frame Image::read / EERRenderer::renderFrames
				// on the sleeping pool (no OpenMP spin contention).
				std::vector<std::exception_ptr> errs(static_cast<size_t>(n_frames));
				std::atomic<int> next_f(0);
				exec(workers, [&](int) {
					for (;;) {
						const int f = next_f.fetch_add(1, std::memory_order_relaxed);
						if (f >= n_frames) return;
						try {
							if constexpr (std::is_same_v<typename std::decay_t<decltype(vec)>::value_type, Image<unsigned short> >) {
								if (out.is_eer) {
									out.eer_renderer->renderFrames(
										out.frames[static_cast<size_t>(f)] * req.eer_grouping + 1,
										(out.frames[static_cast<size_t>(f)] + 1) * req.eer_grouping,
										vec[static_cast<size_t>(f)]());
									continue;
								}
							}
							const int err = vec[static_cast<size_t>(f)].read(
								req.fn_mic, true, out.frames[static_cast<size_t>(f)], false, true);
							if (err < 0)
								REPORT_ERROR("Failed to read frame " +
								             integerToString(out.frames[static_cast<size_t>(f)]) +
								             " (0-based) of " + req.fn_mic +
								             ": the movie is truncated or unreadable.");
						} catch (...) {
							errs[static_cast<size_t>(f)] = std::current_exception();
						}
					}
				});
				for (int f = 0; f < n_frames; ++f) {
					if (errs[static_cast<size_t>(f)])
						std::rethrow_exception(errs[static_cast<size_t>(f)]);
				}
				return true;
			};

			bool ok = false;
			switch (out.kind) {
			case CompactKind::U16: ok = decode_typed(out.frames_u16); break;
			case CompactKind::U8:  ok = decode_typed(out.frames_u8);  break;
			case CompactKind::S16: ok = decode_typed(out.frames_s16); break;
			case CompactKind::S8:  ok = decode_typed(out.frames_s8);  break;
			default: break;
			}
			out.ready = ok;
		} catch (...) {
			// Unbind any partial slices and forward the exact exception to the
			// main thread when Movie N+1 is reached.
			slot->unbind(out.frames_u16);
			slot->unbind(out.frames_u8);
			slot->unbind(out.frames_s16);
			slot->unbind(out.frames_s8);
			out.ready = false;
			out.error = std::current_exception();
		}
	}

	SleepingThreadPool pool_;
	const bool pinned_;
	const size_t max_slot_bytes_;
	const bool bg_enabled_;
	CompactStagingSlot slots_[2];
	int active_idx_ = 0;

	std::mutex m_;
	std::condition_variable cv_start_, cv_done_;
	PrefetchRequest req_;
	bool has_req_ = false;
	bool busy_ = false;
	bool stop_ = false;
	PrefetchedMovie pending_movie_;
	std::thread coord_thread_; // declared last so state is live before start
};

} // namespace mc_prefetch

#endif // MOTIONCORR_MOVIE_PREFETCHER_H_
