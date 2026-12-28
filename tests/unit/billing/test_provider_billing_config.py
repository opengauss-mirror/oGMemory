"""Unit tests for provider dark-ledger billing sink and OgMemConfig billing fields."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from providers.decision.usage import DecisionTokenTracker
from providers.embedder.openai_embedder import OpenAIEmbedder
from providers.token_tracker import (
    TokenTracker,
    distributed_usage_scope,
    embedding_scope_weights,
    pop_bucket,
    push_bucket,
    usage_scope,
)
from providers.unified_config import OgMemConfig


def test_provider_token_tracker_billing_sink_and_multimodel_records():
    captured: list[dict] = []
    llm = TokenTracker(model="gpt-4o-mini", provider="openai")
    llm.set_billing_sink(captured.append)
    embed = TokenTracker(model="text-embedding-3-small", provider="openai")
    embed.set_billing_sink(captured.append)
    decision = DecisionTokenTracker(model="jev-rerank-v1")
    decision.set_billing_sink(captured.append)

    bucket, token = push_bucket()
    try:
        with usage_scope("acct-1", "user:alice"):
            llm.record_llm(1000, 250, cache_read=100)
            llm.record_cache_hit("llm")
            embed.record_embed(0, usage_known=False, estimated_tokens=300)
            embed.record_embedding_cache_hits([0])
            decision.record_response({"usage": {"input_tokens": 200, "output_tokens": 40}})
    finally:
        pop_bucket(token)

    assert len(captured) == 5
    assert captured[0]["kind"] == "llm"
    assert captured[0]["provider"] == "openai"
    assert captured[1]["local_cache_hit"] is True
    assert captured[2]["estimated"] is True
    assert captured[2]["allocations"][("acct-1", "user:alice")]["embed_tokens"] == 300
    assert captured[3]["kind"] == "embedding"
    assert captured[3]["local_cache_hit"] is True
    assert captured[4]["kind"] == "decision"

    records = bucket.snapshot_records()
    assert len(records) == 5
    assert {r.family for r in records} == {"llm", "embed", "decision"}
    cache_records = [r for r in records if r.local_cache_hit]
    assert [(r.family, r.call_id) for r in cache_records] == [
        ("llm", captured[1]["call_id"]),
        ("embed", captured[3]["call_id"]),
    ]
    embed_record = next(r for r in records if r.call_id == captured[2]["call_id"])
    assert embed_record.family == "embed"
    assert embed_record.estimated is True
    assert embed_record.embed_tokens == 300
    assert bucket.to_attribution_dict()["embed"]["embed_tokens"] == 0


def test_cross_tenant_truncated_embedding_batch_recomputes_weights(monkeypatch):
    fake_client = Mock()
    fake_client.with_options.return_value = fake_client
    fake_client.embeddings.create.side_effect = lambda **kw: SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.1, 0.2]) for _ in kw["input"]],
        usage=SimpleNamespace(total_tokens=20),
    )

    embedder = OpenAIEmbedder(api_key="test-key", dimension=2, batch_size=2, max_input_chars=4)
    monkeypatch.setattr(embedder, "_embedding_client", lambda **_kw: fake_client)

    captured: list[dict] = []
    embedder.token_tracker.set_billing_sink(captured.append)

    texts = ["a" * 400, "bbbb"]
    inputs = [
        (("acct-a", "user:alice"), len(texts[0])),
        (("acct-b", "user:bob"), len(texts[1])),
    ]
    with distributed_usage_scope(embedding_scope_weights(inputs), inputs=inputs):
        vectors = embedder.embed_texts(texts)

    assert vectors == [[0.1, 0.2], [0.1, 0.2]]
    assert len(captured) == 1
    allocs = captured[0]["allocations"]
    assert allocs[("acct-a", "user:alice")]["embed_tokens"] == 10
    assert allocs[("acct-b", "user:bob")]["embed_tokens"] == 10


def test_billing_allocation_uses_stable_largest_remainder():
    forward_scopes = [(f"acct-{i:03d}", "user:u") for i in range(100)]
    forward_captured: list[dict] = []
    reverse_captured: list[dict] = []

    tracker_fwd = TokenTracker(model="text-embedding-3-small", provider="openai")
    tracker_fwd.set_billing_sink(forward_captured.append)
    with distributed_usage_scope({scope: 1 for scope in forward_scopes}):
        tracker_fwd.record_embed(150)

    tracker_rev = TokenTracker(model="text-embedding-3-small", provider="openai")
    tracker_rev.set_billing_sink(reverse_captured.append)
    with distributed_usage_scope({scope: 1 for scope in reversed(forward_scopes)}):
        tracker_rev.record_embed(150)

    fwd_tokens = {k: v["embed_tokens"] for k, v in forward_captured[0]["allocations"].items()}
    rev_tokens = {k: v["embed_tokens"] for k, v in reverse_captured[0]["allocations"].items()}
    assert fwd_tokens == rev_tokens
    assert sum(fwd_tokens.values()) == 150
    assert set(fwd_tokens.values()) == {1, 2}
    assert sum(1 for v in fwd_tokens.values() if v == 2) == 50

    weighted_captured: list[dict] = []
    tracker_w = TokenTracker(model="text-embedding-3-small", provider="openai")
    tracker_w.set_billing_sink(weighted_captured.append)
    with distributed_usage_scope(
        {("acct-a", "u"): 1, ("acct-b", "u"): 1, ("acct-c", "u"): 2}
    ):
        tracker_w.record_embed(5)
    w_tokens = {k: v["embed_tokens"] for k, v in weighted_captured[0]["allocations"].items()}
    assert sum(w_tokens.values()) == 5
    assert w_tokens == {("acct-a", "u"): 1, ("acct-b", "u"): 1, ("acct-c", "u"): 3}


def test_unified_config_billing_fields_and_masking(monkeypatch, tmp_path):
    monkeypatch.setenv("OGMEM_BILLING_ENABLED", "true")
    monkeypatch.setenv("OGMEM_BILLING_STORAGE_BACKEND", "agfs")
    monkeypatch.setenv("OGMEM_BILLING_QUOTA_ENFORCEMENT_MODE", "enforce")
    monkeypatch.setenv("OGMEM_BILLING_WEBHOOK_URL", "https://billing.example.com/hook")
    monkeypatch.setenv("OGMEM_BILLING_WEBHOOK_SECRET", "super-secret-hmac-key")
    monkeypatch.setenv("OGMEM_BILLING_FLUSH_BATCH_SIZE", "32")

    cfg = OgMemConfig.load()
    assert cfg.billing_enabled is True
    assert cfg.billing_storage_backend == "agfs"
    assert cfg.billing_quota_enforcement_mode == "enforce"
    assert cfg.billing_webhook_url == "https://billing.example.com/hook"
    assert cfg.billing_webhook_secret == "super-secret-hmac-key"
    assert cfg.billing_flush_batch_size == 32

    summary = cfg.dump_summary()
    assert "super-secret-hmac-key" not in repr(summary)
    assert "secret" not in repr(summary)

    with pytest.raises(ValueError, match="quota_enforcement_mode"):
        OgMemConfig(billing_quota_enforcement_mode="invalid")

    yaml_file = tmp_path / "ogmem.yaml"
    yaml_file.write_text(
        "billing:\n"
        "  enabled: false\n"
        "  quota_enforcement_mode: shadow\n"
        "  storage_backend: sql\n"
        '  webhook_secret: ""\n'
        '  webhook_signing_key: "legacy-secret"\n',
        encoding="utf-8",
    )
    cfg_yaml = OgMemConfig.load(config_path=str(yaml_file))
    assert cfg_yaml.billing_enabled is False
    assert cfg_yaml.billing_quota_enforcement_mode == "shadow"
    assert cfg_yaml.billing_storage_backend == "sql"
    assert cfg_yaml.billing_webhook_secret == ""
