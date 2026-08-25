"""Generate the bundled benchmark corpus deterministically.

Run from the repository root:  python scripts/make_corpus.py

Provenance of each produced file is documented in corpus/README.md.
"""

from __future__ import annotations

import hashlib
import io
import random
import zipfile
from pathlib import Path

CORPUS = Path(__file__).parent.parent / "corpus"


def make_prose() -> bytes:
    paragraph = (
        "Compression sits at the intersection of information theory and practical "
        "engineering. Every text file carries redundancy: repeated words, common "
        "letter patterns, phrases that recur across paragraphs. A good codec finds "
        "that redundancy once and describes it cheaply thereafter. LZ77 looks "
        "backward through a sliding window, replacing repeated byte runs with short "
        "back-references. Huffman coding then assigns brief bit patterns to the "
        "symbols that appear most often. The two stages compose because the first "
        "reshapes the alphabet and the second squeezes it. "
    )
    seed_words = [
        "window", "match", "symbol", "entropy",
        "ratio", "throughput", "header", "payload",
    ]
    pieces = []
    for i in range(60):
        pieces.append(
            paragraph
            + f"Passage {i} notes that {seed_words[i % len(seed_words)]} behaviour "
            "repeats across the corpus. "
        )
    return "".join(pieces).encode("utf-8")


def make_source_code() -> bytes:
    blob = b""
    for name in ("bitstream.py", "huffman.py", "lz77.py"):
        blob += (Path(__file__).parent.parent / name).read_bytes() + b"\n\n"
    return blob


def make_structured_xml() -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n<inventory>\n']
    for i in range(700):
        parts.append(
            f'  <item id="{i:05d}" sku="SKU-{i % 97:03d}-{i:05d}" '
            f'stock="{(i * 37) % 500}">\n'
            f"    <name>Widget {(i * 13) % 997:04d}</name>\n"
            f"    <warehouse>WH-{i % 11:02d}</warehouse>\n"
            f'    <price currency="USD">{((i * 89) % 90000) / 100:.2f}</price>\n'
            f"    <updated>2026-0{i % 6 + 1}-{i % 28 + 1:02d}</updated>\n"
            "  </item>\n"
        )
    parts.append("</inventory>\n")
    return "".join(parts).encode("utf-8")


def make_zip(files: list[Path]) -> bytes:
    """Deterministic deflate zip: fixed timestamps, fixed create_system.

    zipfile stamps live mtimes into member headers by default, which would make
    regeneration produce different bytes on every run/platform.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files:
            info = zipfile.ZipInfo(path.name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 0  # MS-DOS: platform-neutral
            info.external_attr = 0o600 << 16
            z.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def make_repetitive(target: int = 128 * 1024) -> bytes:
    record = bytes(range(48))
    out = bytearray()
    counter = 0
    while len(out) < target:
        out += record[:16] + counter.to_bytes(4, "little") + record[20:]
        counter += 1
    return bytes(out)


def make_random(target: int = 128 * 1024, seed_label: str = "v1") -> bytes:
    seed = int.from_bytes(
        hashlib.sha256(f"compression-codec corpus seed {seed_label}".encode()).digest()[:8],
        "big",
    )
    rng = random.Random(seed)
    return bytes(rng.getrandbits(8) for _ in range(target))


def main() -> None:
    CORPUS.mkdir(exist_ok=True)
    (CORPUS / "prose.txt").write_bytes(make_prose())
    (CORPUS / "source_code.py").write_bytes(make_source_code())
    (CORPUS / "structured.xml").write_bytes(make_structured_xml())
    (CORPUS / "already_compressed.zip").write_bytes(
        make_zip(
            [CORPUS / n for n in ("prose.txt", "source_code.py", "structured.xml")]
        )
    )
    (CORPUS / "repetitive.bin").write_bytes(make_repetitive())
    (CORPUS / "random.bin").write_bytes(make_random())
    for path in sorted(CORPUS.iterdir()):
        print(f"{path.name:24} {path.stat().st_size:>9,} bytes")


if __name__ == "__main__":
    main()
