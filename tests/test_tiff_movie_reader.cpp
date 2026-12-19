// SPDX-License-Identifier: GPL-2.0-or-later
/* Discriminating unit tests for mc_tiff::readTiffMovieFrames (single-open,
 * strip-parallel TIFF movie reader):
 *
 *   1. Exact byte-for-byte identity against LibTIFF Image<T>::read() for:
 *      - Adobe Deflate uint16 (1 row/strip and multi-row/strip)
 *      - Adobe Deflate uint8 (multi-row/strip)
 *      - LZW uint8 (multi-row/strip, exercised through TiffLzwFast)
 *      - Uncompressed uint16
 *      - Subset frame selection and float-destination widening
 *      - Both OpenMP and SleepingThreadPool executors across 1, 4, and 7 threads
 *   2. Fail-closed refusal (returns false without throwing or crashing) for:
 *      - Corrupted Deflate strip bytes (Adler-32 / stream corruption)
 *      - Truncated Deflate and LZW files
 *      - Corrupted LZW strip bytes
 *      - Unsupported predictor (PREDICTOR_HORIZONTAL)
 *      - Mismatched frame geometry across directories
 *      - Out-of-range frame indices
 */
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <tiffio.h>
#include <vector>

#include "src/image.h"
#include "src/movie_prefetcher.h"
#include "src/tiff_movie_reader.h"

namespace {

int g_failures = 0;

void check(bool ok, const std::string &what) {
	std::printf("%-6s %s\n", ok ? "ok" : "FAIL", what.c_str());
	if (!ok) ++g_failures;
}

template <typename T>
void writeMultiFrameTiff(const std::string &path,
                         int width, int height, int n_frames,
                         uint16_t compression, uint32_t rows_per_strip,
                         uint16_t predictor = PREDICTOR_NONE,
                         bool mismatch_second_frame = false) {
	TIFF *tif = TIFFOpen(path.c_str(), "w");
	if (!tif) {
		std::fprintf(stderr, "Cannot open %s for writing\n", path.c_str());
		std::exit(2);
	}
	const uint16_t bps = static_cast<uint16_t>(sizeof(T) * 8);
	const uint16_t sfmt = std::is_signed_v<T> ? SAMPLEFORMAT_INT : SAMPLEFORMAT_UINT;

	for (int f = 0; f < n_frames; ++f) {
		const int fw = (mismatch_second_frame && f == 1) ? (width - 2) : width;
		TIFFSetField(tif, TIFFTAG_IMAGEWIDTH, static_cast<uint32_t>(fw));
		TIFFSetField(tif, TIFFTAG_IMAGELENGTH, static_cast<uint32_t>(height));
		TIFFSetField(tif, TIFFTAG_SAMPLESPERPIXEL, static_cast<uint16_t>(1));
		TIFFSetField(tif, TIFFTAG_BITSPERSAMPLE, bps);
		TIFFSetField(tif, TIFFTAG_SAMPLEFORMAT, sfmt);
		TIFFSetField(tif, TIFFTAG_PLANARCONFIG, static_cast<uint16_t>(PLANARCONFIG_CONTIG));
		TIFFSetField(tif, TIFFTAG_PHOTOMETRIC, static_cast<uint16_t>(PHOTOMETRIC_MINISBLACK));
		TIFFSetField(tif, TIFFTAG_COMPRESSION, compression);
		if (predictor != PREDICTOR_NONE)
			TIFFSetField(tif, TIFFTAG_PREDICTOR, predictor);
		TIFFSetField(tif, TIFFTAG_ROWSPERSTRIP, rows_per_strip);

		std::vector<T> row(static_cast<size_t>(fw));
		for (int y = 0; y < height; ++y) {
			for (int x = 0; x < fw; ++x) {
				const uint32_t v = static_cast<uint32_t>((f * 97 + y * 13 + x * 5 + ((x ^ y) & 31)) &
				                                         (sizeof(T) == 2 ? 0xFFFFu : 0xFFu));
				row[static_cast<size_t>(x)] = static_cast<T>(v);
			}
			if (TIFFWriteScanline(tif, row.data(), static_cast<uint32_t>(y), 0) < 0) {
				TIFFClose(tif);
				std::fprintf(stderr, "TIFFWriteScanline failed on %s\n", path.c_str());
				std::exit(2);
			}
		}
		if (!TIFFWriteDirectory(tif)) {
			TIFFClose(tif);
			std::fprintf(stderr, "TIFFWriteDirectory failed on %s\n", path.c_str());
			std::exit(2);
		}
	}
	TIFFClose(tif);
}

template <typename T>
bool compareFramesExact(const std::vector<Image<T> > &a, const std::vector<Image<T> > &b) {
	if (a.size() != b.size()) return false;
	for (size_t i = 0; i < a.size(); ++i) {
		if (XSIZE(a[i]()) != XSIZE(b[i]()) || YSIZE(a[i]()) != YSIZE(b[i]())) return false;
		const size_t bytes = static_cast<size_t>(XSIZE(a[i]())) * YSIZE(a[i]()) * sizeof(T);
		if (std::memcmp(a[i]().data, b[i]().data, bytes) != 0) return false;
	}
	return true;
}

template <typename T>
void verifyExactCodec(const std::string &path, int w, int h,
                      const std::vector<int> &frames,
                      bool expect_fast,
                      const std::string &label) {
	std::vector<Image<T> > ref(frames.size());
	for (size_t i = 0; i < frames.size(); ++i)
		ref[i].read(path, true, frames[i], false, true);

	mc_prefetch::SleepingThreadPool pool(7);
	auto exec = [&](int n, const std::function<void(int)> &fn) { return pool.runTeam(n, fn); };

	for (int threads : {1, 4, 7}) {
		std::vector<Image<T> > fast_omp(frames.size());
		const bool ok_omp = mc_tiff::readTiffMovieFrames(path, frames, w, h, fast_omp, threads, nullptr);
		check(ok_omp == expect_fast, label + " (omp t=" + std::to_string(threads) + ") return=" + (expect_fast ? "true" : "false"));
		if (expect_fast && ok_omp)
			check(compareFramesExact(ref, fast_omp), label + " (omp t=" + std::to_string(threads) + ") bit-exact");

		std::vector<Image<T> > fast_pool(frames.size());
		const bool ok_pool = mc_tiff::readTiffMovieFrames(path, frames, w, h, fast_pool, threads, exec);
		check(ok_pool == expect_fast, label + " (pool t=" + std::to_string(threads) + ") return=" + (expect_fast ? "true" : "false"));
		if (expect_fast && ok_pool)
			check(compareFramesExact(ref, fast_pool), label + " (pool t=" + std::to_string(threads) + ") bit-exact");
	}
}

void corruptFirstStripInPlace(const std::string &path) {
	TIFF *tif = TIFFOpen(path.c_str(), "r");
	if (!tif) std::exit(2);
	int err = 0;
	const uint64_t off = TIFFGetStrileOffsetWithErr(tif, 0, &err);
	const tmsize_t sz = TIFFRawStripSize(tif, 0);
	TIFFClose(tif);
	if (err || sz <= 4) std::exit(2);

	std::fstream fs(path, std::ios::in | std::ios::out | std::ios::binary);
	fs.seekg(static_cast<std::streamoff>(off + static_cast<uint64_t>(sz) / 2));
	char b = 0;
	fs.read(&b, 1);
	b = static_cast<char>(b ^ 0xFF);
	fs.seekp(static_cast<std::streamoff>(off + static_cast<uint64_t>(sz) / 2));
	fs.write(&b, 1);
	fs.close();
}

void truncateFileInPlace(const std::string &path, size_t keep_fraction_num, size_t keep_fraction_den) {
	const auto sz = std::filesystem::file_size(path);
	std::filesystem::resize_file(path, (sz * keep_fraction_num) / keep_fraction_den);
}

} // namespace

int main(int argc, char **argv) {
	namespace fs = std::filesystem;
	const fs::path workdir = (argc > 1)
		? fs::path(argv[1])
		: (fs::temp_directory_path() / "mc_test_tiff_movie_reader");
	std::error_code ec;
	fs::remove_all(workdir, ec);
	fs::create_directories(workdir);

	const int W = 130, H = 96, N = 5;
	const std::vector<int> all_frames = {0, 1, 2, 3, 4};
	const std::vector<int> sub_frames = {1, 3, 4};

#ifdef MOTIONCORR_HAVE_LIBDEFLATE
	const bool expect_deflate = true;
#else
	const bool expect_deflate = false;
#endif

	// 1. Deflate uint16 (1 row/strip and 8 rows/strip)
	{
		const std::string p1 = (workdir / "deflate_u16_rps1.tif").string();
		writeMultiFrameTiff<unsigned short>(p1, W, H, N, COMPRESSION_ADOBE_DEFLATE, 1);
		verifyExactCodec<unsigned short>(p1, W, H, all_frames, expect_deflate, "deflate u16 rps=1");
		verifyExactCodec<unsigned short>(p1, W, H, sub_frames, expect_deflate, "deflate u16 rps=1 subset");
		verifyExactCodec<float>(p1, W, H, all_frames, expect_deflate, "deflate u16 -> float");

		const std::string p8 = (workdir / "deflate_u16_rps8.tif").string();
		writeMultiFrameTiff<unsigned short>(p8, W, H, N, COMPRESSION_ADOBE_DEFLATE, 8);
		verifyExactCodec<unsigned short>(p8, W, H, all_frames, expect_deflate, "deflate u16 rps=8");
	}

	// 2. Deflate uint8
	{
		const std::string p = (workdir / "deflate_u8.tif").string();
		writeMultiFrameTiff<unsigned char>(p, W, H, N, COMPRESSION_ADOBE_DEFLATE, 4);
		verifyExactCodec<unsigned char>(p, W, H, all_frames, expect_deflate, "deflate u8 rps=4");
	}

	// 3. LZW uint8 (always enabled via TiffLzwFast)
	{
		const std::string p = (workdir / "lzw_u8.tif").string();
		writeMultiFrameTiff<unsigned char>(p, W, H, N, COMPRESSION_LZW, 4);
		verifyExactCodec<unsigned char>(p, W, H, all_frames, true, "lzw u8 rps=4");
		verifyExactCodec<float>(p, W, H, sub_frames, true, "lzw u8 -> float subset");
	}

	// 4. Uncompressed uint16
	{
		const std::string p = (workdir / "raw_u16.tif").string();
		writeMultiFrameTiff<unsigned short>(p, W, H, N, COMPRESSION_NONE, 8);
		verifyExactCodec<unsigned short>(p, W, H, all_frames, true, "uncompressed u16");
	}

	// 5. Negative controls: malformed / corrupt / truncated / unsupported predictor / mismatch
	{
		const std::string p_bad_def = (workdir / "corrupt_deflate.tif").string();
		writeMultiFrameTiff<unsigned short>(p_bad_def, W, H, N, COMPRESSION_ADOBE_DEFLATE, 4);
		corruptFirstStripInPlace(p_bad_def);
		std::vector<Image<unsigned short> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_bad_def, all_frames, W, H, out, 4),
		      "corrupt deflate strip refused (returns false)");
	}
	{
		const std::string p_trunc_def = (workdir / "trunc_deflate.tif").string();
		writeMultiFrameTiff<unsigned short>(p_trunc_def, W, H, N, COMPRESSION_ADOBE_DEFLATE, 1);
		truncateFileInPlace(p_trunc_def, 1, 2);
		std::vector<Image<unsigned short> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_trunc_def, all_frames, W, H, out, 4),
		      "truncated deflate TIFF refused (returns false)");
	}
	{
		const std::string p_bad_lzw = (workdir / "corrupt_lzw.tif").string();
		writeMultiFrameTiff<unsigned char>(p_bad_lzw, W, H, N, COMPRESSION_LZW, 4);
		corruptFirstStripInPlace(p_bad_lzw);
		std::vector<Image<unsigned char> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_bad_lzw, all_frames, W, H, out, 4),
		      "corrupt LZW strip refused (returns false)");
	}
	{
		const std::string p_trunc_lzw = (workdir / "trunc_lzw.tif").string();
		writeMultiFrameTiff<unsigned char>(p_trunc_lzw, W, H, N, COMPRESSION_LZW, 4);
		truncateFileInPlace(p_trunc_lzw, 1, 2);
		std::vector<Image<unsigned char> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_trunc_lzw, all_frames, W, H, out, 4),
		      "truncated LZW TIFF refused (returns false)");
	}
	{
		const std::string p_pred = (workdir / "predictor_deflate.tif").string();
		writeMultiFrameTiff<unsigned short>(p_pred, W, H, N, COMPRESSION_ADOBE_DEFLATE, 4, PREDICTOR_HORIZONTAL);
		std::vector<Image<unsigned short> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_pred, all_frames, W, H, out, 4),
		      "horizontal predictor refused (falls back to LibTIFF)");
	}
	{
		const std::string p_mm = (workdir / "mismatch_geom.tif").string();
		writeMultiFrameTiff<unsigned short>(p_mm, W, H, N, COMPRESSION_NONE, 4, PREDICTOR_NONE, true);
		std::vector<Image<unsigned short> > out(all_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_mm, all_frames, W, H, out, 4),
		      "mismatched frame geometry refused");
	}
	{
		const std::string p_oob = (workdir / "oob_frame.tif").string();
		writeMultiFrameTiff<unsigned short>(p_oob, W, H, 3, COMPRESSION_NONE, 4);
		std::vector<int> bad_frames = {0, 1, 5};
		std::vector<Image<unsigned short> > out(bad_frames.size());
		check(!mc_tiff::readTiffMovieFrames(p_oob, bad_frames, W, H, out, 4),
		      "out-of-range frame index refused");
	}

	fs::remove_all(workdir, ec);
	std::printf("\n%s (%d failures)\n", g_failures ? "FAILED" : "PASSED", g_failures);
	return g_failures ? 1 : 0;
}
