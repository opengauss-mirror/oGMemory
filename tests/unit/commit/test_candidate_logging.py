from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from commit.candidate_pipeline import CandidatePipeline
from core.models import RequestContext
from extraction.fast import FastPartialError


@pytest.mark.parametrize("parallel", [False, True])
def test_partial_extraction_logs_warning_with_recovery_reason(caplog, parallel):
    reason = "update evidence must identify the stored entity"
    error = FastPartialError([], [{"tool": "edit_memory", "error": reason}])
    pipeline = CandidatePipeline([SimpleNamespace(extract=Mock(side_effect=error))])
    ctx = RequestContext("account", "user", "agent", "session", "trace")

    with pytest.raises(FastPartialError) as caught:
        pipeline.extract([{"role": "user", "content": "I moved to Delft."}], ctx, parallel=parallel)

    assert caught.value is error
    record, = [row for row in caplog.records if row.name == "commit.candidate_pipeline"]
    assert (record.levelname, record.exc_info) == ("WARNING", None)
    assert reason in record.getMessage()
    assert "edit_memory" in record.getMessage()


@pytest.mark.parametrize("parallel", [False, True])
def test_unexpected_extraction_failure_logs_error_with_traceback(caplog, parallel):
    error = RuntimeError("provider unavailable")
    pipeline = CandidatePipeline([SimpleNamespace(extract=Mock(side_effect=error))])
    ctx = RequestContext("account", "user", "agent", "session", "trace")

    with pytest.raises(RuntimeError) as caught:
        pipeline.extract([{"role": "user", "content": "I moved to Delft."}], ctx, parallel=parallel)

    assert caught.value is error
    record, = [row for row in caplog.records if row.name == "commit.candidate_pipeline"]
    assert record.levelname == "ERROR"
    assert record.exc_info[1] is error
    assert record.exc_info[2] is not None
