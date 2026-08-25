"""Unit and property tests for bitstream.py (MSB-first bit I/O).

``bitstream.py`` carries the enhanced review checklist (Section 3): off-by-one bit
errors here corrupt everything above it, so this suite covers every bit-boundary edge
case named in the architecture plus hypothesis round-trip properties.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from bitstream import BitReader, BitWriter


class TestBitWriterGolden:
    def test_single_bits_msb_first(self) -> None:
        w = BitWriter()
        w.write_bits(0b101, 3)
        w.write_bits(0b01, 2)
        # stream: 1 0 1 0 1 + zero padding -> 1010 1000
        assert w.flush() == bytes([0b10101000])

    def test_exactly_eight_bits(self) -> None:
        w = BitWriter()
        w.write_bits(0xFF, 8)
        assert w.flush() == bytes([0xFF])

    def test_nine_bits_spans_two_bytes(self) -> None:
        w = BitWriter()
        w.write_bits(0b100000001, 9)
        # stream: 10000000 | remaining bit 1 zero-padded -> 10000000 => 0x80 0x80
        assert w.flush() == bytes([0x80, 0x80])

    def test_zero_bit_write_is_noop(self) -> None:
        w = BitWriter()
        w.write_bits(0, 0)
        assert w.flush() == b""
        assert w.pending_bits == 0

    def test_flush_on_byte_boundary_pads_nothing(self) -> None:
        w = BitWriter()
        w.write_bits(0xAB, 8)
        w.write_bits(0xCD, 8)
        assert w.flush() == bytes([0xAB, 0xCD])

    def test_flush_resets_writer(self) -> None:
        w = BitWriter()
        w.write_bits(0b1111111, 7)
        first = w.flush()
        assert first == bytes([0xFE])
        assert w.flush() == b""
        assert w.byte_length == 0
        assert w.pending_bits == 0
        w.write_bits(0b1, 1)  # writer is reusable after flush
        assert w.flush() == bytes([0x80])


class TestBitWriterValidation:
    @pytest.mark.parametrize("n", [-1, 33, 64])
    def test_rejects_bad_width(self, n: int) -> None:
        with pytest.raises(ValueError):
            BitWriter().write_bits(0, n)

    @pytest.mark.parametrize(
        ("value", "n"), [(1, 0), (-1, 4), (2, 1), (256, 8)]
    )
    def test_rejects_value_not_fitting(self, value: int, n: int) -> None:
        with pytest.raises(ValueError):
            BitWriter().write_bits(value, n)

    def test_failed_write_leaves_writer_unchanged(self) -> None:
        w = BitWriter()
        w.write_bits(0b101, 3)
        with pytest.raises(ValueError):
            w.write_bits(2, 1)  # does not fit
        with pytest.raises(ValueError):
            w.write_bits(0, 33)  # width out of range
        w.write_bits(0b01, 2)
        # pending state from before the failed writes must be intact: 101 01 + pad
        assert w.flush() == bytes([0b10101000])


class TestByteAlignedWrites:
    def test_aligned_fast_path_matches_manual(self) -> None:
        w = BitWriter()
        w.write_byte_aligned(b"ZCC1")
        assert w.flush() == b"ZCC1"

    def test_mid_stream_continues_after_partial_byte(self) -> None:
        w = BitWriter()
        w.write_bits(0b1, 1)
        w.write_byte_aligned(b"\xff")
        # bits: 1 then 11111111 => 11111111 1(+pad 0000000)
        assert w.flush() == bytes([0xFF, 0x80])

    def test_accepts_bytearray_and_memoryview(self) -> None:
        ba = bytearray(b"\x12\x34")
        mv = memoryview(b"\x56")
        w = BitWriter()
        w.write_byte_aligned(ba)
        w.write_byte_aligned(mv)
        assert w.flush() == b"\x12\x34\x56"


class TestBitReaderEdges:
    def test_empty_buffer(self) -> None:
        r = BitReader(b"")
        assert r.bits_remaining == 0
        assert r.read_bits(0) == 0
        with pytest.raises(EOFError):
            r.read_bits(1)

    def test_read_past_end_partial_byte(self) -> None:
        r = BitReader(bytes([0b11100000]))
        assert r.read_bits(5) == 0b11100
        assert r.bits_remaining == 3
        with pytest.raises(EOFError):
            r.read_bits(4)  # only 3 left
        assert r.read_bits(3) == 0  # exact remainder still readable

    @pytest.mark.parametrize("n", [-1, 33])
    def test_reader_rejects_bad_width(self, n: int) -> None:
        with pytest.raises(ValueError):
            BitReader(b"payload bytes").read_bits(n)

    @pytest.mark.parametrize("wrapper", [bytes, bytearray, memoryview])
    def test_accepts_all_buffer_types(
        self, wrapper: type[bytes] | type[bytearray] | type[memoryview]
    ) -> None:
        source = b"\xa5\x5a"
        r = BitReader(wrapper(source))
        assert r.read_bits(16) == 0xA55A
        assert r.bits_remaining == 0

    def test_multi_byte_read(self) -> None:
        r = BitReader(bytes([0x12, 0x34]))
        assert r.read_bits(16) == 0x1234

    def test_unaligned_then_bits_across_byte_boundary(self) -> None:
        r = BitReader(bytes([0b10101010, 0xFF]))
        assert r.read_bits(3) == 0b101
        value = r.read_bits(13)  # low 5 bits of byte0, then all 8 bits of byte1
        assert value == ((0xAA & 0x1F) << 8) | 0xFF

    def test_bits_remaining_counts_padding_bits(self) -> None:
        r = BitReader(bytes([0x80]))  # one real bit + 7 padding bits
        assert r.read_bits(1) == 1
        assert r.bits_remaining == 7  # padding bits are visible but ignorable


class TestReadByteAligned:
    def test_requires_alignment(self) -> None:
        r = BitReader(b"abcd")
        r.read_bits(3)
        with pytest.raises(ValueError):
            r.read_byte_aligned(1)

    def test_zero_bytes_returns_empty(self) -> None:
        assert BitReader(b"abc").read_byte_aligned(0) == b""

    def test_reads_exact_bytes(self) -> None:
        r = BitReader(b"abcdef")
        assert r.read_byte_aligned(2) == b"ab"
        assert r.read_byte_aligned(4) == b"cdef"
        assert r.bits_remaining == 0

    def test_overrun_raises_and_does_not_consume(self) -> None:
        r = BitReader(b"abc")
        with pytest.raises(EOFError):
            r.read_byte_aligned(4)
        assert r.bits_remaining == 24

    def test_negative_count_raises(self) -> None:
        with pytest.raises(ValueError):
            BitReader(b"x").read_byte_aligned(-1)


class TestRoundTrips:
    SEQUENCE: list[tuple[int, int]] = [
        (0b110, 3),
        (0b0, 1),
        (0xFFFF, 16),
        (0b01, 2),
        (0x7F, 7),
        (0xDEADBEEF, 32),
    ]

    def test_known_sequence_round_trip(self) -> None:
        w = BitWriter()
        for value, n in self.SEQUENCE:
            w.write_bits(value, n)
        blob = w.flush()
        r = BitReader(blob)
        for value, n in self.SEQUENCE:
            assert r.read_bits(n) == value
        leftover = r.bits_remaining
        assert 0 <= leftover < 8

    def test_bit_by_bit_equals_concatenated_stream(self) -> None:
        w = BitWriter()
        expected: list[int] = []
        for value, n in self.SEQUENCE:
            for i in range(n - 1, -1, -1):
                bit = (value >> i) & 1
                expected.append(bit)
                w.write_bits(bit, 1)
        r = BitReader(w.flush())
        actual = [r.read_bits(1) for _ in range(len(expected))]
        assert actual == expected


_MASK32 = (1 << 32) - 1
_WIDTH = st.integers(min_value=0, max_value=32)


class TestHypothesisProperties:
    @settings(max_examples=200)
    @given(st.lists(st.tuples(st.integers(0, _MASK32), _WIDTH), max_size=60))
    def test_write_then_read_round_trip(
        self, pairs: list[tuple[int, int]]
    ) -> None:
        values = [v & ((1 << n) - 1) if n else 0 for v, n in pairs]
        w = BitWriter()
        total_bits = 0
        for v, n in zip(values, [n for _, n in pairs], strict=True):
            w.write_bits(v, n)
            total_bits += n
        blob = w.flush()
        assert len(blob) * 8 == total_bits + ((8 - total_bits % 8) % 8)
        r = BitReader(blob)
        for v, n in zip(values, [n for _, n in pairs], strict=True):
            assert r.read_bits(n) == v
        assert r.bits_remaining < 8

    @settings(max_examples=100)
    @given(st.data())
    def test_grouping_independence(self, data: st.DataObject) -> None:
        # The same bit sequence read in different groupings must give identical
        # concatenations — catches MSB/LSB orientation slips.
        nbits = data.draw(st.integers(min_value=1, max_value=32))
        raw = data.draw(st.integers(min_value=0, max_value=(1 << nbits) - 1))
        w = BitWriter()
        w.write_bits(raw, nbits)
        blob = w.flush()

        direct = BitReader(blob).read_bits(nbits)
        split_at = data.draw(st.integers(min_value=0, max_value=nbits))
        r = BitReader(blob)
        hi = r.read_bits(split_at)
        lo = r.read_bits(nbits - split_at)
        assert (hi << (nbits - split_at)) | lo == direct == raw

    @settings(max_examples=50)
    @given(st.binary(max_size=64))
    def test_byte_aligned_identity_when_aligned(self, payload: bytes) -> None:
        w = BitWriter()
        w.write_byte_aligned(payload)
        assert w.flush() == payload

    @settings(max_examples=75)
    @given(
        st.binary(max_size=16),
        st.integers(min_value=0, max_value=7),
    )
    def test_mixed_writes_round_trip_through_reader(
        self, chunk: bytes, lead_bits: int
    ) -> None:
        lead_value = 0x7F & ((1 << lead_bits) - 1)  # always fits lead_bits
        w = BitWriter()
        w.write_bits(lead_value, lead_bits)
        w.write_byte_aligned(chunk)
        blob = w.flush()
        r = BitReader(blob)
        assert r.read_bits(lead_bits) == lead_value
        # The chunk's bits are NOT byte-aligned in the stream when lead_bits is
        # odd-aligned; they must be read back as raw bits, not read_byte_aligned.
        r2_bits = BitReader(blob)
        assert r2_bits.read_bits(lead_bits) == lead_value
        for expected_byte in chunk:
            assert r2_bits.read_bits(8) == expected_byte
        assert r2_bits.bits_remaining < 8
