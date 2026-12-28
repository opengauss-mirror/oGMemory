"""Shared fatal error propagation policies for retrieval."""
from core.errors import OperationDeadlineExceededError
from providers.token_tracker import UsagePersistenceError

FATAL_RETRIEVAL_ERRORS = (OperationDeadlineExceededError, UsagePersistenceError)
FATAL_READ_ERRORS = FATAL_RETRIEVAL_ERRORS
