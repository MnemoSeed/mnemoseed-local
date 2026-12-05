"""One sentence about a gap between vector rows and score rows.

A rebuilt chunk row carries no weight of its own, so a score row it lost is a
weight nobody recorded. The driver logs that gap at boot, ``status`` prints it,
and ``doctor`` fails a checklist row on it: all three name the same counts, the
same fallback, and the same recovery, so the wording lives here once.
"""

from __future__ import annotations

from collections.abc import Mapping


def gap_sentence(coverage: Mapping[str, int]) -> str:
    """Name a non-zero gap: its counts, the default it falls back to, the recovery."""
    return (
        f"{coverage['missing']} of {coverage['rows']} vector rows have no score row:"
        " those rows serve at their decay-curve default; nothing in the product removes"
        " a score row without its vector row, so scores.db was replaced or edited out of"
        " band; restore the pre-migration snapshot 'mnemoseed-local migrate' keeps"
        " beside the dataset"
    )
