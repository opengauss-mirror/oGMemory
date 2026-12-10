"""SQL feedback log, atomic Outbox registration and reversible utility projections."""

from __future__ import annotations

import logging
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime

from core.errors import AccessDeniedError
from core.feedback import (
    Assessment,
    DeliveryItem,
    RetrievalManifest,
    active_assessments,
    contributions,
    digest,
    feedback_scope,
    priority,
    project,
    rebase_users,
)
from core.models import OutboxEvent, RequestContext
from fs.sql_adapter.driver import decode_json_value
from fs.sql_adapter.pool import PoolAdapterMixin
from fs.sql_adapter.schema import ensure_schema

logger = logging.getLogger(__name__)


def _scope(ctx):
    return dict(account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                agent_id=ctx.agent_id, scope_id=feedback_scope(ctx))


def _bind(ctx, data):
    scope = _scope(ctx)
    if not ctx.user_id or not ctx.agent_id or any(data.get(k, v) != v for k, v in scope.items()):
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated scope")
    return data | scope


def scoped_observation(ctx, row):
    uri = row.get("uri", "")
    prefix = f"ctx://{ctx.account_id}/"
    if not uri.startswith(prefix) or row.get("account_id", ctx.account_id) != ctx.account_id:
        raise AccessDeniedError("feedback", ctx.account_id, "unrelated observation")
    parts = uri[len(prefix):].split("/")
    kind = {"users": "user", "agents": "agent", "spaces": "space"}.get(parts[0])
    if kind and len(parts) > 1:
        owner = f"{kind}:{parts[1]}"
        allowed = ctx.visible_owner_spaces or (ctx.user_space_name(), ctx.agent_space_name())
        if owner not in allowed or row.get("owner_space", owner) != owner:
            raise AccessDeniedError("feedback", ctx.account_id, "unrelated owner")
    elif parts[0] == "resources":
        owner = f"resource:{ctx.account_id}"
    else:
        owner = ctx.user_space_name()
    return dict(row, account_id=ctx.account_id, owner_space=owner)


def _lock(cur, account_id, dialect):
    # Serialize projections and erasure with appends, including a late manifest racing a result.
    key = int.from_bytes(bytes.fromhex(digest("feedback", account_id))[:8], "big", signed=True)
    dialect.acquire_xact_lock(cur, key)


def _manifest(row):
    payload, candidates, items = map(decode_json_value, row)
    return dict(payload, candidates=candidates, items=items)


def _enqueue(cur, dialect, account_id, event):
    if event is None:
        return
    if not event.uri.startswith(f"ctx://{account_id}/"):
        raise AccessDeniedError("feedback", account_id, "unrelated outbox event")
    cur.execute(
        "INSERT INTO outbox_events (event_id,event_type,uri,account_id,payload,status,retry_count) "
        "VALUES (%s,%s,%s,%s,%s,%s,0)",
        (event.event_id, event.event_type, event.uri, account_id,
         dialect.driver.adapt_json(event.payload), event.status),
    )
    dialect.notify_outbox(cur, "ogmem_outbox", account_id)


def _erase_events(cur, dialect, account, user, *, session=None, source=None, agent=None):
    sql = ("DELETE FROM outbox_events WHERE account_id=%s "
           "AND event_type IN ('ASSESS_TRACE','REBUILD_UTILITY') "
           f"AND {dialect.json_extract_text('payload', 'context', 'user_id')}=%s")
    args = [account, user]
    for key, value in (("session_id", session), ("agent_id", agent)):
        if value is not None:
            sql += f" AND {dialect.json_extract_text('payload', 'context', key)}=%s"
            args.append(value)
    if source is not None:
        sql += f" AND event_type='ASSESS_TRACE' AND {dialect.json_extract_text('payload', 'key')}=%s"
        args.append(source)
    cur.execute(sql, tuple(args))


def _ordered(rows):
    return sorted(rows, key=lambda r: (r["scope_id"], r["unit_id"], r["task_signature"]))


class SQLFeedbackStore(PoolAdapterMixin):
    migration_read_methods = frozenset({"get_manifest", "outcomes", "utilities"})
    migration_runtime_writes = frozenset({"save_manifest", "save_assessment", "rebuild"})

    def __init__(self, pool, *, ensure=True):
        self._init_pool(pool, None, 0)
        if ensure:
            with self._schema_connection() as conn:
                ensure_schema(conn, self.sql_dialect)

    @contextmanager
    def _cursor(self, ctx, *, write=True, if_present=False):
        with self._connection_transaction(write=write) as conn:
            self.bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                if if_present and not self.sql_dialect.table_exists(cur, "feedback_manifests"):
                    yield None
                    return
                if write:
                    _lock(cur, ctx.account_id, self.sql_dialect)
                yield cur

    def save_manifest(self, ctx, manifest: dict, *, event: OutboxEvent | None = None):
        record = asdict(RetrievalManifest(**_bind(ctx, manifest)))
        record["session_id"] = ctx.session_id
        items = [
            asdict(DeliveryItem(**dict(scoped_observation(ctx, item), agent_id=ctx.agent_id,
                                       scope_id=record["scope_id"])))
            for item in record.pop("items")
        ]
        candidates = [scoped_observation(ctx, c) for c in record.pop("candidates")]
        ids = [item.get("item_id") for item in items]
        if not record.get("retrieval_id") or not all(ids) or len(ids) != len(set(ids)):
            raise ValueError("Invalid retrieval or item identity")
        adapt = self.sql_driver.adapt_json
        run = record.get("run_id", "")
        with self._cursor(ctx) as cur:
            cur.execute("INSERT INTO feedback_manifests "
                        "(account_id,owner_space,agent_id,scope_id,session_id,run_id,retrieval_id,candidates,items,payload) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (*_scope(ctx).values(), ctx.session_id, run, record["retrieval_id"],
                         adapt(candidates), adapt(items), adapt(record)))
            if event and run:
                cur.execute("SELECT 1 FROM feedback_assessments WHERE account_id=%s AND scope_id=%s "
                            "AND run_id=%s LIMIT 1", (ctx.account_id, record["scope_id"], run))
                if cur.fetchone():
                    _enqueue(cur, self.sql_dialect, ctx.account_id, event)

    def get_manifest(self, ctx, retrieval_id: str) -> dict:
        with self._cursor(ctx, write=False) as cur:
            cur.execute("SELECT payload,candidates,items FROM feedback_manifests "
                        "WHERE account_id=%s AND scope_id=%s AND retrieval_id=%s",
                        (ctx.account_id, feedback_scope(ctx), retrieval_id))
            row = cur.fetchone()
            if not row:
                raise AccessDeniedError("feedback", ctx.account_id, "unavailable retrieval")
            return _manifest(row)

    def save_assessment(self, ctx, assessment: dict, *, event: OutboxEvent | None = None,
                        origin_event_id: str = "") -> dict:
        row = asdict(Assessment(**_bind(ctx, assessment)))
        key = digest(row["source_tier"], row["event_id"])
        account, scope = ctx.account_id, row["scope_id"]
        with self._cursor(ctx) as cur:
            # An in-flight worker must never re-create data after its source or session was erased.
            if origin_event_id:
                cur.execute("SELECT 1 FROM outbox_events WHERE account_id=%s AND event_id=%s "
                            "AND event_type='ASSESS_TRACE'", (account, origin_event_id))
                if not cur.fetchone():
                    return {}
            source = row["source_ref"]
            if source:
                if source.startswith("ctx://") and not source.startswith(f"ctx://{account}/"):
                    raise AccessDeniedError("feedback", account, "unrelated source")
                cur.execute("SELECT 1 FROM feedback_revocations WHERE account_id=%s AND scope_id=%s "
                            "AND source_hash IN (%s,%s)", (account, scope, digest(source), digest(source.partition("#")[0])))
                if cur.fetchone():
                    if row["source_tier"] == "tool":
                        return {}
                    raise AccessDeniedError("feedback", account, "revoked source")
            cur.execute("SELECT payload FROM feedback_assessments WHERE account_id=%s AND scope_id=%s "
                        "AND (event_key=%s OR assessment_id=%s)", (account, scope, key, row["assessment_id"]))
            existing = cur.fetchone()
            if existing:
                saved = decode_json_value(existing[0])
                if dict(saved, received_at="") != dict(row, received_at=""):
                    logger.warning("feedback_idempotency_conflict scope=%s event=%s", scope, key)
                    raise ValueError("Conflicting feedback event")
                return saved
            if row["retrieval_id"]:
                cur.execute("SELECT run_id,items FROM feedback_manifests WHERE account_id=%s "
                            "AND scope_id=%s AND retrieval_id=%s", (account, scope, row["retrieval_id"]))
                match = cur.fetchone()
                if (not match or match[0] != row["run_id"] or
                        (row["item_id"] and not any(i.get("returned") and i["item_id"] == row["item_id"]
                                                    for i in decode_json_value(match[1])))):
                    raise AccessDeniedError("feedback", account, "unrelated retrieval")
            parent = row["supersedes_id"]
            if parent:
                cur.execute("SELECT payload FROM feedback_assessments WHERE account_id=%s AND scope_id=%s "
                            "AND (assessment_id=%s OR supersedes_id=%s)", (account, scope, parent, parent))
                found = [decode_json_value(r[0]) for r in cur.fetchall()]
                if not found:
                    raise AccessDeniedError("feedback", account, "unavailable parent")
                identity = ("subject_type", "subject_id", "source_tier", "run_id", "phase", "retrieval_id", "item_id")
                if len(found) != 1 or any(found[0][k] != row[k] for k in identity):
                    raise ValueError("Feedback revisions must reference the current same-subject event")
            row["received_at"] = datetime.now(UTC).isoformat()
            cur.execute("INSERT INTO feedback_assessments "
                        "(account_id,owner_space,agent_id,scope_id,session_id,run_id,assessment_id,"
                        "event_key,supersedes_id,source_ref,payload) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (*_scope(ctx).values(), ctx.session_id, row["run_id"], row["assessment_id"], key,
                         parent, row["source_ref"], self.sql_driver.adapt_json(row)))
            _enqueue(cur, self.sql_dialect, account, event)
            return row

    @staticmethod
    def _events(cur, account, scope):
        cur.execute("SELECT payload,session_id FROM feedback_assessments WHERE account_id=%s AND scope_id=%s",
                    (account, scope))
        return [dict(decode_json_value(row), session_id=session) for row, session in cur.fetchall()]

    @staticmethod
    def _erase_chains(cur, account, scope, events, revoked):
        # Removing either side of a revision must not reactivate an older outcome.
        linked = defaultdict(list)
        for event in events:
            parent, child = event["supersedes_id"], event["assessment_id"]
            if parent:
                linked[parent].append(child)
                linked[child].append(parent)
        pending = list(revoked)
        while pending:
            identity = pending.pop()
            for related in linked[identity]:
                if related not in revoked:
                    revoked.add(related)
                    pending.append(related)
            cur.execute("DELETE FROM feedback_assessments WHERE account_id=%s AND scope_id=%s "
                        "AND assessment_id=%s", (account, scope, identity))

    def outcomes(self, ctx, trace_uri) -> dict:
        with self._cursor(ctx, write=False) as cur:
            events = active_assessments(self._events(cur, ctx.account_id, feedback_scope(ctx)))
            return {e["phase"]: e["verdict"] for e in sorted(events, key=priority)
                    if e["subject_type"] == "task" and e["source_ref"] == trace_uri}

    def _rebuild(self, cur, ctx, scope):
        account, agent = ctx.account_id, ctx.agent_id
        events = self._events(cur, account, scope)
        cur.execute("SELECT payload,candidates,items FROM feedback_manifests "
                    "WHERE account_id=%s AND scope_id=%s ORDER BY retrieval_id", (account, scope))
        manifests = [_manifest(r) for r in cur.fetchall()]
        cur.execute("DELETE FROM feedback_contributions WHERE account_id=%s AND scope_id=%s",
                    (account, scope))
        samples = contributions(ctx, manifests, events)
        for sample in samples:
            anonymous = sample.copy()
            del anonymous["owner_space"]
            cur.execute("INSERT INTO feedback_contributions "
                        "(account_id,owner_space,agent_id,scope_id,assessment_id,unit_id,payload) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (account, ctx.agent_space_name(), agent, scope, sample["assessment_id"],
                         sample["unit_id"], self.sql_driver.adapt_json(anonymous)))
        cur.execute("DELETE FROM feedback_utilities WHERE account_id=%s AND scope_id=%s",
                    (account, scope))
        for row in project(samples):
            if row["scope_id"] != scope:
                continue
            # Private counts remain independent of the revocable Agent prior.
            del row["q"], row["inherited_weight"]
            cur.execute("INSERT INTO feedback_utilities "
                        "(account_id,owner_space,agent_id,scope_id,unit_id,task_signature,payload) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (account, ctx.user_space_name(), agent, scope, row["unit_id"],
                         row["task_signature"], self.sql_driver.adapt_json(row)))

    def rebuild(self, ctx) -> list[dict]:
        if ctx.visible_owner_spaces and ctx.agent_space_name() not in ctx.visible_owner_spaces:
            return []
        with self._cursor(ctx) as cur:
            self._rebuild(cur, ctx, feedback_scope(ctx))
            return self._utilities(cur, ctx)

    def utilities(self, ctx) -> list[dict]:
        if ctx.visible_owner_spaces and ctx.agent_space_name() not in ctx.visible_owner_spaces:
            return []
        with self._cursor(ctx, write=False) as cur:
            return self._utilities(cur, ctx)

    @staticmethod
    def _utilities(cur, ctx):
        # A single statement observes one consistent snapshot even during concurrent erasure.
        # Aggregate only anonymous contributions, never another user's private utility rows.
        cur.execute("SELECT 0,payload FROM feedback_contributions WHERE account_id=%s AND agent_id=%s "
                    "UNION ALL SELECT 1,payload FROM feedback_utilities WHERE account_id=%s AND scope_id=%s",
                    (ctx.account_id, ctx.agent_id, ctx.account_id, feedback_scope(ctx)))
        anonymous, private = [], []
        for user_row, payload in cur.fetchall():
            (private if user_row else anonymous).append(decode_json_value(payload))
        rows = project(anonymous) + private
        rebase_users(rows)
        return _ordered(rows)

    def revoke_source(self, ctx, source_ref: str):
        if not source_ref:
            raise ValueError("Missing source reference")
        scope = feedback_scope(ctx)
        with self._cursor(ctx) as cur:
            _erase_events(cur, self.sql_dialect, ctx.account_id, ctx.user_id, source=source_ref,
                          agent=ctx.agent_id)
            cur.execute("SELECT 1 FROM feedback_revocations WHERE account_id=%s AND scope_id=%s AND source_hash=%s",
                        (ctx.account_id, scope, digest(source_ref)))
            if not cur.fetchone():
                cur.execute("INSERT INTO feedback_revocations "
                            "(account_id,owner_space,agent_id,scope_id,session_id,source_hash) "
                            "VALUES (%s,%s,%s,%s,%s,%s)",
                            (*_scope(ctx).values(), ctx.session_id, digest(source_ref)))
            events = self._events(cur, ctx.account_id, scope)
            revoked = {e["assessment_id"] for e in events
                       if e["source_ref"] == source_ref or e["source_ref"].startswith(source_ref + "#")}
            self._erase_chains(cur, ctx.account_id, scope, events, revoked)
            self._rebuild(cur, ctx, scope)

    def delete_session(self, ctx, session_id: str):
        with self._cursor(ctx, if_present=True) as cur:
            if cur is None:
                return
            _erase_events(cur, self.sql_dialect, ctx.account_id, ctx.user_id, session=session_id)
            args = (ctx.account_id, ctx.user_space_name(), session_id)
            where = " WHERE account_id=%s AND owner_space=%s AND session_id=%s"
            cur.execute("SELECT agent_id,scope_id FROM feedback_assessments" + where +
                        " UNION SELECT agent_id,scope_id FROM feedback_manifests" + where, args + args)
            affected = cur.fetchall()
            cur.execute("DELETE FROM feedback_revocations" + where, args)
            cur.execute("DELETE FROM feedback_manifests" + where, args)
            for agent, scope in affected:
                events = self._events(cur, ctx.account_id, scope)
                revoked = {e["assessment_id"] for e in events if e["session_id"] == session_id}
                self._erase_chains(cur, ctx.account_id, scope, events, revoked)
                self._rebuild(cur, RequestContext(ctx.account_id, ctx.user_id, agent, session_id, ""), scope)

    def delete_user(self, ctx):
        with self._cursor(ctx) as cur:
            self.delete_user_in_transaction(cur, ctx.account_id, ctx.user_id, self.sql_dialect)

    @staticmethod
    def delete_user_in_transaction(cur, account_id, user_id, dialect):
        _lock(cur, account_id, dialect)
        _erase_events(cur, dialect, account_id, user_id)
        args = (account_id, f"user:{user_id}")
        where = " WHERE account_id=%s AND owner_space=%s"
        cur.execute("SELECT DISTINCT scope_id FROM feedback_assessments" + where, args)
        affected = cur.fetchall()
        cur.execute("DELETE FROM feedback_assessments" + where, args)
        cur.execute("DELETE FROM feedback_manifests" + where, args)
        cur.execute("DELETE FROM feedback_revocations" + where, args)
        cur.execute("DELETE FROM feedback_utilities" + where, args)
        for (scope,) in affected:
            cur.execute("DELETE FROM feedback_contributions WHERE account_id=%s AND scope_id=%s",
                        (account_id, scope))
