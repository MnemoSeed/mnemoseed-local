"""The latency drilldown times the explicit recall route, not the active default."""

from __future__ import annotations

from types import SimpleNamespace

from mnemoseed_local.eval import latency_drilldown as drill
from mnemoseed_local.storage.ports import RecallSurface


class _Cues:
    def __init__(self) -> None:
        self.extracted: list[str] = []

    def extract(self, text: str) -> object:
        self.extracted.append(text)
        return SimpleNamespace(cues=SimpleNamespace(entities=[]))


class _Retriever:
    def __init__(self, result: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._result = result

    def recall(self, query_text: str, cues: object, **kwargs: object) -> object:
        self.calls.append({"query": query_text, "cues": cues, **kwargs})
        return self._result


class _Assembler:
    def __init__(self, context: object) -> None:
        self.context = context
        self.calls: list[dict[str, object]] = []

    def assemble(self, recall_result: object, **kwargs: object) -> object:
        self.calls.append({"recall_result": recall_result, **kwargs})
        return self.context


class _Clock:
    def __call__(self) -> float:
        return 1234.5


def _stages(
    *,
    retriever: object | None = None,
    cues: object | None = None,
    assembler: object | None = None,
    record_hits: object | None = None,
) -> drill.RecallStages:
    stores = SimpleNamespace(graph=object(), embed=object(), meta=object(), vector=object())
    return drill.RecallStages(
        cues=cues if cues is not None else _Cues(),
        retriever=retriever if retriever is not None else _Retriever(object()),
        assembler=assembler,
        record_hits=record_hits if record_hits is not None else (lambda *args, **kwargs: None),
        record_served=lambda **kwargs: None,
        index_residue=lambda profile_id: {"rows": [], "window_truncated": False},
        next_serve_id=lambda profile_id, session_id: "serve-id",
        recall_view=object(),
        stores=stores,
        clock=_Clock(),
    )


def test_retrieve_calls_the_retriever_on_the_explicit_recall_surface() -> None:
    cues = _Cues()
    retriever = _Retriever("result")
    stages = _stages(retriever=retriever, cues=cues)

    result = drill._retrieve(stages, "query", "default")

    assert result == "result"
    assert cues.extracted == ["query"]
    call = retriever.calls[0]
    assert call["query"] == "query"
    assert call["profile_id"] == "default"
    assert call["surface"] is RecallSurface.EXPLICIT
    assert call["vector_store"] is stages.recall_view
    assert call["graph_store"] is stages.stores.graph
    assert call["embedder"] is stages.stores.embed
    assert call["activation_snapshot"] is None
    assert call["session_id"] is None
    assert call["now"] == 1234.5


def test_measure_round_records_hits_on_the_explicit_recall_surface(monkeypatch) -> None:
    recorded: list[dict[str, object]] = []
    context = SimpleNamespace(entries=[])
    stages = _stages(
        retriever=_Retriever("result"),
        assembler=_Assembler(context),
        record_hits=lambda hit_context, **kwargs: recorded.append(dict(kwargs)),
    )
    monkeypatch.setattr(drill, "_recall", lambda rig, query: {"memory": {}})

    sample = drill._measure_round(object(), stages, "query", profile_id="default")

    assert set(sample.stage_ms) == set(drill._STAGES)
    assert recorded == [{"surface": RecallSurface.EXPLICIT}]


def test_stage_notes_name_the_explicit_recall_surface() -> None:
    notes = drill._stage_notes([])

    assert "explicit" in notes["wire"].lower()
    assert "explicit" in notes["retriever_only"].lower()
    assert "explicit" in notes["record_hits_only"].lower()


_EXPLICIT_SURFACE_DISCLOSURE = (
    "the wire, the staged retriever leg and the staged reinforcement leg profile the explicit "
    "recall surface (``RecallSurface.EXPLICIT``); the assembler and ledger legs use the "
    "service's own collaborators. Only the wire sample carries the HTTP round trip and the "
    "response parse."
)

_STAGED_REINFORCEMENT_STAMPS_DISCLOSURE = (
    "the route hands its reinforcement dispatch the recall-time chunk stamps; the staged "
    "reinforcement leg calls the same dispatch without stamps, so the background worker "
    "re-reads each served chunk instead of taking the recall-time stamp."
)


def test_disclosures_pin_the_exact_live_reporting_order() -> None:
    assert drill._DISCLOSURES == (
        "/memory/recall and the staged replica both reinforce what they serve and append served "
        "rows on the copy, so decay weights, last_reinforced stamps and the consumption ledger "
        "drift while the drilldown runs.",
        _EXPLICIT_SURFACE_DISCLOSURE,
        _STAGED_REINFORCEMENT_STAMPS_DISCLOSURE,
        "residual is a subtraction (wire minus the five staged calls): it carries the payload "
        "build, the serve-id mint, transport and request parsing, and turns negative when the "
        "staged calls run dearer than the route that contains them.",
        "wire is sampled first in every round, so a round's staged calls never perturb that "
        "round's wire sample; the reinforcement they apply reaches the next round's route.",
        "retriever_only carries the cue extraction its argument expression performs, because the "
        "route extracts cues inside the same stage boundary it hands to the retriever.",
        "the four-probe trim reuses the baseline's seeded source selection, but the per-probe "
        "query windows are drawn from a shorter random stream than the ninety-probe baseline, so "
        "a probe's query can differ from the baseline run's query for the same source.",
        "the model cache is staged read-only from the installed runtime, and neither port 7788 "
        "nor the installed runtime is ever touched by the run.",
        "cold_start holds the first round of each stage in the run (the first probe's warmup "
        "round) and is excluded from every stage statistic.",
    )
