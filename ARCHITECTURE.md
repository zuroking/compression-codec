# compression-codec — Architecture

Status: LOCKED — grill-me review complete. All items in Section 12 ("Locked Decisions")
are resolved. Implementation may begin, module order per Section 3.

## 1. Goal

A from-scratch, pure-Python compression codec combining LZ77 (dictionary-based redundancy
elimination) and Huffman coding (entropy coding of the LZ77 output stream), with a benchmark
suite that measures compression ratio, compress/decompress throughput, and memory footprint
against `gzip` (stdlib) and `zstd` (via the `zstandard` package, comparison-only dependency).

## 2. Non-Goals

- Not a drop-in replacement for gzip/zstd in production — this is a portfolio/learning codec.
- No streaming/chunked API in v1 (whole-buffer in, whole-buffer out). Streaming is a stretch
  goal, not a blocking requirement.
- No multi-threading/parallel block compression in v1.
- No custom binary-format versioning across incompatible schema changes — v1 ships one frozen
  container format; breaking changes bump a format version byte, not maintain back-compat logic.

## 3. Module Breakdown & Build Order

Following the established project protocol: lock architecture → `grill-me` → implement in
order below → `code-review` after every module → real `pytest -v` output only (never
fabricated).

| Order | Module | Responsibility |
|---|---|---|
| 1 | `bitstream.py` | Bit-level reader/writer primitives. Everything above this depends on it. |
| 2 | `huffman.py` | Frequency table → canonical Huffman codes, tree (de)serialization, encode/decode. |
| 3 | `lz77.py` | Sliding-window match finder, token stream (literal / (offset, length) pairs). |
| 4 | `codec.py` | Orchestrates LZ77 → token stream → Huffman → container format. Compress/decompress entry points. |
| 5 | `benchmark.py` | Corpus loader, timing harness, ratio/throughput/memory measurement, gzip/zstd comparison. |
| 6 | `cli.py` | `compress` / `decompress` / `bench` subcommands. |

Enhanced review checklist applies to `bitstream.py` (off-by-one bit errors are the #1 source
of silent corruption in codecs) and `codec.py` (container format is the compatibility contract —
errors here are expensive to fix later).

## 4. Container Format (on-disk layout) — LOCKED

```
+----------+---------+--------------+---------------+------------------+---------------------+
| MAGIC 4B | VER 1B  | ORIG_SIZE 8B | ORIG_CRC32 4B | PAYLOAD_CRC32 4B | HUFF_TABLE 129B     |
+----------+---------+--------------+---------------+------------------+---------------------+
| PAYLOAD (bitstream, MSB-first, zero-padded final byte, runs to EOF)                        |
+----------------------------------------------------------------------------------------------+
```
Fixed header size = 4 + 1 + 8 + 4 + 4 + 129 = **150 bytes** (see Post-lock addendum A1:
the table is 129 bytes, not 128, so it can encode lengths for all 258 alphabet symbols).

- `MAGIC`: 4-byte constant `b"ZCC1"`.
- `VERSION`: format version byte (u8). Decoder rejects unknown versions rather than guessing.
- `ORIG_SIZE`: uncompressed size in bytes (u64, little-endian), for pre-allocating the output
  buffer and validating decompression completeness.
- `ORIG_CRC32` (u32, LE): checksum of the *original* uncompressed data, verified after decode —
  the end-to-end contract.
- `PAYLOAD_CRC32` (u32, LE): checksum of the final byte-aligned payload bytes, verified *before*
  decode — fail-fast on truncated/corrupted containers without spending decode CPU.
- `HUFF_TABLE`: fixed 129 bytes, nibble-packed canonical code lengths — see Section 6/Item 13
  and addendum A1.
  No length field is transmitted — the schema is fixed by `VERSION`.
- Any byte found after `PAYLOAD` is `CorruptedDataError` (no trailing-data tolerance; realized
  post-decode per addendum A3).
- Decoder validation order: magic → version → payload CRC → decode → `ORIG_SIZE` fully consumed
  → original CRC, with the trailing-data check realized inside the decode step (addendum A3).
  No partial output is ever returned.
- Worst-case expansion invariant (asserted in tests):
  `len(compress(x)) <= ceil(1.875 * len(x)) + 150`.

## 5. Bitstream Design (`bitstream.py`) — LOCKED convention

- **Bit order: MSB-first, everywhere.** This is a deliberate deviation from RFC 1951/DEFLATE,
  which packs LSB-first — do not port DEFLATE bit-twiddling snippets without adjusting for this.
  Declared the #1 silent-corruption risk in this codebase (Section 3); any bit-order mismatch
  between writer and reader round-trips against itself and nothing else.
- `BitWriter`: accumulates bits MSB-first into a `bytearray`, exposes `write_bits(value, n)`,
  `write_byte_aligned(bytes)`, `flush()` (zero-pads the final byte, returns `bytes`).
- `BitReader`: wraps a `bytes`/`memoryview` buffer, exposes `read_bits(n) -> int`,
  `read_byte_aligned(n) -> bytes`, `bits_remaining`. Residual bits after the last valid token are
  ignored by the reader — padding itself is never validated; the CRCs (Section 4) own integrity,
  not the padding bits.
- Canonical Huffman codes (Section 6) are assigned by `(length ascending, symbol ascending)` and
  transmitted MSB-first; the decoder uses the standard first-code/count-per-length method over
  MSB-first reads.
- No dependency on `huffman.py` or `lz77.py` — this module is a pure I/O primitive and must be
  the most heavily unit-tested (bit-boundary edge cases: 0 bits, 1 bit, exactly 8 bits, 9 bits,
  reading past end).

## 6. Huffman Design (`huffman.py`) — LOCKED

- **Alphabet:** ONE canonical Huffman tree over 258 symbols: 0–255 are literal bytes, 256 is the
  SHORT match marker, 257 is the LONG match marker (see Section 7). Match offset/length ride
  along as raw MSB-first extra bits and are **not** entropy-coded in v1 — this intentionally
  deviates from RFC 1951's separate literal/length and distance alphabets. Revisit only if
  benchmarks show a >5% ratio gap vs. gzip on text.
- **Canonical codes, not raw tree serialization.** Only code *lengths* per symbol are stored.
  Codes themselves are reconstructed deterministically from lengths at decode time.
  We follow DEFLATE's canonical-code *concept* only — **not** its length-array RLE compression
  layer (RFC 1951 §3.2.7 third Huffman alphabet). Do not implement that layer; it is explicitly
  out of scope for v1.
- **Table serialization schema:** fixed **129 bytes**, 258 nibbles (addendum A1). Bytes `0–127`
  cover symbols `0–255`: byte `i` holds symbol `2i` in the high nibble and symbol `2i+1` in the
  low nibble. Byte `128` holds match-marker symbol `256` in the high nibble and `257` in the low
  nibble. `0` = symbol absent from this input, `1–15` = code length. No length field is
  transmitted — the schema is fixed by `VERSION`.
- Tree/table build: frequency count → priority queue (min-heap) → standard Huffman merge →
  extract code lengths → canonicalize (sort by `(length, symbol)` ascending) → assign codes.
- **Length cap: 15 bits**, matching the nibble encoding above (`1–15` fits a nibble). Enforced by
  **package-merge** whenever the greedy tree exceeds the cap (rare, but mandatory for
  correctness on adversarial/Fibonacci-like frequency distributions). Tests assert the Kraft-sum
  invariant on every input and compare against brute-force-optimal on small alphabets.
- **Degenerate inputs — no special-case fast paths, all through the general path:**
  - Empty input → zeroed table + empty payload; decoder short-circuits on `ORIG_SIZE == 0`
    (after CRC checks still run).
  - Single distinct symbol → build phase clamps its code to 1 bit (the *only* place build logic
    intervenes); canonical decoding is otherwise untouched.
  - Uniform-frequency input → ordinary balanced tree, no intervention.
  - All three cases have explicit property tests.
- **Determinism:** heap tie-breaking uses explicit `(frequency, symbol)` keys — never Python
  hash/dict iteration order — so output is byte-identical for identical input across platforms
  and runs. Golden compress vectors are checked into the test suite.

## 7. LZ77 Design (`lz77.py`) — LOCKED

- **Window:** `WINDOW_SIZE = 32_768` (32 KiB), a fixed format constant, **not** configurable at
  compress time. Matches reference the last 32 KiB *relative to the current position* — not an
  absolute file offset. This choice permanently fixes the offset field at exactly 15 bits
  (`offset - 1`, values 1..32768).
- **Match lengths:** `MIN_MATCH = 3`. Two token forms live in the unified alphabet (Section 6):
  - **SHORT** (symbol 256): 15-bit `offset-1` + 8-bit `len-3` → lengths 3..258.
  - **LONG** (symbol 257): 15-bit `offset-1` + 16-bit `len-3` → lengths 3..65_538.
  - Matches longer than 65,538 are split into consecutive tokens by the *encoder*; the decoder
    concatenates them naturally with no special-casing.
- **Match finder:** zlib/DEFLATE `deflate_slow`-lineage hash chains — named explicitly so the
  constants below have provenance. 3-byte hash key (multiplicative hash over the 24-bit key,
  constant pinned in-module with golden tests), head table + `prev[]` chain, wraparound indexing
  `pos & 32_767` (valid because `WINDOW_SIZE` is a power of two). `MAX_CHAIN_DEPTH = 64`
  (~zlib level 6 territory), plus a `NICE_LEN = 128` early-exit: stop searching once a match of
  length ≥ 128 is found. Fixed constants, no input-size adaptivity — adaptive caps were rejected
  because they make benchmark rows non-comparable/non-reproducible across corpus files.
- **Lazy matching: deferred, post-v1.** Greedy emission in v1 (roughly a 2–4% ratio cost vs.
  gzip -6 on text, judged acceptable for this project's goals). Binding constraint on this
  module's interface: match selection must live in a standalone `find_best_match(data, pos)`
  function, kept separate from emission policy, so lazy evaluation can be retrofitted later
  without touching the container format or bitstream.
- **Token representation:** `lz77.py` returns three parallel `array('H')` — `syms` (literal byte
  value, or 256/257 for a match marker), `offs` (`offset-1`, `0` for literal positions), `lens`
  (match length, `0` for literal positions). **No per-token Python objects** — a naive
  `Token` object list costs ~100 bytes/token and would blow memory budgets by ~50–100× (a 10 MB
  input yields ~2–3M tokens; as objects that's multiple GB of RAM). The Huffman stage walks the
  arrays twice: once for frequency counting, once for bit emission. Peak memory during compress
  ≈ `input + 6·tokens + output`.

## 8. Codec Pipeline (`codec.py`) — LOCKED

```
compress:   raw bytes -> LZ77 tokenize (array('H') triple) -> Huffman encode -> container bytes
decompress: container bytes -> validate header -> Huffman decode straight into a preallocated
            bytearray(ORIG_SIZE) -> return bytes(buffer)
```

- `compress(data: bytes) -> bytes` — raises `TypeError` on non-bytes-like input.
- `decompress(data: bytes) -> bytes` — decode writes directly into a preallocated
  `bytearray(ORIG_SIZE)`; no intermediate token structures exist on the decode side.
- **Validation order (fail closed, never partial output):**
  magic → version → trailing-data check → `PAYLOAD_CRC32` → decode →
  `ORIG_SIZE` fully consumed → `ORIG_CRC32`.
- **Exception hierarchy:** root `CompressionError(Exception)`; leaf types
  `BadMagicError`, `UnsupportedVersionError`, `TruncatedInputError`, `IntegrityError`, all under
  `CorruptedDataError`.
- **Trust model, stated explicitly:** this codec defends against *accidental* corruption, not
  adversarial input. An absurd `ORIG_SIZE` in a crafted header may surface as `MemoryError` —
  that is documented behavior, not a bug to fix.
- **Determinism:** identical input produces byte-identical compressed output across platforms
  and runs (see Section 6) — required for golden-vector tests and reproducible benchmark ratios.
- No global mutable state — same statelessness principle as `secure-secrets-vault`'s CLI
  session model: each call is self-contained given its input bytes.

## 9. Benchmark Design (`benchmark.py`) — LOCKED

- **Corpus:** bundled, version-controlled `corpus/` with documented provenance — prose, source
  code, structured markup, already-compressed binary, synthetic repetition, incompressible
  random — each file ≤ 512 KiB so a full run finishes in minutes on pure-Python throughput.
  `--corpus DIR` additionally accepts user-supplied files. No runtime downloads (a full
  Canterbury/Silesia pull is ~200 MB and makes CI flaky); Canterbury is cited in the README as
  inspiration only.
- **Metrics:** compression ratio (`original / compressed`), compress throughput (SI MB/s, i.e.
  10⁶ bytes/s), decompress throughput (SI MB/s), peak memory via `tracemalloc`, disclosed as
  Python-allocation-only (not total process RSS). Timing is best-of-5 wall clock.
- **Baselines**: stdlib `gzip` (always available), `zstandard` (optional dependency — benchmark
  degrades gracefully with a warning if not installed, does not hard-fail).
- Output: table to stdout (via CLI) and optionally exportable to CSV/JSON for the README's
  benchmark section.

## 10. CLI Design (`cli.py`)

- `codec compress <input> -o <output>`
- `codec decompress <input> -o <output>`
- `codec bench [--corpus DIR] [--format table|json|csv]`
- Typer + Rich for consistency with prior projects' CLI conventions.

## 11. Testing Strategy

- `pytest` unit tests per module, `hypothesis` property-based tests for round-trip invariants:
  `decompress(compress(data)) == data` for arbitrary `bytes`, including empty input, single
  byte, highly repetitive input, and high-entropy (random) input.
- Explicit edge-case tests: empty file, 1-byte file, file smaller than window size, file with a
  single repeated byte (degenerate Huffman tree + maximal LZ77 matching), incompressible random
  data asserted against the exact expansion invariant in Section 4
  (`len(compress(x)) <= ceil(1.875 * len(x)) + 150`).
- Strict `mypy` across all modules, matching prior project convention.
- No fabricated test output — real `pytest -v` runs only, reported as-is including failures.

## 12. Locked Decisions

All items below are RESOLVED per grill-me review. Implementation may begin (module order per
Section 3). Format fallout has already been applied to Sections 4-8 above; this section is the
canonical record of *why*.

1.  **Window:** `WINDOW_SIZE = 32_768` (32 KiB), fixed format constant, not configurable.
    Matches reference the last 32 KiB relative to the current position (not an absolute file
    offset). Offset field is exactly 15 bits (`offset - 1`), permanently fixed by this choice.
2.  **Match lengths:** `MIN_MATCH = 3`. Two token forms: SHORT (alphabet symbol 256):
    15-bit offset-1 + 8-bit (len-3), lengths 3..258. LONG (alphabet symbol 257):
    15-bit offset-1 + 16-bit (len-3), lengths 3..65_538. Longer matches are split into
    consecutive tokens by the encoder; the decoder concatenates naturally.
3.  **Alphabet:** ONE canonical Huffman tree over 258 symbols (0-255 literals,
    256 SHORT-marker, 257 LONG-marker). Offsets/lengths ride along as raw MSB-first
    extra bits, not entropy-coded, in v1. This intentionally deviates from RFC 1951's
    folded length alphabet; revisit only if benchmarks show >5% ratio gap vs gzip on text.
4.  **Match finder:** zlib-lineage (`deflate_slow`) hash chains over 3-byte keys
    (multiplicative hash of the 24-bit key; constant pinned in-module with golden tests).
    Head table + prev[] chain, wraparound indexing `pos & 32_767`. `MAX_CHAIN_DEPTH = 64`,
    `NICE_LEN = 128` early exit. Fixed constants -- no input-size adaptivity
    (benchmark comparability). Worst case O(n * 64).
5.  **Lazy matching:** Deferred post-v1. Greedy emission. Constraint on module design:
    match selection (`find_best_match(data, pos)`) is separated from emission policy so
    lazy evaluation can be retrofitted without format or bitstream changes.
6.  **Huffman cap:** Maximum code length 15 bits, enforced by package-merge whenever the
    greedy tree exceeds it. Tests assert Kraft equality always, and optimality vs
    brute force on small alphabets.
7.  **Checksums:** BOTH. `ORIG_CRC32` (end-to-end, verified after decode) and
    `PAYLOAD_CRC32` (final byte-aligned payload bytes, verified before decode).
    Either mismatch fails closed.
8.  **Degenerate inputs:** No special-case fast paths. Empty input -> zeroed table +
    empty payload; decoder short-circuits on ORIG_SIZE == 0 (after CRC checks).
    Single distinct symbol -> build clamps its code to 1 bit (sole build-time
    intervention); canonical decoding otherwise untouched. Uniform frequencies ->
    ordinary balanced tree. All three covered by property tests.
9.  **Corpus:** Bundled, version-controlled `corpus/` with documented provenance:
    prose, source code, structured markup, already-compressed binary, synthetic
    repetition, incompressible random; each <= 512 KiB. `--corpus DIR` accepts user
    files. No runtime downloads; Canterbury cited in README as inspiration only.
    Metrics: SI MB/s (10^6), best-of-5 wall clock, tracemalloc peak (disclosed as
    Python-allocation-only).
10. **Errors:** Root `CompressionError(Exception)`; `BadMagicError`,
    `UnsupportedVersionError`, `TruncatedInputError`, `IntegrityError`, all under
    `CorruptedDataError`. Validation order: magic -> version -> trailing data ->
    payload CRC -> decode -> ORIG_SIZE consumed -> orig CRC. Never returns partial
    output. `compress()` raises TypeError on non-bytes-like input. Trust model:
    accidental corruption only; adversarial inputs (e.g. absurd ORIG_SIZE) may raise
    MemoryError -- documented behavior.
11. **Numeric encoding:** All multi-byte header integers little-endian.
    ORIG_SIZE u64, ORIG_CRC u32, PAYLOAD_CRC u32, VERSION u8.
12. **Bit order:** MSB-first bit packing everywhere. Canonical codes assigned by
    (length asc, symbol asc), transmitted MSB-first, decoded via first-code/count
    per length. The RFC 1951 LSB-first convention is deliberately NOT used.
    Writer zero-pads the final byte; reader ignores residual bits (padding is not
    validated; CRCs own integrity).
13. **Table schema:** Exactly 129 bytes (addendum A1): 258 nibbles; bytes 0-127 = symbols
    0-255, byte i = symbol 2i (high nibble), symbol 2i+1 (low nibble); byte 128 = symbol
    256 (high nibble), 257 (low nibble). 0 = absent, 1-15 = code length. No TABLE_LEN header
    field. Fixed header = 150 bytes total. CLI warns (never refuses) when compressed
    output exceeds input.
14. **Token representation:** `lz77` returns three parallel `array('H')`:
    syms (literal byte or 256/257), offs (offset-1, 0 for literals),
    lens (length, 0 for literals). No per-token Python objects. Huffman stage walks
    arrays twice (frequencies, then encode). Decoder writes directly into a
    preallocated `bytearray(ORIG_SIZE)`. Peak memory ~= input + 6*tokens + output.
15. **Trailing data:** Any byte after the payload => `CorruptedDataError`.
16. **Expansion bound:** Invariant asserted in tests:
    `len(compress(x)) <= ceil(1.875 * len(x)) + 150`
    (worst case 15-bit codes per literal + fixed header).
17. **Determinism:** Byte-identical output for identical input across platforms/runs.
    Heap merges tie-break on explicit (frequency, symbol); no hash-iteration-order
    dependence. Golden compress vectors checked into the test suite.
18. **Environment:** Python >= 3.11. Zero runtime dependencies. Dev deps: typer, rich,
    pytest, hypothesis, mypy. `zstandard` allowed only in benchmark.py, optional,
    warn-and-skip if absent.

### Post-lock addenda

Recorded during implementation kickoff per the kickoff protocol (smallest reasonable decision,
written here before any code depends on it; never a silent deviation).

- **A1 — HUFF_TABLE is 129 bytes (258 nibbles); fixed header is 150 bytes.** The locked Item 13
  schema (128 B = 256 nibbles) cannot encode code lengths for match-marker symbols 256/257 that
  locked Item 3 adds to the alphabet — an internal contradiction discovered at implementation
  start. Resolution: bytes 0-127 keep the locked layout for symbols 0-255; byte 128 carries
  symbol 256 in its high nibble and symbol 257 in its low nibble. Fixed header size becomes
  4+1+8+4+4+129 = **150 bytes**, and the expansion-bound invariant uses `+150`. Justification:
  every alternative either invents implicit marker lengths (fragile, destroys encoder freedom)
  or shrinks another locked field; one extra byte preserves all other locked decisions.
- **A2 — `lens` array stores `len - 3`.** Locked Item 14 fixes the token triple as `array('H')`
  (u16 elements), but a LONG-form raw length reaches 65_538 > 65_535 and would overflow.
  Encoding: `offs` stores `offset - 1`, `lens` stores `len - 3`; literal positions store 0 in
  both (unambiguous because real matches satisfy len >= 3, so len-3 >= 1). Justification: keeps
  the locked u16 element width and ~6-bytes/token memory budget with zero on-disk format change.
- **A3 — "trailing-data check" realization.** PAYLOAD runs to EOF by definition (Section 4), so
  trailing data cannot be detected *before* decode. The locked validation order (Item 10) is
  realized as: after decoding exactly ORIG_SIZE symbols, the reader must have consumed the
  buffer except for <= 7 residual padding bits; >= 8 unconsumed bits remaining raises
  `CorruptedDataError`. Justification: this is the only interpretation of Item 15 consistent
  with "payload runs to EOF", and it still fails closed on appended garbage.
- **A4 — Item 18 scope clarification: the codec library is stdlib-only; the CLI is not.**
  Section 10 mandates a Typer CLI while Item 18 says "zero runtime dependencies"; both cannot
  hold if the `codec` console script is part of the deliverable. Resolution: Items 1-17's
  modules (`bitstream.py`, `huffman.py`, `lz77.py`, `codec.py`, and the stdlib-only parts of
  `benchmark.py`) keep zero runtime dependencies; `cli.py` (and only `cli.py`) depends on
  typer + rich, which moved from the dev extra into `[project.dependencies]`.
  Justification: keeps the compression library dependency-free — the spirit of Item 18 — while
  shipping a working console script as Section 10 requires.
- **A5 — determinism tie-break mechanism: insertion counter, not `(frequency, symbol)`.**
  Locked Item 17/Section 6 wording says heap merges tie-break on explicit `(frequency, symbol)`
  keys. The implementation ties on an explicit monotonically increasing insertion counter
  (leaves pushed in symbol order, merged nodes numbered onward), which is equally deterministic
  and never hash/dict-order dependent. Golden compress vectors pin the exact output.
  Justification: counter keys are simpler to make total (symbol values are NOT unique across
  internal nodes), so the guarantee is met by a stronger mechanism than the one named.
