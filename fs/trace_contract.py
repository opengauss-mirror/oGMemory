"""Maintenance admission for the shared lifecycle trace operations."""

TRACE_RUNTIME_WRITES = frozenset({
    'claim_skill_candidates', 'claim_skill_evidence', 'enqueue_skill_candidate_from_trace',
    'finalize_session', 'insert', 'mark_skill_assessed', 'mark_skill_terminal',
    'reject_skill_candidate', 'release_cancelled_skill_candidate',
    'release_cancelled_skill_evidence', 'release_unstaged_skill_evidence', 'renew_skill_leases',
    'reset_stale_skill_publication', 'retry_skill_candidate', 'retry_skill_evidence',
    'save_skill_compaction_checkpoint', 'stage_skill_publication'
})

TRACE_READ_METHODS = frozenset({
    'count_skill_distinct_sessions', 'count_skill_example_distinct_sessions',
    'count_skill_work_accounts', 'find_event', 'list_pending_skill_accounts', 'list_ready_skill_capabilities',
    'list_skill_candidates', 'read_skill_trace_event_page', 'dreaming_trace_is_visible'
})


def iter_skill_trace_pages(store, *, account_id, evidence_uri, limit=128):
    """Yield sealed trace pages in ordinal order through the store's public page API."""
    cursor = 0
    while True:
        page = store.read_skill_trace_event_page(
            account_id=account_id, evidence_uri=evidence_uri, after_ordinal=cursor, limit=limit,
        )
        if not page["done"] and page["next_ordinal"] <= cursor:
            raise ValueError("trace paging did not advance")
        yield page
        if page["done"]:
            return
        cursor = page["next_ordinal"]
