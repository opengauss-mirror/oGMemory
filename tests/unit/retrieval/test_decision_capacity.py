import pytest

from providers.decision import DecisionConfig
from providers.decision.client import encode_request
from retrieval.decision_capacity import bounds, fits, text_cost


@pytest.mark.parametrize("model", ["jev-1.14.0", "typesafe-ai/jev-1.14.0"])
def test_capacity_boundaries_and_private_routes(model):
    config = DecisionConfig("https://private.example/proxy", model)
    config.validate_retrieval_capacity()
    questions = {str(i): {"type": "noul", "instructions": {"doc": "hi"},
                         "criteria": {"true": ["yes"], "false": {"s": "no"}}}
                 for i in range(2)}
    whole, single = bounds({"query": ""}, questions)
    for count, bound in [(2, whole), (1, single)]:
        subset = dict(list(questions.items())[:count])
        for extra, expected in [(0, True), (1, False)]:
            assert fits(config, {"query": "1" * (28000 - bound + extra)}, subset) is expected
    state = {"query": '\"\0☕'}
    size = len(encode_request({"model": model, "state": state, "questions": questions}))
    for cap, expected in [(size, True), (size - 1, False)]:
        config = DecisionConfig(config.base_url, model, max_request_bytes=cap)
        assert fits(config, state, questions) is expected
    assert text_cost("\u0344") == 4


@pytest.mark.parametrize("model", ["jev", "jev-1.15.0", "latest"])
def test_unverified_models_rejected(model):
    with pytest.raises(ValueError):
        DecisionConfig("https://api.typesafe.ai", model).validate_retrieval_capacity()


@pytest.mark.parametrize("model", ["latest", "jev", "jev-1.15.0", "typesafe-ai/jev-1.14-base"])
def test_fits_rejects_unverified_model_at_admission(model):
    config = DecisionConfig("https://private.example/proxy", model)
    with pytest.raises(ValueError, match="retrieval capacity validation"):
        fits(config, {}, {"q": {"type": "noul", "instructions": "Relevant?"}})
