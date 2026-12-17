// SPDX-License-Identifier: GPL-2.0-or-later
// Exercise the decoder directly so a silent fallback cannot satisfy this test.
#include "../src/tiff_lzw_fast.h"
#include <algorithm>
#include <cstdio>
#include <memory>
#include <random>

// Independent MSB-first code packing, including TIFF early width changes.
static std::vector<uint8_t> pack(const std::vector<unsigned> &codes)
{
    std::vector<uint8_t> bytes;
    unsigned bits = 0, width = 9, literals = 0;
    for (unsigned code : codes) {
        for (unsigned i = width; i; --i) {
            if (bits % 8 == 0) bytes.push_back(0);
            bytes.back() |= ((code >> (i - 1)) & 1) << (7 - bits++ % 8);
        }
        if (code == 256) { width = 9; literals = 0; }
        else if (++literals + 257 == (1u << width) - 1 && width < 12) ++width;
    }
    return bytes;
}

static bool malformed()
{
    TiffLzwFast::Workspace ws;
    auto accepts = [&](std::vector<uint8_t> bytes, size_t expected) {
        const size_t size = bytes.size();
        bytes.resize(size + TiffLzwFast::kInputSlackBytes);
        ws.ensureOutput(expected);
        return TiffLzwFast::decodeStripWithTable(bytes.data(), size, ws.dec_buf.data(),
                                                expected, ws.ensureTable16());
    };
    auto valid = pack({256, 65, 66, 257});
    if (!accepts(valid, 2) || accepts(valid, 1) || accepts(valid, 3)) return false;
    for (size_t n = 1; n < valid.size(); ++n)
        if (accepts(std::vector<uint8_t>(valid.begin(), valid.begin() + n), 2)) return false;
    if (accepts(pack({256, 65, 66}), 2) || accepts(pack({256, 65, 259, 257}), 3) ||
        accepts({0, 0x83, 8, 9, 8}, 2)) return false;
    // Reach the last available dictionary slot, then try one extra literal.
    std::vector<unsigned> codes(3839, 65);
    codes.insert(codes.begin(), 256);
    codes.push_back(257);
    if (!accepts(pack(codes), 3839)) return false;
    codes.insert(codes.end() - 1, 65);
    return !accepts(pack(codes), 3840);
}

static bool check(const char *path, unsigned width, unsigned predictor, bool eligible)
{
    constexpr unsigned height = 5, rows = 2;
    std::vector<uint8_t> pixels(width * height);
    std::mt19937 random(719);
    // First strip stresses repeated strings, second crosses code widths and
    // dictionary resets, and the last is a partial strip.
    for (size_t i = width * rows; i < pixels.size(); ++i)
        pixels[i] = static_cast<uint8_t>(random());

    std::unique_ptr<TIFF, decltype(&TIFFClose)> file(TIFFOpen(path, "w"), TIFFClose);
    if (!file) return false;
    TIFF *t = file.get();
    if (!TIFFSetField(t, TIFFTAG_IMAGEWIDTH, width) ||
        !TIFFSetField(t, TIFFTAG_IMAGELENGTH, height) ||
        !TIFFSetField(t, TIFFTAG_BITSPERSAMPLE, 8) ||
        !TIFFSetField(t, TIFFTAG_SAMPLESPERPIXEL, 1) ||
        !TIFFSetField(t, TIFFTAG_ROWSPERSTRIP, rows) ||
        !TIFFSetField(t, TIFFTAG_PHOTOMETRIC, PHOTOMETRIC_MINISBLACK) ||
        !TIFFSetField(t, TIFFTAG_COMPRESSION, COMPRESSION_LZW) ||
        !TIFFSetField(t, TIFFTAG_PREDICTOR, predictor))
        return false;
    auto copy = pixels; // LibTIFF may apply the predictor in place.
    for (unsigned y = 0; y < height; ++y)
        if (TIFFWriteScanline(t, copy.data() + y * width, y, 0) < 0) return false;
    file.reset();
    file.reset(TIFFOpen(path, "r"));
    t = file.get();
    if (!t) return false;
    const auto spec = TiffLzwFast::probeFrame(t, width, height, 8, false, width,
                                               TIFFStripSize(t), TIFFNumberOfStrips(t));
    if (spec.eligible != eligible) return false;
    if (!eligible) return true;
    TiffLzwFast::Workspace ws;
    for (unsigned y = 0; y < height; y += rows) {
        const size_t count = width * std::min(rows, height - y);
        const auto decoded = TiffLzwFast::readAndDecodeStrip(t, y / rows, count, ws);
        if (!decoded || std::memcmp(decoded, pixels.data() + y * width, count)) return false;
        if (TiffLzwFast::readAndDecodeStrip(t, y / rows, count - 1, ws)) return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    if (argc != 2) return 1;
    const bool ok = malformed() && check(argv[1], 11520, PREDICTOR_NONE, true) &&
                    check(argv[1], 11520, PREDICTOR_HORIZONTAL, false) &&
                    check(argv[1], 32768, PREDICTOR_NONE, false);
    std::remove(argv[1]);
    return ok ? 0 : 1;
}
