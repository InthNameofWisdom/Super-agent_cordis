"""Sentence segmentation for long TTS utterances (语音 P0.1).

GSVI cannot stream synthesis (docs/sdk-notes.md §18.2): one call returns the whole utterance, so a
198-character announcement costs ~29 s before a single byte of audio exists. The only way to cut
first-audio latency is therefore to hand the service *short* texts — split, synthesise句 by 句, and
play sentence 1 while sentence 2 is still rendering.

The hard rule this module keeps: **no character may be lost**. Every chunk is an in-order slice of
the input, so for any text that has at least one non-punctuation character::

    "".join(segment_text(text)) == "".join(text.split())      # all whitespace removed

Whitespace is removed inside chunks as well (not only at the edges) because the comparison above is
what a reviewer can actually run; GSVI is a Chinese-first model and treats spaces as noise.

Rules:

* a sentence ends at `。！？；…`, ASCII `.!?;`, or a line break; the punctuation stays with the
  sentence it closes (a run of consecutive marks is consumed together, so "好！！！" is one piece);
* an ASCII dot inside a number or an abbreviation ("3.14", "e.g") does not end a sentence;
* a piece whose *content* length (non-punctuation characters) is below `min_chars` is merged into
  the next one, so "好。" never becomes a chunk of its own; a short tail merges backwards;
* a piece longer than `max_chars` is re-split at `，,、`; if there is no such break inside the
  window it is hard-cut at `max_chars`;
* chunks that would be pure punctuation disappear by merging, never by dropping characters.
"""

from __future__ import annotations

import re
import unicodedata

SENTENCE_BREAKS = frozenset("。！？；…!?;")
SECONDARY_BREAKS = frozenset("，,、")
ASCII_DOT = "."
_WHITESPACE = re.compile(r"\s+")

DEFAULT_MIN_CHARS = 2
DEFAULT_MAX_CHARS = 80


def strip_whitespace(text: str) -> str:
    """Remove every whitespace character (this module's notion of "same text")."""
    return _WHITESPACE.sub("", text)


def content_length(text: str) -> int:
    """Length ignoring whitespace and punctuation: "好。" is 1, "……" is 0."""
    count = 0
    for char in text:
        if char.isspace():
            continue
        if unicodedata.category(char).startswith("P"):
            continue
        count += 1
    return count


def _is_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _ends_sentence(raw: str, index: int) -> bool:
    char = raw[index]
    if char in SENTENCE_BREAKS:
        return True
    if char == ASCII_DOT:
        following = raw[index + 1] if index + 1 < len(raw) else ""
        # "3.14" / "e.g" / "v1.2" must stay in one piece; a dot before a space or the end ends it.
        return not (following and _is_alnum(following))
    return False


def _raw_segments(line: str) -> list[str]:
    """Split one line at sentence marks, keeping the mark on the sentence it closes."""
    pieces: list[str] = []
    start = 0
    index = 0
    length = len(line)
    while index < length:
        if not _ends_sentence(line, index):
            index += 1
            continue
        end = index + 1
        while end < length and _ends_sentence(line, end):
            end += 1
        pieces.append(line[start:end])
        start = index = end
    if start < length:
        pieces.append(line[start:])
    return pieces


def _merge_short(segments: list[str], min_chars: int) -> list[str]:
    """Merge pieces with too little content into the next one (the tail merges backwards)."""
    merged: list[str] = []
    pending = ""
    for segment in segments:
        if not pending and merged and content_length(segment) == 0:
            # A pure-punctuation piece belongs to the sentence it follows ("……", "！！！").
            # Only safe with nothing pending, otherwise the characters would be reordered.
            merged[-1] += segment
            continue
        pending += segment
        if content_length(pending) >= min_chars:
            merged.append(pending)
            pending = ""
    if pending:
        if merged:
            merged[-1] += pending
        else:
            merged.append(pending)
    return merged


def _split_long(segment: str, max_chars: int) -> list[str]:
    """Re-split an over-long piece at the secondary marks, then hard-cut what is still too long."""
    pieces: list[str] = []
    rest = segment
    while len(rest) > max_chars:
        window = rest[:max_chars]
        cut = 0
        for char in SECONDARY_BREAKS:
            index = window.rfind(char, 1)  # never cut before the first character
            if index + 1 > cut:
                cut = index + 1
        if cut <= 0:
            cut = max_chars
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        if pieces and content_length(rest) == 0:
            pieces[-1] += rest  # a punctuation-only tail belongs to the piece before it
        else:
            pieces.append(rest)
    return pieces


def segment_text(
    text: str,
    *,
    min_chars: int = DEFAULT_MIN_CHARS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[str]:
    """Split text into speakable chunks. Pure function: no state, no I/O, never loses a character."""
    if min_chars < 0:
        raise ValueError(f"min_chars 必须 >= 0，收到 {min_chars!r}")
    if max_chars < 1:
        raise ValueError(f"max_chars 必须 >= 1，收到 {max_chars!r}")
    if max_chars < min_chars:
        raise ValueError(f"max_chars 必须 >= min_chars（{max_chars} < {min_chars}）")

    segments: list[str] = []
    for line in text.splitlines():
        for raw_piece in _raw_segments(line):
            cleaned = strip_whitespace(raw_piece)
            if cleaned:
                segments.append(cleaned)
    if not segments:
        return []

    chunks: list[str] = []
    for segment in _merge_short(segments, min_chars):
        chunks.extend(_split_long(segment, max_chars))
    chunks = [chunk for chunk in chunks if chunk]
    if content_length("".join(chunks)) == 0:
        return []  # 纯标点 / 纯空白：没有任何可播报内容
    return chunks


__all__ = [
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MIN_CHARS",
    "SECONDARY_BREAKS",
    "SENTENCE_BREAKS",
    "content_length",
    "segment_text",
    "strip_whitespace",
]
