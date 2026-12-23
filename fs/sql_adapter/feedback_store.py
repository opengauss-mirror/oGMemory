"""SQL feedback log, atomic Outbox registration and reversible utility projections."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from uuid import uuid4

from core.agent_visibility import agent_readers, shared_agent_ids
from core.errors import AccessDeniedError
from core.feedback import (
    Assessment,
    CallItemKey,
    DeliveryItem,
    FeedbackAuthorizationPending,
    FirstAttempt,
    RetrievalManifest,
    TaskBinding,
    TaskEnd,
    UsageReceipt,
    access_scope,
    active_assessments,
    chain_heads,
    complete_task_end,
    contributions,
    digest,
    exposure_groups,
    feedback_owners,
    feedback_scope,
    first_calls,
    is_task_result,
    outcome_proof,
    project,
    resolve_task_end,
    task_evidence,
    timestamp,
    validate_fragment,
)
from core.feedback_utility import family_key
from core.models import OutboxEvent, RequestContext
from core.tenant_scope import current_tenant_scope
from fs.sql_adapter.driver import decode_json_value
from fs.sql_adapter.pool import PoolAdapterMixin
from fs.sql_adapter.schema import ensure_schema
from retrieval.identity import canonical_uri

logger = logging.getLogger(__name__)


def _scope(ctx):
    return dict(
        account_id=ctx.account_id,
        owner_space=ctx.user_space_name(),
        agent_id=ctx.agent_id,
        scope_id=feedback_scope(ctx),
    )


def _authorize_account_user(ctx):
    active = current_tenant_scope()
    if active and active.account_id != ctx.account_id:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated database account")
    if active and active.scope_mode == "strict" and active.user_id != ctx.user_id:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated database scope")
    if not ctx.account_id or not ctx.user_id:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated scope")
    return active


def _bind(ctx, data):
    active = _authorize_account_user(ctx)
    if (
        active
        and active.scope_mode == "strict"
        and (
            (active.agent_id and active.agent_id != ctx.agent_id)
            or not feedback_owners(ctx).issubset(active.owner_spaces)
        )
    ):
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated database scope")
    scope = _scope(ctx)
    if not ctx.agent_id or any(data.get(k, v) != v for k, v in scope.items()):
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated scope")
    return data | scope


def _bind_user_erasure(ctx):
    """Authorize account+user erasure scope for delete_session/delete_user without requiring agent_id."""
    active = _authorize_account_user(ctx)
    if active and active.scope_mode == "strict" and ctx.user_space_name() not in active.owner_spaces:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated database scope")


def scoped_observation(ctx, row):
    uri = row.get("uri", "")
    prefix = f"ctx://{ctx.account_id}/"
    if (
        not isinstance(uri, str)
        or any(x in ("", ".", "..") for x in uri[len(prefix) :].rstrip("/").split("/"))
        or "\\" in uri
        or "\x00" in uri
    ):
        raise AccessDeniedError("feedback", ctx.account_id, "invalid URI")
    if not uri.startswith(prefix) or row.get("account_id", ctx.account_id) != ctx.account_id:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated observation")
    parts = uri[len(prefix) :].split("/")
    kind = {"users": "user", "agents": "agent", "spaces": "space"}.get(parts[0])
    if kind and len(parts) > 1:
        owner = f"{kind}:{parts[1]}"
        if owner not in feedback_owners(ctx):
            raise AccessDeniedError("feedback", ctx.account_id, "unrelated owner")
    elif parts[0] == "resources":
        owner = f"resource:{ctx.account_id}"
    else:
        raise AccessDeniedError("feedback", ctx.account_id, "unknown observation namespace")
    if row.get("owner_space", owner) != owner:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated owner")
    return dict(row, account_id=ctx.account_id, owner_space=owner)


def _lock(cur, account_id, dialect, *, nowait=False):
    # Serialize projections and erasure with appends, including a late manifest racing a result.
    key = int.from_bytes(bytes.fromhex(digest("feedback", account_id))[:8], "big", signed=True)
    if not nowait:
        dialect.acquire_xact_lock(cur, key)
    elif not dialect.try_xact_lock(cur, key):
        raise TimeoutError("Feedback account busy")


def feedback_event(ctx, kind, key, *, generation=None):
    """Stable Outbox envelope shared with the trace/utility worker."""
    value = json.dumps(("feedback-v1", feedback_scope(ctx), kind, key), separators=(",", ":"))
    identity = hashlib.sha256(value.encode()).hexdigest()[:32]
    payload = {"context": asdict(ctx), "key": key}
    if generation:
        payload["generation"] = generation
    return OutboxEvent(
        event_id=identity,
        event_type=kind,
        status="PENDING",
        uri=f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/feedback/{identity}",
        payload=payload,
    )


def _enqueue(cur, dialect, account_id, event, scope, watermark):
    if event is None:
        return
    if not event.uri.startswith(f"ctx://{account_id}/"):
        raise AccessDeniedError("feedback", account_id, "unrelated outbox event")
    payload = event.payload
    if event.event_type == "REBUILD_UTILITY":
        payload = dict(payload, scope_id=scope, watermark=watermark)
    cur.execute(
        "INSERT INTO outbox_events (event_id,event_type,uri,account_id,payload,status,retry_count) "
        "VALUES (%s,%s,%s,%s,%s,%s,0)",
        (
            event.event_id,
            event.event_type,
            event.uri,
            account_id,
            dialect.driver.adapt_json(payload),
            event.status,
        ),
    )
    dialect.notify_outbox(cur, "ogmem_outbox", account_id)


def _erase_events(cur, dialect, account, user, *, session=None, source=None, agent=None):
    sql = (
        "DELETE FROM outbox_events WHERE account_id=%s "
        "AND event_type IN ('ASSESS_TRACE','REBUILD_UTILITY') "
        f"AND {dialect.json_extract_text('payload', 'context', 'user_id')}=%s"
    )
    args = [account, user]
    for key, value in (("session_id", session), ("agent_id", agent)):
        if value is not None:
            sql += f" AND {dialect.json_extract_text('payload', 'context', key)}=%s"
            args.append(value)
    if source is not None:
        sql += (
            f" AND event_type='ASSESS_TRACE' AND {dialect.json_extract_text('payload', 'key')}=%s"
        )
        args.append(source)
    cur.execute(sql, tuple(args))


def _check_source_account(ctx, ref):
    if ref.startswith("ctx://") and not ref.startswith(f"ctx://{ctx.account_id}/"):
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated source")


def _references(data):
    """Find references even inside a replay batch which cannot safely be split."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key.endswith("_ref") and isinstance(value, str) and value:
                yield value
            else:
                yield from _references(value)
    elif isinstance(data, list):
        for entry in data:
            yield from _references(entry)
    elif isinstance(data, str) and data.startswith("ctx://"):
        yield data


def _source_keys(data):
    return {
        digest(canonical_uri(key))
        for ref in _references(data)
        for key in (ref, ref.partition("#")[0])
    }


def _entry_key(kind, identity, producer):
    if kind in ("receipt", "binding"):
        return digest(kind, producer, identity)
    return digest(kind, identity)


def _record_revocation(cur, ctx, source_ref, *, session_id=None):
    """Idempotently persist one canonical source revocation marker on an open cursor."""
    source_hash = digest(canonical_uri(source_ref))
    scope = _scope(ctx)
    cur.execute(
        "SELECT 1 FROM feedback_revocations WHERE account_id=%s AND scope_id=%s AND source_hash=%s",
        (ctx.account_id, scope["scope_id"], source_hash),
    )
    if cur.fetchone():
        return source_hash, False
    cur.execute(
        "INSERT INTO feedback_revocations "
        "(account_id,owner_space,agent_id,scope_id,session_id,source_hash) VALUES (%s,%s,%s,%s,%s,%s)",
        (*scope.values(), ctx.session_id if session_id is None else session_id, source_hash),
    )
    return source_hash, True


def _has_revoked_source(cur, ctx, keys):
    hashes = tuple(keys)
    for start in range(0, len(hashes), 256):
        batch = hashes[start:start + 256]
        placeholders = ",".join(["%s"] * len(batch))
        cur.execute(
            "SELECT 1 FROM feedback_revocations WHERE account_id=%s AND owner_space=%s AND agent_id=%s "
            f"AND source_hash IN ({placeholders}) LIMIT 1",
            (ctx.account_id, ctx.user_space_name(), ctx.agent_id, *batch),
        )
        if cur.fetchone():
            return True
    return False


def _dependencies(cur, ctx, seq, kind, row, producer, keys):
    if row.get("supersedes_id"):
        keys.add(_entry_key(kind, row["supersedes_id"], producer))
    for key in keys:
        cur.execute(
            "INSERT INTO feedback_dependencies (account_id,owner_space,agent_id,scope_id,ref_key,seq) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (*_scope(ctx).values(), key, seq),
        )


def _prepare_manifest(ctx, data):
    record = asdict(RetrievalManifest(**_bind(ctx, data)))
    record["session_id"] = ctx.session_id
    candidates = []
    items = []
    for name, rows in (("candidates", candidates), ("items", items)):
        for original in record[name]:
            if (
                original.get("reason") in {"access_denied", "denied", "permission_unknown"}
                or original.get("authorized", True) is not True
            ):
                record["denied_count"] += 1
                continue
            if any(original.get(k, record[k]) != record[k] for k in ("scope_id", "agent_id")):
                raise AccessDeniedError("feedback", ctx.account_id, "unrelated item scope")
            item = scoped_observation(ctx, original)
            if name == "items":
                item = asdict(
                    DeliveryItem(**dict(item, agent_id=ctx.agent_id, scope_id=record["scope_id"]))
                )
                if item["inherited_at"]:
                    timestamp(item["inherited_at"])
                if type(item["inherit_watermark"]) is not int or item["inherit_watermark"] < 0:
                    raise ValueError("Invalid inheritance watermark")
            rows.append(item)
    ids = [item["item_id"] for item in items]
    if not record["retrieval_id"] or not all(ids) or len(ids) != len(set(ids)):
        raise ValueError("Invalid retrieval or item identity")
    if record["denied_count"]:
        record.update(replay={}, failures=[], partial=True)
        candidates = []
    if type(record["completed_seq"]) is not int or record["completed_seq"] < 0:
        raise ValueError("Invalid delivery sequence")
    if record["completed_at"]:
        timestamp(record["completed_at"])
    return dict(record, candidates=candidates, items=items)


def _check_revision(rows, row, kind, run):
    """Validate a new edge against both its predecessor and pending children."""
    identifier = "assessment_id" if kind == "assessment" else "event_id"
    parent = row.get("supersedes_id")
    current = row[identifier]
    if kind == "receipt":
        subject = CallItemKey.from_receipt
    else:
        keys = (
            ("run_id", "client_id")
            if kind == "binding"
            else (
                "subject_type",
                "subject_id",
                "source_tier",
                "producer_id",
                "run_id",
                "phase",
                "retrieval_id",
                "item_id",
                "target_receipt_id",
            )
        )

        def subject(e):
            return tuple(e[k] for k in keys)

    if not parent and kind != "assessment":
        if any(not r["supersedes_id"] and subject(r) == subject(row) for r in rows):
            if kind == "receipt":
                return False  # A second ordinary report cannot replace the chain head.
            raise ValueError("Binding update requires the current parent")
    if parent and any(r["supersedes_id"] == parent for r in rows):
        raise ValueError("Parent has already been superseded")
    index = {r[identifier]: r for r in rows}
    if parent and parent not in index and kind == "assessment":
        raise AccessDeniedError("feedback", row["account_id"], "unavailable parent")

    def validate_edge(old, new):
        if subject(old) != subject(new):
            raise ValueError("Revision subject changed")
        if kind == "binding":
            # Only a reservation without submission evidence can still be completed.
            submitted = {(c["attempt_id"], c["model_call_id"]): c for c in new["calls"]}
            for call in old["calls"]:
                key = call["attempt_id"], call["model_call_id"]
                if call.get("submission_ref") and submitted.get(key) != call:
                    raise ValueError("A submitted request cannot be replaced")
            if first_calls(run, old):
                # A later attempt may supply terminal evidence only.
                mutable = {"event_id", "supersedes_id", "terminal_ref", "terminal_receipt_id"}
                if not first_calls(run, new) or any(old[k] != new[k] for k in old.keys() - mutable):
                    raise ValueError("A closed first attempt cannot be replaced")

    for child in rows:
        if child.get("supersedes_id") == current:
            validate_edge(row, child)
    if parent in index:
        validate_edge(index[parent], row)
    while parent:
        if current == parent:
            raise ValueError("Revision cycle")
        if parent not in index:
            break
        parent = index[parent]["supersedes_id"]
    return True


def _call_matches(binding, receipt):
    key = CallItemKey.from_receipt(receipt)
    return any(
        key == CallItemKey.from_call(binding["run_id"], call, pair)
        for call in binding["calls"]
        if call.get("submission_ref")
        for pair in call["items"]
    )


def _inputs(records):
    events = {}
    for kind, row in records:
        if not row.get("ignored"):
            events.setdefault(kind, []).append(row)
    bindings = chain_heads(events.get("binding", []), "event_id")
    return dict(
        manifests=events.get("manifest", []),
        events=events.get("assessment", []),
        receipts=events.get("receipt", []),
        run=next(iter(events.get("run", [])), None),
        binding=next((head for _, head in bindings), None),
    )


def _redaction_targets(records, touched, source_hash):
    """Expand direct hits to revision chains, dependent items and frozen call mappings."""
    roots, chains = {}, {}
    removed, retrievals = set(), set()
    updates = {}
    for seq, (kind, row) in records.items():
        if kind == "assessment":
            # Assessment parents must precede children. Receipts may arrive child-first.
            root = roots.get(row["supersedes_id"], row["assessment_id"])
            roots[row["assessment_id"]] = chains[seq] = root
        elif kind == "receipt" and not row.get("ignored"):
            chains[seq] = CallItemKey.from_receipt(row)
        elif kind in ("run", "binding") and seq in touched:
            # Terminal evidence can be withdrawn independently of the first dispatch.
            without_terminal = dict(row, terminal_ref=None if kind == "run" else "")
            without_terminal.pop("terminal_receipt_id", None)
            if not source_hash or source_hash in _source_keys(without_terminal):
                return None  # Session or shared task evidence was erased.
            updates[seq] = without_terminal
        elif kind == "manifest" and seq in touched:
            rid = row["retrieval_id"]
            items = row["items"]
            kept = [i for i in items if source_hash and source_hash not in _source_keys(i)]
            partial = dict(row, items=kept, replay={}, candidates=[], failures=[], partial=True)
            diagnostics = source_hash and source_hash in _source_keys(
                [row["candidates"], row["failures"]]
            )
            if (
                (kept or not items)
                and (len(kept) < len(items) or diagnostics)
                and source_hash not in _source_keys(partial)
            ):
                updates[seq] = partial
            else:
                # A session or shared delivery reference invalidates the whole retrieval.
                retrievals.add(rid)
                kept = []
            retained = {i["item_id"] for i in kept}
            removed.update((rid, i["item_id"]) for i in items if i["item_id"] not in retained)

    erased = touched.difference(updates)
    affected = {chains[n] for n in touched if n in chains}
    for seq, (kind, row) in records.items():
        rid = row.get("retrieval_id")
        if rid in retrievals or (rid, row.get("item_id")) in removed or chains.get(seq) in affected:
            erased.add(seq)
        elif kind == "binding" and (removed or retrievals):
            calls = []
            for call in row["calls"]:
                items = [
                    p for p in call["items"] if p[0] not in retrievals and tuple(p) not in removed
                ]
                calls.append(dict(call, items=items))
            if calls != row["calls"]:
                updates[seq] = dict(updates.get(seq, row), calls=calls)
    return erased, updates


def _watermark(cur, account, *, advance=False):
    cur.execute("SELECT watermark FROM feedback_clock WHERE account_id=%s", (account,))
    row = cur.fetchone()
    seq = row[0] if row else 0
    if not advance:
        return seq
    if row:
        cur.execute(
            "UPDATE feedback_clock SET watermark=%s WHERE account_id=%s", (seq + 1, account)
        )
    else:
        cur.execute("INSERT INTO feedback_clock (account_id,watermark) VALUES (%s,1)", (account,))
    return seq + 1


class SQLFeedbackStore(PoolAdapterMixin):
    migration_read_methods = frozenset(
        {"get_manifest", "outcomes", "utilities", "exposures", "watermark"}
    )
    migration_runtime_writes = frozenset(
        {
            "begin_observation",
            "enqueue_trace_assessment",
            "save_manifest",
            "save_assessment",
            "register_run",
            "save_binding",
            "save_task_end",
            "save_receipt",
            "rebuild",
            "rebuild_from_event",
            "revoke_source",
            "delete_session",
            "delete_user",
        }
    )

    def __init__(self, pool, *, ensure=True, cfg=None):
        self._init_pool(pool, None, 0)
        self._cfg = cfg
        if ensure:
            with self._schema_connection() as conn:
                ensure_schema(conn, self.sql_dialect)

    @contextmanager
    def _open_cursor(self, ctx, *, write=True, if_present=False, nowait=False):
        with self._connection_transaction(write=write) as conn:
            self.bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                if if_present and not self.sql_dialect.table_exists(cur, "feedback_log"):
                    yield None
                    return
                if write:
                    _lock(cur, ctx.account_id, self.sql_dialect, nowait=nowait)
                yield cur

    @contextmanager
    def _cursor(self, ctx, *, write=True, if_present=False, nowait=False):
        _bind(ctx, {})
        with self._open_cursor(ctx, write=write, if_present=if_present, nowait=nowait) as cur:
            yield cur

    @contextmanager
    def _user_erasure_cursor(self, ctx, *, if_present=False):
        _bind_user_erasure(ctx)
        with self._open_cursor(ctx, write=True, if_present=if_present) as cur:
            yield cur

    @staticmethod
    def _records(cur, ctx, run_id, watermark=None, *, kinds=()):
        sql = "SELECT kind,payload FROM feedback_log WHERE account_id=%s AND scope_id=%s AND run_id=%s"
        args = [ctx.account_id, feedback_scope(ctx), run_id]
        if kinds:
            sql += " AND kind IN (" + ",".join(["%s"] * len(kinds)) + ")"
            args.extend(kinds)
        if watermark is not None:
            sql += " AND seq<=%s"
            args.append(watermark)
        cur.execute(sql + " ORDER BY seq", tuple(args))
        return [(kind, decode_json_value(payload)) for kind, payload in cur.fetchall()]

    def watermark(self, ctx):
        with self._cursor(ctx, write=False) as cur:
            return _watermark(cur, ctx.account_id)

    def register_run(self, ctx, run):
        row = asdict(TaskBinding(**_bind(ctx, run)))
        if row["deadline"]:
            timestamp(row["deadline"])
        if (
            not all(
                row[k]
                for k in (
                    "run_id",
                    "client_id",
                    "task_signature",
                    "signature_version",
                    "signature_method",
                    "signature_input_ref",
                    "initial_attempt_id",
                    "learning_state",
                    "regular_policy_version",
                    "discount_version",
                )
            )
            or not 0 < row["shadow_discount"] < 1
        ):
            raise ValueError("Incomplete frozen task binding")
        return self._append(ctx, "run", row, row["run_id"])

    @staticmethod
    def _session_generation(cur, ctx):
        cur.execute(
            "SELECT generation FROM feedback_sessions "
            "WHERE account_id=%s AND owner_space=%s AND session_id=%s FOR UPDATE",
            (ctx.account_id, ctx.user_space_name(), ctx.session_id),
        )
        row = cur.fetchone()
        return row[0] if row else None

    def begin_observation(self, ctx, *, nowait=True):
        """Capture the session generation before retrieval or trace sealing."""
        with self._cursor(ctx, nowait=nowait) as cur:
            generation = self._session_generation(cur, ctx)
            if generation is None:
                generation = uuid4().hex
                cur.execute(
                    "INSERT INTO feedback_sessions (account_id,owner_space,session_id,generation) "
                    "VALUES (%s,%s,%s,%s)",
                    (ctx.account_id, ctx.user_space_name(), ctx.session_id, generation),
                )
            return generation

    def enqueue_trace_assessment(self, ctx, trace_uri, *, generation, outbox):
        """Serialize ASSESS_TRACE registration with session erasure under the account lock."""
        from commit.sql_outbox_store import SQLOutboxStore

        if not generation:
            return False
        _check_source_account(ctx, trace_uri)
        with self._cursor(ctx) as cur:
            if _has_revoked_source(cur, ctx, {digest(canonical_uri(trace_uri))}):
                return False
            if self._session_generation(cur, ctx) != generation:
                return False
            event = feedback_event(ctx, "ASSESS_TRACE", trace_uri, generation=generation)
            if isinstance(outbox, SQLOutboxStore):
                outbox.register_once(event, ctx, cur=cur)
            else:
                outbox.register_once(event, ctx)
        if isinstance(outbox, SQLOutboxStore):
            from commit.outbox_scope import record_persisted_event

            record_persisted_event(event.uri, event.event_id)
        return True

    def save_manifest(self, ctx, manifest, *, event=None, generation=None):
        row = _prepare_manifest(ctx, manifest)
        return self._append(ctx, "manifest", row, row["retrieval_id"], event=event, generation=generation)

    def save_binding(self, ctx, binding, *, event=None):
        row = asdict(FirstAttempt(**_bind(ctx, binding)))
        if row["terminal_receipt_id"] == "":
            del row["terminal_receipt_id"]  # Preserve idempotency with existing bindings.
        seen = set()
        for call in row["calls"]:
            if (
                not isinstance(call, dict)
                or not call.get("model_call_id")
                or not call.get("attempt_id")
                or not isinstance(call.get("items"), list)
                or not all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and all(isinstance(v, str) and v for v in pair)
                    for pair in call["items"]
                )
            ):
                raise ValueError("Invalid submission evidence")
            key = call["attempt_id"], call["model_call_id"]
            if key in seen or len(set(map(tuple, call["items"]))) != len(call["items"]):
                raise ValueError("Duplicate call or delivery identity")
            seen.add(key)
            if call.get("submitted_at"):
                timestamp(call["submitted_at"])
        return self._append(
            ctx, "binding", row, row["event_id"], producer=row["client_id"], event=event
        )

    def save_task_end(self, ctx, record):
        row = asdict(TaskEnd(**_bind(ctx, record)))
        if row["terminal_dispatch"] is None:
            del row["terminal_dispatch"]  # Keep replays of older host records idempotent.
        if not complete_task_end(row):
            raise ValueError("Incomplete task end record")
        timestamp(row["ended_at"])
        identity = (row["run_id"], row["terminal_ref"])
        return self._append(ctx, "task_end", row, identity, producer=row["client_id"])

    def save_receipt(self, ctx, receipt, *, client_id, body=None, event=None):
        if receipt.get("receipt_channel", "regular") != "regular":
            raise ValueError("Audit receipts are disabled")
        row = asdict(UsageReceipt(**_bind(ctx, receipt)))
        for name in ("ranges", "fragment_hash"):
            if name not in receipt:
                del row[name]
        return self._append(
            ctx, "receipt", row, row["event_id"], producer=client_id, body=body, event=event
        )

    def save_assessment(self, ctx, assessment, *, event=None, origin_event_id=""):
        row = asdict(Assessment(**_bind(ctx, assessment)))
        if row["observed_at"]:
            timestamp(row["observed_at"])
        if (
            not row["event_id"]
            or row["source_tier"] not in {"verifier", "user", "tool", "judge"}
            or row["subject_type"] not in {"task", "step", "item", "revision"}
        ):
            raise ValueError("Invalid assessment")
        if row["subject_type"] == "task" and row["run_id"] != row["subject_id"]:
            raise AccessDeniedError("feedback", ctx.account_id, "unrelated task")
        return self._append(
            ctx,
            "assessment",
            row,
            row["assessment_id"],
            producer=row["producer_id"] or row["source_tier"],
            event=event,
            origin=origin_event_id,
        )

    def get_manifest(self, ctx, retrieval_id):
        with self._cursor(ctx, write=False) as cur:
            return self._manifest(cur, ctx, retrieval_id)

    @staticmethod
    def _manifest(cur, ctx, retrieval_id):
        cur.execute(
            "SELECT payload FROM feedback_log WHERE account_id=%s AND scope_id=%s AND entry_key=%s",
            (ctx.account_id, feedback_scope(ctx), digest("manifest", retrieval_id)),
        )
        match = cur.fetchone()
        if not match:
            raise AccessDeniedError("feedback", ctx.account_id, "unavailable retrieval")
        return decode_json_value(match[0])

    def _validate(self, cur, ctx, kind, row, producer, body):
        if kind == "manifest":
            return
        if kind == "run":
            cur.execute(
                "SELECT 1 FROM feedback_log WHERE account_id=%s AND scope_id=%s AND run_id=%s "
                "AND kind='manifest' LIMIT 1",
                (ctx.account_id, feedback_scope(ctx), row["run_id"]),
            )
            if cur.fetchone():
                raise ValueError("Task signature must be frozen before recall")
            return
        kinds = {
            "receipt": ("run", "binding", "receipt"),
            "binding": ("run", "binding"),
            "task_end": ("run",),
        }
        if kind in kinds:
            records = self._records(cur, ctx, row["run_id"], kinds=kinds[kind])
            data = _inputs(records)
            run = data["run"]
            if not run or run["client_id"] != producer:
                raise AccessDeniedError("feedback", ctx.account_id, "unregistered producer")
            if (
                kind == "receipt"
                and data["binding"]
                and data["binding"]["complete"]
                and not _call_matches(data["binding"], row)
            ):
                raise AccessDeniedError("feedback", ctx.account_id, "no submitted call binding")
        if kind == "receipt" or (kind == "assessment" and (row["retrieval_id"] or row["item_id"])):
            m = self._manifest(cur, ctx, row["retrieval_id"])
            item = next(
                (i for i in m["items"] if i["item_id"] == row["item_id"] and i["returned"]), None
            )
            if m["run_id"] != row["run_id"] or ((row["item_id"] or kind == "receipt") and not item):
                raise AccessDeniedError("feedback", ctx.account_id, "unrelated delivery")
            if kind == "receipt":
                validate_fragment(item, row, body=body)
        if kind == "assessment":
            # Assessments require an existing parent. Under the account lock a new
            # ID cannot have pending children, so only check the parent and its children.
            if not row["supersedes_id"]:
                return
            parent = _entry_key(kind, row["supersedes_id"], producer)
            key = (ctx.account_id, feedback_scope(ctx), parent)
            cur.execute(
                "SELECT payload FROM feedback_log WHERE account_id=%s AND scope_id=%s "
                "AND entry_key=%s AND kind='assessment' UNION ALL "
                "SELECT l.payload FROM feedback_dependencies d JOIN feedback_log l "
                "ON l.account_id=d.account_id AND l.scope_id=d.scope_id AND l.seq=d.seq "
                "WHERE d.account_id=%s AND d.scope_id=%s AND d.ref_key=%s AND l.kind='assessment'",
                (*key, *key),
            )
            rows = [decode_json_value(r[0]) for r in cur.fetchall()]
            _check_revision(rows, row, kind, None)
        if kind in ("receipt", "binding"):
            # Look up cross-run edges as well as this run. An out-of-order
            # child must not reserve an unrelated producer's parent.
            parent = _entry_key(kind, row["supersedes_id"], producer)
            current = _entry_key(kind, row["event_id"], producer)
            cur.execute(
                "SELECT payload FROM feedback_log WHERE account_id=%s AND scope_id=%s AND kind=%s "
                "AND run_id<>%s AND (entry_key=%s OR seq IN (SELECT seq FROM feedback_dependencies "
                "WHERE account_id=%s AND scope_id=%s AND ref_key=%s))",
                (
                    ctx.account_id,
                    feedback_scope(ctx),
                    kind,
                    row["run_id"],
                    parent,
                    ctx.account_id,
                    feedback_scope(ctx),
                    current,
                ),
            )
            if cur.fetchone():
                raise ValueError("Cross-run revision")
            rows = [r for k, r in records if k == kind]
            if row["supersedes_id"] and any(
                r.get("ignored") and r["event_id"] == row["supersedes_id"] for r in rows
            ):
                raise ValueError("An ignored event is not a chain head")
            if not _check_revision([r for r in rows if not r.get("ignored")], row, kind, run):
                row["ignored"] = True

    def _append(self, ctx, kind, row, identity, *, producer="", event=None, origin="", body=None, generation=None):
        if event and "context" in event.payload:
            origin_ctx = RequestContext(**event.payload["context"])
            if origin_ctx != ctx and (
                origin_ctx.session_id != ctx.session_id
                or feedback_scope(origin_ctx) != feedback_scope(ctx)
            ):
                raise AccessDeniedError("feedback", ctx.account_id, "unrelated notification")
        if not identity:
            raise ValueError("Missing feedback identity")
        entry = _entry_key(kind, identity, producer)
        key = digest(producer, row["event_id"]) if "event_id" in row else entry
        account, scope = ctx.account_id, feedback_scope(ctx)
        if "registered_seq" in row:
            row["registered_seq"] = 0
        if "received_at" in row:
            row["received_at"] = ""
        with self._cursor(ctx, nowait=generation is not None) as cur:
            # The account lock also serializes session erasure. Never recreate a generation here.
            if generation is not None and generation != self._session_generation(cur, ctx):
                raise AccessDeniedError("feedback", account, "expired observation")
            if origin:
                cur.execute(
                    "SELECT payload FROM outbox_events WHERE account_id=%s AND event_id=%s "
                    "AND event_type='ASSESS_TRACE'",
                    (account, origin),
                )
                match = cur.fetchone()
                if not match:
                    return {}
                payload = decode_json_value(match[0])
                if (
                    feedback_scope(RequestContext(**payload["context"])) != scope
                    or row["source_ref"].partition("#")[0] != payload["key"]
                ):
                    raise AccessDeniedError("feedback", account, "unrelated trace")
                if payload.get("generation") and payload["generation"] != self._session_generation(cur, ctx):
                    return {}
            prefix = f"ctx://{account}/"
            for ref in _references(row):
                if not ref.startswith("ctx://"):
                    continue
                _check_source_account(ctx, ref)
                if ref[len(prefix) :].startswith(("users/", "agents/", "spaces/", "resources/")):
                    scoped_observation(ctx, {"uri": ref.partition("#")[0]})
            source_keys = _source_keys(row)
            if _has_revoked_source(cur, ctx, source_keys):
                if row.get("source_tier") == "tool":
                    return {}
                raise AccessDeniedError("feedback", account, "revoked source")
            cur.execute(
                "SELECT payload,entry_key,event_key FROM feedback_log WHERE account_id=%s AND scope_id=%s "
                "AND (event_key=%s OR entry_key=%s)",
                (account, scope, key, entry),
            )
            existing = cur.fetchone()
            if existing:
                saved = decode_json_value(existing[0])
                if kind == "run":
                    saved.pop("visible_owner_spaces", None)
                compare = {
                    k: (row[k] if k in ("received_at", "registered_seq") else saved.get(k))
                    for k in row
                }
                if (
                    existing[1:] != (entry, key)
                    or compare != row
                    or set(saved) - {"ignored"} != set(row)
                ):
                    logger.warning("feedback_idempotency_conflict scope=%s event=%s", scope, key)
                    raise ValueError("Conflicting feedback event")
                return saved
            self._validate(cur, ctx, kind, row, producer, body)
            seq = _watermark(cur, account, advance=True)
            if "registered_seq" in row:
                row["registered_seq"] = seq
            if kind == "assessment":
                row["received_at"] = datetime.now(UTC).isoformat()
            # Keep the original view for revocations after the initiating session is gone.
            payload = row
            if kind == "run":
                payload = dict(row, visible_owner_spaces=sorted(feedback_owners(ctx)))
            cur.execute(
                "INSERT INTO feedback_log "
                "(account_id,owner_space,agent_id,scope_id,session_id,run_id,kind,entry_key,event_key,seq,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    *_scope(ctx).values(),
                    ctx.session_id,
                    row["run_id"],
                    kind,
                    entry,
                    key,
                    seq,
                    self.sql_driver.adapt_json(payload),
                ),
            )
            _dependencies(cur, ctx, seq, kind, row, producer, source_keys)
            if kind not in ("run", "task_end") and not row.get("ignored"):
                self._schedule(cur, ctx, row, kind, seq, key, event)
            return row

    def _schedule(self, cur, ctx, row, kind, seq, key, event):
        run = row["run_id"]
        if kind == "manifest":
            if not run and event is None:
                return
            cur.execute(
                "SELECT 1 FROM feedback_log WHERE account_id=%s AND scope_id=%s "
                "AND run_id=%s AND kind IN ('assessment','receipt','binding') LIMIT 1",
                (ctx.account_id, row["scope_id"], run),
            )
            if not cur.fetchone():
                return
        if run and (kind != "assessment" or row["subject_type"] == "task"):
            cur.execute(
                "SELECT payload FROM feedback_log WHERE account_id=%s AND scope_id=%s AND entry_key=%s",
                (ctx.account_id, row["scope_id"], _entry_key("run", run, "")),
            )
            match = cur.fetchone()
            registration = decode_json_value(match[0]) if match else {}
            state = registration.get("learning_state", "online")
            cur.execute(
                "INSERT INTO feedback_utility_history "
                "(account_id,agent_id,access_id,scope_id,run_key,seq) VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    ctx.account_id,
                    ctx.agent_id,
                    digest(access_scope(ctx), state),
                    row["scope_id"],
                    digest(row["scope_id"], run),
                    seq,
                ),
            )
            event = event or feedback_event(ctx, "REBUILD_UTILITY", key)
        _enqueue(cur, self.sql_dialect, ctx.account_id, event, row["scope_id"], seq)

    def outcomes(self, ctx, trace_uri, *, with_evidence=False):
        _check_source_account(ctx, trace_uri)
        with self._cursor(ctx, write=False) as cur:
            # Locate linked assessments via feedback_dependencies(account_id, ref_key, seq),
            # then verify exact source_ref and read one snapshot of each linked run.
            source = self.sql_dialect.json_extract_text("l.payload", "source_ref")
            scope = (ctx.account_id, feedback_scope(ctx))
            source_hash = digest(canonical_uri(trace_uri))
            cur.execute(
                "SELECT run_id,kind,payload FROM feedback_log WHERE account_id=%s AND scope_id=%s "
                "AND kind IN ('run','binding','assessment','task_end') AND run_id IN ("
                "SELECT DISTINCT l.run_id FROM feedback_dependencies d "
                "JOIN feedback_log l ON l.account_id=d.account_id AND l.seq=d.seq "
                "WHERE d.account_id=%s AND d.ref_key=%s AND d.scope_id=%s "
                f"AND l.scope_id=%s AND l.kind='assessment' AND l.run_id<>'' AND {source}=%s) ORDER BY seq",
                (*scope, ctx.account_id, source_hash, scope[1], scope[1], trace_uri),
            )
            runs = {}
            for run_id, kind, payload in cur.fetchall():
                runs.setdefault(run_id, []).append((kind, decode_json_value(payload)))

        results = {}
        evidence = {}
        linked_runs = set()
        for run_id, records in runs.items():
            data = _inputs(records)
            task_end = resolve_task_end(
                data["run"], data["binding"], (r for k, r in records if k == "task_end")
            )
            events = active_assessments(data["events"])
            for phase in ("first", "final"):
                rows = [e for e in events if e["subject_type"] == "task" and e["phase"] == phase]
                if not any(e["source_ref"] == trace_uri for e in rows):
                    continue
                verdicts = results.setdefault(phase, set())
                accepted = [
                    e
                    for e in rows
                    if e["source_tier"] in ("verifier", "tool")
                    and task_evidence(e, data["run"], data["binding"], task_end=task_end)
                ]
                # A diagnostic-only source cannot borrow another source's verdict.
                linked = [e for e in accepted if e["source_ref"] == trace_uri]
                if not linked:
                    verdicts.add("unknown")
                    continue
                verdicts.update(e["verdict"] for e in accepted)
                if not with_evidence:
                    continue
                linked_runs.add(run_id)
                for e in linked:
                    proof = outcome_proof(e, data["run"], data["binding"], task_end)
                    if proof:
                        evidence[phase] = proof
                        break
        if with_evidence:
            # A trace-level pair must never combine different tasks.
            return {phase: proof for phase, proof in evidence.items()
                    if len(linked_runs) == 1 and results[phase] == {proof["verdict"]}}
        return {
            phase: next(iter(values)) if len(values) == 1 else "unknown"
            for phase, values in results.items()
        }

    def exposures(self, ctx, run_id, *, watermark=None):
        with self._cursor(ctx, write=False) as cur:
            data = _inputs(self._records(cur, ctx, run_id, watermark))
            data.pop("events")
            return exposure_groups(ctx, **data)

    def rebuild_from_event(self, ctx, event_id, *, expected_authz_rev=None):
        """Use the worker's freshly authorized context, never a grant copied from the queue."""
        with self._cursor(ctx) as cur:
            if expected_authz_rev is not None:
                # Identity changes increment authz_rev in the same transaction as the grants.
                cur.execute(
                    "SELECT 1 FROM cp_accounts WHERE account_id=%s AND status='active' "
                    "AND authz_rev=%s FOR UPDATE",
                    (ctx.account_id, expected_authz_rev),
                )
                if not cur.fetchone():
                    raise FeedbackAuthorizationPending("Feedback authorization changed")
            cur.execute(
                "SELECT payload FROM outbox_events WHERE account_id=%s AND event_id=%s "
                "AND event_type='REBUILD_UTILITY'",
                (ctx.account_id, event_id),
            )
            match = cur.fetchone()
            if not match:
                return
            payload = decode_json_value(match[0])
            scope = payload.get("scope_id")
            through = payload.get("watermark")
            if not scope and payload.get("context"):
                scope = feedback_scope(RequestContext(**payload["context"]))
            if feedback_scope(ctx) != scope:
                raise AccessDeniedError("feedback", ctx.account_id, "unrelated rebuild scope")
            if through is None:
                # Legacy jobs only identify their triggering input. Never let them
                # consume a later revocation, even if the original input was erased.
                cur.execute(
                    "SELECT seq FROM feedback_log WHERE account_id=%s AND scope_id=%s AND event_key=%s",
                    (ctx.account_id, scope, payload.get("key")),
                )
                record = cur.fetchone()
                if not record:
                    return
                through = record[0]
            self._rebuild_pending(cur, ctx, through)

    def rebuild(self, ctx, **options):
        """Serialize with append and erasure; stale jobs can only fill immutable pending versions."""
        with self._cursor(ctx) as cur:
            self._rebuild_pending(cur, ctx)
            return self._utilities(cur, ctx, **options)

    def _rebuild_pending(self, cur, ctx, through=None):
        scope = feedback_scope(ctx)
        completed = self.sql_dialect.json_is_array_sql("h.payload")
        pending = self.sql_dialect.json_extract_text("h.payload", "pending")
        cur.execute(
            "SELECT h.seq,l.run_id,h.payload FROM feedback_utility_history h JOIN feedback_log l "
            "ON l.account_id=h.account_id AND l.seq=h.seq AND l.scope_id=h.scope_id "
            "WHERE h.account_id=%s AND h.scope_id=%s "
            f"AND (h.payload IS NULL OR CASE WHEN {completed} THEN NULL ELSE {pending} END IS NOT NULL) "
            "ORDER BY h.seq",
            (ctx.account_id, scope),
        )
        for seq, run, payload in cur.fetchall():
            changed = seq if payload is None else decode_json_value(payload)["pending"]
            if through is not None and changed > through:
                continue
            data = _inputs(self._records(cur, ctx, run, seq))
            samples = contributions(ctx, **data)
            cur.execute(
                "UPDATE feedback_utility_history SET payload=%s WHERE account_id=%s "
                "AND scope_id=%s AND seq=%s",
                (self.sql_driver.adapt_json(samples), ctx.account_id, scope, seq),
            )

    def utilities(self, ctx, **options):
        """Return None on projection lag, never confuse it with a ready empty sample."""
        with self._cursor(ctx, write=False) as cur:
            return self._utilities(cur, ctx, **options)

    def _authorized_samples(self, cur, ctx, samples):
        if not samples:
            return samples
        cfg = self._cfg
        if cfg is None:
            from providers.unified_config import get_config

            cfg = get_config()
        if not cfg.role_control_enabled:
            return samples
        # Read current memberships and ownership in one snapshot, even for an old watermark.
        cur.execute(
            "SELECT a.status,u.user_id,NULL FROM cp_accounts a LEFT JOIN cp_users u "
            "ON u.account_id=a.account_id AND u.status='active' WHERE a.account_id=%s "
            "UNION ALL SELECT NULL,owner_user_id,agent_id FROM cp_agents "
            "WHERE account_id=%s AND status='active'",
            (ctx.account_id, ctx.account_id),
        )
        grants = cur.fetchall()
        users = frozenset(user for status, user, _ in grants if status == "active" and user)
        agents = {f"agent:{agent}": (agent, owner) for _, owner, agent in grants if agent}
        # access_scope normalizes only the user's own space. All other grants must still hold.
        required = feedback_owners(ctx) - {ctx.user_space_name()}
        shared = shared_agent_ids(cfg)
        for space in required:
            if space not in agents:
                return []
            agent, owner = agents[space]
            users = agent_readers(users, agent, owner, shared)
        if ctx.user_id not in users:
            return []  # A stale request must not read other users' surviving contributions.
        tags = {digest(ctx.account_id, user) for user in users}
        return [sample for sample in samples if sample["user_tag"] in tags]

    def _utilities(self, cur, ctx, *, as_of=None, watermark=None, **options):
        if ctx.agent_space_name() not in feedback_owners(ctx):
            return []
        current = _watermark(cur, ctx.account_id)
        if watermark is None:
            watermark = current
        if not 0 <= watermark <= current:
            raise ValueError("Invalid feedback watermark")
        access = digest(access_scope(ctx), options.get("learning_state", "online"))
        cur.execute(
            "SELECT seq,scope_id,payload FROM feedback_utility_history WHERE account_id=%s AND access_id=%s "
            "AND seq IN (SELECT MAX(seq) FROM feedback_utility_history WHERE account_id=%s "
            "AND access_id=%s AND seq<=%s GROUP BY run_key)",
            (ctx.account_id, access, ctx.account_id, access, watermark),
        )
        samples = []
        replayed = False
        blocked = set()
        for seq, scope, payload in cur.fetchall():
            if payload is None:
                return None  # Do not publish an older estimate under the new watermark.
            values = decode_json_value(payload)
            if isinstance(values, dict):
                # Never mix a partial run with complete samples, even for a parent
                # prior. Only the original view may replay the remaining evidence.
                family = values.get("family")
                values = None
                if scope == feedback_scope(ctx):
                    cur.execute(
                        "SELECT run_id FROM feedback_log WHERE account_id=%s AND scope_id=%s AND seq=%s",
                        (ctx.account_id, scope, seq),
                    )
                    match = cur.fetchone()
                    if match:
                        records = self._records(cur, ctx, match[0], seq)
                        values = contributions(ctx, **_inputs(records))
                        replayed = True
                if values is None:  # A completed replay with no contributions is authoritative.
                    if not family:
                        return None
                    blocked.add(family)
                    continue
            samples.extend(values)
        # Under READ COMMITTED a revocation can land between history and replay.
        if replayed and _watermark(cur, ctx.account_id) != current:
            return None
        estimates = project(
            self._authorized_samples(cur, ctx, samples),
            ctx=ctx,
            as_of=as_of or datetime.now(UTC).isoformat(),
            watermark=watermark,
            **options,
        )
        if blocked:
            estimates = [row for row in estimates if digest(*family_key(row)) not in blocked]
        return None if blocked and not estimates else estimates

    def revoke_source(self, ctx, source_ref):
        if not source_ref:
            raise ValueError("Missing source reference")
        account = ctx.account_id
        _check_source_account(ctx, source_ref)
        with self._cursor(ctx) as cur:
            source_hash, inserted = _record_revocation(cur, ctx, source_ref)
            if not inserted:
                return
            _erase_events(
                cur, self.sql_dialect, account, ctx.user_id, source=source_ref, agent=ctx.agent_id
            )
            cur.execute(
                "SELECT DISTINCT l.scope_id,l.run_id,l.agent_id FROM feedback_log l JOIN feedback_dependencies d "
                "ON l.account_id=d.account_id AND l.seq=d.seq WHERE l.account_id=%s AND l.owner_space=%s "
                "AND l.agent_id=%s AND d.ref_key=%s",
                (account, ctx.user_space_name(), ctx.agent_id, source_hash),
            )
            self._redact_runs(cur, ctx, cur.fetchall(), source_hash=source_hash)

    def _redact_runs(self, cur, ctx, affected, **reason):
        watermark = _watermark(cur, ctx.account_id, advance=True)
        pending = {}
        for scope, run, agent in affected:
            owner = replace(ctx, agent_id=agent)
            spaces = self._redact_run(cur, owner, scope, run, watermark, **reason)
            if spaces or (spaces is not None and scope not in pending):
                pending[scope] = agent, spaces
        for scope, (agent, spaces) in pending.items():
            # One notification per affected view and input change, without carrying
            # the deleted session or delegating the original view's permissions.
            owner = RequestContext(
                ctx.account_id,
                ctx.user_id,
                agent,
                "",
                "",
                visible_owner_spaces=spaces,
            )
            event = feedback_event(owner, "REBUILD_UTILITY", digest("revoke", scope, watermark))
            _enqueue(cur, self.sql_dialect, ctx.account_id, event, scope, watermark)

    @staticmethod
    def _erase_entry(cur, account, scope, seq):
        cur.execute(
            "DELETE FROM feedback_utility_history WHERE account_id=%s AND scope_id=%s AND seq=%s",
            (account, scope, seq),
        )
        cur.execute(
            "DELETE FROM feedback_dependencies WHERE account_id=%s AND scope_id=%s AND seq=%s",
            (account, scope, seq),
        )
        cur.execute(
            "DELETE FROM feedback_log WHERE account_id=%s AND scope_id=%s AND seq=%s",
            (account, scope, seq),
        )

    def _unbound_records(self, cur, ctx, scope, session, source_hash):
        # Empty run IDs do not form a task. Follow only delivery and revision edges.
        args = (ctx.account_id, scope)
        select = ("SELECT seq,kind,payload FROM feedback_log WHERE account_id=%s "
                  "AND scope_id=%s AND run_id='' AND ")
        if session is not None:
            cur.execute(select + "owner_space=%s AND session_id=%s", (*args, ctx.user_space_name(), session))
        else:
            cur.execute(select + "seq IN (SELECT seq FROM feedback_dependencies "
                        "WHERE account_id=%s AND ref_key=%s)", (*args, ctx.account_id, source_hash))
        pending = list(cur.fetchall())
        touched = {seq for seq, _, _ in pending}
        records = {}
        while pending:
            seq, kind, payload = pending.pop()
            if seq in records:
                continue
            row = decode_json_value(payload)
            records[seq] = kind, row
            if kind == "manifest":
                rid = row["retrieval_id"]
                key = "payload->>'retrieval_id'"
                if self.sql_dialect.name == "mysql":
                    key = "CAST(payload->>'$.retrieval_id' AS CHAR(191)) COLLATE utf8mb4_0900_bin"
                    rid = rid[:191]
                cur.execute(select + f"kind='assessment' AND {key}=%s", (*args, rid))
            elif kind == "assessment":
                if row["supersedes_id"]:
                    cur.execute(select + "entry_key=%s", (*args, _entry_key(kind, row["supersedes_id"], "")))
                    pending.extend(cur.fetchall())
                cur.execute(select + "seq IN (SELECT seq FROM feedback_dependencies "
                            "WHERE account_id=%s AND ref_key=%s)",
                            (*args, ctx.account_id, _entry_key(kind, row["assessment_id"], "")))
            else:
                continue
            pending.extend(cur.fetchall())
        return dict(sorted(records.items())), touched

    def _redact_run(self, cur, ctx, scope, run, watermark, *, source_hash=None, session=None):
        """Erase only dependent chains. A shared registration or submission binds the run."""
        account = ctx.account_id
        if not run:
            records, touched = self._unbound_records(cur, ctx, scope, session, source_hash)
        else:
            cur.execute(
                "SELECT seq,session_id,kind,payload FROM feedback_log "
                "WHERE account_id=%s AND scope_id=%s AND run_id=%s ORDER BY seq",
                (account, scope, run),
            )
            records, touched = {}, set()
            for seq, session_id, kind, payload in cur.fetchall():
                row = decode_json_value(payload)
                records[seq] = kind, row
                if (session is not None and session_id == session) or (
                    source_hash and source_hash in _source_keys(row)
                ):
                    touched.add(seq)

        targets = _redaction_targets(records, touched, source_hash)
        if targets is None:
            self._erase_run(cur, account, scope, run)
            return
        erased, updates = targets
        for seq in erased:
            self._erase_entry(cur, account, scope, seq)
        for seq, row in updates.items():
            _, old = records[seq]
            for key in _source_keys(old) - _source_keys(row):
                cur.execute(
                    "DELETE FROM feedback_dependencies WHERE account_id=%s AND seq=%s AND ref_key=%s",
                    (account, seq, key),
                )
            cur.execute(
                "UPDATE feedback_log SET payload=%s WHERE account_id=%s AND scope_id=%s AND seq=%s",
                (self.sql_driver.adapt_json(row), account, scope, seq),
            )
        if run:
            return self._redact_history(cur, ctx, scope, run, watermark, records, erased, updates)

    def _redact_history(self, cur, ctx, scope, run, watermark, records, erased, updates):
        """Recheck each snapshot at its own cutoff. Never read a wider grant to replace evidence."""
        affected = []
        for seq in erased:
            kind, row = records[seq]
            if kind == "receipt" and not row.get("ignored") and row["exposure"] == "confirmed":
                affected.append(seq)
            elif kind == "assessment" and row["phase"] == "first" and is_task_result(row):
                affected.append(seq)
        if not affected:
            return

        account = ctx.account_id
        deferred = feedback_scope(ctx) != scope
        registration = next((row for kind, row in records.values() if kind == "run"), {})
        family = digest(*family_key(registration)) if registration else None
        cur.execute(
            "SELECT seq,payload FROM feedback_utility_history WHERE account_id=%s AND scope_id=%s "
            "AND run_key=%s AND seq>=%s",
            (account, scope, digest(scope, run), min(affected)),
        )
        versions = cur.fetchall()
        for seq, payload in versions:
            if deferred:
                values = dict(pending=watermark, family=family)
            elif payload is None:
                continue
            else:
                inputs = _inputs(
                    (kind, updates.get(n, row))
                    for n, (kind, row) in records.items()
                    if n <= seq and n not in erased
                )
                values = contributions(ctx, **inputs)
            cur.execute(
                "UPDATE feedback_utility_history SET payload=%s WHERE account_id=%s AND scope_id=%s AND seq=%s",
                (self.sql_driver.adapt_json(values), account, scope, seq),
            )
        if deferred and versions:
            return tuple(registration.get("visible_owner_spaces", ()))

    @staticmethod
    def _erase_run(cur, account, scope, run):
        # An erased component cannot be replayed from a mixed snapshot or a historical contribution.
        cur.execute(
            "DELETE FROM feedback_utility_history WHERE account_id=%s AND scope_id=%s AND run_key=%s",
            (account, scope, digest(scope, run)),
        )
        cur.execute(
            "DELETE FROM feedback_dependencies WHERE account_id=%s AND scope_id=%s AND seq IN "
            "(SELECT seq FROM feedback_log WHERE account_id=%s AND scope_id=%s AND run_id=%s)",
            (account, scope, account, scope, run),
        )
        cur.execute(
            "DELETE FROM feedback_log WHERE account_id=%s AND scope_id=%s AND run_id=%s",
            (account, scope, run),
        )

    def delete_session(self, ctx, session_id):
        with self._user_erasure_cursor(ctx, if_present=True) as cur:
            if cur is None:
                return
            if self.sql_dialect.table_exists(cur, "feedback_sessions"):
                cur.execute(
                    "DELETE FROM feedback_sessions WHERE account_id=%s AND owner_space=%s AND session_id=%s",
                    (ctx.account_id, ctx.user_space_name(), session_id),
                )
            if (
                self.sql_dialect.table_exists(cur, "trace_sessions")
                and self.sql_dialect.table_exists(cur, "feedback_revocations")
            ):
                cur.execute(
                    "SELECT DISTINCT agent_id, uri FROM trace_sessions "
                    "WHERE account_id=%s AND owner_space=%s AND session_id=%s",
                    (ctx.account_id, ctx.user_space_name(), session_id),
                )
                for agent_id, trace_uri in cur.fetchall():
                    if agent_id and trace_uri:
                        _record_revocation(
                            cur, replace(ctx, agent_id=agent_id, session_id=session_id),
                            trace_uri, session_id=session_id,
                        )
            _erase_events(cur, self.sql_dialect, ctx.account_id, ctx.user_id, session=session_id)
            cur.execute(
                "SELECT DISTINCT scope_id,run_id,agent_id FROM feedback_log WHERE account_id=%s AND owner_space=%s "
                "AND session_id=%s",
                (ctx.account_id, ctx.user_space_name(), session_id),
            )
            affected = cur.fetchall()
            if affected:
                self._redact_runs(cur, ctx, affected, session=session_id)

    def delete_user(self, ctx):
        with self._user_erasure_cursor(ctx) as cur:
            self.delete_user_in_transaction(cur, ctx.account_id, ctx.user_id, self.sql_dialect)

    @staticmethod
    def delete_user_in_transaction(cur, account_id, user_id, dialect):
        _lock(cur, account_id, dialect)
        _erase_events(cur, dialect, account_id, user_id)
        args = (account_id, f"user:{user_id}")
        if dialect.table_exists(cur, "feedback_sessions"):
            cur.execute("DELETE FROM feedback_sessions WHERE account_id=%s AND owner_space=%s", args)
        cur.execute(
            "DELETE FROM feedback_utility_history WHERE account_id=%s AND scope_id IN "
            "(SELECT scope_id FROM feedback_log WHERE account_id=%s AND owner_space=%s)",
            (account_id, *args),
        )
        cur.execute(
            "DELETE FROM feedback_dependencies WHERE account_id=%s AND owner_space=%s", args
        )
        cur.execute("DELETE FROM feedback_log WHERE account_id=%s AND owner_space=%s", args)
        removed = cur.rowcount
        cur.execute("DELETE FROM feedback_revocations WHERE account_id=%s AND owner_space=%s", args)
        if removed or cur.rowcount:
            _watermark(cur, account_id, advance=True)
