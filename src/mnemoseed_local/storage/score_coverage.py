"""One sentence about a gap between vector rows and score rows.

A rebuilt chunk row carries no weight of its own, so a score row it lost is a
weight nobody recorded, and nothing back-fills one. The driver logs that gap at
boot, ``status`` prints it, and ``doctor`` fails a checklist row on it: all
three name the same counts, the same fallback, and the same pointer to the
recovery, so the wording lives here once.
"""

from __future__ import annotations

from collections.abc import Mapping

_COVERAGE_KEYS = ("rows", "score_rows", "missing")


def measured_coverage(payload: object) -> dict[str, int] | None:
    """The three counts, or ``None`` when the payload does not report all of them.

    A count the daemon did not send is not a count to print: a partial or
    malformed block reports nothing rather than raising halfway through a line.
    """
    if not isinstance(payload, Mapping):
        return None
    counts: dict[str, int] = {}
    for key in _COVERAGE_KEYS:
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        counts[key] = value
    return counts


def gap_sentence(coverage: Mapping[str, int]) -> str:
    """Name a non-zero gap: its counts, its causes, and where the recovery lives.

    The snapshot is named as a possibility, never as an existing path, and as a
    rollback rather than a repair: taking it back returns the dataset to the
    state it had then, which is a cost the operator has to agree to.
    """
    return (
        f"{coverage['missing']} of {coverage['rows']} vector rows have no score row:"
        " those rows serve at their decay-curve default. That state arrives either because"
        " scores.db was replaced or edited out of band, or because a capture was interrupted"
        " between its vector and score writes. If a pre-migration snapshot was kept it holds"
        " the only copy of the old weights, and taking it back discards everything captured"
        " since; the guide's Score coverage section has the recovery steps"
    )
