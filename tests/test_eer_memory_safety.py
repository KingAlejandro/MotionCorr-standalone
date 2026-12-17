#!/usr/bin/env python3
"""Generated EER/header regressions for #221; no external data or TIFF writer needed."""
import argparse
from collections import Counter
from pathlib import Path
import random
import struct
import sys
import subprocess
import tempfile


STAR_HEADER = """# version 30001

data_optics

loop_
_rlnOpticsGroupName #1
_rlnOpticsGroup #2
_rlnMicrographOriginalPixelSize #3
_rlnVoltage #4
_rlnSphericalAberration #5
_rlnAmplitudeContrast #6
opticsGroup1 1 1.0 300.0 2.7 0.1

# version 30001

data_movies

loop_
_rlnMicrographMovieName #1
_rlnOpticsGroup #2
"""


def encode(compression, width, electrons):
    """Independent scalar LSB-first encoder; skip codes omit symbols only in 7-bit."""
    rle, sym = (8, 4) if compression == 65000 else (7, 2 if compression == 65002 else 4)
    bits = []
    def put(v, n):
        bits.extend((v >> b) & 1 for b in range(n))
    def code(p, s):
        put(p, rle)
        if rle == 8 or p != 127:
            put(s, sym)
    prev = 0
    for pos, symbol in electrons:
        gap = pos - prev
        while gap >= (1 << rle) - 1:
            code((1 << rle) - 1, 0)
            gap -= (1 << rle) - 1
        code(gap, symbol ^ (10 if sym == 4 else 3))
        prev = pos + 1
    gap = width * width - prev
    while gap > (1 << rle) - 1:
        code((1 << rle) - 1, 0)
        gap -= (1 << rle) - 1
    code(gap, 0)
    return bytes(sum(bits[k + b] << b for b in range(min(8, len(bits) - k)))
                 for k in range(0, len(bits), 8))


def decode(compression, data, total=None):
    """Scalar decoder: electrons and bits consumed, up to the run that reaches total.

    The terminal symbol is never consumed. With total None every code starting in
    data is parsed, and a trailing partial code reads zeros."""
    rle, sym = (8, 4) if compression == 65000 else (7, 2 if compression == 65002 else 4)
    bits = [(byte >> b) & 1 for byte in data for b in range(8)]
    def take(i, n):
        return sum(bits[i + b] << b for b in range(n) if i + b < len(bits))
    electrons, pos, i = [], 0, 0
    while i < len(bits):
        p = take(i, rle)
        i += rle
        pos += p
        if total is not None and pos >= total:
            break
        if rle == 8 or p != (1 << rle) - 1:
            s = take(i, sym)
            i += sym
        if p != (1 << rle) - 1:
            electrons.append((pos, s ^ (10 if sym == 4 else 3)))
            pos += 1
    return electrons, i


def write_eer(path, compression, strips, width=4096, omit=(), counts=None, offsets=None):
    # BigTIFF, one raw strip per IFD, with IFDs before the strips.
    tags = [256, 257, 258, 259, 273, 277, 278, 279]
    if compression == 65002:
        tags += [65007, 65008, 65009]
    tags = [t for t in tags if t not in omit]
    size = 16 + 20 * len(tags)
    offset = 16 + len(strips) * size
    out = bytearray(struct.pack('<2sHHHQ', b'II', 43, 8, 0, 16))
    for i, strip in enumerate(strips):
        values = {256: width, 257: width, 258: 8, 259: compression,
                  273: offset if offsets is None else offsets[i], 277: 1, 278: width,
                  279: len(strip) if counts is None else counts[i], 65007: 7, 65008: 1, 65009: 1}
        out += struct.pack('<Q', len(tags))
        for tag in tags:
            kind = 16 if tag in (273, 279) else 4 if tag in (256, 257, 278) else 3
            out += struct.pack('<HHQQ', tag, kind, 1, values[tag])
        out += struct.pack('<Q', 16 + (i + 1) * size if i + 1 < len(strips) else 0)
        offset += len(strip)
    path.write_bytes(out + b''.join(strips))


def run(cmd, cwd, expected=0):
    p = subprocess.run([str(x) for x in cmd], cwd=cwd, capture_output=True, text=True, timeout=90)
    log = p.stdout + p.stderr
    assert p.returncode == expected, (cmd, p.returncode, log[-6000:])
    assert not any(x in log for x in ('AddressSanitizer', 'runtime error:', 'LeakSanitizer')), log
    return log


def expected_image(width, up, groups, electrons):
    size = width // 2 if up == -1 else width << (up - 1)
    out = bytearray(struct.pack('<qqq', size, size, len(groups)))
    for group in groups:
        pixels = Counter()
        for f in group:
            for pos, sym in electrons[f]:
                x, y = pos % width, pos // width
                if up == -1:
                    x, y = x >> 1, y >> 1
                elif up == 2:
                    if width == 4096:
                        x, y = 2*x + ((sym & 2) >> 1), 2*y + ((sym & 8) >> 3)
                    else:
                        x, y = 2*x + (sym & 1), 2*y + (sym >> 1)
                pixels[y * size + x] += 1
        out += struct.pack('<q', len(pixels))
        for pos, count in sorted(pixels.items()):
            out += struct.pack('<qf', pos, count)
    return bytes(out)


def main():
    if not __debug__:
        raise RuntimeError("EerMemorySafety requires Python assertions enabled")
    ap = argparse.ArgumentParser()
    ap.add_argument('--binary', type=Path, required=True)
    ap.add_argument('--helper', type=Path, required=True)
    ap.add_argument('--skip-helper', action='store_true')
    args = ap.parse_args()
    binary, helper = args.binary.resolve(), args.helper.resolve()
    with tempfile.TemporaryDirectory(prefix='eer-safety-') as td:
        root = Path(td)
        if not args.skip_helper:
            run([helper, 'integer_to_string'], root)
        for comp in (() if args.skip_helper else (65000, 65001, 65002)):
            width = 2048 if comp == 65002 else 4096
            electrons = [[(0, 0), (131 + i, i % (4 if comp == 65002 else 16)),
                          (width*width - 1, 3 if comp == 65002 else 15)] for i in range(3)]
            strips = [encode(comp, width, e) for e in electrons]
            movie = root / f'valid-{comp}.eer'
            write_eer(movie, comp, strips, width)
            for up in ((1, 2) if comp == 65002 else (-1, 1, 2)):
                for grouping in (1, 3):
                    dest = root / 'render.bin'
                    log = run([helper, 'render_eer_groups', movie, dest, up, grouping, 2], root)
                    assert 'This frame is skipped' not in log, log
                    groups = [list(range(g, g + grouping)) for g in range(0, 3, grouping)]
                    assert dest.read_bytes() == expected_image(width, up, groups, electrons)
            if comp == 65001:
                # Dense bursts straddle both 128 KiB band sizes. Include a
                # complete terminal run and a damaged last fraction so replay
                # must discard contributions already made by the whole group.
                positions = [p for edge in (32768, 65536, width * width - 1024)
                             for p in range(edge - 700, edge + 700, 3)]
                burst = [(p, p % 16) for p in positions]
                raw = encode(comp, width, burst)
                for last, expected, skipped in ((raw, burst, 0), (raw[:-16], [], 1)):
                    write_eer(root/'bands.eer', comp, [raw, raw, last], width)
                    for mode in ('render_eer_groups', 'render_eer_groups_u16'):
                        log = run([helper, mode, 'bands.eer', 'render.bin', 1, 3, 2], root)
                        assert log.count('This frame is skipped') == skipped, log
                        if sys.byteorder == 'little':
                            assert log.count('native EER group') == 1 - skipped, log
                        assert (root/'render.bin').read_bytes() == expected_image(
                            width, 1, [[0, 1, 2]], [burst, burst, expected])
            # A short first fraction must never borrow bits from its neighbour.
            # Grouping 3 tests a corrupt fraction after a larger vector as well.
            for where in (0, 1, 2):
                bad = strips.copy()
                bad[where] = bytes(1 if comp == 65000 else 3)
                write_eer(root / 'short.eer', comp, bad, width)
                for grouping in (1, 3):
                    log = run([helper, 'render_eer_groups', 'short.eer', 'render.bin', 1, grouping, 2], root)
                    assert 'This frame is skipped' in log, log
                    filtered = [e if i != where else [] for i, e in enumerate(electrons)]
                    groups = [list(range(g, g + grouping)) for g in range(0, 3, grouping)]
                    assert (root/'render.bin').read_bytes() == expected_image(width, 1, groups, filtered)
            write_eer(root/'zero.eer', comp, [bytes(len(s)) for s in strips], width)
            log = run([helper, 'render_eer_groups', 'zero.eer', 'render.bin', 1, 3, 2], root)
            assert 'This frame is skipped' in log
            assert (root/'render.bin').read_bytes() == expected_image(width, 1, [[0, 1, 2]], [[], [], []])
            # Truncated last strip and (for 65000) all mod-3 remainders (0, 1, 2) before total_pixels.
            for trim in (3, 4, 5, 10):
                if len(strips[-1]) > trim:
                    trunc_strips = [strips[0], strips[1], strips[2][:-trim]]
                    write_eer(root/'trunc-strip.eer', comp, trunc_strips, width)
                    log = run([helper, 'render_eer_groups', 'trunc-strip.eer', 'render.bin', 1, 3, 2], root)
                    assert 'This frame is skipped' in log, log
                    assert (root/'render.bin').read_bytes() == expected_image(
                        width, 1, [[0, 1, 2]], [electrons[0], electrons[1], []])
            # A fraction cut k bytes short must be skipped even when the next fraction is
            # a valid stream whose first k bytes are exactly the missing tail (#231 P2-1).
            rng = random.Random(comp)
            nsym = 4 if comp == 65002 else 16
            picks = [(p, rng.randrange(nsym)) for p in sorted(rng.sample(range(width*width), 2000))]
            while True:
                whole = encode(comp, width, picks)
                decoded, used = decode(comp, whole, width*width)
                assert decoded == picks
                # The last byte must hold a consumed bit, or a cut may remove only
                # the unread terminal symbol and padding.
                if used > 8 * (len(whole) - 1):
                    break
                picks.pop()
            for k in range(1, 7):
                after = decode(comp, whole[-k:])[0]
                neighbour = encode(comp, width, after)
                assert neighbour[:k] == whole[-k:], (comp, k)
                write_eer(root/'borrow.eer', comp, [strips[0], whole[:-k], neighbour], width)
                log = run([helper, 'render_eer_groups', 'borrow.eer', 'render.bin', 1, 1, 2], root)
                assert log.count('This frame is skipped') == 1 and ' frame 2. ' in log, (comp, k, log)
                assert (root/'render.bin').read_bytes() == expected_image(
                    width, 1, [[0], [1], [2]], [electrons[0], [], after]), (comp, k)

        # D6 corrupt fraction (short 3-byte first strip) in a full motioncorr batch
        # must skip-and-warn without heap OOB write, and complete both movies.
        width = 2048
        strip = encode(65002, width, [(100, 0), (10000, 3), (100000, 1)])
        write_eer(root/'healthy.eer', 65002, [strip]*12, width)
        write_eer(root/'short-batch.eer', 65002, [bytes(3)] + [strip]*11, width)
        out_d6 = root/'out-d6'
        (root/'movies.star').write_text(STAR_HEADER + 'short-batch.eer 1\nhealthy.eer 1\n')
        log = run([binary, '--i', 'movies.star', '--o', str(out_d6)+'/', '--use_own',
                   '--eer_grouping', 4, '--j', 2, '--bin_factor', 8, '--angpix', 1,
                   '--skip_report_pdf'], root, expected=0)
        assert 'This frame is skipped' in log, log
        assert (out_d6/'short-batch.mrc').is_file() and (out_d6/'healthy.mrc').is_file(), log
        assert (out_d6/'corrected_micrographs.star').is_file(), log

        # The actual runner must continue after container/header failure, publish
        # the healthy second movie, and withhold joint completion STAR (#205).
        damaged = []
        for tag in (256, 257, 259, 273, 65007, 65008):
            path = root/f'missing-{tag}.eer'
            write_eer(path, 65002, [strip]*12, width, omit=(tag,))
            damaged.append(path)
        for name, counts, offsets in [('oversized', [1 << 63]*12, None),
                                      ('past-eof', None, [1 << 40]*12),
                                      ('zero-count', [0]*12, None)]:
            path = root/f'{name}.eer'
            write_eer(path, 65002, [strip]*12, width, counts=counts, offsets=offsets)
            damaged.append(path)
        path = root/'truncated.eer'
        write_eer(path, 65002, [strip]*12, width)
        path.write_bytes(path.read_bytes()[:-100])
        damaged.append(path)
        for n in (0, 1, 16, 23, 24, 31):
            path = root/f'legacy-{n}.eer'
            path.write_bytes(bytes(n))
            damaged.append(path)
        for words in (-1, 0, 1, 1 << 62):
            path = root/f'legacy-words-{words}.eer'
            payload = (bytes(8) if words == 1 else b'') + struct.pack('<q', words) + b'ThermoFisherECComprOK000'
            path.write_bytes(payload)
            damaged.append(path)
        for field in (0, 3):
            head = bytearray(1024)
            struct.pack_into('<4i', head, 0, 64, 64, 3, 2)
            struct.pack_into('<i', head, field*4, -(1 << 31))
            path = root/f'int-min-{field}.mrcs'
            path.write_bytes(head)
            damaged.append(path)
            head_be = bytearray(1024)
            struct.pack_into('>4i', head_be, 0, 64, 64, 3, 2)
            struct.pack_into('>i', head_be, field*4, -(1 << 31))
            path_be = root/f'int-min-be-{field}.mrcs'
            path_be.write_bytes(head_be)
            damaged.append(path_be)
        # Positive dimensions whose product overflows long (#231 P3-1). nx stays at
        # SWAPTRIG so the byte-order test reads each header in its own order.
        for order in '<>':
            head = bytearray(1024)
            struct.pack_into(order + '4i', head, 0, 65535, (1 << 31) - 1, (1 << 31) - 1, 2)
            path = root/f'dim-overflow-{"le" if order == "<" else "be"}.mrcs'
            path.write_bytes(head)
            damaged.append(path)
        for i, path in enumerate(damaged):
            out = root/f'out-{i}'
            (root/'movies.star').write_text(STAR_HEADER + f'{path.name} 1\nhealthy.eer 1\n')
            log = run([binary, '--i', 'movies.star', '--o', str(out)+'/', '--use_own',
                       '--eer_grouping', 4, '--j', 2, '--bin_factor', 8, '--angpix', 1,
                       '--skip_report_pdf'], root, expected=1)
            assert f'Motion correction failed for 1 movie(s): {path.name}.' in log, log
            if path.name.startswith('dim-overflow'):
                assert f'readMRC: invalid dimensions in header of image {path.name}' in log, log
            assert (out/'healthy.star').is_file() and (out/'healthy.mrc').is_file(), log
            assert not (out/'corrected_micrographs.star').exists(), log
            bad_products = [p.name for p in out.glob(path.stem + '.*') if p.suffix != '.log']
            assert not bad_products, bad_products

        # 2K 65000/65001 with --eer_upsampling -1 must fail in read() on the
        # serial thread without leaking parallel RelionError backtrace buffers.
        strip_2k = encode(65000, 2048, [(100, 0), (10000, 3)])
        strip_4k = encode(65001, 4096, [(100, 0), (10000, 3)])
        write_eer(root/'bad-2k-up-1.eer', 65000, [strip_2k]*12, 2048)
        write_eer(root/'healthy-4k.eer', 65001, [strip_4k]*12, 4096)
        out_2k = root/'out-2k-up-1'
        (root/'movies.star').write_text(STAR_HEADER + 'bad-2k-up-1.eer 1\nhealthy-4k.eer 1\n')
        log = run([binary, '--i', 'movies.star', '--o', str(out_2k)+'/', '--use_own',
                   '--eer_grouping', 4, '--eer_upsampling', -1, '--j', 2, '--bin_factor', 8,
                   '--angpix', 1, '--skip_report_pdf'], root, expected=1)
        assert 'Invalid EER upsamle for 2K images.' in log, log
        assert (out_2k/'healthy-4k.star').is_file() and (out_2k/'healthy-4k.mrc').is_file(), log
        assert not (out_2k/'corrected_micrographs.star').exists(), log
    print('PASS EerMemorySafety: scalar valid identity, isolated corrupt fractions, clean per-movie failures')


if __name__ == '__main__':
    main()
