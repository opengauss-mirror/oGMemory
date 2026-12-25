"""Run the shared projection receipt against the configured SQL engine."""

import os

import psycopg2
import pytest
from psycopg2.extras import Json

from fs.sql_adapter.outbox_receipt import PROJECTION_RECEIPT_SQL

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("payload", "receipt"), [
    ({}, {}),
    ({"records": [{"filters": {}}]}, {}),
    ({"filters": {}, "records": [{"filters": {"owner_space": "ignore"}}]}, {}),
    ({"records": [{"filters": {"owner_space": "user:reader"}}]},
     {"filters": {"owner_space": "user:reader"}}),
    ({"filters": {"owner_space": '用户:"A"\\B'}, "text": "discard"},
     {"filters": {"owner_space": '用户:"A"\\B'}}),
    ({"filters": {"owner_space": None}}, {"filters": {"owner_space": None}}),
    ({"task_owner_spaces": [], "filters": {"owner_space": "ignore"}}, {"task_owner_spaces": []}),
    ({"task_owner_spaces": ["user:a", "agent:b"]}, {"task_owner_spaces": ["user:a", "agent:b"]}),
])
def test_projection_receipt(payload, receipt):
    dsn = os.environ.get("TEST_SQL_CONNECTION_STRING")
    if not dsn:
        pytest.skip("Set TEST_SQL_CONNECTION_STRING to run SQL receipt tests")
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {PROJECTION_RECEIPT_SQL} FROM (SELECT %s::jsonb AS payload) AS event",
                        (Json(payload),))
            assert cur.fetchone()[0] == receipt
    finally:
        conn.close()
