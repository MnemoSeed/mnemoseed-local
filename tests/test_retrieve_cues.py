"""PRD-03 FR-3.2: retrieval-side cue extractor — deterministic routing cues.

The extractor parses recent conversation text into the same ``Cues`` shape the
capture funnel stamps at write time (FR-1.6), plus a coarse intent signal, so
query-side cues are directly comparable to the chunk-side cues for entity
overlap and the situational-weak-cue rerank weight (FR-3.14).
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re

import pytest

from mnemoseed_local.eval.benchmarks.hashing import canonical_json
from mnemoseed_local.retrieve import cues as cues_module
from mnemoseed_local.retrieve.cues import (
    CueConfig,
    CueExtractor,
    ExtractedCues,
    Intent,
    content_lexical_rule_summary,
    content_tokens,
    extract_cues,
    lexical_shadow_tokens,
    pool_bm25,
    pool_document_frequency,
    pool_lexical_content,
    query_content_terms,
    standardize,
)
from mnemoseed_local.schema.stamp import Cues

EXTRACT = CueExtractor().extract


# --------------------------------------------------------------- entities


def test_backticked_identifiers_become_entities() -> None:
    result = EXTRACT("refactor `connect_pool` and `retry_logic` before the release")
    assert result.cues.entities == ["connect_pool", "retry_logic"]


def test_capitalized_tokens_become_entities() -> None:
    result = EXTRACT("LanceDb and BgeM3 are both embedded; MnemoSeed uses them")
    entities = result.cues.entities
    assert "LanceDb" in entities
    assert "BgeM3" in entities
    assert "MnemoSeed" in entities


def test_plain_sentence_initial_words_are_not_entities() -> None:
    result = EXTRACT("The BgeM3 model is here")
    assert "The" not in result.cues.entities


def test_cjk_runs_become_entities() -> None:
    result = EXTRACT("修复了版本链的分片问题")
    entities = result.cues.entities
    assert "版本链" in entities
    assert "分片" in entities


def test_file_path_basename_becomes_entity() -> None:
    result = EXTRACT("changed src/mnemoseed/capture/scorer.py again")
    assert "scorer.py" in result.cues.entities


def test_malformed_path_segments_are_guarded() -> None:
    result = EXTRACT("see x/..y and a/b/.")
    assert result.cues.entities == ["b"]
    assert result.cues.project == "b"


def test_entity_dedup_is_casefold_and_order_is_first_seen() -> None:
    result = EXTRACT("`connect_pool` then `Connect_Pool` again")
    assert result.cues.entities == ["connect_pool"]


def test_entities_cap_enforced() -> None:
    result = CueExtractor(CueConfig(entities_cap=2)).extract("FooBar BazQux CorgePlugh GraultThud")
    assert result.cues.entities == ["FooBar", "BazQux"]


def test_id_shaped_all_caps_token_becomes_entity() -> None:
    result = extract_cues("PRD-387 hookless surfaces")
    assert "PRD-387" in result.cues.entities


def test_short_id_tokens_become_entities() -> None:
    result = extract_cues("L1 L2 L3")
    assert result.cues.entities == ["L1", "L2", "L3"]


def test_all_caps_prose_words_are_not_id_entities() -> None:
    result = extract_cues("JSON API TODO are not identifiers")
    assert not {"JSON", "API", "TODO"} & set(result.cues.entities)


# --------------------------------------------------------------- project


def test_windows_path_project_resolves_to_repo() -> None:
    result = EXTRACT("pushed to " + r"G:\Development\MnemoSeed\core" + " and rebuilt")
    assert result.cues.project == "MnemoSeed"


def test_org_slash_repo_is_project() -> None:
    result = EXTRACT("merged kumhou/Opmiere into main")
    assert result.cues.project == "Opmiere"


def test_most_recent_project_mention_wins() -> None:
    result = EXTRACT("worked on G:/Development/AlphaOne then moved to G:/Development/Opmiere")
    assert result.cues.project == "Opmiere"


def test_relative_source_path_does_not_yield_project() -> None:
    result = EXTRACT("fixed the bug in src/mnemoseed/capture/scorer.py")
    assert result.cues.project is None


def test_explicit_project_noun_after_keyword() -> None:
    result = EXTRACT("the Opmiere repo needs a v2")
    assert result.cues.project == "Opmiere"


def test_user_home_path_yields_no_project() -> None:
    result = EXTRACT(r"C:\Users\alice")
    assert result.cues.project is None


def test_user_desktop_file_yields_no_project() -> None:
    result = EXTRACT(r"edited C:\Users\alice\Desktop\notes.txt")
    assert result.cues.project is None


def test_url_org_repo_with_subpath_yields_project() -> None:
    result = EXTRACT("check github.com/kumhou/Opmiere/pull/12")
    assert result.cues.project == "Opmiere"
    assert "12" not in result.cues.entities
    assert "github.com" not in result.cues.tools_used


# --------------------------------------------------------------- tools


def test_mcp_tool_shapes() -> None:
    result = EXTRACT("called mcp__MCP_DOCKER__browser_click and mcp__n8n_mcp__get_node")
    assert "mcp__MCP_DOCKER__browser_click" in result.cues.tools_used
    assert "mcp__n8n_mcp__get_node" in result.cues.tools_used


def test_backticked_camel_kebab_snake_are_tools() -> None:
    result = EXTRACT("ran `retryQueue`, `clean-up`, and `browser_click`")
    assert "retryQueue" in result.cues.tools_used
    assert "clean-up" in result.cues.tools_used
    assert "browser_click" in result.cues.tools_used


def test_dotted_tool_name_is_tool() -> None:
    result = EXTRACT("check memory.recall when unsure")
    assert "memory.recall" in result.cues.tools_used


def test_dotted_filename_is_not_tool() -> None:
    result = EXTRACT("edited scorer.py and base.py")
    assert result.cues.tools_used == []


def test_backticked_config_filename_is_not_tool() -> None:
    result = EXTRACT("read `config.toml`")
    assert result.cues.tools_used == []
    assert "config.toml" in result.cues.entities


def test_backticked_python_filename_is_not_tool() -> None:
    result = EXTRACT("open `scorer.py`")
    assert result.cues.tools_used == []
    assert "scorer.py" in result.cues.entities


def test_hostname_dotted_token_is_not_tool() -> None:
    result = EXTRACT("check github.com/kumhou/Opmiere")
    assert result.cues.tools_used == []
    assert result.cues.project == "Opmiere"


def test_plain_lowercase_backtick_is_entity_only() -> None:
    result = EXTRACT("run `python` to verify")
    assert "python" in result.cues.entities
    assert result.cues.tools_used == []


def test_tools_cap_enforced() -> None:
    result = CueExtractor(CueConfig(tools_cap=2)).extract("`firstTool` `secondTool` `thirdTool`")
    assert result.cues.tools_used == ["firstTool", "secondTool"]


# --------------------------------------------------------------- intent


def test_intent_debug_english() -> None:
    assert EXTRACT("this bug keeps crashing — fix the traceback").intent is Intent.DEBUG


def test_intent_debug_chinese() -> None:
    assert EXTRACT("这个报错又卡死了，帮忙修一下").intent is Intent.DEBUG


def test_intent_implement_english() -> None:
    assert EXTRACT("let's implement the migration and deploy it").intent is Intent.IMPLEMENT


def test_intent_implement_chinese() -> None:
    assert EXTRACT("重构一下评分模块，然后新增测试").intent is Intent.IMPLEMENT


def test_intent_decide_english() -> None:
    assert EXTRACT("I decided to go with LanceDb instead").intent is Intent.DECIDE


def test_intent_decide_chinese() -> None:
    assert EXTRACT("决定改用 pgvector 做向量库").intent is Intent.DECIDE


def test_intent_recall_english() -> None:
    assert EXTRACT("as we discussed last time, keep it simple").intent is Intent.RECALL


def test_intent_recall_chinese() -> None:
    assert EXTRACT("我们之前讨论过这个方案").intent is Intent.RECALL


def test_intent_other() -> None:
    assert EXTRACT("the weather is pleasant today").intent is Intent.OTHER


def test_intent_reasons_report_markers() -> None:
    result = EXTRACT("这个报错要修")
    assert "报错" in result.intent_reasons


# ------------------------------------------- situational weak cues + contract


def test_host_project_time_bucket_context_passes_through() -> None:
    result = EXTRACT(
        "work on the cache loader",
        host="cursor",
        project="MnemoSeed",
        time_bucket="2026-W32",
    )
    assert result.cues.host == "cursor"
    assert result.cues.project == "MnemoSeed"
    assert result.cues.time_bucket == "2026-W32"


def test_text_project_overrides_context_project() -> None:
    result = EXTRACT("release kumhou/Opmiere today", project="MnemoSeed")
    assert result.cues.project == "Opmiere"


def test_empty_text_is_benign() -> None:
    result = EXTRACT("   ")
    assert result.cues.entities == []
    assert result.cues.project is None
    assert result.cues.tools_used == []
    assert result.intent is Intent.OTHER


def test_empty_text_with_context_still_passes_weak_cues() -> None:
    result = EXTRACT("", host="claude-code", time_bucket="2026-W32")
    assert result.cues.host == "claude-code"
    assert result.cues.time_bucket == "2026-W32"


def test_output_is_stable_across_calls() -> None:
    text = "debug `connect_pool` in G:/Development/Opmiere after the mcp__MCP_DOCKER__browser_click run"
    assert EXTRACT(text) == EXTRACT(text)


def test_result_uses_the_capture_cues_schema() -> None:
    result = EXTRACT("anything")
    assert isinstance(result.cues, Cues)


def test_module_level_convenience_matches() -> None:
    result = extract_cues("fix the `heater` bug", host="cursor")
    assert isinstance(result, ExtractedCues)
    assert result.intent is Intent.DEBUG
    assert "heater" in result.cues.entities
    assert result.cues.host == "cursor"


# --------------------------------------------------------------- lexical shadow


def test_shadow_preserves_extractor_entities() -> None:
    tokens = lexical_shadow_tokens("LanceDb loader config", None)
    assert "LanceDb" in tokens


def test_shadow_joins_lowercase_ascii_words() -> None:
    tokens = lexical_shadow_tokens("atlasdb index rebuild ran clean overnight", None)
    assert "atlasdb" in tokens
    assert "rebuild" in tokens
    assert "overnight" in tokens


def test_shadow_excludes_stopwords_and_short_tokens() -> None:
    tokens = lexical_shadow_tokens("the cat is on the mat at it ran", None)
    assert "the" not in tokens
    assert "is" not in tokens
    assert "on" not in tokens
    assert "at" not in tokens
    assert "it" not in tokens
    assert "cat" in tokens
    assert "mat" in tokens


def test_shadow_cap_is_24() -> None:
    text = " ".join(f"tok{i:02d}word" for i in range(40))
    assert len(lexical_shadow_tokens(text, None)) == 24


def test_shadow_dedupes_case_insensitively_keeping_the_entity_form() -> None:
    tokens = lexical_shadow_tokens("AtlasDb atlasdb loader", None)
    folded = [token.casefold() for token in tokens]
    assert folded.count("atlasdb") == 1
    assert "AtlasDb" in tokens


def test_shadow_tokens_are_unique() -> None:
    tokens = lexical_shadow_tokens("loader loader loader Loader", None)
    assert tokens.count("loader") == 1


def test_shadow_is_deterministic() -> None:
    text = "AtlasDb loader 重构 index rebuild 夜间"
    assert lexical_shadow_tokens(text, None) == lexical_shadow_tokens(text, None)


# --------------------------------------------------------------- sealed corpus

_SEALED_SEED = 20261231
_SEALED_COUNT = 520

_SEALED_CONFIGS: tuple[CueConfig, ...] = (
    CueConfig(),
    CueConfig(entities_cap=2, cjk_run_min=5),
    CueConfig(entities_cap=30),
)

_CAMEL_TOOLS = (
    "retryQueue",
    "syncCache",
    "loadConfig",
    "runSweep",
    "parseStamp",
    "resolveCue",
    "buildIndex",
    "checkHealth",
)
_SNAKE_TOOLS = ("connect_pool", "retry_logic", "browser_click", "score_reader")
_KEBAB_TOOLS = ("clean-up", "spill-over", "warm-up")
_DOTTED_TOOLS = ("memory.recall", "bridge.augment", "atlas.query")
_MCP_TOOLS = (
    "mcp__MCP_DOCKER__browser_click",
    "mcp__n8n_mcp__get_node",
    "mcp__memory__search_nodes",
)
_BACKTICK_FORMS = (
    "`C:/Users/alice/Desktop/notes.txt`",
    "`G:\\Development\\MnemoSeed\\core\\scorer.py`",
    "`src/mnemoseed/retrieve/cues.py`",
    "`CueExtractor`",
    "`PRD-387`",
    "`修复了版本链的分片问题`",
    "`connect_pool`",
    "`retryQueue`",
    "`mcp__MCP_DOCKER__browser_click`",
    "`config.toml`",
    "`python`",
    "`2026-12-31`",
)
_PATHS = (
    "C:\\Users\\alice\\Desktop\\notes.txt",
    "G:\\Development\\MnemoSeed\\mnemoseed-local\\src\\retrieve\\cues.py",
    "/home/bob/work/Opmiere/retriever.py",
    "~/projects/AlphaOne/main.ts",
    "src/mnemoseed/capture/scorer.py",
    "docs/zh/prd/PRD-448-recall-cue-bridge-brief-v2.md",
    "kumhou/Opmiere",
    "github.com/kumhou/Opmiere/pull/12",
)
_BARE_FILES = ("scorer.py", "config.toml", "README.md", "notes.txt", "index.ts", "data.json")
_CJK_PHRASES = (
    "修复了版本链的分片问题",
    "我们之前讨论过这个方案",
    "这个报错又卡死了",
    "重构评分模块然后新增测试",
    "感觉索引重建很慢",
    "检索结果不稳定",
    "缓存命中率下降",
)
_PROSE_SENTENCES = (
    "the weather is pleasant today",
    "we should keep the loader simple",
    "the rebuild ran clean overnight",
    "atlasdb index rebuild ran clean overnight",
    "The BgeM3 model is here",
    "LanceDb and BgeM3 are both embedded",
    "JSON API TODO are not identifiers",
    "the Opmiere repo needs a v2",
    "decided to go with LanceDb instead",
    "implement the migration and deploy it",
    "PRD-387 hookless surfaces",
    "L1 L2 L3",
)
_CAP_TOKENS = ("AlphaOne", "BetaTwo", "GammaThree", "MnemoSeed", "LanceDb", "BgeM3", "DeltaFour", "OmegaFive")
_ID_TOKENS = ("PRD-387", "PRD-448", "L2", "ERR-42", "A1", "TICKET-9")
_LONG_WORDS = (
    "loader",
    "index",
    "rebuild",
    "overnight",
    "atlasdb",
    "archival",
    "workload",
    "storage",
    "nightly",
    "primary",
    "shadow",
    "entity",
    "extract",
    "window",
    "segment",
    "buffer",
    "score",
    "vector",
    "probe",
    "rescue",
    "candidate",
    "ranking",
    "payload",
    "digest",
    "golden",
    "fixture",
    "corpus",
    "sample",
    "matrix",
    "output",
    "prefix",
    "suffix",
)


def _sealed_texts() -> list[str]:
    """Deterministic corpus mixing the declared shape families.

    Families: backticked paths, Capitalized tokens, all-caps IDs and CJK glue;
    CamelCase/snake/kebab backticked tools; Windows, POSIX, relative and URL
    paths; dotted and MCP tool shapes; bare filenames; prose; long lowercase
    ASCII word runs; and tool-heavy backtick runs.
    """
    rng = random.Random(_SEALED_SEED)
    texts: list[str] = []
    for index in range(_SEALED_COUNT):
        family = index % 8
        if family == 0:
            forms = [_BACKTICK_FORMS[(index + offset) % len(_BACKTICK_FORMS)] for offset in range(4)]
            texts.append(" ".join(forms) + " " + rng.choice(_PROSE_SENTENCES))
        elif family == 1:
            paths = [rng.choice(_PATHS) for _ in range(3)]
            files = [rng.choice(_BARE_FILES) for _ in range(2)]
            texts.append("edited " + " ".join(paths + files) + " " + rng.choice(_PROSE_SENTENCES))
        elif family == 2:
            phrases = [rng.choice(_CJK_PHRASES) for _ in range(2)]
            texts.append(
                " ".join(phrases) + " `" + rng.choice(_CJK_PHRASES) + "` " + rng.choice(_PROSE_SENTENCES)
            )
        elif family == 3:
            words = rng.sample(_LONG_WORDS, 28)
            texts.append(" ".join(words) + " " + rng.choice(_PROSE_SENTENCES))
        elif family == 4:
            tools = [f"`runTask{i:02d}`" for i in range(20)]
            extra = rng.choice(_CAMEL_TOOLS + _SNAKE_TOOLS + _KEBAB_TOOLS)
            texts.append("ran " + " ".join(tools) + f" and `{extra}`")
        elif family == 5:
            dotted = [rng.choice(_DOTTED_TOOLS) for _ in range(2)]
            mcp = [rng.choice(_MCP_TOOLS) for _ in range(2)]
            texts.append("called " + " ".join(dotted + mcp) + " " + rng.choice(_PROSE_SENTENCES))
        elif family == 6:
            caps = [rng.choice(_CAP_TOKENS) for _ in range(2)]
            ids = [rng.choice(_ID_TOKENS) for _ in range(2)]
            files = [rng.choice(_BARE_FILES) for _ in range(2)]
            texts.append(" ".join(caps + ids + files) + " " + rng.choice(_PROSE_SENTENCES))
        else:
            parts = [
                rng.choice(_PROSE_SENTENCES),
                rng.choice(_PATHS),
                rng.choice(_CAP_TOKENS),
                rng.choice(_DOTTED_TOOLS),
                rng.choice(_CJK_PHRASES),
                rng.choice(_BACKTICK_FORMS),
            ]
            texts.append(" ".join(parts))
    return texts


def _config_record(config: CueConfig) -> dict[str, int]:
    return {
        "entities_cap": config.entities_cap,
        "tools_cap": config.tools_cap,
        "cjk_run_min": config.cjk_run_min,
        "cjk_run_max": config.cjk_run_max,
    }


def _sealed_records() -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for text in _sealed_texts():
        for config in _SEALED_CONFIGS:
            result = CueExtractor(config).extract(text)
            records.append(
                {
                    "text": text,
                    "config": _config_record(config),
                    "entities": list(result.cues.entities),
                    "tools_used": list(result.cues.tools_used),
                    "project": result.cues.project,
                    "intent": result.intent.value,
                    "intent_reasons": list(result.intent_reasons),
                }
            )
    return records


def _sealed_stream_sha256() -> str:
    lines = [json.dumps(record, sort_keys=True, ensure_ascii=False) for record in _sealed_records()]
    return hashlib.sha256(("\n".join(lines) + "\n").encode("utf-8")).hexdigest()


# --------------------------------------------------------- lexical token goldens

_CAP_30_TEXT = " ".join(f"`Alpha{i:02d}Zed`" for i in range(32))

_Q5_CASES: tuple[tuple[str, CueConfig | None, tuple[str, ...]], ...] = (
    ("LanceDb loader config", None, ("LanceDb", "loader", "config")),
    (
        "atlasdb index rebuild ran clean overnight",
        None,
        ("atlasdb", "index", "rebuild", "ran", "clean", "overnight"),
    ),
    ("the cat is on the mat at it ran", None, ("cat", "mat", "ran")),
    ("AtlasDb atlasdb loader", None, ("AtlasDb", "loader")),
    (
        "AtlasDb loader 重构 index rebuild 夜间",
        None,
        ("AtlasDb", "重构", "夜间", "loader", "index", "rebuild"),
    ),
    (
        "debug `connect_pool` in G:/Development/Opmiere after the mcp__MCP_DOCKER__browser_click run",
        None,
        ("connect_pool", "Opmiere", "debug", "run"),
    ),
    (
        "LanceDb and BgeM3 are both embedded; MnemoSeed uses them",
        None,
        ("LanceDb", "BgeM3", "MnemoSeed", "both", "embedded", "uses", "them"),
    ),
    ("修复了版本链的分片问题", None, ("修复", "版本链", "分片")),
    (
        "changed src/mnemoseed/capture/scorer.py again",
        None,
        ("scorer.py", "changed", "src", "mnemoseed", "capture", "scorer", "again"),
    ),
    ("`connect_pool` then `Connect_Pool` again", None, ("connect_pool", "again")),
    (
        r"pushed to G:\Development\MnemoSeed\core and rebuilt",
        None,
        ("core", "MnemoSeed", "pushed", "rebuilt"),
    ),
    (
        "check github.com/kumhou/Opmiere/pull/12",
        None,
        ("check", "github", "com", "kumhou", "pull"),
    ),
    ("run `python` to verify", None, ("python", "run", "verify")),
    (
        "called mcp__MCP_DOCKER__browser_click and mcp__n8n_mcp__get_node",
        None,
        ("called", "mcp__n8n_mcp__get_node"),
    ),
    ("PRD-387 hookless surfaces", None, ("PRD-387", "hookless", "surfaces")),
    ("L1 L2 L3", None, ("L1", "L2", "L3")),
    ("the Opmiere repo needs a v2", None, ("repo", "needs")),
    ("JSON API TODO are not identifiers", None, ("identifiers",)),
    ("path src/time/or", None, ("path", "src", "time")),
    ("check G:/Development/Opmiere/at", None, ("check",)),
    (
        "`src/mnemoseed/retrieve/cues.py`",
        None,
        ("src/mnemoseed/retrieve/cues.py", "src", "mnemoseed", "retrieve", "cues"),
    ),
    ("`CueExtractor` parses text", None, ("CueExtractor", "parses", "text")),
    ("`PRD-387` hookless surfaces", None, ("PRD-387", "hookless", "surfaces")),
    ("`修复了版本链的分片问题`", None, ("修复了版本链的分片问题",)),
    (
        "read `config.toml` and `scorer.py`",
        None,
        ("config.toml", "scorer.py", "read", "config", "toml", "scorer"),
    ),
    (
        "FooBar BazQux CorgePlugh GraultThud",
        CueConfig(entities_cap=2),
        ("FooBar", "BazQux"),
    ),
    (
        "修复了版本链的分片问题",
        CueConfig(entities_cap=2, cjk_run_min=5),
        (),
    ),
    (
        "`firstTool` `secondTool` `thirdTool`",
        CueConfig(entities_cap=2),
        ("firstTool", "secondTool"),
    ),
    (
        _CAP_30_TEXT,
        CueConfig(entities_cap=30),
        (
            "Alpha00Zed",
            "Alpha01Zed",
            "Alpha02Zed",
            "Alpha03Zed",
            "Alpha04Zed",
            "Alpha05Zed",
            "Alpha06Zed",
            "Alpha07Zed",
            "Alpha08Zed",
            "Alpha09Zed",
            "Alpha10Zed",
            "Alpha11Zed",
            "Alpha12Zed",
            "Alpha13Zed",
            "Alpha14Zed",
            "Alpha15Zed",
            "Alpha16Zed",
            "Alpha17Zed",
            "Alpha18Zed",
            "Alpha19Zed",
            "Alpha20Zed",
            "Alpha21Zed",
            "Alpha22Zed",
            "Alpha23Zed",
        ),
    ),
    (
        " ".join(_LONG_WORDS),
        None,
        (
            "loader",
            "index",
            "rebuild",
            "overnight",
            "atlasdb",
            "archival",
            "workload",
            "storage",
            "nightly",
            "primary",
            "shadow",
            "entity",
            "extract",
            "window",
            "segment",
            "buffer",
            "score",
            "vector",
            "probe",
            "rescue",
            "candidate",
            "ranking",
            "payload",
            "digest",
        ),
    ),
)

_SEALED_EXTRACT_DIGEST = "9f3d587b9b7ccefe3ce1982493a78a47f22d294d5e1e1e7fa1333f662c1bbf75"


def test_sealed_corpus_matches_pre_change_extract_digest() -> None:
    assert len(_sealed_texts()) >= 500
    assert _sealed_stream_sha256() == _SEALED_EXTRACT_DIGEST


def test_sealed_corpus_covers_declared_shapes() -> None:
    texts = _sealed_texts()
    joined = "\n".join(texts)
    assert "`src/mnemoseed/retrieve/cues.py`" in joined
    assert "`CueExtractor`" in joined
    assert "`PRD-387`" in joined
    assert "`修复了版本链的分片问题`" in joined
    assert "G:\\Development\\MnemoSeed" in joined
    assert "/home/bob/work/Opmiere/retriever.py" in joined
    assert "src/mnemoseed/capture/scorer.py" in joined
    assert "mcp__n8n_mcp__get_node" in joined
    assert "memory.recall" in joined
    assert "scorer.py" in joined
    assert any(len(re.findall(r"\b[a-z][a-z0-9_-]{2,}\b", text)) > 24 for text in texts)
    assert any(text.count("`") >= 34 for text in texts)


def test_shadow_entities_parity_on_sealed_corpus() -> None:
    for text in _sealed_texts():
        for config in _SEALED_CONFIGS:
            extractor = CueExtractor(config)
            assert extractor.shadow_entities(text) == extractor.extract(text).cues.entities


def test_lexical_shadow_token_goldens() -> None:
    for text, config, expected in _Q5_CASES:
        assert lexical_shadow_tokens(text, config) == expected


# --------------------------------------------------------- shadow entity surface


def test_shadow_entities_mask_backticked_spans() -> None:
    extractor = CueExtractor()
    assert extractor.shadow_entities("`src/mnemoseed/retrieve/cues.py`") == ["src/mnemoseed/retrieve/cues.py"]
    assert extractor.shadow_entities("`修复了版本链的分片问题`") == ["修复了版本链的分片问题"]


def test_shadow_entities_order_and_casefold_dedup() -> None:
    text = "`connect_pool` then `Connect_Pool` and `retryQueue`"
    extractor = CueExtractor()
    assert extractor.shadow_entities(text) == ["connect_pool", "retryQueue"]
    assert extractor.shadow_entities(text) == extractor.extract(text).cues.entities


def test_shadow_entities_honors_entities_cap() -> None:
    text = "AlphaOne BetaTwo GammaThree DeltaFour"
    assert CueExtractor(CueConfig(entities_cap=2)).shadow_entities(text) == ["AlphaOne", "BetaTwo"]
    assert CueExtractor(CueConfig(entities_cap=3)).shadow_entities(text) == [
        "AlphaOne",
        "BetaTwo",
        "GammaThree",
    ]


def test_shadow_entities_cap_boundaries() -> None:
    text = " ".join(f"Alpha{i:02d}Zed" for i in range(30))
    for cap in (23, 24, 25, 30):
        assert len(CueExtractor(CueConfig(entities_cap=cap)).shadow_entities(text)) == cap


def test_shadow_entities_honors_cjk_run_min() -> None:
    text = "修复了版本链的分片问题"
    configured = CueExtractor(CueConfig(cjk_run_min=5))
    assert configured.shadow_entities(text) == configured.extract(text).cues.entities
    assert configured.shadow_entities(text) == []
    assert CueExtractor().shadow_entities(text) == ["修复", "版本链", "分片"]


def test_shadow_entities_omit_tools_projects_and_intent() -> None:
    extractor = CueExtractor()
    tool_text = "called mcp__n8n_mcp__get_node and memory.recall"
    result = extractor.extract(tool_text)
    assert "mcp__n8n_mcp__get_node" in result.cues.tools_used
    assert "memory.recall" in result.cues.tools_used
    assert extractor.shadow_entities(tool_text) == []
    intent_text = "this bug keeps crashing — fix the traceback"
    assert extractor.extract(intent_text).intent is Intent.DEBUG
    assert extractor.shadow_entities(intent_text) == []
    project_text = "the Opmiere repo needs a v2"
    assert extractor.extract(project_text).cues.project == "Opmiere"
    assert extractor.shadow_entities(project_text) == []


def test_shadow_entities_never_call_extract(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("extract must not run on the shadow path")

    monkeypatch.setattr(CueExtractor, "extract", boom)
    assert CueExtractor().shadow_entities("LanceDb loader config") == ["LanceDb"]


def test_shadow_tokens_never_call_extract(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("extract must not run on the shadow path")

    monkeypatch.setattr(CueExtractor, "extract", boom)
    assert lexical_shadow_tokens("LanceDb loader config", None) == ("LanceDb", "loader", "config")


def test_shadow_skips_tool_project_and_intent_scans(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("shadow path must not scan tools, projects or intent")

    monkeypatch.setattr(cues_module, "_classify_intent", boom)
    monkeypatch.setattr(cues_module, "_resolve_project", boom)
    monkeypatch.setattr(cues_module, "_is_tool_name", boom)
    text = "the bug in `retryQueue` at G:/Development/Opmiere/core and memory.recall mcp__n8n_mcp__get_node"
    assert CueExtractor().shadow_entities(text) == ["retryQueue", "core"]
    assert lexical_shadow_tokens(text, None) == (
        "retryQueue",
        "core",
        "bug",
        "memory",
        "recall",
        "mcp__n8n_mcp__get_node",
    )


def test_shadow_tokens_use_passed_config_positionally() -> None:
    text = "FooBar BazQux CorgePlugh GraultThud"
    assert lexical_shadow_tokens(text, CueConfig(entities_cap=2)) == ("FooBar", "BazQux")


def test_tools_are_not_derived_from_capped_entities() -> None:
    text = " ".join(f"`runTask{i:02d}`" for i in range(20))
    capped = CueExtractor(CueConfig(entities_cap=2)).extract(text)
    assert capped.cues.entities == ["runTask00", "runTask01"]
    assert capped.cues.tools_used == [f"runTask{i:02d}" for i in range(8)]
    wide = CueExtractor(CueConfig(tools_cap=20)).extract(text)
    assert len(wide.cues.entities) == 16
    assert wide.cues.tools_used == [f"runTask{i:02d}" for i in range(20)]


# ------------------------------------------------------- lexical content term

_STOPWORDS_SHA256 = "586d64ae46428ad138a4cffa4f42a25cfafc26e29f0e8732d844efd25173b5d5"
_RULE_SUMMARY_SHA256 = "ad384854b01529e0218c4fb9dfc15417f5adf0afa0f35836adde37c9447fafcf"
_LONG_QUERY = " ".join(f"t{i:02d}" for i in range(1, 41))


def test_lexical_content_constants_are_frozen() -> None:
    assert cues_module.LEXICAL_CONTENT_RULE_ID == "mnemoseed-lexical-content/1"
    assert cues_module.LEXICAL_BM25_K1 == 1.2
    assert cues_module.LEXICAL_BM25_B == 0.75
    assert cues_module.LEXICAL_BM25_NORM == 1.0
    assert cues_module.LEXICAL_QUERY_TERM_CAP == 32
    assert cues_module.LEXICAL_DOC_CHAR_CAP == 16000


def test_standardize_folds_case_diacritics_and_width_keeping_punctuation() -> None:
    assert standardize("café / Straße / Ｌｏａｄｅｒ") == "cafe / strasse / loader"
    assert standardize("lancedb_embedded.py") == "lancedb_embedded.py"


def test_content_tokens_keep_stopwords_and_split_identifiers() -> None:
    assert content_tokens("the lancedb loader") == ("the", "lancedb", "loader")
    assert len(content_tokens("the lancedb loader")) == 3
    assert content_tokens("lancedb_embedded") == ("lancedb", "embedded")
    assert content_tokens("lancedb-loader/v2") == ("lancedb", "loader", "v2")


def test_content_tokens_drop_one_character_runs_and_keep_digits() -> None:
    assert content_tokens("a b 12 x1") == ("12", "x1")


def test_content_tokens_cjk_bigrams_and_glue_split_goldens() -> None:
    assert content_tokens("我们的服务") == ("服务",)
    assert content_tokens("加载器") == ("加载", "载器")
    assert content_tokens("记录导入") == ("记录", "录导", "导入")
    assert content_tokens("的了") == ()


def test_content_tokens_cap_bounds_the_document_text() -> None:
    inside = "zz " * 10 + "lancedb"
    beyond = "zz " * (cues_module.LEXICAL_DOC_CHAR_CAP // 3) + "lancedb"

    assert "lancedb" in content_tokens(inside)
    assert len(beyond) > cues_module.LEXICAL_DOC_CHAR_CAP
    assert "lancedb" not in content_tokens(beyond)


def test_query_content_terms_drop_stopwords_dedup_and_cap() -> None:
    assert query_content_terms("the lancedb loader") == ("lancedb", "loader")
    assert query_content_terms("lancedb lancedb Loader") == ("lancedb", "loader")
    assert query_content_terms("的了") == ()
    assert query_content_terms("the and of") == ()
    assert query_content_terms("") == ()

    terms = query_content_terms(_LONG_QUERY)
    assert len(terms) == cues_module.LEXICAL_QUERY_TERM_CAP
    assert terms[0] == "t01"
    assert terms[-1] == "t32"
    assert "t33" not in terms


def test_pool_document_frequency_counts_distinct_documents() -> None:
    documents = [
        content_tokens("lancedb lancedb lancedb"),
        content_tokens("other"),
        content_tokens("lancedb loader"),
    ]

    assert pool_document_frequency(documents, ("lancedb", "loader")) == {"lancedb": 2, "loader": 1}
    assert pool_document_frequency([content_tokens("lancedb")], ("lancedb",)) == {"lancedb": 1}
    assert pool_document_frequency([], ("lancedb",)) == {"lancedb": 0}


def test_pool_bm25_matches_the_classical_formula() -> None:
    single = pool_bm25([("lancedb",)], ("lancedb",), {"lancedb": 1})
    shared = pool_bm25([("lancedb",), ("lancedb",)], ("lancedb",), {"lancedb": 2})

    assert single[0] == pytest.approx(math.log(4.0 / 3.0), abs=1e-9)
    assert shared[0] == pytest.approx(math.log(1.2), abs=1e-9)
    assert pool_bm25([("other",), ("other",)], ("lancedb",), {"lancedb": 0}) == (0.0, 0.0)


def test_pool_bm25_guards_empty_pools_and_empty_queries() -> None:
    assert pool_bm25([], ("lancedb",), {"lancedb": 0}) == ()
    assert pool_bm25([(), ()], ("lancedb",), {"lancedb": 0}) == (0.0, 0.0)
    assert pool_bm25([("lancedb",)], (), {}) == (0.0,)


def test_pool_lexical_content_pins_single_and_full_pool_numerics() -> None:
    single = pool_lexical_content(["lancedb"], "lancedb")
    shared = pool_lexical_content(["lancedb", "lancedb"], "lancedb")

    assert single[0] == pytest.approx(0.2234, abs=1e-4)
    assert shared == (pytest.approx(0.1542, abs=1e-4), pytest.approx(0.1542, abs=1e-4))


def test_pool_lexical_content_worked_example() -> None:
    values = pool_lexical_content(["lancedb loader", "other"], "lancedb loader")

    assert values[0] == pytest.approx(0.5495, abs=1e-4)
    assert values[1] == 0.0


def test_pool_lexical_content_stays_below_one_on_repetition() -> None:
    values = pool_lexical_content(["lancedb lancedb lancedb"], "lancedb")
    repeated_doc = pool_lexical_content(["lancedb " * 50], "lancedb")

    assert 0.0 < values[0] < 1.0
    assert 0.0 < repeated_doc[0] < 1.0


def test_pool_lexical_content_repeated_query_terms_match_one_occurrence() -> None:
    once = pool_lexical_content(["lancedb loader", "other"], "lancedb loader")
    twice = pool_lexical_content(["lancedb loader", "other"], "lancedb lancedb loader")

    assert once == twice


def test_pool_lexical_content_normalizes_case_diacritics_and_width() -> None:
    baseline = pool_lexical_content(["lancedb loader", "other"], "lancedb loader")

    assert pool_lexical_content(["LanceDB loader", "other"], "lancedb loader") == baseline
    assert pool_lexical_content(["Ｌｏａｄｅｒ lancedb", "other"], "lancedb loader") == baseline
    assert pool_lexical_content(["läncedb loader", "other"], "lancedb loader") == baseline
    assert query_content_terms("STRASSE") == query_content_terms("Straße") == ("strasse",)
    assert query_content_terms("café") == query_content_terms("cafe") == ("cafe",)


def test_pool_lexical_content_cjk_bigram_match_and_glue_only_query() -> None:
    assert pool_lexical_content(["记录导入"], "记录")[0] > 0.0
    assert pool_lexical_content(["加载器"], "加载")[0] > 0.0
    assert pool_lexical_content(["记录导入"], "的了") == (0.0,)


def test_pool_lexical_content_empty_and_stopword_queries_score_zero() -> None:
    assert pool_lexical_content(["lancedb loader"], "") == (0.0,)
    assert pool_lexical_content(["lancedb loader"], "the and of") == (0.0,)
    assert pool_lexical_content(["lancedb loader"], "!!!") == (0.0,)


def test_pool_lexical_content_guards_empty_pools_and_empty_texts() -> None:
    assert pool_lexical_content([], "lancedb") == ()
    assert pool_lexical_content(["", "   ", "!!!"], "lancedb") == (0.0, 0.0, 0.0)
    assert all(math.isfinite(value) for value in pool_lexical_content(["lancedb", ""], "lancedb"))
    assert all(math.isfinite(value) for value in pool_lexical_content(["", "lancedb"], "lancedb"))


def test_pool_lexical_content_bounds_query_terms_and_document_chars() -> None:
    beyond = "zz " * (cues_module.LEXICAL_DOC_CHAR_CAP // 3) + "lancedb"

    assert pool_lexical_content(["t01"], _LONG_QUERY)[0] > 0.0
    assert pool_lexical_content(["t33"], _LONG_QUERY) == (0.0,)
    assert pool_lexical_content([beyond, "other"], "lancedb")[0] == 0.0
    assert pool_lexical_content(["other", beyond], "lancedb")[1] == 0.0
    assert pool_lexical_content(["lancedb", beyond], "lancedb")[0] > 0.0


def test_content_lexical_rule_summary_binds_the_rule_identity() -> None:
    summary = content_lexical_rule_summary()

    assert summary == content_lexical_rule_summary()
    assert set(summary) == {
        "rule_id",
        "tokenizer",
        "stopwords",
        "stopwords_sha256",
        "query_term_cap",
        "doc_char_cap",
        "bm25_k1",
        "bm25_b",
        "bm25_norm",
        "df_source",
        "term_order",
    }
    assert summary["rule_id"] == "mnemoseed-lexical-content/1"
    assert isinstance(summary["tokenizer"], str)
    assert summary["stopwords"] == sorted(cues_module._CAP_STOPWORDS)
    assert summary["stopwords_sha256"] == _STOPWORDS_SHA256
    assert summary["query_term_cap"] == 32
    assert summary["doc_char_cap"] == 16000
    assert summary["bm25_k1"] == "1.2"
    assert summary["bm25_b"] == "0.75"
    assert summary["bm25_norm"] == "1.0"
    assert summary["df_source"] == "candidate_pool_chunk_documents"
    assert summary["term_order"] == [
        "semantic",
        "cue_overlap",
        "decay_weight",
        "graph_centrality",
        "cooccurrence",
        "total",
        "short_term_activation",
        "lexical_content",
    ]
    stopwords = summary["stopwords"]
    assert isinstance(stopwords, list)
    assert (
        summary["stopwords_sha256"] == hashlib.sha256(canonical_json(stopwords).encode("utf-8")).hexdigest()
    )
    assert hashlib.sha256(canonical_json(summary).encode("utf-8")).hexdigest() == _RULE_SUMMARY_SHA256


def test_lexical_content_never_touches_the_cue_extractor() -> None:
    extractor = CueExtractor()
    text = "修复了版本链的分片问题 with the LanceDb loader"

    before = extractor.extract(text)
    content_tokens(text)
    query_content_terms(text)
    pool_lexical_content([text], text)
    after = extractor.extract(text)

    assert after == before
    assert len(cues_module._CAP_STOPWORDS) == 93
