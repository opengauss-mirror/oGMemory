from __future__ import annotations

from types import SimpleNamespace

import pytest

from cli.commands import onboard
from cli.lib.deploy_helpers import generate_quickstart_env
from cli.lib.onboard_config import existing_defaults
from cli.main import build_parser


def test_onboard_parser_supports_local_and_embedding_options():
    args = build_parser().parse_args(
        [
            "onboard",
            "--non-interactive",
            "--mode",
            "local",
            "--embedding-base-url",
            "https://embed.example/v1",
            "--embedding-api-key",
            "embed-key",
            "--embedding-dimension",
            "1536",
        ]
    )

    assert args.mode == "local"
    assert args.embedding_base_url == "https://embed.example/v1"
    assert args.embedding_api_key == "embed-key"
    assert args.embedding_dimension == 1536


def test_provider_change_uses_new_embedding_dimension_default(monkeypatch):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    args = build_parser().parse_args([
        "onboard", "--non-interactive", "--mode", "local",
        "--provider", "zhipu", "--api-key", "key",
        "--embedding-provider", "zhipu",
    ])
    existing_defaults(args, {
        "embedding": {"provider": "openai", "model": "text-embedding-ada-002"},
        "vector_db": {"dimension": 1536},
    })

    embedding = onboard._step3_embedding(args, {
        "provider": "zhipu", "api_key": "key",
        "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash",
    })

    assert embedding["model"] == "embedding-3"
    assert embedding["dimension"] == 2048


def test_noninteractive_model_change_requires_dimension():
    args = build_parser().parse_args([
        "onboard", "--non-interactive", "--mode", "local",
        "--provider", "openai", "--api-key", "key",
        "--embedding-model", "custom-embedding",
    ])

    with pytest.raises(ValueError, match="--embedding-dimension"):
        existing_defaults(args, {
            "embedding": {"provider": "openai", "model": "text-embedding-ada-002"},
            "vector_db": {"dimension": 1536},
        })


def test_step4_defaults_to_opengauss(monkeypatch):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    monkeypatch.setattr("cli.lib.db_setup.check_postgresql", lambda conn: True)
    monkeypatch.setattr("cli.lib.db_setup.check_opengauss_compatibility", lambda conn: True)
    args = SimpleNamespace(
        non_interactive=True,
        vector_db=None,
        storage_backend="sql",
        sql_dialect="opengauss",
        db_connection="host=127.0.0.1 port=5432 dbname=ogmemory",
    )

    vdb, db = onboard._step4_database(args)

    assert vdb["type"] == "opengauss"
    assert vdb["connection_string"] == args.db_connection
    assert db["backend"] == "sql"
    assert db["reachable"] is True


def test_interactive_mock_llm_does_not_prompt_for_endpoint(monkeypatch):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    monkeypatch.setattr(onboard, "select", lambda *args, **kwargs: 4)

    def unexpected(*args, **kwargs):
        raise AssertionError("mock provider must not request credentials or an endpoint")

    monkeypatch.setattr(onboard, "input_masked", unexpected)
    monkeypatch.setattr(onboard, "input_validated", unexpected)

    config = onboard._step2_llm(SimpleNamespace(non_interactive=False))
    assert config == {"provider": "mock", "api_key": "", "base_url": "", "model": "mock"}


def test_interactive_chroma_agfs_does_not_prompt_for_sql(monkeypatch):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    choices = []

    def choose(*args, **kwargs):
        choices.append(args[0])
        return 1

    monkeypatch.setattr(onboard, "select", choose)
    args = SimpleNamespace(
        non_interactive=False,
        mode="plugin",
        vector_db=None,
        storage_backend="agfs",
        sql_dialect=None,
        db_connection=None,
    )

    vdb, db = onboard._step4_database(args)

    assert choices == ["Vector database:"]
    assert vdb == {"type": "chroma"}
    assert db["backend"] == "agfs"



@pytest.mark.parametrize("backend", ["chroma", "faiss"])
def test_install_deps_uses_valid_extras_and_reports_failure(monkeypatch, backend):
    monkeypatch.setattr("cli.lib.faiss_install._kunpeng_wheel", lambda: None)
    calls = []

    class Result:
        returncode = 1

    monkeypatch.setattr(onboard.shutil, "which", lambda name: None)
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        onboard.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command) or Result(),
    )
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)

    assert onboard._step_install_deps(
        SimpleNamespace(), {"provider": "mock"}, {"type": backend}
    ) is False
    assert calls == [[onboard.sys.executable, "-m", "pip", "install", "-e", f".[{backend}]"]]


def test_generate_quickstart_env_uses_shell_quoting(tmp_path):
    path = generate_quickstart_env(
        {"provider": "openai", "api_key": "key with 'quote", "base_url": "https://llm", "model": "m"},
        {"provider": "openai", "api_key": "embed", "base_url": "https://embed", "model": "e", "dimension": 1024},
        instance_name="locomo",
        output_path=tmp_path / "ogmemory.env",
    )

    text = path.read_text()
    assert "export INSTANCE_NAME=locomo" in text
    assert """export LLM_API_KEY='key with '"'"'quote'""" in text
    assert "EMBEDDING_BASE_URL=https://embed" in text


def test_step4_skips_host_database_check_for_docker(monkeypatch):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    def unexpected(*args, **kwargs):
        raise AssertionError("docker quickstart should check its own database")
    monkeypatch.setattr("cli.lib.db_setup.check_postgresql", unexpected)

    args = SimpleNamespace(
        non_interactive=True,
        mode="docker",
        vector_db=None,
        storage_backend="sql",
        sql_dialect="opengauss",
        db_connection=None,
    )
    vdb, db = onboard._step4_database(args)

    assert vdb["type"] == "opengauss"
    assert db["reachable"] is True


def test_docker_deployment_failure_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: True)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step2_llm", lambda args: {"provider": "mock", "model": "mock", "api_key": "", "base_url": ""})
    monkeypatch.setattr(onboard, "_step3_embedding", lambda args, llm: {"provider": "mock", "model": "mock", "api_key": "", "base_url": "", "dimension": 2})
    monkeypatch.setattr(onboard, "_step4_database", lambda args: ({"type": "opengauss"}, {"backend": "sql", "reachable": True}))
    monkeypatch.setattr(onboard, "_step5_target", lambda args: "docker")
    monkeypatch.setattr(onboard, "_step_docker_setup", lambda *args: {"env_path": str(tmp_path / "env"), "deploy_failed": True})

    args = SimpleNamespace(non_interactive=True, mode="docker", port=18090)
    assert onboard.run(args) == 1


@pytest.mark.parametrize("mode,backend,expect_agfs", [
    ("local", "sql", False), ("headless", "sql", False),
    ("docker", "sql", False), ("local", "agfs", True),
    (None, None, True),
])
def test_environment_check_scopes_agfs(monkeypatch, capsys, mode, backend, expect_agfs):
    from cli.commands import check
    calls = []
    monkeypatch.setattr(check.shutil, "which", lambda _: None)
    monkeypatch.setattr(check.importlib, "import_module", lambda _: object())
    monkeypatch.setattr(check, "check_agfs", lambda: calls.append(True))
    check.run(SimpleNamespace(mode=mode, storage_backend=backend))
    output = capsys.readouterr().out
    assert bool(calls) == expect_agfs
    assert ("Section 2: AGFS Service" in output) == expect_agfs


@pytest.mark.parametrize("compatible,schema_ok,expected_exit", [
    (False, True, 1), (True, False, 1), (True, True, 0),
])
def test_local_database_failure_stops_before_install_or_config(
    monkeypatch, tmp_path, compatible, schema_ok, expected_exit, capsys,
):
    from cli.lib import db_setup
    calls = []
    monkeypatch.delenv("OGMEM_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("cli.lib.process.find_project_root", lambda: tmp_path)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step2_llm", lambda args: {"provider": "mock", "model": "mock"})
    monkeypatch.setattr(onboard, "_step3_embedding", lambda *args: {"provider": "mock", "model": "mock", "dimension": 8})
    monkeypatch.setattr(onboard, "select", lambda *args, **kwargs: 0)
    monkeypatch.setattr(onboard, "confirm", lambda prompt, **kwargs: prompt == "Initialize schema?")
    monkeypatch.setattr(db_setup, "check_postgresql", lambda conn: True)
    monkeypatch.setattr(db_setup, "check_opengauss_compatibility", lambda conn: compatible)
    monkeypatch.setattr(db_setup, "init_schema", lambda *args: calls.append("schema") or schema_ok)
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *args: calls.append("install") or True)
    monkeypatch.setattr("cli.lib.onboard_config.save_config", lambda *args, **kwargs: calls.append("config") or True)
    args = build_parser().parse_args(["onboard", "--mode", "local", "--db-connection", "test-dsn"])
    assert onboard.run(args) == expected_exit
    if expected_exit:
        assert "install" not in calls and "config" not in calls
    else:
        assert calls == ["schema", "install", "config"]
    if not compatible:
        assert "DBCOMPATIBILITY 'PG'" in capsys.readouterr().out
        assert "schema" not in calls


@pytest.mark.parametrize("backend", ["opengauss", "milvus"])
@pytest.mark.parametrize("non_interactive", [False, True])
def test_docker_passes_selected_vector_to_deployment(monkeypatch, backend, non_interactive):
    args = build_parser().parse_args(["onboard", "--mode", "docker", "--vector-db", backend])
    args.non_interactive = non_interactive
    monkeypatch.setattr(onboard, "_step5_target", lambda args: "docker")
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step2_llm", lambda args: {"provider": "openai", "model": "test"})
    monkeypatch.setattr(onboard, "_step3_embedding", lambda *args: {"dimension": 3})
    monkeypatch.setattr(onboard, "_step4_database", lambda args: ({"type": backend}, {}))
    received = []

    def deploy(args, llm, embedding, vdb):
        received.append(vdb)
        return {"env_path": "/tmp/test.env"}

    monkeypatch.setattr(onboard, "_step_docker_setup", deploy)
    assert onboard.run(args) == 0
    assert received == [{"type": backend}]


def test_docker_interactive_vector_menu_offers_supported_providers(monkeypatch):
    args = build_parser().parse_args(["onboard", "--mode", "docker"])
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    monkeypatch.setattr(onboard, "input_validated", lambda *args: "host=db")
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: True)
    seen = []

    def choose(prompt, options, **kwargs):
        if prompt == "Vector database:":
            seen.append(options)
        return 0

    monkeypatch.setattr(onboard, "select", choose)
    vdb, _ = onboard._step4_database(args)
    assert vdb["type"] == "opengauss"
    assert seen == [["openGauss", "Milvus"]]


@pytest.mark.parametrize("mode", ["local", "headless"])
def test_local_vector_choices(mode):
    args = build_parser().parse_args(["onboard", "--mode", mode, "--vector-db", "milvus"])
    assert onboard._vector_db_choices(args) == ["opengauss", "chroma", "milvus", "faiss"]


@pytest.mark.parametrize("mode", ["local", "headless"])
def test_faiss_directory_survives_onboarding_and_can_be_overridden(tmp_path, monkeypatch, mode):
    from cli.lib.local_config import load_local_config
    from cli.lib.onboard_config import read_config

    path = tmp_path / "config" / "ogmem.yaml"
    monkeypatch.setenv("OGMEM_CONFIG", str(path))
    monkeypatch.setattr("cli.lib.process.find_project_root", lambda: tmp_path)
    monkeypatch.delenv("FAISS_PERSIST_DIR", raising=False)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *args: True)
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: False)

    def configure(*options):
        args = build_parser().parse_args([
            "onboard", "--mode", mode, "--non-interactive", "--storage-backend", "agfs",
            "--provider", "mock", "--embedding-dimension", "3", *options,
        ])
        assert onboard.run(args) == 0
        return read_config(path)["vector_db"]

    assert configure("--vector-db", "faiss") == {
        "type": "faiss", "dimension": 3, "faiss_persist_dir": ".ogmem_data/faiss",
    }
    monkeypatch.setenv("FAISS_PERSIST_DIR", "another-directory")
    custom = str(tmp_path / "索引 #1")
    assert configure("--faiss-persist-dir", custom)["faiss_persist_dir"] == custom
    assert configure()["faiss_persist_dir"] == custom
    runtime = load_local_config(tmp_path)
    assert (runtime.vector_db_type, runtime.faiss_persist_directory) == ("faiss", custom)


@pytest.fixture
def faiss_setup(tmp_path, monkeypatch):
    root = tmp_path / "project"
    nested = root / "docs"
    nested.mkdir(parents=True)
    (root / "pyproject.toml").touch()
    monkeypatch.chdir(nested)
    path = root / "ogmem.yaml"
    monkeypatch.setenv("OGMEM_CONFIG", str(path))
    monkeypatch.delenv("OGMEM_RETRIEVAL_MODE", raising=False)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr("cli.lib.faiss_install.install_faiss", lambda *args, **kw: True)
    monkeypatch.setattr(
        onboard, "subprocess", SimpleNamespace(run=lambda *a, **kw: pytest.fail("unexpected installer"))
    )
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: False)

    def configure(dimension=3, *, inherit=False):
        return onboard.run(build_parser().parse_args([
            "onboard", "--mode", "headless", "--non-interactive", "--storage-backend", "agfs",
            "--provider", "mock", "--embedding-dimension", str(dimension),
            *([] if inherit else ["--vector-db", "faiss", "--faiss-persist-dir", "index"]),
        ]))

    return path, configure


def test_interactive_default_recognizes_existing_faiss(monkeypatch):
    args = build_parser().parse_args(["onboard", "--mode", "local", "--storage-backend", "agfs"])
    existing_defaults(args, {"vector_db": {"type": " FaIsS ", "faiss_persist_dir": "original"}})

    def accept_default(prompt, options, default):
        assert options[default] == "FAISS"
        return default

    monkeypatch.setattr(onboard, "select", accept_default)
    selected, _ = onboard._step4_database(args)
    assert selected == {"type": "faiss", "faiss_persist_dir": "original"}


def test_inherited_faiss_runs_installer_and_preserves_index_path(faiss_setup, monkeypatch):
    from cli.lib.onboard_config import read_config

    path, configure = faiss_setup
    path.write_text('vector_db:\n  type: " FaIsS "\n  faiss_persist_dir: original\n')
    installs = []
    monkeypatch.setattr(
        "cli.lib.faiss_install.install_faiss", lambda extras, **kw: installs.append(extras) or True
    )
    assert configure(inherit=True) == 0
    assert installs == [[]]
    assert read_config(path)["vector_db"] == {
        "type": "faiss", "faiss_persist_dir": "original", "dimension": 3,
    }


def test_native_windows_faiss_is_manual_only(faiss_setup, monkeypatch, capsys):
    from cli.commands import start
    from cli.lib import local_runtime

    path, configure = faiss_setup
    monkeypatch.setattr(local_runtime, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(onboard, "confirm", lambda *a, **kw: pytest.fail("unexpected start prompt"))
    monkeypatch.setattr(start, "ensure_data_dirs", lambda *a: pytest.fail("unexpected service setup"))
    assert configure() == 0
    assert path.is_file()
    assert "manual FAISS index use only" in capsys.readouterr().out

    monkeypatch.setattr(onboard, "select", lambda *a, **kw: 0)
    assert onboard.run(build_parser().parse_args(["onboard", "--mode", "local"])) == 0
    assert "manual FAISS index use only" in capsys.readouterr().out
    assert start.start_headless(SimpleNamespace(config=str(path))) == 1
    assert "manual FAISS index use only" in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["json_each", "json_extract"])
def test_faiss_missing_sqlite_json_keeps_yaml(faiss_setup, missing, monkeypatch, capsys):
    import sqlite3

    path, configure = faiss_setup
    original = b"storage:\n  backend: agfs\n"
    path.write_bytes(original)
    connect = sqlite3.connect

    def without_json(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(
            lambda action, name, arg, *_: sqlite3.SQLITE_DENY
            if missing in (name, arg) else sqlite3.SQLITE_OK
        )
        return db

    monkeypatch.setattr(sqlite3, "connect", without_json)
    assert configure() == 1
    assert missing in capsys.readouterr().out
    assert path.read_bytes() == original
    assert not (path.parent / "index/index.sqlite3").exists()


@pytest.mark.parametrize("inherit", [False, True])
def test_faiss_onboard_checks_existing_index_relative_to_project(faiss_setup, capsys, inherit):
    from contextlib import closing

    pytest.importorskip("faiss")
    from providers.vector_index.faiss_index import FaissVectorIndex

    path, configure = faiss_setup
    index_dir = str(path.parent / "index")
    with closing(FaissVectorIndex(index_dir, 3)) as index:
        original_identity = index.migration_identity()
    assert configure() == 0
    if inherit:
        path.write_bytes(b'vector_db:\n  type: " FaIsS "\n  faiss_persist_dir: index\n  dimension: 3\n')
    original = path.read_bytes()
    assert configure(4, inherit=inherit) == 1
    assert "dimension mismatch" in capsys.readouterr().out
    assert path.read_bytes() == original
    assert not (path.parent / "docs" / "index").exists()
    with closing(FaissVectorIndex(index_dir, 3)) as index:
        assert index.migration_identity() == original_identity


@pytest.mark.parametrize("stage", ["empty-file", "state-table", "empty-schema"])
def test_faiss_rerun_after_interrupted_first_open(faiss_setup, stage, monkeypatch):
    import sqlite3
    import sys
    from contextlib import closing
    from types import ModuleType

    from providers.vector_index.faiss_index import _SCHEMA, FaissVectorIndex

    path, configure = faiss_setup
    assert configure() == 0
    database = path.parent / "index/index.sqlite3"
    database.touch(mode=0o600, exist_ok=False)
    if stage != "empty-file":
        with closing(sqlite3.connect(database)) as db:
            db.executescript(_SCHEMA if stage == "empty-schema" else _SCHEMA.partition(";")[0])

    # Preflight must not bind a store to an identity or dimension before startup.
    assert configure(4, inherit=True) == 0
    with closing(sqlite3.connect(database)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if stage == "empty-file":
            assert not tables
        else:
            assert db.execute("SELECT * FROM index_state").fetchone() is None
            assert ("records" in tables) == (stage == "empty-schema")

    monkeypatch.setitem(sys.modules, "faiss", ModuleType("faiss"))
    with closing(FaissVectorIndex(str(database.parent), 4)) as index:
        identity = index.migration_identity()
    with closing(FaissVectorIndex(str(database.parent), 4)) as reopened:
        assert reopened.migration_identity() == identity
    assert configure(3, inherit=True) == 1


@pytest.mark.parametrize("invalid", ["file", "corrupt"])
def test_faiss_onboard_preserves_config_on_storage_error(faiss_setup, invalid):
    path, configure = faiss_setup
    original = b"storage:\n  backend: agfs\n"
    path.write_bytes(original)
    target = path.parent / "index"
    if invalid == "corrupt":
        target.mkdir(mode=0o700)
        target = target / "index.sqlite3"
        target.touch(mode=0o600, exist_ok=False)
    target.write_bytes(b"not a database")
    assert configure() == 1
    assert path.read_bytes() == original
    assert target.read_bytes() == b"not a database"


@pytest.mark.parametrize("mode", ["vector_free", "agfs"])
@pytest.mark.parametrize("inherit", [False, True])
def test_faiss_onboard_rejects_vector_free_before_install(faiss_setup, mode, monkeypatch, capsys, inherit):
    path, configure = faiss_setup
    original = f"storage:\n  backend: agfs\nretrieval:\n  mode: {mode}\n".encode()
    if inherit:
        original += b'vector_db:\n  type: " FaIsS "\n  faiss_persist_dir: index\n'
    path.write_bytes(original)
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *args: pytest.fail("unexpected install"))
    assert configure(inherit=inherit) == 1
    message = capsys.readouterr().out
    assert "retrieval.mode" in message and "default" in message
    assert path.read_bytes() == original
    assert not (path.parent / "index").exists()


@pytest.mark.parametrize("encoding", ["gbk", "utf-8"])
def test_onboard_output_supports_redirected_console_encoding(monkeypatch, encoding):
    import io
    import sys

    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    monkeypatch.setattr(sys, "stdout", stream)
    for formatter in (onboard.info, onboard.ok, onboard.fail):
        print(formatter("保存配置"))
    stream.flush()
    output = stream.buffer.getvalue().decode(encoding)
    assert output.count("保存配置") == 3
    if encoding == "utf-8":
        assert all(symbol in output for symbol in "ℹ✓✗")


def test_faiss_uses_environment_for_new_local_index(monkeypatch, tmp_path):
    monkeypatch.setenv("FAISS_PERSIST_DIR", str(tmp_path))
    args = build_parser().parse_args([
        "onboard", "--mode", "local", "--vector-db", "faiss", "--storage-backend", "agfs",
    ])
    monkeypatch.setattr(onboard, "select", lambda prompt, options, default: options.index("FAISS"))
    selected, _ = onboard._step4_database(args)
    assert selected == {"type": "faiss", "faiss_persist_dir": str(tmp_path)}


def test_milvus_defaults_survive_wizard_rerun_and_explicit_changes(monkeypatch):
    from cli.lib.onboard_config import merge_config

    args = build_parser().parse_args(["onboard", "--mode", "docker", "--non-interactive"])
    raw = {"vector_db": {"type": "milvus", "milvus_uri": "http://existing:19530",
                         "milvus_collection": "existing", "milvus_db_name": "tenantdb",
                         "milvus_timeout": 9}}
    existing_defaults(args, raw)
    monkeypatch.setattr(onboard, "_print_header", lambda *args: None)
    vdb, _ = onboard._step4_database(args)
    assert vdb == raw["vector_db"]
    changed = {**vdb, "milvus_uri": "http://new:19530", "milvus_collection": "new"}
    assert merge_config(raw, {"vector_db": changed})["vector_db"] == changed


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_milvus_timeout_is_rejected_before_deployment(value):
    args = build_parser().parse_args(["onboard", "--mode", "docker", "--non-interactive",
                                     "--vector-db", "milvus", "--milvus-timeout", value])
    with pytest.raises(ValueError, match="finite and positive"):
        onboard._step4_database(args)


@pytest.mark.parametrize("non_interactive", [False, True])
@pytest.mark.parametrize("backend", ["chroma", "faiss"])
def test_docker_rejects_local_indexes_before_database_prompts(monkeypatch, non_interactive, backend):
    args = build_parser().parse_args(["onboard", "--mode", "docker", "--vector-db", backend])
    args.non_interactive = non_interactive
    monkeypatch.setattr(onboard, "select", lambda *a, **kw: pytest.fail("unexpected prompt"))
    with pytest.raises(ValueError, match="requires local/headless"):
        onboard._step4_database(args)


@pytest.mark.parametrize("backend", ["chroma", "faiss"])
def test_docker_environment_rejects_local_indexes(tmp_path, backend):
    with pytest.raises(ValueError, match="Unsupported Docker vector provider"):
        generate_quickstart_env({}, {}, vector_config={"type": backend},
                                output_path=tmp_path / "unsupported.env")
    assert not (tmp_path / "unsupported.env").exists()


def test_local_onboard_defaults_to_hybrid_on_bm25_opengauss(tmp_path, monkeypatch):
    from cli.lib.local_config import load_local_config

    path = tmp_path / "config.yaml"
    dsn = "host=example dbname=ogmemory"
    monkeypatch.setenv("OGMEM_CONFIG", str(path))
    monkeypatch.delenv("OGMEM_RETRIEVAL_HYBRID_ENABLED", raising=False)
    monkeypatch.setattr("cli.lib.process.find_project_root", lambda: tmp_path)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step2_llm", lambda args: {"provider": "mock", "model": "mock"})
    monkeypatch.setattr(onboard, "_step3_embedding", lambda *args: {
        "provider": "mock", "model": "mock", "dimension": 3,
    })
    monkeypatch.setattr("cli.lib.db_setup.check_postgresql", lambda _: True)
    monkeypatch.setattr("cli.lib.db_setup.check_opengauss_compatibility", lambda _: True)
    monkeypatch.setattr("cli.lib.db_setup.supports_opengauss_bm25", lambda connection: connection == dsn)
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *args: True)
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: False)

    args = build_parser().parse_args(["onboard", "--mode", "local", "--non-interactive", "--db-connection", dsn])
    assert onboard.run(args) == 0
    cfg = load_local_config(tmp_path, str(path))
    assert cfg.retrieval_hybrid_enabled is True
    assert cfg.llm_temperature == 0.7


@pytest.mark.parametrize(("previous_dsn", "previous_dialect", "expected_dialect"), [
    (None, None, "auto"),
    ("postgresql://user:pass@old/vector", "opengauss", "auto"),
    ("postgresql://user:pass@example/vector", "postgresql", "postgresql"),
])
def test_headless_onboard_saves_vector_dialect_for_independent_db(
    tmp_path, monkeypatch, previous_dsn, previous_dialect, expected_dialect,
):
    import yaml

    from cli.lib.local_config import load_local_config

    path = tmp_path / "config.yaml"
    mysql_dsn = "mysql://user:pass@example/memory"
    vector_dsn = "postgresql://user:pass@example/vector"
    if previous_dsn:
        path.write_text(yaml.safe_dump({"vector_db": {
            "type": "opengauss", "dialect": previous_dialect, "connection_string": previous_dsn,
        }}), encoding="utf-8")
    monkeypatch.setenv("OGMEM_CONFIG", str(path))
    monkeypatch.setattr("cli.lib.process.find_project_root", lambda: tmp_path)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(
        "cli.lib.db_setup.check_sql_database",
        lambda dsn, dialect: (dsn, dialect) == (mysql_dsn, "mysql"),
    )
    monkeypatch.setattr("cli.lib.db_setup.check_postgresql", lambda dsn: dsn == vector_dsn)
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *args: True)
    monkeypatch.setattr(onboard, "confirm", lambda *args, **kwargs: False)
    args = build_parser().parse_args([
        "onboard", "--mode", "headless", "--non-interactive", "--provider", "mock",
        "--sql-dialect", "mysql", "--db-connection", mysql_dsn,
        "--vector-db", "opengauss", "--vector-db-connection", vector_dsn,
    ])

    assert onboard.run(args) == 0
    cfg = load_local_config(tmp_path, str(path))
    assert (cfg.sql_dialect, cfg.sql_connection_string) == ("mysql", mysql_dsn)
    assert (cfg.vector_db_dialect, cfg.opengauss_connection_string) == (expected_dialect, vector_dsn)


def test_init_schema_auto_detects_opengauss_on_postgresql_uri(monkeypatch):
    from unittest.mock import MagicMock

    from cli.lib.db_setup import init_schema
    from fs.sql_adapter.dialect import resolve_sql_dialect

    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("openGauss 7.0.0",)
    driver = resolve_sql_dialect("postgresql").driver
    monkeypatch.setattr(driver, "connect", lambda dsn: conn)
    ensure = MagicMock()
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", ensure)

    assert init_schema("postgresql://user:pass@example/memory", "auto")
    cursor.execute.assert_called_once_with("SELECT version()")
    conn.rollback.assert_called_once()
    ensure.assert_called_once_with(conn, "opengauss")


@pytest.mark.parametrize("mode", ["local", "headless"])
@pytest.mark.parametrize("existing", [False, True])
def test_milvus_cli_parameters_survive_save_and_reload(tmp_path, monkeypatch, mode, existing):
    import yaml

    from cli.lib.local_config import load_local_config

    config_path = tmp_path / "config.yaml"
    if existing:
        config_path.write_text(yaml.safe_dump({"vector_db": {
            "type": "milvus", "milvus_uri": "http://old:19530", "milvus_collection": "old",
            "milvus_db_name": "old", "milvus_timeout": 2,
        }}))
    monkeypatch.setenv("OGMEM_CONFIG", str(config_path))
    monkeypatch.setattr("cli.lib.process.find_project_root", lambda: tmp_path)
    monkeypatch.setattr(onboard, "_step1_check", lambda args: True)
    monkeypatch.setattr(onboard, "_step2_llm", lambda args: {"provider": "mock", "model": "mock"})
    monkeypatch.setattr(onboard, "_step3_embedding", lambda *a: {
        "provider": "mock", "model": "mock", "dimension": 3,
    })
    monkeypatch.setattr(onboard, "_step_install_deps", lambda *a: True)
    monkeypatch.setattr(onboard, "confirm", lambda *a, **kw: False)
    args = build_parser().parse_args([
        "onboard", "--mode", mode, "--non-interactive", "--vector-db", "milvus",
        "--storage-backend", "agfs", "--milvus-uri", "http://selected:19530",
        "--milvus-collection", "selected", "--milvus-db-name", "selected_db",
        "--milvus-timeout", "7.5",
    ])
    assert onboard.run(args) == 0
    saved = yaml.safe_load(config_path.read_text())["vector_db"]
    assert saved == {"type": "milvus", "dimension": 3, "milvus_uri": "http://selected:19530",
                     "milvus_collection": "selected", "milvus_db_name": "selected_db",
                     "milvus_timeout": 7.5}
    runtime = load_local_config(tmp_path, str(config_path))
    assert (runtime.milvus_uri, runtime.milvus_collection_name, runtime.milvus_db_name,
            runtime.milvus_timeout) == ("http://selected:19530", "selected", "selected_db", 7.5)


@pytest.mark.parametrize("mode", ["local", "headless"])
def test_existing_memory_backend_can_be_changed_in_interactive_menu(monkeypatch, mode):
    args = build_parser().parse_args(["onboard", "--mode", mode, "--storage-backend", "agfs"])
    existing_defaults(args, {"vector_db": {"type": "memory"}})
    seen = []

    def choose(prompt, options, **kw):
        seen.append(kw["default"])
        return 1

    monkeypatch.setattr(onboard, "select", choose)
    vdb, _ = onboard._step4_database(args)
    assert seen == [0]
    assert vdb["type"] == "chroma"
