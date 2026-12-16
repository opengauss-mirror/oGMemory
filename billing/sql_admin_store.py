"""SQL BillingStore ROOT administration, reconciliation, and Phase-2 ledger mixin."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any

from billing.models import (
    MILLI_CREDITS_PER_CREDIT,
    AccountSubscription,
    BillingPlan,
    CreditLedgerEntry,
    RateCardPublicationExpiredError,
    RateCardRule,
    StorageSnapshot,
    TokenKind,
    ensure_utc,
    iso_utc,
    micros_to_amount,
    milli_credits_to_credits,
    utc_now,
    validate_milli_credits,
)
from billing.rate_edit import RateCardEdit, RateCardEditConflictError
from billing.store import VALID_COST_MARGIN_GROUP_BY, floor_day, floor_hour
from fs.sql_adapter.tenant_fence import InactiveAccountError

logger = logging.getLogger("ogmem.billing.sql_store")


def _advisory_lock_key(namespace: str, *parts: str) -> int:
    payload = ":".join((namespace, *parts))
    return int.from_bytes(hashlib.blake2b(payload.encode("utf-8"), digest_size=8).digest(), "big", signed=True)


_PRICING_PUBLICATION_LOCK = _advisory_lock_key("billing_pricing_publication")
_RATE_CATALOG_PUBLICATION_LOCK = _advisory_lock_key("billing_rate_catalog", "revision")
_RATE_CARD_STAGING_LOCK = _advisory_lock_key("billing_rate_catalog", "stage")
_RATE_CARD_COLUMNS = (
    "rate_card_id, version, card_kind, meter_key, match_provider, match_model, "
    "base_milli_credits, unit_step, step_milli_credits, internal_cost_micros, "
    "currency, metric, label, quota_exempt, pricing_version, effective_from, effective_to"
)


def _encode_ledger_cursor(created_at: datetime, ledger_id: str) -> str:
    raw = json.dumps({"t": iso_utc(created_at), "id": ledger_id}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_ledger_cursor(cursor: Any) -> tuple[datetime, str]:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("invalid cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid cursor") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid cursor")
    ts_raw, lid_raw = data.get("t"), data.get("id")
    if not (isinstance(ts_raw, str) and isinstance(lid_raw, str) and lid_raw):
        raise ValueError("invalid cursor")
    try:
        return ensure_utc(ts_raw), lid_raw
    except Exception as exc:
        raise ValueError("invalid cursor") from exc


def _json_param(value: Any) -> Any:
    try:
        from psycopg2.extras import Json

        return Json(value)
    except ImportError:
        return json.dumps(value, ensure_ascii=False)


def _decode_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def _plan_from_row(row: Any) -> BillingPlan:
    return BillingPlan(
        plan_id=str(row[0]), name=str(row[1]), billing_mode=str(row[2] or "managed"),
        monthly_milli_credits=int(row[3] or 0), rate_card_id=str(row[4] or "default"),
        quota_policy=_decode_json(row[5], {}), is_active=bool(row[6]), created_at=ensure_utc(row[7]),
    )


def _sub_from_row(row: Any) -> AccountSubscription:
    return AccountSubscription(
        account_id=str(row[0]), plan_id=str(row[1]), billing_mode=str(row[2] or "managed"),
        status=str(row[3] or "active"), milli_credit_balance=0 if row[4] is None else int(row[4]),
        alert_threshold_pct=80 if row[5] is None else int(row[5]), quota_overrides=_decode_json(row[6], {}),
        webhook_url=str(row[7] or ""), updated_at=ensure_utc(row[8]),
    )


def _ledger_from_row(row: Any) -> CreditLedgerEntry:
    return CreditLedgerEntry(
        ledger_id=str(row[0]), account_id=str(row[1]), idempotency_key=str(row[2]),
        entry_type=str(row[3]), delta_milli_credits=int(row[4] or 0), balance_after=int(row[5] or 0),
        ref_type=str(row[6] or ""), ref_id=str(row[7] or ""), note=str(row[8] or ""),
        created_at=ensure_utc(row[9]),
    )


def _ledger_entry_for_key(cur: Any, entry: CreditLedgerEntry) -> CreditLedgerEntry | None:
    cur.execute(
        "SELECT ledger_id, account_id, idempotency_key, entry_type, delta_milli_credits, "
        "balance_after, ref_type, ref_id, note, created_at "
        "FROM billing_credit_ledger WHERE account_id = %s AND idempotency_key = %s",
        (entry.account_id, entry.idempotency_key),
    )
    row = cur.fetchone()
    return _ledger_from_row(row) if row else None


class _SQLBillingAdminMixin:
    """ROOT cost-margin, rate-card, reconciliation, plan, subscription, and ledger SQL methods."""

    def _known_accounts_on_cursor(self, cur: Any) -> list[str]:
        accounts: set[str] = set()
        for table in ("cp_accounts", "billing_account_subscriptions", "billing_known_accounts", "billing_internal_cost_events"):
            if self._pool.sql_dialect.table_exists(cur, table):
                cur.execute(f"SELECT DISTINCT account_id FROM {table}")
                for row in cur.fetchall() or []:
                    if row and row[0]:
                        accounts.add(str(row[0]))
        return sorted(accounts)

    def query_cost_margin(
        self,
        *,
        account_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        group_by: str = "account",
        credit_price_micros: int = 1000,
    ) -> dict[str, Any]:
        if group_by not in VALID_COST_MARGIN_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_COST_MARGIN_GROUP_BY)}")
        if isinstance(credit_price_micros, bool) or not isinstance(credit_price_micros, int) or credit_price_micros < 0:
            raise ValueError("credit_price_micros must be a non-negative integer")
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else utc_now()
        groups: dict[str, dict[str, Any]] = {}

        def _ensure_group(gkey: str) -> dict[str, Any]:
            if gkey not in groups:
                groups[gkey] = {
                    group_by: gkey, "billed_milli_credits": 0, "internal_cost_micros": 0,
                    "llm_input_tokens": 0, "llm_output_tokens": 0, "llm_cache_read_tokens": 0,
                    "llm_cache_write_tokens": 0, "embed_tokens": 0, "local_cache_hits": 0,
                    "estimated_events": 0, "credit_events": 0, "provider_events": 0,
                }
            return groups[gkey]

        total_billed_milli = total_cost_micros = 0
        total_tokens_by_kind: dict[str, int] = defaultdict(int)
        token_fields = {
            TokenKind.LLM_INPUT: "llm_input_tokens",
            TokenKind.LLM_OUTPUT: "llm_output_tokens",
            TokenKind.LLM_CACHE_READ: "llm_cache_read_tokens",
            TokenKind.LLM_CACHE_WRITE: "llm_cache_write_tokens",
            TokenKind.EMBED: "embed_tokens",
        }

        if start_dt is None or start_dt <= end_dt:
            with self._connection(write=False) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    # 1. Read internal dark-ledger events (ROOT-only, no RLS)
                    c_clauses, c_params = ["1=1"], []
                    if account_id:
                        c_clauses.append("account_id = %s")
                        c_params.append(account_id)
                    if start_dt:
                        c_clauses.append("occurred_at >= %s")
                        c_params.append(start_dt)
                    c_clauses.append("occurred_at <= %s")
                    c_params.append(end_dt)
                    cur.execute(
                        "SELECT account_id, stage, model, token_kind, currency, COALESCE(SUM(tokens), 0)::bigint, "
                        "COALESCE(SUM(internal_cost_micros), 0)::bigint, COUNT(*)::bigint, "
                        "COALESCE(SUM(CASE WHEN local_cache_hit THEN 1 ELSE 0 END), 0)::bigint, "
                        "COALESCE(SUM(CASE WHEN estimated THEN 1 ELSE 0 END), 0)::bigint "
                        f"FROM billing_internal_cost_events WHERE {' AND '.join(c_clauses)} "
                        "GROUP BY account_id, stage, model, token_kind, currency",
                        c_params,
                    )
                    seen_cost_accounts: set[str] = set()
                    non_usd_currencies: set[str] = set()
                    cost_rows = cur.fetchall() or []
                    for _, _, _, _, curr, *_ in cost_rows:
                        curr_code = str(curr or "USD").strip().upper() or "USD"
                        if curr_code != "USD":
                            non_usd_currencies.add(curr_code)
                    if non_usd_currencies:
                        raise ValueError(
                            "query_cost_margin only supports USD internal costs; unsupported currencies: "
                            + ", ".join(sorted(non_usd_currencies))
                        )
                    for acct, stg, mod, tkind, _curr, toks, cmicros, cnt, hits, est in cost_rows:
                        acct_s = str(acct or "")
                        if acct_s:
                            seen_cost_accounts.add(acct_s)
                        cm, tk = int(cmicros or 0), int(toks or 0)
                        total_cost_micros += cm
                        total_tokens_by_kind[str(tkind)] += tk
                        gkey = acct_s if group_by == "account" else (str(stg or "unknown") if group_by == "stage" else str(mod or "unknown"))
                        bucket = _ensure_group(gkey)
                        bucket["internal_cost_micros"] += cm
                        bucket["provider_events"] += int(cnt or 0)
                        bucket["local_cache_hits"] += int(hits or 0)
                        bucket["estimated_events"] += int(est or 0)
                        if (field := token_fields.get(str(tkind))) is not None:
                            bucket[field] += tk

                    # 2. Read billed credits per account inside the SAME REPEATABLE READ snapshot
                    base_accounts = [account_id] if account_id else self._known_accounts_on_cursor(cur)
                    for acct in sorted(set(base_accounts) | seen_cost_accounts):
                        self._bind_tenant(cur, acct)
                        b_clauses, b_params = ["account_id = %s"], [acct]
                        s_clauses, s_params = ["account_id = %s"], [acct]
                        if start_dt:
                            b_clauses.append("occurred_at >= %s")
                            b_params.append(start_dt)
                            s_clauses.append("snapshot_hour >= %s")
                            s_params.append(start_dt)
                        b_clauses.append("occurred_at <= %s")
                        b_params.append(end_dt)
                        s_clauses.append("snapshot_hour <= %s")
                        s_params.append(end_dt)
                        cur.execute(
                            "SELECT stage, COUNT(*)::bigint, COALESCE(SUM(milli_credits), 0)::bigint "
                            f"FROM billing_credit_events WHERE {' AND '.join(b_clauses)} GROUP BY stage",
                            b_params,
                        )
                        for stg, cnt, milli in cur.fetchall() or []:
                            m = int(milli or 0)
                            total_billed_milli += m
                            gkey = acct if group_by == "account" else (str(stg or "unknown") if group_by == "stage" else "__credits__")
                            bucket = _ensure_group(gkey)
                            bucket["billed_milli_credits"] += m
                            bucket["credit_events"] += int(cnt or 0)

                        cur.execute(
                            "SELECT COUNT(*)::bigint, COALESCE(SUM(milli_credits), 0)::bigint "
                            f"FROM billing_storage_snapshots WHERE {' AND '.join(s_clauses)}",
                            s_params,
                        )
                        row = cur.fetchone()
                        if row and (int(row[0] or 0) > 0 or int(row[1] or 0) > 0):
                            m = int(row[1] or 0)
                            total_billed_milli += m
                            gkey = acct if group_by == "account" else ("storage_snapshot" if group_by == "stage" else "__storage__")
                            bucket = _ensure_group(gkey)
                            bucket["billed_milli_credits"] += m
                            bucket["credit_events"] += int(row[0] or 0)

        def _finalize(row: dict[str, Any]) -> dict[str, Any]:
            bm, cost = int(row["billed_milli_credits"]), int(row["internal_cost_micros"])
            rev = (bm * credit_price_micros + MILLI_CREDITS_PER_CREDIT // 2) // MILLI_CREDITS_PER_CREDIT
            margin = rev - cost
            return {
                **row,
                "billed_credits": milli_credits_to_credits(bm),
                "estimated_revenue_micros": rev,
                "estimated_revenue": micros_to_amount(rev),
                "internal_cost": micros_to_amount(cost),
                "gross_margin_micros": margin,
                "gross_margin": micros_to_amount(margin),
                "gross_margin_pct": round((margin / rev) * 100.0, 2) if rev > 0 else None,
            }

        breakdown = [
            _finalize(item)
            for item in sorted(
                groups.values(),
                key=lambda r: (-int(r["internal_cost_micros"]), -int(r["billed_milli_credits"]), str(r[group_by])),
            )
        ]
        total_rev = (total_billed_milli * credit_price_micros + MILLI_CREDITS_PER_CREDIT // 2) // MILLI_CREDITS_PER_CREDIT
        total_margin = total_rev - total_cost_micros
        return {
            "scope": {"account_id": account_id or "*"},
            "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "group_by": group_by,
            "currency": "USD",
            "credit_price_micros": credit_price_micros,
            "totals": {
                "billed_milli_credits": total_billed_milli,
                "billed_credits": milli_credits_to_credits(total_billed_milli),
                "estimated_revenue_micros": total_rev,
                "estimated_revenue": micros_to_amount(total_rev),
                "internal_cost_micros": total_cost_micros,
                "internal_cost": micros_to_amount(total_cost_micros),
                "gross_margin_micros": total_margin,
                "gross_margin": micros_to_amount(total_margin),
                "gross_margin_pct": round((total_margin / total_rev) * 100.0, 2) if total_rev > 0 else None,
                "tokens": dict(total_tokens_by_kind),
            },
            "breakdown": breakdown,
        }

    # ------------------------------------------------------------------
    # Rate cards
    # ------------------------------------------------------------------

    def list_rate_cards(
        self,
        rate_card_id: str | None = None,
        *,
        card_kind: str | None = None,
        active_only: bool = False,
    ) -> list[RateCardRule]:
        self.get_rate_catalog_revision()
        clauses, params = ["1=1"], []
        if rate_card_id:
            clauses.append("rate_card_id = %s")
            params.append(rate_card_id)
        if card_kind:
            clauses.append("card_kind = %s")
            params.append(card_kind)
        if active_only:
            clauses.append("effective_from <= statement_timestamp() AND (effective_to IS NULL OR effective_to > statement_timestamp())")

        with self._connection(write=False) as conn:
            with conn.cursor() as cur:
                if active_only:
                    self._pool.sql_dialect.acquire_shared_xact_lock(cur, _RATE_CATALOG_PUBLICATION_LOCK)
                cur.execute(
                    f"SELECT {_RATE_CARD_COLUMNS} FROM billing_rate_cards "
                    f"WHERE {' AND '.join(clauses)} ORDER BY rate_card_id ASC, card_kind ASC, version DESC, meter_key ASC",
                    params,
                )
                rows = cur.fetchall() or []

        rules = [self._rate_rule_from_row(row) for row in rows]
        if active_only:
            chosen: dict[tuple[str, str, str, str, str], RateCardRule] = {}
            for rule in rules:
                rkey = (rule.rate_card_id, rule.card_kind, rule.meter_key, rule.match_provider, rule.match_model)
                prev = chosen.get(rkey)
                if prev is None or (rule.version, rule.effective_from) > (prev.version, prev.effective_from):
                    chosen[rkey] = rule
            rules = sorted(
                chosen.values(),
                key=lambda r: (r.rate_card_id, r.card_kind, -r.version, r.meter_key, r.match_provider, r.match_model),
            )
        return rules

    @staticmethod
    def _rate_rule_from_row(r: Any) -> RateCardRule:
        return RateCardRule(
            rate_card_id=str(r[0]), version=int(r[1]), card_kind=str(r[2]), meter_key=str(r[3]),
            match_provider=str(r[4] or "*"), match_model=str(r[5] or "*"),
            base_milli_credits=int(r[6] or 0), unit_step=max(1, int(r[7] or 1)),
            step_milli_credits=int(r[8] or 0), internal_cost_micros=int(r[9] or 0),
            currency=str(r[10] or "USD"), metric=r[11], label=r[12], quota_exempt=r[13],
            pricing_version=r[14], effective_from=ensure_utc(r[15]), effective_to=ensure_utc(r[16]) if r[16] is not None else None,
        )

    def _edited_rate_on_cursor(self, cur: Any, edit: RateCardEdit) -> RateCardRule:
        where = (
            "WHERE rate_card_id = %s AND meter_key = %s AND match_provider = %s AND match_model = %s "
            "AND card_kind = 'credit_rule'"
        )
        cur.execute("SELECT 1 FROM billing_pending_rate_cards " + where + " LIMIT 1", edit.key)
        if cur.fetchone() is not None:
            raise RateCardEditConflictError("a publication for this rate is pending; refresh pricing")
        cur.execute(f"SELECT {_RATE_CARD_COLUMNS} FROM billing_rate_cards " + where, edit.key)
        rules = [self._rate_rule_from_row(row) for row in cur.fetchall()]
        cur.execute("SELECT clock_timestamp()")
        return edit.replacement(rules, ensure_utc(cur.fetchone()[0]))

    def publish_rate_cards(
        self, rules: list[RateCardRule], *, preserve_version: bool = False, edit: RateCardEdit | None = None,
        audit: tuple[str, dict[str, Any]] | None = None,
    ) -> int:
        from psycopg2 import DataError, IntegrityError

        if not rules and edit is None:
            raise ValueError("at least one rate card rule is required")
        now = utc_now()
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                dialect.acquire_xact_lock(cur, _RATE_CARD_STAGING_LOCK)
                if edit is not None:
                    rules = [self._edited_rate_on_cursor(cur, edit)]
                target_pairs = sorted({(r.rate_card_id, r.card_kind) for r in rules})
                ordered_rules = sorted(
                    rules,
                    key=lambda r: (
                        r.rate_card_id, r.card_kind, r.version, r.meter_key,
                        r.match_provider, r.match_model, ensure_utc(r.effective_from),
                    ),
                )

                if preserve_version:
                    target_version = max(r.version for r in ordered_rules)
                else:
                    current_max = 0
                    for rc_id, ckind in target_pairs:
                        cur.execute(
                            """
                            SELECT GREATEST(
                                COALESCE((SELECT MAX(version) FROM billing_rate_cards
                                          WHERE rate_card_id = %s AND card_kind = %s), 0),
                                COALESCE((SELECT version FROM billing_rate_card_versions
                                          WHERE rate_card_id = %s AND card_kind = %s), 0)
                            )
                            """,
                            (rc_id, ckind, rc_id, ckind),
                        )
                        row = cur.fetchone()
                        current_max = max(current_max, int(row[0] or 0) if row else 0)
                    target_version = current_max + 1

                prepared: list[tuple] = []
                seen_pks: set[tuple[str, int, str, str, str, str]] = set()
                versions: dict[tuple[str, str], int] = {}
                for rule in ordered_rules:
                    ver = int(rule.version) if preserve_version else target_version
                    eff_from = ensure_utc(rule.effective_from) if preserve_version else max(now, ensure_utc(rule.effective_from))
                    eff_to = ensure_utc(rule.effective_to) if rule.effective_to is not None else None
                    if eff_to is not None and eff_to <= eff_from:
                        raise ValueError("effective_to must be after effective_from")
                    pk = (rule.rate_card_id, ver, rule.card_kind, rule.meter_key, rule.match_provider, rule.match_model)
                    if pk in seen_pks:
                        raise ValueError(f"duplicate rate card rule in publish batch: {pk}")
                    seen_pks.add(pk)
                    pair = (rule.rate_card_id, rule.card_kind)
                    versions[pair] = max(versions.get(pair, 0), ver)
                    prepared.append((
                        *pk, rule.base_milli_credits, rule.unit_step, rule.step_milli_credits,
                        rule.internal_cost_micros, rule.currency, rule.metric, rule.label, rule.quota_exempt,
                        rule.pricing_version, eff_from, eff_to,
                    ))
                cur.execute("SELECT nextval(pg_get_serial_sequence('billing_pending_rate_cards', 'batch_id'))")
                batch_id = cur.fetchone()[0]
                for rule in prepared:
                    try:
                        cur.execute(
                            f"INSERT INTO billing_pending_rate_cards (batch_id, preserve_version, {_RATE_CARD_COLUMNS}) "
                            f"VALUES ({', '.join(['%s'] * (len(rule) + 2))}) "
                            "RETURNING rate_card_id, card_kind, meter_key, match_provider, match_model, currency",
                            (batch_id, preserve_version, *rule),
                        )
                    except (DataError, IntegrityError) as exc:
                        raise ValueError("rate card rule exceeds the billing database field constraints") from exc
                    if cur.fetchone() != (rule[0], *rule[2:6], rule[10]):
                        raise ValueError("rate card identifiers must fit the billing database field widths")
                if audit is not None:
                    account_id, record = audit
                    log_id = record["log_id"]
                    dialect.insert_audit_log(cur, (
                        log_id, account_id, record["actor"], record["target"], "billing.policy.update_pending",
                        ensure_utc(record["timestamp"]), "pending", record["trace_id"],
                        _json_param({**record["details"], "version": target_version}),
                    ))
                    if cur.rowcount != 1:
                        raise RuntimeError("could not reserve rate edit audit receipt")
                    cur.execute("UPDATE billing_pending_rate_cards SET audit_log_id = %s WHERE batch_id = %s",
                                (log_id, batch_id))
                for (card_id, kind), version in versions.items():
                    cur.execute(
                        "UPDATE billing_rate_card_versions SET version = GREATEST(version, %s) "
                        "WHERE rate_card_id = %s AND card_kind = %s",
                        (version, card_id, kind),
                    )
                    if cur.rowcount == 0:
                        cur.execute(
                            "INSERT INTO billing_rate_card_versions (rate_card_id, card_kind, version) VALUES (%s, %s, %s)",
                            (card_id, kind, version),
                        )
        self._activate_pending_rate_cards(batch_id)
        return target_version

    def _activate_pending_rate_cards(self, requested_batch: int | None = None) -> int:
        dialect = self._pool.sql_dialect
        expired = None
        with self._connection(write=True) as conn, conn.cursor() as cur:
            dialect.acquire_xact_lock(cur, _RATE_CATALOG_PUBLICATION_LOCK)
            cur.execute(
                f"DELETE FROM billing_pending_rate_cards RETURNING batch_id, preserve_version, {_RATE_CARD_COLUMNS}, audit_log_id"
            )
            pending = sorted(cur.fetchall(), key=lambda row: row[0])
            if pending:
                for batch_id, group in groupby(pending, key=lambda row: row[0]):
                    rules = list(group)
                    preserve_version = rules[0][1]
                    cur.execute("SELECT clock_timestamp()")
                    now = ensure_utc(cur.fetchone()[0])
                    expired_rules = sum(row[-2] is not None and row[-2] <= now for row in rules)
                    if audit_log_id := rules[0][-1]:
                        expired_edit = expired_rules and not preserve_version
                        cur.execute(
                            "UPDATE cp_audit_logs SET action = %s, result = %s, timestamp = %s WHERE log_id = %s",
                            ("billing.policy.update_expired" if expired_edit else "billing.policy.updated",
                             "expired" if expired_edit else "success", now, audit_log_id),
                        )
                    if expired_rules and not preserve_version:
                        cur.execute(
                            "INSERT INTO billing_expired_rate_card_batches VALUES (%s, %s, %s)",
                            (batch_id, rules[0][3], expired_rules),
                        )
                        continue
                    for _, _, *rule, _audit_log_id in rules:
                        start, end = rule[-2:]
                        start = start if preserve_version else max(start, now)
                        card_id, _, kind, meter, provider, model = rule[:6]
                        if not preserve_version and end is None:
                            cur.execute(
                                "UPDATE billing_rate_cards SET effective_to = %s "
                                "WHERE rate_card_id = %s AND card_kind = %s AND meter_key = %s "
                                "AND match_provider = %s AND match_model = %s "
                                "AND effective_from < %s AND (effective_to IS NULL OR effective_to > %s)",
                                (start, card_id, kind, meter, provider, model, start, start),
                            )
                        dialect.upsert_billing_rate_card(cur, (*rule[:-2], start, end))
                cur.execute("UPDATE billing_rate_catalog SET revision = revision + 1 WHERE catalog_id = 1 RETURNING revision")
                if (row := cur.fetchone()) is None:
                    cur.execute("INSERT INTO billing_rate_catalog (catalog_id, revision) VALUES (1, 1)")
                    row = (1,)
            else:
                cur.execute("SELECT revision FROM billing_rate_catalog WHERE catalog_id = 1")
                row = cur.fetchone()
            if requested_batch is not None:
                cur.execute(
                    "SELECT version, expired_rule_count FROM billing_expired_rate_card_batches WHERE batch_id = %s",
                    (requested_batch,),
                )
                expired = cur.fetchone()
        if expired:
            raise RateCardPublicationExpiredError(*expired)
        return int(row[0]) if row else 0

    def list_rate_edit_audit(self, account_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor() as cur:
            if not self._pool.sql_dialect.table_exists(cur, "cp_audit_logs"):
                return []
            cur.execute(
                "SELECT log_id, actor, target, action, timestamp, result, trace_id, details FROM cp_audit_logs "
                "WHERE account_id = %s AND action IN ('billing.policy.updated', 'billing.policy.update_expired') "
                "ORDER BY timestamp, log_id",
                (account_id,),
            )
            return [
                {"log_id": row[0], "actor": row[1], "target": row[2], "action": row[3], "timestamp": iso_utc(row[4]),
                 "result": row[5], "trace_id": row[6], "details": _decode_json(row[7], {})}
                for row in cur.fetchall()
            ]

    def get_rate_catalog_revision(self) -> int:
        with self._connection(write=False) as conn, conn.cursor() as cur:
            self._pool.sql_dialect.acquire_shared_xact_lock(cur, _RATE_CATALOG_PUBLICATION_LOCK)
            cur.execute(
                "SELECT COALESCE((SELECT revision FROM billing_rate_catalog WHERE catalog_id = 1), 0), "
                "EXISTS (SELECT 1 FROM billing_pending_rate_cards)"
            )
            row = cur.fetchone()
        return self._activate_pending_rate_cards() if row[1] else int(row[0])

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    def reconcile_rollups(
        self,
        *,
        account_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else None
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            return {"ok": True, "accounts_reconciled": 0, "events_replayed": 0}

        hour_lo = floor_hour(start_dt) if start_dt else None
        hour_hi = floor_hour(end_dt) if end_dt else None
        day_lo = floor_day(start_dt) if start_dt else None
        day_hi = floor_day(end_dt) if end_dt else None
        scan_hi_excl = (day_hi + timedelta(days=1)) if day_hi is not None else None
        bounded = start_dt is not None or end_dt is not None

        replayed = reconciled = 0
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                accounts = [account_id] if account_id else self._known_accounts_on_cursor(cur)
                for acct in sorted(set(accounts)):
                    if not self._bind_writable_account(cur, acct):
                        continue
                    dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_rollup_account", acct))
                    if not bounded:
                        cur.execute("DELETE FROM billing_usage_rollups WHERE account_id = %s", (acct,))
                    else:
                        for gran, b_lo, b_hi in (("hour", hour_lo, hour_hi), ("day", day_lo, day_hi)):
                            d_clauses, d_params = ["account_id = %s", "granularity = %s"], [acct, gran]
                            if b_lo is not None:
                                d_clauses.append("bucket_start >= %s")
                                d_params.append(b_lo)
                            if b_hi is not None:
                                d_clauses.append("bucket_start <= %s")
                                d_params.append(b_hi)
                            cur.execute(f"DELETE FROM billing_usage_rollups WHERE {' AND '.join(d_clauses)}", d_params)

                    ev_clauses, ev_params = ["account_id = %s"], [acct]
                    s_clauses, s_params = ["account_id = %s"], [acct]
                    if day_lo is not None:
                        ev_clauses.append("occurred_at >= %s")
                        ev_params.append(day_lo)
                        s_clauses.append("snapshot_hour >= %s")
                        s_params.append(day_lo)
                    if scan_hi_excl is not None:
                        ev_clauses.append("occurred_at < %s")
                        ev_params.append(scan_hi_excl)
                        s_clauses.append("snapshot_hour < %s")
                        s_params.append(scan_hi_excl)

                    cur.execute(
                        "SELECT 'credit'::varchar, occurred_at, user_id::varchar, agent_id::varchar, "
                        "stage::varchar, meter_key::varchar, input_units::bigint, milli_credits::bigint, 0::bigint "
                        f"FROM billing_credit_events WHERE {' AND '.join(ev_clauses)} "
                        "UNION ALL "
                        "SELECT 'internal'::varchar, occurred_at, user_id::varchar, agent_id::varchar, "
                        "stage::varchar, token_kind::varchar, 0::bigint, 0::bigint, internal_cost_micros::bigint "
                        f"FROM billing_internal_cost_events WHERE {' AND '.join(ev_clauses)} "
                        "UNION ALL "
                        "SELECT 'storage'::varchar, snapshot_hour, ''::varchar, ''::varchar, "
                        "'storage_snapshot'::varchar, resource_type::varchar, "
                        "(CASE WHEN resource_type = 'vector_index' THEN object_count ELSE logical_bytes END)::bigint, "
                        "milli_credits::bigint, 0::bigint "
                        f"FROM billing_storage_snapshots WHERE {' AND '.join(s_clauses)}",
                        [*ev_params, *ev_params, *s_params],
                    )
                    deltas: dict[tuple[datetime, str, str, str, str, str, str], list[int]] = {}
                    for kind, occ, uid, aid, stg, key_raw, units, milli, cmicros in cur.fetchall() or []:
                        ts = ensure_utc(occ)
                        if kind == "credit":
                            mkey, ev_cnt = str(key_raw), 1
                        elif kind == "internal":
                            mkey, ev_cnt = TokenKind.METER_BY_KIND.get(str(key_raw), f"internal.{key_raw}"), 0
                        else:
                            mkey = StorageSnapshot(snapshot_hour=ts, account_id=acct, resource_type=str(key_raw)).meter_key
                            ev_cnt = 1
                        h_b, d_b = floor_hour(ts), floor_day(ts)
                        in_hour = (hour_lo is None or h_b >= hour_lo) and (hour_hi is None or h_b <= hour_hi)
                        in_day = (day_lo is None or d_b >= day_lo) and (day_hi is None or d_b <= day_hi)
                        if not (in_hour or in_day):
                            continue
                        vals = (ev_cnt, int(units or 0), int(milli or 0), int(cmicros or 0))
                        for active, gran, bucket in ((in_hour, "hour", h_b), (in_day, "day", d_b)):
                            if not active:
                                continue
                            rkey = (bucket, gran, acct, str(uid or ""), str(aid or ""), str(stg), mkey)
                            acc = deltas.get(rkey)
                            if acc is None:
                                deltas[rkey] = list(vals)
                            else:
                                for idx in range(4):
                                    acc[idx] += vals[idx]
                        replayed += 1
                    self._flush_rollup_deltas(cur, deltas)
                    reconciled += 1

        return {"ok": True, "accounts_reconciled": reconciled, "events_replayed": replayed}

    # ------------------------------------------------------------------
    # Phase 2 ready: plans, subscriptions, append-only credit ledger
    # ------------------------------------------------------------------

    def _ensure_plan_exists_locked(self, cur: Any, plan_id: str, billing_mode: str) -> None:
        dialect = self._pool.sql_dialect
        dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_plan", plan_id))
        cur.execute("SELECT 1 FROM billing_plans WHERE plan_id = %s", (plan_id,))
        if cur.fetchone() is None:
            dialect.upsert_billing_plan(
                cur, (plan_id, plan_id.title(), billing_mode, 0, "default", _json_param({}), True, utc_now())
            )

    def upsert_plan(self, plan: BillingPlan, *, only_if_absent: bool = False) -> BillingPlan:
        plan.validate_quota()
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_plan", plan.plan_id))
                if only_if_absent and (existing := self._get_plan_on_cursor(cur, plan.plan_id)) is not None:
                    return existing
                dialect.upsert_billing_plan(
                    cur,
                    (
                        plan.plan_id, plan.name, plan.billing_mode, int(plan.monthly_milli_credits),
                        plan.rate_card_id, _json_param(plan.quota_policy), bool(plan.is_active),
                        ensure_utc(plan.created_at),
                    ),
                )
        self._activate_committed_pricing()
        return plan

    @staticmethod
    def _get_plan_on_cursor(cur: Any, plan_id: str) -> BillingPlan | None:
        cur.execute(
            "SELECT plan_id, name, billing_mode, monthly_milli_credits, rate_card_id, "
            "quota_policy, is_active, created_at FROM billing_plans WHERE plan_id = %s",
            (plan_id,),
        )
        row = cur.fetchone()
        return _plan_from_row(row) if row else None

    def get_plan(self, plan_id: str) -> BillingPlan | None:
        with self._connection() as conn, conn.cursor() as cur:
            return self._get_plan_on_cursor(cur, plan_id)

    def list_plans(self) -> list[BillingPlan]:
        with self._connection(write=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT plan_id, name, billing_mode, monthly_milli_credits, rate_card_id, "
                    "quota_policy, is_active, created_at FROM billing_plans ORDER BY plan_id ASC"
                )
                rows = cur.fetchall() or []
        return [_plan_from_row(r) for r in rows]

    def upsert_subscription(self, subscription: AccountSubscription) -> AccountSubscription:
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                if not self._bind_writable_account(cur, subscription.account_id):
                    raise InactiveAccountError("Tenant account is being deleted or deleted")
                dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_wallet", subscription.account_id))
                subscription.validate_quota()
                cur.execute(
                    "SELECT milli_credit_balance FROM billing_account_subscriptions "
                    "WHERE account_id = %s FOR UPDATE",
                    (subscription.account_id,),
                )
                existing_bal = cur.fetchone()
                balance_to_write = (
                    int(existing_bal[0])
                    if existing_bal is not None
                    else subscription.milli_credit_balance
                )
                self._ensure_plan_exists_locked(cur, subscription.plan_id, subscription.billing_mode)
                dialect.upsert_billing_subscription(
                    cur,
                    (
                        subscription.account_id, subscription.plan_id, subscription.billing_mode,
                        subscription.status, balance_to_write,
                        int(subscription.alert_threshold_pct), _json_param(subscription.quota_overrides),
                        subscription.webhook_url,
                    ),
                )
                dialect.touch_billing_account(cur, subscription.account_id)
                cur.execute(
                    "SELECT account_id, plan_id, billing_mode, status, milli_credit_balance, "
                    "alert_threshold_pct, quota_overrides, webhook_url, updated_at "
                    "FROM billing_account_subscriptions WHERE account_id = %s",
                    (subscription.account_id,),
                )
                row = cur.fetchone()
        self._activate_committed_pricing()
        return _sub_from_row(row) if row else subscription

    def get_subscription(self, account_id: str) -> AccountSubscription | None:
        with self._connection(write=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT account_id, plan_id, billing_mode, status, milli_credit_balance, "
                    "alert_threshold_pct, quota_overrides, webhook_url, updated_at "
                    "FROM billing_account_subscriptions WHERE account_id = %s",
                    (account_id,),
                )
                row = cur.fetchone()
        return _sub_from_row(row) if row else None

    def _activate_committed_pricing(self) -> None:
        from psycopg2.errors import UndefinedTable

        try:
            with self._connection(write=True) as conn, conn.cursor() as cur:
                self._publish_pricing_on_cursor(cur)
        except UndefinedTable:
            return

    def _publish_pricing_on_cursor(self, cur: Any) -> None:
        self._pool.sql_dialect.acquire_xact_lock(cur, _PRICING_PUBLICATION_LOCK)
        cur.execute(
            """
            WITH activation AS (SELECT clock_timestamp() AS published_at),
            activated_plans AS (
                UPDATE billing_plan_pricing_history p SET effective_from = activation.published_at
                FROM activation WHERE p.effective_from IS NULL RETURNING p.revision_id
            )
            UPDATE billing_subscription_pricing_history s SET effective_from = activation.published_at
            FROM activation WHERE s.effective_from IS NULL
            """
        )

    @staticmethod
    def _select_account_pricing_at(cur: Any, account_id: str, when: datetime) -> Any:
        cur.execute(
            """
            WITH active_subscription AS (
                SELECT plan_id, billing_mode FROM (
                    SELECT plan_id, billing_mode FROM billing_subscription_pricing_history
                    WHERE account_id = %s AND effective_from <= %s
                    ORDER BY effective_from DESC, revision_id DESC LIMIT 1
                ) historical
                UNION ALL
                SELECT live.plan_id, live.billing_mode FROM billing_account_subscriptions live
                WHERE live.account_id = %s AND NOT EXISTS (
                    SELECT 1 FROM billing_subscription_pricing_history WHERE account_id = live.account_id
                )
            )
            SELECT active.billing_mode, COALESCE(
                (SELECT rate_card_id FROM billing_plan_pricing_history
                 WHERE plan_id = active.plan_id AND effective_from <= %s
                 ORDER BY effective_from DESC, revision_id DESC LIMIT 1),
                (SELECT live.rate_card_id FROM billing_plans live
                 WHERE live.plan_id = active.plan_id AND NOT EXISTS (
                     SELECT 1 FROM billing_plan_pricing_history WHERE plan_id = live.plan_id
                 )),
                'default'
            ),
            EXISTS (SELECT 1 FROM billing_plan_pricing_history WHERE effective_from IS NULL)
                OR EXISTS (SELECT 1 FROM billing_subscription_pricing_history WHERE effective_from IS NULL)
            FROM (SELECT 1) base LEFT JOIN active_subscription active ON TRUE
            """,
            (account_id, when, account_id, when),
        )
        return cur.fetchone()

    def get_account_pricing_at(self, account_id: str, occurred_at: datetime) -> tuple[str, str] | None:
        from psycopg2.errors import UndefinedTable

        when = ensure_utc(occurred_at)
        try:
            with self._connection() as conn, conn.cursor() as cur:
                self._pool.sql_dialect.acquire_shared_xact_lock(cur, _PRICING_PUBLICATION_LOCK)
                row = self._select_account_pricing_at(cur, account_id, when)
            if row[2]:
                with self._connection(write=True) as conn, conn.cursor() as cur:
                    self._publish_pricing_on_cursor(cur)
                    row = self._select_account_pricing_at(cur, account_id, when)
        except UndefinedTable:
            with self._connection(write=False) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT s.billing_mode, p.rate_card_id FROM billing_account_subscriptions s "
                    "LEFT JOIN billing_plans p ON p.plan_id = s.plan_id WHERE s.account_id = %s",
                    (account_id,),
                )
                row = cur.fetchone()
        return (str(row[0] or "managed"), str(row[1] or "default")) if row and row[0] is not None else None

    def append_ledger_entry(self, entry: CreditLedgerEntry) -> tuple[CreditLedgerEntry, AccountSubscription]:
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                if not self._bind_writable_account(cur, entry.account_id):
                    raise InactiveAccountError("Tenant account is being deleted or deleted")
                dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_wallet", entry.account_id))
                delta = validate_milli_credits(entry.delta_milli_credits, field="delta_milli_credits")
                cur.execute(
                    "SELECT account_id, plan_id, billing_mode, status, milli_credit_balance, "
                    "alert_threshold_pct, quota_overrides, webhook_url, updated_at "
                    "FROM billing_account_subscriptions WHERE account_id = %s FOR UPDATE",
                    (entry.account_id,),
                )
                row = cur.fetchone()
                created_subscription = row is None
                if created_subscription:
                    self._ensure_plan_exists_locked(cur, "free", "managed")
                    sub = AccountSubscription(account_id=entry.account_id, plan_id="free")
                    dialect.upsert_billing_subscription(
                        cur,
                        (
                            sub.account_id, sub.plan_id, sub.billing_mode, sub.status, 0,
                            sub.alert_threshold_pct, _json_param(sub.quota_overrides), sub.webhook_url,
                        ),
                    )
                else:
                    sub = _sub_from_row(row)

                try:
                    new_balance = validate_milli_credits(sub.milli_credit_balance + delta, field="milli_credit_balance")
                except ValueError:
                    existing = _ledger_entry_for_key(cur, entry)
                    if existing is not None:
                        return existing, sub
                    raise
                inserted = dialect.insert_billing_ledger_entry(
                    cur,
                    (
                        entry.ledger_id, entry.account_id, entry.idempotency_key, entry.entry_type,
                        delta, new_balance, entry.ref_type, entry.ref_id,
                        entry.note, ensure_utc(entry.created_at),
                    ),
                )
                if not inserted:
                    return _ledger_entry_for_key(cur, entry) or entry, sub

                cur.execute(
                    "UPDATE billing_account_subscriptions SET milli_credit_balance = %s, updated_at = NOW() "
                    "WHERE account_id = %s",
                    (new_balance, entry.account_id),
                )
                dialect.touch_billing_account(cur, entry.account_id)
                recorded = CreditLedgerEntry(
                    ledger_id=entry.ledger_id, account_id=entry.account_id, idempotency_key=entry.idempotency_key,
                    entry_type=entry.entry_type, delta_milli_credits=delta,
                    balance_after=new_balance, ref_type=entry.ref_type, ref_id=entry.ref_id,
                    note=entry.note, created_at=entry.created_at,
                )
                updated_sub = AccountSubscription(
                    account_id=sub.account_id, plan_id=sub.plan_id, billing_mode=sub.billing_mode,
                    status=sub.status, milli_credit_balance=new_balance,
                    alert_threshold_pct=sub.alert_threshold_pct, quota_overrides=dict(sub.quota_overrides),
                    webhook_url=sub.webhook_url, updated_at=utc_now(),
                )
        if created_subscription:
            self._activate_committed_pricing()
        return recorded, updated_sub

    def list_ledger_entries(
        self,
        account_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(limit, bool):
            raise ValueError("limit must be an integer")
        limit = max(1, min(1000, int(limit)))
        cursor_key = _decode_ledger_cursor(cursor) if (cursor is not None and cursor != "") else None
        with self._connection(write=False) as conn:
            with conn.cursor() as cur:
                self._bind_tenant(cur, account_id)
                clauses, params = ["account_id = %s"], [account_id]
                if cursor_key is not None:
                    clauses.append("(created_at < %s OR (created_at = %s AND ledger_id < %s))")
                    params.extend([cursor_key[0], cursor_key[0], cursor_key[1]])
                params.append(limit + 1)
                cur.execute(
                    "SELECT ledger_id, account_id, idempotency_key, entry_type, delta_milli_credits, "
                    "balance_after, ref_type, ref_id, note, created_at FROM billing_credit_ledger "
                    f"WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, ledger_id DESC LIMIT %s",
                    params,
                )
                rows = cur.fetchall() or []
        truncated, page_rows = len(rows) > limit, rows[:limit]
        entries = [_ledger_from_row(r).to_dict() for r in page_rows]
        next_cursor = (
            _encode_ledger_cursor(ensure_utc(page_rows[-1][9]), str(page_rows[-1][0]))
            if truncated and page_rows
            else None
        )
        return {
            "account_id": account_id,
            "entries": entries,
            "count": len(entries),
            "limit": limit,
            "truncated": truncated,
            "next_cursor": next_cursor,
        }
