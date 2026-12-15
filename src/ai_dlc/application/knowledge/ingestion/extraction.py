"""Turn an uploaded object into text. One entry per supported format; nothing is guessed.

A format is chosen by the file name alone and only from the tables below. Adding a format
(for example text-based PDF) means adding an ``Extractor`` and a ``Format`` entry here; the
chunker, the embedder and the store do not change. Uploaded content is data: it is decoded and
split, never parsed for instructions, and never executed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .models import IngestionRejected

Structure = Literal["code", "markdown", "text"]
Extractor = Callable[[bytes], str]
_ALLOWED_CONTROL = frozenset("\t\n\r\f")


def decode_utf8(body: bytes) -> str:
    """Strict UTF-8 text with ``\\n`` line endings. Binary content is refused, not repaired."""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise IngestionRejected("not_utf8_text") from None
    if any(ord(char) < 32 and char not in _ALLOWED_CONTROL for char in text):
        raise IngestionRejected("not_utf8_text")
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True, slots=True)
class Format:
    structure: Structure
    # Recorded as ``ChunkMetadata.language`` for code routes.
    language: str
    extract: Extractor = decode_utf8


@dataclass(frozen=True, slots=True)
class ExtractedText:
    text: str
    structure: Structure
    language: str


DOCUMENT_FORMATS: dict[str, Format] = {
    ".md": Format("markdown", "markdown"),
    ".markdown": Format("markdown", "markdown"),
    ".txt": Format("text", "text"),
}
_CODE = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".java": "java", ".kt": "kotlin", ".go": "go",
    ".rs": "rust", ".rb": "ruby", ".php": "php", ".cs": "csharp", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".swift": "swift", ".scala": "scala", ".sh": "shell",
    ".sql": "sql", ".tf": "terraform", ".yaml": "yaml", ".yml": "yaml", ".json": "json",
    ".toml": "toml", ".html": "html", ".css": "css", ".xml": "xml",
}  # fmt: skip
CODE_FORMATS: dict[str, Format] = {
    **{suffix: Format("code", language) for suffix, language in _CODE.items()},
    **DOCUMENT_FORMATS,
}
#: Code files recognised by their whole name.
CODE_FILE_NAMES: dict[str, Format] = {
    "Dockerfile": Format("code", "dockerfile"),
    "Makefile": Format("code", "makefile"),
}


def format_for(path: str, *, code: bool) -> Format:
    """The format of a path on a code or a document route, or ``unsupported_format``."""
    name = path.rsplit("/", 1)[-1]
    if code and name in CODE_FILE_NAMES:
        return CODE_FILE_NAMES[name]
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name[1:] else ""
    chosen = (CODE_FORMATS if code else DOCUMENT_FORMATS).get(suffix)
    if chosen is None:
        raise IngestionRejected("unsupported_format")
    return chosen


def extract(path: str, body: bytes, *, code: bool) -> ExtractedText:
    chosen = format_for(path, code=code)
    return ExtractedText(chosen.extract(body), chosen.structure, chosen.language)
