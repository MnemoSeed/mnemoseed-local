"""Normalization and text-similarity primitives for probe-set construction."""

from __future__ import annotations

import hashlib
import re
import unicodedata

NORMALIZATION_ID = "mnemoseed-normalize/1"
NGRAM_N = 5

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), " ")


def normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).casefold()
    value = value.translate(_ZERO_WIDTH)
    value = "".join(char for char in value if not unicodedata.category(char).startswith(("P", "S")))
    value = "".join(" " if char.isspace() else char for char in value)
    return re.sub(r" +", " ", value).strip(" ")


def entity_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def text_sha256(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def char_ngrams(text: str, n: int = NGRAM_N) -> frozenset[str]:
    value = normalize_text(text).replace(" ", "")
    if not value:
        return frozenset()
    if len(value) < n:
        return frozenset({value})
    return frozenset(value[index : index + n] for index in range(len(value) - n + 1))


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)
