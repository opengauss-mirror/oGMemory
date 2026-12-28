"""Review regressions at session, AGFS rejection and snapshot boundaries."""
import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.errors import ConcurrentModificationError, NodeNotFoundError
from core.models import ContextNode, RequestContext, Role
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from service.migration.executor import ExecutorStore as MaintenanceStore
from tests.unit.fs.test_agfs_context_fs import _AtomicMemoryAGFSClient


@pytest.mark.parametrize('operation', ['create', 'move', 'delete'])
@pytest.mark.parametrize('prior_unknown', [False, True])
def test_settled_agfs_rejection_drains(make_admission, tmp_path, operation, prior_unknown):
    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client=client, mount_prefix='/local')
    ctx = RequestContext('acme', 'alice', 'agent', 's', 'review', Role.ROOT)
    node = ContextNode(uri='ctx://acme/users/alice/memories/preferences/editor',
                       context_type='MEMORY', category='preferences', owner_space='user:alice',
                       level=2, abstract='original', overview='original', content='original', metadata={'version': 1})
    if operation == 'create':
        fs.write_node(node, ctx)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    admission.guard(fs)
    with admission.scope():
        if prior_unknown:
            with pytest.raises(TimeoutError), admission.backend(write=True):
                raise TimeoutError("previous write remains unknown")
        with pytest.raises((ConcurrentModificationError, NodeNotFoundError)):
            if operation == 'create':
                fs.write_node(replace(node, metadata={'_expected_version': 0}), ctx)
            elif operation == 'move':
                fs.move_node(node.uri, node.uri + '-other', ctx)
            else:
                fs.delete_node(node.uri, ctx)
    gate.enter('export', mode='export')
    if prior_unknown:
        with pytest.raises(TimeoutError):
            gate.wait_drained('export', 0)
    else:
        gate.wait_drained('export', 0)


def test_old_session_checkpoint_cannot_overwrite_newer_state(tmp_path, monkeypatch):
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService
    from session.session_manager import SessionManager
    from tests.integration.conftest import InMemoryContextFS

    fs = InMemoryContextFS()
    ctx = RequestContext('acme', 'alice', 'agent', 's', 'review')
    old = SessionManager(get_context_fs=lambda: fs)
    old.add_message('s', 'user', 'old message', ctx)
    assert old.save_session_state('s', ctx)
    newer = SessionManager(get_context_fs=lambda: fs)
    newer.add_message('s', 'user', 'new message', ctx)
    assert newer.save_session_state('s', ctx)
    before = next(iter(fs._store.values())).content
    service = MemoryService(OgMemConfig(skill_sedimentation_enabled=False))
    service._session_mgr = old
    monkeypatch.setattr(service, '_session_mutation_scope', lambda *a, **kw: nullcontext())
    try:
        service._checkpoint_sessions_for_maintenance()
        assert next(iter(fs._store.values())).content == before
    finally:
        service._session_mgr = None
        service.shutdown()


def test_warm_archive_getter_is_available_during_export(make_admission, tmp_path, monkeypatch):
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService
    from tests.unit.service.migration.test_tree_backup import LocalClient

    client = LocalClient(tmp_path / 'files')
    client.path('/local').mkdir(parents=True)
    monkeypatch.setattr('server.memory_service.AGFSClient', lambda **kw: client)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    service = MemoryService(OgMemConfig(storage_backend='agfs', skill_sedimentation_enabled=False),
                            admission=make_admission(gate))
    original = service._get_archive_store()
    assert original is not None
    gate.enter('export', mode='export')
    try:
        assert service._get_archive_store() is original
    finally:
        gate.reopen('export')
        service.shutdown()




@pytest.mark.parametrize('failure', ['cleanup', 'transport'])
def test_unsettled_create_conflict_keeps_permit(make_admission, tmp_path, monkeypatch, failure):
    from pyagfs.exceptions import AGFSClientError
    from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError

    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client=client, mount_prefix='/local')
    ctx = RequestContext('acme', 'alice', 'agent', 's', 'review', Role.ROOT)
    node = ContextNode(uri='ctx://acme/users/alice/memories/preferences/editor',
                       context_type='MEMORY', category='preferences', owner_space='user:alice',
                       level=2, abstract='original', overview='original', content='original', metadata={})
    fs.write_node(node, ctx)
    if failure == 'cleanup':
        monkeypatch.setattr(fs, '_remove_staging', lambda *a, **kw: TimeoutError('unknown staging deletion'))
    else:
        def timeout(*args):
            raise AGFSClientError('request timeout')
        monkeypatch.setattr(client, 'mv', timeout)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    make_admission(gate).guard(fs)
    error = AGFSWriteCompletionUnconfirmedError if failure == "cleanup" else AGFSClientError
    with pytest.raises(error):
        fs.write_node(replace(node, metadata={'_expected_version': 0}), ctx)
    gate.enter('export', mode='export')
    with pytest.raises(TimeoutError):
        gate.wait_drained('export', 0)
