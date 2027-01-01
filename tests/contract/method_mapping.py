"""Canonical appendix B method -> contract test mapping (prd-08 FR-8.5 / AC-3).

One entry per protocol method; ``test_contract_coverage`` introspects the port
Protocols and hard-fails on any method that has no contract test (or any mapped
name that is not a protocol method). The same table produces the checked-in
REPORT-method-mapping.md artifact.
"""

from __future__ import annotations

PORT_ORDER: tuple[str, ...] = ("VectorStore", "GraphStore", "MetaStore", "Embedder")

# Every value is "test_module.py::test_function" in this directory.
COVERAGE: dict[str, dict[str, str]] = {
    "VectorStore": {
        "capabilities": "test_contract_vector.py::test_capabilities",
        "upsert_chunk": "test_contract_vector.py::test_upsert_get_roundtrip",
        "get_chunk": "test_contract_vector.py::test_upsert_get_roundtrip",
        "find_exact_text": (
            "test_contract_vector.py::test_find_exact_text_profile_scoped_exact_and_deterministic"
        ),
        "delete_chunk": "test_contract_vector.py::test_delete_chunk",
        "search": "test_contract_vector.py::test_search_profile_isolation_and_metadata_filters",
        "near_duplicate": "test_contract_vector.py::test_near_duplicate_thresholds",
        "near_duplicate_ranked": "test_contract_vector.py::test_near_duplicate_ranked_thresholds",
        "upsert_chunks": "test_contract_vector.py::test_upsert_chunks_bulk",
        "snapshot_read": "test_contract_vector.py::test_snapshot_read_consistent_set",
        "mark_consolidated": "test_contract_vector.py::test_mark_consolidated",
        "purge_range": "test_contract_vector.py::test_purge_range_disjoint_safe",
        "update_weights": "test_contract_vector.py::test_update_weights_refuses_a_row_without_score_columns",
        "update_chunk_state": "test_contract_vector.py::test_update_chunk_state_usage_counts",
        "list_chunks": "test_contract_vector.py::test_list_chunks_filter_pagination",
        "get_dense": "test_contract_vector.py::test_get_dense_batch_projection",
        "distinct_profile_ids": "test_contract_vector.py::test_distinct_profile_ids",
    },
    "GraphStore": {
        "capabilities": "test_contract_graph.py::test_capabilities",
        "upsert_node": "test_contract_graph.py::test_upsert_get_roundtrip",
        "get_node": "test_contract_graph.py::test_upsert_get_roundtrip",
        "list_nodes": "test_contract_graph.py::test_list_nodes_filter_pagination",
        "add_edge": "test_contract_graph.py::test_add_edge_weight_overwrite",
        "bump_cooccurrence": "test_contract_graph.py::test_bump_cooccurrence_symmetric_and_increments",
        "traverse": "test_contract_graph.py::test_traverse_profile_scoped",
        "find_same_predicate": "test_contract_graph.py::test_find_same_predicate",
        "set_flags": "test_contract_graph.py::test_set_and_clear_flags",
        "clear_flags": "test_contract_graph.py::test_set_and_clear_flags",
        "set_read_conflict": "test_contract_graph.py::test_read_conflict_sets_reciprocal_pointers",
        "clear_read_conflict": "test_contract_graph.py::test_clear_read_conflict_clears_single_side",
        "apply_reconciliation": (
            "test_reconcile_application.py::"
            + "test_same_nomination_sequential_replay_n_times_is_exactly_once"
        ),
        "get_reconciliation_receipt": (
            "test_contract_reconciliation.py::test_receipt_read_is_profile_scoped_and_read_only"
        ),
        "pending_reconciliation_audits": (
            "test_reconcile_application.py::test_receipt_commit_before_audit_repairs_once"
        ),
        "mark_reconciliation_audit_delivered": (
            "test_reconcile_application.py::test_receipt_commit_before_audit_repairs_once"
        ),
        "count_reconciliation_receipts": (
            "test_contract_reconciliation.py::test_reconcile_counts_are_cumulative_and_profile_scoped"
        ),
        "invalidate": "test_contract_graph.py::test_invalidate_closes_current_revision",
        "supersede_link": "test_contract_graph.py::test_supersede_link_closes_and_links_in_one_transaction",
        "append_version": "test_contract_graph.py::test_append_version_supersedes_previous",
        "versions": "test_contract_graph.py::test_versions_chain",
        "diff": "test_contract_graph.py::test_diff_reports_payload_change",
        "timeline": "test_contract_graph.py::test_timeline_replays_versions",
        "as_of": "test_contract_graph.py::test_as_of_bi_temporal_replay",
        "batch_update_weights": "test_contract_graph.py::test_batch_update_weights",
        "query_intentions": "test_contract_graph.py::test_query_intentions_status_and_due",
        "tombstone": "test_contract_graph.py::test_tombstone_tombstoned_node_via_port",
        "list_edges": "test_contract_graph.py::test_list_edges_kinds_filters_and_stable_pagination",
    },
    "MetaStore": {
        "capabilities": "test_contract_meta.py::test_capabilities",
        "pool_add": "test_contract_meta.py::test_pool_add_state_advance_watermark",
        "pool_state": "test_contract_meta.py::test_pool_add_state_advance_watermark",
        "pool_credit": "test_contract_meta.py::test_pool_credit_upserts_row",
        "pool_drain": "test_contract_meta.py::test_pool_drain_files_the_lifetime_ledger",
        "pool_states": "test_contract_meta.py::test_pool_states_returns_all_rows",
        "advance_watermark": "test_contract_meta.py::test_pool_watermark_gap_raises",
        "upsert_profile": "test_contract_meta.py::test_profile_crud_and_token_cascade",
        "create_profile": "test_contract_meta.py::test_create_profile_is_insert_only",
        "get_profile": "test_contract_meta.py::test_profile_crud_and_token_cascade",
        "delete_profile": "test_contract_meta.py::test_profile_crud_and_token_cascade",
        "list_profiles": "test_contract_meta.py::test_profile_crud_and_token_cascade",
        "archive_profile": "test_contract_meta.py::test_profile_archive_flag",
        "issue_token": "test_contract_meta.py::test_issue_token_and_revoke",
        "revoke_token": "test_contract_meta.py::test_issue_token_and_revoke",
        "get_config": "test_contract_meta.py::test_config_versioned_get_set_rollback",
        "set_config": "test_contract_meta.py::test_config_versioned_get_set_rollback",
        "rollback_config": "test_contract_meta.py::test_config_versioned_get_set_rollback",
        "audit_append": "test_contract_meta.py::test_audit_append_and_query",
        "audit_query": "test_contract_meta.py::test_audit_append_and_query",
        "count_reconciliation_deferred": (
            "test_contract_reconciliation.py::test_reconcile_counts_are_cumulative_and_profile_scoped"
        ),
        "record_dream_run": "test_contract_meta.py::test_dream_runs_roundtrip",
        "list_dream_runs": "test_contract_meta.py::test_dream_runs_roundtrip",
        "update_dream_run_model": "test_contract_meta.py::test_dream_run_model_update_records_resolved_model",
        "finish_dream_run": "test_contract_meta.py::test_dream_run_finish_completes_the_row",
        "add_token_usage": "test_contract_meta.py::test_dream_token_ledger_atomic_increment",
        "token_usage": "test_contract_meta.py::test_dream_token_ledger_atomic_increment",
        "schema_version": "test_contract_meta.py::test_schema_version_and_migrate_forward_only",
        "migrate": "test_contract_meta.py::test_schema_version_and_migrate_forward_only",
        # error-event ledger (E1 error-experience pipeline, PRD-B2.13)
        "append_error_event": "test_contract_meta.py::test_error_event_append_and_query_profile_scoped",
        "query_error_events": "test_contract_meta.py::test_error_event_append_and_query_profile_scoped",
        # consumption ledger (append-only evidence instrumentation)
        "append_consumption_event": "test_consumption_instrument.py::test_duplicate_append_is_idempotent",
        "query_consumption_events": "test_consumption_instrument.py::test_duplicate_append_is_idempotent",
        # reconcile nomination (S-A: atomic carrier + NODE rows)
        "query_reconciliation_nominations": (
            "test_contract_reconciliation.py::test_nomination_snapshot_cursor_and_exact_evidence"
        ),
        "read_reconciliation_evidence": (
            "test_contract_reconciliation.py::test_nomination_snapshot_cursor_and_exact_evidence"
        ),
        "reserve_attempt": "test_contract_reconciliation.py::test_reservation_replay_restart_and_budget",
        "list_reconciliation_attempts": (
            "test_contract_reconciliation.py::test_reservation_replay_restart_and_budget"
        ),
        "append_reconcile_nomination": (
            "test_contract_meta.py::test_append_reconcile_nomination_atomic_carrier_and_rows"
        ),
        # identity chain (issue #14): owner account + hashed bearer secrets
        "create_user": "test_contract_meta.py::test_users_crud_and_password_rotation",
        "create_owner": "test_contract_meta.py::test_create_owner_atomic_and_conflict",
        "get_user_by_username": "test_contract_meta.py::test_users_crud_and_password_rotation",
        "list_users": "test_contract_meta.py::test_users_crud_and_password_rotation",
        "count_users": "test_contract_meta.py::test_users_crud_and_password_rotation",
        "update_user_password": "test_contract_meta.py::test_users_crud_and_password_rotation",
        "authenticate_token": "test_contract_meta.py::test_token_secret_hashed_at_rest_and_authenticates",
        # durable ingest queue
        "ingest_record": "test_ingest_queue.py::test_record_persists_envelope_and_advances_seen_together",
        "ingest_seen": "test_ingest_queue.py::test_seen_and_applied_are_independent_watermarks",
        "ingest_watermarks": "test_ingest_queue.py::test_seen_and_applied_are_independent_watermarks",
        "ingest_pending": "test_ingest_queue.py::test_applied_rows_are_skipped_by_pending",
        "ingest_apply": "test_ingest_queue.py::test_apply_writes_marker_and_pool_credit_in_one_transaction",
        "ingest_prune": "test_ingest_queue.py::test_prune_bounds_terminal_rows_but_keeps_watermarks",
    },
    "Embedder": {
        "capabilities": "test_contract_embed.py::test_capabilities",
        "embed": "test_contract_embed.py::test_embed_dense_deterministic_and_normalized",
        "embed_batch": "test_contract_embed.py::test_embed_batch_preserves_order_and_matches_single",
    },
}

# Appendix B reference method counts (prd-08 appendix B.1..B.4). MetaStore
# grew to 29 with the issue-#14 identity chain surface (create/get/list/count/
# update_password user + authenticate_token over hashed bearer digests) and to
# 30 with create_owner (the atomic single-transaction owner setup), and to 31
# with archive_profile (PRD-07 FR-7.3 console profile archive), and to 32 with
# update_dream_run_model (F2 per-run model pinning recorded on dream_runs), and
# to 33 with finish_dream_run (the dream log surface: finish time + metered
# tokens recorded at merge commit, 2026-08-17), and to 34 with pool_drain (the
# atomic fire-time gauge->ledger drain on the score pool), and to 35 with
# create_profile (the insert-only duplicate guard behind POST /api/v1/profiles).
# VectorStore grew to 15 with distinct_profile_ids (observational captured-
# namespace enumeration behind the doctor's unknown-profile check) and to 16
# with get_dense (Atlas CHUNKS-ONLY PCA dense projection), and to 17 with
# find_exact_text (exact raw text identity on the capture write path).
# GraphStore grew to 23 with set_read_conflict + clear_read_conflict (read-side
# reversible evidence pointer backing the read-conflict annotation), and to 26
# with atomic reconciliation apply plus pending/mark audit-outbox repair.
# MetaStore grew to 37 with the E1 error-event ledger surface
# (append_error_event + query_error_events: the signal-agnostic write seam and
# profile-scoped paginated read backing PRD-B2.13 E1), and to 38 with
# append_reconcile_nomination (S-A: the atomic nomination carrier
# write — one transaction, carrier + two NODE ledger rows, typed dedup), and to
# 51 with the append-only consumption-evidence ledger write and read seams.
EXPECTED_METHOD_COUNTS: dict[str, int] = {
    "VectorStore": 17,
    "GraphStore": 28,
    "MetaStore": 51,
    "Embedder": 3,
}
