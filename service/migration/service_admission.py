"""Instance operation scopes and guards on actual backend calls."""
import inspect
import posixpath
import sys
import threading
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import partial, wraps
from pathlib import PurePosixPath

from core.agfs_layout import LEXICAL_OUTBOX_DIR
from core.errors import ServiceStoppingError
from core.uri_parser import write_operation_path
from service.migration.admission import Admission, Operation
from service.migration.maintenance import MaintenanceError, OperationKind, SourceContentPaused


def _content_path(path, mount_prefix):
    """Conservative classification of AGFS payload mutations, excluding runtime trees."""
    if mount_prefix is None:
        return True
    root = PurePosixPath(posixpath.normpath('/' + mount_prefix.strip('/'))).parts
    parts = PurePosixPath(posixpath.normpath(str(path))).parts
    relative = parts[len(root):]
    if parts[:len(root)] == root and len(relative) >= 2 and relative[0] == 'accounts':
        tail = relative[2:]
        if tail and tail[0] in {'_system', '.outbox', '.outbox-done', LEXICAL_OUTBOX_DIR, 'traces', 'tool-results'}:
            return False
        if write_operation_path(tail):
            return False
        if len(tail) >= 3 and tail[0] == 'sessions' and tail[2] == 'stage_results':
            return False
    return True


def _content_arguments(mount_prefix, /, *args, inspect_session_state=False, **kwargs):
    values = list(args) + [kwargs[k] for k in ('node', 'uri', 'path', 'from_uri', 'to_uri') if k in kwargs]
    uris = [getattr(value, 'uri', value) for value in values]
    uris = [uri for uri in uris if isinstance(uri, str) and uri.startswith('ctx://')]
    if uris:
        from service.migration.records import runtime_node
        return any(not runtime_node({'uri': uri}, inspect_session_state=inspect_session_state) for uri in uris)
    value = args[0] if args else kwargs.get('path')
    return _content_path(value, mount_prefix) if isinstance(value, str) else True


class ServiceAdmission(Admission):
    def __init__(self, store, participant):
        super().__init__(store, participant)
        self._runtime_backend = ContextVar(f'migration-runtime-{id(self)}', default=False)
        self._lock = threading.RLock()
        self._closing = False
        self._joined_read = ContextVar(f"joined-read-{id(self)}", default=None)

    def _can_share_read(self, operation):
        return (operation is not None and operation.active
                and (self._owns_operation(operation)
                     or self._joined_read.get() == (operation.token, self._owner())))

    def bind_joined_read(self, target):
        """Share a live permit with a worker joined by its caller."""
        operation = self._operation.get()
        if not self._can_share_read(operation):
            return target

        @contextmanager
        def joined():
            marker = self._joined_read.set((operation.token, self._owner()))
            try:
                yield
            finally:
                self._joined_read.reset(marker)

        if inspect.iscoroutinefunction(target):
            async def run_async(*args, **kwargs):
                with joined():
                    return await target(*args, **kwargs)
            return run_async
        return joined()(target)

    @contextmanager
    def scope(self, kind=OperationKind.READ, *, write=False, _shutdown=False):
        if write:
            kind = OperationKind.RUNTIME_WRITE
        if kind is OperationKind.READ and self._can_share_read(self._operation.get()):
            yield
            return
        with self._lock:
            if self._closing and not _shutdown and self._operation.get() is None:
                raise ServiceStoppingError("business process is stopping")
            permit = super().scope(kind)
            permit.__enter__()
        try:
            yield
        finally:
            permit.__exit__(*sys.exc_info())

    @contextmanager
    def access_stats_scope(self):
        # Retrieval remains available during export. Only its optional access
        # statistics may be omitted if the snapshot already owns the barrier.
        with ExitStack() as lifetime:
            try:
                lifetime.enter_context(self.content_scope())
            except SourceContentPaused:
                yield False
                return
            yield True

    @contextmanager
    def maintenance_scope(self, task):
        token = self.store.callback_operation(task, self.participant_id)
        operation = Operation(token, self._owner(), OperationKind.CONTENT_WRITE)
        marker = self._operation.set(operation)
        try:
            yield
            if operation.uncertain:
                raise MaintenanceError("maintenance callback has an unconfirmed write")
        finally:
            operation.active = False
            self._operation.reset(marker)
            if not operation.uncertain:
                self.store.finish_operation(token)

    @contextmanager
    def backend(self, *, write, http_rejections=False, content=True):
        lifetime = self.content_scope() if write and content else self.scope(write=write)
        with lifetime:
            runtime = self._runtime_backend.set(not content)
            try:
                yield
            except BaseException as exc:
                # Only backend mutations can be uncertain, not rejected parameters
                # or business result dictionaries. Never release on a guessed timeout.
                from core.errors import (
                    AccessDeniedError,
                    ConcurrentModificationError,
                    NodeNotFoundError,
                    WriteRejectedBeforePersistenceError,
                )
                from fs.agfs_adapter.client import NativeAGFSHTTPError, confirmed_rejection
                from fs.sql_adapter.pool import sql_write_settled

                # pyagfs wraps HTTP rejections but preserves their exception context.
                # Only definite filesystem rejections are complete; timeouts and
                # gateway/server errors can still leave remote writes in flight.
                rejected = (isinstance(exc, (NativeAGFSHTTPError, WriteRejectedBeforePersistenceError)) or
                            sql_write_settled(exc) or
                            (isinstance(exc, (AccessDeniedError, ConcurrentModificationError, NodeNotFoundError, TimeoutError))
                             and getattr(exc, 'agfs_rejection_settled', False) is True) or
                            (http_rejections and confirmed_rejection(exc)))
                if write and not rejected:
                    self.mark_write_uncertain()
                raise
            finally:
                self._runtime_backend.reset(runtime)

    def launch(self, target, *, args=(), kwargs=None, name=None, daemon=True):
        """Reserve the child's write permit before it can be delayed by scheduling."""
        with self._lock:
            if self._closing:
                raise ServiceStoppingError("business process is stopping")
            token = self.store.admit(participant_id=self.participant_id, kind=OperationKind.RUNTIME_WRITE)
        operation = Operation(token, (), OperationKind.RUNTIME_WRITE)

        def run():
            operation.owner = self._owner()
            marker = self._operation.set(operation)
            try:
                target(*args, **(kwargs or {}))
            finally:
                operation.active = False
                try:
                    if not operation.uncertain:
                        self.store.finish_operation(token)
                finally:
                    self._operation.reset(marker)

        thread = None
        try:
            thread = threading.Thread(target=run, name=name, daemon=daemon)
            thread.start()
        except BaseException:
            if thread is None or thread.ident is None:
                self.store.finish_operation(token)
            raise
        return thread

    def wrap(self, function, *, write=False, backend=False, http_rejections=False, content=True):
        def scope_for(args, kwargs):
            payload = content(*args, **kwargs) if callable(content) else content
            return (partial(self.backend, http_rejections=http_rejections, content=payload)
                    if backend else self.scope)
        if inspect.isasyncgenfunction(function):
            @wraps(function)
            async def async_iterate(*args, **kwargs):
                with scope_for(args, kwargs)(write=write):
                    async for value in function(*args, **kwargs):
                        yield value
            return async_iterate
        if inspect.isgeneratorfunction(function):
            @wraps(function)
            def iterate(*args, **kwargs):
                with scope_for(args, kwargs)(write=write):
                    yield from function(*args, **kwargs)
            return iterate
        if inspect.isgeneratorfunction(getattr(function, "__wrapped__", None)):
            @wraps(function)
            @contextmanager
            def context(*args, **kwargs):
                # Only acquisition/release are backend calls. The caller's
                # exception is not evidence of an unfinished remote mutation.
                payload = content(*args, **kwargs) if callable(content) else content
                lifetime = self.content_scope() if write and payload else self.scope(write=write)
                with lifetime:
                    manager = function(*args, **kwargs)
                    with scope_for(args, kwargs)(write=write):
                        value = manager.__enter__()
                    try:
                        yield value
                    except BaseException:
                        error = sys.exc_info()
                        with scope_for(args, kwargs)(write=write):
                            suppressed = manager.__exit__(*error)
                        if not suppressed:
                            raise
                    else:
                        with scope_for(args, kwargs)(write=write):
                            manager.__exit__(None, None, None)
            return context
        if inspect.iscoroutinefunction(function):
            @wraps(function)
            async def asynchronous(*args, **kwargs):
                with scope_for(args, kwargs)(write=write):
                    return await function(*args, **kwargs)
            return asynchronous
        @wraps(function)
        def call(*args, **kwargs):
            with scope_for(args, kwargs)(write=write):
                return function(*args, **kwargs)
        return call

    def guard(self, storage, *, mount_prefix=None):
        """Keep concrete adapter types while guarding public backend methods.

        Unknown operations are mutations. Private transport members must not be
        handed to business callers; migration uses independently opened adapters.
        """
        if storage is None or getattr(storage, "_migration_guard", None) is self:
            return storage
        if getattr(storage, "_migration_guard", None) is not None:
            raise MaintenanceError("storage is already bound to another instance")
        skip = {"close", "close_all", "shutdown", "stop"}
        from pyagfs.client import AGFSClient
        from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
        from fs.agfs_adapter.client import AGFS_SDK_MIGRATION_READ_METHODS, NativeAGFSClient
        from fs.trace_contract import TRACE_READ_METHODS

        reads = set()
        runtime_writes = set()
        private_writes = set()
        for adapter_type in type(storage).__mro__:
            reads.update(AGFS_SDK_MIGRATION_READ_METHODS.get(adapter_type, ()))
            reads.update(vars(adapter_type).get('migration_read_methods', ()))
            runtime_writes.update(vars(adapter_type).get('migration_runtime_writes', ()))
            private_writes.update(vars(adapter_type).get('migration_private_writes', ()))
        # AGFS publishes session state across several files. Its recovery hint
        # must become visible in one operation before the source scan starts.
        content_arguments = partial(_content_arguments, mount_prefix,
                                    inspect_session_state=isinstance(storage, AGFSContextFS))
        for name in dir(type(storage)):
            if name.startswith("_") or name in skip:
                continue
            function = getattr(storage, name, None)
            if not inspect.ismethod(function):
                continue
            write = name not in reads
            # mkdir and rm issue one HTTP request. In particular write()
            # retries internally: a final rejection cannot settle earlier timeouts.
            single_attempt = isinstance(storage, AGFSClient) and name in {'mkdir', 'rm', 'mv'}
            if isinstance(storage, AGFSClient) and name == 'write':
                original_write = function
                @wraps(original_write)
                def write_once(path, data, max_retries=0, _write=original_write):
                    return _write(path, data, max_retries=0)
                function = write_once
            # Trace reads take runtime evidence identifiers, not content node URIs.
            # Keep the adapter's admission kind (SQL paging can perform writes).
            trace_read = not write and name in TRACE_READ_METHODS
            content = False if name in runtime_writes or trace_read else content_arguments
            if write and isinstance(storage, (AGFSClient, NativeAGFSClient)):
                signature = inspect.signature(function)
                @wraps(function)
                def transport(*args, _function=function, _write=write,
                              _signature=signature, _rejections=single_attempt, **kwargs):
                    bound = _signature.bind(*args, **kwargs).arguments
                    paths = [value for key, value in bound.items()
                             if key in {'path', 'src', 'dst', 'source', 'destination'}]
                    payload = any(_content_path(p, mount_prefix) for p in paths) if paths else True
                    if self._runtime_backend.get():
                        payload = False  # Actual content adapters still acquire their own permit.
                    with self.backend(write=_write, http_rejections=_rejections, content=payload):
                        return _function(*args, **kwargs)
                setattr(storage, name, transport)
            else:
                setattr(storage, name, self.wrap(function, write=write, backend=True,
                                                 http_rejections=single_attempt, content=content))
        # A read may repair storage through private mutation primitives.
        for name in private_writes:
            mutation = getattr(storage, name, None)
            if callable(mutation):
                setattr(storage, name, self.wrap(mutation, write=True, backend=True,
                                                  content=(lambda *a, **kw: not self._runtime_backend.get()
                                                           and content_arguments(*a, **kw))
                                                  if name not in runtime_writes else False))
        storage._migration_guard = self
        return storage


def control_client(client, admission, prefix):
    """Allow only control-namespace reads; every mutation retains admission."""

    readers = {name: getattr(client, name) for name in ('read', 'cat', 'ls') if callable(getattr(client, name, None))}
    admission.guard(client, mount_prefix=prefix)
    root = posixpath.normpath('/' + prefix.strip('/'))
    def control_path(path, *, parents=False, listing=False):
        normalized = posixpath.normpath(path)
        relative = normalized[len(root.rstrip('/')) + 1:] if normalized.startswith(root.rstrip('/') + '/') else ''
        parts = relative.split('/')
        return ((listing and parts == ['accounts']) or parts[0] == '_system' or
                (len(parts) >= 3 and parts[0] == 'accounts' and parts[2] == '_system') or
                (parents and ((normalized == '/' or normalized == root or root.startswith(normalized + '/')) or
                              (parts[0] == 'accounts' and len(parts) <= 2))))
    for method in ('write', 'write_stream', 'mkdir', 'rm', 'mv', 'create'):
        mutation = getattr(client, method, None)
        if not callable(mutation):
            continue
        signature = inspect.signature(mutation)
        @wraps(mutation)
        def mutate(*args, _method=method, _mutation=mutation, _signature=signature, **kwargs):
            paths = [value for key, value in _signature.bind(*args, **kwargs).arguments.items()
                     if key in {'path', 'source', 'destination', 'src', 'dst'}]
            if not paths or not all(control_path(path, parents=_method == 'mkdir') for path in paths):
                raise MaintenanceError('control client cannot mutate business storage')
            # The guarded transport classifies the outcome of its own request.
            runtime = admission._runtime_backend.set(True)
            try:
                return _mutation(*args, **kwargs)
            finally:
                admission._runtime_backend.reset(runtime)
        setattr(client, method, mutate)
    for name, original in readers.items():
        @wraps(original)
        def read(path, *args, _original=original, _name=name, **kwargs):
            if not control_path(path, listing=_name == 'ls' and not args and not kwargs):
                raise MaintenanceError('control client cannot read business storage')
            return _original(path, *args, **kwargs)
        setattr(client, name, read)
    return client


def install(service, admission):
    """Bind one service and its concrete storage clients to admission control."""
    service._admission = admission
    # The owner declares the cache used by each lazily opened business adapter.
    for name, cached_attribute in service._admitted_storage_factories().items():
        original = getattr(service, name)
        def factory(*args, _original=original, _cached=cached_attribute, **kwargs):
            # Admission precedes adapter construction, which may initialize a
            # schema or a directory before its returned methods can be guarded.
            constructing = _cached is None or getattr(service, _cached, None) is None
            with admission.backend(write=constructing, content=False):
                return service._guard_storage(_original(*args, **kwargs))
        setattr(service, name, wraps(original)(factory))
    control = {
        "shutdown", "health", "build_context", "get_auth_service", "get_key_manager",
        "get_tenant_admin_service", "get_control_plane_store", "get_audit_service", "get_llm",
        "start_extraction_recovery", "stop_skill_sedimentation",
    }
    for name, method in inspect.getmembers(type(service), inspect.isfunction):
        if name.startswith("_") or name in control or isinstance(vars(type(service)).get(name), staticmethod):
            continue
        setattr(service, name, admission.wrap(getattr(service, name)))
    for name in ("_run_dispose_background", "_process_agent_memory", "_refresh_write_outcomes"):
        setattr(service, name, admission.wrap(getattr(service, name)))
