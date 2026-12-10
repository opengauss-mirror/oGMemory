from __future__ import annotations

from datetime import timedelta

import pytest
from psycopg2.extras import RealDictCursor

from server.api_keys import APIKeyManager
from server.sql_control_plane_store import SQLControlPlaneStore
from tests.integration.test_memorybot_store import session, store

pytestmark = pytest.mark.integration


def due_schedule(store, account, due=None):
    session(store, account)
    with store.transaction(account, "u") as tx:
        due = due or tx.now()
        tx.insert("bot_schedule", {
            "schedule_id": "weekly", "session_id": "s", "name": "Status",
            "task_input": {"text": "Status"}, "accepted_authz": {}, "timezone": "UTC",
            "rule": {"type": "once", "at": due.isoformat()}, "next_run_at": due,
        })
    return due


@pytest.mark.parametrize("mode,operator", [("allow", "= ANY"), ("deny", "<> ALL")])
def test_deployment_scope_applies_to_schedule_and_task_discovery(monkeypatch, mode, operator, store):
    account = "scheduled-" + mode
    selection = [account] if mode == "allow" else ["reserved-worker"]
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", mode + ":" + ",".join(selection))
    scans = []

    class ObservedCursor(RealDictCursor):
        def execute(self, query, args=None):
            result = super().execute(query, args)
            executed = self.query.decode()
            if (executed.startswith("SELECT account_id,schedule_id,next_run_at FROM bot_schedule")
                    or executed.startswith("SELECT account_id,task_id,kind,session_id,created_at FROM bot_task")):
                scans.append((executed, args))
            return result

    monkeypatch.setattr("memorybot.store.RealDictCursor", ObservedCursor)
    from core.tenant_selection import TenantSelection

    store._tenant_selection = TenantSelection.from_environment()
    now = due_schedule(store, account)
    scheduled, = (task for task in store.trigger_due(now) if task["account_id"] == account)
    claimed = store.claim("selection-worker", account_id=account)
    assert claimed["account_id"] == scheduled["account_id"] == account
    assert claimed["task_id"] == scheduled["task_id"]
    store.finish(account, claimed["task_id"], claimed["owner_id"], claimed["attempt"], result={})
    assert len(scans) == 2
    for query, parameters in scans:
        assert f"account_id {operator}(" in query
        assert selection in parameters



def test_first_due_page_schedules_active_account(monkeypatch, store):
    from core.tenant_selection import TenantSelection

    earlier, ready = "earlier-schedule", "ready-schedule"
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", f"allow:{earlier},{ready}")
    store._tenant_selection = TenantSelection.from_environment()
    control = SQLControlPlaneStore(pool=store.pool, control_plane_only=True)
    keys = APIKeyManager(control)
    with store.transaction(None) as tx:
        now = tx.now()
    for account, minutes in ((earlier, 2), (ready, 1)):
        keys.create_account(account, "u")
        due_schedule(store, account, now - timedelta(minutes=minutes))
    with store.transaction(None) as tx:
        tx.cursor.execute("UPDATE cp_accounts SET status='suspended' WHERE account_id=%s", (earlier,))
    try:
        created = store.trigger_due(now, limit=1)
        assert [task["account_id"] for task in created] == [ready]
        claimed = store.claim("selection-worker")
        assert claimed["task_id"] == created[0]["task_id"]
        store.finish(ready, claimed["task_id"], claimed["owner_id"], claimed["attempt"], result={})
    finally:
        with store.transaction(None) as tx:
            tx.cursor.execute("UPDATE cp_accounts SET status='active' WHERE account_id=%s", (earlier,))
