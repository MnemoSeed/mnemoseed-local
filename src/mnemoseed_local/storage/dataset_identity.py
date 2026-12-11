"""Whether the score store and the vector dataset are the same data.

A rebuilt chunk row carries no weight of its own, so ``scores.db`` is the only
copy of every row's decay state, and the dataset's identity record names the
data those weights belong to. The counts cannot answer that question: they see
rows that went missing, and a store swapped in from another home has every row
it is asked for. The two identities are compared instead.

Three states, and the pairing is only ever written where it can be proven:

- ``match`` — both sides record the same id. The assertion starts at
  ``dataset_id_paired_at``: a same-sized swap from before the pairing is not
  recoverable by any signal here, and pretending otherwise would only make every
  later swap invisible.
- ``replaced`` — both sides record one, and they disagree. Named once per
  process, never healed in code, and never fatal: the operator still needs the
  service and the in-process path that names the state.
- ``unknown`` — either side records none, which is a dataset older than its
  identity record or a store short of the rows the dataset holds.

The score side is written in three places only: at creation, by the migration
that stamps a fresh identity, and at startup when an unpaired store covers every
vector row. The write never runs in the schema check, which every open performs.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping

__all__ = [
    "DATASET_IDENTITIES",
    "DATASET_IDENTITY_MATCH",
    "DATASET_IDENTITY_REPLACED",
    "DATASET_IDENTITY_SIGNAL",
    "DATASET_IDENTITY_UNKNOWN",
    "identity_line",
    "identity_of",
    "identity_sentence",
    "measured_identity",
    "pairing_due",
    "report_mismatch",
]

#: Both sides record the same id.
DATASET_IDENTITY_MATCH = "match"

#: Both sides record an id, and they differ: one of them was replaced.
DATASET_IDENTITY_REPLACED = "replaced"

#: Either side records no id: nothing to compare.
DATASET_IDENTITY_UNKNOWN = "unknown"

DATASET_IDENTITIES: frozenset[str] = frozenset(
    {DATASET_IDENTITY_MATCH, DATASET_IDENTITY_REPLACED, DATASET_IDENTITY_UNKNOWN}
)

#: The prefix the log line, ``status`` and ``doctor`` share. The coverage gap
#: keeps the wording it shipped with; a mismatch is a different signal.
DATASET_IDENTITY_SIGNAL = "dataset identity"

_REPLACED = (
    "scores.db records a different dataset's id than the vector dataset does: one of the two was"
    " replaced or edited out of band, so the weights recall ranks with may be another dataset's or"
    " another copy's. Nothing re-pairs them, and service continues: restore the scores.db that was"
    " paired with this dataset (a backup copy, whose dataset_id_paired_at says when the pairing was"
    " recorded); the guide's Dataset identity section has the steps"
)

_UNKNOWN = (
    "this home records no pairing between scores.db and the vector dataset. A dataset older than"
    " its identity record has none: 'mnemoseed-local migrate' records the pairing on both sides. A"
    " store short of the rows the dataset holds is a replaced or interrupted copy, and that"
    " migration refuses a dataset that has already been rebuilt: restore the scores.db that was"
    " paired with this dataset, or take the pre-migration snapshot back where one was kept. The"
    " guide's Dataset identity section has both"
)

logger = logging.getLogger(__name__)

#: Datasets this process has already named as replaced. ``doctor`` builds a
#: storage stack and runs the same startup path the daemon does, so a per-boot
#: report would say the same thing twice in one process.
_reported: set[str] = set()
_report_lock = threading.Lock()


def identity_of(score_dataset_id: str | None, marker_dataset_id: str | None) -> str:
    """Which of the three states these two ids are in."""
    if score_dataset_id is None or marker_dataset_id is None:
        return DATASET_IDENTITY_UNKNOWN
    if score_dataset_id == marker_dataset_id:
        return DATASET_IDENTITY_MATCH
    return DATASET_IDENTITY_REPLACED


def pairing_due(score_dataset_id: str | None, marker_dataset_id: str | None, *, missing: int) -> bool:
    """Whether an unpaired score store may adopt the dataset's id right now.

    A store older than this record holds no id at all, and with every vector row
    covered the two can only be the same data: refusing to pair there would keep
    the signal off exactly the homes the upgrade created. A store that is short
    of rows proves nothing and is left unpaired — the coverage signal already
    names that state, and a pairing written over it would hide the swap the
    counts cannot see.
    """
    return score_dataset_id is None and marker_dataset_id is not None and missing == 0


def identity_sentence(identity: str) -> str:
    """The sentence for one state, without the shared prefix (``""`` for match)."""
    if identity == DATASET_IDENTITY_REPLACED:
        return _REPLACED
    if identity == DATASET_IDENTITY_UNKNOWN:
        return _UNKNOWN
    return ""


def identity_line(identity: str) -> str:
    """The prefixed line ``status`` prints and the driver logs; ``""`` for match."""
    sentence = identity_sentence(identity)
    return f"{DATASET_IDENTITY_SIGNAL}: {sentence}" if sentence else ""


def measured_identity(payload: object) -> str | None:
    """The state an index block reports, or ``None`` when it reports no state.

    A block that is missing, partial or carrying something else measured
    nothing: a line built from a guess is worse than no line.
    """
    if not isinstance(payload, Mapping):
        return None
    state = payload.get("identity")
    return state if state in DATASET_IDENTITIES else None


def report_mismatch(dataset: str, identity: str) -> None:
    """Name a replaced dataset once in this process, and only then.

    ``doctor`` builds a storage stack and runs the same startup path, so the
    message is keyed by the dataset rather than by the boot: one process says it
    once per dataset it serves.
    """
    if identity != DATASET_IDENTITY_REPLACED:
        return
    with _report_lock:
        if str(dataset) in _reported:
            return
        _reported.add(str(dataset))
    logger.error("%s: %s", DATASET_IDENTITY_SIGNAL, identity_sentence(DATASET_IDENTITY_REPLACED))
