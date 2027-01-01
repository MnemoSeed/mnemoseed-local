"""Retention redesign daemon surface (design/09): supersede-in-place on
re-pin, index residue on the MCP explicit recall response, and the rescue ->
normal-reinforcement path.

The near-duplicate geometry is seeded directly through the store (the probe is
a pure dense-cosine re-score), so the remember() branches are exercised under
controlled similarity values without depending on embedder semantics.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from score_support import seed_score

from mnemoseed_local.capture.stamper import ConsistencyVerdict, NearDuplicateChecker
from mnemoseed_local.config import Config, load_config
from mnemoseed_local.daemon.memory import (
    _RESIDUE_SCAN_LIMIT,
    CAPTURED_CHAT_SOURCE,
    MemoryService,
)
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
    ProvenanceEvent,
)
from mnemoseed_local.storage.drivers import lancedb_embedded, sqlite_graph, sqlite_meta
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import ChunkFilter, Page, RecallRule, StoredProfile
from mnemoseed_local.storage.registry import (
    EMBED_DRIVERS,
    GRAPH_DRIVERS,
    META_DRIVERS,
    VECTOR_DRIVERS,
    register,
)

_PROFILE = "default"
_EMBEDDER = SyntheticEmbedder(dimension=64)


@pytest.fixture(autouse=True)
def _ensure_real_drivers() -> None:
    """test_daemon clears the shared registries; re-register the real drivers."""
    for registry, cls in (
        (VECTOR_DRIVERS, lancedb_embedded.LanceDbEmbeddedStore),
        (GRAPH_DRIVERS, sqlite_graph.SqliteGraphDriver),
        (META_DRIVERS, sqlite_meta.SqliteMetaDriver),
        (EMBED_DRIVERS, SyntheticEmbedder),
    ):
        if not registry.contains(cls.info.name):
            register(registry)(cls)


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryService, Stores, Config]:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(cfg)
    stores = build_stores(config)
    stores.meta.upsert_profile(StoredProfile(profile_id=_PROFILE))
    svc = MemoryService(stores, config)
    yield svc, stores, config
    import asyncio

    svc.close()  # sync: shuts the retriever's track executor down
    asyncio.run(stores.close())


# ---------------------------------------------------------------- helpers


def _dense(text: str) -> list[float]:
    return _EMBEDDER.embed(text).dense


def _blend(base_text: str, away_text: str, cosine: float) -> list[float]:
    """A dense vector at an exact cosine to ``base_text``'s embedding (the
    orthogonalized component of ``away_text`` supplies the angular distance)."""
    base = _dense(base_text)
    away = _dense(away_text)
    norm_b = math.sqrt(sum(v * v for v in base))
    dot = sum(a * b for a, b in zip(base, away, strict=True))
    proj = [dot / (norm_b * norm_b) * v for v in base]
    ortho = [a - b for a, b in zip(away, proj, strict=True)]
    norm_o = math.sqrt(sum(v * v for v in ortho))
    scale_o = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    return [cosine * b / norm_b + scale_o * o / norm_o for b, o in zip(base, ortho, strict=True)]


def _seed_chunk(
    stores: Stores,
    chunk_id: str,
    text: str,
    *,
    dense: list[float],
    decay_weight: float = 1.0,
    source: str = EXPLICIT_PIN_SOURCE,
    entities: tuple[str, ...] = (),
    profile: str = _PROFILE,
    rules: list[dict[str, Any]] | None = None,
) -> str:
    sparse = _EMBEDDER.embed(text).sparse
    stamp = ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        cues=Cues(entities=list(entities)),
        provenance=Provenance(
            asserted_by="user",
            session_id=None,
            source=source,
            confidence=1.0,
            history=[ProvenanceEvent(action="created", actor="user", at=1_700_000_000.0)],
        ),
        decay_weight=decay_weight,
        ingested_at=1_700_000_000.0,
        rules=rules or [],
    )
    stores.vector.upsert_chunk(stamp, dense, sparse)
    seed_score(stores.scores, stamp)
    return chunk_id


def _rows(stores: Stores, profile: str = _PROFILE) -> list[ChunkStamp]:
    page = stores.vector.list_chunks(ChunkFilter(profile_id=profile), Page(offset=0, limit=100))
    return list(page.items)


# ------------------------------------------------------------ supersede-in-place


class TestSupersedeInPlace:
    """design/09 §3.3: within-topic re-pins collapse onto one entity."""

    NEW_TEXT = "AtlasDb keeps the nightly export window at 02:00 UTC"
    OLD_TEXT = "AtlasDb used to keep the nightly export window at 03:00 UTC"

    def test_reworded_consistent_repinsupersedes_in_place(self, service) -> None:
        """A consistent verdict over materially different wording replaces the
        stored text on the SAME chunk and appends a superseded revision event;
        no second entry is created."""
        svc, stores, _config = service
        _seed_chunk(stores, "old", self.OLD_TEXT, dense=_dense(self.NEW_TEXT))
        before = stores.vector.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(offset=0, limit=100)).total

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT)

        assert result["outcome"] == "superseded"
        assert result["chunk_id"] == "old"
        after = stores.vector.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(offset=0, limit=100)).total
        assert after == before
        stored = stores.vector.get_chunk("old")
        assert stored.text == self.NEW_TEXT
        actions = [event.action for event in stored.provenance.history]
        assert actions[0] == "created"
        assert actions[-1] == "superseded"
        detail = stored.provenance.history[-1].detail
        assert detail["superseded_text"] == self.OLD_TEXT

    def test_weak_band_repin_supersedes_instead_of_duplicating(self, service) -> None:
        """The duplicate gap: a re-pin landing between the conflict threshold
        and the reinforce threshold (consistent verdict, not strong) previously
        fell through to a second chunk; it now supersedes in place."""
        svc, stores, _config = service
        blended = _blend(self.NEW_TEXT, "unrelated filler body text", cosine=0.87)
        _seed_chunk(stores, "weak-hit", self.OLD_TEXT, dense=blended)

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT)

        assert result == {"outcome": "superseded", "chunk_id": "weak-hit"}
        stored = stores.vector.get_chunk("weak-hit")
        assert stored.text == self.NEW_TEXT
        assert [e.action for e in stored.provenance.history][-1] == "superseded"

    def test_identical_repin_keeps_pure_reinforcement(self, service) -> None:
        """Identical wording keeps today's behavior: rebound in place, text and
        history untouched beyond the original created event."""
        svc, stores, _config = service
        _seed_chunk(stores, "same", self.NEW_TEXT, dense=_dense(self.NEW_TEXT), decay_weight=0.5)

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "same"}
        stored = stores.vector.get_chunk("same")
        assert stored.decay_weight == pytest.approx(0.6)
        assert stored.text == self.NEW_TEXT
        assert [e.action for e in stored.provenance.history] == ["created"]

    def test_conflicting_repin_still_flags_needs_reconcile(self, service) -> None:
        """True statement contradictions are never silently overwritten: the
        conflict branch keeps flagging needs_reconcile on the stored text."""
        svc, stores, _config = service
        old = "AtlasDb prefers pnpm for package management"
        new = "AtlasDb stopped using pnpm and switched to npm for package management"
        _seed_chunk(stores, "conflict", old, dense=_dense(new))

        result = svc.remember(profile_id=_PROFILE, text=new)

        assert result == {"outcome": "needs_reconcile", "chunk_id": "conflict"}
        assert stores.vector.get_chunk("conflict").text == old

    def test_conflict_on_a_row_without_score_state_creates_none(self, service) -> None:
        """The conflict branch only adjudicates: it never stamps a score row.

        The weight it would write is the read-side default of a row that has no
        score state, and freezing that value would make the insert-only seed
        skip the chunk forever.
        """
        svc, stores, _config = service
        old = "AtlasDb prefers pnpm for package management"
        new = "AtlasDb stopped using pnpm and switched to npm for package management"
        _seed_chunk(stores, "conflict-unscored", old, dense=_dense(new))
        stores.scores.delete_scores(["conflict-unscored"])

        result = svc.remember(profile_id=_PROFILE, text=new)

        assert result == {"outcome": "needs_reconcile", "chunk_id": "conflict-unscored"}
        assert stores.scores.get_many(["conflict-unscored"]) == {}

    def test_a_capture_landing_on_a_conflicting_pin_only_flags_reconcile(self, service) -> None:
        """A captured transcription that contradicts the user's pin is not a
        write: the pin's text, source, history and weight all stand and only
        the adjudication flag goes up — never a new chunk either."""
        svc, stores, _config = service
        old = "AtlasDb prefers pnpm for package management"
        new = "AtlasDb stopped using pnpm and switched to npm for package management"
        _seed_chunk(stores, "conflict-pin", old, dense=_dense(new))

        result = svc.remember(profile_id=_PROFILE, text=new, capture=True)

        assert result == {"outcome": "needs_reconcile", "chunk_id": "conflict-pin"}
        stored = stores.vector.get_chunk("conflict-pin")
        assert stored.text == old
        assert stored.provenance.source == EXPLICIT_PIN_SOURCE
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stored.decay_weight == 1.0
        flagged = stores.vector.list_chunks(
            ChunkFilter(profile_id=_PROFILE, needs_reconcile=True), Page(offset=0, limit=10)
        )
        assert [chunk.chunk_id for chunk in flagged.items] == ["conflict-pin"]
        everything = stores.vector.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(offset=0, limit=100))
        assert everything.total == 1

    def test_a_capture_identical_to_a_pin_only_reinforces(self, service) -> None:
        """Identical wording is reinforcement, never a text write: the pin keeps
        its verbatim text, source and history while its weight rebounds."""
        svc, stores, _config = service
        _seed_chunk(stores, "same-pin", self.NEW_TEXT, dense=_dense(self.NEW_TEXT), decay_weight=0.5)

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT, capture=True)

        assert result == {"outcome": "reinforced", "chunk_id": "same-pin"}
        stored = stores.vector.get_chunk("same-pin")
        assert stored.text == self.NEW_TEXT
        assert stored.provenance.source == EXPLICIT_PIN_SOURCE
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stored.decay_weight == pytest.approx(0.6)
        everything = stores.vector.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(offset=0, limit=100))
        assert everything.total == 1

    def test_capture_class_band_hit_is_never_superseded(self, service) -> None:
        """The supersede branch is flashbulb-class only: a re-pin landing in
        band over an ordinary CAPTURE chunk must fall through to a fresh chunk
        and leave the captured verbatim session text byte-untouched — capture
        provenance never gets rewritten by the pin path."""
        svc, stores, _config = service
        _seed_chunk(
            stores,
            "cap1",
            self.OLD_TEXT,
            dense=_dense(self.NEW_TEXT),
            source="capture.session",
        )

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT)

        assert result["outcome"] == "new_chunk"
        assert result["chunk_id"] != "cap1"
        stored = stores.vector.get_chunk("cap1")
        assert stored.text == self.OLD_TEXT
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stored.provenance.source == "capture.session"
        # never reinforced: the baseline still equals the ingestion fallback
        assert stored.last_reinforced == stored.ingested_at

    def test_captured_write_landing_on_a_pin_never_rewrites_it(self, service) -> None:
        """The symmetric guard: supersede-in-place is for two explicit pins.
        A captured write (source ``mcp-chat``) landing near the user's pin
        becomes its own chunk — the model's transcription never replaces the
        user's verbatim pin, and the pin keeps its weight and history."""
        svc, stores, _config = service
        _seed_chunk(stores, "owned-pin", self.OLD_TEXT, dense=_dense(self.NEW_TEXT))

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT, capture=True)

        assert result["outcome"] == "new_chunk"
        assert result["chunk_id"] != "owned-pin"
        pinned = stores.vector.get_chunk("owned-pin")
        assert pinned.text == self.OLD_TEXT
        assert pinned.provenance.source == EXPLICIT_PIN_SOURCE
        assert [event.action for event in pinned.provenance.history] == ["created"]
        assert pinned.decay_weight == 1.0
        assert pinned.last_reinforced == pinned.ingested_at
        written = stores.vector.get_chunk(result["chunk_id"])
        assert written.text == self.NEW_TEXT
        assert written.provenance.source == CAPTURED_CHAT_SOURCE
        # the derived flag, not just the source label: the prefilter, the decay
        # rate and the recall badge all read this one bit
        assert pinned.metadata_filter_view()["explicit_pin"] is True
        assert written.metadata_filter_view()["explicit_pin"] is False

    def test_captured_write_landing_on_a_captured_chunk_is_also_a_new_chunk(self, service) -> None:
        """Neither side is a pin, so the supersede-in-place branch stays closed:
        a captured write never rewrites another capture's verbatim text."""
        svc, stores, _config = service
        _seed_chunk(
            stores,
            "earlier-capture",
            self.OLD_TEXT,
            dense=_dense(self.NEW_TEXT),
            source=CAPTURED_CHAT_SOURCE,
        )

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT, capture=True)

        assert result["outcome"] == "new_chunk"
        assert result["chunk_id"] != "earlier-capture"
        assert stores.vector.get_chunk("earlier-capture").text == self.OLD_TEXT

    def test_identical_repin_in_weak_band_reports_reinforced(self, service) -> None:
        """Identical wording is the strongest possible consistency evidence: an
        exact re-pin that lands ONLY in the weak band reinforces in place — it
        must not append a self-referential superseded event."""
        svc, stores, _config = service
        blended = _blend(self.NEW_TEXT, "unrelated filler body text", cosine=0.87)
        _seed_chunk(stores, "weak-same", self.NEW_TEXT, dense=blended, decay_weight=0.5)

        result = svc.remember(profile_id=_PROFILE, text=self.NEW_TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "weak-same"}
        stored = stores.vector.get_chunk("weak-same")
        assert stored.decay_weight == pytest.approx(0.6)
        assert [event.action for event in stored.provenance.history] == ["created"]


# ------------------------------------------------------------ exact-text identity


class TestExactTextIdentity:
    """design/09 §3.3: raw exact text resolves identity before the geometric
    probe, so a verbatim re-pin reinforces at any embedding drift."""

    TEXT = "AtlasDb keeps the nightly export window at 02:00 UTC"
    FILLER = "unrelated filler body text"
    DRIFT = 0.55

    @classmethod
    def _seed_drifted(cls, stores: Stores, chunk_id: str, **kwargs: Any) -> str:
        return _seed_chunk(
            stores,
            chunk_id,
            cls.TEXT,
            dense=_blend(cls.TEXT, cls.FILLER, cosine=cls.DRIFT),
            **kwargs,
        )

    def test_identical_repin_below_the_band_reinforces_instead_of_duplicating(
        self, service, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verbatim re-pin whose embedding drifted out of the band reinforces
        the stored chunk: one row, rebound weight, provenance untouched, and the
        stored text is embedded exactly once."""
        svc, stores, _config = service
        self._seed_drifted(stores, "drift-same", decay_weight=0.5)
        calls: list[str] = []
        original_embed = stores.embed.embed

        def counting_embed(text: str):
            calls.append(text)
            return original_embed(text)

        monkeypatch.setattr(stores.embed, "embed", counting_embed)

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "drift-same"}
        assert calls == [self.TEXT]
        stored = stores.vector.get_chunk("drift-same")
        assert stored.decay_weight == pytest.approx(0.6)
        assert stored.text == self.TEXT
        assert stored.provenance.source == EXPLICIT_PIN_SOURCE
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stored.needs_reconcile is False
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == ["drift-same"]

    def test_exact_identity_precedes_an_in_band_neighbour(self, service) -> None:
        """Identity is resolved by exact text before the geometric probe: a
        verbatim row outside the band still wins over an in-band neighbour that
        holds different wording, and that neighbour stands untouched."""
        svc, stores, _config = service
        neighbour_text = "AtlasDb keeps the export window in another timezone"
        self._seed_drifted(stores, "drift-exact", decay_weight=0.5)
        _seed_chunk(stores, "in-band-neighbour", neighbour_text, dense=_dense(self.TEXT))

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "drift-exact"}
        exact = stores.vector.get_chunk("drift-exact")
        assert exact.decay_weight == pytest.approx(0.6)
        assert [event.action for event in exact.provenance.history] == ["created"]
        neighbour = stores.vector.get_chunk("in-band-neighbour")
        assert neighbour.text == neighbour_text
        assert neighbour.decay_weight == pytest.approx(1.0)
        assert [event.action for event in neighbour.provenance.history] == ["created"]
        assert sorted(_chunk.chunk_id for _chunk in _rows(stores)) == [
            "drift-exact",
            "in-band-neighbour",
        ]

    def test_exact_repin_lookup_is_profile_scoped(self, service) -> None:
        """Exact identity is resolved inside the caller's profile only: the same
        text stored under another profile neither reinforces nor blocks the pin."""
        svc, stores, _config = service
        stores.meta.upsert_profile(StoredProfile(profile_id="other"))
        self._seed_drifted(stores, "foreign-pin", decay_weight=0.5, profile="other")

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert result["outcome"] == "new_chunk"
        assert result["chunk_id"] != "foreign-pin"
        foreign = stores.vector.get_chunk("foreign-pin")
        assert foreign.decay_weight == pytest.approx(0.5)
        assert [event.action for event in foreign.provenance.history] == ["created"]
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == [result["chunk_id"]]

    def test_capture_identical_below_the_band_only_reinforces(self, service) -> None:
        """A captured write identical to a stored pin reinforces it: the pin's
        source, text and history stand, never rewritten by the capture."""
        svc, stores, _config = service
        self._seed_drifted(stores, "drift-pin", decay_weight=0.5)

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT, capture=True)

        assert result == {"outcome": "reinforced", "chunk_id": "drift-pin"}
        stored = stores.vector.get_chunk("drift-pin")
        assert stored.text == self.TEXT
        assert stored.provenance.source == EXPLICIT_PIN_SOURCE
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stored.decay_weight == pytest.approx(0.6)
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == ["drift-pin"]

    def test_exact_repin_below_the_band_merges_rules(self, service) -> None:
        """The exact branch merges incoming standing rules with the stored ones;
        a later rules-free re-pin never clears them."""
        svc, stores, _config = service
        seeded = {
            "kind": "exclude_entities",
            "value": ["a"],
            "ttl_turns": 1,
            "scope": "session",
            "session_id": "sx",
        }
        self._seed_drifted(stores, "drift-rules", decay_weight=0.5, rules=[seeded])

        result = svc.remember(
            profile_id=_PROFILE,
            text=self.TEXT,
            rules=[RecallRule(kind="exclude_entities", value=["b"], ttl_turns=5, scope="profile")],
        )

        assert result == {"outcome": "reinforced", "chunk_id": "drift-rules"}
        expected = {(("a",), "session"), (("b",), "profile")}
        merged = stores.vector.get_chunk("drift-rules")
        assert {(tuple(rule["value"]), rule["scope"]) for rule in merged.rules} == expected

        again = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert again == {"outcome": "reinforced", "chunk_id": "drift-rules"}
        kept = stores.vector.get_chunk("drift-rules")
        assert {(tuple(rule["value"]), rule["scope"]) for rule in kept.rules} == expected

    def test_band_identical_branch_still_reinforces_when_the_lookup_misses(
        self, service, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write landing between the exact lookup and the probe is still
        reinforced by the band branch, with the same persistence: rebound weight
        in the vector row and in the score store."""
        svc, stores, _config = service
        _seed_chunk(stores, "band-same", self.TEXT, dense=_dense(self.TEXT), decay_weight=0.5)
        monkeypatch.setattr(stores.vector, "find_exact_text", lambda profile_id, text: None)

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "band-same"}
        stored = stores.vector.get_chunk("band-same")
        assert stored.decay_weight == pytest.approx(0.6)
        assert stored.text == self.TEXT
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stores.scores.get_many(["band-same"])["band-same"].decay_weight == pytest.approx(0.6)
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == ["band-same"]

    def test_self_conflicting_exact_repin_flags_needs_reconcile(self, service) -> None:
        """The exact branch runs the conflict verdict before reinforcing: a
        stored statement that contradicts itself is flagged, its text stands,
        and the branch stamps no score row."""
        svc, stores, _config = service
        text = "AtlasDb prefers pnpm but the team switched to npm for package management"
        assert NearDuplicateChecker().check(text, text) is ConsistencyVerdict.CONFLICT
        _seed_chunk(
            stores,
            "drift-conflict",
            text,
            dense=_blend(text, self.FILLER, cosine=self.DRIFT),
            decay_weight=0.5,
        )
        stores.scores.delete_scores(["drift-conflict"])

        result = svc.remember(profile_id=_PROFILE, text=text)

        assert result == {"outcome": "needs_reconcile", "chunk_id": "drift-conflict"}
        stored = stores.vector.get_chunk("drift-conflict")
        assert stored.text == text
        assert stored.needs_reconcile is True
        assert [event.action for event in stored.provenance.history] == ["created"]
        assert stores.scores.get_many(["drift-conflict"]) == {}
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == ["drift-conflict"]

    @pytest.mark.parametrize("variant", [TEXT.lower(), TEXT + " "])
    def test_case_and_space_variants_of_the_stored_text_never_hit_the_exact_path(
        self, service, variant: str
    ) -> None:
        """Exact identity is raw equality: a case or trailing-space variant is a
        revised wording that supersedes in place, never an exact re-pin."""
        svc, stores, _config = service
        _seed_chunk(stores, "stored-pin", self.TEXT, dense=_dense(variant))

        result = svc.remember(profile_id=_PROFILE, text=variant)

        assert result == {"outcome": "superseded", "chunk_id": "stored-pin"}
        stored = stores.vector.get_chunk("stored-pin")
        assert stored.text == variant
        assert [event.action for event in stored.provenance.history] == ["created", "superseded"]
        assert [_chunk.chunk_id for _chunk in _rows(stores)] == ["stored-pin"]

    def test_exact_repin_still_invalidates_the_residue_cache(
        self, service, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exact re-pin is a write: the warmed residue block is dropped and
        the next explicit recall rescans."""
        svc, stores, _config = service
        self._seed_drifted(stores, "dead-drift", decay_weight=0.05)
        original_list_chunks = stores.vector.list_chunks
        scans = {"count": 0}

        def counting_list_chunks(*args: Any, **kwargs: Any):
            page = kwargs.get("page", args[1] if len(args) > 1 else None)
            if page is not None and getattr(page, "limit", None) == _RESIDUE_SCAN_LIMIT:
                scans["count"] += 1
            return original_list_chunks(*args, **kwargs)

        monkeypatch.setattr(stores.vector, "list_chunks", counting_list_chunks)
        svc.recall(profile_id=_PROFILE, query=self.FILLER)
        warm = svc.recall(profile_id=_PROFILE, query=self.FILLER)
        assert warm["memory"]["index_residue"]["cached"] is True
        before = scans["count"]

        result = svc.remember(profile_id=_PROFILE, text=self.TEXT)

        assert result == {"outcome": "reinforced", "chunk_id": "dead-drift"}
        after = svc.recall(profile_id=_PROFILE, query=self.FILLER)
        assert after["memory"]["index_residue"]["cached"] is False
        assert scans["count"] > before


# ---------------------------------------------------------------- index residue


class TestIndexResidue:
    """design/09 §3.6: dead-zone pins stay reachable as one-line residues."""

    DEAD_PIN = "AtlasDb ships the audit bundle every Friday"
    QUERY = "what is the current status of AtlasDb"

    def test_dead_zone_pin_renders_a_residue_line_on_explicit_recall(self, service) -> None:
        svc, stores, _config = service
        _seed_chunk(stores, "dead", self.DEAD_PIN, dense=_dense(self.DEAD_PIN), decay_weight=0.05)

        result = svc.recall(profile_id=_PROFILE, query=self.QUERY)

        block = result["memory"]["index_residue"]
        assert block["window_truncated"] is False  # one row, scan window far from full
        residue = block["rows"]
        assert len(residue) == 1
        row = residue[0]
        assert row["chunk_id"] == "dead"
        assert row["head"].startswith(self.DEAD_PIN[:20])
        assert self.DEAD_PIN.startswith(row["head"])
        assert "[pin residue" in row["line"]
        assert row["date"][:4] == "2023"  # ingested_at rendered as ISO date
        # the dead pin itself is never a served entry
        assert all(entry["id"] != "dead" for entry in result["memory"]["entries"])

    def test_healthy_pin_produces_no_residue(self, service) -> None:
        svc, stores, _config = service
        _seed_chunk(stores, "alive", self.DEAD_PIN, dense=_dense(self.DEAD_PIN), decay_weight=0.9)

        result = svc.recall(profile_id=_PROFILE, query=self.QUERY)

        block = result["memory"]["index_residue"]
        assert block["rows"] == []
        assert block["window_truncated"] is False

    def test_scan_window_beyond_the_limit_is_honestly_marked_truncated(
        self, service, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The residue scan is bounded (newest _RESIDUE_SCAN_LIMIT rows); when
        the profile holds more chunks than the window covered, the block says so
        instead of silently dropping older dead pins (window_truncated
        precedent)."""
        svc, stores, _config = service
        monkeypatch.setattr("mnemoseed_local.daemon.memory._RESIDUE_SCAN_LIMIT", 2)
        _seed_chunk(stores, "dead", self.DEAD_PIN, dense=_dense(self.DEAD_PIN), decay_weight=0.05)
        _seed_chunk(stores, "alive", "another pin entirely", dense=_dense("another pin entirely"))
        _seed_chunk(
            stores,
            "plain",
            "a plain capture chunk",
            dense=_dense("a plain capture chunk"),
            source="capture.session",
        )

        result = svc.recall(profile_id=_PROFILE, query=self.QUERY)

        block = result["memory"]["index_residue"]
        assert block["window_truncated"] is True
        assert [row["chunk_id"] for row in block["rows"]] == ["dead"]

    def test_t2_auto_injection_never_carries_residue(self, service) -> None:
        """Auto-injection stays exactly as today: the focal scan payload has no
        residue field and none of its item texts carry the residue marker."""
        svc, stores, _config = service
        session = "sess-t2"
        _seed_chunk(stores, "dead", self.DEAD_PIN, dense=_dense(self.DEAD_PIN), decay_weight=0.05)

        svc.note_user_prompt(_PROFILE, session, self.QUERY)
        pull = svc.recall_pending(_PROFILE, session, [])

        assert "index_residue" not in pull
        assert all("[pin residue" not in item["text"] for item in pull["items"])


# ------------------------------------------------- rescue -> normal reinforcement


class TestExplicitSurfaceReboundPath:
    def test_explicit_recall_serves_low_decay_pin_unflagged_and_rebounds(self, service) -> None:
        """On the explicit recall surface the rescue band is vacuous: a
        low-decay pin enters as a normal candidate (no rescued flag) when the
        query matches, and the explicit hit rebounds by +0.1."""
        svc, stores, _config = service
        text = "AtlasDb keeps the staging cluster warm overnight"
        _seed_chunk(
            stores,
            "aged-pin",
            text,
            dense=_dense(text),
            decay_weight=0.3,
            entities=("AtlasDb",),
        )

        result = svc.recall(profile_id=_PROFILE, query=text)
        svc._flush_reinforcement()

        entries = result["memory"]["entries"]
        served = [entry for entry in entries if entry["id"] == "aged-pin"]
        assert len(served) == 1
        assert "rescued" not in served[0]["flags"]
        stored = stores.vector.get_chunk("aged-pin")
        assert stored.decay_weight == pytest.approx(0.4)
        assert stored.last_reinforced is not None
        assert stored.last_reinforced > 1_700_000_000.0
