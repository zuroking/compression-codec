"""Tests for cli.py via typer's CliRunner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import cli
from cli import app

runner = CliRunner()


class TestCompressDecompressRoundTrip:
    def test_round_trip_through_files(self, tmp_path: Path) -> None:
        src = tmp_path / "input.txt"
        src.write_bytes(b"round trip through the command line " * 40)
        container = tmp_path / "out.zcc1"
        restored = tmp_path / "restored.txt"

        result = runner.invoke(
            app, ["compress", str(src), "-o", str(container)]
        )
        assert result.exit_code == 0, result.output
        assert container.exists()

        result2 = runner.invoke(
            app, ["decompress", str(container), "-o", str(restored)]
        )
        assert result2.exit_code == 0, result2.output
        assert restored.read_bytes() == src.read_bytes()
        assert "compressed" in result.output
        assert "decompressed" in result2.output

    def test_empty_file_round_trip(self, tmp_path: Path) -> None:
        src = tmp_path / "empty.bin"
        src.write_bytes(b"")
        container = tmp_path / "empty.zcc1"
        restored = tmp_path / "restored.bin"

        assert runner.invoke(app, ["compress", str(src), "-o", str(container)]).exit_code == 0
        assert runner.invoke(
            app, ["decompress", str(container), "-o", str(restored)]
        ).exit_code == 0
        assert restored.read_bytes() == b""

    def test_incompressible_input_warns_but_succeeds(self, tmp_path: Path) -> None:
        src = tmp_path / "tiny.bin"
        src.write_bytes(b"\x01\x9d\x3f\xc7")  # 4 bytes: always expands (150B header)
        container = tmp_path / "tiny.zcc1"

        result = runner.invoke(app, ["compress", str(src), "-o", str(container)])
        assert result.exit_code == 0
        assert "warning" in result.output
        assert container.exists()

    def test_empty_input_also_warns_per_locked_item_13(self, tmp_path: Path) -> None:
        src = tmp_path / "empty.bin"
        src.write_bytes(b"")
        result = runner.invoke(
            app, ["compress", str(src), "-o", str(tmp_path / "e.zcc1")]
        )
        assert result.exit_code == 0
        assert "exceeds the input" in result.output

    def test_paths_with_markup_characters_survive(self, tmp_path: Path) -> None:
        src = tmp_path / "notes[abc].txt"
        src.write_bytes(b"markup escape check" * 10)
        out = tmp_path / "out[abc].zcc1"
        result = runner.invoke(app, ["compress", str(src), "-o", str(out)])
        assert result.exit_code == 0
        assert "notes[abc].txt" in result.output  # not swallowed as a rich tag


class TestErrorHandling:
    def test_decompress_garbage_fails_cleanly(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.zcc1"
        bad.write_bytes(b"not a container at all, definitely not")
        out = tmp_path / "out.bin"

        result = runner.invoke(app, ["decompress", str(bad), "-o", str(out)])
        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output
        assert "error" in result.output.lower()
        assert not out.exists()

    def test_hostile_orig_size_memory_error_becomes_friendly_error(
        self, tmp_path: Path
    ) -> None:
        import struct
        import zlib as _zlib

        from codec import HEADER_SIZE, MAGIC, VERSION

        blob = bytearray(HEADER_SIZE + 1)
        struct.pack_into("<4sBQII", blob, 0, MAGIC, VERSION, 2**48, 0, 0)
        payload = b"\x00"
        blob[HEADER_SIZE - 129 : HEADER_SIZE] = bytes(129)  # zeroed table
        blob[HEADER_SIZE:] = payload
        struct.pack_into("<I", blob, 17, _zlib.crc32(payload))
        src = tmp_path / "bomb.zcc1"
        src.write_bytes(bytes(blob))

        result = runner.invoke(
            app, ["decompress", str(src), "-o", str(tmp_path / "boom.bin")]
        )
        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "memory" in result.output.lower()

    def test_bench_missing_corpus_dir_fails_cleanly(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["bench", "--corpus", str(tmp_path / "no-such-dir")]
        )
        assert result.exit_code != 0
        assert isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output

    def test_missing_input_rejected_by_typer(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app,
            ["compress", str(tmp_path / "nope.bin"), "-o", str(tmp_path / "o")],
        )
        assert result.exit_code != 0

    def test_output_required(self, tmp_path: Path) -> None:
        src = tmp_path / "in.txt"
        src.write_bytes(b"data")
        result = runner.invoke(app, ["compress", str(src)])
        assert result.exit_code != 0


class TestBenchCommand:
    def _mini_corpus(self, tmp_path: Path) -> Path:
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / "sample.txt").write_bytes(b"mini bench corpus row " * 30)
        return corpus

    @pytest.mark.parametrize("fmt", ["table", "json", "csv", "TABLE", "CSV"])
    def test_all_formats_exit_zero(self, tmp_path: Path, fmt: str) -> None:
        result = runner.invoke(
            app,
            [
                "bench",
                "--corpus",
                str(self._mini_corpus(tmp_path)),
                "--format",
                fmt,
            ],
        )
        assert result.exit_code == 0, result.output

    def test_csv_output_rows_have_full_field_count(self, tmp_path: Path) -> None:
        import csv as _csv
        import io as _io

        # A long filename pushes rows past 80 chars; Rich soft-wrap used to
        # split them. Output must now arrive unwrapped with 8 fields per row.
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        long_name = "a-very-long-corpus-filename-that-exceeds-terminal-width.txt"
        (corpus / long_name).write_bytes(b"wrap resistance probe " * 30)
        result = runner.invoke(
            app, ["bench", "--corpus", str(corpus), "--format", "csv"]
        )
        assert result.exit_code == 0
        # On zstd-less machines a stderr degradation note may be mixed into
        # output; strip such lines so the field-count check is portable.
        payload_lines = [
            line for line in result.output.splitlines() if not line.startswith("note:")
        ]
        rows = list(_csv.reader(_io.StringIO("\n".join(payload_lines))))
        assert all(len(r) == 8 for r in rows if r), [len(r) for r in rows]
        assert rows[1][0] == long_name

    def test_short_option_c_accepted(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["bench", "-c", str(self._mini_corpus(tmp_path))]
        )
        assert result.exit_code == 0

    def test_json_output_parses_and_has_expected_fields(
        self, tmp_path: Path
    ) -> None:
        result = runner.invoke(
            app,
            [
                "bench",
                "--corpus",
                str(self._mini_corpus(tmp_path)),
                "--format",
                "json",
            ],
        )
        rows = json.loads(result.output)
        assert len(rows) >= 1
        expected_keys = {
            "file", "codec", "orig_size", "comp_size",
            "ratio", "compress_mb_s", "decompress_mb_s", "peak_mem_mb",
        }
        assert set(rows[0]) == expected_keys

    def test_invalid_format_fails_with_message(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app,
            [
                "bench",
                "--corpus",
                str(self._mini_corpus(tmp_path)),
                "--format",
                "yaml",
            ],
        )
        assert result.exit_code == 1
        assert "unknown format" in result.output

    def test_default_corpus_is_bundled_dir_constant(self) -> None:
        # Sanity pin: the option default must point at the repo's corpus/.
        from benchmark import DEFAULT_CORPUS_DIR

        assert str(DEFAULT_CORPUS_DIR).endswith(("corpus", "corpus\\", "corpus/"))
