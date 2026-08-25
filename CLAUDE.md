# CLAUDE.md

Guidance for Claude Code working in this repository.

## Project

`compression-codec` — a from-scratch, pure-Python compression codec combining LZ77 (dictionary redundancy elimination) and canonical Huffman coding (entropy coding), benchmarked against `gzip` (stdlib) and `zstd` (`zstandard`, comparison-only). No external compression libraries are used internally — every bit on disk is produced by this codebase. The design record is **ARCHITECTURE.md** (English) — read Sections 4–8 before touching the container format, bitstream, Huffman, LZ77, or codec pipeline. Section 12 is locked; Post-lock addenda A1–A5 amend it and must be treated as part of the spec.

## Commands

```bash
pip install -e ".[dev]"              # install + dev tools (pytest, hypothesis, mypy, typer, rich, zstandard)
pip install -e .                     # runtime only (codec library is stdlib-only; CLI needs typer+rich — see A4)
python scripts/make_corpus.py        # regenerate bundled corpus deterministically (corpus/README.md)
pytest -q                            # full suite (baseline: 192 passed)
pytest tests/test_codec.py -q        # single module
python -m mypy --strict bitstream.py huffman.py lz77.py codec.py benchmark.py cli.py scripts/make_corpus.py tests/ conftest.py
codec --help                         # run CLI locally
codec bench --format table           # benchmark against gzip/zstd on bundled corpus
codec compress in.bin -o out.zcc1
codec decompress out.zcc1 -o restored.bin
```

No `uv`/`tox`/`ruff` config exists yet. Do not add dependencies without amending ARCHITECTURE.md A4 if they affect the CLI layer.

## Non-negotiable codec rules

These are enforced by the spec (ARCHITECTURE.md) and by existing tests. Violating any of them is a bug even if tests stay green:

- **MSB-first everywhere.** Every `write_bits`/`read_bits` call packs MSB-first inside each byte. This deliberately deviates from RFC 1951/DEFLATE LSB-first — do not port DEFLATE bit-twiddling without adjusting.
- **Container layout is frozen.** `MAGIC b"ZCC1"` (4B) | `VERSION` u8 | `ORIG_SIZE` u64 LE | `ORIG_CRC32` u32 LE | `PAYLOAD_CRC32` u32 LE | `HUFF_TABLE` 129B (addendum A1: byte 128 = markers 256/257) | `PAYLOAD` bitstream to EOF. `HEADER_SIZE = 150`. No `TABLE_LEN` field. Offsets are always `offset-1` in exactly 15 bits; `lens` stores `len-3` (addendum A2).
- **Validation order is fixed and fail-closed:** magic → version → `PAYLOAD_CRC32` → decode → `ORIG_SIZE` consumed → `ORIG_CRC32`, with trailing-data per addendum A3 realized as `bits_remaining >= 8` after exactly `ORIG_SIZE` symbols. Never return partial output.
- **Exception hierarchy:** `CompressionError(Exception)` → `CorruptedDataError` → `BadMagicError`, `UnsupportedVersionError`, `TruncatedInputError`, `IntegrityError`. `compress` raises `TypeError` on non-bytes-like input. Hostile `ORIG_SIZE` may surface as `MemoryError` — that is documented, not a bug to fix (see SECURITY.md, addendum A3 trust model). The CLI converts `CompressionError` and `MemoryError` into friendly exit-1 messages via `rich` (no tracebacks).
- **One canonical Huffman tree** over 258 symbols (0–255 literals, 256 SHORT, 257 LONG); extra bits are raw, not entropy-coded in v1. Max code length 15, enforced by **package-merge** when the greedy tree exceeds it — do not replace with ad-hoc clamping. No RFC 1951 code-length RLE layer.
- **LZ77:** fixed `WINDOW_SIZE = 32768`, `MIN_MATCH = 3`, `MAX_CHAIN_DEPTH = 64`, `NICE_LEN = 128`, hash `((key * 2654435761) & 0xFFFFFFFF) >> 17 & 0x7FFF`. Greedy emission; `find_best_match` is pure and separate from emission so lazy matching can be retrofitted. Tokens are three parallel `array('H')` — never per-token Python objects. `offs` stores `offset-1`, `lens` stores `len-3`.
- **Determinism:** identical input → byte-identical output. Heap merges tie-break on an explicit insertion counter (addendum A5), never on hash/dict order. Golden SHA-256 vectors pin this.
- **Expansion bound:** `len(compress(x)) <= ceil(1.875 * len(x)) + 150` — asserted in tests, including on random data.

## Repository hygiene

- `.gitignore` blocks `__pycache__/`, `*.py[cod]`, `.pytest_cache/`, `.mypy_cache/`, `.hypothesis/`, `build/`, `dist/`, `*.egg-info/`, and `*.zcc1` artifacts. Never commit real `.zcc1` files produced by exercising the CLI or hypothesis DB state.
- `corpus/` is version-controlled and deterministic (`scripts/make_corpus.py` uses fixed ZipInfo timestamps and a seeded PRNG — see corpus/README.md). Do not hand-edit corpus files.
- Tests must use `tmp_path` fixtures, never real paths like `~/corpus` or `corpus/` outputs. Hypothesis strategies are bounded so `pytest -q` finishes in seconds.

## Testing protocol

- Real `pytest -q` and `python -m mypy --strict ...` output only — never fabricate or summarize results. Quote failing-test output verbatim when fixing.
- Every module has an isolated review-fix-rereview loop per ARCHITECTURE.md Section 3; `bitstream.py` and `codec.py` carry the enhanced checklist. New code in those modules needs bit-boundary and corruption-matrix tests.
- Benchmark numbers in README.md come from a real `run_benchmark(corpus, repeats=5)` run — never placeholder numbers. Re-run with `python scripts/make_corpus.py` if you touch compression logic, then re-benchmark before updating docs.

## Documentation conventions

- Bilingual pairs: `README` ↔ `README_RU`, `ELI5` ↔ `ELI5_RU`, `SECURITY` ↔ `SECURITY_RU`. When you change meaning in one, mirror it in the other.
- If implementation must diverge from ARCHITECTURE.md, record the smallest reasonable decision as a new Post-lock addendum at the end of Section 12 (per the kickoff protocol) — never silently deviate.
- ARCHITECTURE.md uses `Post-lock addenda A1–A5` to explain why the spec text differs from earlier drafts. New spec changes get a new addendum, not silent rewrites of history.

## Environment notes

- Dev machine is Windows (PowerShell 5.1) but code must stay cross-platform. `mypy --strict` runs on Windows, so POSIX-only imports need care.
- Do not edit the Russian-language Markdown files via PowerShell `Set-Content`/`Get-Content` pipelines — PowerShell 5.1 mangles UTF-8 Cyrillic. Use file-editing tools that preserve encoding.
