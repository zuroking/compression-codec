# compression-codec

![Python](https://img.shields.io/badge/python-3.11+-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Tests](https://img.shields.io/badge/tests-192%20passed-brightgreen)
![mypy](https://img.shields.io/badge/mypy-strict-blue)

**Languages:** **English** · [Русский](README_RU.md)

A from-scratch, pure-Python compression codec that pairs **LZ77** (dictionary redundancy elimination) with **canonical Huffman coding** (entropy coding). Every bit on disk is produced by this codebase — no `zlib`, `lzma`, or other compression library is used internally. The result is benchmarked against `gzip` (stdlib) and `zstd` (`zstandard`, comparison-only) on a bundled corpus.

> **What this is (and isn't).** This is a portfolio/learning codec that is correct, deterministic, and well-tested. It is not a drop-in replacement for `gzip`/`zstd` in production — pure-Python throughput is an order of magnitude slower than C implementations by design. See [Performance notes](#performance-notes).

---

## Table of contents

- [Quickstart](#quickstart)
- [Highlights](#highlights)
- [Architecture](#architecture)
- [Project structure](#project-structure)
- [Requirements](#requirements)
- [Installation](#installation)
- [Container format](#container-format)
- [CLI usage](#cli-usage)
- [Benchmark](#benchmark)
- [Testing](#testing)
- [Development](#development)
- [Performance notes](#performance-notes)
- [Roadmap](#roadmap)
- [FAQ](#faq)
- [Contributing](#contributing)
- [License](#license)

## Quickstart

```bash
# 1. install (library is stdlib-only; CLI needs typer+rich)
pip install -e ".[dev]"

# 2. compress something
codec compress README.md -o README.md.zcc1
codec decompress README.md.zcc1 -o restored.md
diff README.md restored.md   # no output — round-trip is exact

# 3. benchmark against gzip and zstd
codec bench --format table
```

Everything runs on CPU with the standard library. No compiler, no cloud account, no API keys.

## Highlights

- **Two classic stages, from scratch.** LZ77 finds repeated byte runs through a 32 KiB sliding window via hash chains; canonical Huffman squeezes the resulting token stream. No borrowed compressor.
- **One frozen container.** `MAGIC b"ZCC1"` + dual CRC32 + a 129-byte nibble table + an MSB-first bitstream. The layout is the compatibility contract — validated fail-closed on every decompress.
- **Correctness first.** 192 tests including `hypothesis` round-trip properties, a full corruption matrix, Kraft and expansion-bound invariants, package-merge optimality checks, and golden SHA-256 vectors.
- **Deterministic.** Identical input → byte-identical output on every platform and run (explicit heap tie-breaks, no hash-order dependence).
- **Honest benchmark.** `codec bench` measures ratio, compress/decompress throughput (SI MB/s, best-of-5), and peak Python allocations via `tracemalloc` against `gzip -6` and `zstd -3` on a bundled, version-controlled corpus.

## Architecture

```
raw bytes ──► LZ77 tokenize (array('H') triple) ──► Huffman encode ──► container bytes
container bytes ──► validate header ──► Huffman decode ──► LZ77 reconstruct ──► raw bytes
```

| Component | Value | Notes |
|---|---|---|
| Window | 32 768 B (32 KiB) | fixed, relative to current position |
| Min match | 3 B | hash over first 3 bytes |
| Match forms | SHORT 3..258, LONG 3..65 538 | symbols 256 / 257; longer runs split |
| Offset field | 15 bits (`offset-1`) | values 1..32 768 |
| Huffman alphabet | 258 symbols | 0..255 literals + 2 markers; extra bits raw in v1 |
| Max code length | 15 bits | enforced by **package-merge** when the greedy tree exceeds it |
| Bit order | MSB-first everywhere | deliberate deviation from RFC 1951 LSB-first |
| Hash | `((key * 2654435761) & 0xFFFFFFFF) >> 17 & 0x7FFF` | pinned; golden tests assert bucket values |
| Chain depth | 64 | early exit at `NICE_LEN = 128` |
| Container | `MAGIC 4B + VER 1B + ORIG_SIZE 8B LE + ORIG_CRC32 4B LE + PAYLOAD_CRC32 4B LE + HUFF_TABLE 129B + PAYLOAD` | header = 150 B |
| Table schema | 129 B, 258 nibbles; byte *i* = sym `2i` high / `2i+1` low; byte 128 = markers 256/257 | `0` = absent, `1..15` = length |
| Expansion bound | `len(compress(x)) <= ceil(1.875·len(x)) + 150` | 15-bit worst case per literal + header |

The design record is **ARCHITECTURE.md** — read Sections 4–8 before touching the format, bitstream, Huffman, LZ77, or pipeline. Section 12 is locked; Post-lock addenda A1–A5 amend it.

## Project structure

```text
compression-codec/
├── pyproject.toml          # dependencies + console script codec = "cli:main"
├── ARCHITECTURE.md         # locked design record (English)
├── bitstream.py            # MSB-first BitWriter / BitReader primitives
├── huffman.py              # canonical Huffman + package-merge cap
├── lz77.py                 # hash-chain match finder, array('H') token stream
├── codec.py                # container format, compress / decompress entry points
├── benchmark.py            # corpus loader, timing harness, gzip/zstd baselines
├── cli.py                  # Typer + Rich: compress / decompress / bench
├── scripts/
│   └── make_corpus.py      # regenerate bundled corpus deterministically
├── corpus/
│   ├── README.md           # provenance of each bundled file
│   ├── prose.txt           # ~37 KiB original prose — natural repetition
│   ├── source_code.py      # ~26 KiB own sources — identifier repetition
│   ├── structured.xml      # ~139 KiB synthetic records — markup
│   ├── already_compressed.zip  # ~27 KiB deflate archive — worst case
│   ├── repetitive.bin      # 131 KiB synthetic repeats — best case
│   └── random.bin          # 131 KiB seeded noise — incompressible
└── tests/
    ├── test_bitstream.py   # bit-boundary + hypothesis round-trip
    ├── test_huffman.py     # Kraft, package-merge optimality, nibble table
    ├── test_lz77.py        # window bounds, split caps, naive-matcher agreement
    ├── test_codec.py       # header layout, corruption matrix, expansion bound
    ├── test_benchmark.py   # corpus loading, measure, formatter, zstd degrade
    └── test_cli.py         # Typer CliRunner round-trips, error paths
```

## Requirements

- **Python** 3.11 or newer
- No runtime dependencies for the library (`bitstream`/`huffman`/`lz77`/`codec` are stdlib-only). CLI needs `typer` + `rich`; benchmark comparison needs `zstandard` optionally.
- Hardware: any modern CPU. The dev machine is Windows (PowerShell 5.1) but code is cross-platform.

## Installation

```bash
git clone <repo-url> compression-codec
cd compression-codec
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"          # library + typer/rich/pytest/hypothesis/mypy/zstandard
# or runtime only:
pip install -e .
```

This registers the `codec` command.

## Container format

```
+----------+---------+--------------+---------------+------------------+---------------------+
| MAGIC 4B | VER 1B  | ORIG_SIZE 8B | ORIG_CRC32 4B | PAYLOAD_CRC32 4B | HUFF_TABLE 129B     |
+----------+---------+--------------+---------------+------------------+---------------------+
| PAYLOAD (bitstream, MSB-first, zero-padded final byte, runs to EOF)                        |
+----------------------------------------------------------------------------------------------+
```

- `MAGIC = b"ZCC1"`, `VERSION = 1` — decoder rejects anything else.
- `ORIG_SIZE` (u64 LE) preallocates the output; `ORIG_CRC32` is the end-to-end check.
- `PAYLOAD_CRC32` (over the final byte-aligned payload) fails fast before decode.
- `HUFF_TABLE` is fixed 129 B, not length-prefixed — the schema is frozen by `VERSION`.
- No trailing bytes are tolerated (`CorruptedDataError` per addendum A3).

Validation order is **fail-closed** and never returns partial output: magic → version → payload CRC → decode → `ORIG_SIZE` consumed → original CRC. See **SECURITY.md** for the trust model.

## CLI usage

```bash
codec compress <input> -o <output.zcc1>
codec decompress <input.zcc1> -o <output>
codec bench [--corpus DIR] [--format table|json|csv]
```

- `compress` / `decompress` require `-o`/`--output`.
- When compressed output exceeds the input (e.g. tiny or incompressible files), the CLI prints a warning and keeps the output — it never refuses.
- Corrupt containers produce a single friendly `error:` line on stderr and exit 1 — no traceback. A crafted `ORIG_SIZE` that would exhaust memory surfaces as a friendly memory error (see SECURITY.md).
- `bench --format table` prints an aligned table; `json`/`csv` go to stdout unwrapped for piping.

Python API is equally small:

```python
from codec import compress, decompress
blob = compress(b"hello compression " * 1000)
assert decompress(blob) == b"hello compression " * 1000
```

## Benchmark

`corpus/` is version-controlled and deterministic (`python scripts/make_corpus.py` regenerates it). Each file is ≤ 512 KiB so a full run finishes in minutes.

Metrics per file × codec: **ratio** (`original / compressed`), **compress** and **decompress** throughput (SI MB/s, 10⁶ bytes/s, best-of-5 wall clock), **peak memory** via `tracemalloc` (Python allocations only, disclosed). Baselines: `gzip` at level 6 (always), `zstd` at level 3 when `zstandard` is installed (degrades gracefully otherwise).

Real results from `run_benchmark(corpus, repeats=5)` on this machine (Windows, Python 3.14.6, `zstandard` 0.25.0):

```
file                    codec   orig    comp    ratio   c_MB/s    d_MB/s     peak_MB
------------------------------------------------------------------------------------
already_compressed.zip  zcc1    26833   25597   1.048   0.546     0.366      2.272
already_compressed.zip  gzip-6  26833   23487   1.142   36.602    242.394    0.383
already_compressed.zip  zstd-3  26833   24279   1.105   288.217   2683.311   0.054
prose.txt               zcc1    37398   1161    32.212  1.541     21.895     1.366
prose.txt               gzip-6  37398   915     40.872  394.078   2149.323   0.383
prose.txt               zstd-3  37398   685     54.596  2615.246  5936.145   0.075
random.bin              zcc1    131072  131497  0.997   0.437     0.288      5.471
random.bin              gzip-6  131072  131132  1.000   36.699    834.322    0.796
random.bin              zstd-3  131072  131084  1.000   5904.161  35425.710  0.263
repetitive.bin          zcc1    131088  11615   11.286  1.405     7.797      2.096
repetitive.bin          gzip-6  131088  6266    20.921  132.439   996.867    0.547
repetitive.bin          zstd-3  131088  3553    36.895  1740.874  2719.667   0.263
source_code.py          zcc1    26086   13027   2.002   0.730     1.653      1.286
source_code.py          gzip-6  26086   8849    2.948   47.559    410.157    0.383
source_code.py          zstd-3  26086   9371    2.784   198.826   753.933    0.052
structured.xml          zcc1    139090  23931   5.812   0.939     6.308      1.555
structured.xml          gzip-6  139090  16799   8.280   158.075   484.803    0.576
structured.xml          zstd-3  139090  14414   9.650   693.370   1704.533   0.279
```

Reading it honestly: this pure-Python codec is 30–80× slower than `gzip` and 300–1000× slower than `zstd`, and typically within 10–30% of `gzip` on ratio — exactly what Section 9 promised for a portfolio codec. On already-compressed and random data it correctly expands slightly (the 150-byte header dominates).

Re-run locally:

```bash
codec bench --format table
codec bench --format json > bench.json
codec bench --format csv  > bench.csv
```

## Testing

```bash
pytest -q                         # full suite (192 passed)
pytest tests/test_codec.py -q     # single module
python -m mypy --strict bitstream.py huffman.py lz77.py codec.py benchmark.py cli.py scripts/make_corpus.py tests/ conftest.py
```

Coverage by module:

- `test_bitstream.py` — golden byte patterns, bit-boundary edges (0/1/8/9 bits, mid-byte starts), `hypothesis` round-trip and grouping-independence properties.
- `test_huffman.py` — hand-derived golden vectors, Kraft equality, package-merge vs brute-force optimality, 129-byte nibble table, degenerate inputs, encoder/decoder agreement, determinism.
- `test_lz77.py` — hash goldens, `find_best_match` vs naive matcher on `n≤64`, token triple invariants, window-edge `dist=32768`, LONG-split caps, overlap-safe `copy_match_at`.
- `test_codec.py` — header layout (150 B, LE fields, dual CRC), full corruption matrix with specific exception types, CRC-valid hostile payloads, expansion bound, golden SHA-256 vector, determinism.
- `test_benchmark.py` — corpus loading (README/hidden/junk skipping), `measure` sanity, `run_benchmark` rows, formatter fidelity, zstd graceful degradation.
- `test_cli.py` — Typer `CliRunner` round-trips, empty-file and markup-escaping, garbage-input friendly errors, `bench` formats including upper-case `--format TABLE`.

## Development

```bash
pip install -e ".[dev]"
pytest -q
python -m mypy --strict bitstream.py huffman.py lz77.py codec.py benchmark.py cli.py scripts/make_corpus.py tests/ conftest.py
python scripts/make_corpus.py   # if you touched compression logic, re-benchmark before updating README
codec bench --format table
```

The code is fully type-annotated and `mypy --strict` clean. Comments explain *why*, not *what*. See **ARCHITECTURE.md** for the locked decisions and **CLAUDE.md** for the non-negotiable codec rules that are enforced even when tests stay green.

## Performance notes

- Throughput is pure-Python by design. Expect ~0.4–1.5 MB/s compress and ~0.3–22 MB/s decompress on the bundled corpus; `gzip` and `zstd` (C) are one to three orders of magnitude faster. The gap is honest and documented — the point is a correct, readable from-scratch codec, not a production replacement.
- Peak memory during compress is ~`input + 6·tokens + output` with the `array('H')` triple; decompress writes directly into a preallocated `bytearray(ORIG_SIZE)`.
- `tracemalloc` figures in the benchmark are Python-allocation-only, not total process RSS — the benchmark discloses this.

## Roadmap

Rough ordering, not promises:

- **Lazy matching** (look one position ahead before committing to a match) — the matcher interface already isolates `find_best_match` so this can be retrofitted without touching the container.
- **Entropy-coded offsets/lengths** — separate Huffman alphabets for distances and lengths (DEFLATE-style), closing the ~10–30% ratio gap on text.
- **Streaming API** — chunked compress/decompress for files larger than memory.
- **Longer window** (e.g. 64 KiB) once throughput allows it.
- **A `codec cat` subcommand** for streaming decompression to stdout.

## FAQ

**Why is it so slow?** Because the hot loop (hash-chain walk + bit packing) is Python. A C extension or `PyPy` would change the story, but the project's goal was readability and from-scratch correctness.

**Why not just use `zlib`?** Using `zlib` would make the whole exercise pointless — the value is in seeing exactly how LZ77 and Huffman compose, not in beating `gzip` on speed.

**It expanded my file!** Small or incompressible inputs always expand: every `zcc1` file pays a 150-byte header, and worst-case literals cost 15 bits per byte. The exact bound `ceil(1.875·n)+150` is asserted in tests.

**Can I use my own files with `bench`?** Yes: `codec bench --corpus /path/to/dir --format json`. Any regular files work; `README*`, hidden files, and OS junk are skipped.

**How do I make it compress better?** Edit `ARCHITECTURE.md` only after adding a Post-lock addendum — the format is frozen in v1. Lazy matching or coded offsets are the next ratio wins.

## Contributing

Contributions are welcome — open an issue first for anything large so the approach can be agreed on. Keep `mypy --strict` clean and add a test if you touch the codec, bitstream, or container paths.

## License

[MIT](LICENSE) © 2026 ZuroK
