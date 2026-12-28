"""CLI commands for inspecting Memory Credits billing, exports, and ROOT cost margins."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def add_arguments(parser: Any) -> None:
    """Attach ``ogmem billing`` arguments and subcommands."""
    parser.add_argument(
        "--base-url",
        default=None,
        help=(
            "oGMemory HTTP base URL (default: OGMEM_HTTP_BASE_URL, "
            "OGMEM_SERVER_URL, or http://127.0.0.1:8090)"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key (default: OGMEM_MCP_API_KEY or OG_AUTH_API_KEY)",
    )
    parser.add_argument("--account-id", default=None, help="Caller account ID header")
    parser.add_argument("--user-id", default=None, help="Caller user ID header")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output raw JSON")

    sub = parser.add_subparsers(dest="billing_action", required=True)

    p_summary = sub.add_parser("summary", help="Show credit billing summary and breakdown")
    p_summary.add_argument("--account", default=None, help="Target account_id filter")
    p_summary.add_argument("--user", default=None, help="Target user_id filter")
    p_summary.add_argument("--from", dest="start", default=None, help="Period start (ISO-8601)")
    p_summary.add_argument("--to", dest="end", default=None, help="Period end (ISO-8601)")
    p_summary.add_argument(
        "--group-by",
        choices=["meter", "stage", "user", "agent", "session"],
        default="meter",
        help="Breakdown dimension (default: meter)",
    )

    p_usage = sub.add_parser("usage", help="Show hourly/daily trends or raw credit events")
    p_usage.add_argument("--account", default=None, help="Target account_id filter")
    p_usage.add_argument("--user", default=None, help="Target user_id filter")
    p_usage.add_argument("--from", dest="start", default=None, help="Period start (ISO-8601)")
    p_usage.add_argument("--to", dest="end", default=None, help="Period end (ISO-8601)")
    p_usage.add_argument(
        "--granularity",
        choices=["hour", "day", "raw"],
        default="day",
        help="Bucket granularity (default: day)",
    )
    p_usage.add_argument("--limit", type=int, default=100, help="Max raw events per page")
    p_usage.add_argument("--cursor", default=None, help="Pagination cursor for raw events")
    p_usage.add_argument("--meter", default=None, help="Filter by meter_key")
    p_usage.add_argument("--stage", default=None, help="Filter by stage")

    p_storage = sub.add_parser("storage", help="Show tenant storage snapshots and storage credits")
    p_storage.add_argument("--account", default=None, help="Target account_id filter")
    p_storage.add_argument("--from", dest="start", default=None, help="Period start (ISO-8601)")
    p_storage.add_argument("--to", dest="end", default=None, help="Period end (ISO-8601)")

    p_export = sub.add_parser("export", help="Export credit billing statement (CSV or JSON)")
    p_export.add_argument("--account", default=None, help="Target account_id filter")
    p_export.add_argument("--user", default=None, help="Target user_id filter")
    p_export.add_argument("--from", dest="start", default=None, help="Period start (ISO-8601)")
    p_export.add_argument("--to", dest="end", default=None, help="Period end (ISO-8601)")
    p_export.add_argument(
        "--format",
        dest="export_format",
        choices=["csv", "json"],
        default="csv",
        help="Export format (default: csv)",
    )
    p_export.add_argument("-o", "--output", default=None, help="Write output to file path")

    p_quota = sub.add_parser("quota", help="Show current credit quota status")
    p_quota.add_argument("--account", default=None, help="Target account_id filter")

    p_margin = sub.add_parser(
        "cost-margin", help="[ROOT] Compare billed credits vs internal model cost & margin"
    )
    p_margin.add_argument("--account", default=None, help="Target account_id filter")
    p_margin.add_argument("--from", dest="start", default=None, help="Period start (ISO-8601)")
    p_margin.add_argument("--to", dest="end", default=None, help="Period end (ISO-8601)")
    p_margin.add_argument(
        "--group-by",
        choices=["account", "stage", "model"],
        default="account",
        help="Breakdown dimension (default: account)",
    )

    p_rates = sub.add_parser("rate-cards", help="[ROOT] List configured credit & cost rate cards")
    p_rates.add_argument("--rate-card-id", default=None)
    p_rates.add_argument("--card-kind", choices=["credit_rule", "internal_cost"], default=None)
    p_rates.add_argument("--active-only", action="store_true")

    p_reconcile = sub.add_parser(
        "reconcile", help="[ROOT] Trigger storage snapshot and rollup reconciliation"
    )
    p_reconcile.add_argument("--account", default=None, help="Optional single account_id")
    p_reconcile.add_argument("--from", dest="start", default=None)
    p_reconcile.add_argument("--to", dest="end", default=None)
    p_reconcile.add_argument(
        "--skip-storage-snapshot",
        action="store_true",
        help="Rebuild rollups without taking a fresh storage snapshot",
    )


def _http_origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    port = parts.port
    if port is None:
        port = {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname, port


class _BillingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _http_origin(req.full_url) != _http_origin(newurl):
            raise urllib.error.HTTPError(req.full_url, code, "Billing redirect changes origin", headers, fp)
        method = req.get_method()
        if method not in {"GET", "HEAD"}:
            if code not in {307, 308}:
                raise urllib.error.HTTPError(req.full_url, code, f"Billing redirect loses {method} body", headers, fp)
            return urllib.request.Request(
                newurl, data=req.data, headers=req.headers, origin_req_host=req.origin_req_host,
                unverifiable=True, method=method,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _BillingClient:
    def __init__(self, base_url: str, headers: dict[str, str]) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self._opener = urllib.request.build_opener(_BillingRedirectHandler())

    @classmethod
    def from_args(cls, args: Any) -> _BillingClient:
        base_url = (
            args.base_url
            or os.environ.get("OGMEM_HTTP_BASE_URL")
            or os.environ.get("OGMEM_SERVER_URL")
            or "http://127.0.0.1:8090"
        )
        headers: dict[str, str] = {}
        api_key = (
            args.api_key
            or os.environ.get("OGMEM_MCP_API_KEY")
            or os.environ.get("OG_AUTH_API_KEY")
        )
        account_id = args.account_id or os.environ.get("OGMEM_ACCOUNT_ID")
        user_id = args.user_id or os.environ.get("OGMEM_USER_ID")
        for key, value in (
            ("X-API-Key", api_key),
            ("X-Account-ID", account_id),
            ("X-User-ID", user_id),
        ):
            if value:
                headers[key] = str(value)
        return cls(base_url, headers)

    def _request_text(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> str:
        url = f"{self.base_url}{path}"
        clean = {k: str(v) for k, v in (params or {}).items() if v is not None}
        if clean:
            url = f"{url}?{urllib.parse.urlencode(clean)}"
        headers = dict(self.headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            finally:
                exc.close()
            msg = f"HTTP {exc.code} {exc.reason}"
            if detail:
                msg = f"{msg}: {detail}"
            raise RuntimeError(msg) from exc

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        text = self._request_text("GET", path, params=params, timeout=30.0)
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("oGMemory returned a non-object billing response")
        return payload

    def get_text(self, path: str, params: dict[str, Any] | None = None) -> str:
        return self._request_text("GET", path, params=params, timeout=60.0)

    def post_json(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        text = self._request_text("POST", path, body=body or {}, timeout=60.0)
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("oGMemory returned a non-object billing response")
        return payload


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _render_summary_table(payload: dict[str, Any]) -> None:
    print(
        f"Account: {payload.get('account_id')} | "
        f"Total Credits: {payload.get('total_credits', 0)} "
        f"({payload.get('total_milli_credits', 0)} milli-credits) | "
        f"Events: {payload.get('event_count', 0)}"
    )
    if payload.get("refresh_pending"):
        print("Billing refresh pending.")
    breakdown = payload.get("breakdown") or []
    if not breakdown:
        print("  (no credit usage recorded in period)")
        return
    group_by = payload.get("group_by", "meter")
    key_field = {
        "meter": "meter_key",
        "stage": "stage",
        "user": "user_id",
        "agent": "agent_id",
        "session": "session_id",
    }.get(group_by, "meter_key")
    print(f"{key_field:<24} {'events':>8} {'input_units':>14} {'credits':>12}")
    print("-" * 62)
    for row in breakdown:
        label = str(row.get(key_field) or "<empty>")
        print(
            f"{label:<24} {int(row.get('events', 0)):>8} "
            f"{int(row.get('input_units', 0)):>14} {float(row.get('credits', 0)):>12.3f}"
        )


def _render_cost_margin_table(payload: dict[str, Any]) -> None:
    totals = payload.get("totals") or {}
    margin_pct = totals.get("gross_margin_pct")
    margin_str = f"{margin_pct:.2f}%" if margin_pct is not None else "n/a"
    print(
        f"Scope: {(payload.get('scope') or {}).get('account_id', '*')} | "
        f"Billed Credits: {totals.get('billed_credits', 0)} | "
        f"Est Revenue: ${totals.get('estimated_revenue', 0):.6f} | "
        f"Internal Cost: ${totals.get('internal_cost', 0):.6f} | "
        f"Gross Margin: {margin_str}"
    )
    breakdown = payload.get("breakdown") or []
    if not breakdown:
        print("  (no records)")
        return
    group_by = payload.get("group_by", "account")
    print(
        f"{group_by:<24} {'credits':>10} {'cost($)':>12} {'llm_in':>10} "
        f"{'llm_out':>10} {'embed':>10} {'margin%':>9}"
    )
    print("-" * 92)
    for row in breakdown:
        label = str(row.get(group_by) or "<empty>")
        mp = row.get("gross_margin_pct")
        mp_s = f"{mp:.2f}%" if mp is not None else "n/a"
        print(
            f"{label:<24} {float(row.get('billed_credits', 0)):>10.3f} "
            f"{float(row.get('internal_cost', 0)):>12.6f} "
            f"{int(row.get('llm_input_tokens', 0)):>10} "
            f"{int(row.get('llm_output_tokens', 0)):>10} "
            f"{int(row.get('embed_tokens', 0)):>10} {mp_s:>9}"
        )


def run(args: Any) -> int:
    try:
        client = _BillingClient.from_args(args)
        action = args.billing_action
        as_json = bool(getattr(args, "as_json", False))

        if action == "summary":
            payload = client.get_json(
                "/api/v1/billing/summary",
                {
                    "account_id": args.account,
                    "user_id": args.user,
                    "from": args.start,
                    "to": args.end,
                    "group_by": args.group_by,
                },
            )
            if as_json:
                _print_json(payload)
            else:
                _render_summary_table(payload)
        elif action == "usage":
            payload = client.get_json(
                "/api/v1/billing/usage",
                {
                    "account_id": args.account,
                    "user_id": args.user,
                    "from": args.start,
                    "to": args.end,
                    "granularity": args.granularity,
                    "limit": args.limit,
                    "cursor": args.cursor,
                    "meter_key": args.meter,
                    "stage": args.stage,
                },
            )
            _print_json(payload)
        elif action == "storage":
            payload = client.get_json(
                "/api/v1/billing/storage",
                {
                    "account_id": args.account,
                    "from": args.start,
                    "to": args.end,
                },
            )
            _print_json(payload)
        elif action == "export":
            params = {
                "account_id": args.account,
                "user_id": args.user,
                "from": args.start,
                "to": args.end,
                "format": args.export_format,
            }
            content = client.get_text("/api/v1/billing/export", params)
            if args.output:
                out_path = Path(args.output)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(content, encoding="utf-8", newline="")
                print(f"Exported billing statement to {out_path}")
            elif args.export_format == "csv" and getattr(sys.stdout, "buffer", None) is not None:
                sys.stdout.buffer.write(content.encode("utf-8"))
            else:
                print(content, end="" if content.endswith("\n") else "\n")
        elif action == "quota":
            payload = client.get_json(
                "/api/v1/billing/quota",
                {"account_id": args.account},
            )
            _print_json(payload)
        elif action == "cost-margin":
            payload = client.get_json(
                "/api/v1/admin/billing/cost-margin",
                {
                    "account_id": args.account,
                    "from": args.start,
                    "to": args.end,
                    "group_by": args.group_by,
                },
            )
            if as_json:
                _print_json(payload)
            else:
                _render_cost_margin_table(payload)
        elif action == "rate-cards":
            payload = client.get_json(
                "/api/v1/admin/billing/rate-cards",
                {
                    "rate_card_id": args.rate_card_id,
                    "card_kind": args.card_kind,
                    "active_only": "true" if args.active_only else None,
                },
            )
            _print_json(payload)
        elif action == "reconcile":
            payload = client.post_json(
                "/api/v1/admin/billing/reconcile",
                {
                    "account_id": args.account,
                    "from": args.start,
                    "to": args.end,
                    "run_storage_snapshot": not bool(args.skip_storage_snapshot),
                },
            )
            _print_json(payload)
        else:
            raise ValueError(f"unknown billing action: {action}")
        return 0
    except (ValueError, OSError, RuntimeError, urllib.error.URLError) as exc:
        print(f"ogmem billing: {exc}", file=sys.stderr)
        return 1
