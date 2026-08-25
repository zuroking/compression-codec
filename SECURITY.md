# Security Policy

> Russian version: [SECURITY_RU.md](SECURITY_RU.md)

## Reporting a vulnerability

This is a compression codec, not a secrets manager — it has no authentication, no encryption, and no privilege boundary. Reports are still taken seriously.

**Please do not report non-vulnerabilities through public GitHub issues as security issues.**

Instead, use [GitHub Security Advisories] ("Security" tab → "Report a vulnerability") for anything you believe is a genuine integrity or availability issue.

Include as much of the following as you can:

- The affected component (`codec.py`, `bitstream.py`, `huffman.py`, `lz77.py`, `cli.py`, `benchmark.py`) or command
- Step-by-step reproduction or a proof of concept
- Expected vs. actual behavior
- Whether the input was adversarially crafted or the result of accidental corruption

You will get an initial response within 7 days. Fixes for confirmed issues are released as soon as practical.

## Scope: what counts as a vulnerability

The project's trust model is documented in [ARCHITECTURE.md](ARCHITECTURE.md) §8 and §12 Item 10, including what the codec **explicitly does not defend against**. Reports contradicting that documented scope will be closed as working-as-documented — but if you believe a documented decision is wrong, an ARCHITECTURE.md issue is welcome.

### The trust model, plainly stated

This codec defends against **accidental corruption only** — bit flips on disk or in transit, truncated downloads, and single-bit errors introduced by faulty storage. It does this with two CRC32 checks (one over the compressed payload, one over the original data) plus structural validation of magic, version, Huffman table, and trailing data (see ARCHITECTURE.md §§4–8 and Post-lock addenda A1–A3).

It **does not** defend against **adversarial input** — a file crafted to exhaust memory, waste CPU, or exploit the decompressor. In particular:

- A container declares its uncompressed size as a `u64` (`ORIG_SIZE`). Decompression preallocates `bytearray(ORIG_SIZE)` *after* payload-CRC validation but *before* decoding. A crafted header claiming "I decompress to 256 TiB" will therefore surface as **`MemoryError`** (or, on some platforms, the process is killed by the OS). **This is documented behaviour, not a bug to fix.** The CLI converts it into a friendly exit-1 message and never returns partial output. Do not decompress untrusted containers in a context where an allocation failure is unacceptable — gate on `ORIG_SIZE` yourself or run inside a memory-limited sandbox.
- There is no streaming API in v1 and no defense against decompression bombs beyond the allocation check above. A small container can expand to a much larger output by design (that is what compression *is*).
- There is no authentication. Anyone who can replace a `.zcc1` file can replace its contents — the CRCs detect accidents, not forgeries.

### In-scope examples

- Silent wrong output: `decompress(compress(data)) != data` for any `data` that was not adversarially crafted, or `decompress(compress(data))` succeeding while `decompress(mutate_one_bit(compress(data)))` returns wrong bytes instead of raising `CorruptedDataError`/`IntegrityError`.
- A bit flip in the header or payload that is *not* caught by either CRC or structural validation.
- Decompression returning partial output after a validation failure (the contract is fail-closed: no bytes are returned on any `CorruptedDataError`).
- A crafted container that escapes the `CorruptedDataError` hierarchy with an unhandled exception type (e.g. bare `ValueError`, `IndexError`, `struct.error`) instead of a documented error.

### Out of scope

- `MemoryError` / OOM from a crafted `ORIG_SIZE` (documented above).
- CPU exhaustion from a crafted container that forces maximal chain walks (bounded by `MAX_CHAIN_DEPTH = 64` and `NICE_LEN = 128` by design, but still CPU-heavy on adversarial input).
- Decompression bombs in general (see above).
- Weak user-chosen input to `compress` (any bytes are valid input; there is no "weak input" concept here).
- Side channels requiring local execution on the decompressor's machine.

## Supported versions

Only the latest tagged release receives security fixes.
