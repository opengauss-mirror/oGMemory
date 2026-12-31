# Node reranking and passage selection in Compose

[Architecture](README.md) · [Configuration and troubleshooting](../integrations/backends/decision-models.md) · [中文](decision-retrieval_zh.md)

A memory can contain a meeting date, attendees and an unrelated agenda. For “When was the meeting rescheduled?”, **reranking** changes the position of that memory in the candidate set. **Passage selection** limits which spans of its text can contribute evidence. Both stages are optional. The native evidence selector and context budget determine what reaches the answer model.

## Data flow

```mermaid
flowchart TD
    A["Native working set after authorized reads"] --> B{"Reranking enabled and eligible?"}
    B -->|Yes| C["Score nodes and update the set on success"]
    B -->|No| D{"Selection enabled and supported?"}
    C --> D
    D -->|Yes| E["Split and score current text to derive allowed spans"]
    D -->|No| F["Native evidence selection and budget trimming"]
    E --> F
    F --> G["Assemble Compose context"]
```

[Compose](../../server/memory_service.py) first reads the text the caller can access. Both stages use the existing retrieval window. If reranking is off or falls back, passage selection can still process the native working set. Extraction tool selection has a separate switch.

## Node reranking

The [reranker](../../retrieval/decision_reranker.py) excludes code hits and skips requests with fewer than two eligible candidates. Generic Jev-compatible models reorder candidates in one request. The following rules apply to `jev-1.14.0` and `typesafe-ai/jev-1.14.0`.

1. Fixed-capacity reranking skips SQL graph retrieval, vector-free mode, lexical-only hybrid retrieval and queries with no vector. Only authorized ordinary memories and summaries with nonblank bodies qualify. Skills, graph neighbors and scene expansions are excluded.
2. Each batch shares the query. An independent Noul question scores each candidate using its title and body. Authorized `when` and `who` values use one line of up to 256 characters each. A body can use at most 8,192 UTF-8 bytes. If it exceeds that limit or cannot fit the request, keep at least one character at each end and count the `\n...\n` separator against the limit. The reranker checks all candidates before sending. Invalid encoding or a minimal excerpt that cannot fit triggers fallback without a request. This check covers reranking inputs only. Encoding or HTTP serialization failures elsewhere in Compose remain possible.
3. [Request capacity](../../retrieval/decision_capacity.py) determines batch size. Each batch sends one request. Candidate IDs stay unique across batches. Once every batch succeeds, a stable descending sort keeps scores ≥ 0.35 and at least the top three scored candidates, or all if fewer. Unscored entries retain their relative order. Native scores stay intact.

Authorized `when` and `who` replace stale index values, including deletions. A deleted time stays out of rendered headings even with reranking disabled.

## Passage selection

The [Compose adapter](../../retrieval/passage_compaction.py) derives allowed ranges once per working set. It scores the original text independently even when the reranking payload was truncated. A node retained by the top-three rule can lose every passage.

- **Scope.** Skip code and blank text. Skills prefer the overview. Other items prefer content and can fall back to the overview. Graph neighbors already present can participate. Later graph supplements receive no extra scoring pass. Overlapping message groups follow a separate path.
- **Units.** The [scoring document](../../retrieval/decision_documents.py) carries title, time and participant cues. Bodies of up to 600 UTF-8 bytes form one unit. Longer bodies are [split along Markdown structure](../../retrieval/decision_units.py) with character offsets into the original. During splitting, a heading with body units under it usually provides scoring context without receiving its own score. A heading without such units can be scored independently.
- **Batches.** The [batch builder](../../retrieval/decision_batches.py) gives current units priority over previously selected background. Encoded background is limited to 8,192 bytes and shrinks as needed. Each request checks target and background sources against this operation’s input snapshots. Questions cover direct answers and supporting clues such as dates, locations and referents.
- **Delivery.** The [passage scorer](../../retrieval/decision_passages.py) keeps units scoring ≥ 0.35 with no minimum count. The [native selector](../../retrieval/evidence_selector.py) may still trim or omit selected text to meet its budget.

| Result | Available evidence |
|---|---|
| All selected, skipped or no scorable units | The native path receives the original input without range constraints and may include contextual headings. |
| Some selected | Only selected spans in source order, including independently selected headings. Trimming and expansion stay within those spans. The selector does not add back contextual headings, separators or link definitions. |
| None selected | Empty ranges. The node stays in the working set but contributes neither body nor locator header. |

For example, scores of 0.91, 0.65, 0.29 and 0.12 retain the first three nodes. If the third node's only passage scores 0.22, it contributes no text. This is a successful selection with an empty result for that node.

## Failure boundaries

| Event | Behavior |
|---|---|
| Ordinary error in any reranking batch | Restore the entire input order and check passage eligibility independently |
| Rate limit, ordinary timeout, invalid response or a unit that cannot fit during selection | Discard all passage scores for this round. Keep the current node order without range restrictions. |
| Operation deadline or usage persistence failure | Propagate the error to the caller |

Selection batches share a stage timeout. The enclosing operation deadline still applies. Each actual call is metered separately. Native delivery handles skipped stages, fallback and full selection. Graph supplementation, budgeting and topic consumption keep their native rules.

[Compose tests](../../tests/unit/server/test_compose_passage_selection.py) cover authorization changes, truncated reranking payloads, batch failure, graph supplements and budget trimming.
