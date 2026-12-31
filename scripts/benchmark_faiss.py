# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Run a disposable, seeded FAISS benchmark with python -m scripts.benchmark_faiss.

The cold query runs after reopening the index, without flushing the OS file cache.
Warm timings exclude synthetic data generation and the NumPy reference calculation.
"""

import argparse
import json
import platform
from contextlib import closing
from tempfile import TemporaryDirectory
from time import perf_counter

from core.models import IndexRecord

TOP_K = 10
SCOPE = {"account_id": "tenant0", "owner_space": "user:u0"}


def _record(i, vector):
    account = f"tenant{i % 2}"
    user = f"u{i // 2 % 2}"
    uri = f"ctx://{account}/users/{user}/memories/events/{i}"
    return IndexRecord(
        id=IndexRecord.generate_id(uri, 2),
        uri=uri,
        level=2,
        text=f"Synthetic event {i}",
        filters={"account_id": account, "owner_space": f"user:{user}"},
        metadata={"_embedding": vector.tolist()},
    )


def _recall_at_10(scores, uris, actual):
    """Allow any tied result at the cutoff without excusing higher-scoring misses."""
    import numpy as np

    k = min(TOP_K, len(scores))
    cutoff = np.partition(scores, -k)[-k]
    required = {uris[i] for i in np.flatnonzero(scores > cutoff)}
    tied = {uris[i] for i in np.flatnonzero(scores == cutoff)}
    tied_hits = min(k - len(required), len(actual & tied))
    return (len(actual & required) + tied_hits) / k


def benchmark(args, directory):
    import faiss
    import numpy as np

    from providers.vector_index.faiss_index import FaissVectorIndex

    rng = np.random.default_rng(args.seed)
    vectors = rng.standard_normal((args.rows, args.dimension), dtype=np.float32)
    queries = rng.standard_normal((args.queries + 1, args.dimension), dtype=np.float32)
    eligible = {}
    start = perf_counter()
    with closing(FaissVectorIndex(persist_directory=directory, dimension=args.dimension)) as index:
        for offset in range(0, args.rows, 256):
            batch = []
            for i in range(offset, min(offset + 256, args.rows)):
                record = _record(i, vectors[i])
                if record.filters == SCOPE:
                    eligible[i] = record.uri
                batch.append(record)
            index.upsert(batch)
    build_seconds = perf_counter() - start

    timings = []
    results = []
    with closing(FaissVectorIndex(persist_directory=directory, dimension=args.dimension)) as index:
        for query in queries.tolist():
            start = perf_counter()
            hits = index.search_by_vector(query, SCOPE, TOP_K)
            timings.append((perf_counter() - start) * 1000)
            results.append({hit.uri for hit in hits})
        # The old vector points the opposite way, even in one dimension.
        replacement = -vectors[0]
        with closing(
            FaissVectorIndex(persist_directory=directory, dimension=args.dimension)
        ) as writer:
            writer.upsert([_record(0, replacement)])
        # Time the same scoped search as before, including reader synchronization.
        start = perf_counter()
        index.search_by_vector(queries[0], SCOPE, TOP_K)
        refresh_ms = (perf_counter() - start) * 1000
        # A valid top ten can omit the replacement when many candidates tie.
        updated = index.search_by_vector(replacement, {**SCOPE, "uri": eligible[0]}, 1)
        if len(updated) != 1 or updated[0].uri != eligible[0] or updated[0].score <= 0.99999:
            raise RuntimeError("updated record missing from warm reader")

    # Use unmodified inputs and a separate float64 cosine calculation.
    candidates = vectors[list(eligible)].astype(np.float64)
    candidates /= np.linalg.norm(candidates, axis=1, keepdims=True)
    reference = queries.astype(np.float64)
    reference /= np.linalg.norm(reference, axis=1, keepdims=True)
    uris = list(eligible.values())
    recalls = []
    for scores, actual in zip(reference @ candidates.T, results, strict=True):
        recalls.append(_recall_at_10(scores, uris, actual))
    p50, p95 = np.percentile(timings[1:], [50, 95])
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "faiss": faiss.__version__,
        "faiss_threads": faiss.omp_get_max_threads(),
        "seed": args.seed,
        "rows": args.rows,
        "dimension": args.dimension,
        "rows_in_scope": len(eligible),
        "warm_queries": args.queries,
        "write_seconds": round(build_seconds, 4),
        "post_update_query_ms": round(refresh_ms, 4),
        "cold_query_ms": round(timings[0], 4),
        "warm_p50_ms": round(float(p50), 4),
        "warm_p95_ms": round(float(p95), 4),
        "recall_at_10_vs_numpy": sum(recalls) / len(recalls),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=10_000)
    parser.add_argument("--dimension", type=int, default=1024)
    parser.add_argument(
        "--queries", type=int, default=100, help="Warm queries after one cold query"
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if min(args.rows, args.dimension, args.queries) < 1 or args.seed < 0:
        parser.error("rows, dimension and queries must be positive and seed must be nonnegative")
    with TemporaryDirectory(prefix="ogmem-faiss-") as directory:
        print(json.dumps(benchmark(args, directory), indent=2))


if __name__ == "__main__":
    main()
