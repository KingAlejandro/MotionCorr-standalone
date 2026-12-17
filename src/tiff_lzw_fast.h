// SPDX-License-Identifier: GPL-2.0-or-later
/***************************************************************************
 *
 * Fast, bounds-checked TIFF 6.0 LZW strip decoder for MotionCorr.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU General Public License for more details.
 *
 * Scope: 8-bit samples, strips up to 65,279 bytes, no predictor,
 * MSB-to-LSB, single-sample-per-pixel, contiguous, non-tiled LZW strips.
 * Any unsupported layout, non-canonical bitstream, or I/O/bounds anomaly
 * returns failure so readTIFF() falls back unconditionally to LibTIFF's
 * TIFFReadEncodedStrip() with its original diagnostics and refusal behavior.
 ***************************************************************************/

#ifndef MOTIONCORR_TIFF_LZW_FAST_H
#define MOTIONCORR_TIFF_LZW_FAST_H
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>
#include <tiffio.h>

struct TiffLzwFast
{
	enum : uint32_t {
		kCodeClear = 256u,
		kCodeEoi   = 257u,
		kFirstCode = 258u,
		kTableSize = 4096u
	};

	enum : size_t {
		kLiteralPrefixBytes = 256u,
		kOutputSlackBytes   = 32u,
		kInputSlackBytes    = 16u,
		kMaxOff16Bytes      = 65535u - kLiteralPrefixBytes
	};

	enum : uint64_t {
		kMaxFastStripBytes = kMaxOff16Bytes
	};

	struct Entry16 {
		using OffsetType = uint16_t;
		uint16_t off;
		uint16_t len;
	};

	struct FrameSpec {
		bool eligible = false;
		uint32_t rows_per_strip = 0;
	};

	struct Workspace {
		std::vector<uint8_t> raw_buf;
		std::vector<uint8_t> dec_buf;
		std::vector<Entry16> table16;

		void ensureOutput(size_t expected_bytes) {
			const size_t need = kLiteralPrefixBytes + expected_bytes + kOutputSlackBytes;
			if (dec_buf.size() < need) {
				const bool first = dec_buf.empty();
				dec_buf.resize(need, 0);
				if (first) {
					for (uint32_t c = 0; c < 256u; ++c)
						dec_buf[c] = static_cast<uint8_t>(c);
				}
			}
		}

		Entry16* ensureTable16() {
			if (table16.empty()) {
				table16.resize(kTableSize);
				for (uint32_t c = 0; c < 256u; ++c) {
					table16[c].off = static_cast<uint16_t>(c);
					table16[c].len = 1u;
				}
			}
			return table16.data();
		}


	};

	static inline bool likely(bool x) noexcept {
#if defined(__GNUC__) || defined(__clang__)
		return __builtin_expect(x, 1);
#else
		return x;
#endif
	}

	static inline bool unlikely(bool x) noexcept {
#if defined(__GNUC__) || defined(__clang__)
		return __builtin_expect(x, 0);
#else
		return x;
#endif
	}

	static inline uint64_t loadBe64(const uint8_t* p) noexcept {
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__ && \
    (defined(__GNUC__) || defined(__clang__))
		uint64_t w;
		std::memcpy(&w, p, sizeof(w));
		return __builtin_bswap64(w);
#elif defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
		uint64_t w;
		std::memcpy(&w, p, sizeof(w));
		return w;
#else
		return (static_cast<uint64_t>(p[0]) << 56) |
		       (static_cast<uint64_t>(p[1]) << 48) |
		       (static_cast<uint64_t>(p[2]) << 40) |
		       (static_cast<uint64_t>(p[3]) << 32) |
		       (static_cast<uint64_t>(p[4]) << 24) |
		       (static_cast<uint64_t>(p[5]) << 16) |
		       (static_cast<uint64_t>(p[6]) << 8)  |
		       static_cast<uint64_t>(p[7]);
#endif
	}

	// Copy len >= 1 bytes from src to dst using 16-byte register transfers.
	// Preconditions:
	//   - src + len <= dst (disjoint over the true [0..len) ranges).
	//   - Both src and dst lie inside dec_buf, which has >= kOutputSlackBytes
	//     (32) initialized slack bytes past out_end, and dst + len <= out_end.
	//   - Staging through local Block16 avoids overlapping-memcpy UB when
	//     dst - src < 16.
	static inline void copyString16(uint8_t* dst, const uint8_t* src, size_t len) noexcept {
		struct Block16 { uint64_t a, b; };
		Block16 tmp;
		std::memcpy(&tmp, src, sizeof(tmp));
		std::memcpy(dst, &tmp, sizeof(tmp));
		if (unlikely(len > 16u)) {
			size_t copied = 16u;
			do {
				std::memcpy(&tmp, src + copied, sizeof(tmp));
				std::memcpy(dst + copied, &tmp, sizeof(tmp));
				copied += 16u;
			} while (copied < len);
		}
	}

	// Positively enumerate the exact TIFF directory properties handled by the
	// fast LZW path. Any unsupported tag, predictor, fill order, endianness, or
	// geometry mismatch leaves eligible == false so LibTIFF runs untouched.
	static FrameSpec probeFrame(TIFF* ftiff,
	                            uint32_t width,
	                            uint32_t length,
	                            uint16_t bitsPerSample,
	                            bool packed_4bit,
	                            size_t row_bytes,
	                            tsize_t stripSize,
	                            tstrip_t numberOfStrips)
	{
		FrameSpec spec;
		if (bitsPerSample != 8 || packed_4bit || width == 0 || length == 0 || row_bytes == 0 ||
		    stripSize <= 0 || numberOfStrips == 0)
			return spec;

		if (static_cast<uint64_t>(stripSize) > kMaxFastStripBytes)
			return spec;

		if (TIFFIsTiled(ftiff))
			return spec;

		uint16_t compression = 0;
		if (TIFFGetField(ftiff, TIFFTAG_COMPRESSION, &compression) != 1 ||
		    compression != COMPRESSION_LZW)
			return spec;

		uint16_t predictor = PREDICTOR_NONE;
		TIFFGetFieldDefaulted(ftiff, TIFFTAG_PREDICTOR, &predictor);
		if (predictor != PREDICTOR_NONE)
			return spec;

		uint16_t fillOrder = FILLORDER_MSB2LSB;
		TIFFGetFieldDefaulted(ftiff, TIFFTAG_FILLORDER, &fillOrder);
		if (fillOrder != FILLORDER_MSB2LSB)
			return spec;

		uint16_t samplesPerPixel = 1;
		TIFFGetFieldDefaulted(ftiff, TIFFTAG_SAMPLESPERPIXEL, &samplesPerPixel);
		if (samplesPerPixel != 1)
			return spec;

		uint16_t planarConfig = PLANARCONFIG_CONTIG;
		TIFFGetFieldDefaulted(ftiff, TIFFTAG_PLANARCONFIG, &planarConfig);
		if (planarConfig != PLANARCONFIG_CONTIG)
			return spec;

		uint32_t rowsPerStrip = 0;
		TIFFGetFieldDefaulted(ftiff, TIFFTAG_ROWSPERSTRIP, &rowsPerStrip);
		if (rowsPerStrip == 0)
			return spec;
		const uint32_t eff_rps = (rowsPerStrip > length) ? length : rowsPerStrip;

		const tmsize_t scanline_size = TIFFScanlineSize(ftiff);
		if (scanline_size <= 0 || static_cast<size_t>(scanline_size) != row_bytes)
			return spec;

		const uint64_t expected_strips =
			(static_cast<uint64_t>(length) + eff_rps - 1ULL) / eff_rps;
		if (static_cast<uint64_t>(numberOfStrips) != expected_strips)
			return spec;

		if (static_cast<uint64_t>(eff_rps) > kMaxFastStripBytes / row_bytes ||
		    static_cast<uint64_t>(eff_rps) * row_bytes != static_cast<uint64_t>(stripSize))
			return spec;

		spec.eligible = true;
		spec.rows_per_strip = eff_rps;
		return spec;
	}

	// Decode one canonical TIFF 6.0 MSB-first early-change LZW strip.
	//
	// Preconditions:
	//   - in_start has at least raw_size + kInputSlackBytes readable bytes with
	//     zero padding in [raw_size .. raw_size + kInputSlackBytes).
	//   - buf has at least kLiteralPrefixBytes + expected_bytes + kOutputSlackBytes
	//     initialized bytes, with buf[0..255] == 0..255.
	//   - table has kTableSize entries with table[0..255] == {c, 1}.
	//   - kLiteralPrefixBytes + expected_bytes fits in Entry16::OffsetType.
	static bool decodeStripWithTable(const uint8_t* in_start,
	                                 size_t raw_size,
	                                 uint8_t* buf,
	                                 size_t expected_bytes,
	                                 Entry16* table) noexcept
	{
		using OffsetType = Entry16::OffsetType;

		if (raw_size == 0 || expected_bytes == 0)
			return false;
		if (raw_size > static_cast<size_t>(-1) / 8u)
			return false;

		const uint8_t* in_ptr = in_start;
		const uint8_t* const in_end = in_start + raw_size;
		const size_t total_bits = raw_size * 8u;
		uint64_t bitbuf = 0;
		int bits_left = 0;

		auto readCode = [&](int width, int shift, uint32_t& out_code) noexcept -> bool {
			if (bits_left < width) {
				if (unlikely(in_ptr > in_end))
					return false;
				const uint64_t w = loadBe64(in_ptr);
				bitbuf |= (w >> 16) << (16 - bits_left);
				in_ptr += 6;
				bits_left += 48;
			}
			out_code = static_cast<uint32_t>(bitbuf >> shift);
			bitbuf <<= width;
			bits_left -= width;
			return true;
		};

		auto bitsConsumedValid = [&]() noexcept -> bool {
			const size_t loaded_bits = static_cast<size_t>(in_ptr - in_start) * 8u;
			return loaded_bits >= static_cast<size_t>(bits_left) &&
			       (loaded_bits - static_cast<size_t>(bits_left)) <= total_bits;
		};

		size_t out_pos = kLiteralPrefixBytes;
		const size_t out_end = kLiteralPrefixBytes + expected_bytes;

		// Canonical TIFF 6.0 LZW strips begin with an MSB-first 9-bit CLEAR code
		// (256). Old-style LSB-first or non-canonical streams fall back to LibTIFF.
		uint32_t code = 0;
		if (!readCode(9, 55, code) || code != kCodeClear)
			return false;

		int nbits = 9;
		int rshift = 55;
		uint32_t next_code = kFirstCode;
		uint32_t max_code = 511u;
		size_t prev_start = kLiteralPrefixBytes;
		size_t prev_len = 0;

		for (;;) {
			// Post-CLEAR reset: skip any consecutive CLEARs and emit first literal.
			nbits = 9;
			rshift = 55;
			next_code = kFirstCode;
			max_code = 511u;

			do {
				if (unlikely(!readCode(9, 55, code)))
					return false;
			} while (code == kCodeClear);

			if (code == kCodeEoi)
				return (out_pos == out_end) && bitsConsumedValid();
			if (unlikely(code >= 256u))
				return false;
			if (unlikely(out_pos >= out_end))
				return false;

			buf[out_pos] = static_cast<uint8_t>(code);
			prev_start = out_pos;
			prev_len = 1u;
			out_pos += 1u;
			if (unlikely(out_pos == out_end))
				break;

			for (;;) {
				if (bits_left < nbits) {
					if (unlikely(in_ptr > in_end))
						return false;
					const uint64_t w = loadBe64(in_ptr);
					bitbuf |= (w >> 16) << (16 - bits_left);
					in_ptr += 6;
					bits_left += 48;
				}
				code = static_cast<uint32_t>(bitbuf >> rshift);
				bitbuf <<= nbits;
				bits_left -= nbits;

				// Unified hot path for literals (0..255) and existing dictionary
				// entries (258..next_code-1): avoids branch mispredictions between
				// literals and dictionary hits and copies strings directly from
				// earlier contiguous output bytes.
				if (likely(code < next_code && (code & ~1u) != kCodeClear)) {
					const Entry16 e = table[code];
					const size_t len = e.len;
					if (unlikely(out_pos + len > out_end))
						return false;

					copyString16(buf + out_pos, buf + e.off, len);

					if (unlikely(next_code >= kTableSize))
						return false;
					table[next_code].off = static_cast<OffsetType>(prev_start);
					table[next_code].len = static_cast<uint16_t>(prev_len + 1u);
					next_code++;
					if (unlikely(next_code == max_code)) {
						nbits++;
						rshift--;
						max_code = (nbits < 12) ? ((1u << nbits) - 1u) : 4097u;
					}

					prev_start = out_pos;
					prev_len = len;
					out_pos += len;
					if (unlikely(out_pos == out_end))
						goto check_eoi;
					continue;
				}

				if (code == kCodeClear)
					break;

				if (code == kCodeEoi)
					return (out_pos == out_end) && bitsConsumedValid();

				// KwKwK special case: string(old_code) + first_byte(old_code).
				if (likely(code == next_code && next_code < kTableSize)) {
					const size_t new_len = prev_len + 1u;
					if (unlikely(out_pos + new_len > out_end))
						return false;

					copyString16(buf + out_pos, buf + prev_start, prev_len);
					buf[out_pos + prev_len] = buf[prev_start];

					table[next_code].off = static_cast<OffsetType>(out_pos);
					table[next_code].len = static_cast<uint16_t>(new_len);
					next_code++;
					if (unlikely(next_code == max_code)) {
						nbits++;
						rshift--;
						max_code = (nbits < 12) ? ((1u << nbits) - 1u) : 4097u;
					}

					prev_start = out_pos;
					prev_len = new_len;
					out_pos += new_len;
					if (unlikely(out_pos == out_end))
						goto check_eoi;
					continue;
				}

				return false;
			}
		}

	check_eoi:
		// Exact byte count reached: require canonical EOI termination (allowing a
		// CLEAR code emitted right before EOI when the table hit its clear point
		// on the last symbol).
		for (;;) {
			if (unlikely(!readCode(nbits, rshift, code)))
				return false;
			if (code == kCodeEoi)
				return bitsConsumedValid();
			if (code == kCodeClear) {
				nbits = 9;
				rshift = 55;
				continue;
			}
			return false;
		}
	}

	static uint8_t* readAndDecodeStrip(TIFF* ftiff,
	                                   tstrip_t strip,
	                                   size_t expected_bytes,
	                                   Workspace& ws)
	{
		if (expected_bytes == 0 || static_cast<uint64_t>(expected_bytes) > kMaxFastStripBytes)
			return nullptr;

		const tmsize_t raw_size = TIFFRawStripSize(ftiff, strip);
		if (raw_size <= 0)
			return nullptr;

		const uint64_t raw_u64 = static_cast<uint64_t>(raw_size);
		// Worst-case valid LZW expansion is ~1.5x; cap generously so corrupt
		// StripByteCounts cannot trigger huge scratch allocations.
		const uint64_t max_raw = static_cast<uint64_t>(expected_bytes) * 2ULL + 4096ULL;
		const uint64_t raw_cap = (max_raw < kMaxFastStripBytes) ? max_raw : kMaxFastStripBytes;
		if (raw_u64 > raw_cap)
			return nullptr;

		const size_t raw_sz = static_cast<size_t>(raw_u64);
		if (ws.raw_buf.size() < raw_sz + kInputSlackBytes)
			ws.raw_buf.resize(raw_sz + kInputSlackBytes);

		const tmsize_t got = TIFFReadRawStrip(ftiff, strip, ws.raw_buf.data(), raw_size);
		if (got != raw_size)
			return nullptr;

		std::memset(ws.raw_buf.data() + raw_sz, 0, kInputSlackBytes);
		ws.ensureOutput(expected_bytes);

		const bool ok = decodeStripWithTable(ws.raw_buf.data(), raw_sz, ws.dec_buf.data(),
		                                     expected_bytes, ws.ensureTable16());
		return ok ? (ws.dec_buf.data() + kLiteralPrefixBytes) : nullptr;
	}
};

#endif
