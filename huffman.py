"""Canonical Huffman coding with a 15-bit length cap enforced by package-merge.

Locked design (``ARCHITECTURE.md`` Section 6, Items 3/6/12/13/17):

- One canonical code space over an arbitrary alphabet (the codec uses 258 symbols:
  bytes 0-255 plus match markers 256/257 defined in ``lz77``).
- Only per-symbol code *lengths* are stored; codes are reconstructed canonically by
  sorting on ``(length, symbol)``. We deliberately do NOT implement RFC 1951's
  code-length RLE layer (its third Huffman alphabet).
- Codes are transmitted MSB-first (see ``bitstream``); this is not DEFLATE's
  LSB-first convention.
- The greedy Huffman tree is capped at ``MAX_CODE_LENGTH`` bits; when it exceeds the
  cap, optimal length-limited lengths come from the package-merge algorithm.
- Determinism: heap merges tie-break on an explicit insertion counter, never on
  hash/dict iteration order, so identical frequencies always produce identical
  lengths.

Depends only on ``bitstream`` (for the decoder's bit reads).
"""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Iterable, Sequence

from bitstream import BitReader

__all__ = [
    "MAX_CODE_LENGTH",
    "TABLE_BYTES",
    "CanonicalDecoder",
    "build_lengths",
    "canonical_codes",
    "parse_table",
    "serialize_table",
]

MAX_CODE_LENGTH = 15

#: Fixed container table size: 258 nibbles = symbols 0..255 + markers 256/257 (A1).
TABLE_BYTES = 129


def build_lengths(
    freqs: Sequence[int], max_length: int = MAX_CODE_LENGTH
) -> list[int]:
    """Return canonical Huffman code lengths for every symbol in ``freqs``.

    Symbols with zero frequency get length 0 (absent). A single distinct symbol is
    clamped to length 1 — the one deliberate intervention required to make the
    degenerate tree encodable. If the unconstrained greedy tree would exceed
    ``max_length``, package-merge produces the optimal length-limited assignment.
    """
    if max_length < 1:
        raise ValueError(f"max_length must be >= 1, got {max_length}")
    if any(f < 0 for f in freqs):
        raise ValueError("frequencies must be non-negative")
    active = [(sym, f) for sym, f in enumerate(freqs) if f > 0]
    alphabet_size = len(freqs)
    if not active:
        return [0] * alphabet_size
    if len(active) == 1:
        lengths = [0] * alphabet_size
        lengths[active[0][0]] = 1
        return lengths

    depths = _greedy_depths(active)
    if max(depths.values()) > max_length:
        result = _package_merge_lengths(active, max_length)
    else:
        result = depths
    _assert_kraft(result.values())
    return [result.get(sym, 0) for sym in range(alphabet_size)]


def _greedy_depths(active: list[tuple[int, int]]) -> dict[int, int]:
    """Unconstrained Huffman leaf depths via a min-heap of ``(freq, order, node)``."""
    children: list[tuple[int, int]] = []  # node id -> (left, right); leaves (-1, -1)
    heap: list[tuple[int, int, int]] = []
    leaf_node: dict[int, int] = {}
    counter = 0
    for sym, freq in active:  # symbol-sorted => deterministic push order
        node_id = len(children)
        children.append((-1, -1))
        leaf_node[sym] = node_id
        heap.append((freq, counter, node_id))
        counter += 1
    heapq.heapify(heap)
    while len(heap) > 1:
        f1, _, n1 = heapq.heappop(heap)
        f2, _, n2 = heapq.heappop(heap)
        parent = len(children)
        children.append((n1, n2))
        heapq.heappush(heap, (f1 + f2, counter, parent))
        counter += 1

    root = heap[0][2]
    depth_of: dict[int, int] = {root: 0}
    queue: deque[tuple[int, int]] = deque([(root, 0)])
    while queue:
        node, depth = queue.popleft()
        left, right = children[node]
        if left == -1:
            continue
        depth_of[left] = depth + 1
        depth_of[right] = depth + 1
        queue.append((left, depth + 1))
        queue.append((right, depth + 1))
    return {sym: depth_of[node] for sym, node in leaf_node.items()}


def _package_merge_lengths(
    active: list[tuple[int, int]], max_length: int
) -> dict[int, int]:
    """Optimal code lengths under ``max_length`` via package-merge.

    Standard formulation: level lists ``P_1..P_L`` where
    ``P_k = sorted(leaves + pairwise(P_{k-1}))`` and ``P_0 = []``; after the last
    level, the first ``2n - 2`` entries of ``P_L`` form the solution, and every leaf
    occurrence across those entries contributes one bit to that leaf's length.
    Sort key is ``(weight, member-tuple)`` so results are fully deterministic.
    """
    symbols = [sym for sym, _ in active]
    n = len(symbols)
    if n < 2:
        raise ValueError("package-merge needs at least two active symbols")
    if n > (1 << max_length):
        raise ValueError("alphabet too large for the requested maximum length")

    leaves: list[tuple[int, tuple[int, ...]]] = sorted(
        (freq, (sym,)) for sym, freq in active
    )

    def pairwise(
        items: list[tuple[int, tuple[int, ...]]],
    ) -> list[tuple[int, tuple[int, ...]]]:
        out: list[tuple[int, tuple[int, ...]]] = []
        for i in range(0, len(items) - 1, 2):
            w1, m1 = items[i]
            w2, m2 = items[i + 1]
            out.append((w1 + w2, m1 + m2))
        return out

    packages: list[tuple[int, tuple[int, ...]]] = []
    for _ in range(max_length):
        packages = sorted(leaves + pairwise(packages))

    needed = 2 * n - 2
    if len(packages) < needed:
        raise ValueError("package-merge produced too few packages")  # unreachable
    lengths = dict.fromkeys(symbols, 0)
    for _weight, members in packages[:needed]:
        for sym in members:
            lengths[sym] += 1
    return lengths


def canonical_codes(lengths: Sequence[int]) -> list[tuple[int, int]]:
    """Assign canonical codes from code lengths; returns ``(code, nbits)`` per symbol.

    Codes are assigned by ``(length ascending, symbol ascending)`` and transmitted
    MSB-first. Absent symbols map to ``(0, 0)``.
    """
    codes: list[tuple[int, int]] = [(0, 0)] * len(lengths)
    if any(l < 0 for l in lengths) or any(l > MAX_CODE_LENGTH for l in lengths):
        raise ValueError(
            f"code lengths must be within 0..{MAX_CODE_LENGTH}"
        )
    active = sorted((l, s) for s, l in enumerate(lengths) if l > 0)
    if not active:
        return codes
    code = 0
    prev_len = active[0][0]
    for length, sym in active:
        code <<= length - prev_len
        if code >> length:
            raise ValueError("code lengths violate the Kraft inequality")
        codes[sym] = (code, length)
        code += 1
        prev_len = length
    return codes


def serialize_table(lengths: Sequence[int]) -> bytes:
    """Pack code lengths into the fixed 129-byte container table (addendum A1).

    Byte ``i`` holds symbol ``2i`` in its high nibble and symbol ``2i+1`` in its low
    nibble; byte 128 holds markers 256/257. Lengths must already be within 0..15.
    """
    if len(lengths) != TABLE_BYTES * 2:
        raise ValueError(
            f"expected exactly {TABLE_BYTES * 2} code lengths, got {len(lengths)}"
        )
    out = bytearray(TABLE_BYTES)
    for i, length in enumerate(lengths):
        if not 0 <= length <= MAX_CODE_LENGTH:
            raise ValueError(f"code length {length} outside 0..{MAX_CODE_LENGTH}")
        if i % 2 == 0:
            out[i // 2] |= length << 4
        else:
            out[i // 2] |= length
    return bytes(out)


def parse_table(blob: bytes | bytearray | memoryview) -> list[int]:
    """Inverse of :func:`serialize_table`; raises ValueError on malformed input."""
    if len(blob) != TABLE_BYTES:
        raise ValueError(
            f"Huffman table must be exactly {TABLE_BYTES} bytes, got {len(blob)}"
        )
    view = memoryview(blob)
    lengths: list[int] = []
    for byte in view:
        lengths.append((byte >> 4) & 0xF)
        lengths.append(byte & 0xF)
    return lengths


class CanonicalDecoder:
    """First-code/count-per-length decoder over MSB-first bit reads."""

    __slots__ = ("_counts", "_first_code", "_first_index", "_max_length", "_symbols")

    def __init__(self, lengths: Sequence[int]) -> None:
        if any(l < 0 for l in lengths):
            raise ValueError("code lengths must be non-negative")
        active = sorted((l, s) for s, l in enumerate(lengths) if l > 0)
        self._symbols = [s for _l, s in active]
        self._max_length = active[-1][0] if active else 0
        if self._max_length > MAX_CODE_LENGTH:
            raise ValueError("table contains a code longer than the 15-bit cap")

        counts = [0] * (MAX_CODE_LENGTH + 1)
        for length, _sym in active:
            counts[length] += 1

        # A hostile/corrupt table must never construct a decoder that silently
        # returns plausible-but-wrong symbols: reject over-subscribed lengths.
        scaled = sum(counts[l] << (MAX_CODE_LENGTH - l) for l in range(1, MAX_CODE_LENGTH + 1))
        if scaled > 1 << MAX_CODE_LENGTH:
            raise ValueError("Huffman table violates the Kraft inequality")

        first_code = [0] * (MAX_CODE_LENGTH + 1)
        first_index = [0] * (MAX_CODE_LENGTH + 1)
        code = 0
        index = 0
        for length in range(1, MAX_CODE_LENGTH + 1):
            code <<= 1
            if counts[length]:
                first_code[length] = code
                first_index[length] = index
                index += counts[length]
            code += counts[length]

        self._counts = counts
        self._first_code = first_code
        self._first_index = first_index

    def decode(self, reader: BitReader) -> int:
        """Read one symbol.

        Raises EOFError via the reader on truncated input and ValueError when the
        consumed bits do not describe any valid code (corrupt stream).
        """
        code = 0
        for length in range(1, self._max_length + 1):
            code = (code << 1) | reader.read_bits(1)
            count = self._counts[length]
            if count:
                offset = code - self._first_code[length]
                if 0 <= offset < count:
                    return self._symbols[self._first_index[length] + offset]
        raise ValueError("bit stream contains an invalid Huffman code")


def _assert_kraft(lengths: Iterable[int]) -> None:
    """Exact-integer Kraft check: complete trees satisfy equality."""
    total = sum(1 << (MAX_CODE_LENGTH - length) for length in lengths)
    if total != 1 << MAX_CODE_LENGTH:
        raise AssertionError(
            f"Kraft sum is not 1 (got {total}/{1 << MAX_CODE_LENGTH})"
        )
