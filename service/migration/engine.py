"""Coordinated snapshot export and verified target merge."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cli import __version__
from service.migration.assets import Assets
from service.migration.confirmation import PreflightConfirmation
from service.migration.description import (
    compatibility,
    describe,
    model_dimension,
    validate_instance_features,
    validate_migration_scope,
)
from service.migration.package import (
    DATASETS,
    PackageError,
    open_package,
    package_identity,
    write_package,
)
from service.migration.records import (
    archive_uri,
    identity,
    normalize_archive,
    normalize_node,
    normalize_relation,
    validate_record,
)
from service.migration.durability import export_staging_prefix, sync_directory_and_parent
from service.migration.storage import storage


def record_key(kind, record):
    if kind == "nodes":
        return record["uri"].rstrip("/")
    if kind == "archives":
        return archive_uri(record)
    key = [record[k] for k in ("from_uri", "to_uri", "relation_type")]
    if "target_created_at" in record:
        key.append(record["target_created_at"])
    return json.dumps(key)


class Inventory:
    """Disk-backed validation avoids retaining every node or ID in process memory."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE records (kind TEXT, key TEXT, body TEXT, PRIMARY KEY(kind,key))"
        )
        self.db.execute(
            "CREATE TABLE refs (source TEXT, target TEXT, account TEXT, archive INTEGER)"
        )
        self.db.execute("CREATE TABLE archives (account TEXT, id TEXT, uri TEXT)")
        self.db.execute("CREATE TABLE locations (path TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL)")
        self.db.execute("CREATE INDEX archive_identity ON archives(account,id)")
        self.db.execute(
            "CREATE INDEX record_scope ON records "
            "(kind,json_extract(body,'$.account_id'),json_extract(body,'$.owner_space'),key)"
        )

    def close(self):
        self.db.close()

    def add(self, kind, r):
        validate_record(kind, r)
        shared = kind == "space_nodes"
        if shared:
            kind = "nodes"
        r = {
            "nodes": normalize_node,
            "archives": normalize_archive,
            "relations": normalize_relation,
        }[kind](r)
        key = record_key(kind, r)
        body = json.dumps(r, sort_keys=True, ensure_ascii=False, allow_nan=False)
        try:
            self.db.execute("INSERT INTO records VALUES(?,?,?)", (kind, key, body))
        except sqlite3.IntegrityError as exc:
            old = self.db.execute(
                "SELECT body FROM records WHERE kind=? AND key=?", (kind, key)
            ).fetchone()[0]
            if kind == "relations" and old == body:
                return
            raise PackageError(f"duplicate {kind} identity") from exc
        if kind in {"nodes", "archives"} and not shared:
            from fs.agfs_adapter.agfs_context_fs import uri_to_path

            uri = r["uri"] if kind == "nodes" else archive_uri(r)
            try:
                self.db.execute("INSERT INTO locations VALUES(?,?,?)", (uri_to_path(uri), kind, key))
            except sqlite3.IntegrityError as exc:
                raise PackageError(f"两条迁移记录映射到同一存储路径：{uri_to_path(uri)}") from exc
        if kind == "archives":
            self.db.execute(
                "INSERT INTO archives VALUES(?,?,?)", (r["account_id"], r["archive_id"], key)
            )
        elif kind == "relations":
            for target in (r["from_uri"], r["to_uri"]):
                self.db.execute(
                    "INSERT INTO refs VALUES(?,?,?,0)",
                    (
                        key,
                        target.rstrip("/"),
                        "",
                    ),
                )
        elif kind == "nodes":
            self._references(r["metadata"], key, r["account_id"])

    def remove_shared_nodes(self):
        predicate = "kind='nodes' AND json_extract(body,'$.owner_space') LIKE 'space:%'"
        self.db.execute('DELETE FROM refs WHERE source IN (SELECT key FROM records WHERE ' + predicate + ')')
        self.db.execute('DELETE FROM records WHERE ' + predicate)

    def storage_paths(self):
        yield from self.db.execute("SELECT path,kind,key FROM locations")

    def find(self, kind, key):
        row = self.db.execute(
            "SELECT body FROM records WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def find_node(self, uri):
        return self.find("nodes", record_key("nodes", {"uri": uri}))

    def has_records(self):
        return self.db.execute("SELECT 1 FROM records LIMIT 1").fetchone() is not None

    def storage_identity(self, path):
        return self.db.execute("SELECT kind,key FROM locations WHERE path=?", (path,)).fetchone()

    def _references(self, value, source, account):
        if isinstance(value, dict):
            for child in value.values():
                self._references(child, source, account)
        elif isinstance(value, list):
            for child in value:
                self._references(child, source, account)
        elif isinstance(value, str) and (
            value.startswith(("trace://", "tool-result://"))
            or (
                value.startswith("ctx://")
                and unquote(urlsplit(value).path).split("/")[1:2] == ["traces"]
            )
        ):
            raise PackageError("external trace/tool evidence is not supported by migration v1")
        elif isinstance(value, str) and value.startswith("prov:"):
            from core.provenance_resolver import ProvenanceResolver

            parsed = ProvenanceResolver.parse_id(value)
            if parsed["version"] != 1:
                raise PackageError("unsupported provenance version")
            if parsed["source_type"] == "memory" and identity(parsed["source_id"])[0] != account:
                raise PackageError("cross-account provenance reference")
            if parsed["source_type"] not in {"memory", "archive"}:
                raise PackageError("unsupported provenance source; cannot preserve evidence")
            self.db.execute(
                "INSERT INTO refs VALUES(?,?,?,?)",
                (
                    source,
                    parsed["source_id"].rstrip("/"),
                    account,
                    int(parsed["source_type"] == "archive"),
                ),
            )

    def finish(self):
        self.db.commit()
        missing = self.db.execute("""SELECT source,target FROM refs f WHERE
            (archive=0 AND NOT EXISTS(SELECT 1 FROM records r WHERE r.key=f.target AND r.kind IN ('nodes','archives')))
            OR (archive=1 AND (SELECT count(*) FROM archives a WHERE a.account=f.account AND a.id=f.target)<>1)
            LIMIT 1""").fetchone()
        if missing:
            raise PackageError(f"missing or ambiguous reference: {missing[1]}")
        # A history archive must not also be imported as an ordinary node.
        if self.db.execute(
            "SELECT 1 FROM records a JOIN records b ON a.key=b.key WHERE a.kind='nodes' AND b.kind='archives' LIMIT 1"
        ).fetchone():
            raise PackageError("duplicate archive/node identity")

    def records(self, kind, *, scope=None):
        sql = "SELECT body FROM records WHERE kind=?"
        params = [kind]
        if scope is not None:
            sql += (
                " AND json_extract(body,'$.account_id')=? AND json_extract(body,'$.owner_space')=?"
            )
            params.extend(scope)
        for (body,) in self.db.execute(sql + " ORDER BY key", params):
            yield json.loads(body)

    def summary(self):
        result = {}
        for kind in DATASETS:
            count, digest = 0, hashlib.sha256()
            for r in self.records(kind):
                digest.update(
                    json.dumps(
                        r, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                )
                digest.update(b"\n")
                count += 1
            result[kind] = {"count": count, "sha256": digest.hexdigest()}
        return result


@contextmanager
def inventory(path, reader, *, validate_references=True, shared_records=()):
    inv = Inventory(path)
    try:
        for kind in DATASETS:
            for r in reader(kind):
                inv.add(kind, r)
        for node in shared_records:
            inv.add('space_nodes', node)
        if validate_references:
            inv.finish()
        yield inv
    finally:
        inv.close()


def target_inventory(path, adapter, assets):
    def read(kind):
        for record in adapter.records(kind):
            yield assets.capture(record, copy_bytes=False) if kind == 'nodes' else record
    shared = (assets.capture(row, copy_bytes=False) for row in adapter.records("space_nodes")) if hasattr(adapter, "restore_space_catalog") else ()
    return inventory(path, read, shared_records=shared)


class MigrationService:
    def __init__(self, cfg, *, adapter_factory=storage, index_factory=None, asset_root=None, snapshot_scope=None):
        self.cfg = cfg
        self.adapter_factory = adapter_factory
        self.index_factory = index_factory
        self.asset_root = asset_root
        self.snapshot_scope = snapshot_scope or nullcontext

    @property
    def _sql_storage(self):
        from service.migration.rebuild import uses_sql_node_storage

        return uses_sql_node_storage(self.cfg)

    def export(self, destination, progress=lambda **kw: None):
        validate_instance_features(self.cfg)
        destination = Path(destination)
        progress(phase="validating")
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=export_staging_prefix(destination)) as tmp, ExitStack() as lifetime:
            assets = Assets(self.asset_root, tmp)
            spaces = shared_description = None
            with self.snapshot_scope() as check_snapshot, self.adapter_factory(self.cfg) as adapter:
                adapter.content_snapshot = callable(check_snapshot)
                progress(phase="snapshotting", completed=0)
                adapter.check()
                source_backend = adapter.backend
                environment = describe(self.cfg, adapter, load_model=False)
                inv = Inventory(Path(tmp) / "source.sqlite")
                lifetime.callback(inv.close)
                next_report = time.monotonic() + 1
                for completed, (kind, record) in enumerate(adapter.export_records(DATASETS), 1):
                    if callable(check_snapshot):
                        check_snapshot()
                    inv.add(kind, assets.capture(record) if kind == "nodes" else record)
                    if time.monotonic() >= next_report:
                        progress(phase="snapshotting", completed=completed)
                        next_report = time.monotonic() + 1
                if getattr(self.cfg, 'shared_spaces_enabled', False):
                    from service.migration.space_catalog import SpaceCatalog
                    from service.migration.space_inventory import SpaceInventory
                    catalog = SpaceCatalog(adapter)
                    shared_description = catalog.description()
                    def catalog_rows():
                        for row in catalog.records():
                            if callable(check_snapshot):
                                check_snapshot()
                            yield row
                    def shared_nodes():
                        for row in adapter.records('space_nodes'):
                            if callable(check_snapshot):
                                check_snapshot()
                            yield assets.capture(row)
                    spaces = SpaceInventory(Path(tmp) / 'spaces.sqlite', catalog_rows(), shared_nodes())
                    lifetime.callback(spaces.close)
            if spaces is not None:
                for node in spaces.records('space_nodes'):
                    inv.add('space_nodes', node)
                spaces.validate_dependencies(inv)
            # All records and attachment bytes are fixed. Release the source write
            # barrier before compression; later source changes are not included.
            inv.finish()
            if environment["embedding"]["provider"] == "st":
                environment["embedding"]["dimension"] = model_dimension(self.cfg, "st")
            counts = inv.summary()
            progress(phase="exporting", counts=counts, completed=sum(v["count"] for v in counts.values()))
            staged = Path(tmp) / "package.tar.gz"
            datasets = {kind: inv.records(kind) for kind in DATASETS}
            if spaces is not None:
                datasets['nodes'] = (row for row in inv.records('nodes') if not row['owner_space'].startswith('space:'))
                datasets.update({kind: spaces.records(kind) for kind in ('spaces', 'space_nodes')})
            write_package(
                staged,
                datasets,
                source_backend=source_backend,
                source_version="ogmem/" + __version__,
                shared_spaces=shared_description,
                source_environment=environment,
                blobs=assets.files.values(),
            )
            with open_package(staged, staging_parent=Path(tmp)) as package:
                digest = package.archive_sha256
            # A configured directory may be traversable by other local users.
            staged.chmod(staged.stat().st_mode & 0o640)
            with staged.open("rb+") as stream:
                os.fsync(stream.fileno())
            os.link(staged, destination)
            try:
                sync_directory_and_parent(destination.parent)
                return {
                    "data": counts,
                    "source_backend": source_backend,
                    "archive_bytes": destination.stat().st_size,
                    "archive_sha256": digest,
                    **({"shared_spaces": {"spaces": spaces.count(), "action": "exported"}} if spaces else {}),
                }
            except BaseException:
                destination.unlink(missing_ok=True)
                raise

    @contextmanager
    def _validated_input(self, source, *, expected_sha256=None, online=True):
        """Validate one package and keep its checked inventory alive for the caller."""
        with open_package(source) as package:
            if expected_sha256 is not None and package.archive_sha256 != expected_sha256:
                raise PackageError("uploaded package differs from preflight")
            scope = inventory(package.root / "incoming.sqlite", package.records)
            if "shared_spaces" in package.manifest:
                if not online:
                    raise PackageError("shared-space packages require online migration")
                from service.migration.space_scope import incoming_scope
                scope = incoming_scope(package)
            with scope as inv:
                if online:
                    validate_migration_scope(package.manifest, self.cfg)
                assets = Assets(self.asset_root, package.root)
                assets.validate(package, inv, check_target=not online)

                # Reject malformed typed Agent records and projections before target writes.
                from service.migration.rebuild import records_for_node, validate_lexical_records, validate_relation_endpoints

                for node in inv.records("nodes"):
                    records_for_node(node, sql_storage=self._sql_storage)
                validate_relation_endpoints(self.cfg, inv)
                validate_lexical_records(self.cfg, inv)
                yield package, inv, assets

    def preview(self, source, *, indexes=None, applied=None):
        from service.migration.bundle import check_sql_recovery
        from service.migration.merge import preview_counts
        from service.migration.rebuild import (
            validate_target_model,
            validate_vector_records,
            validate_vector_target,
            verify_target_vector_inventory,
        )

        with self._validated_input(source) as (package, incoming, assets):
            # Reuse this process's registered native client. Opening a second
            # Chroma client before the drain would retain the old native cache.
            with self.adapter_factory(self.cfg) as adapter, ExitStack() as lifetime:
                adapter.check()
                target = describe(self.cfg, adapter)
                validate_target_model(self.cfg, target['embedding']['dimension'])
                projection = lifetime.enter_context((indexes or self._indexes)())
                vector_free = getattr(self.cfg, "agfs_retrieval_enabled", False)
                if not vector_free and projection.embedder is None:
                    projection.embedder = self.cfg.to_provider_config().create_embedder()
                vector, embedder = projection.vector, projection.embedder
                if not vector_free:
                    validate_vector_target(vector, include_embedding=False)
                with target_inventory(package.root / 'target.sqlite', adapter, assets) as existing:
                    selection = self._select_spaces(package, incoming, adapter, existing, vector)
                    assets.validate(package, incoming, check_declared=False)
                    adapter.validate_restore(incoming, existing)
                    if not vector_free:
                        validate_vector_records(vector, embedder, self.cfg.to_provider_config().embedding_dimension,
                                                incoming, sql_storage=self._sql_storage)
                        verify_target_vector_inventory(vector, existing, include_embedding=False)
                    counts = preview_counts(incoming, existing, applied)
                check_sql_recovery(self.cfg, projection, lifetime)
            return {'archive_sha256': package.archive_sha256, 'data': incoming.summary(), 'counts': counts,
                    'compatibility': compatibility(package.manifest.get('source_environment'), target),
                    **({'shared_spaces': selection} if selection else {})}

    @contextmanager
    def _indexes(self):
        from service.migration.rebuild import Rebuilder

        try:
            obj = (self.index_factory or Rebuilder)(self.cfg)
        except PackageError:
            raise
        except ValueError as exc:
            raise PackageError(
                "target vector configuration or stored index schema is invalid"
            ) from exc
        try:
            yield obj
        finally:
            obj.close()

    def _select_spaces(self, package, incoming, adapter, existing, vector):
        spaces = getattr(incoming, 'spaces', None)
        if spaces is None:
            return None
        from service.migration.space_scope import discard_shared
        from service.migration.space_selection import select_spaces
        selection = select_spaces(package.manifest, spaces, self.cfg, adapter, existing, vector)
        if selection['action'] != 'import':
            discard_shared(incoming)
        return selection

    def merge(self, source, *, task, recovery_factory, llm, progress=lambda **kw: None, confirmation=None,
              timeout=30):
        """Merge into a backed-up, exclusively admitted target instance.

        The instance controller supplies bound backup adapters and lifecycle
        callbacks.
        """
        from service.migration.merge import MergePlan, PolicyConflictResolver
        from service.migration.rebuild import (
            records_for_node,
            validate_lexical_records,
            validate_relation_endpoints,
            validate_target_model,
            validate_vector_target,
        )

        confirmation = confirmation if confirmation is not None else PreflightConfirmation()
        with (
            self._validated_input(source, expected_sha256=confirmation.expected_sha256) as (package, incoming, assets),
            ExitStack() as lifetime,
        ):
            request_identity = package_identity(package.manifest)
            recovery = lifetime.enter_context(recovery_factory(request_identity, incoming))
            if recovery.request_identity != request_identity:
                raise PackageError('recovery task must be bound to the validated package')
            plan = adapter = indexes = None
            target = selection = None
            refresh = recovery.refresh

            def release_and_refresh():
                if indexes is not None:
                    indexes.close()
                refresh()

            recovery.refresh = release_and_refresh

            def prepare():
                nonlocal adapter, indexes, target, plan, selection
                progress(phase='planning')
                adapter = lifetime.enter_context(self.adapter_factory(self.cfg))
                adapter.check()
                target_description = describe(self.cfg, adapter)
                validate_target_model(self.cfg, target_description['embedding']['dimension'])
                indexes = lifetime.enter_context(self._indexes())
                if indexes.vector is not None:
                    validate_vector_target(indexes.vector)


                target = lifetime.enter_context(target_inventory(package.root / 'target.sqlite', adapter, assets))
                selection = self._select_spaces(package, incoming, adapter, target, indexes.vector)
                if selection:
                    from service.migration.space_selection import confirm_selection
                    confirm_selection(selection, confirmation.shared_selection)
                assets.validate(package, incoming, check_declared=False)
                adapter.validate_restore(incoming, target)
                indexes.validate_existing()
                from service.migration.rebuild import verify_target_vector_inventory
                if indexes.vector is not None:
                    verify_target_vector_inventory(indexes.vector, target)
                indexes.validate_records(incoming)

            def apply():
                nonlocal plan
                # Conflict policies may invoke a model. Execute them only once
                # the complete recovery point is durable, then validate outputs
                # before their first business write.
                resolver = PolicyConflictResolver(target, llm,
                    card_format_enabled=bool(getattr(self.cfg, 'memory_card_format_enabled', False)))
                with recovery.gate.receipt_lookup() as applied:
                    plan = MergePlan(package.root / 'merged.sqlite', target, incoming, resolver, applied=applied)
                lifetime.callback(plan.close)
                if getattr(self.cfg, 'shared_spaces_enabled', False):
                    plan.bind_shared_source_epochs(target, preserve=bool(selection and selection['action'] == 'import'))
                adapter.validate_restore(plan.inventory, physically_checked_inventories=(target, incoming))
                validate_relation_endpoints(self.cfg, plan.inventory)
                validate_lexical_records(self.cfg, plan.inventory)
                indexes.validate_records(plan.inventory)
                assets.validate_merged(package, plan.inventory.records('nodes'))
                # Resolve attachments before entering the backend mutation scope;
                # preparation failures must not become unknown remote writes.
                adapter.merge_nodes(plan.prepared_nodes(lambda record: assets.restore(package, record)))
                if selection and selection['action'] == 'import':
                    adapter.restore_space_catalog(incoming.spaces)
                adapter.restore('archives', plan.changes('archives'))
                adapter.replace_relations(plan.affected_relations())
                # Delete only obsolete levels of changed nodes. Unchanged vectors
                # retain their actual values; newly imported vectors use target models.
                for record in plan.changes('nodes'):
                    old = target.find_node(record['uri'])
                    if old and indexes.vector is not None:
                        new_ids = {item.id for item in records_for_node(record, sql_storage=self._sql_storage)}
                        previous = records_for_node(old, sql_storage=self._sql_storage)
                        obsolete = [item.id for item in previous if item.id not in new_ids]
                        if obsolete:
                            indexes.vector.delete(obsolete, account_id=old['account_id'])
                count = indexes.rebuild(plan.inventory, progress, changed=lambda: plan.changes('nodes'))
                if selection and selection['action'] == 'import':
                    adapter.publish_space_projections(incoming.spaces.records('space_nodes'), indexes.vector)
                return {'data': plan.inventory.summary(), 'changes': plan.counts, 'index_records': count,
                        **({'shared_spaces': selection} if selection else {})}

            def verify():
                with target_inventory(package.root / 'verified.sqlite', adapter, assets) as actual:
                    if actual.summary() != plan.inventory.summary():
                        raise PackageError('merged data differs from the validated plan')
                indexes.verify(plan.inventory)
                if selection and selection["action"] == "import":
                    adapter.verify_space_catalog(incoming.spaces)

            return recovery.run(task, apply, verify, prepare=prepare, timeout=timeout,
                                receipts=lambda: plan.receipts(), progress=progress)

    def _check_target(self, adapter, inv):
        from service.migration.rebuild import validate_target_model

        adapter.validate_restore(inv)
        adapter.check(empty=True)
        target = describe(self.cfg, adapter)
        validate_target_model(self.cfg, target["embedding"]["dimension"])
        return target

    def preflight(self, source):
        with self._validated_input(source, online=False) as (package, inv, _):
            with self.adapter_factory(self.cfg) as adapter:
                target = self._check_target(adapter, inv)
            with self._indexes() as indexes:
                indexes.check_empty()
                indexes.validate_records(inv)
            return {
                "data": inv.summary(),
                "source_backend": package.manifest["source_backend"],
                "target_backend": self.cfg.storage_backend,
                "vector_backend": self.cfg.vector_db_type,
                "compatibility": compatibility(package.manifest.get("source_environment"), target),
            }


    def restore(self, source, progress=lambda **kw: None):
        progress(phase="validating")
        # A GUI preview is advisory. Revalidate the current package and target,
        # then retain this same validated staging area through restore/verify.
        with self._validated_input(source, online=False) as (package, inv, assets):
            expected = inv.summary()
            with self.adapter_factory(self.cfg) as adapter:
                self._check_target(adapter, inv)
                with self._indexes() as indexes:
                    indexes.check_empty()
                    indexes.validate_records(inv)
                    # Probe the model before writing any canonical data.
                    indexes.probe()
                    progress(phase="restoring", counts={k: dict(v) for k, v in expected.items()})
                    for kind in ("nodes", "archives", "relations"):
                        records = inv.records(kind)
                        if kind == "nodes":
                            records = (assets.restore(package, r) for r in records)
                        adapter.restore(kind, records)
                    progress(phase="reindexing")
                    indexed = indexes.rebuild(inv, progress)
                    progress(phase="verifying")

                    def read_restored(kind):
                        for record in adapter.records(kind):
                            yield (
                                assets.capture(record, copy_bytes=False)
                                if kind == "nodes"
                                else record
                            )

                    with inventory(package.root / "restored.sqlite", read_restored) as restored:
                        if expected != restored.summary():
                            raise PackageError("restored data differs from migration package")
                    indexes.verify(inv)
                    return {
                        "data": expected,
                        "index_records": indexed,
                        "target_backend": adapter.backend,
                        "next_step": "Stop migration mode, configure identities and start the normal service.",
                    }
