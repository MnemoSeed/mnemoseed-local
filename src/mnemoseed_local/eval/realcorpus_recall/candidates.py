"""Cross-turn candidate generation, cue extraction and overlap covariates."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from mnemoseed_local.eval.realcorpus_recall import normalize
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.retrieve.cues import CueExtractor

MAX_CUE_CHARS = 2000


@dataclass(frozen=True)
class ChunkView:
    chunk_id: str
    session_id: str | None
    turn_start: int
    turn_end: int
    text: str
    document_id: str | None = None


@dataclass(frozen=True)
class CrossTurnCandidate:
    target_chunk_id: str
    cue_chunk_id: str
    cue_text: str
    status: str
    qid: str = ""


def extract_user_prompt(stamped_text: str) -> str | None:
    if not stamped_text.startswith("user: "):
        return None
    body = stamped_text[6:]
    marker = "\nassistant: "
    index = body.find(marker)
    if index != -1:
        body = body[:index]
    return body


def entity_set(text: str) -> frozenset[str]:
    extracted = CueExtractor().extract(normalize.entity_text(text))
    return frozenset(extracted.cues.entities)


def _ordered_sessions(chunks: Iterable[ChunkView]) -> list[tuple[str, list[ChunkView]]]:
    grouped: dict[str, list[ChunkView]] = {}
    for chunk in chunks:
        if chunk.session_id is None:
            continue
        grouped.setdefault(chunk.session_id, []).append(chunk)
    result: list[tuple[str, list[ChunkView]]] = []
    for session_id in sorted(grouped):
        ordered = sorted(grouped[session_id], key=lambda c: (c.turn_start, c.turn_end, c.chunk_id))
        result.append((session_id, ordered))
    return result


def enumerate_cross_turn_candidates(
    chunks: Iterable[ChunkView],
    *,
    exclude_adjacent: bool = True,
    max_cue_chars: int = MAX_CUE_CHARS,
) -> list[CrossTurnCandidate]:
    found: list[tuple[tuple[object, ...], CrossTurnCandidate]] = []
    for session_id, ordered in _ordered_sessions(chunks):
        for target in ordered:
            for source in ordered:
                if source.turn_start <= target.turn_end:
                    continue
                if exclude_adjacent and source.turn_start - target.turn_end <= 1:
                    continue
                cue_text = extract_user_prompt(source.text)
                if cue_text is None:
                    continue
                status = "selected" if len(cue_text) <= max_cue_chars else "truncated"
                candidate = CrossTurnCandidate(
                    qid="",
                    target_chunk_id=target.chunk_id,
                    cue_chunk_id=source.chunk_id,
                    cue_text=cue_text,
                    status=status,
                )
                order_key: tuple[object, ...] = (
                    session_id,
                    target.turn_start,
                    source.turn_start,
                    target.chunk_id,
                    source.chunk_id,
                )
                found.append((order_key, candidate))
    found.sort(key=lambda item: item[0])
    return [candidate for _, candidate in found]


def validate_candidate_order(
    candidates: Sequence[CrossTurnCandidate],
    chunks: Iterable[ChunkView],
    *,
    exclude_adjacent: bool = True,
    max_cue_chars: int = MAX_CUE_CHARS,
) -> None:
    expected = enumerate_cross_turn_candidates(
        chunks, exclude_adjacent=exclude_adjacent, max_cue_chars=max_cue_chars
    )
    if len(candidates) != len(expected):
        raise InvalidRun("candidate order is not identity order")
    for given, want in zip(candidates, expected, strict=True):
        given_key = (given.target_chunk_id, given.cue_chunk_id, given.cue_text, given.status)
        want_key = (want.target_chunk_id, want.cue_chunk_id, want.cue_text, want.status)
        if given_key != want_key:
            raise InvalidRun("candidate order is not identity order")


def overlap_covariate(
    cue_text: str,
    target_text: str,
    cue_entities: Iterable[str],
    target_entities: Iterable[str],
) -> dict[str, object]:
    normalized_cue = normalize.normalize_text(cue_text)
    cue_in_target = bool(normalized_cue) and normalized_cue in normalize.normalize_text(target_text)
    char5_jaccard = normalize.jaccard(normalize.char_ngrams(cue_text), normalize.char_ngrams(target_text))
    cue_set = frozenset(cue_entities)
    target_set = frozenset(target_entities)
    entity_overlap = 0.0 if not cue_set or not target_set else normalize.jaccard(cue_set, target_set)
    return {
        "cue_in_target": cue_in_target,
        "char5_jaccard": char5_jaccard,
        "entity_overlap": entity_overlap,
    }
