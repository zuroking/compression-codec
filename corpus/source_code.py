"""MSB-first bit-level I/O primitives.

Every multi-bit value in this codec is packed MSB-first inside each byte
(``ARCHITECTURE.md`` Section 5, locked Item 12). This is a deliberate deviation from
RFC 1951/DEFLATE, which packs LSB-first: do not port DEFLATE bit-twiddling snippets
without adjusting them.

This module is a pure I/O primitive. It depends on nothing else in this project and
must never import ``huffman``/``lz77``/``codec``.
"""

from __future__ import annotations

__all__ = ["BitReader", "BitWriter"]

ByteData = bytes | bytearray | memoryview

_MASKS: tuple[int, ...] = tuple((1 << k) - 1 for k in range(9))


class BitWriter:
    """Accumulates bits MSB-first into an in-memory buffer.

    Bits are appended left-to-right within each byte; ``flush()`` zero-pads the final
    partial byte and returns the accumulated bytes, resetting the writer so it can be
    reused for another stream.
    """

    __slots__ = ("_buf", "_nbits", "_pending")

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pending = 0  # unconsumed bits, right-aligned
        self._nbits = 0  # number of valid bits in ``_pending`` (0..7 between calls)

    @property
    def pending_bits(self) -> int:
        """Bits written but not yet flushed into whole bytes (always 0..7)."""
        return self._nbits

    @property
    def byte_length(self) -> int:
        """Number of complete bytes currently accumulated."""
        return len(self._buf)

    def write_bits(self, value: int, n: int) -> None:
        """Append ``n`` bits of ``value``, MSB first.

        ``value`` must fit in ``n`` unsigned bits — it is never truncated.

        Raises ValueError if ``n`` is outside 0..32 or ``value`` does not fit in
        ``n`` unsigned bits. Writing 0 bits is a no-op and requires ``value == 0``.
        """
        if n < 0 or n > 32:
            raise ValueError(f"bit count must be in range 0..32, got {n}")
        if value < 0 or value.bit_length() > n:
            raise ValueError(f"value {value} does not fit in {n} unsigned bit(s)")
        self._pending = (self._pending << n) | value
        self._nbits += n
        while self._nbits >= 8:
            self._nbits -= 8
            self._buf.append((self._pending >> self._nbits) & 0xFF)
        self._pending &= _MASKS[self._nbits]

    def write_byte_aligned(self, data: ByteData) -> None:
        """Append every byte of ``data`` as 8 MSB-first bits.

        When the stream is currently byte-aligned this is a raw memcpy-fast append;
        mid-stream it continues packing after the pending partial byte.
        """
        if self._nbits == 0:
            if isinstance(data, (bytes, bytearray)):
                self._buf += data
            else:
                self._buf += bytes(data)
        else:
            view = memoryview(data)
            for i in range(len(view)):
                self.write_bits(view[i], 8)

    def flush(self) -> bytes:
        """Zero-pad the final partial byte and return all accumulated bytes.

        The writer resets to its initial empty state after flushing.
        """
        if self._nbits:
            self._buf.append((self._pending << (8 - self._nbits)) & 0xFF)
            self._pending = 0
            self._nbits = 0
        out = bytes(self._buf)
        self._buf.clear()
        return out


class BitReader:
    """Reads bits MSB-first from an immutable snapshot of ``data``.

    The reader keeps a memoryview into ``data``; callers must not mutate the buffer
    while reading. Reading past the end raises EOFError. Residual padding bits after
    the last valid token are simply unread bits — they are never validated here;
    integrity is the CRC layer's job (``codec.py``).
    """

    __slots__ = ("_data", "_limit", "_pos")

    def __init__(self, data: ByteData) -> None:
        self._data = memoryview(data)
        self._limit = len(self._data) * 8
        self._pos = 0

    @property
    def bits_remaining(self) -> int:
        """Number of bits between the current position and the end of the buffer."""
        return self._limit - self._pos

    def read_bits(self, n: int) -> int:
        """Read the next ``n`` bits MSB-first and return them as an unsigned int.

        Reading 0 bits returns 0 without consuming anything. Raises ValueError for
        ``n`` outside 0..32 and EOFError when fewer than ``n`` bits remain.
        """
        if n < 0 or n > 32:
            raise ValueError(f"bit count must be in range 0..32, got {n}")
        pos = self._pos
        end = pos + n
        if end > self._limit:
            raise EOFError(
                f"requested {n} bit(s) at bit offset {pos}, "
                f"only {self._limit - pos} available"
            )
        data = self._data
        result = 0
        remaining = n
        while remaining > 0:
            byte_index = pos >> 3
            offset = pos & 7  # bits already consumed inside this byte
            take = 8 - offset
            if take > remaining:
                take = remaining
            shift = 8 - offset - take
            result = (result << take) | ((data[byte_index] >> shift) & _MASKS[take])
            pos += take
            remaining -= take
        self._pos = pos
        return result

    def read_byte_aligned(self, n: int) -> bytes:
        """Consume and return the next ``n`` whole bytes; requires byte alignment.

        Raises ValueError if the current position is not byte-aligned and EOFError
        if fewer than ``n`` whole bytes remain.
        """
        if n < 0:
            raise ValueError(f"byte count must be non-negative, got {n}")
        if self._pos & 7:
            raise ValueError("reader is not byte-aligned")
        start = self._pos >> 3
        end = start + n
        if end * 8 > self._limit:
            raise EOFError(
                f"requested {n} byte(s) at byte offset {start}, "
                f"only {len(self._data) - start} available"
            )
        self._pos = end * 8
        return bytes(self._data[start:end])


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


"""LZ77 sliding-window match finder and token stream.

Locked design (``ARCHITECTURE.md`` Section 7, Items 1/2/4/5/14, addendum A2):

- Fixed 32 KiB window relative to the current position; offsets are ``offset - 1``
  in exactly 15 bits.
- Greedy emission (lazy matching deferred); match selection lives in the standalone
  :func:`find_best_match` so a lazy policy can be retrofitted without touching
  emission or format.
- zlib/DEFLATE ``deflate_slow``-lineage hash chains over 3-byte keys with a pinned
  multiplicative hash, head table + wrapped ``prev[]`` chain,
  ``MAX_CHAIN_DEPTH = 64``, and a ``NICE_LEN = 128`` early exit.
- Tokens are three parallel ``array('H')`` — never per-token Python objects. Per
  addendum A2, ``offs`` stores ``offset - 1`` and ``lens`` stores ``len - 3``
  (both ``0`` on literal rows; unambiguous because real matches have ``len >= 3``).
- Match markers: symbol ``256`` = SHORT form (lengths 3..258), symbol ``257`` =
  LONG form (lengths 3..65_538). The encoder splits longer runs into consecutive
  tokens; offset stays constant across the split because it is relative to the
  current position.

Depends only on the standard library.
"""

from __future__ import annotations

from array import array

__all__ = [
    "WINDOW_SIZE",
    "MIN_MATCH",
    "SHORT_MARKER",
    "LONG_MARKER",
    "MAX_SHORT_LEN",
    "MAX_LONG_LEN",
    "MAX_CHAIN_DEPTH",
    "NICE_LEN",
    "HASH_MULTIPLIER",
    "find_best_match",
    "hash_key",
    "hash_of",
    "insert_position",
    "tokenize",
    "copy_match_at",
    "reconstruct",
]

WINDOW_SIZE = 32_768  # power of two; enables wrapped prev[] indexing
_WINDOW_MASK = WINDOW_SIZE - 1
MIN_MATCH = 3

SHORT_MARKER = 256
LONG_MARKER = 257
MAX_SHORT_LEN = 258  # SHORT form carries len-3 in 8 bits
MAX_LONG_LEN = 65_538  # LONG form carries len-3 in 16 bits

MAX_CHAIN_DEPTH = 64
NICE_LEN = 128

#: Knuth's multiplicative-hash constant, pinned so golden tests can assert hashes.
HASH_MULTIPLIER = 0x9E37_79B1  # 2654435761

#: How many positions of an emitted match get hash-chain entries. Inserting every
#: position of a 65 KB run is wasted work in pure Python; zlib likewise skips most
#: insertions for very long matches. Unlike zlib we also skip the match-start
#: trigram itself (cover_start floors at start + 1) — one more small ratio cost,
#: never a correctness cost: every candidate is still verified byte-for-byte.
INSERT_COVER_CAP = 1024


def hash_key(b0: int, b1: int, b2: int) -> int:
    """24-bit key from three consecutive bytes."""
    return (b0 << 16) | (b1 << 8) | b2


def hash_of(key: int) -> int:
    """Pinned multiplicative hash mapping a 24-bit key to a 15-bit bucket."""
    return ((key * HASH_MULTIPLIER) & 0xFFFF_FFFF) >> 17 & 0x7FFF


def find_best_match(
    data: bytes | bytearray | memoryview,
    pos: int,
    head: dict[int, int],
    prev: list[int],
) -> tuple[int, int] | None:
    """Longest match for ``data[pos:]`` against the preceding window.

    Returns ``(offset, length)`` with ``length >= MIN_MATCH`` and
    ``1 <= offset <= WINDOW_SIZE``, or None when no worthwhile match exists.
    Pure lookup: never mutates ``head``/``prev`` — insertion is the caller's job,
    keeping match selection separable from emission policy (locked Item 5).

    Candidates come newest-first along the chain; the first maximal match wins,
    which is also the smallest offset among maximal matches (deterministic).
    """
    n = len(data)
    if pos + MIN_MATCH > n:
        return None
    max_len = n - pos
    bucket = hash_of(hash_key(data[pos], data[pos + 1], data[pos + 2]))
    cand = head.get(bucket, -1)

    best_len = MIN_MATCH - 1  # must beat this to be worth a token
    best_dist = 0
    min_acceptable = pos - WINDOW_SIZE
    depth = MAX_CHAIN_DEPTH
    while cand >= min_acceptable and cand >= 0 and depth > 0:
        # Cheap pre-check before full extension: the byte just past the current
        # best must at least agree (zlib's classic chain-walk filter).
        if (
            best_len < max_len
            and data[cand + best_len] == data[pos + best_len]
        ):
            length = 0
            while length < max_len and data[cand + length] == data[pos + length]:
                length += 1
            if length > best_len:
                best_len = length
                best_dist = pos - cand
                if length >= NICE_LEN or length == max_len:
                    break
        nxt = prev[cand & _WINDOW_MASK]
        if nxt >= cand:
            # Termination guard: chain links must be strictly decreasing. With
            # this module's insertion discipline the slot for any in-window
            # candidate still holds its own link (its overwriter would be
            # cand + 32_768, which is not inserted yet), but the guard makes
            # termination unconditional even if a future change (e.g. lazy
            # matching) weakens that invariant.
            break
        cand = nxt
        depth -= 1

    if best_dist:
        return best_dist, best_len
    return None


def insert_position(
    data: bytes | bytearray | memoryview,
    pos: int,
    head: dict[int, int],
    prev: list[int],
) -> None:
    """Add ``pos`` to the hash chain structure if a full 3-byte key exists there."""
    if pos + MIN_MATCH > len(data):
        return
    bucket = hash_of(hash_key(data[pos], data[pos + 1], data[pos + 2]))
    prev[pos & _WINDOW_MASK] = head.get(bucket, -1)
    head[bucket] = pos


def tokenize(data: bytes) -> tuple[array[int], array[int], array[int]]:
    """Run greedy LZ77 over ``data``.

    Returns the locked token triple ``(syms, offs, lens)``, element-wise aligned:

    - literal row: ``syms[i]`` = byte value, ``offs[i] = lens[i] = 0``;
    - match row:   ``syms[i]`` in {256, 257}, ``offs[i] = offset - 1``,
      ``lens[i] = length - 3`` (addendum A2).
    """
    syms: array[int] = array("H")
    offs: array[int] = array("H")
    lens: array[int] = array("H")
    n = len(data)

    head: dict[int, int] = {}
    prev: list[int] = [-1] * WINDOW_SIZE

    sym_append = syms.append
    off_append = offs.append
    len_append = lens.append

    pos = 0
    while pos < n:
        found = find_best_match(data, pos, head, prev)
        if found is None:
            sym_append(data[pos])
            off_append(0)
            len_append(0)
            insert_position(data, pos, head, prev)
            pos += 1
            continue

        dist, total_len = found
        remaining = total_len
        while True:
            if remaining <= MAX_LONG_LEN:
                span = remaining
            else:
                span = MAX_LONG_LEN
                if remaining - span < MIN_MATCH:
                    # Borrow so the tail chunk stays encodable (>= MIN_MATCH);
                    # e.g. 65_539 must split as 65_536 + 3, not 65_538 + 1.
                    span = remaining - MIN_MATCH
            off_append(dist - 1)
            len_append(span - 3)
            if span <= MAX_SHORT_LEN:
                sym_append(SHORT_MARKER)
            else:
                sym_append(LONG_MARKER)
            start = pos
            pos += span
            remaining -= span
            cover_end = min(pos, n - MIN_MATCH + 1)
            cover_start = max(start + span - INSERT_COVER_CAP, start + 1)
            for p in range(cover_start, cover_end):
                insert_position(data, p, head, prev)
            if remaining == 0:
                break

    return syms, offs, lens


def copy_match_at(buf: bytearray, at: int, dist: int, length: int) -> None:
    """Copy ``length`` bytes from ``dist`` back into ``buf`` starting at ``at``.

    Overlap-safe: when ``dist < length`` the source pattern is repeated. The
    caller guarantees ``0 < dist <= at`` and ``at + length <= len(buf)``;
    violations raise ValueError rather than corrupting output silently.
    """
    if not 0 < dist <= at:
        raise ValueError(f"invalid back-reference dist={dist} at position {at}")
    end = at + length
    if end > len(buf):
        raise ValueError(f"back-reference at {at} overruns output buffer")
    start = at - dist
    if dist >= length:
        buf[at:end] = buf[start : start + length]
    else:
        piece = bytes(buf[start:at])
        reps, rem = divmod(length, dist)
        buf[at:end] = piece * reps + piece[:rem]


def reconstruct(syms: array[int], offs: array[int], lens: array[int]) -> bytes:
    """Rebuild original bytes from a token triple (test/reference path).

    Mirrors the production decoder's shape exactly: sizes are known up front,
    output is preallocated, and every back-reference goes through
    :func:`copy_match_at` under the same bounds contract.
    """
    total = 0
    for sym, length in zip(syms, lens, strict=True):
        total += 1 if sym < SHORT_MARKER else length + MIN_MATCH
    out = bytearray(total)
    at = 0
    for sym, off, length in zip(syms, offs, lens, strict=True):
        if sym < SHORT_MARKER:
            out[at] = sym
            at += 1
        elif sym == SHORT_MARKER or sym == LONG_MARKER:
            # offs/lens store offset-1 / length-3 (A2); 0 is legitimate there.
            span = length + MIN_MATCH
            copy_match_at(out, at, off + 1, span)
            at += span
        else:
            raise ValueError(f"unknown token symbol {sym}")
    return bytes(out)


