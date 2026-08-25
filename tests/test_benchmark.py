"""Tests for benchmark.py: corpus loading, measurement, codecs, formatters."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import benchmark
from benchmark import (
    BenchRow,
    available_codecs,
    format_csv,
    format_json,
    format_table,
    load_corpus,
    measure,
    run_benchmark,
)


class TestLoadCorpus:
    def test_reads_sorted_files_skipping_readme_and_empty(self, tmp_path: Path) -> None:
        (tmp_path / "b.bin").write_bytes(b"222")
        (tmp_path / "a.txt").write_bytes(b"111")
        (tmp_path / "README.md").write_bytes(b"provenance")
        (tmp_path / "readme").write_bytes(b"also skipped")
        (tmp_path / "empty.bin").write_bytes(b"")
        (tmp_path / "subdir").mkdir()
        (tmp_path / "subdir" / "nested.bin").write_bytes(b"nope")

        loaded = load_corpus(tmp_path)
        assert [name for name, _ in loaded] == ["a.txt", "b.bin"]
        assert loaded[0][1] == b"111"

    def test_missing_directory_raises(self) -> None:
        with pytest.raises(FileNotFoundError):
            load_corpus(Path("definitely/not/here"))


class TestMeasure:
    def test_returns_sane_metrics(self) -> None:
        import gzip

        comp_size, t_c, t_d, peak = measure(
            lambda d: gzip.compress(d, compresslevel=6),
            gzip.decompress,
            b"measure me " * 100,
            repeats=2,
        )
        assert comp_size > 0 and comp_size < 1_100
        assert t_c > 0.0 and t_d > 0.0
        # C-level allocations (zlib buffers) are invisible to tracemalloc, so a
        # small baseline like gzip's may legitimately report ~0.
        assert peak >= 0

    def test_round_trip_failure_inside_baseline_raises(self) -> None:
        with pytest.raises(RuntimeError):
            measure(
                lambda d: b"not-really-compressed-" + d,
                lambda b: b"",  # lies about decompressing
                b"data",
                repeats=1,
            )

    @given(st.binary(min_size=1, max_size=500))
    def test_our_codec_measures_and_verifies(self, data: bytes) -> None:
        from codec import compress as c
        from codec import decompress as d

        comp_size, t_c, t_d, peak = measure(c, d, data, repeats=1)
        assert comp_size >= 150  # every container carries the fixed header
        assert t_c > 0.0 and t_d > 0.0
        assert peak >= 0


class TestAvailableCodecs:
    def test_always_includes_zcc1_and_gzip(self) -> None:
        names = [name for name, _, _ in available_codecs(with_zstd=False)]
        assert names == ["zcc1", "gzip-6"]

    def test_zstd_appended_when_installed(self) -> None:
        pytest.importorskip("zstandard")
        names = [name for name, _, _ in available_codecs(with_zstd=True)]
        assert names == ["zcc1", "gzip-6", "zstd-3"]

    def test_autodetect_appends_zstd_when_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("zstandard")
        monkeypatch.setattr(benchmark, "_zstd_available", lambda: True)
        names = [name for name, _, _ in available_codecs(with_zstd=None)]
        assert names == ["zcc1", "gzip-6", "zstd-3"]

    def test_autodetect_skips_zstd_when_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(benchmark, "_zstd_available", lambda: False)
        names = [name for name, _, _ in available_codecs(with_zstd=None)]
        assert names == ["zcc1", "gzip-6"]

    def test_zstd_requested_but_missing_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(benchmark, "_zstd_available", lambda: False)
        with pytest.raises(RuntimeError):
            available_codecs(with_zstd=True)


class TestRunBenchmark:
    def test_rows_for_mini_corpus(self, tmp_path: Path) -> None:
        (tmp_path / "tiny.txt").write_bytes(b"benchmark corpus row " * 50)
        (tmp_path / "noise.bin").write_bytes(bytes(range(256)) * 20)
        messages: list[str] = []
        rows = run_benchmark(tmp_path, with_zstd=False, repeats=1, messages=messages)
        files = {r.file for r in rows}
        codecs = {r.codec for r in rows}
        assert files == {"tiny.txt", "noise.bin"}
        assert codecs == {"zcc1", "gzip-6"}
        assert messages == []  # explicit with_zstd=False is not a degradation
        for row in rows:
            assert row.orig_size == 1050 or row.orig_size == 5120
            assert row.comp_size > 0
            assert 0 < row.ratio < 10_000
            assert row.compress_mb_s > 0 and row.decompress_mb_s > 0

    def test_autodetect_degrades_with_message_when_zstd_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "x.bin").write_bytes(b"degradation check" * 10)
        monkeypatch.setattr(benchmark, "_zstd_available", lambda: False)
        messages: list[str] = []
        rows = run_benchmark(tmp_path, with_zstd=None, repeats=1, messages=messages)
        assert {r.codec for r in rows} == {"zcc1", "gzip-6"}
        assert any("skipping zstd rows" in m for m in messages)

    def test_ratio_cross_checked_against_codec_module(self, tmp_path: Path) -> None:
        from codec import compress as codec_compress

        data = b"A" * 10_000
        (tmp_path / "ones.bin").write_bytes(data)
        rows = run_benchmark(tmp_path, with_zstd=False, repeats=1)
        zcc1 = next(r for r in rows if r.codec == "zcc1")
        # Harness row must agree byte-for-byte with a direct codec call.
        assert zcc1.comp_size == len(codec_compress(data))
        # A pure-run file must actually compress well through our codec.
        assert zcc1.ratio > 5.0


class TestFormatters:
    ROWS = [
        BenchRow("f.bin", "zcc1", 1000, 200, 5.0, 1.5, 9.0, 0.02),
        BenchRow("f.bin", "gzip-6", 1000, 210, 4.762, 40.0, 120.0, 0.01),
    ]

    def test_table_alignment_with_uneven_columns(self) -> None:
        rows = [
            BenchRow("a", "zcc1", 1, 150, 0.007, 0.001, 0.002, 0.0),
            BenchRow(
                "a-much-longer-name.bin", "gzip-6", 999999, 12345,
                81.0, 77.777, 250.5, 12.345,
            ),
        ]
        lines = format_table(rows).splitlines()
        assert len(lines) == 4
        header, rule, zcc1_row, gzip_row = lines
        assert set(rule) == {"-"}
        # Data cells must start at exactly the same offsets as their header
        # columns — deleting .ljust() in format_table shifts these and fails.
        assert gzip_row.index("gzip-6") == header.index("codec")
        assert zcc1_row.index("zcc1") == header.index("codec")
        assert gzip_row.index("81") == header.index("ratio")
        assert gzip_row.index("77.777") == header.index("c_MB/s")
        assert gzip_row.index("250.5") == header.index("d_MB/s")
        assert gzip_row.index("12.345") == header.index("peak_MB")

    def test_table_empty_rows_still_renders_header(self) -> None:
        text = format_table([])
        lines = text.splitlines()
        assert len(lines) == 2
        assert "file" in lines[0]
        assert set(lines[1]) == {"-"}

    def test_csv_empty_rows_emits_full_schema(self) -> None:
        parsed = list(csv.reader(io.StringIO(format_csv([]))))
        assert len(parsed) == 1
        assert len(parsed[0]) == 8
        assert parsed[0][0] == "file" and parsed[0][-1] == "peak_mem_mb"

    def test_csv_round_trips_through_reader(self) -> None:
        parsed = list(csv.reader(io.StringIO(format_csv(self.ROWS))))
        assert parsed[0] == [
            "file", "codec", "orig_size", "comp_size",
            "ratio", "compress_mb_s", "decompress_mb_s", "peak_mem_mb",
        ]
        assert len(parsed) == 3
        assert parsed[1][1] == "zcc1"
        assert float(parsed[1][4]) == 5.0

    def test_json_round_trips_to_dicts(self) -> None:
        decoded = json.loads(format_json(self.ROWS))
        assert decoded == [
            {
                "file": "f.bin",
                "codec": "zcc1",
                "orig_size": 1000,
                "comp_size": 200,
                "ratio": 5.0,
                "compress_mb_s": 1.5,
                "decompress_mb_s": 9.0,
                "peak_mem_mb": 0.02,
            },
            {
                "file": "f.bin",
                "codec": "gzip-6",
                "orig_size": 1000,
                "comp_size": 210,
                "ratio": 4.762,
                "compress_mb_s": 40.0,
                "decompress_mb_s": 120.0,
                "peak_mem_mb": 0.01,
            },
        ]
