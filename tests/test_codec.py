"""Unit and property tests for codec.py (container format + entry points).

codec.py carries the enhanced review checklist (Section 3): it is the
compatibility contract. These tests pin the byte layout (150-byte header,
little-endian fields, dual CRC32), the full corruption matrix with specific
exception types, the expansion-bound invariant, determinism, and round trips
across every input class Section 11 names.
"""

from __future__ import annotations

import hashlib
import math
import struct
import zlib

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import codec
from bitstream import BitWriter
from codec import (
    HEADER_SIZE,
    MAGIC,
    VERSION,
    BadMagicError,
    CorruptedDataError,
    IntegrityError,
    TruncatedInputError,
    UnsupportedVersionError,
    compress,
    decompress,
)
from huffman import build_lengths, canonical_codes
from lz77 import tokenize

_TEXT_LIKE = st.lists(
    st.sampled_from(b"the quick brown fox \n"), max_size=2500
).map(bytes)


class TestRoundTripUnit:
    @pytest.mark.parametrize(
        "data",
        [
            b"",
            b"\x00",
            b"a",
            b"abc",
            b"aaa",
            b"abcabcabcabc",
            b"Hello, compression world! Hello, compression!",
            bytes(range(256)),
        ],
    )
    def test_round_trip(self, data: bytes) -> None:
        assert decompress(compress(data)) == data

    def test_large_zero_run(self) -> None:
        data = b"\x00" * 100_000
        assert decompress(compress(data)) == data

    def test_large_two_byte_repeat(self) -> None:
        data = b"ab" * 80_000
        assert decompress(compress(data)) == data

    def test_large_repetitive_text(self) -> None:
        data = ("lorem ipsum dolor sit amet " * 5000).encode()
        assert decompress(compress(data)) == data

    def test_run_longer_than_long_form_splits_correctly(self) -> None:
        data = b"x" * 131_077
        assert decompress(compress(data)) == data
        syms, offs, lens = tokenize(data)
        long_spans = [
            l + 3 for s, l in zip(syms, lens) if s == 257
        ]
        assert long_spans, "expected at least one LONG-form token"
        assert all(span <= 65_538 for span in long_spans)

    def test_window_edge_match_survives_container(self) -> None:
        import hashlib as _h

        filler = b"".join(_h.md5(i.to_bytes(4, "big")).digest() for i in range(4096))
        data = bytes([1, 2, 3, 4, 5]) + filler[:32_763] + bytes([1, 2, 3, 4, 5])
        assert decompress(compress(data)) == data
        _, offs, _ = tokenize(data)
        assert 32_767 in offs, "expected a token referencing the full window edge"


class TestRoundTripHypothesis:
    @settings(max_examples=150)
    @given(st.binary(max_size=3000))
    def test_arbitrary_binary(self, data: bytes) -> None:
        assert decompress(compress(data)) == data

    @settings(max_examples=150)
    @given(_TEXT_LIKE)
    def test_text_like(self, data: bytes) -> None:
        assert decompress(compress(data)) == data

    @settings(max_examples=60)
    @given(st.integers(0, 4000))
    def test_highly_repetitive(self, k: int) -> None:
        data = b"ab" * k + b"a" * (k % 5)
        assert decompress(compress(data)) == data

    @settings(max_examples=60)
    @given(st.binary(min_size=1, max_size=1200))
    def test_expansion_bound(self, data: bytes) -> None:
        bound = math.ceil(1.875 * len(data)) + HEADER_SIZE
        assert len(compress(data)) <= bound


class TestGoldenVector:
    def test_pinned_sha256(self) -> None:
        # Byte-identical determinism across runs/platforms is a locked decision;
        # this pins one real output produced by this exact implementation.
        out = compress(b"Hello, compression world! Hello, compression!")
        assert (
            hashlib.sha256(out).hexdigest()
            == "eed6cc5bfc15236f0d9fe4225587f2a23271432ca904cc96ecf85afd57a62823"
        )

    def test_compress_is_deterministic(self) -> None:
        data = b"determinism check " * 50
        assert compress(data) == compress(bytearray(data))
        assert compress(data) == compress(memoryview(data))


class TestHeaderLayout:
    SAMPLE = b"The quick brown fox jumps over the lazy dog." * 10

    def test_fixed_fields(self) -> None:
        container = compress(self.SAMPLE)
        magic, version, orig_size, orig_crc, payload_crc = struct.unpack_from(
            "<4sBQII", container
        )
        assert magic == MAGIC == b"ZCC1"
        assert version == VERSION == 1
        assert orig_size == len(self.SAMPLE)
        assert orig_crc == zlib.crc32(self.SAMPLE) & 0xFFFF_FFFF
        payload = container[HEADER_SIZE:]
        assert payload_crc == zlib.crc32(payload) & 0xFFFF_FFFF

    def test_table_offset_and_size(self) -> None:
        container = compress(self.SAMPLE)
        table = container[21:150]
        assert len(table) == 129
        # nibbles must all be within 0..15 by construction; parse via huffman API
        from huffman import parse_table

        lengths = parse_table(table)
        assert len(lengths) == 258
        assert max(lengths) <= 15

    def test_empty_input_container_shape(self) -> None:
        container = compress(b"")
        assert len(container) == HEADER_SIZE
        assert container[:4] == MAGIC
        assert struct.unpack_from("<Q", container, 5)[0] == 0
        assert struct.unpack_from("<I", container, 13)[0] == zlib.crc32(b"")
        assert container[21:] == bytes(129)  # zeroed table, empty payload
        assert decompress(container) == b""

    def test_orig_size_is_u64_little_endian(self) -> None:
        data = b"x" * 300
        container = compress(data)
        raw = container[5:13]
        assert int.from_bytes(raw, "little") == 300
        assert raw == struct.pack("<Q", 300)
        assert raw[0] == 0x2C and raw[1] == 0x01  # 300 = 0x012C little-endian


class TestCorruptionMatrix:
    DATA = b"corruption matrix sample text " * 20

    def _container(self) -> bytes:
        return compress(self.DATA)

    def test_bad_magic(self) -> None:
        c = bytearray(self._container())
        c[0] = ord("X")
        with pytest.raises(BadMagicError):
            decompress(c)

    def test_unknown_version(self) -> None:
        c = bytearray(self._container())
        c[4] = 2
        with pytest.raises(UnsupportedVersionError):
            decompress(c)

    def test_truncated_header(self) -> None:
        with pytest.raises(TruncatedInputError):
            decompress(self._container()[:HEADER_SIZE - 1])

    def test_empty_and_tiny_inputs(self) -> None:
        with pytest.raises(TruncatedInputError):
            decompress(b"")
        with pytest.raises(TruncatedInputError):
            decompress(b"ZCC1\x01")

    def test_flipped_payload_bit_fails_payload_crc(self) -> None:
        c = bytearray(self._container())
        c[-1] ^= 0x01
        with pytest.raises(IntegrityError):
            decompress(c)

    def test_truncated_payload_fails_payload_crc_first(self) -> None:
        c = self._container()
        with pytest.raises(IntegrityError):
            decompress(c[:-4])  # fail-fast before decode, per locked order

    def test_stored_payload_crc_corrupted(self) -> None:
        c = bytearray(self._container())
        c[17] ^= 0xFF  # PAYLOAD_CRC field lives at bytes 17..21
        with pytest.raises(IntegrityError):
            decompress(c)

    def test_original_crc_corrupted_detected_after_decode(self) -> None:
        c = bytearray(self._container())
        c[13] ^= 0xFF  # ORIG_CRC field at bytes 13..17
        with pytest.raises(IntegrityError):
            decompress(c)

    def test_appended_garbage_rejected_as_trailing_data(self) -> None:
        c = self._container() + b"\x00" * 3
        # Payload CRC covers only [149:], so appended zeros change it first.
        # Rebuild the stored payload CRC so the stream survives to decode time.
        rebuilt = bytearray(c)
        rebuilt[17:21] = struct.pack("<I", zlib.crc32(bytes(rebuilt[HEADER_SIZE:])))
        with pytest.raises(CorruptedDataError):
            decompress(rebuilt)

    def test_oversized_declared_size_ends_truncated(self) -> None:
        c = bytearray(self._container())
        struct.pack_into("<Q", c, 5, 10_000_000)
        # payload CRC no longer matches? It does not cover ORIG_SIZE; decode
        # starts and hits EOF -> TruncatedInputError.
        with pytest.raises((TruncatedInputError, CorruptedDataError)):
            decompress(c)

    def test_kraft_violating_table_rejected(self) -> None:
        c = bytearray(compress(b"some data to have a payload"))
        bad_lengths = [0] * 258
        bad_lengths[65] = 1
        bad_lengths[66] = 1
        bad_lengths[67] = 1
        from huffman import serialize_table

        c[21:150] = serialize_table(bad_lengths)
        with pytest.raises(CorruptedDataError):
            decompress(c)

    def test_decompression_never_returns_partial_output_on_late_failure(self) -> None:
        c = bytearray(compress(self.DATA))
        c[13] ^= 0xFF  # late failure (orig CRC after full decode)
        result: list[bytes] = []
        try:
            result.append(decompress(c))
        except IntegrityError:
            pass
        assert not result


class TestTypeContract:
    def test_compress_rejects_non_bytes(self) -> None:
        for bad in ["string", 123, object(), None]:
            with pytest.raises(TypeError):
                compress(bad)  # type: ignore[arg-type]

    def test_decompress_rejects_non_bytes(self) -> None:
        for bad in ["string", 123, object(), None]:
            with pytest.raises(TypeError):
                decompress(bad)  # type: ignore[arg-type]

    def test_bytearray_and_memoryview_accepted(self) -> None:
        data = b"buffer protocol works"
        container = compress(data)
        assert len(container) > HEADER_SIZE
        assert decompress(bytearray(container)) == data
        assert decompress(memoryview(container)) == data
        assert compress(bytearray(data)) == container


def _codes_for(
    freqs: dict[int, int]
) -> tuple[list[int], list[tuple[int, int]]]:
    """Canonical codes for an explicit sparse frequency map (markers included)."""
    table = [0] * codec.NSYMBOLS
    for sym, count in freqs.items():
        table[sym] = count
    lengths = build_lengths(table)
    return lengths, canonical_codes(lengths)


def _hand_built_container(
    lengths: list[int], payload: bytes, orig_data: bytes
) -> bytes:
    """Assemble a container whose stored CRCs match its (possibly hostile) payload."""
    from huffman import serialize_table as _ser

    header = struct.pack(
        "<4sBQII",
        MAGIC,
        VERSION,
        len(orig_data),
        zlib.crc32(orig_data) & 0xFFFF_FFFF,
        zlib.crc32(payload) & 0xFFFF_FFFF,
    )
    return b"".join((header, _ser(lengths), payload))


class TestHostileButCrcValidPayloads:
    """Decode-loop defenses sit behind PAYLOAD_CRC, so corruption tests that
    merely flip bits never reach them. These tests hand-build containers whose
    checksums validate but whose token streams attack each decode guard."""

    def test_eof_during_extra_bits_is_truncated_input_error(self) -> None:
        # literal 'A', then SHORT marker: 15-bit offset ok, length field cut to
        # 4 of its 8 bits -> EOFError mid-token must surface as TruncatedInputError.
        lengths, codes = _codes_for({65: 1, 256: 1})
        w = BitWriter()
        code_a, n_a = codes[65]
        code_m, n_m = codes[256]
        w.write_bits(code_a, n_a)
        w.write_bits(code_m, n_m)
        w.write_bits(0, 15)
        w.write_bits(0b1010, 4)
        container = _hand_built_container(lengths, w.flush(), b"\x00" * 5)
        with pytest.raises(TruncatedInputError):
            decompress(container)

    def test_back_reference_before_start_rejected(self) -> None:
        lengths, codes = _codes_for({65: 1, 256: 1})
        w = BitWriter()
        code_a, n_a = codes[65]
        code_m, n_m = codes[256]
        w.write_bits(code_a, n_a)
        w.write_bits(code_m, n_m)
        w.write_bits(5, 15)  # dist-1 = 5 => dist 6, but only 1 byte produced
        w.write_bits(0, 8)
        container = _hand_built_container(lengths, w.flush(), b"\x00" * 4)
        with pytest.raises(CorruptedDataError, match="back-reference"):
            decompress(container)

    def test_match_overrunning_declared_size_rejected(self) -> None:
        lengths, codes = _codes_for({65: 2, 256: 1})
        w = BitWriter()
        code_a, n_a = codes[65]
        code_m, n_m = codes[256]
        w.write_bits(code_a, n_a)
        w.write_bits(code_a, n_a)
        w.write_bits(code_m, n_m)
        w.write_bits(0, 15)  # dist 1, valid here
        w.write_bits(0, 8)  # span 3 -> produced would reach 5 > ORIG_SIZE 4
        container = _hand_built_container(lengths, w.flush(), b"\x00" * 4)
        with pytest.raises(CorruptedDataError, match="overruns"):
            decompress(container)

    def test_invalid_huffman_code_rejected(self) -> None:
        lengths = [0] * codec.NSYMBOLS
        lengths[65] = 1  # single-symbol table; only bit '0' is a valid code
        w = BitWriter()
        w.write_bits(0b11111111, 8)
        container = _hand_built_container(lengths, w.flush(), b"\x00" * 3)
        with pytest.raises(CorruptedDataError, match="Huffman"):
            decompress(container)


class TestCrossModuleConsistency:
    def test_tokens_from_lz77_feed_codec_cleanly(self) -> None:
        data = b"consistency between modules matters" * 8
        syms, offs, lens = tokenize(data)
        assert len(syms) == len(offs) == len(lens)
        assert decompress(compress(data)) == data
