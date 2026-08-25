"""Benchmark harness: ratio, throughput, and memory vs gzip/zstd.

Locked design (``ARCHITECTURE.md`` Section 9, Item 9):

- Corpus: bundled ``corpus/`` directory (provenance in ``corpus/README.md``);
  every file <= 512 KiB so a full run finishes in minutes at pure-Python
  throughput. ``run_benchmark`` accepts any user-supplied directory too.
- Metrics: compression ratio (original / compressed), compress and decompress
  throughput in SI MB/s (10^6 bytes per second), peak memory via ``tracemalloc``
  — Python-allocation-only, not process RSS (disclosed limitation).
- Timing: best-of-5 wall clock with ``time.perf_counter``.
- Baselines: stdlib gzip at level 6 (always available); zstandard level 3
  (optional — the harness degrades gracefully when the package is absent).

This module has no CLI dependencies; ``cli.py`` consumes its rows/formatters.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import codec

__all__ = [
    "DEFAULT_CORPUS_DIR",
    "REPEATS",
    "MB",
    "BenchRow",
    "load_corpus",
    "measure",
    "run_benchmark",
    "format_table",
    "format_csv",
    "format_json",
]

DEFAULT_CORPUS_DIR = Path(__file__).parent / "corpus"
REPEATS = 5
MB = 1_000_000.0  # SI megabyte

_GZIP_LEVEL = 6
_ZSTD_LEVEL = 3


@dataclass(frozen=True)
class BenchRow:
    """One corpus-file x codec measurement."""

    file: str
    codec: str
    orig_size: int
    comp_size: int
    ratio: float
    compress_mb_s: float
    decompress_mb_s: float
    peak_mem_mb: float


def load_corpus(corpus_dir: Path) -> list[tuple[str, bytes]]:
    """Read every regular file in ``corpus_dir``.

    Skips provenance notes (``README``/``readme.*``), hidden files, and common
    OS junk; unreadable files are skipped rather than aborting the whole run.
    """
    if not corpus_dir.is_dir():
        raise FileNotFoundError(f"corpus directory not found: {corpus_dir}")
    junk_names = {"desktop.ini", "thumbs.db"}
    files: list[tuple[str, bytes]] = []
    for path in sorted(corpus_dir.iterdir()):
        lowered = path.name.lower()
        if (
            not path.is_file()
            or lowered.startswith("readme")
            or path.name.startswith(".")
            or lowered in junk_names
        ):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if not data:
            continue
        files.append((path.name, data))
    return files


def _best_of(repeats: int, fn: Callable[[], object]) -> float:
    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - start
        if elapsed < best:
            best = elapsed
    return best


def measure(
    compress_fn: Callable[[bytes], bytes],
    decompress_fn: Callable[[bytes], bytes],
    data: bytes,
    repeats: int = REPEATS,
) -> tuple[int, float, float, float]:
    """Return ``(comp_size, best_compress_s, best_decompress_s, peak_bytes)``.

    Verifies the round trip once before timing; a baseline that cannot restore
    its own output must never produce throughput numbers.
    """
    blob = compress_fn(data)
    if decompress_fn(blob) != data:
        raise RuntimeError("round-trip verification failed inside benchmark")
    t_compress = _best_of(repeats, lambda: compress_fn(data))
    t_decompress = _best_of(repeats, lambda: decompress_fn(blob))

    tracemalloc.start()
    snapshot_baseline = tracemalloc.get_traced_memory()[0]
    blob2 = compress_fn(data)
    restored = decompress_fn(blob2)
    peak = tracemalloc.get_traced_memory()[1] - snapshot_baseline
    tracemalloc.stop()
    if restored != data:
        raise RuntimeError("round-trip verification failed inside traced section")
    del blob2, restored
    return len(blob), t_compress, t_decompress, peak


def _gzip_compress(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=_GZIP_LEVEL)


def _gzip_decompress(blob: bytes) -> bytes:
    return gzip.decompress(blob)


def _zstd_available() -> bool:
    """Probe zstandard usability; ANY import failure means degrade, never crash.

    A broken wheel (missing VC runtime, ABI mismatch) can raise OSError or
    other exceptions on import — the locked spec demands graceful degradation
    whenever zstd was not explicitly requested.
    """
    try:
        import zstandard  # noqa: F401
    except Exception:  # noqa: BLE001 - deliberate: any failure => unavailable
        return False
    return True


def _make_zstd_fns() -> tuple[Callable[[bytes], bytes], Callable[[bytes], bytes]]:
    import zstandard

    compressor = zstandard.ZstdCompressor(level=_ZSTD_LEVEL)
    decompressor = zstandard.ZstdDecompressor()

    def zc(data: bytes) -> bytes:
        return compressor.compress(data)

    def zd(blob: bytes) -> bytes:
        return decompressor.decompress(blob)

    return zc, zd


CodecPair = tuple[str, Callable[[bytes], bytes], Callable[[bytes], bytes]]


def available_codecs(with_zstd: bool | None = None) -> list[CodecPair]:
    """Ordered codec registry; zstd appended only when requested and installed."""
    pairs: list[CodecPair] = [
        ("zcc1", codec.compress, codec.decompress),
        ("gzip-6", _gzip_compress, _gzip_decompress),
    ]
    if with_zstd is True and not _zstd_available():
        raise RuntimeError("zstandard was explicitly requested but is not usable")
    want_zstd = _zstd_available() if with_zstd is None else with_zstd
    if want_zstd:
        zc, zd = _make_zstd_fns()
        pairs.append((f"zstd-{_ZSTD_LEVEL}", zc, zd))
    return pairs


def run_benchmark(
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    with_zstd: bool | None = None,
    repeats: int = REPEATS,
    messages: list[str] | None = None,
) -> list[BenchRow]:
    """Measure every codec over every corpus file.

    When ``with_zstd`` is None (autodetect) and zstandard is missing or broken,
    the run degrades to gzip-only and appends an explanatory note to
    ``messages`` (the CLI surfaces it as a warning), per the locked
    warn-and-skip contract.
    """
    rows: list[BenchRow] = []
    # Cache the probe so autodetect touches zstandard exactly once.
    if with_zstd is None:
        zstd_ok = _zstd_available()
        if not zstd_ok:
            if messages is not None:
                messages.append(
                    "note: zstandard not installed or unusable - skipping zstd rows"
                )
            codecs = available_codecs(with_zstd=False)
        else:
            codecs = available_codecs(with_zstd=True)
    else:
        codecs = available_codecs(with_zstd)
    for name, data in load_corpus(corpus_dir):
        for codec_name, cfn, dfn in codecs:
            comp_size, t_c, t_d, peak = measure(cfn, dfn, data, repeats)
            rows.append(
                BenchRow(
                    file=name,
                    codec=codec_name,
                    orig_size=len(data),
                    comp_size=comp_size,
                    ratio=round(len(data) / comp_size, 3),
                    compress_mb_s=round(len(data) / t_c / MB, 3),
                    decompress_mb_s=round(len(data) / t_d / MB, 3),
                    peak_mem_mb=round(peak / MB, 3),
                )
            )
    return rows


def format_table(rows: list[BenchRow]) -> str:
    """Plain-text aligned table (CLI prints this; Rich adds color upstream)."""
    headers = (
        "file",
        "codec",
        "orig",
        "comp",
        "ratio",
        "c_MB/s",
        "d_MB/s",
        "peak_MB",
    )
    body = [
        (
            r.file,
            r.codec,
            str(r.orig_size),
            str(r.comp_size),
            f"{r.ratio:.3f}",
            f"{r.compress_mb_s:.3f}",
            f"{r.decompress_mb_s:.3f}",
            f"{r.peak_mem_mb:.3f}",
        )
        for r in rows
    ]
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in body)) if body else len(headers[i])
        for i in range(len(headers))
    ]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    out = [line, "-" * len(line)]
    out.extend(
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths)) for row in body
    )
    return "\n".join(out)


def format_csv(rows: list[BenchRow]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "file", "codec", "orig_size", "comp_size",
            "ratio", "compress_mb_s", "decompress_mb_s", "peak_mem_mb",
        ]
    )
    for row in rows:
        writer.writerow(list(asdict(row).values()))
    return buf.getvalue()


def format_json(rows: list[BenchRow]) -> str:
    return json.dumps([asdict(r) for r in rows], indent=2)
