"""Container format and the compress/decompress entry points.

Container v1 (locked ``ARCHITECTURE.md`` Section 4, addendum A1)::

    MAGIC 4B "ZCC1" | VERSION 1B | ORIG_SIZE 8B LE | ORIG_CRC32 4B LE
    | PAYLOAD_CRC32 4B LE | HUFF_TABLE 129B | PAYLOAD (bitstream, to EOF)

Fixed header = 150 bytes. All multi-byte integers little-endian. Bits are packed
MSB-first everywhere; canonical codes are transmitted MSB-first.

Validation order is fail-closed and never returns partial output:
magic -> version -> payload CRC -> decode -> ORIG_SIZE consumed -> ORIG CRC.
Because PAYLOAD runs to EOF, appended garbage cannot be seen *before* decoding;
per addendum A3 it is detected as >= 8 unconsumed bits after exactly ORIG_SIZE
symbols have been decoded.

Trust model: this codec defends against accidental corruption only. A crafted
container can declare an absurd ORIG_SIZE (surfacing as MemoryError) or encode a
hostile token stream (rejected with CorruptedDataError); adversarial hardening is
out of scope by design.
"""

from __future__ import annotations

import struct
import zlib

from bitstream import BitReader, BitWriter
from huffman import (
    CanonicalDecoder,
    build_lengths,
    canonical_codes,
    parse_table,
    serialize_table,
)
from lz77 import (
    LONG_MARKER,
    SHORT_MARKER,
    copy_match_at,
    tokenize,
)

__all__ = [
    "MAGIC",
    "VERSION",
    "HEADER_SIZE",
    "NSYMBOLS",
    "CompressionError",
    "CorruptedDataError",
    "BadMagicError",
    "UnsupportedVersionError",
    "TruncatedInputError",
    "IntegrityError",
    "compress",
    "decompress",
]

MAGIC = b"ZCC1"
VERSION = 1
HEADER_SIZE = 150  # 4 + 1 + 8 + 4 + 4 + 129 (addendum A1)
NSYMBOLS = 258  # 256 literals + SHORT + LONG markers

_HEADER_PREFIX = struct.Struct("<4sBQII")
_TABLE_OFFSET = _HEADER_PREFIX.size  # 21: table starts right after fixed fields

_BYTE_LIKE = (bytes, bytearray, memoryview)


class CompressionError(Exception):
    """Root of the codec's error hierarchy."""


class CorruptedDataError(CompressionError):
    """Base for every failure caused by malformed/corrupt container bytes."""


class BadMagicError(CorruptedDataError):
    """Container does not start with the ZCC1 magic."""


class UnsupportedVersionError(CorruptedDataError):
    """Container version byte is not one this decoder implements."""


class TruncatedInputError(CorruptedDataError):
    """Container ends before its declared structure does."""


class IntegrityError(CorruptedDataError):
    """A CRC32 checksum does not match its data."""


def compress(data: bytes | bytearray | memoryview) -> bytes:
    """Compress whole-buffer input into container bytes.

    Raises TypeError for non-bytes-like input. Deterministic: identical input
    yields byte-identical output.
    """
    if not isinstance(data, _BYTE_LIKE):
        raise TypeError(
            f"data must be bytes-like, got {type(data).__name__}"
        )
    raw = bytes(data)
    syms, offs, lens = tokenize(raw)

    freqs = [0] * NSYMBOLS
    for sym in syms:
        freqs[sym] += 1
    lengths = build_lengths(freqs)
    codes = canonical_codes(lengths)
    table = serialize_table(lengths)

    writer = BitWriter()
    write_bits = writer.write_bits
    for sym, off, length in zip(syms, offs, lens, strict=True):
        code, nbits = codes[sym]
        write_bits(code, nbits)
        if sym == SHORT_MARKER:
            write_bits(off, 15)
            write_bits(length, 8)
        elif sym == LONG_MARKER:
            write_bits(off, 15)
            write_bits(length, 16)
    payload = writer.flush()

    header = _HEADER_PREFIX.pack(
        MAGIC,
        VERSION,
        len(raw),
        zlib.crc32(raw) & 0xFFFF_FFFF,
        zlib.crc32(payload) & 0xFFFF_FFFF,
    )
    return b"".join((header, table, payload))


def decompress(data: bytes | bytearray | memoryview) -> bytes:
    """Validate a container fully and return the original bytes.

    Never returns partial output: any validation or decode failure raises a
    :class:`CorruptedDataError` subclass (see module docstring for order).
    """
    if not isinstance(data, _BYTE_LIKE):
        raise TypeError(
            f"data must be bytes-like, got {type(data).__name__}"
        )
    container = bytes(data)
    if len(container) < HEADER_SIZE:
        raise TruncatedInputError(
            f"container is {len(container)} bytes, header alone needs {HEADER_SIZE}"
        )

    magic, version, orig_size, orig_crc, payload_crc = _HEADER_PREFIX.unpack_from(
        container
    )
    if magic != MAGIC:
        raise BadMagicError(f"expected magic {MAGIC!r}, got {magic!r}")
    if version != VERSION:
        raise UnsupportedVersionError(f"format version {version} is not supported")
    # PAYLOAD_CRC over everything past the fixed header (fail-fast before decode).
    payload = container[HEADER_SIZE:]
    if zlib.crc32(payload) & 0xFFFF_FFFF != payload_crc:
        raise IntegrityError("payload CRC32 mismatch")

    try:
        decoder = CanonicalDecoder(
            parse_table(container[_TABLE_OFFSET:HEADER_SIZE])
        )
    except ValueError as exc:
        raise CorruptedDataError(f"malformed Huffman table: {exc}") from exc

    reader = BitReader(payload)
    out = bytearray(orig_size)
    produced = 0
    try:
        while produced < orig_size:
            sym = decoder.decode(reader)
            if sym < SHORT_MARKER:
                out[produced] = sym
                produced += 1
                continue
            if sym > LONG_MARKER:
                raise CorruptedDataError(f"decoded impossible symbol {sym}")
            dist = reader.read_bits(15) + 1
            if dist > produced:
                raise CorruptedDataError(
                    f"back-reference dist={dist} reaches before output start "
                    f"at position {produced}"
                )
            if sym == SHORT_MARKER:
                span = reader.read_bits(8) + 3
            else:
                span = reader.read_bits(16) + 3
            end = produced + span
            if end > orig_size:
                raise CorruptedDataError(
                    f"match of {span} bytes at position {produced} "
                    f"overruns declared ORIG_SIZE {orig_size}"
                )
            copy_match_at(out, produced, dist, span)
            produced = end
    except EOFError as exc:
        raise TruncatedInputError(f"payload ended mid-stream: {exc}") from exc
    except ValueError as exc:
        raise CorruptedDataError(f"invalid Huffman code in payload: {exc}") from exc

    # Addendum A3: trailing-data realization — at most padding (< 8 bits) may
    # remain once ORIG_SIZE symbols are decoded.
    if reader.bits_remaining >= 8:
        raise CorruptedDataError(
            f"{reader.bits_remaining} unconsumed bits after final symbol "
            "(trailing data)"
        )
    if zlib.crc32(bytes(out)) & 0xFFFF_FFFF != orig_crc:
        raise IntegrityError("original-data CRC32 mismatch")
    return bytes(out)
