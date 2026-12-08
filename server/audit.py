"""Minimal audit logging for V1 control-plane actions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from server.control_plane_store import ControlPlaneStore


@dataclass
class AuditLog:
    log_id: str
    actor: str
    target: str
    action: str
    timestamp: str
    result: str
    trace_id: str
    details: dict


class AuditService:
    def __init__(self, store: ControlPlaneStore, billing_logs: Callable[[str], list[dict]] | None = None):
        self._store = store
        self._billing_logs = billing_logs

    def record(
        self,
        account_id: str,
        *,
        actor: str,
        target: str,
        action: str,
        result: str,
        trace_id: str,
        details: dict | None = None,
    ) -> AuditLog:
        event = AuditLog(
            log_id=str(uuid4()),
            actor=actor,
            target=target,
            action=action,
            timestamp=datetime.now(UTC).isoformat(),
            result=result,
            trace_id=trace_id,
            details=details or {},
        )
        path = self._store.audit_logs_path(account_id)
        payload = self._store.read_json(path, {"events": []})
        payload.setdefault("events", []).append(asdict(event))
        self._store.write_json(path, payload)
        return event

    def list_logs(self, account_id: str) -> list[dict]:
        payload = self._store.read_json(self._store.audit_logs_path(account_id), {"events": []})
        events = payload.get("events", [])
        if self._billing_logs is None:
            return events
        by_id = {entry["log_id"]: entry for entry in [*events, *self._billing_logs(account_id)]}
        return sorted(by_id.values(), key=lambda entry: entry["timestamp"])

    def get_log(self, account_id: str, log_id: str) -> dict | None:
        for entry in self.list_logs(account_id):
            if entry.get("log_id") == log_id:
                return entry
        return None
