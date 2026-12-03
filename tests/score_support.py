"""Score-store seeding for tests that write a chunk with an explicit weight.

The score store is the single source a stamp read resolves its decay state
from, so a fixture that seeds a chunk with a specific ``decay_weight`` /
``last_reinforced`` must record that state too — otherwise the read resolves
the never-reinforced default instead of what the fixture wrote.
"""

from __future__ import annotations

from collections.abc import Sequence

from mnemoseed_local.schema.stamp import ChunkStamp
from mnemoseed_local.storage.score_store import ScoreStore, score_updates_for


def seed_scores(scores: ScoreStore, stamps: Sequence[ChunkStamp]) -> None:
    """Record the score state each seeded chunk carries."""
    scores.apply(score_updates_for(stamps))


def seed_score(scores: ScoreStore, stamp: ChunkStamp) -> None:
    """One-chunk form of :func:`seed_scores`."""
    seed_scores(scores, [stamp])
