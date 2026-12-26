"""Product normalization parity with the eval normalizer.

The product and the eval probe set share one normalization rule
(``mnemoseed-normalize/1``): the product module is the only implementation the
kernel may import, and the eval module keeps its own copy. Both must hash the
same fixed sample to the same value, or the content-dedup key and the hit rule
would disagree about what counts as the same text.
"""

from __future__ import annotations

import hashlib
import inspect
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mnemoseed_local.eval.realcorpus_recall import normalize as eval_normalize
from mnemoseed_local.retrieve import textnorm

#: Mixed CJK, whitespace, zero-width and Unicode cases, including the eval
#: suite's own pinned examples.
_SAMPLE: tuple[str, ...] = (
    "",
    "   ",
    "Plain ASCII sentence.",
    "ＡＢＣ，　Ｃ",
    "a,b",
    "  a ,, b  ",
    "Straße",
    "记忆 里",
    " 记忆\t里 \n",
    "a\u200b\u3000b",
    "\u200b\u200c\u200d\ufeff",
    "混合 CJK and ASCII — with punctuation! 123  456",
    "emoji 😀 symbols",
    "first line\r\nsecond line",
)


def test_the_normalization_identifier_is_the_shared_prd_rule() -> None:
    assert textnorm.NORMALIZATION_ID == "mnemoseed-normalize/1"
    assert textnorm.NORMALIZATION_ID == eval_normalize.NORMALIZATION_ID


@pytest.mark.parametrize("text", _SAMPLE)
def test_product_normalizer_matches_the_eval_normalizer_value_for_value(text: str) -> None:
    assert textnorm.normalize_text(text) == eval_normalize.normalize_text(text)
    assert textnorm.text_sha256(text) == eval_normalize.text_sha256(text)


def test_the_text_hash_is_the_sha256_of_the_normalized_text() -> None:
    assert textnorm.text_sha256("ＡＢＣ，　Ｃ") == hashlib.sha256(b"abc c").hexdigest()
    assert textnorm.text_sha256("  a ,, b  ") == hashlib.sha256(b"a b").hexdigest()
    assert textnorm.text_sha256("记忆\u3000里") == textnorm.text_sha256("记忆 里")


def test_the_kernel_imports_the_product_normalizer_without_the_eval_package() -> None:
    import ast

    from mnemoseed_local.storage.drivers import lancedb_embedded

    source = Path(inspect.getsourcefile(lancedb_embedded) or "").read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)

    assert "mnemoseed_local.retrieve.textnorm" in imported
    assert not any(
        name == "mnemoseed_local.eval" or name.startswith("mnemoseed_local.eval.") for name in imported
    )


def _reset_hash_cache(monkeypatch: pytest.MonkeyPatch, *, entries: int, chars: int) -> None:
    monkeypatch.setattr(textnorm, "_hash_cache", OrderedDict())
    monkeypatch.setattr(textnorm, "_hash_cache_chars", 0)
    monkeypatch.setattr(textnorm, "_HASH_CACHE_ENTRIES", entries)
    monkeypatch.setattr(textnorm, "_HASH_CACHE_CHARS", chars)


def test_hash_cache_eviction_keeps_the_character_accounting_and_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_hash_cache(monkeypatch, entries=3, chars=10**9)
    for index in range(40):
        text = f"text-{index}-" + "x" * (index % 7)
        digest = textnorm.text_sha256(text)
        assert len(digest) == 64
        assert len(textnorm._hash_cache) <= 3
        assert textnorm._hash_cache_chars == sum(len(key) for key in textnorm._hash_cache)
    assert len(textnorm._hash_cache) == 3


def test_hash_cache_char_bound_evicts_the_oldest_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_hash_cache(monkeypatch, entries=100, chars=12)
    textnorm.text_sha256("aaaaaaaa")
    textnorm.text_sha256("bbbbbbbb")

    assert list(textnorm._hash_cache) == ["bbbbbbbb"]
    assert textnorm._hash_cache_chars == 8


def test_hash_cache_evicts_an_oversized_single_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_hash_cache(monkeypatch, entries=10, chars=4)

    digest = textnorm.text_sha256("longer-than-bound")

    assert len(digest) == 64
    assert textnorm._hash_cache == {}
    assert textnorm._hash_cache_chars == 0


def test_hash_cache_is_thread_safe_under_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_hash_cache(monkeypatch, entries=4, chars=40)
    texts = [f"thread-text-{index:02d}-" + "y" * (index % 5) for index in range(64)]
    expected = {
        text: hashlib.sha256(textnorm.normalize_text(text).encode("utf-8")).hexdigest() for text in texts
    }

    def work(worker: int) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        for step in range(30):
            text = texts[(worker * 7 + step) % len(texts)]
            results.append((text, textnorm.text_sha256(text)))
        return results

    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(work, range(8)))

    for batch in batches:
        for text, digest in batch:
            assert digest == expected[text]
    assert len(textnorm._hash_cache) <= 4
    assert textnorm._hash_cache_chars == sum(len(key) for key in textnorm._hash_cache)
    assert textnorm._hash_cache_chars <= 40
