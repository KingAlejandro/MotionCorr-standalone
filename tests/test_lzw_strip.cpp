// SPDX-License-Identifier: GPL-2.0-or-later
// Exercise the decoder directly so a silent fallback cannot satisfy this test.
#include "../src/tiff_lzw_fast.h"
#include <algorithm>
#include <cstdio>
#include <memory>
#include <random>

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
    const bool ok = check(argv[1], 11520, PREDICTOR_NONE, true) &&
                    check(argv[1], 11520, PREDICTOR_HORIZONTAL, false) &&
                    check(argv[1], 32768, PREDICTOR_NONE, false);
    std::remove(argv[1]);
    return ok ? 0 : 1;
}
