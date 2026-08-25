"""Command-line interface: compress / decompress / bench.

Locked design (``ARCHITECTURE.md`` Section 10): Typer + Rich; ``-o`` required for
file conversion commands; ``bench`` prints table/json/csv. The CLI warns — never
refuses — when compressed output exceeds input, including the trivially-expanding
empty-input case (locked Item 13). Every :class:`CompressionError`, filesystem
error, and the documented hostile-ORIG_SIZE MemoryError become friendly stderr
messages with exit code 1 (no tracebacks leak to users). Benchmark payload text
(table/json/csv) goes to stdout unwrapped so pipes and parsers see whole lines;
status lines and warnings go to stderr/stdout respectively via Rich.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.markup import escape

from benchmark import (
    DEFAULT_CORPUS_DIR,
    format_csv,
    format_json,
    format_table,
    run_benchmark,
)
from codec import CompressionError, compress as codec_compress
from codec import decompress as codec_decompress

__all__ = ["app", "main"]

app = typer.Typer(
    help="ZCC1: a from-scratch pure-Python LZ77 + canonical Huffman codec.",
    no_args_is_help=True,
)
_console = Console()
_err = Console(stderr=True)

_FORMAT_CHOICES = ("table", "json", "csv")
_FORMATTERS = {"table": format_table, "json": format_json, "csv": format_csv}


def _fail(message: str) -> typer.Exit:
    _err.print(f"[red]error:[/red] {escape(message)}")
    return typer.Exit(code=1)


def _report(label: str, src: Path, dst: Path, before: int, after: int) -> None:
    safe_src, safe_dst = escape(str(src)), escape(str(dst))
    if before:
        pct = (after / before) * 100.0
        _console.print(
            f"[green]{label}:[/green] {safe_src} -> {safe_dst} "
            f"({before:,} -> {after:,} bytes, {pct:.1f}% of original)"
        )
    else:
        _console.print(
            f"[green]{label}:[/green] {safe_src} -> {safe_dst} (empty input)"
        )


@app.command()
def compress(
    input_path: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True)
    ],
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Output container path.")
    ],
) -> None:
    """Compress INPUT_PATH into a ZCC1 container."""
    try:
        data = input_path.read_bytes()
    except OSError as exc:
        raise _fail(f"cannot read {input_path}: {exc}") from exc
    blob = codec_compress(data)
    if len(blob) > len(data):
        _console.print(
            "[yellow]warning:[/yellow] compressed output exceeds the input "
            f"({len(blob):,} vs {len(data):,} bytes); kept anyway."
        )
    try:
        output.write_bytes(blob)
    except OSError as exc:
        raise _fail(f"cannot write {output}: {exc}") from exc
    _report("compressed", input_path, output, len(data), len(blob))


@app.command()
def decompress(
    input_path: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True)
    ],
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Output file path.")
    ],
) -> None:
    """Decompress a ZCC1 container back to its original bytes."""
    try:
        blob = input_path.read_bytes()
    except OSError as exc:
        raise _fail(f"cannot read {input_path}: {exc}") from exc
    try:
        data = codec_decompress(blob)
    except CompressionError as exc:
        raise _fail(str(exc)) from None
    except MemoryError:
        # Locked trust model: a crafted ORIG_SIZE can demand unbounded memory.
        # The CLI boundary converts that into an ordinary failure, not a crash.
        raise _fail(
            "container declares an uncompressed size too large for available "
            "memory (see SECURITY.md trust model)"
        ) from None
    try:
        output.write_bytes(data)
    except OSError as exc:
        raise _fail(f"cannot write {output}: {exc}") from exc
    _report("decompressed", input_path, output, len(blob), len(data))


@app.command()
def bench(
    corpus: Annotated[
        Optional[Path],
        typer.Option(
            "--corpus",
            "-c",
            exists=True,
            dir_okay=True,
            file_okay=False,
            help="Corpus directory (defaults to the bundled one).",
        ),
    ] = None,
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            help=f"Output format: {'|'.join(_FORMAT_CHOICES)}.",
        ),
    ] = "table",
) -> None:
    """Run the benchmark suite against gzip (and zstd when installed)."""
    fmt_norm = fmt.lower()
    if fmt_norm not in _FORMAT_CHOICES:
        raise _fail(f"unknown format '{fmt}'; expected {'|'.join(_FORMAT_CHOICES)}")
    corpus_dir = DEFAULT_CORPUS_DIR if corpus is None else corpus
    messages: list[str] = []
    try:
        rows = run_benchmark(corpus_dir, messages=messages)
    except (OSError, RuntimeError) as exc:
        raise _fail(f"benchmark failed: {exc}") from None
    for note in messages:
        _err.print(f"[yellow]{escape(note)}[/yellow]")
    # Machine-readable payload goes straight to stdout, unwrapped: Rich's
    # console would soft-wrap long CSV/JSON lines and break parsers.
    sys.stdout.write(_FORMATTERS[fmt_norm](rows) + "\n")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
