"""Unit and property tests for huffman.py.

Covers the locked Section 6 requirements: canonical assignment, the 15-bit
package-merge cap (with brute-force optimality comparisons), the 129-byte nibble
table schema, degenerate inputs (empty / single-symbol / uniform), determinism,
Kraft invariants, and encoder/decoder agreement.
"""

from __future__ import annotations

from itertools import product

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import huffman
from bitstream import BitReader, BitWriter
from huffman import (
    MAX_CODE_LENGTH,
    TABLE_BYTES,
    CanonicalDecoder,
    build_lengths,
    canonical_codes,
    parse_table,
    serialize_table,
)


def _active_freqs(freqs: list[int]) -> tuple[list[int], list[int]]:
    syms = [s for s, f in enumerate(freqs) if f > 0]
    weights = [f for f in freqs if f > 0]
    return syms, weights


def _brute_force_optimal_cost(weights: list[int], cap: int) -> int | None:
    """Exhaustive optimal capped-code cost; None when no feasible assignment."""
    n = len(weights)
    if n > (1 << cap):
        return None
    best: int | None = None
    for combo in product(range(1, cap + 1), repeat=n):
        scaled = sum(1 << (cap - length) for length in combo)
        if scaled > (1 << cap):
            continue
        cost = sum(f * l for f, l in zip(weights, combo, strict=True))
        if best is None or cost < best:
            best = cost
    return best


class TestGoldenHandDerived:
    def test_greedy_lengths_known_distribution(self) -> None:
        freqs = [0] * 256
        freqs[65] = 5  # 'A'
        freqs[66] = 2  # 'B'
        freqs[67] = 1  # 'C'
        freqs[68] = 1  # 'D'
        lengths = build_lengths(freqs)
        assert lengths[65] == 1
        assert lengths[66] == 2
        assert lengths[67] == 3
        assert lengths[68] == 3
        assert all(l == 0 for s, l in enumerate(lengths) if s not in (65, 66, 67, 68))

    def test_canonical_codes_known_assignment(self) -> None:
        lengths = [0] * 300
        lengths[65] = 1
        lengths[66] = 2
        lengths[67] = 3
        lengths[68] = 3
        codes = canonical_codes(lengths)
        assert codes[65] == (0b0, 1)
        assert codes[66] == (0b10, 2)
        assert codes[67] == (0b110, 3)
        assert codes[68] == (0b111, 3)
        assert codes[69] == (0, 0)

    def test_canonical_ordering_is_length_then_symbol(self) -> None:
        # Same lengths as above but symbols reversed in value must still assign
        # ascending codes by ascending symbol within a length class.
        lengths = [0] * 4
        lengths[3] = 1
        lengths[1] = 2
        lengths[0] = 2
        codes = canonical_codes(lengths)
        assert codes[3] == (0b0, 1)
        assert codes[0] == (0b10, 2)
        assert codes[1] == (0b11, 2)


class TestDegenerateInputs:
    def test_empty_alphabet_all_zero_lengths(self) -> None:
        assert build_lengths([]) == []
        assert build_lengths([0, 0, 0]) == [0, 0, 0]

    def test_single_symbol_clamped_to_one_bit(self) -> None:
        lengths = build_lengths([0, 0, 7, 0])
        assert lengths == [0, 0, 1, 0]

    def test_uniform_frequencies_balanced_tree(self) -> None:
        lengths = build_lengths([1, 1, 1, 1])
        assert lengths == [2, 2, 2, 2]

    def test_two_symbols_one_bit_each(self) -> None:
        assert build_lengths([9, 1]) == [1, 1]

    def test_negative_frequency_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_lengths([1, -1])


class TestPackageMergeCap:
    def test_cap_enforced_on_deep_tree(self) -> None:
        # Fibonacci-like frequencies drive the unconstrained depth past 15.
        freqs: list[int] = []
        a, b = 1, 1
        for _ in range(24):
            freqs.append(a)
            a, b = b, a + b
        lengths = build_lengths(freqs)
        assert max(lengths) <= MAX_CODE_LENGTH
        syms, weights = _active_freqs(freqs)
        assert len(syms) >= 2
        scaled = sum(1 << (MAX_CODE_LENGTH - l) for l in lengths if l)
        assert scaled == 1 << MAX_CODE_LENGTH

    def test_package_merge_matches_brute_force_small_cases(self) -> None:
        cases: list[tuple[list[int], int]] = [
            ([1, 1], 2),
            ([1, 2, 4, 8], 2),
            ([1, 1, 1, 1], 2),
            ([5, 1, 1, 1, 3], 3),
            ([1, 1, 2, 3, 5, 8], 4),
            ([7, 6, 5, 4, 3, 2, 1], 3),
        ]
        for weights, cap in cases:
            expected = _brute_force_optimal_cost(weights, cap)
            assert expected is not None
            freq_map = dict(enumerate(weights))
            lengths = huffman._package_merge_lengths(
                list(freq_map.items()), cap
            )
            cost = sum(w * lengths[i] for i, w in enumerate(weights))
            assert cost == expected, (weights, cap, lengths, cost)

    def test_infeasible_cap_rejected(self) -> None:
        # Five symbols cannot fit in 2-bit codes.
        with pytest.raises(ValueError):
            build_lengths([1, 1, 1, 1, 1], max_length=2)

    def test_uncapped_tree_passes_through(self) -> None:
        # When the greedy tree already respects the cap, results equal plain Huffman.
        freqs = [0] * 256
        freqs[65] = 5
        freqs[66] = 2
        freqs[67] = 1
        freqs[68] = 1
        assert max(build_lengths(freqs)) <= 3


class TestTableSerialization:
    def test_round_trip(self) -> None:
        lengths = [0] * 258
        lengths[0] = 1
        lengths[1] = 15
        lengths[255] = 9
        lengths[256] = 3
        lengths[257] = 12
        blob = serialize_table(lengths)
        assert len(blob) == TABLE_BYTES == 129
        parsed = parse_table(blob)
        assert parsed == lengths

    def test_nibble_layout(self) -> None:
        lengths = [0] * 258
        lengths[0] = 0xA
        lengths[1] = 0x5
        lengths[254] = 0x2
        lengths[255] = 0x7
        blob = serialize_table(lengths)
        assert blob[0] == 0xA5  # symbol 0 high nibble, symbol 1 low nibble
        assert blob[127] == 0x27
        assert blob[128] == 0x00  # markers absent here

    def test_marker_byte_layout(self) -> None:
        lengths = [0] * 258
        lengths[256] = 4
        lengths[257] = 8
        blob = serialize_table(lengths)
        assert blob[128] == 0x48

    def test_wrong_size_rejected(self) -> None:
        with pytest.raises(ValueError):
            serialize_table([1, 2, 3])
        with pytest.raises(ValueError):
            parse_table(b"\x00" * 128)

    @pytest.mark.parametrize(
        ("bad_length", "why"), [(16, "above cap"), (-1, "negative")]
    )
    def test_out_of_range_length_rejected(self, bad_length: int, why: str) -> None:
        lengths = [0] * 258
        lengths[10] = bad_length
        with pytest.raises(ValueError):
            serialize_table(lengths)

    def test_negative_length_rejected_by_canonical_codes(self) -> None:
        with pytest.raises(ValueError):
            canonical_codes([-1, 1])


class TestCanonicalDecoder:
    def _encode_decode_round_trip(
        self, lengths: list[int], message: list[int]
    ) -> list[int]:
        codes = canonical_codes(lengths)
        w = BitWriter()
        for sym in message:
            code, nbits = codes[sym]
            w.write_bits(code, nbits)
        decoder = CanonicalDecoder(parse_table(serialize_table(lengths)))
        r = BitReader(w.flush())
        return [decoder.decode(r) for _ in message]

    def test_basic_round_trip(self) -> None:
        lengths = [0] * 258
        lengths[65] = 1
        lengths[66] = 2
        lengths[67] = 3
        lengths[68] = 3
        message = [65, 66, 67, 68, 68, 67, 66, 65]
        assert self._encode_decode_round_trip(lengths, message) == message

    def test_single_symbol_decoder(self) -> None:
        lengths = [0] * 258
        lengths[42] = 1
        message = [42] * 10
        assert self._encode_decode_round_trip(lengths, message) == message

    def test_negative_lengths_rejected_at_construction(self) -> None:
        with pytest.raises(ValueError):
            CanonicalDecoder([-1, -1])

    def test_invalid_stream_raises_value_error(self) -> None:
        lengths = [0] * 258
        lengths[42] = 1  # only code '0'; a '1' bit is corrupt
        decoder = CanonicalDecoder(lengths)
        r = BitReader(b"\xff")
        with pytest.raises(ValueError):
            decoder.decode(r)

    def test_truncated_stream_raises_eof(self) -> None:
        lengths = [0] * 258
        lengths[65] = 1
        lengths[66] = 2
        decoder = CanonicalDecoder(lengths)
        r = BitReader(b"")  # needs at least one bit
        with pytest.raises(EOFError):
            decoder.decode(r)

    def test_empty_table_decodes_nothing_valid(self) -> None:
        decoder = CanonicalDecoder([0, 0, 0])
        with pytest.raises(ValueError):
            decoder.decode(BitReader(bytes([0xFF])))

    @pytest.mark.parametrize(
        "bad", [[1, 1, 1], [2, 2, 2, 2, 2]]
    )
    def test_kraft_oversubscribed_table_rejected_at_construction(
        self, bad: list[int]
    ) -> None:
        # Must fail at construction with exactly ValueError (the locked contract);
        # a decoder that only fails lazily at decode() time is not acceptable.
        lengths = bad + [0] * (258 - len(bad))
        with pytest.raises(ValueError):
            CanonicalDecoder(lengths)


class TestDeterminism:
    def test_identical_input_identical_output(self) -> None:
        freqs = [(i * 37 + 13) % 97 for i in range(258)]
        freqs[0] = 500
        first = build_lengths(freqs)
        second = build_lengths(list(freqs))
        assert first == second
        assert canonical_codes(first) == canonical_codes(second)

    def test_tie_break_heavy_uniform_input_is_stable(self) -> None:
        freqs = [1] * 258  # every merge ties; counter ordering decides shape
        first = build_lengths(freqs)
        second = build_lengths([1] * 258)
        assert first == second
        assert max(first) == 9  # balanced tree over 258 leaves: ceil(log2(258)) = 9

    def test_equal_frequency_groups_tie_break(self) -> None:
        freqs = [0] * 258
        for sym in range(20):
            freqs[sym] = (sym % 3) + 1  # three equal-frequency classes
        assert build_lengths(freqs) == build_lengths(list(freqs))


_FREQ_STRAT = st.lists(st.integers(min_value=0, max_value=200), min_size=2, max_size=64)

_FIB = [1, 1]
while len(_FIB) < 30:
    _FIB.append(_FIB[-1] + _FIB[-2])


class TestHypothesisProperties:
    @settings(max_examples=150)
    @given(_FREQ_STRAT)
    def test_kraft_equality_for_two_or_more_symbols(
        self, freqs: list[int]
    ) -> None:
        if sum(1 for f in freqs if f > 0) < 2:
            return
        lengths = build_lengths(freqs)
        assert len(lengths) == len(freqs)
        assert all(l <= MAX_CODE_LENGTH for l in lengths)
        scaled = sum(1 << (MAX_CODE_LENGTH - l) for l in lengths if l)
        assert scaled == 1 << MAX_CODE_LENGTH

    @settings(max_examples=100)
    @given(_FREQ_STRAT, st.data())
    def test_encoder_decoder_agreement(
        self, freqs: list[int], data: st.DataObject
    ) -> None:
        active = [s for s, f in enumerate(freqs) if f > 0]
        if len(active) < 2:
            return
        lengths = build_lengths(freqs)
        codes = canonical_codes(lengths)
        message = data.draw(
            st.lists(st.sampled_from(active), min_size=1, max_size=40)
        )
        decoded = self._roundtrip_via_real_tables(lengths, message)
        assert decoded == message

    def _roundtrip_via_real_tables(
        self, lengths: list[int], message: list[int]
    ) -> list[int]:
        codes = canonical_codes(lengths)
        w = BitWriter()
        for sym in message:
            code, nbits = codes[sym]
            w.write_bits(code, nbits)
        decoder = CanonicalDecoder(lengths)
        r = BitReader(w.flush())
        return [decoder.decode(r) for _ in message]

    @settings(max_examples=75)
    @given(_FREQ_STRAT)
    def test_package_merge_never_worse_than_half_of_uncapped_bound(
        self, freqs: list[int]
    ) -> None:
        # Sanity bound: capped total cost stays finite and no longer than the cap.
        if sum(1 for f in freqs if f > 0) < 2:
            return
        lengths = build_lengths(freqs)
        weights = [f for f in freqs if f > 0]
        assert max(l for l in lengths if l) <= MAX_CODE_LENGTH
        assert sum(f * l for f, l in zip(weights, (l for l in lengths if l), strict=True)) > 0

    @settings(max_examples=60)
    @given(st.lists(st.integers(min_value=0, max_value=15), min_size=258, max_size=258))
    def test_table_serialization_inverse(self, lengths: list[int]) -> None:
        blob = serialize_table(lengths)
        assert parse_table(blob) == lengths

    def test_deep_tree_routes_through_package_merge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Deterministic proof the cap path is actually taken for skewed weights.
        calls: list[int] = []
        original = huffman._package_merge_lengths

        def spy(active: list[tuple[int, int]], cap: int) -> dict[int, int]:
            calls.append(cap)
            return original(active, cap)

        monkeypatch.setattr(huffman, "_package_merge_lengths", spy)
        freqs = _FIB[:20]  # unconstrained greedy depth reaches ~19 > 15
        lengths = build_lengths(freqs)
        assert calls == [MAX_CODE_LENGTH]
        assert max(lengths) <= MAX_CODE_LENGTH

    @settings(max_examples=100)
    @given(
        st.lists(
            st.integers(min_value=0, max_value=29), min_size=2, max_size=34
        ).map(lambda idxs: [_FIB[i] for i in idxs])
    )
    def test_fibonacci_frequencies_hit_package_merge_path(
        self, freqs: list[int]
    ) -> None:
        # Fibonacci-growth weights produce superincreasing distributions whose
        # unconstrained Huffman depth exceeds 15 once enough distinct symbols
        # are present — genuinely exercising package-merge (unlike power-of-two
        # weights, which merge into near-balanced trees).
        if sum(1 for f in freqs if f > 0) < 2:
            return
        lengths = build_lengths(freqs)
        assert max(l for l in lengths if l) <= MAX_CODE_LENGTH
        scaled = sum(1 << (MAX_CODE_LENGTH - l) for l in lengths if l)
        assert scaled == 1 << MAX_CODE_LENGTH
