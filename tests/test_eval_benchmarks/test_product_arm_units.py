from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bench_support import FakeProductEmbedder, make_entry, product_embed_override, r2_entries

from mnemoseed_local.eval.benchmarks import longmemeval, product_arm
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError, DatasetError, UnsupportedBenchmarkError


def _epoch(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()


def test_parse_benchmark_timestamp_accepts_longmemeval_and_iso_forms() -> None:
    assert longmemeval.parse_benchmark_timestamp("2023/05/10 (Wed) 10:00") == _epoch(2023, 5, 10, 10, 0)
    assert longmemeval.parse_benchmark_timestamp("2023/05/20 (Sat) 02:21") == _epoch(2023, 5, 20, 2, 21)
    assert longmemeval.parse_benchmark_timestamp("2023-05-20T02:21:00Z") == _epoch(2023, 5, 20, 2, 21)
    assert longmemeval.parse_benchmark_timestamp(None) is None
    assert longmemeval.parse_benchmark_timestamp("") is None
    assert longmemeval.parse_benchmark_timestamp("not a date") is None
    assert longmemeval.parse_benchmark_timestamp("2023/13/40 (X) 10:00") is None


def test_parse_entries_keeps_per_session_date_and_validates_date_list() -> None:
    entry = make_entry(
        "q1",
        "where",
        [("s1", [("user", "a")]), ("s2", [("user", "b")])],
        ["s1"],
        dates=["2023/05/10 (Wed) 10:00", None],
    )
    parsed = longmemeval.parse_entries([entry])[0]
    assert [session.date for session in parsed.sessions] == ["2023/05/10 (Wed) 10:00", None]

    bad = dict(entry)
    bad["haystack_dates"] = ["2023/05/10 (Wed) 10:00", 17]
    with pytest.raises(DatasetError):
        longmemeval.parse_entries([bad])

    bad_count = dict(entry)
    bad_count["haystack_dates"] = ["2023/05/10 (Wed) 10:00"]
    with pytest.raises(DatasetError):
        longmemeval.parse_entries([bad_count])


def test_profile_id_is_deterministic_nonblank_and_unique_per_qid() -> None:
    first = product_arm.profile_id_for_qid("cc06de0d")
    again = product_arm.profile_id_for_qid("cc06de0d")
    other = product_arm.profile_id_for_qid("f9e8c073")
    assert first == again
    assert first != other
    assert first.strip() == first and first
    odd = product_arm.profile_id_for_qid("has spaces/and:odd")
    assert odd.strip() == odd and odd
    assert " " not in odd and "/" not in odd


def test_ingest_payloads_use_session_date_epoch_roles_and_namespaced_sessions() -> None:
    entry = longmemeval.parse_entries([r2_entries()[0]])[0]
    profile = product_arm.profile_id_for_qid(entry.qid)
    payloads = product_arm.ingest_payloads(entry, profile)

    assert payloads.ingested_sessions == ("s1", "s2", "s3")
    assert payloads.dropped_sessions == 0
    assert payloads.skipped_turns == 0
    assert payloads.ts_basis == "session_date"
    assert len(payloads.events) == 4
    assert len(payloads.session_ends) == 3

    ns_s1 = product_arm.ingest_session_id(profile, "s1")
    assert ns_s1 == f"{profile}/s1"
    first, second, third, fourth = payloads.events
    assert first == {
        "host": "generic",
        "event": "user_prompt",
        "session_id": ns_s1,
        "profile_id": profile,
        "ts": _epoch(2023, 5, 10, 10, 0),
        "content": {"text": "alpha answer"},
    }
    assert second == {
        "host": "generic",
        "event": "assistant_message",
        "session_id": ns_s1,
        "profile_id": profile,
        "ts": _epoch(2023, 5, 10, 10, 0),
        "content": {"text": "alpha noted"},
    }
    assert third["event"] == "user_prompt"
    assert third["content"] == {"text": "beta noise"}
    assert third["ts"] == _epoch(2023, 5, 11, 11, 0)
    assert fourth["event"] == "assistant_message"
    assert fourth["content"] == {"text": "assistant only noise"}
    assert fourth["ts"] == _epoch(2023, 5, 12, 12, 0)

    assert payloads.session_ends == (
        {
            "session_id": ns_s1,
            "profile_id": profile,
            "ts": _epoch(2023, 5, 10, 10, 0),
        },
        {
            "session_id": product_arm.ingest_session_id(profile, "s2"),
            "profile_id": profile,
            "ts": _epoch(2023, 5, 11, 11, 0),
        },
        {
            "session_id": product_arm.ingest_session_id(profile, "s3"),
            "profile_id": profile,
            "ts": _epoch(2023, 5, 12, 12, 0),
        },
    )


def test_ingest_payloads_skip_non_conversation_turns_and_declare_missing_date_fallback() -> None:
    entry = make_entry(
        "q1",
        "where",
        [
            ("s1", [("system", "ignored"), ("user", "kept")]),
            ("s2", [("system", "only")]),
        ],
        [],
        dates=[None, None],
    )
    parsed = longmemeval.parse_entries([entry])[0]
    payloads = product_arm.ingest_payloads(parsed, product_arm.profile_id_for_qid("q1"))
    assert payloads.ingested_sessions == ("s1",)
    assert payloads.dropped_sessions == 1
    assert payloads.skipped_turns == 2
    assert payloads.ts_basis == "fixed_run_clock"
    assert len(payloads.events) == 1
    assert payloads.events[0]["ts"] == product_arm.FIXED_NOW_EPOCH
    assert len(payloads.session_ends) == 1
    assert payloads.session_ends[0]["ts"] == product_arm.FIXED_NOW_EPOCH


def test_ingest_payloads_mixed_dates_report_mixed_basis() -> None:
    entry = longmemeval.parse_entries(
        [
            make_entry(
                "q1",
                "where",
                [("s1", [("user", "a")]), ("s2", [("user", "b")])],
                ["s1"],
                dates=["2023/05/10 (Wed) 10:00", None],
            )
        ]
    )[0]
    payloads = product_arm.ingest_payloads(entry, product_arm.profile_id_for_qid("q1"))
    assert payloads.ts_basis == "session_date_or_fixed_run_clock"
    assert payloads.events[0]["ts"] == _epoch(2023, 5, 10, 10, 0)
    assert payloads.events[1]["ts"] == product_arm.FIXED_NOW_EPOCH


def test_recall_payload_matches_arm_contract_without_envelope_filters() -> None:
    default = product_arm.recall_payload(product_arm.ARM_R2_DEFAULT, profile_id="p", query="where")
    assert default == {"profile_id": "p", "query": "where", "session_id": None}
    assert set(default) == {"profile_id", "query", "session_id"}

    matched = product_arm.recall_payload(
        product_arm.ARM_R2_MATCHED_K, profile_id="p", query="where", matched_k=10
    )
    assert matched == {
        "profile_id": "p",
        "query": "where",
        "session_id": None,
        "top_k": 10,
        "budget": product_arm.MATCHED_K_BUDGET,
    }
    assert (
        product_arm.recall_payload(product_arm.ARM_R2_MATCHED_K, profile_id="p", query="where", matched_k=50)[
            "top_k"
        ]
        == 50
    )

    with pytest.raises(BenchmarkError):
        product_arm.recall_payload(product_arm.ARM_R2_MATCHED_K, profile_id="p", query="where", matched_k=8)
    with pytest.raises(UnsupportedBenchmarkError):
        product_arm.recall_payload("r1", profile_id="p", query="where")


def test_entry_recall_clock_prefers_question_date_and_declares_fixed_fallback() -> None:
    with_date = longmemeval.parse_entries([r2_entries()[0]])[0]
    epoch, basis = product_arm.entry_recall_clock(with_date)
    assert epoch == _epoch(2023, 5, 20, 2, 21)
    assert basis == "question_date"

    raw = r2_entries()[0]
    raw.pop("question_date")
    without_date = longmemeval.parse_entries([raw])[0]
    epoch_fallback, basis_fallback = product_arm.entry_recall_clock(without_date)
    assert epoch_fallback == product_arm.FIXED_NOW_EPOCH
    assert basis_fallback == "fixed_run_clock"

    assert product_arm.now_basis_for([with_date]) == "question_date"
    assert product_arm.now_basis_for([without_date]) == "fixed_run_clock"
    assert product_arm.now_basis_for([with_date, without_date]) == "question_date_or_fixed_run_clock"
    assert product_arm.now_basis_for([]) == "fixed_run_clock"
    assert product_arm._combine_basis([]) == "fixed_run_clock"
    assert product_arm._combine_basis(["session_date"]) == "session_date"
    assert product_arm._combine_basis(["fixed_run_clock"]) == "fixed_run_clock"
    assert product_arm._combine_basis(["session_date", "fixed_run_clock"]) == (
        "session_date_or_fixed_run_clock"
    )


def _mapping_entry() -> longmemeval.LongMemEvalEntry:
    raw = make_entry(
        "q1",
        "where",
        [
            ("s1", [("user", "alpha"), ("assistant", "noted")]),
            ("s2", [("user", "beta")]),
        ],
        ["s1"],
    )
    return longmemeval.parse_entries([raw])[0]


def test_map_served_sessions_uses_provenance_only_for_chunks_and_treats_graph_as_noise() -> None:
    entry = _mapping_entry()
    profile = product_arm.profile_id_for_qid("q1")
    entries = (
        product_arm.ProductEntry(kind="chunk", id="c1", text="user: alpha\nassistant: noted"),
        product_arm.ProductEntry(kind="graph", id="node-1", text="graph node"),
        product_arm.ProductEntry(kind="chunk", id="c2", text="user: alpha\nassistant: noted"),
        product_arm.ProductEntry(kind="chunk", id="c3", text="user: beta"),
    )
    provenance = {
        "c1": f"{profile}/s1",
        "c2": f"{profile}/s1",
        "c3": f"{profile}/s2",
    }
    mapped = product_arm.map_served_sessions(
        entry,
        entries,
        profile_id=profile,
        provenance_lookup=provenance.get,
    )
    assert mapped.served_ids == (
        "s1",
        "noise::graph::2",
        "noise::duplicate::3",
        "s2",
    )
    assert mapped.noise_entries == 2
    assert mapped.fallback_matches == 0


def test_map_served_sessions_falls_back_to_normalized_text_hash() -> None:
    entry = _mapping_entry()
    profile = product_arm.profile_id_for_qid("q1")
    entries = (
        product_arm.ProductEntry(kind="chunk", id="c1", text="alpha"),
        product_arm.ProductEntry(kind="chunk", id="c2", text="beta"),
    )
    mapped = product_arm.map_served_sessions(
        entry, entries, profile_id=profile, provenance_lookup=lambda _chunk_id: None
    )
    assert mapped.served_ids == ("s1", "s2")
    assert mapped.fallback_matches == 2

    product_text = product_arm.map_served_sessions(
        entry,
        (product_arm.ProductEntry(kind="chunk", id="c1", text="user: alpha\nassistant: noted"),),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: None,
    )
    assert product_text.served_ids == ("s1",)
    assert product_text.fallback_matches == 1


def test_map_served_sessions_refuses_ambiguous_text_and_foreign_provenance() -> None:
    raw = make_entry(
        "q1",
        "where",
        [("s1", [("user", "same")]), ("s2", [("user", "same")])],
        ["s1"],
    )
    entry = longmemeval.parse_entries([raw])[0]
    profile = product_arm.profile_id_for_qid("q1")
    ambiguous = product_arm.map_served_sessions(
        entry,
        (product_arm.ProductEntry(kind="chunk", id="c1", text="same"),),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: None,
    )
    assert ambiguous.served_ids == ("noise::unmapped::1",)
    assert ambiguous.fallback_matches == 0

    foreign = product_arm.map_served_sessions(
        entry,
        (product_arm.ProductEntry(kind="chunk", id="c1", text="unrelated words"),),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: "other-profile/s1",
    )
    assert foreign.served_ids == ("noise::unmapped::1",)


def test_map_served_sessions_requires_namespaced_provenance_without_hash_fallback() -> None:
    raw = make_entry(
        "q1",
        "where",
        [("s1", [("user", "alpha")]), ("s2", [("user", "beta")])],
        ["s1"],
    )
    entry = longmemeval.parse_entries([raw])[0]
    profile = product_arm.profile_id_for_qid("q1")
    chunk = product_arm.ProductEntry(kind="chunk", id="c1", text="user: alpha")

    foreign = product_arm.map_served_sessions(
        entry,
        (chunk,),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: "other-profile/s1",
    )
    assert foreign.served_ids == ("noise::unmapped::1",)
    assert foreign.fallback_matches == 0

    bare = product_arm.map_served_sessions(
        entry,
        (chunk,),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: "s1",
    )
    assert bare.served_ids == ("noise::unmapped::1",)
    assert bare.fallback_matches == 0

    unknown = product_arm.map_served_sessions(
        entry,
        (chunk,),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: f"{profile}/s9",
    )
    assert unknown.served_ids == ("noise::unmapped::1",)
    assert unknown.fallback_matches == 0

    missing = product_arm.map_served_sessions(
        entry,
        (chunk,),
        profile_id=profile,
        provenance_lookup=lambda _chunk_id: None,
    )
    assert missing.served_ids == ("s1",)
    assert missing.fallback_matches == 1


def test_parse_recall_payload_reads_entries_tokens_and_floor_dropped() -> None:
    payload = product_arm.parse_recall_payload(
        {
            "memory": {
                "entries": [
                    {"kind": "chunk", "id": "c1", "text": "user: a", "tokens": 4},
                    {"kind": "graph", "id": "n1", "text": "graph", "tokens": 2},
                ],
                "tokens_used": 12,
                "budget_tokens": 800,
                "dropped_count": 1,
                "coverage": {"floor_dropped": 3},
            }
        }
    )
    assert payload.entries == (
        product_arm.ProductEntry(kind="chunk", id="c1", text="user: a"),
        product_arm.ProductEntry(kind="graph", id="n1", text="graph"),
    )
    assert payload.tokens_used == 12
    assert payload.budget_tokens == 800
    assert payload.dropped_count == 1
    assert payload.floor_dropped == 3


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"memory": None},
        {"memory": {"entries": "nope", "tokens_used": 1, "coverage": {}}},
        {"memory": {"entries": [{"kind": "chunk", "id": "c1"}], "tokens_used": 1, "coverage": {}}},
        {"memory": {"entries": [{"kind": "", "id": "c1", "text": "t"}], "tokens_used": 1, "coverage": {}}},
        {
            "memory": {
                "entries": [{"kind": "chunk", "id": "c1", "text": "t"}],
                "tokens_used": True,
                "coverage": {},
            }
        },
        {"memory": {"entries": [], "tokens_used": -1, "coverage": {}}},
        {"memory": {"entries": [], "tokens_used": 1, "coverage": {"floor_dropped": -1}}},
        {"memory": {"entries": [], "tokens_used": 1}},
    ],
)
def test_parse_recall_payload_rejects_malformed_bodies(body: Any) -> None:
    with pytest.raises(BenchmarkError):
        product_arm.parse_recall_payload(body)


def test_require_equal_digests_and_neutral_state_guard_fail_closed() -> None:
    product_arm.require_equal_digests("a" * 64, "a" * 64, label="restore")
    with pytest.raises(BenchmarkError, match="restore"):
        product_arm.require_equal_digests("a" * 64, "b" * 64, label="restore")

    product_arm.require_neutral_state_unchanged("a" * 64, "a" * 64)
    with pytest.raises(BenchmarkError, match="neutral"):
        product_arm.require_neutral_state_unchanged("a" * 64, "b" * 64)


def test_fake_product_embedder_is_deterministic_and_fails_loud() -> None:
    override = product_embed_override(fail_on="boom")
    assert override.vector_dimensions == 8
    assert override.identity.driver == "bench_fake_product_embedder"
    assert override.identity.embedder_model_version.startswith("bench_fake_product_embedder@")
    assert 'driver = "bench_fake_product_embedder"' in override.section
    embedder = FakeProductEmbedder()
    first = embedder.embed("some text").dense
    second = FakeProductEmbedder().embed("some text").dense
    assert list(first) == list(second)
    assert len(first) == 8
    with pytest.raises(RuntimeError, match="boom"):
        embedder.embed("boom text")


def test_fake_product_embedder_registration_is_released() -> None:
    from bench_support import PRODUCT_EMBEDDER_NAME, ensure_product_fake_registered, release_product_fake

    from mnemoseed_local.storage.registry import EMBED_DRIVERS

    ensure_product_fake_registered()
    assert EMBED_DRIVERS.contains(PRODUCT_EMBEDDER_NAME)
    release_product_fake()
    assert not EMBED_DRIVERS.contains(PRODUCT_EMBEDDER_NAME)


def test_fake_product_embedder_registers_into_embed_registry() -> None:
    from bench_support import PRODUCT_EMBEDDER_NAME, ensure_product_fake_registered

    from mnemoseed_local.storage.registry import EMBED_DRIVERS

    ensure_product_fake_registered()
    assert EMBED_DRIVERS.contains(PRODUCT_EMBEDDER_NAME)


def test_fake_product_embedder_is_released_after_each_test() -> None:
    from bench_support import PRODUCT_EMBEDDER_NAME

    from mnemoseed_local.storage.registry import EMBED_DRIVERS

    # Ordered after the registration test; the autouse conftest fixture releases the fake.
    assert not EMBED_DRIVERS.contains(PRODUCT_EMBEDDER_NAME)


def test_product_arm_default_embed_settings_target_bge_m3_config(tmp_path: Path) -> None:
    from bench_support import write_model_cache

    from mnemoseed_local.eval.benchmarks import isolation, models

    cache = write_model_cache(tmp_path / "model-cache")
    home = tmp_path / "work" / "home"
    home.mkdir(parents=True)
    model_dir = home / "models" / "bge-m3"
    seed = models.seed_model_files(cache, model_dir)

    identity, section, dimensions = product_arm._embed_settings(
        model_dir, tree_sha256=seed.model_tree_sha256, embed_override=None
    )
    assert identity.driver == "bge_m3_onnx"
    assert identity.embedder_model_version == seed.embedder_model_version
    assert identity.pooling == "cls"
    assert identity.truncation is True
    assert identity.max_length == 1024
    assert section == product_arm.EMBED_SECTION
    assert 'driver = "bge_m3_onnx"' in section
    assert 'model_dir = "models/bge-m3"' in section
    assert dimensions == product_arm.EMBED_VECTOR_DIMENSIONS == 1024

    port = isolation.allocate_bench_port()
    product_arm._write_config(home, port=port, embed_section=section, vector_dimensions=dimensions)
    isolation.pin_bench_config(home, live_home=tmp_path / "live", allow_relative=True)
    text = (home / "config.toml").read_text(encoding="utf-8")
    assert 'driver = "bge_m3_onnx"' in text
    assert 'model_dir = "models/bge-m3"' in text
    assert f"dimensions = {dimensions}" in text


def test_r2_fixture_vectors_avoid_near_duplicate_merge_within_profile() -> None:
    import math

    from bench_support import r2_vectors

    vectors = r2_vectors()
    texts = [
        "user: alpha answer\nassistant: alpha noted",
        "user: beta noise",
        "assistant: assistant only noise",
    ]
    for index, left in enumerate(texts):
        first = vectors[left]
        assert math.isclose(sum(value * value for value in first), 1.0, abs_tol=1e-6)
        for right in texts[index + 1 :]:
            second = vectors[right]
            cosine = sum(x * y for x, y in zip(first, second, strict=True))
            assert cosine < 0.85

    gamma_texts = [
        "user: gamma top noise",
        "user: gamma answer",
        "user: gamma mid noise",
        "user: gamma floor noise",
    ]
    for index, left in enumerate(gamma_texts):
        first = vectors[left]
        assert math.isclose(sum(value * value for value in first), 1.0, abs_tol=1e-6)
        for right in gamma_texts[index + 1 :]:
            second = vectors[right]
            cosine = sum(x * y for x, y in zip(first, second, strict=True))
            assert cosine < 0.85
