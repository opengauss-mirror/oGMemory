"""JSON persistence contract for scoped feedback records."""

import json
from dataclasses import asdict

import pytest

from core import feedback
from tests.feedback_samples import BODY, CHAIN, CTX, MANIFEST, RECEIPT, RESULT, RUN


@pytest.mark.parametrize(
    "model,fields",
    [
        (feedback.TaskBinding, RUN),
        (feedback.FirstAttempt, CHAIN),
        (feedback.UsageReceipt, RECEIPT),
        (feedback.RetrievalManifest, dict(MANIFEST, items=[], candidates=[{"reason": "budget"}])),
        (feedback.DeliveryItem, BODY),
        (feedback.Assessment, RESULT),
        (
            feedback.UtilityRecord,
            dict(
                unit_id="u",
                task_signature="export",
                successes=1.0,
                failures=0.0,
                distinct_users=1,
                sortable=False,
                input_watermark=1,
            ),
        ),
    ],
)
def test_feedback_json_round_trip(model, fields):
    scope = dict(
        account_id=CTX.account_id,
        owner_space=CTX.user_space_name(),
        agent_id=CTX.agent_id,
        scope_id=feedback.feedback_scope(CTX),
    )
    record = model(**(scope | fields))
    assert model(**json.loads(json.dumps(asdict(record)))) == record
