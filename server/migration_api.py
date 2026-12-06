"""ROOT-only migration routes on the normal Memory Viewer server."""
import hashlib
from tempfile import TemporaryFile
from urllib.parse import parse_qs
from uuid import UUID

from flask import Blueprint, current_app, jsonify, request, send_file
from werkzeug.exceptions import (
    BadRequest,
    HTTPException,
    RequestEntityTooLarge,
    UnsupportedMediaType,
)
from werkzeug.wsgi import get_input_stream

from server.auth import AuthenticationError, AuthService, matches_root_key
from service.migration.instance import InstanceMigration
from service.migration.confirmation import PreflightConfirmation
from service.migration.jobs import MAX_UPLOAD_BYTES, InstanceJobs
from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError


def create_migration_blueprint(get_service):
    api = Blueprint('instance_migration', __name__, url_prefix='/api/v1/migration')

    def authorize(headers=None):
        cfg = get_service()._cfg
        headers = dict(request.headers) if headers is None else headers
        key = AuthService.extract_api_key({str(k).lower(): v for k, v in headers.items()})
        if not key:
            raise AuthenticationError('请使用 ROOT 管理员身份连接。')
        # ROOT is the configured instance key in AuthService. Resolving it does
        # not require bootstrapping SQL business tables during maintenance.
        if not matches_root_key(cfg, key):
            raise PermissionError('记忆迁移仅允许已认证的 ROOT 管理员操作。')

    def jobs():
        service = get_service()
        return InstanceJobs(InstanceMigration(service, asset_root=getattr(service._cfg, 'migration_asset_root', None)))

    @api.before_request
    def check_identity():
        if request.endpoint == 'instance_migration.download' and request.method == 'POST':
            if request.mimetype != 'application/x-www-form-urlencoded':
                raise UnsupportedMediaType()
            raw = get_input_stream(request.environ, max_content_length=16 * 1024).read()
            values = parse_qs(raw.decode('ascii'), max_num_fields=1).get('key', [])
            authorize({'X-API-Key': values[0] if values else ''})
        else:
            authorize()

    @api.errorhandler(AuthenticationError)
    def authentication_error(exc):
        return jsonify(error=str(exc)), 401

    @api.errorhandler(PermissionError)
    def permission_error(exc):
        return jsonify(error=str(exc)), 403

    @api.errorhandler(MaintenanceError)
    def maintenance_error(exc):
        return jsonify(error=str(exc)), 409

    @api.errorhandler(PackageError)
    @api.errorhandler(ValueError)
    def bad_request(exc):
        return jsonify(error=str(exc)), 400

    @api.errorhandler(FileNotFoundError)
    def not_found(exc):
        return jsonify(error=str(exc)), 404

    @api.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify(error=exc.description), exc.code

    def public_state(gate, state, owner=None):
        if state is None:
            return None
        public = dict(id=state['id'], mode=state['mode'], phase=state['phase'])
        if state['mode'] == 'import':
            outcome = gate.outcome(state['id'])
            data_phase = outcome['phase'] if outcome else None
            public.update(data_phase=data_phase, modified=data_phase in {'modifying', 'succeeded', 'restored'})
            # The gate stays in drain through backup, import and recovery.
            # Diagnose only the initial wait, or an interrupted initial wait.
            if state['phase'] == 'drain' and data_phase in {None, 'planning', 'unchanged'}:
                if owner is None:
                    try:
                        owner = gate.get_job(state['id'])
                    except FileNotFoundError:
                        owner = {}
                if not owner or owner.get('phase') in {'draining', 'interrupted'}:
                    drain = gate.drain_diagnostics(state['id'])
                    if drain is not None:
                        public['drain'] = drain
        return public

    @api.get('/status')
    def status():
        queue = jobs()
        cfg = queue.migration.cfg
        recent = queue.recent()
        active = queue.gate.status()
        return jsonify(mode='online', storage=cfg.storage_backend, export_directory=str(queue.export_directory),
                       vector='none' if getattr(cfg, 'agfs_retrieval_enabled', False) else cfg.vector_db_type,
                       maintenance=public_state(queue.gate, active), jobs=recent,
                       latest_successful_import_at=queue.gate.latest_successful_import_at())

    @api.post('/uploads')
    def upload():
        if request.mimetype != 'application/octet-stream':
            raise PackageError('请上传迁移包文件。')
        stream = get_input_stream(request.environ, max_content_length=MAX_UPLOAD_BYTES)
        return jsonify(jobs().upload(stream)), 201

    @api.post('/jobs')
    def submit():
        if not request.is_json:
            raise UnsupportedMediaType()
        raw = request.stream.read(16 * 1024 + 1)
        if len(raw) > 16 * 1024:
            raise RequestEntityTooLarge()
        try:
            body = current_app.json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise BadRequest('invalid migration control JSON') from exc
        if not isinstance(body, dict):
            raise PackageError('invalid migration request')
        kind = body.get('kind')
        if not isinstance(kind, str) or kind not in {'export', 'preflight', 'import', 'recover'}:
            raise PackageError('unknown migration operation')
        required = ['request_id']
        if kind in {'preflight', 'import'}:
            required.append('artifact_id')
        if kind == 'import':
            required.append('preflight_id')
        if kind == 'recover':
            required.append('recover_task')
        for field in required:
            if not isinstance(body.get(field), str):
                raise PackageError(f'{field} must be a UUID string')
            body[field] = str(UUID(body[field]))
        queue = jobs()
        confirmation = None
        archive_name = None
        if kind == 'preflight' and 'archive_name' in body:
            name = body['archive_name']
            if not isinstance(name, str):
                raise PackageError('迁移包文件名无效。')
            # A display label only; archive lookup always uses the server-issued UUID.
            basename = name.replace('\\', '/').rsplit('/', 1)[-1]
            archive_name = ''.join(c for c in basename if c.isprintable())[:255]
        if kind == 'import':
            if body.get('maintenance_confirmed') is not True:
                raise PackageError('请确认暂停目标业务并导入。')
            preview = queue.get(body.get('preflight_id', ''))
            if (preview['kind'] != 'preflight' or preview['status'] != 'succeeded'
                    or preview['artifact_id'] != body.get('artifact_id')):
                raise PackageError('请先对选中的迁移包完成预检。')
            archive_name = preview.get('archive_name')
            confirmation = PreflightConfirmation.from_preview(preview)
        headers = dict(request.headers)
        job = queue.submit(kind, identity=body.get('request_id', ''), artifact=body.get('artifact_id'),
                           recover_task=body.get('recover_task'), confirmation=confirmation, archive_name=archive_name,
                           authorize=lambda: authorize(headers))
        return jsonify(job_id=job['id']), 202

    @api.get('/jobs/<identity>')
    def job(identity):
        queue = jobs()
        result = queue.get_after_recovery(identity)
        task = result.get('recover_task') or result['id']
        result['maintenance'] = public_state(queue.gate, queue.gate.status(task),
                                             owner=result if result['kind'] == 'import' else None)
        return jsonify(result)

    @api.route('/jobs/<identity>/download', methods=['GET', 'POST'])
    def download(identity):
        queue = jobs()
        task = queue.get(identity)
        if task['kind'] != 'export' or task['status'] != 'succeeded':
            raise PackageError('导出任务尚未完成。')
        path = queue.gate.export_path(task['id'])
        if request.method != 'POST':
            return send_file(path, as_attachment=True, download_name='ogmemory-snapshot.tar.gz')
        # Publish only the exact bytes verified against the export receipt.
        result = task['result']
        verified = TemporaryFile(dir=path.parent)
        try:
            digest = hashlib.sha256()
            with path.open('rb') as source:
                while chunk := source.read(1024 * 1024):
                    if verified.tell() + len(chunk) > result['archive_bytes']:
                        raise PackageError('下载失败，迁移包长度与导出回执不符。')
                    digest.update(chunk)
                    verified.write(chunk)
            size = verified.tell()
            if size != result['archive_bytes'] or digest.hexdigest() != result['archive_sha256']:
                raise PackageError('下载失败，迁移包与导出回执不符。')
            verified.seek(0)
            response = send_file(verified, as_attachment=True, download_name='ogmemory-snapshot.tar.gz')
            response.content_length = size
            return response
        except BaseException:
            verified.close()
            raise

    return api
