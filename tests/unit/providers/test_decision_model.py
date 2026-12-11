import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from providers.decision import DecisionConfig, DecisionError, JevDecisionClient
from providers.unified_config import OgMemConfig

CONFIG = {"base_url": "http://localhost:56203", "model": "multilingual"}
NOUL = {"q": {"type": "noul", "instructions": "Relevant?"}}
CHOICE = {"q": {"type": "choice", "instructions": "Choose", "criteria": {"a": "A", "b": "B"}}}
ANSWER = {"type": "choice", "choice": "a", "probabilities": {"a": 0.9, "b": 0.1}}


@pytest.fixture
def load_config(tmp_path, monkeypatch):
    monkeypatch.setenv("OGMEM_DECISION_API_KEY", "test-key")

    def load(value):
        path = tmp_path / "config.yaml"
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return OgMemConfig.load(str(path))

    return load


def test_explicit_opt_in(load_config):
    for value in ({}, {"decision": None}):
        assert load_config(value).decision is None
    with pytest.raises(ValueError):
        load_config({"decision": {}})


@pytest.mark.parametrize("mode", ["eager", "lazy"])
def test_config_is_independent_and_redacts_key(load_config, mode):
    cfg = load_config({"decision": CONFIG, "memory": {"extraction": {"mode": mode}}})
    assert cfg.extraction_mode == mode and cfg.decision.api_key == "test-key"
    assert "test-key" not in repr(cfg)


@pytest.mark.parametrize(
    "change",
    [
        {"provider": "openai"},
        {"base_url": "file:///tmp/x"},
        {"model": ""},
        {"timeout_seconds": True},
        {"timeout_seconds": 0},
        {"api_key": 123},
        {"unknown": 1},
    ],
)
def test_invalid_config(change):
    with pytest.raises(ValueError):
        DecisionConfig.from_mapping({**CONFIG, **change})


@pytest.mark.parametrize("document", ["guide", "reference"])
def test_published_examples_read_the_environment_key(load_config, document):
    root = Path(__file__).resolve().parents[3]
    if document == "guide":
        text = (root / "docs/integrations/backends/decision-models.md").read_text()
        example = re.search(r"```yaml\n(.*?)\n```", text, re.S).group(1)
    else:
        text = (root / "config/ogmem.reference.yaml").read_text()
        block = text.split("# decision:\n", 1)[1].split("\n\n", 1)[0]
        example = "decision:\n" + "\n".join(line.removeprefix("# ") for line in block.splitlines())
    assert load_config(example).decision.api_key == "test-key"


@pytest.mark.parametrize(
    "kind,model,answer",
    [
        ("noul", "typesafe-ai/jev", {"type": "noul", "noul": 0.8}),
        ("choice", "laya-rl-agent", ANSWER),
    ],
)
def test_standard_request_and_compatible_response(kind, model, answer):
    transport = Mock(return_value={"model": model, "answers": {"q": answer}})
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    result = client.evaluate({}, NOUL) if kind == "noul" else client.evaluate_choice({}, CHOICE)
    assert transport.call_args.args == (
        {"model": "multilingual", "state": {}, "questions": NOUL if kind == "noul" else CHOICE},
    )
    assert result.answers["q"] == (0.8 if kind == "noul" else ANSWER["probabilities"])
    assert result.choices == ({} if kind == "noul" else {"q": "a"})
    assert client.endpoint == "http://localhost:56203/v1/systemone"


@pytest.mark.parametrize(
    "answers,usage",
    [
        ({}, {}),
        ({"q": {"type": "noul", "noul": float("nan")}}, {}),
        ({"q": {"type": "noul", "noul": 0.8}}, {"truncated": True}),
        ({"q": {"type": "noul", "noul": 0.8}}, {"state_tokens_dropped": 1}),
        ({"q": {"type": "noul", "noul": 0.8}}, {"truncated_questions": ["q"]}),
    ],
)
def test_invalid_or_truncated_response(answers, usage):
    client = JevDecisionClient(
        DecisionConfig(**CONFIG), transport=Mock(return_value={"answers": answers, "usage": usage})
    )
    with pytest.raises(DecisionError):
        client.evaluate({}, NOUL)


@pytest.mark.parametrize("choice", [[], {}, None, 1, "missing", "b"])
def test_invalid_choice(choice):
    response = {"answers": {"q": {**ANSWER, "choice": choice}}}
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=Mock(return_value=response))
    with pytest.raises(DecisionError):
        client.evaluate_choice({}, CHOICE)


def test_transport_failure_is_safe_and_not_retried():
    transport = Mock(side_effect=TimeoutError("secret upstream data"))
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    with pytest.raises(DecisionError) as caught:
        client.evaluate({}, NOUL)
    transport.assert_called_once()
    assert "secret" not in str(caught.value) and caught.value.error_type == "TimeoutError"


@pytest.mark.parametrize("bad", [("not", "json"), {1: "nonstring key"},
                                  {"nested": float("nan")}, {"nested": {1, 2}}])
def test_structured_instructions_reject_non_json_values_before_transport(bad):
    transport = Mock()
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    with pytest.raises(DecisionError):
        client.evaluate({}, {"q": {"type": "noul", "instructions": bad}})
    transport.assert_not_called()



@pytest.mark.parametrize("scalar", [False, True, 0, 42, 3.14, None])
def test_top_level_instructions_reject_json_scalars_before_transport(scalar):
    transport = Mock()
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    noul = {"q": {"type": "noul", "instructions": scalar}}
    choice = {"q": {**CHOICE["q"], "instructions": scalar}}
    for call in (
        lambda: client.evaluate({}, noul),
        lambda: client.prepare_noul({}, noul),
        lambda: client.evaluate_choice({}, choice),
    ):
        with pytest.raises(DecisionError, match="instructions"):
            call()
    transport.assert_not_called()
    assert client.token_tracker.snapshot().llm_calls == 0
    assert client.token_tracker.decision_status()["failed_calls"] == 0


@pytest.mark.parametrize("instructions", [
    {"flag": False, "count": 42, "ratio": 3.14, "empty": None, "text": "t", "list": [True]},
    [False, 42, 3.14, None, "text", {"nested": [0]}],
])
def test_structured_instructions_keep_nested_json_scalars(instructions):
    questions = {"q": {"type": "noul", "instructions": instructions}}
    transport = Mock(return_value={"answers": {"q": {"type": "noul", "noul": 0.5}}})
    client = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    assert json.loads(client.prepare_noul({}, questions))["questions"] == questions
    assert client.evaluate({}, questions).answers == {"q": 0.5}
    transport.assert_called_once()
    assert transport.call_args.args[0]["questions"] == questions
    assert client.token_tracker.snapshot().llm_calls == 1


@pytest.mark.parametrize("model,supported", [
    ("jev-1.14.0", True), ("typesafe-ai/jev-1.14.0", True),
    ("jev", False), ("multilingual", False), ("latest", False),
    ("jev-1.15.0", False), ("JEV-1.14.0", False),
])
def test_capacity_validation_is_explicit_opt_in(model, supported):
    config = DecisionConfig(CONFIG["base_url"], model)
    assert config.supports_retrieval_capacity() is supported
    if supported:
        assert config.validate_retrieval_capacity() is None
    else:
        with pytest.raises(ValueError, match="retrieval capacity validation"):
            config.validate_retrieval_capacity()


@pytest.mark.parametrize("limit", [True, False, 0, -1, 1.5, "1024", None])
def test_invalid_request_byte_limit(limit):
    with pytest.raises(ValueError, match="max_request_bytes"):
        DecisionConfig(**CONFIG, max_request_bytes=limit)


@pytest.mark.parametrize("suffix", ["", "/", "/v1", "/v1/", "/v1/systemone"])
def test_config_and_client_resolve_same_endpoint(suffix):
    config = DecisionConfig("https://example.invalid" + suffix, "test")
    assert config.endpoint == "https://example.invalid/v1/systemone"
    assert JevDecisionClient(config).endpoint == config.endpoint


def test_structured_instructions_and_batch_return_remain_compatible():
    questions = {
        "q1": {"type": "noul", "instructions": {"text": ["café", None, True, 2]}},
        "q2": {"type": "noul", "instructions": "Relevant?"},
    }
    raw = {"answers": {key: {"type": "noul", "noul": score}
                       for key, score in [("q1", 0.8), ("q2", 0.2)]}}
    payloads = []
    def respond(payload):
        payloads.append(payload)
        return raw
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=respond)
    batch = obj.evaluate({"query": "你好"}, questions, 1)
    assert batch.answers == {"q1": 0.8, "q2": 0.2}
    assert batch.choices == {} and batch.raw is raw and batch.seconds >= 0
    assert payloads == [{"model": "multilingual", "state": {"query": "你好"},
                         "questions": questions}]


def test_prepared_request_callbacks_and_usage():
    raw = {"answers": {"q": {"type": "noul", "noul": 0.8}},
           "usage": {"input_tokens": 30, "output_tokens": 2}}
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=lambda payload: raw)
    events = []
    data = obj.prepare_noul({}, NOUL)
    assert json.loads(data) == {"model": "multilingual", "state": {}, "questions": NOUL}
    batch = obj.submit_noul(
        data, NOUL, deadline=None,
        on_attempt=lambda: events.append("attempt"),
        on_response=lambda response: events.append(response),
        validate=lambda: events.append("validate"),
    )
    assert events == ["validate", "attempt", raw]
    assert batch.answers == {"q": 0.8} and batch.raw is raw
    usage = obj.token_tracker.snapshot()
    assert (usage.llm_calls, usage.input_tokens, usage.output_tokens) == (1, 30, 2)


def test_prepared_request_validation_failure_does_not_count_an_attempt():
    transport = Mock()
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    def reject():
        raise DecisionError("source changed")
    with pytest.raises(DecisionError, match="source changed"):
        obj.submit_noul(obj.prepare_noul({}, NOUL), NOUL, deadline=None,
                        on_attempt=None, on_response=None, validate=reject)
    transport.assert_not_called()
    assert obj.token_tracker.snapshot().llm_calls == 0


@pytest.mark.parametrize("kind", ["noul", "choice"])
def test_usage_persistence_failure_is_not_wrapped(kind):
    from providers.token_tracker import UsagePersistenceError
    error = UsagePersistenceError("ledger unavailable")
    def fail(payload):
        raise error
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=fail)
    with pytest.raises(UsagePersistenceError) as caught:
        if kind == "noul":
            obj.evaluate({}, NOUL)
        else:
            obj.evaluate_choice({}, CHOICE)
    assert caught.value is error


@pytest.mark.parametrize("options", [
    {"timeout_seconds": 0.1},
    {"deadline": 100.1},
    {"timeout": 0.2, "timeout_seconds": 0.1, "deadline": 101.0},
])
def test_additive_deadline_options_bound_transport_and_count_one_attempt(monkeypatch, options):
    import providers.decision.client as module
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    attempts = []
    def respond(payload):
        clock[0] = 100.15
        return {"answers": {"q": {"type": "noul", "noul": 0.8}}}
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=respond)
    with pytest.raises(DecisionError) as caught:
        obj.evaluate({}, NOUL, on_attempt=lambda: attempts.append("attempt"), **options)
    assert caught.value.retryable_transport is True
    assert attempts == ["attempt"]
    assert obj.token_tracker.snapshot().llm_calls == 1
    assert obj.token_tracker.decision_status()["failed_calls"] == 1


@pytest.mark.parametrize("state", [{"value": float("nan")}, {"value": {1, 2}},
                                   {"value": "\ud800"}])
def test_unencodable_input_is_rejected_without_transport(state):
    transport = Mock()
    obj = JevDecisionClient(DecisionConfig(**CONFIG), transport=transport)
    with pytest.raises(DecisionError, match="finite JSON"):
        obj.evaluate(state, NOUL)
    transport.assert_not_called()
    assert obj.token_tracker.snapshot().llm_calls == 0
