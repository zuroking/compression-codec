"""Unit and property tests for lz77.py.

Covers the locked Section 7 requirements: window-bound matching (offsets <= 32768),
SHORT/LONG token layouts with A2 field encoding, greedy emission with splitting,
pure lookup semantics of find_best_match, overlap-safe copies, determinism, and
exact agreement with a naive reference matcher on inputs small enough that neither
MAX_CHAIN_DEPTH nor NICE_LEN can bind.
"""

from __future__ import annotations

import hashlib
from array import array

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from lz77 import (
    HASH_MULTIPLIER,
    LONG_MARKER,
    MAX_CHAIN_DEPTH,
    MAX_LONG_LEN,
    MAX_SHORT_LEN,
    MIN_MATCH,
    NICE_LEN,
    SHORT_MARKER,
    WINDOW_SIZE,
    copy_match_at,
    find_best_match,
    hash_key,
    hash_of,
    insert_position,
    reconstruct,
    tokenize,
)

_MD5_FILLER = b"".join(
    hashlib.md5(i.to_bytes(4, "big")).digest() for i in range(4096)
)


def _build_chains(data: bytes, upto: int) -> tuple[dict[int, int], list[int]]:
    head: dict[int, int] = {}
    prev: list[int] = [-1] * WINDOW_SIZE
    for p in range(upto):
        insert_position(data, p, head, prev)
    return head, prev


class TestHashGolden:
    def test_pinned_multiplicative_hash_values(self) -> None:
        # Values produced by this exact implementation; pin them so any change to
        # the hash function is a visible, deliberate format-affecting event.
        assert hash_of(hash_key(0x61, 0x62, 0x63)) == 17421
        assert hash_of(hash_key(0x00, 0x00, 0x00)) == 0
        assert hash_of(hash_key(0xFF, 0xFF, 0xFF)) == 2404

    def test_key_composition(self) -> None:
        assert hash_key(1, 2, 3) == 0x010203

    @given(
        st.integers(0, 255),
        st.integers(0, 255),
        st.integers(0, 255),
    )
    def test_hash_in_bucket_range(self, a: int, b: int, c: int) -> None:
        h = hash_of(hash_key(a, b, c))
        assert 0 <= h <= 0x7FFF


class TestFindBestMatch:
    def test_no_history_no_match(self) -> None:
        head, prev = _build_chains(b"abc", 0)
        assert find_best_match(b"abc", 0, head, prev) is None

    def test_short_tail_returns_none(self) -> None:
        data = b"abcdef"
        head, prev = _build_chains(data, len(data))
        assert find_best_match(data, 4, head, prev) is None  # only 2 bytes left

    def test_simple_repeat(self) -> None:
        data = b"abcabcabc"
        head, prev = _build_chains(data, 3)
        result = find_best_match(data, 3, head, prev)
        assert result == (3, 6)  # dist 3, extends to end

    def test_prefers_longest_match(self) -> None:
        data = b"abcd" * 10
        head, prev = _build_chains(data, 4)
        result = find_best_match(data, 4, head, prev)
        assert result == (4, 36)

    def test_offset_never_exceeds_window(self) -> None:
        pattern = bytes([1, 2, 3, 4, 5])
        filler = _MD5_FILLER[:40_000]
        data = pattern + filler + pattern
        pos = len(data) - len(pattern)
        head, prev = _build_chains(data, pos)
        result = find_best_match(data, pos, head, prev)
        # The identical copy sits 40_000 back — outside the window; whatever is
        # returned must respect the bound.
        assert result is None or result[0] <= WINDOW_SIZE
        assert result != (40_000, len(pattern))

    def test_match_at_deep_window_edge(self) -> None:
        pattern = bytes([1, 2, 3, 4, 5])
        filler = _MD5_FILLER[:29_995]
        data = pattern + filler + pattern
        pos = len(data) - len(pattern)
        head, prev = _build_chains(data, pos)
        assert find_best_match(data, pos, head, prev) == (30_000, 5)

    def test_lookup_is_pure(self) -> None:
        data = b"abcabcabc"
        head, prev = _build_chains(data, 3)
        head_before = dict(head)
        prev_before = list(prev)
        find_best_match(data, 3, head, prev)
        assert head == head_before
        assert prev == prev_before


def _naive_best(data: bytes | bytearray, pos: int) -> tuple[int, int] | None:
    """O(n^2) reference matcher: smallest dist among maximal-length matches."""
    best_len = MIN_MATCH - 1
    best_dist = 0
    for dist in range(1, min(WINDOW_SIZE, pos) + 1):
        length = 0
        while (
            pos + length < len(data)
            and data[pos - dist + length] == data[pos + length]
        ):
            length += 1
        if length > best_len:
            best_len = length
            best_dist = dist
    return (best_dist, best_len) if best_dist else None


_TWO_SYMBOL_DATA = st.lists(st.sampled_from([97, 98]), max_size=64).map(bytes)


class TestAgainstNaiveMatcher:
    @settings(max_examples=300)
    @given(_TWO_SYMBOL_DATA)
    def test_exact_agreement_when_limits_cannot_bind(self, data: bytes) -> None:
        # With n <= 64 every chain has <= 63 candidates (< MAX_CHAIN_DEPTH) and
        # no possible match reaches NICE_LEN, so the optimized matcher must agree
        # exactly with the naive reference, including tie-breaking.
        for pos in range(len(data) + 1):
            head, prev = _build_chains(data, pos)
            assert find_best_match(data, pos, head, prev) == _naive_best(data, pos)


class TestTokenize:
    def test_empty_input(self) -> None:
        s, o, l = tokenize(b"")
        assert len(s) == len(o) == len(l) == 0

    @pytest.mark.parametrize("data", [b"a", b"ab"])
    def test_below_min_match_all_literals(self, data: bytes) -> None:
        s, o, l = tokenize(data)
        assert list(s) == list(data)
        assert list(o) == [0] * len(data)
        assert list(l) == [0] * len(data)

    def test_repeat_finds_distance_three(self) -> None:
        s, o, l = tokenize(b"abcabc")
        assert list(s)[:3] == [97, 98, 99]
        assert s[3] == SHORT_MARKER
        assert o[3] == 2  # dist 3 stored as dist-1
        assert l[3] == 0  # length 3 stored as len-3

    def test_long_run_uses_long_form_and_splits(self) -> None:
        s, o, l = tokenize(b"x" * 70_000)
        assert list(s) == [ord("x"), LONG_MARKER, LONG_MARKER]
        assert list(l) == [0, 65_535, 4458]  # len-3 encoding: 65_538 and 4_461
        assert list(o) == [0, 0, 0]  # dist 1 everywhere
        assert reconstruct(s, o, l) == b"x" * 70_000

    def test_split_spans_respect_caps(self) -> None:
        s, o, l = tokenize(b"y" * (MAX_LONG_LEN * 2 + 100))
        spans = [length + MIN_MATCH for sym, length in zip(s, l) if sym >= SHORT_MARKER]
        assert all(span <= MAX_LONG_LEN for span in spans)
        assert sum(spans) == MAX_LONG_LEN * 2 + 99  # first byte stays literal

    @pytest.mark.parametrize(
        "run_len",
        [65_538, 65_539, 65_540, 65_541, MAX_LONG_LEN * 2 + 1, MAX_LONG_LEN * 2 + 2],
    )
    def test_split_remainder_never_below_min_match(self, run_len: int) -> None:
        # Remainders of 1 or 2 after a full LONG chunk previously crashed the
        # encoder; every split must keep all spans within [3, 65538].
        data = b"z" * run_len
        s, o, l = tokenize(data)
        for sym, off, length in zip(s, o, l, strict=True):
            if sym >= SHORT_MARKER:
                span = length + MIN_MATCH
                assert MIN_MATCH <= span <= MAX_LONG_LEN
        assert reconstruct(s, o, l) == data

    def test_window_edge_token_from_full_pipeline(self) -> None:
        pattern = bytes([1, 2, 3, 4, 5])
        filler = _MD5_FILLER[:32_763]
        data = pattern + filler + pattern
        s, o, l = tokenize(data)
        assert max(o) == 32_767  # offset 32_768 == window limit, reachable
        assert reconstruct(s, o, l) == data

    def test_deterministic_output(self) -> None:
        data = b"the quick brown fox jumps over the lazy dog" * 20
        first = tokenize(data)
        second = tokenize(data)
        assert first == second


class TestCopyMatchAt:
    def test_non_overlapping_copy(self) -> None:
        # dist 5: position 11 copies from index 6 ('w'); buffer preallocated.
        buf = bytearray(b"hello world\x00\x00\x00\x00\x00")
        copy_match_at(buf, 11, 5, 5)
        assert buf == b"hello worldworld"

    def test_overlapping_dist_one(self) -> None:
        buf = bytearray(b"x\x00\x00\x00\x00\x00\x00\x00\x00\x00")
        copy_match_at(buf, 1, 1, 9)
        assert buf == b"xxxxxxxxxx"

    def test_overlapping_pattern_period_three(self) -> None:
        buf = bytearray(b"abc\x00\x00\x00\x00\x00\x00\x00")
        copy_match_at(buf, 3, 3, 7)
        assert buf == b"abcabcabca"

    def test_invalid_back_reference_raises(self) -> None:
        buf = bytearray(b"ab")
        with pytest.raises(ValueError):
            copy_match_at(buf, 1, 2, 3)  # dist beyond produced prefix
        with pytest.raises(ValueError):
            copy_match_at(buf, 2, 0, 3)  # dist must be positive

    def test_buffer_overrun_raises(self) -> None:
        buf = bytearray(b"abc")  # no room beyond index 3
        with pytest.raises(ValueError):
            copy_match_at(buf, 3, 1, 5)


class TestReconstructValidation:
    def test_unknown_symbol_rejected(self) -> None:
        with pytest.raises(ValueError):
            reconstruct(array("H", [258]), array("H", [0]), array("H", [0]))

    def test_minimum_match_row_is_valid(self) -> None:
        # offs/lens of 0 on a match row mean dist 1 / span 3 — legal per A2.
        # It must follow a literal, or there is nothing to reference.
        assert reconstruct(
            array("H", [0x41, SHORT_MARKER]), array("H", [0, 0]), array("H", [0, 0])
        ) == b"AAAA"


_TEXT_LIKE = st.lists(
    st.sampled_from(b"abcdefgh "), max_size=1500
).map(bytes)


class TestHypothesisRoundTrips:
    @settings(max_examples=200)
    @given(st.binary(max_size=2000))
    def test_round_trip_random_binary(self, data: bytes) -> None:
        s, o, l = tokenize(data)
        assert reconstruct(s, o, l) == data

    @settings(max_examples=200)
    @given(_TEXT_LIKE)
    def test_round_trip_text_like(self, data: bytes) -> None:
        s, o, l = tokenize(data)
        assert reconstruct(s, o, l) == data

    @settings(max_examples=75)
    @given(st.integers(min_value=0, max_value=3000))
    def test_round_trip_highly_repetitive(self, k: int) -> None:
        data = b"ab" * k + b"a" * (k % 7)
        s, o, l = tokenize(data)
        assert reconstruct(s, o, l) == data

    @settings(max_examples=150)
    @given(st.binary(min_size=1, max_size=800))
    def test_token_triple_invariants(self, data: bytes) -> None:
        s, o, l = tokenize(data)
        assert len(s) == len(o) == len(l)
        for sym, off, length in zip(s, o, l, strict=True):
            if sym < SHORT_MARKER:
                assert off == 0 and length == 0
            else:
                assert sym in (SHORT_MARKER, LONG_MARKER)
                assert 1 <= off + 1 <= WINDOW_SIZE
                span = length + MIN_MATCH
                if sym == SHORT_MARKER:
                    assert MIN_MATCH <= span <= MAX_SHORT_LEN
                else:
                    assert MAX_SHORT_LEN < span <= MAX_LONG_LEN

    @settings(max_examples=50)
    @given(st.binary(min_size=1, max_size=500))
    def test_matches_reference_within_window(self, data: bytes) -> None:
        # Every emitted offset must point at bytes that actually match.
        s, o, l = tokenize(data)
        out = bytearray()
        for sym, off, length in zip(s, o, l, strict=True):
            if sym < SHORT_MARKER:
                out.append(sym)
            else:
                dist = off + 1
                span = length + MIN_MATCH
                assert dist <= len(out)
                src = out[len(out) - dist :]
                expected = (src * (span // dist + 1))[:span]
                out += expected
        assert bytes(out) == data
