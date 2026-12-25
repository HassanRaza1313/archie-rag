"""Text helpers shared by chunking, keyword search, dedup, compression and the answer cache."""

from __future__ import annotations

import math
import re
import zlib
from collections import Counter

# Vowel signs and accents belong to their word, but \w leaves them out: Hindi and Thai would fall into fragments.
_MARKS = "\u0300-\u036f\u0591-\u05bd\u064b-\u065f\u0670\u0900-\u0903\u093a-\u094f\u0962\u0963"
_MARKS += "\u0981-\u0983\u09bc-\u09cd\u0a01-\u0a4d"
_MARKS += "\u0a81-\u0acd\u0b01-\u0b4d\u0b82-\u0bcd\u0c00-\u0c4d\u0c81-\u0ccd\u0d00-\u0d4d\u0e31-\u0e3a\u0e47-\u0e4e"
_WORD = re.compile(rf"[\w{_MARKS}]+")
# Scripts written without spaces between words: Thai, Japanese kana, Chinese characters.
_UNSPACED = re.compile("[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_LATIN_END = 0x0250  # letters from here on are not Latin; U+1E00-1EFF (Vietnamese) are
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?؟۔।])[\"')\]»”]*\s+(?=\S)|(?<=[。！？])[」』”）]*\s*(?=\S)")
_OPENING = "\"'([«“¿¡"

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "he",
        "her",
        "his",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "she",
        "so",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    }
)


def beyond_latin(text: str) -> bool:
    """Whether a text is mostly written in another script than Latin (Arabic, Chinese, Cyrillic, Hindi…)."""
    if text.isascii():
        return False
    letters = [c for c in text if c.isalpha()]
    other = sum(ord(c) >= _LATIN_END and not 0x1E00 <= ord(c) <= 0x1EFF for c in letters)
    return other * 2 > len(letters)


def looks_english(text: str) -> bool:
    """Whether common English words make up a normal share of a text of a sentence or more."""
    found = words(text)
    return bool(found) and sum(word in STOPWORDS for word in found) / len(found) >= 0.08


def estimate_tokens(text: str) -> int:
    return estimate_tokens_for_length(token_length(text))


def token_length(text: str) -> int:
    """Length in Latin characters: about 4 make a token, 2 in other scripts, and 1 where words aren't spaced."""
    if text.isascii():
        return len(text)
    unspaced = sum(len(run) for run in _UNSPACED.findall(text))
    other = sum(ord(c) >= _LATIN_END and c.isalpha() for c in text) - unspaced
    return len(text) + 3 * unspaced + max(0, other)


def estimate_tokens_for_length(characters: int) -> int:
    # shortcut: ~4 characters per token for English; plug in the model tokenizer if budgets must be exact.
    return max(1, math.ceil(characters / 4))


def split_sentences(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    for match in _SENTENCE_SPLIT.finditer(text):
        following = text[match.end() :].lstrip(_OPENING)[:1]
        if following.islower():  # "approx. ten": the stop ended a word, not the sentence
            continue
        parts.append(text[start : match.end()])
        start = match.end()
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def words(text: str) -> list[str]:
    """Words in lower case; text without spaces becomes overlapping pairs of characters, as search engines do."""
    found = _WORD.findall(text.lower())
    if text.isascii():
        return found
    split: list[str] = []
    for word in found:
        end = 0
        for run in _UNSPACED.finditer(word):
            if run.start() > end:
                split.append(word[end : run.start()])
            characters = run.group()
            split += [characters[i : i + 2] for i in range(max(1, len(characters) - 1))]
            end = run.end()
        if end < len(word):
            split.append(word[end:])
    return split


def keyword_terms(text: str) -> list[str]:
    return [w for w in words(text) if w not in STOPWORDS and (len(w) > 1 or w.isdigit())]


def term_id(term: str) -> int:
    return zlib.crc32(term.encode("utf-8"))


def bm25_document_vector(text: str, k1: float = 1.2, b: float = 0.75, avg_len: float = 256.0) -> dict[int, float]:
    """BM25 term-frequency weights; Qdrant multiplies in IDF (sparse vector ``modifier=idf``).

    shortcut: fixed average document length (as FastEmbed's BM25 does); per-collection averages would be exact.
    """
    terms = keyword_terms(text)
    counts = Counter(terms)
    norm = k1 * (1 - b + b * len(terms) / avg_len)
    return {term_id(t): tf * (k1 + 1) / (tf + norm) for t, tf in counts.items()}


def bm25_query_vector(text: str) -> dict[int, float]:
    return {term_id(t): 1.0 for t in set(keyword_terms(text))}


def shingles(text: str, size: int = 5) -> set[int]:
    tokens = words(text)
    if len(tokens) < size:
        return {hash(" ".join(tokens))}
    return {hash(" ".join(tokens[i : i + size])) for i in range(len(tokens) - size + 1)}


def jaccard(left: set[int], right: set[int]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def normalize_question(text: str) -> str:
    return " ".join(words(text))
