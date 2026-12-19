// SPDX-License-Identifier: GPL-2.0-or-later
/***************************************************************************
 *
 * Single-open, strip-parallel TIFF movie reader for MotionCorr.
 *
 * Opens a multi-frame TIFF once via a single read-only mmap, walks its IFD
 * chain once in O(N) to validate tags and collect per-strip byte spans, and
 * decodes strips across all requested frames in parallel into the Y-flipped
 * destination frames.
 *
 * Supported codecs on this fast path (native byte order, non-tiled,
 * contiguous, 1 sample/pixel, no predictor, MSB-to-LSB, non-4bit-packed):
 *   - Deflate / Adobe-Deflate (8-bit or 16-bit) via libdeflate when enabled
 *   - LZW (8-bit, TiffLzwFast-eligible) via TiffLzwFast::decodeStripWithTable
 *   - Uncompressed (8-bit or 16-bit)
 *
 * Any unsupported tag, layout, or corrupt/truncated strip causes the function
 * to return false cleanly so the caller falls back unconditionally to LibTIFF's
 * Image<T>::read() with its original diagnostics and error handling.
 *
 ***************************************************************************/
#ifndef MOTIONCORR_TIFF_MOVIE_READER_H_
#define MOTIONCORR_TIFF_MOVIE_READER_H_

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <functional>
#include <sys/mman.h>
#include <sys/stat.h>
#include <type_traits>
#include <unistd.h>
#include <vector>
#include <tiffio.h>

#ifdef MOTIONCORR_HAVE_LIBDEFLATE
#include <libdeflate.h>
#endif

#include "src/filename.h"
#include "src/image.h"
#include "src/tiff_lzw_fast.h"

namespace mc_tiff {

namespace detail {

struct ScopedFd {
	int fd = -1;
	explicit ScopedFd(int f) : fd(f) {}
	~ScopedFd() { if (fd >= 0) ::close(fd); }
	ScopedFd(const ScopedFd &) = delete;
	ScopedFd &operator=(const ScopedFd &) = delete;
};

struct ScopedMmap {
	const uint8_t *base = nullptr;
	size_t size = 0;
	ScopedMmap() = default;
	~ScopedMmap() {
		if (base != nullptr && size > 0)
			::munmap(const_cast<uint8_t *>(base), size);
	}
	ScopedMmap(const ScopedMmap &) = delete;
	ScopedMmap &operator=(const ScopedMmap &) = delete;
};

struct MemTiffHandle {
	const uint8_t *buf = nullptr;
	toff_t size = 0;
	toff_t pos = 0;
};

inline tsize_t memReadProc(thandle_t handle, tdata_t data, tsize_t size) {
	MemTiffHandle *h = reinterpret_cast<MemTiffHandle *>(handle);
	if (size <= 0 || h->pos >= h->size) return 0;
	toff_t avail = h->size - h->pos;
	tsize_t n = (static_cast<toff_t>(size) <= avail) ? size : static_cast<tsize_t>(avail);
	std::memcpy(data, h->buf + h->pos, static_cast<size_t>(n));
	h->pos += n;
	return n;
}

inline tsize_t memWriteProc(thandle_t, tdata_t, tsize_t) { return 0; }

inline toff_t memSeekProc(thandle_t handle, toff_t off, int whence) {
	MemTiffHandle *h = reinterpret_cast<MemTiffHandle *>(handle);
	toff_t next = 0;
	if (whence == SEEK_SET) next = off;
	else if (whence == SEEK_CUR) next = h->pos + off;
	else if (whence == SEEK_END) next = h->size + off;
	else return static_cast<toff_t>(-1);
	if (next > h->size) return static_cast<toff_t>(-1);
	h->pos = next;
	return next;
}

inline int memCloseProc(thandle_t) { return 0; }
inline toff_t memSizeProc(thandle_t handle) { return reinterpret_cast<MemTiffHandle *>(handle)->size; }
inline int memMapProc(thandle_t handle, tdata_t *base, toff_t *size) {
	MemTiffHandle *h = reinterpret_cast<MemTiffHandle *>(handle);
	*base = const_cast<uint8_t *>(h->buf);
	*size = h->size;
	return 1;
}
inline void memUnmapProc(thandle_t, tdata_t, toff_t) {}

inline bool isPacked4BitGeometry(uint16_t bitsPerSample, uint32_t width, uint32_t length) {
	return bitsPerSample == 8 && (
		(width == 5760 && length == 8184)  || (width == 8184  && length == 5760) ||
		(width == 4092 && length == 11520) || (width == 11520 && length == 4092) ||
		(width == 3710 && length == 7676)  || (width == 7676  && length == 3710) ||
		(width == 3838 && length == 7420)  || (width == 7420  && length == 3838));
}

enum class StripCodec : uint8_t {
	None = 0,
	Deflate = 1,
	Lzw = 2
};

struct FramePlan {
	int out_index = 0;
	uint32_t rows_per_strip = 0;
	uint32_t n_strips = 0;
	size_t strip_begin = 0;
	StripCodec codec = StripCodec::None;
};

struct StripSpan {
	uint64_t offset = 0;
	uint32_t raw_size = 0;
};

struct StripTask {
	int out_index = 0;
	uint32_t strip_begin = 0;
	uint32_t strip_end = 0;
	uint32_t rows_per_strip = 0;
	size_t span_base = 0;
	StripCodec codec = StripCodec::None;
};

template <typename T>
inline bool sampleTypeMatchesExact(uint16_t bits, uint16_t fmt) {
	if constexpr (std::is_same_v<T, unsigned short>)
		return bits == 16 && fmt == SAMPLEFORMAT_UINT;
	else if constexpr (std::is_same_v<T, unsigned char>)
		return bits == 8 && fmt == SAMPLEFORMAT_UINT;
	else if constexpr (std::is_same_v<T, short>)
		return bits == 16 && fmt == SAMPLEFORMAT_INT;
	else if constexpr (std::is_same_v<T, signed char>)
		return bits == 8 && fmt == SAMPLEFORMAT_INT;
	else if constexpr (std::is_same_v<T, float>)
		return bits == 32 && fmt == SAMPLEFORMAT_IEEEFP;
	else
		return false;
}

template <typename T>
inline bool sampleTypeSupported(uint16_t bits, uint16_t fmt) {
	if (sampleTypeMatchesExact<T>(bits, fmt)) return true;
	if constexpr (std::is_same_v<T, float>) {
		return (bits == 8  && (fmt == SAMPLEFORMAT_UINT || fmt == SAMPLEFORMAT_INT)) ||
		       (bits == 16 && (fmt == SAMPLEFORMAT_UINT || fmt == SAMPLEFORMAT_INT));
	}
	return false;
}

template <typename T>
inline void writeDecodedRow(const uint8_t *src, T *dst, size_t nx, uint16_t bits, uint16_t fmt) {
	if (sampleTypeMatchesExact<T>(bits, fmt)) {
		std::memcpy(dst, src, nx * sizeof(T));
		return;
	}
	if constexpr (std::is_same_v<T, float>) {
		if (bits == 16 && fmt == SAMPLEFORMAT_UINT) {
			const uint16_t *p = reinterpret_cast<const uint16_t *>(src);
			for (size_t x = 0; x < nx; ++x) dst[x] = static_cast<float>(p[x]);
		} else if (bits == 16 && fmt == SAMPLEFORMAT_INT) {
			const int16_t *p = reinterpret_cast<const int16_t *>(src);
			for (size_t x = 0; x < nx; ++x) dst[x] = static_cast<float>(p[x]);
		} else if (bits == 8 && fmt == SAMPLEFORMAT_UINT) {
			for (size_t x = 0; x < nx; ++x) dst[x] = static_cast<float>(src[x]);
		} else if (bits == 8 && fmt == SAMPLEFORMAT_INT) {
			const int8_t *p = reinterpret_cast<const int8_t *>(src);
			for (size_t x = 0; x < nx; ++x) dst[x] = static_cast<float>(p[x]);
		}
	}
}

inline bool resolveTiffPath(const FileName &fn_mic, std::string &path_out) {
	FileName ext = fn_mic.getFileFormat();
	if (!ext.contains("tif")) return false;
	long int dump = 0;
	FileName fileName;
	fn_mic.decompose(dump, fileName);
	if (dump > 0) return false;
	fileName = fileName.removeFileFormat();
	if (fileName.find_first_of("%") != std::string::npos) return false;
	path_out = fileName;
	return !path_out.empty();
}

} // namespace detail

// Run parallel work using either a caller-supplied executor (e.g. a sleeping
// thread pool without OpenMP spin) or OpenMP when executor is empty.
using TeamExecutor = std::function<bool(int n_threads, const std::function<void(int)> &fn)>;

// Decode all requested frames of a TIFF movie into out_frames[0..frames.size()-1].
// Returns true iff every requested frame was decoded cleanly and verified;
// returns false without throwing on any unsupported layout or corrupt/truncated
// input so the caller can fall back to the original LibTIFF reader.
template <typename T>
bool readTiffMovieFrames(
	const FileName &fn_mic,
	const std::vector<int> &frames,
	int expected_nx,
	int expected_ny,
	std::vector<Image<T> > &out_frames,
	int n_threads,
	const TeamExecutor &executor = nullptr
) {
	if (frames.empty() || expected_nx <= 0 || expected_ny <= 0) return false;
	if (out_frames.size() != frames.size()) return false;

	std::string path;
	if (!detail::resolveTiffPath(fn_mic, path)) return false;

	detail::ScopedFd fd(::open(path.c_str(), O_RDONLY));
	if (fd.fd < 0) return false;

	struct stat st{};
	if (::fstat(fd.fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0)
		return false;
	const size_t file_size = static_cast<size_t>(st.st_size);

	void *mapped = ::mmap(nullptr, file_size, PROT_READ, MAP_PRIVATE, fd.fd, 0);
	if (mapped == MAP_FAILED) return false;
	detail::ScopedMmap mmap_guard;
	mmap_guard.base = static_cast<const uint8_t *>(mapped);
	mmap_guard.size = file_size;
	(void)::madvise(mapped, file_size, MADV_SEQUENTIAL);

	// Build a lookup from 0-based TIFF directory index -> output frame indices.
	int max_req_dir = -1;
	for (int f : frames) {
		if (f < 0) return false;
		if (f > max_req_dir) max_req_dir = f;
	}
	std::vector<std::vector<int> > dir_to_outs(static_cast<size_t>(max_req_dir + 1));
	for (size_t i = 0; i < frames.size(); ++i)
		dir_to_outs[static_cast<size_t>(frames[i])].push_back(static_cast<int>(i));

	// Pass A: single-handle O(N) IFD scan over the in-memory mmap.
	detail::MemTiffHandle mem_handle{mmap_guard.base, static_cast<toff_t>(file_size), 0};
	TiffErrorContext err_ctx;
	TiffErrorScope err_scope(&err_ctx);
#if !defined(MOTIONCORR_USE_TIFF_EXTR)
	initTiffErrorHandlersOnce();
#endif
	TIFF *tif = nullptr;
#if defined(MOTIONCORR_USE_TIFF_EXTR)
	TIFFOpenOptions *opts = TIFFOpenOptionsAlloc();
	if (!opts) return false;
	TIFFOpenOptionsSetErrorHandlerExtR(opts, motioncorr_tiff_error_ext_r, &err_ctx);
	tif = TIFFClientOpenExt(path.c_str(), "r", reinterpret_cast<thandle_t>(&mem_handle),
	                        detail::memReadProc, detail::memWriteProc, detail::memSeekProc,
	                        detail::memCloseProc, detail::memSizeProc, detail::memMapProc,
	                        detail::memUnmapProc, opts);
	TIFFOpenOptionsFree(opts);
#else
	tif = TIFFClientOpen(path.c_str(), "r", reinterpret_cast<thandle_t>(&mem_handle),
	                     detail::memReadProc, detail::memWriteProc, detail::memSeekProc,
	                     detail::memCloseProc, detail::memSizeProc, detail::memMapProc,
	                     detail::memUnmapProc);
#endif
	if (!tif || err_ctx.has_error) {
		if (tif) TIFFClose(tif);
		return false;
	}
	struct ScopedTiff {
		TIFF *t = nullptr;
		~ScopedTiff() { if (t) TIFFClose(t); }
	} tiff_guard{tif};

	if (TIFFIsByteSwapped(tif)) return false;

	uint32_t base_w = 0, base_h = 0;
	uint16_t base_bits = 0, base_fmt = SAMPLEFORMAT_UINT;
	std::vector<detail::FramePlan> plans;
	plans.reserve(frames.size());
	std::vector<detail::StripSpan> spans;

	int dir_idx = 0;
	size_t matched_frames = 0;
	bool scan_ok = true;
	for (;;) {
		if (err_ctx.has_error) { scan_ok = false; break; }
		const bool is_first = (dir_idx == 0);
		const bool wanted = (dir_idx <= max_req_dir && !dir_to_outs[static_cast<size_t>(dir_idx)].empty());
		if (is_first || wanted) {
			uint32_t w = 0, h = 0;
			uint16_t bits = 0, fmt = SAMPLEFORMAT_UINT;
			if (TIFFGetField(tif, TIFFTAG_IMAGEWIDTH, &w) != 1 ||
			    TIFFGetField(tif, TIFFTAG_IMAGELENGTH, &h) != 1) {
				scan_ok = false; break;
			}
			TIFFGetFieldDefaulted(tif, TIFFTAG_BITSPERSAMPLE, &bits);
			TIFFGetFieldDefaulted(tif, TIFFTAG_SAMPLEFORMAT, &fmt);
			if (detail::isPacked4BitGeometry(bits, w, h)) { scan_ok = false; break; }
			if (is_first) {
				base_w = w; base_h = h; base_bits = bits; base_fmt = fmt;
				if (static_cast<int>(base_w) != expected_nx || static_cast<int>(base_h) != expected_ny) {
					scan_ok = false; break;
				}
				if (!detail::sampleTypeSupported<T>(base_bits, base_fmt)) {
					scan_ok = false; break;
				}
			} else if (w != base_w || h != base_h || bits != base_bits || fmt != base_fmt) {
				scan_ok = false; break;
			}
		}

		if (wanted) {
			if (TIFFIsTiled(tif)) { scan_ok = false; break; }
			uint16_t comp = COMPRESSION_NONE;
			uint16_t predictor = PREDICTOR_NONE;
			uint16_t fill_order = FILLORDER_MSB2LSB;
			uint16_t spp = 1;
			uint16_t planar = PLANARCONFIG_CONTIG;
			uint32_t rps = 0;
			TIFFGetFieldDefaulted(tif, TIFFTAG_COMPRESSION, &comp);
			if (comp != COMPRESSION_NONE)
				TIFFGetFieldDefaulted(tif, TIFFTAG_PREDICTOR, &predictor);
			TIFFGetFieldDefaulted(tif, TIFFTAG_FILLORDER, &fill_order);
			TIFFGetFieldDefaulted(tif, TIFFTAG_SAMPLESPERPIXEL, &spp);
			TIFFGetFieldDefaulted(tif, TIFFTAG_PLANARCONFIG, &planar);
			TIFFGetFieldDefaulted(tif, TIFFTAG_ROWSPERSTRIP, &rps);

			if (predictor != PREDICTOR_NONE || fill_order != FILLORDER_MSB2LSB ||
			    spp != 1 || planar != PLANARCONFIG_CONTIG || rps == 0) {
				scan_ok = false; break;
			}
			const uint32_t eff_rps = (rps > base_h) ? base_h : rps;
			const size_t row_bytes = static_cast<size_t>(base_w) * (base_bits / 8u);
			const tmsize_t scanline = TIFFScanlineSize(tif);
			const tsize_t strip_size = TIFFStripSize(tif);
			const tstrip_t n_strips = TIFFNumberOfStrips(tif);
			if (scanline <= 0 || static_cast<size_t>(scanline) != row_bytes ||
			    strip_size <= 0 || n_strips == 0) {
				scan_ok = false; break;
			}
			const uint64_t expected_strips = (static_cast<uint64_t>(base_h) + eff_rps - 1ULL) / eff_rps;
			if (static_cast<uint64_t>(n_strips) != expected_strips ||
			    static_cast<uint64_t>(eff_rps) * row_bytes != static_cast<uint64_t>(strip_size)) {
				scan_ok = false; break;
			}

			detail::StripCodec codec = detail::StripCodec::None;
			if (comp == COMPRESSION_NONE) {
				codec = detail::StripCodec::None;
			} else if (comp == COMPRESSION_LZW) {
				const auto spec = TiffLzwFast::probeFrame(
					tif, base_w, base_h, base_bits, false, row_bytes, strip_size, n_strips);
				if (!spec.eligible) { scan_ok = false; break; }
				codec = detail::StripCodec::Lzw;
			}
#ifdef MOTIONCORR_HAVE_LIBDEFLATE
			else if (comp == COMPRESSION_DEFLATE || comp == COMPRESSION_ADOBE_DEFLATE) {
				if (base_bits != 8 && base_bits != 16) { scan_ok = false; break; }
				codec = detail::StripCodec::Deflate;
			}
#endif
			else {
				scan_ok = false; break;
			}

			const size_t span_start = spans.size();
			spans.reserve(span_start + static_cast<size_t>(n_strips));
			for (tstrip_t s = 0; s < n_strips; ++s) {
				int off_err = 0;
				const uint64_t off = TIFFGetStrileOffsetWithErr(tif, static_cast<uint32_t>(s), &off_err);
				const tmsize_t rsz = TIFFRawStripSize(tif, s);
				if (off_err || rsz <= 0 || static_cast<uint64_t>(rsz) > 0xFFFFFFFFULL ||
				    off > file_size || static_cast<uint64_t>(rsz) > file_size - off) {
					scan_ok = false; break;
				}
				if (codec == detail::StripCodec::Lzw) {
					const size_t rows_here = std::min<size_t>(eff_rps, static_cast<size_t>(base_h) - static_cast<size_t>(s) * eff_rps);
					const uint64_t exp_b = static_cast<uint64_t>(rows_here) * row_bytes;
					const uint64_t max_raw = exp_b * 2ULL + 4096ULL;
					const uint64_t raw_cap = (max_raw < TiffLzwFast::kMaxFastStripBytes) ? max_raw : TiffLzwFast::kMaxFastStripBytes;
					if (exp_b > TiffLzwFast::kMaxFastStripBytes || static_cast<uint64_t>(rsz) > raw_cap) {
						scan_ok = false; break;
					}
				}
				spans.push_back({off, static_cast<uint32_t>(rsz)});
			}
			if (!scan_ok || err_ctx.has_error) { scan_ok = false; break; }

			for (int out_idx : dir_to_outs[static_cast<size_t>(dir_idx)]) {
				plans.push_back({out_idx, eff_rps, static_cast<uint32_t>(n_strips), span_start, codec});
				++matched_frames;
			}
		}

		if (TIFFLastDirectory(tif)) break;
		err_ctx.clear();
		if (TIFFReadDirectory(tif) != 1) {
			if (err_ctx.has_error) scan_ok = false;
			break;
		}
		++dir_idx;
	}

	if (!scan_ok || err_ctx.has_error || matched_frames != frames.size())
		return false;

	// Done with LibTIFF; release its handle before parallel strip decode.
	TIFFClose(tiff_guard.t);
	tiff_guard.t = nullptr;

	// Ensure every destination frame has allocated backing storage (preserving
	// any pre-bound NativeMovieStaging or pinned slot via coreAllocateReuse()).
	for (size_t i = 0; i < out_frames.size(); ++i) {
		MultidimArray<T> &a = out_frames[i]();
		a.setDimensions(expected_nx, expected_ny, 1, 1);
		a.coreAllocateReuse();
		if (a.data == nullptr) return false;
	}

	// Partition strips into balanced chunks across all frames so thread counts
	// that do not divide n_frames (e.g. 16 threads on 24 frames) stay balanced.
	const size_t row_bytes = static_cast<size_t>(base_w) * (base_bits / 8u);
	const bool exact_type = detail::sampleTypeMatchesExact<T>(base_bits, base_fmt);
	constexpr uint32_t kStripsPerChunk = 64u;
	std::vector<detail::StripTask> tasks;
	tasks.reserve(plans.size() * 64u);
	for (const detail::FramePlan &fp : plans) {
		for (uint32_t s = 0; s < fp.n_strips; s += kStripsPerChunk) {
			const uint32_t e = std::min<uint32_t>(fp.n_strips, s + kStripsPerChunk);
			tasks.push_back({fp.out_index, s, e, fp.rows_per_strip, fp.strip_begin, fp.codec});
		}
	}

	const int workers = std::max(1, std::min<int>(n_threads, static_cast<int>(tasks.size())));
	std::atomic<size_t> next_task(0);
	std::atomic<bool> failed(false);

	auto worker_fn = [&](int) {
#ifdef MOTIONCORR_HAVE_LIBDEFLATE
		struct ScopedDecomp {
			libdeflate_decompressor *d = nullptr;
			~ScopedDecomp() { if (d) libdeflate_free_decompressor(d); }
		} decomp;
#endif
		TiffLzwFast::Workspace lzw_ws;
		std::vector<uint8_t> strip_scratch;

		for (;;) {
			if (failed.load(std::memory_order_relaxed)) return;
			const size_t tidx = next_task.fetch_add(1, std::memory_order_relaxed);
			if (tidx >= tasks.size()) return;

			const detail::StripTask &task = tasks[tidx];
			T *frame_dst = out_frames[static_cast<size_t>(task.out_index)]().data;
			const size_t nx = static_cast<size_t>(expected_nx);
			const size_t ny = static_cast<size_t>(expected_ny);

			for (uint32_t s = task.strip_begin; s < task.strip_end; ++s) {
				const size_t first_row = static_cast<size_t>(s) * task.rows_per_strip;
				const size_t n_rows = std::min<size_t>(task.rows_per_strip, ny - first_row);
				const size_t expected_bytes = n_rows * row_bytes;
				const detail::StripSpan sp = spans[task.span_base + s];
				const uint8_t *src_raw = mmap_guard.base + sp.offset;

				if (task.codec == detail::StripCodec::None) {
					if (sp.raw_size != expected_bytes) {
						failed.store(true, std::memory_order_relaxed);
						return;
					}
					for (size_t r = 0; r < n_rows; ++r) {
						const size_t dest_row = ny - 1 - (first_row + r);
						detail::writeDecodedRow<T>(src_raw + r * row_bytes,
						                           frame_dst + dest_row * nx,
						                           nx, base_bits, base_fmt);
					}
				} else if (task.codec == detail::StripCodec::Lzw) {
					const size_t raw_sz = sp.raw_size;
					if (lzw_ws.raw_buf.size() < raw_sz + TiffLzwFast::kInputSlackBytes)
						lzw_ws.raw_buf.resize(raw_sz + TiffLzwFast::kInputSlackBytes);
					std::memcpy(lzw_ws.raw_buf.data(), src_raw, raw_sz);
					std::memset(lzw_ws.raw_buf.data() + raw_sz, 0, TiffLzwFast::kInputSlackBytes);
					lzw_ws.ensureOutput(expected_bytes);
					const bool ok = TiffLzwFast::decodeStripWithTable(
						lzw_ws.raw_buf.data(), raw_sz, lzw_ws.dec_buf.data(),
						expected_bytes, lzw_ws.ensureTable16());
					if (!ok) {
						failed.store(true, std::memory_order_relaxed);
						return;
					}
					const uint8_t *dec = lzw_ws.dec_buf.data() + TiffLzwFast::kLiteralPrefixBytes;
					for (size_t r = 0; r < n_rows; ++r) {
						const size_t dest_row = ny - 1 - (first_row + r);
						detail::writeDecodedRow<T>(dec + r * row_bytes,
						                           frame_dst + dest_row * nx,
						                           nx, base_bits, base_fmt);
					}
				}
#ifdef MOTIONCORR_HAVE_LIBDEFLATE
				else if (task.codec == detail::StripCodec::Deflate) {
					if (!decomp.d) {
						decomp.d = libdeflate_alloc_decompressor();
						if (!decomp.d) {
							failed.store(true, std::memory_order_relaxed);
							return;
						}
					}
					size_t actual_out = 0;
					if (exact_type && n_rows == 1) {
						const size_t dest_row = ny - 1 - first_row;
						const enum libdeflate_result res = libdeflate_zlib_decompress(
							decomp.d, src_raw, sp.raw_size,
							frame_dst + dest_row * nx, expected_bytes, &actual_out);
						if (res != LIBDEFLATE_SUCCESS || actual_out != expected_bytes) {
							failed.store(true, std::memory_order_relaxed);
							return;
						}
					} else {
						if (strip_scratch.size() < expected_bytes)
							strip_scratch.resize(expected_bytes);
						const enum libdeflate_result res = libdeflate_zlib_decompress(
							decomp.d, src_raw, sp.raw_size,
							strip_scratch.data(), expected_bytes, &actual_out);
						if (res != LIBDEFLATE_SUCCESS || actual_out != expected_bytes) {
							failed.store(true, std::memory_order_relaxed);
							return;
						}
						for (size_t r = 0; r < n_rows; ++r) {
							const size_t dest_row = ny - 1 - (first_row + r);
							detail::writeDecodedRow<T>(strip_scratch.data() + r * row_bytes,
							                           frame_dst + dest_row * nx,
							                           nx, base_bits, base_fmt);
						}
					}
				}
#endif
			}
		}
	};

	if (workers == 1) {
		worker_fn(0);
	} else if (executor) {
		if (!executor(workers, worker_fn)) return false;
	} else {
		#pragma omp parallel num_threads(workers)
		{
			worker_fn(0);
		}
	}

	return !failed.load(std::memory_order_relaxed);
}

} // namespace mc_tiff

#endif // MOTIONCORR_TIFF_MOVIE_READER_H_
