from __future__ import annotations

import argparse
import csv
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from cli.commands import billing as billing_cli


def test_cli_billing_commands_stdlib(monkeypatch, tmp_path, capsys):
    captured: list[tuple[str, str, dict[str, str]]] = []
    csv_content = "account_id,meter_key,credits\r\nacct-1,op.memory.write,12.5\r\n"

    class _FakeResp:
        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_open(self, req, timeout=30.0):
        url = req.full_url
        path = url.split("?", 1)[0]
        captured.append((req.get_method(), url, {key.lower(): value for key, value in req.header_items()}))
        if path.endswith("/summary"):
            return _FakeResp(json.dumps({
                "account_id": "acct-1", "group_by": "meter", "total_credits": 12.5,
                "total_milli_credits": 12500, "event_count": 4, "refresh_pending": True,
                "breakdown": [{"meter_key": "op.memory.write", "credits": 12.5, "events": 4, "input_units": 4096}],
            }))
        if path.endswith("/export"):
            return _FakeResp(csv_content)
        if path.endswith("/quota"):
            return _FakeResp(json.dumps({"action": "allow", "mode": "shadow", "warning": False}))
        if path.endswith("/cost-margin"):
            return _FakeResp(json.dumps({
                "scope": {"account_id": "*"}, "group_by": "account",
                "totals": {"billed_credits": 12.5, "estimated_revenue": 0.0125, "internal_cost": 0.004, "gross_margin_pct": 68.0},
                "breakdown": [{"account": "acct-1", "billed_credits": 12.5, "internal_cost": 0.004, "llm_input_tokens": 4000, "llm_output_tokens": 1000, "embed_tokens": 0, "gross_margin_pct": 68.0}],
            }))
        return _FakeResp(json.dumps({"ok": True}))

    monkeypatch.setattr("cli.commands.billing.urllib.request.OpenerDirector.open", _fake_open)
    parser = argparse.ArgumentParser()
    billing_cli.add_arguments(parser)

    assert billing_cli.run(parser.parse_args([
        "--base-url", "http://127.0.0.1:8090", "--account-id", "actor-account", "--user-id", "admin-user",
        "summary", "--account", "acct-1", "--user", "alice",
    ])) == 0
    summary_output = capsys.readouterr().out
    assert "12.5" in summary_output and "Billing refresh pending." in summary_output
    _, summary_url, actor_headers = captured[0]
    assert actor_headers["x-account-id"] == "actor-account" and actor_headers["x-user-id"] == "admin-user"
    summary_query = parse_qs(urlsplit(summary_url).query)
    assert summary_query["account_id"] == ["acct-1"] and summary_query["user_id"] == ["alice"]
    out_csv = tmp_path / "bill.csv"
    assert billing_cli.run(parser.parse_args(["--base-url", "http://127.0.0.1:8090", "export", "--account", "acct-1", "-o", str(out_csv)])) == 0
    assert out_csv.read_bytes() == csv_content.encode("utf-8")
    with out_csv.open(encoding="utf-8", newline="") as exported:
        assert list(csv.DictReader(exported)) == [
            {"account_id": "acct-1", "meter_key": "op.memory.write", "credits": "12.5"},
        ]
    assert "Exported billing statement" in capsys.readouterr().out
    assert billing_cli.run(parser.parse_args(["--base-url", "http://127.0.0.1:8090", "quota", "--account", "acct-1"])) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "allow"
    assert billing_cli.run(parser.parse_args(["--base-url", "http://127.0.0.1:8090", "cost-margin", "--group-by", "account"])) == 0
    assert len(captured) == 4
    assert billing_cli.run(parser.parse_args([
        "--base-url", "http://127.0.0.1:8090", "--user-id", "admin-user", "summary", "--account", "acct-1",
    ])) == 0
    _, tenant_url, tenant_headers = captured[-1]
    assert tenant_headers["x-user-id"] == "admin-user"
    assert parse_qs(urlsplit(tenant_url).query) == {"account_id": ["acct-1"], "group_by": ["meter"]}
    capsys.readouterr()
    assert billing_cli.run(parser.parse_args(["--base-url", "http://127.0.0.1:8090", "export"])) == 0
    assert capsys.readouterr().out == csv_content


@pytest.mark.parametrize("redirect_status", [307, 308])
def test_cli_reconcile_preserves_same_origin_post(redirect_status, monkeypatch, capsys):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body, self.headers["Content-Type"], self.headers["X-API-Key"]))
            if self.path.endswith("/reconcile"):
                self.send_response(redirect_status)
                self.send_header("Location", "/reconcile-target")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

    requests = []
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    parser = argparse.ArgumentParser()
    billing_cli.add_arguments(parser)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            args = parser.parse_args([
                "--base-url", f"http://127.0.0.1:{server.server_port}", "--api-key", "fixture-key",
                "reconcile", "--account", "acct-1", "--skip-storage-snapshot",
            ])
            assert billing_cli.run(args) == 0
        finally:
            server.shutdown()
            worker.join()
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    body = {"account_id": "acct-1", "from": None, "to": None, "run_storage_snapshot": False}
    assert requests == [
        ("/api/v1/admin/billing/reconcile", body, "application/json", "fixture-key"),
        ("/reconcile-target", body, "application/json", "fixture-key"),
    ]
