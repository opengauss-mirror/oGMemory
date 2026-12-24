#!/usr/bin/env bash
# Run on a Linux ARM64 Docker agent with project test dependencies.
set -eu -o pipefail
image=swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/opengauss-distributed@sha256:53ec657ac4c22d221202acd8d23c88a8386acda00ea3a5c06c5fb932340553ef
python_bin=${PYTHON:-python3}
cd "$(dirname "$0")/../.."
umask 077
scratch=$(mktemp -d)
name="og-a-${scratch##*.}"
cleanup() {
    docker rm -fv "$name" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT
export GS_PASSWORD
GS_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(10)+"A!1")')
export GS_USER_PASSWORD="$GS_PASSWORD"
docker run -d --name "$name" --network "${OGMEM_CI_NETWORK:-bridge}" --ulimit nofile=65535:65535 \
    -e GS_PASSWORD -e GS_USER_PASSWORD "$image"
gsql() { docker exec -i -u omm "$name" bash -lc 'gsql -d postgres -v ON_ERROR_STOP=1'; }
for ((i=0; i<90; i++)); do
    if [[ $(docker exec "$name" cat /proc/1/comm 2>/dev/null || true) == gaussdb ]] &&
       gsql <<< 'SELECT 1;' >/dev/null 2>&1; then break; fi
    sleep 2
done
gsql <<SQL
CREATE USER ogverify PASSWORD '$GS_PASSWORD';
CREATE DATABASE ogverify OWNER ogverify;
CREATE USER ogruntime PASSWORD '$GS_PASSWORD';
CREATE USER ogworker PASSWORD '$GS_PASSWORD';
CREATE DATABASE ogsplit OWNER ogverify;
CREATE DATABASE ogconcurrent OWNER ogverify;
CREATE DATABASE ogsession OWNER ogverify;
CREATE DATABASE ogvector OWNER ogverify;
CREATE DATABASE oglexical OWNER ogverify;
CREATE USER ogcustom PASSWORD '$GS_PASSWORD';
CREATE DATABASE ogcustomdb OWNER ogcustom;
ALTER ROLE ogcustom SET search_path TO custom_owner, public;
\connect ogcustomdb
CREATE SCHEMA custom_owner AUTHORIZATION ogcustom;
SQL
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$name")
export TEST_SQL_CONNECTION_STRING="host=$address port=5432 dbname=ogverify user=ogverify password=$GS_PASSWORD"
export OGMEM_SCHEMA_OPENGAUSS_TEST_DSN="$TEST_SQL_CONNECTION_STRING" GRAPH_TEST_DSN="$TEST_SQL_CONNECTION_STRING"
export OGMEM_SPLIT_OWNER_DSN="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=ogsplit}"
export OGMEM_CONCURRENT_OWNER_DSN="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=ogconcurrent}"
export OGMEM_SESSION_OWNER_DSN="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=ogsession}"
export OGMEM_VECTOR_OWNER_DSN="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=ogvector}"
export OGMEM_LEXICAL_OWNER_DSN="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=oglexical}"
export OGMEM_CUSTOM_OWNER_DSN="host=$address port=5432 dbname=ogcustomdb user=ogcustom password=$GS_PASSWORD"
export TEST_TENANT_OWNER_DSN="$OGMEM_SPLIT_OWNER_DSN"
export TEST_TENANT_APP_DSN="${OGMEM_SPLIT_OWNER_DSN/user=ogverify/user=ogruntime}"
export TEST_TENANT_WORKER_DSN="${OGMEM_SPLIT_OWNER_DSN/user=ogverify/user=ogworker}"
export TEST_SQL_DIALECT=opengauss GRAPH_TEST_DIALECT=opengauss
"$python_bin" -c 'import os, psycopg2; c=psycopg2.connect(os.environ["TEST_SQL_CONNECTION_STRING"]); q=c.cursor(); q.execute("SHOW sql_compatibility"); assert q.fetchone()==("A",)'
"$python_bin" -m pytest -q --junitxml="${JUNIT_XML:-default-a.xml}" \
    tests/integration/test_default_a_review.py tests/integration/test_default_a_release.py tests/integration/test_sql_outbox_receipt.py \
    tests/integration/test_graph_space_tenant_runtime.py \
    tests/integration/test_sql_schema_owner_upgrade.py tests/integration/test_sql_storage_backend.py \
    tests/integration/test_semantic_context_graph.py::test_sql_projection_outbox_and_live_retrieval \
    tests/integration/test_semantic_context_graph.py::test_real_extraction_writer_and_index_pipeline_keeps_descriptors \
    -k 'not postgresql and not pgvector_roundtrip'

if [[ ${OGMEM_CI_RECEIPT_MATRIX:-0} == 1 ]]; then
    for mode in PG B C; do
        gsql <<< "CREATE DATABASE receipt_${mode,,} OWNER ogverify DBCOMPATIBILITY '$mode';"
        TEST_SQL_CONNECTION_STRING="${TEST_SQL_CONNECTION_STRING/dbname=ogverify/dbname=receipt_${mode,,}}" \
            "$python_bin" -m pytest -q --junitxml="default-a-receipt-$mode.xml" \
            tests/integration/test_sql_outbox_receipt.py
    done
fi
