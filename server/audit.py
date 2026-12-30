# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Minimal audit logging for V1 control-plane actions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from server.control_plane_store import ControlPlaneStore


@dataclass(frozen=True, slots=True)
class IdentityAuditContext:
    actor: str = "system"
    action: str | None = None
    target: str | None = None
    trace_id: str = ""
    result: str = "success"
    details: dict | None = None

    @classmethod
    def coerce(cls, audit: IdentityAuditContext | dict | None) -> IdentityAuditContext:
        return audit if isinstance(audit, cls) else cls(**(audit or {}))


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


def supports_identity_audit(store) -> bool:
    return getattr(store, "transactional_identity_audit", False) is True


def identity_audit_kwargs(store, audit: IdentityAuditContext | dict | None):
    return {"audit": audit} if supports_identity_audit(store) else {}


def build_audit_log(*, actor, target, action, result, trace_id, details=None) -> AuditLog:
    return AuditLog(
        log_id=str(uuid4()),
        actor=actor,
        target=target,
        action=action,
        timestamp=datetime.now(UTC).isoformat(),
        result=result,
        trace_id=trace_id,
        details=details or {},
    )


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
        event = build_audit_log(actor=actor, target=target, action=action, result=result,
                                trace_id=trace_id, details=details)
        append = getattr(self._store, "append_audit_log", None)
        if append is not None:
            append(account_id, asdict(event))
            return event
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
