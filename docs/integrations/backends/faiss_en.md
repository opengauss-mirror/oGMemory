# Local FAISS vector index

[Backends](README.md) · [中文](faiss.md)

FAISS searches vectors on the local CPU. SQLite stores vectors and metadata in `index.sqlite3` inside the index directory. SQL or AGFS continues to store memory content and sessions.

Native Windows supports manual FAISS index use from Python only. The wizard can install dependencies, validate storage, and save configuration, but it will not launch the local service. Install and run oGMemory in Linux or WSL to manage the service with `ogmem`.

Python's SQLite library must support WAL, `json_each`, and `json_extract`. Both the wizard and direct index initialization check JSON support. If the check fails, use a Python build linked to SQLite with JSON enabled.

The wizard supports FAISS in `local` and `headless` modes. For [AGFS](../../../agfs/README.md), prepare the AGFS server and run the command below. Omit `--storage-backend agfs` to keep the default SQL storage.

```bash
ogmem onboard --mode local --vector-db faiss --storage-backend agfs
```

When you select `faiss`, the wizard chooses the package automatically. The bundled `1.8.0+kunpeng.1` build (BoostKit v1.1.0 0002) requires Linux aarch64, CPython 3.11, and a Kunpeng CPU with FP16FML and dotprod. The system must provide `libopenblas.so.0` and `libomp.so.5`. The glibc runtime must export `GLIBC_2.34`, and `libstdc++.so.6` must export `GLIBCXX_3.4.30` and `CXXABI_1.3.13`.

Before invoking pip or uv, the wizard checks the bundled wheel's SHA-256, extracts its native extension into a temporary directory and loads it in an isolated process using the current Python interpreter. The loader resolves all dynamic symbols immediately. If loading fails or times out, the wizard goes directly to the official package without installing the Kunpeng build.

If the host does not meet these requirements or the bundled build fails installation or the filtered search check, the wizard falls back to the official package from `.[faiss]`. It stops if the official package also fails installation or the check.

FAISS is a separate extra. `.[all]` excludes it. Installing `.[faiss]` directly uses the official package. The locked `faiss-cpu 1.16.1` wheels target CPython on x86-64 and ARM64 running Linux (glibc 2.27+ or musl 1.2+), macOS 15+, or Windows (CPython 3.11–3.14). This release has no compatible wheel for macOS 14 or Linux with glibc 2.17. If installation fails, upgrade the OS or choose another vector backend.

`uv sync --extra faiss` restores the official version from the lockfile, replacing the Kunpeng build. To restore the optimized build, rerun the wizard and select `faiss`.

For manual setup, run `python -m pip install -e '.[faiss]'` and update `config/ogmem.yaml`. Set the dimension to match your embedding model.

```yaml
vector_db:
  type: faiss
  dimension: 1024
  faiss_persist_dir: .ogmem_data/faiss
```

Use `--faiss-persist-dir` to set a custom directory during onboarding. You can also set `VECTOR_DB_TYPE=faiss` and `FAISS_PERSIST_DIR`. Explicit YAML values take priority. Choose a writable local directory and point all processes that use this index to the same path.

When run from a repository subdirectory, the wizard uses the project root for installation and relative index paths. If you use `retrieval.mode: vector_free`, switch to `default` first. Before saving the configuration, the wizard checks that the directory is writable and that any existing index has the requested dimension. When changing dimensions, use a new directory and rebuild the index. Failed checks leave the original configuration intact.

Use a dedicated private directory because the index contains memory text. On Linux and macOS, the current user must own the index directory (mode `0700`) and the database, WAL, SHM and rollback journal files (mode `0600`). New storage uses these permissions. If an existing index fails the check, stop all processes using it, verify ownership and correct the permissions before retrying. On native Windows, restrict access with NTFS permissions.

Rebuild the index for existing data when switching backends. The switch does not copy the old index. Docker Quickstart supports openGauss and external Milvus.

### Local benchmark

After installing the extra, run the following command from the repository root. It uses synthetic vectors in a temporary directory and requires no service or embedding model.

```bash
python -m scripts.benchmark_faiss --rows 10000 --dimension 1024 --queries 100
```

The benchmark reports write time, first query after reopening, warm P50 and P95 latency, latency after one update, and Recall@10 against exact NumPy cosine search on the same eligible records. Any record tied at the cutoff can fill a remaining slot. Missing a higher score still lowers recall. The first query includes building the in-memory index and retains the OS file cache.

Each reader loads a full `IndexFlatIP` on its first search with matching candidates. SQLite filters candidates by tenant, owner and other constraints before FAISS ranks them using normalized inner products. After a write, the next query checks row IDs and applies the changes. Budget roughly `rows × dimensions × 4` bytes per process for the vectors alone.
