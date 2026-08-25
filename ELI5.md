# ELI5: compression-codec

*ELI5 = "Explain Like I'm 5" — a plain-language explanation with no jargon.
The technical version lives in [ARCHITECTURE.md](ARCHITECTURE.md).*

## What is this thing?

Imagine you wrote a long letter and noticed you kept repeating the same phrases — "dear friend," "as I was saying," "and then I went to the park." What if, instead of writing each phrase again, you wrote "go back 20 words and copy the next 5"? You would save a lot of paper.

This program does the same for computer files. It looks for repeated byte patterns, replaces them with short "go back and copy" notes, and then squeezes those notes (plus the bytes that never repeated) into a compact stream of bits.

## How does it find repeats?

It slides a **window** over the file — the last 32 KiB it has already seen. At each position it hashes the next 3 bytes, follows a chain of prior positions with the same hash, and measures how far the match extends. If the best match is at least 3 bytes long, it emits a match token; otherwise it emits the raw byte. Only the longest match wins (greedy), and a chain depth cap keeps the search fast on repetitive input.

Long matches are split: a short form covers lengths 3..258, a long form covers 3..65 538. Every match says "go back *offset* bytes and copy *length* bytes." The decoder just copies — even overlapping copies work (copying `abc` with offset 3 for 7 bytes gives `abcabca`).

## How does it squeeze the result?

After LZ77, the file is a stream of 258 kinds of symbols: 256 literal byte values plus two match markers. Some symbols appear far more often than others. **Huffman coding** gives short bit codes to frequent symbols and longer codes to rare ones — like giving the most common words the shortest abbreviations.

Only the *length* of each code is stored (129 bytes, nibble-packed); the codes themselves are rebuilt deterministically at decode time. No symbol ever needs more than 15 bits — a classic algorithm called **package-merge** enforces that cap optimally when the natural tree would be deeper. That cap is what makes the header small.

## What is in the file on disk?

```
MAGIC "ZCC1" | version | original size + CRCs | 129-byte Huffman table | payload
```

The payload is an MSB-first bitstream (a deliberate choice different from gzip's LSB-first) that ends with zero padding. Two checksums protect it: one over the payload itself (fails fast before decoding) and one over the original data (end-to-end).

## What happens when something goes wrong?

The codec **never** returns half a file. It checks magic, version, and checksums in a fixed order and raises a specific error for each failure mode — bad magic, unknown version, truncated input, or integrity mismatch. Feeding it random bytes, a truncated file, or a flipped bit always fails closed.

There is one honest limitation: the header stores the original size as a number. A crafted file could claim "I decompress to 256 terabytes" — trying to allocate that buffer would raise `MemoryError`. That is documented behaviour, not a bug: this codec defends against *accidental* corruption (bit flips, truncated downloads), not against an adversary who crafts inputs to exhaust memory.

## Why not just use gzip?

`gzip` and `zstd` are C programs honed for decades — they are 30–1000× faster. This codec is a learning project that shows *how* LZ77 and Huffman compose, with readable Python, 192 tests, and an honest benchmark. If you need speed, use `gzip`. If you want to see every bit being produced, read this codebase.

## TL;DR

- Finds repeated byte runs and replaces them with back-references (LZ77) 🔍
- Gives frequent symbols short codes and rare ones long codes (Huffman) 📦
- Stores a tiny 150-byte header and a bitstream — nothing else 📄
- Always validates before returning data; never hands you a half-file ✅
- Honest about what it *doesn't* do (adversarial inputs, streaming) 🤝

Want the grown-up version with all the details?
[ARCHITECTURE.md](ARCHITECTURE.md). На русском: [ELI5_RU.md](ELI5_RU.md).
