from dataclasses import replace
from datetime import UTC, datetime

import pytest

from billing.models import CreditUsageEvent, MeterKey
from billing.sql_store import SQLBillingStore
from billing.trace_state import trace_event_scope, trace_id_hash
from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect
from tests.unit.billing.test_sql_store import _RecordingPool


@pytest.mark.parametrize("dialect", [OpenGaussDialect(), PostgreSQLDialect()])
@pytest.mark.parametrize("version", [0, 1])
def test_trace_pricing_reads_and_updates_projection_under_account_lock(dialect, version):
    account = "trace-account"
    prior = trace_id_hash("last-hour")
    fresh = trace_id_hash("this-hour")
    event = CreditUsageEvent(
        account_id=account,
        stage="trace_ingest",
        meter_key=MeterKey.OP_TRACE_INGEST,
        idempotency_key="same-hour-companion",
        occurred_at=datetime(2026, 12, 8, 10, 0, tzinfo=UTC),
        input_units=50,
        milli_credits=0,
        rate_card_version=version,
        metadata={"trace_id_hashes": [fresh]},
    )
    scope = trace_event_scope(event)
    first = replace(
        event, event_id="first", idempotency_key="first-half",
        milli_credits=1000, metadata={"trace_id_hashes": [prior]},
    )
    replay = replace(first, event_id="replayed")
    ledger_row = (
        first.event_id, first.idempotency_key, first.occurred_at, first.account_id, first.user_id,
        first.agent_id, first.session_id, first.trace_id, first.transport, first.stage, first.meter_key,
        first.billing_mode, first.input_units, first.unit_name, first.milli_credits, first.rate_card_version,
        first.metadata,
    )
    pool = _RecordingPool(
        dialect,
        responses=[
            [], [], [], [ledger_row], [], {"rowcount": 0}, [], [], [],
            [(prior,)], [(scope, version, 50, 1000)], [ledger_row], [(event.event_id,)],
        ],
    )
    store = SQLBillingStore(pool=pool, ensure_tables=False)

    def price(seen, totals):
        assert seen == {prior}
        assert totals == {scope: {version: (50, 1000)}}
        return [replay, event]

    assert store.write_trace_events(account, {prior, fresh}, {scope}, price) == 1
    commands = [sql for sql, _ in pool.log]
    lock = next(i for i, sql in enumerate(commands) if "pg_advisory_xact_lock(" in sql)
    read = next(i for i, sql in enumerate(commands) if "trace_hash = ANY(" in sql)
    ledger = next(i for i, sql in enumerate(commands) if "idempotency_key = ANY(" in sql)
    write = next(i for i, sql in enumerate(commands) if "INTO billing_credit_events" in sql)
    hydrate, project = (i for i, sql in enumerate(commands) if sql.startswith("UPDATE billing_trace_totals"))
    account_lock = commands.index("SELECT pg_advisory_xact_lock_shared(%s)")
    assert account_lock < lock < hydrate < read < ledger < write < project
    assert pool.log[hydrate][1] == (50, 1000, account, scope, version)
    assert pool.log[ledger][1] == (account, [first.idempotency_key, event.idempotency_key])
    assert pool.log[project][1] == (50, 0, account, scope, version)
