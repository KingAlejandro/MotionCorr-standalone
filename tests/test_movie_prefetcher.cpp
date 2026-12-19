// SPDX-License-Identifier: GPL-2.0-or-later
/* Discriminating unit tests for mc_prefetch::MoviePrefetcher:
 *
 *   1. Ping-pong multi-movie async prefetch reproduces LibTIFF pixel bytes
 *      identically across 6 consecutive movies (Deflate u16 & LZW u8).
 *   2. Async error propagation:
 *      - Missing movie file captures RelionError in out.error and leaves the
 *        prefetcher healthy for subsequent valid movies.
 *      - Truncated/corrupt TIFF falls back to LibTIFF and propagates RelionError
 *        without terminating or hanging.
 *      - Expected frame count mismatch propagates RelionError cleanly.
 *   3. Memory cap / slot bound: a movie larger than spareSlot capacity returns
 *      ready=false, error=nullptr so the main thread reads inline safely.
 *   4. Concurrency / cancellation safety: rapid startPrefetch + cancelAndJoin
 *      and mid-flight destruction complete cleanly without deadlock or crash.
 */
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <string>
#include <tiffio.h>
#include <vector>

#include "src/error.h"
#include "src/image.h"
#include "src/movie_prefetcher.h"

namespace {

int g_failures = 0;

void check(bool ok, const std::string &what) {
	std::printf("%-6s %s\n", ok ? "ok" : "FAIL", what.c_str());
	if (!ok) ++g_failures;
}

template <typename T>
void writeMovie(const std::string &path, int w, int h, int n_frames,
                uint16_t compression, int seed) {
	TIFF *tif = TIFFOpen(path.c_str(), "w");
	if (!tif) std::exit(2);
	const uint16_t bps = static_cast<uint16_t>(sizeof(T) * 8);
	for (int f = 0; f < n_frames; ++f) {
		TIFFSetField(tif, TIFFTAG_IMAGEWIDTH, static_cast<uint32_t>(w));
		TIFFSetField(tif, TIFFTAG_IMAGELENGTH, static_cast<uint32_t>(h));
		TIFFSetField(tif, TIFFTAG_SAMPLESPERPIXEL, static_cast<uint16_t>(1));
		TIFFSetField(tif, TIFFTAG_BITSPERSAMPLE, bps);
		TIFFSetField(tif, TIFFTAG_SAMPLEFORMAT, static_cast<uint16_t>(SAMPLEFORMAT_UINT));
		TIFFSetField(tif, TIFFTAG_PLANARCONFIG, static_cast<uint16_t>(PLANARCONFIG_CONTIG));
		TIFFSetField(tif, TIFFTAG_PHOTOMETRIC, static_cast<uint16_t>(PHOTOMETRIC_MINISBLACK));
		TIFFSetField(tif, TIFFTAG_COMPRESSION, compression);
		TIFFSetField(tif, TIFFTAG_ROWSPERSTRIP, static_cast<uint32_t>(4));
		std::vector<T> row(static_cast<size_t>(w));
		for (int y = 0; y < h; ++y) {
			for (int x = 0; x < w; ++x)
				row[static_cast<size_t>(x)] = static_cast<T>((seed * 31 + f * 17 + y * 7 + x) & (sizeof(T) == 2 ? 0xFFFFu : 0xFFu));
			TIFFWriteScanline(tif, row.data(), static_cast<uint32_t>(y), 0);
		}
		TIFFWriteDirectory(tif);
	}
	TIFFClose(tif);
}

mc_prefetch::PrefetchRequest makeReq(long int idx, const std::string &path, int n_threads, int expected_frames = -1) {
	mc_prefetch::PrefetchRequest req;
	req.movie_index = idx;
	req.fn_mic = path;
	req.fn_gain = "";
	req.bin_factor = 1.0;
	req.eer_upsampling = 1;
	req.eer_grouping = 40;
	req.first_frame_sum = 1;
	req.last_frame_sum = -1;
	req.group = 1;
	req.expected_frames = expected_frames;
	req.n_threads = n_threads;
	return req;
}

} // namespace

int main(int argc, char **argv) {
	namespace fs = std::filesystem;
	const fs::path workdir = (argc > 1)
		? fs::path(argv[1])
		: (fs::temp_directory_path() / "mc_test_movie_prefetcher");
	std::error_code ec;
	fs::remove_all(workdir, ec);
	fs::create_directories(workdir);

	const int W = 96, H = 80, N = 4;
	std::vector<std::string> paths;
	for (int i = 0; i < 6; ++i) {
		const std::string p = (workdir / ("m" + std::to_string(i) + ".tif")).string();
		if (i % 2 == 0)
			writeMovie<unsigned short>(p, W, H, N, COMPRESSION_ADOBE_DEFLATE, i + 1);
		else
			writeMovie<unsigned char>(p, W, H, N, COMPRESSION_LZW, i + 1);
		paths.push_back(p);
	}

	size_t stride = 0, slot_bytes = 0;
	mc_prefetch::CompactStagingSlot::computeBytes(N, H, W, sizeof(unsigned short), stride, slot_bytes);

	// --- 1. Ping-pong prefetch exact pixel identity across 6 movies ----------
	{
		mc_prefetch::MoviePrefetcher pf(4, /*enable_pinned=*/false, /*enable_bg_prefetch=*/true);
		check(pf.backgroundEnabled(), "background prefetch enabled");
		check(pf.ensureActiveSlot(slot_bytes), "ensureActiveSlot succeeded");
		check(pf.ensureSpareSlot(slot_bytes), "ensureSpareSlot succeeded");

		bool all_exact = true;
		for (int i = 0; i < 6; ++i) {
			pf.startPrefetch(makeReq(i, paths[static_cast<size_t>(i)], 3));
			mc_prefetch::PrefetchedMovie got;
			const bool taken = pf.takePrefetched(i, got);
			if (!taken || !got.ready || got.error) {
				all_exact = false;
				break;
			}
			if (i % 2 == 0) {
				if (got.kind != mc_prefetch::CompactKind::U16 || got.frames_u16.size() != static_cast<size_t>(N)) {
					all_exact = false; break;
				}
				for (int f = 0; f < N; ++f) {
					Image<unsigned short> ref;
					ref.read(paths[static_cast<size_t>(i)], true, f, false, true);
					if (std::memcmp(ref().data, got.frames_u16[static_cast<size_t>(f)]().data,
					                static_cast<size_t>(W) * H * sizeof(unsigned short)) != 0)
						all_exact = false;
				}
			} else {
				if (got.kind != mc_prefetch::CompactKind::U8 || got.frames_u8.size() != static_cast<size_t>(N)) {
					all_exact = false; break;
				}
				for (int f = 0; f < N; ++f) {
					Image<unsigned char> ref;
					ref.read(paths[static_cast<size_t>(i)], true, f, false, true);
					if (std::memcmp(ref().data, got.frames_u8[static_cast<size_t>(f)]().data,
					                static_cast<size_t>(W) * H * sizeof(unsigned char)) != 0)
						all_exact = false;
				}
			}
		}
		check(all_exact, "6-movie ping-pong prefetch (Deflate u16 + LZW u8) bit-exact");
	}

	// --- 2. Async error propagation & recovery -------------------------------
	{
		mc_prefetch::MoviePrefetcher pf(4, false, true);
		pf.ensureActiveSlot(slot_bytes);
		pf.ensureSpareSlot(slot_bytes);

		// 2a. Missing file
		pf.startPrefetch(makeReq(10, (workdir / "does_not_exist.tif").string(), 2));
		mc_prefetch::PrefetchedMovie got;
		check(pf.takePrefetched(10, got) && !got.ready && got.error != nullptr,
		      "missing file captured in out.error");
		bool caught_relion = false;
		try { std::rethrow_exception(got.error); } catch (RelionError &) { caught_relion = true; }
		check(caught_relion, "missing file exception rethrows as RelionError");

		// 2b. Truncated TIFF
		const std::string p_trunc = (workdir / "trunc.tif").string();
		writeMovie<unsigned short>(p_trunc, W, H, N, COMPRESSION_ADOBE_DEFLATE, 99);
		fs::resize_file(p_trunc, fs::file_size(p_trunc) / 3);
		pf.startPrefetch(makeReq(11, p_trunc, 2));
		check(pf.takePrefetched(11, got) && !got.ready && got.error != nullptr,
		      "truncated TIFF captured in out.error");
		caught_relion = false;
		try { std::rethrow_exception(got.error); } catch (RelionError &) { caught_relion = true; }
		check(caught_relion, "truncated TIFF exception rethrows as RelionError");

		// 2c. Frame count mismatch
		pf.startPrefetch(makeReq(12, paths[0], 2, /*expected_frames=*/N + 3));
		check(pf.takePrefetched(12, got) && !got.ready && got.error != nullptr,
		      "expected_frames mismatch captured in out.error");
		std::string err_msg;
		try { std::rethrow_exception(got.error); } catch (RelionError &e) { err_msg = e.msg; }
		check(err_msg.find("frame count mismatch") != std::string::npos,
		      "frame count mismatch message preserved");

		// 2d. Prefetcher remains healthy for the next valid movie
		pf.startPrefetch(makeReq(13, paths[0], 2));
		check(pf.takePrefetched(13, got) && got.ready && !got.error,
		      "prefetcher recovers cleanly for valid movie after errors");
	}

	// --- 3. Slot capacity guard (oversized movie declines cleanly) -----------
	{
		const std::string p_big = (workdir / "big.tif").string();
		writeMovie<unsigned short>(p_big, W * 2, H * 2, N, COMPRESSION_NONE, 5);
		mc_prefetch::MoviePrefetcher pf(4, false, true);
		pf.ensureActiveSlot(slot_bytes);
		pf.ensureSpareSlot(slot_bytes); // too small for 2*W x 2*H
		pf.startPrefetch(makeReq(20, p_big, 2));
		mc_prefetch::PrefetchedMovie got;
		check(pf.takePrefetched(20, got) && !got.ready && !got.error,
		      "oversized movie declines prefetch without error (inline fallback)");
	}

	// --- 4. Rapid cancellation and mid-flight destruction --------------------
	{
		for (int iter = 0; iter < 8; ++iter) {
			mc_prefetch::MoviePrefetcher pf(4, false, true);
			pf.ensureActiveSlot(slot_bytes);
			pf.ensureSpareSlot(slot_bytes);
			pf.startPrefetch(makeReq(iter, paths[static_cast<size_t>(iter % 6)], 3));
			if (iter % 2 == 0) pf.cancelAndJoin();
			// Odd iterations rely on ~MoviePrefetcher() draining mid-flight work.
		}
		check(true, "rapid cancelAndJoin and mid-flight destructor completed cleanly");
	}

	// --- 5. Concurrent SleepingThreadPool::runTeam callers -------------------
	{
		mc_prefetch::SleepingThreadPool pool(4);
		std::atomic<int> total_sum{0};
		std::atomic<int> failures{0};
		std::vector<std::thread> callers;
		for (int c = 0; c < 4; ++c) {
			callers.emplace_back([&, c]() {
				for (int rep = 0; rep < 25; ++rep) {
					std::atomic<int> team_mask{0};
					const bool ok = pool.runTeam(4, [&](int tid) {
						team_mask.fetch_or(1 << tid, std::memory_order_relaxed);
						total_sum.fetch_add(1, std::memory_order_relaxed);
					});
					if (!ok || team_mask.load() != 0xF)
						failures.fetch_add(1, std::memory_order_relaxed);
				}
			});
		}
		for (auto &t : callers) t.join();
		check(failures.load() == 0 && total_sum.load() == 4 * 25 * 4,
		      "concurrent SleepingThreadPool::runTeam calls serialized safely without data races");
	}

	fs::remove_all(workdir, ec);
	std::printf("\n%s (%d failures)\n", g_failures ? "FAILED" : "PASSED", g_failures);
	return g_failures ? 1 : 0;
}
