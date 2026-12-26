"""Text normalization shared by the read path's content dedup.

Implements the ``mnemoseed-normalize/1`` rule: NFKC, casefold, zero-width
characters to spaces, punctuation and symbols removed, whitespace collapsed.
"""

from __future__ import annotations

import hashlib
import threading
import unicodedata
from collections import OrderedDict

__all__ = ["NORMALIZATION_ID", "normalize_text", "text_sha256"]

NORMALIZATION_ID = "mnemoseed-normalize/1"

_ZERO_WIDTH = frozenset("\u200b\u200c\u200d\ufeff")
_TRANSLATION: dict[int, str | None] | None = None

#: Bounded content-keyed memo for normalized hashes: pure function of the
#: exact text, capped by entry count and total characters.
_HASH_CACHE_ENTRIES = 1024
_HASH_CACHE_CHARS = 4_000_000
_hash_cache: OrderedDict[str, str] = OrderedDict()
_hash_cache_chars = 0
_hash_cache_lock = threading.Lock()


def _translation_table() -> dict[int, str | None]:
    """Build the codepoint translation table once: drop P*/S*, fold whitespace."""
    global _TRANSLATION
    if _TRANSLATION is None:
        table: dict[int, str | None] = {}
        for code in range(0x110000):
            char = chr(code)
            if unicodedata.category(char)[0] in ("P", "S"):
                table[code] = None
            elif char.isspace() or char in _ZERO_WIDTH:
                table[code] = " "
        _TRANSLATION = table
    return _TRANSLATION


def normalize_text(text: str) -> str:
    value = text if unicodedata.is_normalized("NFKC", text) else unicodedata.normalize("NFKC", text)
    value = value.casefold().translate(_translation_table())
    return " ".join(value.split())


def text_sha256(text: str) -> str:
    global _hash_cache_chars
    with _hash_cache_lock:
        cached = _hash_cache.get(text)
        if cached is not None:
            _hash_cache.move_to_end(text)
            return cached
    digest = hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()
    with _hash_cache_lock:
        if text not in _hash_cache:
            _hash_cache[text] = digest
            _hash_cache_chars += len(text)
            while len(_hash_cache) > _HASH_CACHE_ENTRIES or _hash_cache_chars > _HASH_CACHE_CHARS:
                evicted_key, _ = _hash_cache.popitem(last=False)
                _hash_cache_chars -= len(evicted_key)
    return digest
