"""Normalization and text-similarity primitives for probe-set construction."""

from __future__ import annotations

import pytest

from mnemoseed_local.eval.realcorpus_recall import normalize


def test_normalize_fullwidth_case_punct_whitespace() -> None:
    assert normalize.normalize_text("ＡＢＣ，　Ｃ") == "abc c"


def test_normalize_deletes_punctuation_without_inserting_space() -> None:
    assert normalize.normalize_text("a,b") == "ab"
    assert normalize.normalize_text("  a ,, b  ") == "a b"


def test_normalize_casefold_expands_sharp_s() -> None:
    assert normalize.normalize_text("Straße") == "strasse"


def test_char_ngrams_cjk_unspaced() -> None:
    assert normalize.char_ngrams("记忆 里") == normalize.char_ngrams("记忆里")


def test_char_ngrams_empty_text() -> None:
    assert normalize.char_ngrams("   ") == frozenset()


def test_short_text_single_gram() -> None:
    assert normalize.char_ngrams("abc") == frozenset({"abc"})


def test_jaccard_empty_and_disjoint() -> None:
    assert normalize.jaccard(frozenset(), frozenset()) == 1.0
    assert normalize.jaccard(frozenset({"a"}), frozenset()) == 0.0
    assert normalize.jaccard(frozenset({"a"}), frozenset({"b"})) == 0.0
    assert normalize.jaccard(frozenset({"a", "b"}), frozenset({"b"})) == 0.5


def test_text_sha256_stable_and_case_folded() -> None:
    assert normalize.text_sha256("AbC") == normalize.text_sha256("abc")
    assert len(normalize.text_sha256("abc")) == 64


def test_normalize_zero_width_and_ideographic_space() -> None:
    assert normalize.normalize_text("a\u200b\u3000b") == "a b"
    assert normalize.normalize_text("\u200b Ｂ\u200b") == "b"


@pytest.mark.parametrize("char", ["\u200b", "\u200c", "\u200d", "\ufeff"])
def test_normalize_all_zero_width_characters(char: str) -> None:
    assert normalize.normalize_text(f"a{char}b") == "a b"
    assert normalize.normalize_text(f"{char}a{char}") == "a"
    assert normalize.normalize_text(f"a{char}{char}b") == "a b"


def test_entity_text_preserves_case_and_backticks() -> None:
    assert normalize.entity_text("Ｆｉｘ `Generate_Notes`！") == "Fix `Generate_Notes`!"
    assert normalize.entity_text("a,b") == "a,b"


def test_normalization_id() -> None:
    assert normalize.NORMALIZATION_ID == "mnemoseed-normalize/1"
    assert normalize.NGRAM_N == 5
