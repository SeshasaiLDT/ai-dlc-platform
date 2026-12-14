"""Deterministic, bounded chunking.

The same text and settings always give the same chunks in the same order, so a chunk index is
stable across retries and replays. No chunk is longer than ``chunk_chars``.

* Text is first cut into *blocks* at natural boundaries: Markdown sections (ATX headings
  outside fenced code), plain-text paragraphs, or the whole file for code.
* Consecutive blocks are packed into a chunk while they fit, so a boundary between chunks is
  always a block boundary.
* A block that cannot fit is split on line boundaries, each piece repeating the last lines of
  the previous one (up to ``overlap_chars``). Only a single line longer than a chunk is cut
  inside the line.
"""

from __future__ import annotations

from re import match

from .extraction import Structure


def _markdown_sections(text: str) -> list[str]:
    sections: list[str] = []
    current: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        marker = match(r" {0,3}(`{3,}|~{3,})", line)
        if marker is not None:
            if fence is None:
                fence = marker.group(1)[0]
            elif marker.group(1)[0] == fence:
                fence = None
        elif fence is None and match(r" {0,3}#{1,6}(\s|$)", line) and current:
            sections.append("".join(current))
            current = []
        current.append(line)
    if current:
        sections.append("".join(current))
    return sections


def _paragraphs(text: str) -> list[str]:
    paragraphs: list[str] = []
    current: list[str] = []
    blank_seen = False
    for line in text.splitlines(keepends=True):
        blank = not line.strip()
        if blank_seen and not blank and current:
            paragraphs.append("".join(current))
            current = []
        blank_seen = blank
        current.append(line)
    if current:
        paragraphs.append("".join(current))
    return paragraphs


def _split_lines(block: str, chunk_chars: int, overlap_chars: int) -> list[str]:
    lines: list[str] = []
    for line in block.splitlines(keepends=True):
        lines.extend(
            line[start : start + chunk_chars] for start in range(0, len(line), chunk_chars)
        )
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + len(line) > chunk_chars:
            pieces.append("".join(current))
            tail: list[str] = []
            carried = 0
            for previous in reversed(current):
                if carried + len(previous) > overlap_chars:
                    break
                tail.insert(0, previous)
                carried += len(previous)
            # The repeated lines never crowd out the next new line.
            while tail and carried + len(line) > chunk_chars:
                carried -= len(tail.pop(0))
            current, size = tail, carried
        current.append(line)
        size += len(line)
    if current:
        pieces.append("".join(current))
    return pieces


def chunk_text(
    text: str, structure: Structure, *, chunk_chars: int, overlap_chars: int
) -> list[str]:
    """Non-empty chunks, in document order. The list index is the chunk index."""
    if structure == "markdown":
        blocks = _markdown_sections(text)
    elif structure == "text":
        blocks = _paragraphs(text)
    else:
        blocks = [text]
    pieces: list[str] = []
    current = ""
    for block in blocks:
        if len(block) > chunk_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.extend(_split_lines(block, chunk_chars, overlap_chars))
        elif len(current) + len(block) > chunk_chars:
            pieces.append(current)
            current = block
        else:
            current += block
    if current:
        pieces.append(current)
    return [piece.strip("\n") for piece in pieces if piece.strip()]
