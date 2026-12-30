"""Replay must observe the real product recall output, never a self-built score."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.eval.realcorpus_recall.replay import (
    ProductRecallReplay,
    RecallObservation,
    parse_truncation_wire,
    validate_truncation_entries,
)
from mnemoseed_local.retrieve.assemble import AssembleConfig


class _FakeService:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def recall(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.payload


def _payload() -> dict[str, Any]:
    return {
        "memory": {
            "entries": [
                {
                    "id": "chunk-a",
                    "kind": "chunk",
                    "text": "first",
                    "score": 0.9123,
                    "tokens": 111,
                    "truncated": False,
                    "original_tokens": 111,
                    "delivered_tokens": 111,
                },
                {
                    "id": "chunk-b",
                    "kind": "chunk",
                    "text": "second",
                    "score": 0.4411,
                    "tokens": 222,
                    "truncated": False,
                    "original_tokens": 222,
                    "delivered_tokens": 222,
                },
            ],
            "dropped_count": 7,
            "tokens_used": 333,
            "budget_tokens": 800,
            "coverage": {"vector_hits": 9, "graph_hits": 0, "pool_size": 12},
        }
    }


def test_replay_passes_recall_request_shape() -> None:
    defaults = AssembleConfig()
    service = _FakeService(_payload())
    replay = ProductRecallReplay(service)
    replay.replay("自然措辞", qid="Q-001", profile_id="default")
    assert len(service.calls) == 1
    call = service.calls[0]
    assert call == {
        "profile_id": "default",
        "query": "自然措辞",
        "top_k": defaults.top_k,
        "budget": defaults.budget_tokens,
        "session_id": None,
    }


def test_replay_derives_defaults_from_product_assembler_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.replay as replay_module

    class _Defaults:
        top_k = 3
        budget_tokens = 444

    monkeypatch.setattr(replay_module, "AssembleConfig", _Defaults)
    service = _FakeService(_payload())
    ProductRecallReplay(service).replay("q", qid="Q-006", profile_id="p")
    call = service.calls[0]
    assert call["top_k"] == 3
    assert call["budget"] == 444


def test_replay_explicit_request_bounds_override_product_defaults() -> None:
    service = _FakeService(_payload())
    ProductRecallReplay(service, top_k=2, budget=99).replay("q", qid="Q-007", profile_id="p")
    call = service.calls[0]
    assert call["top_k"] == 2
    assert call["budget"] == 99


def test_replay_observes_only_product_output() -> None:
    replay = ProductRecallReplay(_FakeService(_payload()))
    observation = replay.replay("query", qid="Q-002", profile_id="default")
    assert isinstance(observation, RecallObservation)
    assert observation.served_ids == ("chunk-a", "chunk-b")
    assert [entry.rank for entry in observation.entries] == [1, 2]
    assert [entry.score for entry in observation.entries] == [0.9123, 0.4411]
    assert [entry.tokens for entry in observation.entries] == [111, 222]
    assert [entry.truncated for entry in observation.entries] == [False, False]
    assert [entry.original_tokens for entry in observation.entries] == [111, 222]
    assert [entry.delivered_tokens for entry in observation.entries] == [111, 222]
    assert observation.dropped_count == 7
    assert observation.tokens_used == 333
    assert observation.coverage == {"vector_hits": 9, "graph_hits": 0, "pool_size": 12}


def test_replay_observes_truncated_entry_fields() -> None:
    payload = _payload()
    payload["memory"]["entries"][0].update(
        {
            "text": "first…",
            "tokens": 50,
            "truncated": True,
            "original_tokens": 111,
            "delivered_tokens": 50,
        }
    )
    observation = ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-008", profile_id="p")
    entry = observation.entries[0]
    assert entry.truncated is True
    assert entry.original_tokens == 111
    assert entry.delivered_tokens == 50
    assert entry.tokens == 50


@pytest.mark.parametrize("field", ("truncated", "original_tokens", "delivered_tokens"))
def test_replay_rejects_missing_truncation_field(field: str) -> None:
    payload = _payload()
    del payload["memory"]["entries"][0][field]
    with pytest.raises(ValueError, match=field):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-010", profile_id="p")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("truncated", 0),
        ("truncated", 1),
        ("truncated", "false"),
        ("truncated", None),
        ("original_tokens", True),
        ("original_tokens", False),
        ("original_tokens", -1),
        ("original_tokens", 1.5),
        ("original_tokens", "111"),
        ("original_tokens", None),
        ("delivered_tokens", True),
        ("delivered_tokens", False),
        ("delivered_tokens", -1),
        ("delivered_tokens", 1.5),
        ("delivered_tokens", "111"),
        ("delivered_tokens", None),
    ],
)
def test_replay_rejects_malformed_truncation_field(field: str, value: Any) -> None:
    payload = _payload()
    payload["memory"]["entries"][0][field] = value
    with pytest.raises(ValueError, match=field):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-011", profile_id="p")


@pytest.mark.parametrize(
    ("truncated", "original_tokens", "delivered_tokens", "match"),
    [
        (False, 111, 110, "original_tokens"),
        (False, 111, 112, "delivered_tokens"),
        (True, 111, 111, "truncated"),
        (True, 111, 112, "delivered_tokens"),
    ],
)
def test_replay_rejects_inconsistent_truncation_fields(
    truncated: bool,
    original_tokens: int,
    delivered_tokens: int,
    match: str,
) -> None:
    payload = _payload()
    entry = payload["memory"]["entries"][0]
    entry.update(
        {
            "truncated": truncated,
            "original_tokens": original_tokens,
            "delivered_tokens": delivered_tokens,
            "tokens": delivered_tokens,
        }
    )
    with pytest.raises(ValueError, match=match):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-012", profile_id="p")


@pytest.mark.parametrize("tokens", (110, True, -1, 1.5, "111"))
def test_replay_rejects_entry_tokens_disagreeing_with_delivered_tokens(tokens: Any) -> None:
    payload = _payload()
    payload["memory"]["entries"][0]["tokens"] = tokens
    with pytest.raises(ValueError, match="tokens"):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-013", profile_id="p")


def test_entry_observation_requires_truncation_fields() -> None:
    from mnemoseed_local.eval.realcorpus_recall.replay import EntryObservation

    with pytest.raises(TypeError):
        EntryObservation(  # type: ignore[call-arg]
            id="chunk-a", kind="chunk", rank=1, score=0.5, tokens=10, text="x"
        )


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        (
            {"truncated": False, "original_tokens": -5, "delivered_tokens": -5, "tokens": -5},
            "original_tokens",
        ),
        (
            {"truncated": True, "original_tokens": -1, "delivered_tokens": -2, "tokens": -2},
            "original_tokens",
        ),
        (
            {"truncated": False, "original_tokens": 5, "delivered_tokens": -2, "tokens": -2},
            "delivered_tokens",
        ),
        (
            {"truncated": False, "original_tokens": 5, "delivered_tokens": 5, "tokens": -5},
            "tokens",
        ),
    ],
)
def test_parse_truncation_wire_rejects_negative_token_counts(entry: dict[str, Any], field: str) -> None:
    with pytest.raises(ValueError, match=rf"{field}.*non-negative"):
        parse_truncation_wire(entry)


def _valid_wire_entry() -> dict[str, Any]:
    return {"truncated": False, "original_tokens": 10, "delivered_tokens": 10, "tokens": 10}


def test_validate_truncation_entries_prefixes_the_failing_entry_index() -> None:
    malformed = {"truncated": 0, "original_tokens": 10, "delivered_tokens": 10, "tokens": 10}
    with pytest.raises(ValueError, match=r"^entry 3: "):
        validate_truncation_entries([_valid_wire_entry(), _valid_wire_entry(), malformed])


def test_validate_truncation_entries_refuses_a_non_object_entry() -> None:
    with pytest.raises(ValueError, match=r"^entry 2 is not an object$"):
        validate_truncation_entries([_valid_wire_entry(), "not an object"])


def test_parse_truncation_wire_requires_tokens() -> None:
    entry = {"truncated": False, "original_tokens": 10, "delivered_tokens": 10}
    with pytest.raises(ValueError, match=r"tokens.*non-negative"):
        parse_truncation_wire(entry)


def test_replay_rejects_missing_tokens_with_structured_value_error() -> None:
    payload = _payload()
    del payload["memory"]["entries"][0]["tokens"]
    with pytest.raises(ValueError, match=r"tokens.*non-negative"):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-014", profile_id="p")


def test_replay_rejects_negative_token_counts() -> None:
    payload = _payload()
    payload["memory"]["entries"][0].update(
        {
            "truncated": False,
            "original_tokens": -5,
            "delivered_tokens": -5,
            "tokens": -5,
        }
    )
    with pytest.raises(ValueError, match=r"original_tokens.*non-negative"):
        ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-015", profile_id="p")


def test_binding_killer_product_scores_are_verbatim() -> None:
    payload = _payload()
    payload["memory"]["entries"][0]["score"] = 0.7770001
    observation = ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-003", profile_id="p")
    assert observation.entries[0].score == 0.7770001
    assert observation.entries[0].id == "chunk-a"


def test_honest_empty_observation_has_no_served_entries() -> None:
    payload = {"memory": {"entries": [], "dropped_count": 0, "tokens_used": 0, "coverage": {}}}
    observation = ProductRecallReplay(_FakeService(payload)).replay("q", qid="Q-004", profile_id="p")
    assert observation.served_ids == ()
    assert observation.tokens_used == 0


def test_no_synthetic_rig_imports() -> None:
    package = Path(__file__).resolve().parents[2] / "src/mnemoseed_local/eval/realcorpus_recall"
    forbidden = ("synthetic_embedder", "stub_dream", "recall_matrix", "TARGET_BARS")
    sources = list(package.glob("*.py"))
    assert sources, f"no eval source files pinned at {package}"
    for path in sources:
        source = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, (path.name, token)


def test_replay_rejects_missing_product_payload() -> None:
    with pytest.raises(ValueError, match="memory"):
        ProductRecallReplay(_FakeService({})).replay("q", qid="Q-005", profile_id="p")


def test_http_recall_route_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from mnemoseed_local.eval.realcorpus_recall.replay import HttpRecallService

    captured: dict[str, str] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"memory": {"entries": [], "dropped_count": 0, "tokens_used": 0}}

    def _post(url: str, **kwargs: Any) -> _Response:
        captured["url"] = url
        return _Response()

    monkeypatch.setattr(httpx, "post", _post)
    HttpRecallService("http://127.0.0.1:45001").recall(query="q")
    assert captured["url"] == "http://127.0.0.1:45001/memory/recall"
