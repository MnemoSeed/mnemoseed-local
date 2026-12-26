"""LongMemEval parsing and the Mode R R1 retrieval protocol arm."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import numpy as np

from mnemoseed_local.eval.benchmarks.errors import DatasetError
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, load_strict_json
from mnemoseed_local.storage.ports import EmbeddingResult

CANDIDATE_DEPTH = 50
REFERENCE_PROTOCOL = "mempalace-raw-session@81c20ee"
REFERENCE_EMBEDDER = "chroma-default/all-MiniLM-L6-v2"
_LONGMEMEVAL_DATE = re.compile(
    r"^\s*(?P<year>\d{4})/(?P<month>\d{1,2})/(?P<day>\d{1,2})"
    r"(?:\s*\([A-Za-z]{3}\))?\s*(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*$"
)


class DenseEmbedder(Protocol):
    def embed(self, text: str) -> EmbeddingResult: ...

    def embed_batch(self, texts: Sequence[str]) -> list[EmbeddingResult]: ...


@dataclass(frozen=True)
class Turn:
    role: str
    content: str


@dataclass(frozen=True)
class SessionInput:
    session_id: str
    turns: tuple[Turn, ...]
    date: str | None = None


@dataclass(frozen=True)
class LongMemEvalEntry:
    qid: str
    question_type: str
    question: str
    answer_session_ids: tuple[str, ...]
    sessions: tuple[SessionInput, ...]
    question_date: str | None = None
    answer: str = ""

    @property
    def session_ids(self) -> tuple[str, ...]:
        return tuple(session.session_id for session in self.sessions)


@dataclass(frozen=True)
class SessionDocument:
    session_id: str
    text: str


@dataclass(frozen=True)
class R1Retrieval:
    qid: str
    served_ids: tuple[str, ...]
    scores: tuple[float, ...]
    corpus_size: int
    dropped_sessions: int
    candidate_depth: int
    hit_rank: int | None


def _require_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise DatasetError(f"LongMemEval entry: {label} must be a non-empty string")
    return value


def _parse_turns(raw: object, label: str) -> tuple[Turn, ...]:
    if not isinstance(raw, list):
        raise DatasetError(f"LongMemEval entry: {label} must be a list")
    turns: list[Turn] = []
    for turn in raw:
        if not isinstance(turn, dict):
            raise DatasetError(f"LongMemEval entry: {label} turn must be an object")
        role = turn.get("role")
        content = turn.get("content")
        if not isinstance(role, str) or not role or not isinstance(content, str):
            raise DatasetError(f"LongMemEval entry: {label} turn has invalid role or content")
        turns.append(Turn(role=role, content=content))
    return tuple(turns)


def parse_benchmark_timestamp(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    match = _LONGMEMEVAL_DATE.match(text)
    if match is not None:
        try:
            moment = datetime(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
                int(match.group("hour")),
                int(match.group("minute")),
                tzinfo=UTC,
            )
        except ValueError:
            return None
        return moment.timestamp()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).timestamp()


def _parse_dates(raw_dates: object, count: int, label: str) -> tuple[str | None, ...]:
    if raw_dates is None:
        return (None,) * count
    if not isinstance(raw_dates, list) or len(raw_dates) != count:
        raise DatasetError(f"LongMemEval {label}.haystack_dates count mismatch")
    dates: list[str | None] = []
    for item in raw_dates:
        if item is not None and not isinstance(item, str):
            raise DatasetError(f"LongMemEval {label}.haystack_dates entries must be strings or null")
        dates.append(item)
    return tuple(dates)


def parse_answer(value: object, label: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return str(value)
    raise DatasetError(f"{label}.answer must be a scalar or string")


def _parse_entry(raw: object, index: int) -> LongMemEvalEntry:
    label = f"entry[{index}]"
    if not isinstance(raw, dict):
        raise DatasetError(f"LongMemEval {label} must be an object")
    qid = _require_str(raw.get("question_id"), f"{label}.question_id")
    question_type = _require_str(raw.get("question_type"), f"{label}.question_type")
    question = _require_str(raw.get("question"), f"{label}.question")
    raw_answers = raw.get("answer_session_ids")
    if not isinstance(raw_answers, list) or not all(isinstance(item, str) and item for item in raw_answers):
        raise DatasetError(f"LongMemEval {label}.answer_session_ids must be a string list")
    raw_sessions = raw.get("haystack_sessions")
    raw_ids = raw.get("haystack_session_ids")
    if not isinstance(raw_sessions, list) or not isinstance(raw_ids, list):
        raise DatasetError(f"LongMemEval {label} haystack must be lists")
    if len(raw_sessions) != len(raw_ids):
        raise DatasetError(f"LongMemEval {label} haystack session count mismatch")
    if not all(isinstance(item, str) and item for item in raw_ids):
        raise DatasetError(f"LongMemEval {label}.haystack_session_ids must be strings")
    dates = _parse_dates(raw.get("haystack_dates"), len(raw_sessions), label)
    sessions = tuple(
        SessionInput(
            session_id=raw_ids[session_index],
            turns=_parse_turns(session, f"{label}.haystack_sessions[{session_index}]"),
            date=dates[session_index],
        )
        for session_index, session in enumerate(raw_sessions)
    )
    question_date = raw.get("question_date")
    if question_date is not None and not isinstance(question_date, str):
        raise DatasetError(f"LongMemEval {label}.question_date must be a string")
    return LongMemEvalEntry(
        qid=qid,
        question_type=question_type,
        question=question,
        answer_session_ids=tuple(raw_answers),
        sessions=sessions,
        question_date=question_date,
        answer=parse_answer(raw.get("answer"), label),
    )


def parse_entries(document: object) -> tuple[LongMemEvalEntry, ...]:
    if not isinstance(document, list):
        raise DatasetError("LongMemEval dataset must be a JSON list")
    entries = tuple(_parse_entry(raw, index) for index, raw in enumerate(document))
    qids = [entry.qid for entry in entries]
    if len(qids) != len(set(qids)):
        raise DatasetError("LongMemEval dataset contains duplicate question ids")
    return entries


def load_entries(path: Path) -> tuple[LongMemEvalEntry, ...]:
    dataset_path = Path(path)
    try:
        document = load_strict_json(dataset_path)
    except InvalidRun as exc:
        raise DatasetError(f"invalid LongMemEval dataset: {exc}") from exc
    return parse_entries(document)


def build_session_corpus(entry: LongMemEvalEntry) -> tuple[SessionDocument, ...]:
    documents: list[SessionDocument] = []
    for session in entry.sessions:
        user_turns = [turn.content for turn in session.turns if turn.role == "user"]
        if user_turns:
            documents.append(SessionDocument(session_id=session.session_id, text="\n".join(user_turns)))
    return tuple(documents)


def cosine_scores(query_dense: Sequence[float], documents_dense: Sequence[Sequence[float]]) -> list[float]:
    if not documents_dense:
        return []
    matrix = np.asarray(documents_dense, dtype=np.float64)
    query = np.asarray(query_dense, dtype=np.float64)
    if matrix.ndim != 2 or query.ndim != 1 or matrix.shape[1] != query.shape[0]:
        raise DatasetError("embedding dimension mismatch between query and documents")
    dots = matrix @ query
    document_norms = np.linalg.norm(matrix, axis=1)
    query_norm = float(np.linalg.norm(query))
    denominators = document_norms * query_norm
    scores = np.zeros_like(dots)
    mask = denominators > 0.0
    scores[mask] = dots[mask] / denominators[mask]
    return [float(value) for value in scores]


def retrieve_r1(
    entry: LongMemEvalEntry,
    embedder: DenseEmbedder,
    *,
    candidate_depth: int = CANDIDATE_DEPTH,
) -> R1Retrieval:
    if candidate_depth < 1:
        raise DatasetError("candidate_depth must be positive")
    corpus = build_session_corpus(entry)
    dropped = len(entry.sessions) - len(corpus)
    if not corpus:
        return R1Retrieval(
            qid=entry.qid,
            served_ids=(),
            scores=(),
            corpus_size=0,
            dropped_sessions=dropped,
            candidate_depth=candidate_depth,
            hit_rank=None,
        )
    document_embeddings = embedder.embed_batch([document.text for document in corpus])
    if len(document_embeddings) != len(corpus):
        raise DatasetError("embedder returned a mismatched document batch")
    query_embedding = embedder.embed(entry.question)
    scores = cosine_scores(query_embedding.dense, [embedding.dense for embedding in document_embeddings])
    order = sorted(range(len(corpus)), key=lambda index: (-scores[index], index))
    depth = min(candidate_depth, len(corpus))
    chosen = order[:depth]
    served_ids = tuple(corpus[index].session_id for index in chosen)
    chosen_scores = tuple(scores[index] for index in chosen)
    answers = frozenset(entry.answer_session_ids)
    hit_rank = next(
        (rank for rank, session_id in enumerate(served_ids, start=1) if session_id in answers),
        None,
    )
    return R1Retrieval(
        qid=entry.qid,
        served_ids=served_ids,
        scores=chosen_scores,
        corpus_size=len(corpus),
        dropped_sessions=dropped,
        candidate_depth=candidate_depth,
        hit_rank=hit_rank,
    )
