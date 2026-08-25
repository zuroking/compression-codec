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
    "INSERT_COVER_CAP",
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
