# Method -> contract test mapping (prd-08 FR-8.5 / AC-3)

Generated automatically by `tests/contract/test_contract_coverage.py`. Every
public method of the four storage Protocols has at least one contract test
that runs against the embedded driver family.

Driver family covered by the `stack` fixture:

- embedded: lancedb_embedded + sqlite_graph + sqlite_meta + synthetic embedder

## VectorStore (17 methods)

| Method | Contract test |
|---|---|
| capabilities | `test_contract_vector.py::test_capabilities` |
| delete_chunk | `test_contract_vector.py::test_delete_chunk` |
| distinct_profile_ids | `test_contract_vector.py::test_distinct_profile_ids` |
| find_exact_text | `test_contract_vector.py::test_find_exact_text_profile_scoped_exact_and_deterministic` |
| get_chunk | `test_contract_vector.py::test_upsert_get_roundtrip` |
| get_dense | `test_contract_vector.py::test_get_dense_batch_projection` |
| list_chunks | `test_contract_vector.py::test_list_chunks_filter_pagination` |
| mark_consolidated | `test_contract_vector.py::test_mark_consolidated` |
| near_duplicate | `test_contract_vector.py::test_near_duplicate_thresholds` |
| near_duplicate_ranked | `test_contract_vector.py::test_near_duplicate_ranked_thresholds` |
| purge_range | `test_contract_vector.py::test_purge_range_disjoint_safe` |
| search | `test_contract_vector.py::test_search_profile_isolation_and_metadata_filters` |
| snapshot_read | `test_contract_vector.py::test_snapshot_read_consistent_set` |
| update_chunk_state | `test_contract_vector.py::test_update_chunk_state_usage_counts` |
| update_weights | `test_contract_vector.py::test_update_weights_refuses_a_row_without_score_columns` |
| upsert_chunk | `test_contract_vector.py::test_upsert_get_roundtrip` |
| upsert_chunks | `test_contract_vector.py::test_upsert_chunks_bulk` |

## GraphStore (28 methods)

| Method | Contract test |
|---|---|
| add_edge | `test_contract_graph.py::test_add_edge_weight_overwrite` |
| append_version | `test_contract_graph.py::test_append_version_supersedes_previous` |
| apply_reconciliation | `test_reconcile_application.py::test_same_nomination_sequential_replay_n_times_is_exactly_once` |
| as_of | `test_contract_graph.py::test_as_of_bi_temporal_replay` |
| batch_update_weights | `test_contract_graph.py::test_batch_update_weights` |
| bump_cooccurrence | `test_contract_graph.py::test_bump_cooccurrence_symmetric_and_increments` |
| capabilities | `test_contract_graph.py::test_capabilities` |
| clear_flags | `test_contract_graph.py::test_set_and_clear_flags` |
| clear_read_conflict | `test_contract_graph.py::test_clear_read_conflict_clears_single_side` |
| count_reconciliation_receipts | `test_contract_reconciliation.py::test_reconcile_counts_are_cumulative_and_profile_scoped` |
| diff | `test_contract_graph.py::test_diff_reports_payload_change` |
| find_same_predicate | `test_contract_graph.py::test_find_same_predicate` |
| get_node | `test_contract_graph.py::test_upsert_get_roundtrip` |
| get_reconciliation_receipt | `test_contract_reconciliation.py::test_receipt_read_is_profile_scoped_and_read_only` |
| invalidate | `test_contract_graph.py::test_invalidate_closes_current_revision` |
| list_edges | `test_contract_graph.py::test_list_edges_kinds_filters_and_stable_pagination` |
| list_nodes | `test_contract_graph.py::test_list_nodes_filter_pagination` |
| mark_reconciliation_audit_delivered | `test_reconcile_application.py::test_receipt_commit_before_audit_repairs_once` |
| pending_reconciliation_audits | `test_reconcile_application.py::test_receipt_commit_before_audit_repairs_once` |
| query_intentions | `test_contract_graph.py::test_query_intentions_status_and_due` |
| set_flags | `test_contract_graph.py::test_set_and_clear_flags` |
| set_read_conflict | `test_contract_graph.py::test_read_conflict_sets_reciprocal_pointers` |
| supersede_link | `test_contract_graph.py::test_supersede_link_closes_and_links_in_one_transaction` |
| timeline | `test_contract_graph.py::test_timeline_replays_versions` |
| tombstone | `test_contract_graph.py::test_tombstone_tombstoned_node_via_port` |
| traverse | `test_contract_graph.py::test_traverse_profile_scoped` |
| upsert_node | `test_contract_graph.py::test_upsert_get_roundtrip` |
| versions | `test_contract_graph.py::test_versions_chain` |

## MetaStore (51 methods)

| Method | Contract test |
|---|---|
| add_token_usage | `test_contract_meta.py::test_dream_token_ledger_atomic_increment` |
| advance_watermark | `test_contract_meta.py::test_pool_watermark_gap_raises` |
| append_consumption_event | `test_consumption_instrument.py::test_duplicate_append_is_idempotent` |
| append_error_event | `test_contract_meta.py::test_error_event_append_and_query_profile_scoped` |
| append_reconcile_nomination | `test_contract_meta.py::test_append_reconcile_nomination_atomic_carrier_and_rows` |
| archive_profile | `test_contract_meta.py::test_profile_archive_flag` |
| audit_append | `test_contract_meta.py::test_audit_append_and_query` |
| audit_query | `test_contract_meta.py::test_audit_append_and_query` |
| authenticate_token | `test_contract_meta.py::test_token_secret_hashed_at_rest_and_authenticates` |
| capabilities | `test_contract_meta.py::test_capabilities` |
| count_reconciliation_deferred | `test_contract_reconciliation.py::test_reconcile_counts_are_cumulative_and_profile_scoped` |
| count_users | `test_contract_meta.py::test_users_crud_and_password_rotation` |
| create_owner | `test_contract_meta.py::test_create_owner_atomic_and_conflict` |
| create_profile | `test_contract_meta.py::test_create_profile_is_insert_only` |
| create_user | `test_contract_meta.py::test_users_crud_and_password_rotation` |
| delete_profile | `test_contract_meta.py::test_profile_crud_and_token_cascade` |
| finish_dream_run | `test_contract_meta.py::test_dream_run_finish_completes_the_row` |
| get_config | `test_contract_meta.py::test_config_versioned_get_set_rollback` |
| get_profile | `test_contract_meta.py::test_profile_crud_and_token_cascade` |
| get_user_by_username | `test_contract_meta.py::test_users_crud_and_password_rotation` |
| ingest_apply | `test_ingest_queue.py::test_apply_writes_marker_and_pool_credit_in_one_transaction` |
| ingest_pending | `test_ingest_queue.py::test_applied_rows_are_skipped_by_pending` |
| ingest_prune | `test_ingest_queue.py::test_prune_bounds_terminal_rows_but_keeps_watermarks` |
| ingest_record | `test_ingest_queue.py::test_record_persists_envelope_and_advances_seen_together` |
| ingest_seen | `test_ingest_queue.py::test_seen_and_applied_are_independent_watermarks` |
| ingest_watermarks | `test_ingest_queue.py::test_seen_and_applied_are_independent_watermarks` |
| issue_token | `test_contract_meta.py::test_issue_token_and_revoke` |
| list_dream_runs | `test_contract_meta.py::test_dream_runs_roundtrip` |
| list_profiles | `test_contract_meta.py::test_profile_crud_and_token_cascade` |
| list_reconciliation_attempts | `test_contract_reconciliation.py::test_reservation_replay_restart_and_budget` |
| list_users | `test_contract_meta.py::test_users_crud_and_password_rotation` |
| migrate | `test_contract_meta.py::test_schema_version_and_migrate_forward_only` |
| pool_add | `test_contract_meta.py::test_pool_add_state_advance_watermark` |
| pool_credit | `test_contract_meta.py::test_pool_credit_upserts_row` |
| pool_drain | `test_contract_meta.py::test_pool_drain_files_the_lifetime_ledger` |
| pool_state | `test_contract_meta.py::test_pool_add_state_advance_watermark` |
| pool_states | `test_contract_meta.py::test_pool_states_returns_all_rows` |
| query_consumption_events | `test_consumption_instrument.py::test_duplicate_append_is_idempotent` |
| query_error_events | `test_contract_meta.py::test_error_event_append_and_query_profile_scoped` |
| query_reconciliation_nominations | `test_contract_reconciliation.py::test_nomination_snapshot_cursor_and_exact_evidence` |
| read_reconciliation_evidence | `test_contract_reconciliation.py::test_nomination_snapshot_cursor_and_exact_evidence` |
| record_dream_run | `test_contract_meta.py::test_dream_runs_roundtrip` |
| reserve_attempt | `test_contract_reconciliation.py::test_reservation_replay_restart_and_budget` |
| revoke_token | `test_contract_meta.py::test_issue_token_and_revoke` |
| rollback_config | `test_contract_meta.py::test_config_versioned_get_set_rollback` |
| schema_version | `test_contract_meta.py::test_schema_version_and_migrate_forward_only` |
| set_config | `test_contract_meta.py::test_config_versioned_get_set_rollback` |
| token_usage | `test_contract_meta.py::test_dream_token_ledger_atomic_increment` |
| update_dream_run_model | `test_contract_meta.py::test_dream_run_model_update_records_resolved_model` |
| update_user_password | `test_contract_meta.py::test_users_crud_and_password_rotation` |
| upsert_profile | `test_contract_meta.py::test_profile_crud_and_token_cascade` |

## Embedder (3 methods)

| Method | Contract test |
|---|---|
| capabilities | `test_contract_embed.py::test_capabilities` |
| embed | `test_contract_embed.py::test_embed_dense_deterministic_and_normalized` |
| embed_batch | `test_contract_embed.py::test_embed_batch_preserves_order_and_matches_single` |
