"""Conservative admission for pinned JEV 1.14 plain-text Noul requests.

The template overheads derive from LabGuy94/jevtok at revision
698c53b778ce901be82c166d809e4b1f7948a465 (docs/METHOD.md):
each encoded text token consumes at least one NFC UTF-8 byte. Structured
instructions and criteria are assumed to use the same entry encoding as state.
The live Vercel fixtures used 331 and 497 input tokens (bounds 527 and 1014).
This empirical template is not a vendor-certified tokenizer. Re-verify it
before admitting a new deployment or model. Billed usage comes from responses.
"""
from unicodedata import normalize

from providers.decision.client import DecisionError, encode_request


class CapacityExceededError(DecisionError):
    """Even the smallest supported new input cannot fit."""


def text_cost(value):
    return len(normalize("NFC", value).encode("utf-8"))


def entry_cost(value, nested):
    delimiters = 2 * nested
    if isinstance(value, str):
        return text_cost(value) + delimiters
    if value is None or isinstance(value, bool):
        return 1
    if isinstance(value, dict):
        members = (text_cost(k) + 3 + entry_cost(v, True) for k, v in value.items())
    elif isinstance(value, list):
        members = (entry_cost(v, True) for v in value)
    else:
        raise DecisionError("Unsupported numeric or non-JSON retrieval entry")
    return delimiters + max(0, len(value) - 1) + sum(members)


def _json_cost(value):
    return text_cost(encode_request(value).decode())


def _instruction_cost(value):
    if isinstance(value, (dict, list)):
        return max(entry_cost(value, True), _json_cost(value))
    return entry_cost(value, False)


def bounds(state, questions):
    shared = 259 + max(entry_cost(state, False), _json_cost(state))
    costs = []
    for key, question in questions.items():
        criteria = question.get("criteria")
        overhead = 6 + sum(5 + _instruction_cost(v) for v in criteria.values()) if criteria else 0
        cost = _instruction_cost(question["instructions"]) + overhead
        costs.append(7 + max(cost, _json_cost({key: question})))
    return shared + sum(costs), shared + max(costs, default=0)


def fits(config, state, questions):
    config.validate_retrieval_capacity()
    payload = {"model": config.model, "state": state, "questions": questions}
    if len(encode_request(payload)) > config.max_request_bytes:
        return False
    return max(bounds(state, questions)) <= 28000
