"""Sanitized diagnostics for persisted migration jobs."""
import re
import traceback


def add_export_error_hint(job, exc=None):
    if job['kind'] != 'export' or job['status'] != 'failed' or job.get('error_hint'):
        return
    if exc is None:
        # Older receipts stored only the sanitized exception chain.
        timeout = any(message in job.get('error', '') for message in (
            'OperationDeadlineExceededError: AGFS source snapshot read exceeded its deadline',
            'TimeoutError: source snapshot exceeded its write-pause budget',
        ))
    else:
        timeout = job.get('phase') == 'snapshotting' and isinstance(exc, TimeoutError)
    if timeout:
        job['error_hint'] = ('源端快照读取超时。请检查存储响应，或在业务低峰调大 '
                             'storage.migration_snapshot_timeout_seconds 后重试。')


def _failure_diagnostic(error, cfg, *, extra_secrets=()):
    return failure_details(error, cfg, extra_secrets=extra_secrets)[0]


def failure_details(error, cfg, *, extra_secrets=()):
    from skills.sanitizer import sanitize_trace_text

    secrets = set(extra_secrets)
    for name, value in vars(cfg).items():
        if isinstance(value, str) and re.search(
            r"key|password|secret|token|connection_string", name, re.I
        ):
            secrets.add(value)
            if "connection_string" in name and value:
                try:
                    from psycopg2.extensions import parse_dsn

                    secrets.add(parse_dsn(value).get("password", ""))
                except Exception:
                    pass  # A malformed DSN must not prevent failure reporting.
    secrets.discard("")
    parts, seen = [], set()
    summary = None
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        # Keep call locations, but never source lines or local variable values.
        frames = [
            f"  {frame.f_globals.get('__name__', '<unknown>')}.{frame.f_code.co_name}:{line}"
            for frame, line in traceback.walk_tb(error.__traceback__)
        ]
        reason = sanitize_trace_text("\n".join([str(error), *getattr(error, "__notes__", ())]))
        for secret in sorted(secrets, key=len, reverse=True):
            reason = reason.replace(secret, "[REDACTED_SECRET]")
        message = f"{type(error).__name__}: {reason}"
        if summary is None:
            summary = " ".join(message.partition("\n")[0].split())
        parts.append("\n".join([*frames, message]))
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return "\nException chain:\n".join(parts), summary
