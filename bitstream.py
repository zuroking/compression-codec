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

        Locked public API retained even though the v1 pipeline writes the header
        with ``struct`` and the payload with ``write_bits`` — kept for spec
        completeness and future stored-block use.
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

        Locked public API retained even though the v1 payload is decoded with
        ``read_bits`` — kept for spec completeness.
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
