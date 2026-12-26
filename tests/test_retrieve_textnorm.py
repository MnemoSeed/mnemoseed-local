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
