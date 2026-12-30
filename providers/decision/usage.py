# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Decision accounting using the shared ledger and request ownership scope."""

from uuid import uuid4

from providers.llm_observation import record_observed_usage
from providers.token_tracker import TokenTracker, UsageTracker


class DecisionTokenTracker(TokenTracker):
    def __init__(self, model, provider="jev"):
        super().__init__(model=model, provider=provider)
        self._status = UsageTracker()

    def record_response(self, raw, *, failed=False):
        from providers.token_tracker import current_buckets

        usage = raw.get("usage") if isinstance(raw, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        values = [usage.get(key) for key in ("input_tokens", "output_tokens")]
        valid = [type(value) is int and value >= 0 for value in values]
        inp, out = [value if known else 0 for value, known in zip(values, valid)]
        missing = int(not all(valid))
        event_id = uuid4().hex
        record_observed_usage(
            input_tokens=inp,
            output_tokens=out,
            model=self._model,
            failed=failed,
            usage_known=not missing,
            event_id=event_id,
        )
        self._persist(
            "decision",
            {
                "input_tokens": inp,
                "output_tokens": out,
                "llm_calls": 1,
                "failed_calls": int(failed),
                "missing_usage_calls": missing,
            },
            event_id=event_id,
        )
        self._emit_billing(
            "decision",
            {"input_tokens": inp, "output_tokens": out},
            event_id=event_id,
            estimated=bool(missing),
        )
        for bucket in current_buckets():
            bucket.add_decision(
                inp,
                out,
                self._model,
                call_id=event_id,
                provider=self._provider or "jev",
                estimated=bool(missing),
            )
        # Reuse scoped counters, without adding Decision tokens to LLM perf buckets.
        UsageTracker.record_llm(self, inp, out)
        self._status.record_llm(int(failed), missing)

    def decision_status(self, account_id="", owner_spaces=()):
        snapshot = (
            self._status.scoped_snapshot(account_id, owner_spaces)
            if account_id
            else self._status.snapshot()
        )
        return {
            "failed_calls": snapshot.input_tokens,
            "missing_usage_calls": snapshot.output_tokens,
        }
