"""LoCoMo parsing, evidence grammar, and the Mode R R1 retrieval arm."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks import longmemeval, metrics
from mnemoseed_local.eval.benchmarks.clock import FIXED_NOW_EPOCH
from mnemoseed_local.eval.benchmarks.errors import DatasetError
from mnemoseed_local.eval.benchmarks.longmemeval import DenseEmbedder
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, load_strict_json

REFERENCE_PROTOCOL = "mempalace-raw-locomo@81c20ee"
REFERENCE_EMBEDDER = "chroma-default/all-MiniLM-L6-v2"
HEADLINE_TOP_K = 10
HEADLINE_GRANULARITY = "session"
REFERENCE_HEADLINE_VALUE = 0.6029
REFERENCE_HEADLINE_N = 1986
REFERENCE_HEADLINE_EMPTY_EVIDENCE = 4
GRANULARITIES = ("session", "dialog")
CATEGORY_IDS = frozenset({1, 2, 3, 4, 5})
SPLIT_NAMES = ("dev", "held-out", "full")
_LOCOMO_DATE = re.compile(
    r"^\s*(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*(?P<ampm>am|pm)\s+on\s+"
    r"(?P<day>\d{1,2})\s+(?P<month>[A-Za-z]+)\s*,?\s*(?P<year>\d{4})\s*$",
    re.I,
)
_SESSION_EVIDENCE = re.compile(r"^D(\d+):")


@dataclass(frozen=True)
class LocomoDialog:
    speaker: str
    dia_id: str
    text: str


@dataclass(frozen=True)
class LocomoSession:
    session_id: str
    session_num: int
    date: str | None
    date_epoch: float | None
    dialogs: tuple[LocomoDialog, ...]


@dataclass(frozen=True)
class LocomoQuestion:
    qid: str
    sample_id: str
    index: int
    question: str
    category: int
    evidence: tuple[str, ...]
    question_date: str | None = None
    answer: str = ""


@dataclass(frozen=True)
class LocomoSample:
    sample_id: str
    speaker_a: str
    speaker_b: str
    sessions: tuple[LocomoSession, ...]
    questions: tuple[LocomoQuestion, ...]

    @property
    def session_ids(self) -> tuple[str, ...]:
        return tuple(session.session_id for session in self.sessions)


@dataclass(frozen=True)
class R1Retrieval:
    qid: str
    served_ids: tuple[str, ...]
    scores: tuple[float, ...]
    corpus_size: int
    hit_rank: int | None


@dataclass(frozen=True)
class LocomoIngestPayloads:
    events: tuple[dict[str, Any], ...]
    session_ends: tuple[dict[str, Any], ...]
    ingested_sessions: tuple[str, ...]
    dropped_sessions: int
    skipped_turns: int
    ts_basis: str


def parse_locomo_timestamp(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    match = _LOCOMO_DATE.match(text)
    if match is not None:
        normalized = (
            f"{match.group('hour')}:{match.group('minute')} {match.group('ampm').upper()} "
            f"{match.group('day')} {match.group('month')} {match.group('year')}"
        )
        try:
            moment = datetime.strptime(normalized, "%I:%M %p %d %B %Y").replace(tzinfo=UTC)
        except ValueError:
            return None
        return moment.timestamp()
    return longmemeval.parse_benchmark_timestamp(text)


def _require_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise DatasetError(f"LoCoMo {label} must be a non-empty string")
    return value


def _parse_category(value: object, label: str) -> int:
    if isinstance(value, bool):
        raise DatasetError(f"LoCoMo {label} category must be a category id")
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if not isinstance(value, int) or value not in CATEGORY_IDS:
        raise DatasetError(f"LoCoMo {label} category must be one of {sorted(CATEGORY_IDS)}")
    return value


def _parse_evidence(raw: object, label: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise DatasetError(f"LoCoMo {label} evidence must be a list")
    return tuple(_require_str(item, f"{label} evidence id") for item in raw)


def _parse_dialogs(raw_session: object, label: str) -> tuple[LocomoDialog, ...]:
    if not isinstance(raw_session, list) or not raw_session:
        raise DatasetError(f"LoCoMo {label} must be a non-empty dialog list")
    dialogs: list[LocomoDialog] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_session):
        if not isinstance(raw, dict):
            raise DatasetError(f"LoCoMo {label}[{index}] must be an object")
        speaker = _require_str(raw.get("speaker"), f"{label}[{index}].speaker")
        dia_id = _require_str(raw.get("dia_id"), f"{label}[{index}].dia_id")
        text = raw.get("text")
        if not isinstance(text, str):
            raise DatasetError(f"LoCoMo {label}[{index}].text must be a string")
        if dia_id in seen:
            raise DatasetError(f"LoCoMo {label} contains duplicate dialog id {dia_id}")
        seen.add(dia_id)
        dialogs.append(LocomoDialog(speaker=speaker, dia_id=dia_id, text=text))
    return tuple(dialogs)


def _parse_sessions(conversation: object, label: str) -> tuple[LocomoSession, ...]:
    if not isinstance(conversation, dict):
        raise DatasetError(f"LoCoMo {label} conversation must be an object")
    sessions: list[LocomoSession] = []
    session_num = 1
    while True:
        key = f"session_{session_num}"
        if key not in conversation:
            break
        date_raw = conversation.get(f"session_{session_num}_date_time")
        if date_raw is not None and not isinstance(date_raw, str):
            raise DatasetError(f"LoCoMo {label} {key}_date_time must be a string")
        sessions.append(
            LocomoSession(
                session_id=key,
                session_num=session_num,
                date=date_raw,
                date_epoch=parse_locomo_timestamp(date_raw),
                dialogs=_parse_dialogs(conversation[key], f"{label}.{key}"),
            )
        )
        session_num += 1
    if not sessions:
        raise DatasetError(f"LoCoMo {label} has no sessions")
    return tuple(sessions)


def _parse_questions(sample_id: str, raw_qa: object, label: str) -> tuple[LocomoQuestion, ...]:
    if not isinstance(raw_qa, list):
        raise DatasetError(f"LoCoMo {label}.qa must be a list")
    questions: list[LocomoQuestion] = []
    for index, raw in enumerate(raw_qa):
        item_label = f"{label}.qa[{index}]"
        if not isinstance(raw, dict):
            raise DatasetError(f"LoCoMo {item_label} must be an object")
        question = _require_str(raw.get("question"), f"{item_label}.question")
        category = _parse_category(raw.get("category"), item_label)
        evidence = _parse_evidence(raw.get("evidence"), item_label)
        question_date = raw.get("question_date")
        if question_date is not None and not isinstance(question_date, str):
            raise DatasetError(f"LoCoMo {item_label}.question_date must be a string")
        questions.append(
            LocomoQuestion(
                qid=f"{sample_id}:q{index}",
                sample_id=sample_id,
                index=index,
                question=question,
                category=category,
                evidence=evidence,
                question_date=question_date,
                answer=longmemeval.parse_answer(raw.get("answer"), f"{item_label}"),
            )
        )
    return tuple(questions)


def _parse_sample(raw: object, index: int) -> LocomoSample:
    label = f"sample[{index}]"
    if not isinstance(raw, dict):
        raise DatasetError(f"LoCoMo {label} must be an object")
    sample_id = _require_str(raw.get("sample_id"), f"{label}.sample_id")
    conversation = raw.get("conversation")
    if not isinstance(conversation, dict):
        raise DatasetError(f"LoCoMo {label}.conversation must be an object")
    speaker_a = _require_str(conversation.get("speaker_a"), f"{label}.conversation.speaker_a")
    speaker_b_raw = conversation.get("speaker_b", "")
    if not isinstance(speaker_b_raw, str):
        raise DatasetError(f"LoCoMo {label}.conversation.speaker_b must be a string")
    return LocomoSample(
        sample_id=sample_id,
        speaker_a=speaker_a,
        speaker_b=speaker_b_raw,
        sessions=_parse_sessions(conversation, label),
        questions=_parse_questions(sample_id, raw.get("qa"), label),
    )


def parse_samples(document: object) -> tuple[LocomoSample, ...]:
    if not isinstance(document, list):
        raise DatasetError("LoCoMo dataset must be a JSON list")
    samples = tuple(_parse_sample(raw, index) for index, raw in enumerate(document))
    sample_ids = [sample.sample_id for sample in samples]
    if len(sample_ids) != len(set(sample_ids)):
        raise DatasetError("LoCoMo dataset contains duplicate sample ids")
    return samples


def load_samples(path: Path) -> tuple[LocomoSample, ...]:
    try:
        document = load_strict_json(Path(path))
    except InvalidRun as exc:
        raise DatasetError(f"invalid LoCoMo dataset: {exc}") from exc
    return parse_samples(document)


def all_questions(samples: Sequence[LocomoSample]) -> tuple[LocomoQuestion, ...]:
    return tuple(question for sample in samples for question in sample.questions)


def evidence_dialog_ids(evidence: Sequence[str]) -> frozenset[str]:
    return frozenset(evidence)


def evidence_session_ids(evidence: Sequence[str]) -> frozenset[str]:
    sessions: set[str] = set()
    for evidence_id in evidence:
        match = _SESSION_EVIDENCE.match(evidence_id)
        if match is not None:
            sessions.add(f"session_{match.group(1)}")
    return frozenset(sessions)


def evidence_for_granularity(evidence: Sequence[str], granularity: str) -> frozenset[str]:
    if granularity == "session":
        return evidence_session_ids(evidence)
    if granularity == "dialog":
        return evidence_dialog_ids(evidence)
    raise DatasetError(f"unsupported LoCoMo granularity: {granularity}")


def validate_granularity(granularity: str) -> str:
    if granularity not in GRANULARITIES:
        allowed = ", ".join(GRANULARITIES)
        raise DatasetError(f"LoCoMo granularity must be one of {allowed}")
    return granularity


def dialog_line(dialog: LocomoDialog) -> str:
    return f'{dialog.speaker} said, "{dialog.text}"'


def session_corpus(sample: LocomoSample) -> tuple[tuple[str, str], ...]:
    return tuple(
        (session.session_id, "\n".join(dialog_line(dialog) for dialog in session.dialogs))
        for session in sample.sessions
    )


def dialog_corpus(sample: LocomoSample) -> tuple[tuple[str, str], ...]:
    return tuple(
        (dialog.dia_id, dialog_line(dialog)) for session in sample.sessions for dialog in session.dialogs
    )


def corpus_for(sample: LocomoSample, granularity: str) -> tuple[tuple[str, str], ...]:
    if validate_granularity(granularity) == "session":
        return session_corpus(sample)
    return dialog_corpus(sample)


def retrieve_r1(
    sample: LocomoSample,
    question: LocomoQuestion,
    embedder: DenseEmbedder,
    *,
    granularity: str = HEADLINE_GRANULARITY,
    top_k: int = HEADLINE_TOP_K,
) -> R1Retrieval:
    validate_granularity(granularity)
    if top_k < 1:
        raise DatasetError("top_k must be positive")
    corpus = corpus_for(sample, granularity)
    if not corpus:
        return R1Retrieval(
            qid=question.qid,
            served_ids=(),
            scores=(),
            corpus_size=0,
            hit_rank=None,
        )
    document_embeddings = embedder.embed_batch([text for _, text in corpus])
    if len(document_embeddings) != len(corpus):
        raise DatasetError("embedder returned a mismatched document batch")
    query_embedding = embedder.embed(question.question)
    scores = longmemeval.cosine_scores(
        query_embedding.dense, [embedding.dense for embedding in document_embeddings]
    )
    order = sorted(range(len(corpus)), key=lambda index: (-scores[index], index))
    chosen = order[: min(top_k, len(corpus))]
    served_ids = tuple(corpus[index][0] for index in chosen)
    evidence = evidence_for_granularity(question.evidence, granularity)
    hit_rank = next(
        (rank for rank, doc_id in enumerate(served_ids, start=1) if doc_id in evidence),
        None,
    )
    return R1Retrieval(
        qid=question.qid,
        served_ids=served_ids,
        scores=tuple(scores[index] for index in chosen),
        corpus_size=len(corpus),
        hit_rank=hit_rank,
    )


def score_evidence(
    question_evidence: Sequence[str],
    served_ids: Sequence[str],
    *,
    granularity: str,
    top_k: int,
) -> tuple[int | None, dict[str, float]]:
    evidence = evidence_for_granularity(question_evidence, granularity)
    hit_rank = next(
        (rank for rank, doc_id in enumerate(served_ids, start=1) if doc_id in evidence),
        None,
    )
    value = metrics.evidence_fraction(served_ids, sorted(evidence))
    return hit_rank, {metrics.evidence_metric_name(top_k): value}


def score_question(
    question: LocomoQuestion,
    served_ids: Sequence[str],
    *,
    granularity: str,
    top_k: int,
) -> tuple[int | None, dict[str, float]]:
    return score_evidence(question.evidence, served_ids, granularity=granularity, top_k=top_k)


def metric_disclosure(top_k: int) -> dict[str, str]:
    return {
        "name": metrics.evidence_metric_name(top_k),
        "formula": "unique evidence ids found in top-k served ids divided by unique evidence ids; "
        "empty evidence counts 1.0",
    }


def reference_headline() -> dict[str, Any]:
    return {
        "metric": metrics.evidence_metric_name(HEADLINE_TOP_K),
        "granularity": HEADLINE_GRANULARITY,
        "top_k": HEADLINE_TOP_K,
        "value": REFERENCE_HEADLINE_VALUE,
        "n": REFERENCE_HEADLINE_N,
    }


NON_HEADLINE_SEMANTICS = (
    "non_headline: R1 flags top_k!=10; R2 flags only r2-matched-k with matched_k!=10 "
    "(r2-default is the R2 headline arm; reference_top_k_aligned records top_k==10)"
)


def split_caveat() -> str:
    return (
        "LoCoMo: no reference dev/held-out split exists; the split is the project-defined split file; "
        "n<10 cells support no delta claim; compound evidence strings stay atomic for dialog ids and "
        "map by the first D<n>: prefix for session ids; " + NON_HEADLINE_SEMANTICS
    )


def empty_evidence_disclosure(questions: Sequence[LocomoQuestion]) -> dict[str, Any]:
    qids = [question.qid for question in questions if not question.evidence]
    return {
        "policy": "empty evidence counts 1.0",
        "count": len(qids),
        "qids": qids,
    }


def _combine_basis(bases: Sequence[str]) -> str:
    values = set(bases)
    if not values or values == {"session_date"}:
        return "session_date"
    if values == {"fixed_run_clock"}:
        return "fixed_run_clock"
    return "session_date_or_fixed_run_clock"


def event_kind(sample: LocomoSample, speaker: str) -> str:
    return "user_prompt" if speaker == sample.speaker_a else "assistant_message"


def ingest_payloads(sample: LocomoSample, profile_id: str) -> LocomoIngestPayloads:
    events: list[dict[str, Any]] = []
    session_ends: list[dict[str, Any]] = []
    ingested_sessions: list[str] = []
    bases: list[str] = []
    for session in sample.sessions:
        if session.date_epoch is None:
            epoch = FIXED_NOW_EPOCH
            bases.append("fixed_run_clock")
        else:
            epoch = session.date_epoch
            bases.append("session_date")
        namespaced = f"{profile_id}/{session.session_id}"
        for dialog in session.dialogs:
            events.append(
                {
                    "host": "generic",
                    "event": event_kind(sample, dialog.speaker),
                    "session_id": namespaced,
                    "profile_id": profile_id,
                    "ts": epoch,
                    "content": {"text": f"{dialog.speaker}: {dialog.text}"},
                }
            )
        ingested_sessions.append(session.session_id)
        session_ends.append({"session_id": namespaced, "profile_id": profile_id, "ts": epoch})
    return LocomoIngestPayloads(
        events=tuple(events),
        session_ends=tuple(session_ends),
        ingested_sessions=tuple(ingested_sessions),
        dropped_sessions=len(sample.sessions) - len(ingested_sessions),
        skipped_turns=0,
        ts_basis=_combine_basis(bases),
    )
