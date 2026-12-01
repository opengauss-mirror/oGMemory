"""ROOT-only migration routes on the normal Memory Viewer server."""
from uuid import UUID

from flask import Blueprint, current_app, jsonify, request, send_file
from werkzeug.exceptions import (
    BadRequest,
    HTTPException,
    RequestEntityTooLarge,
    UnsupportedMediaType,
)

from server.auth import AuthenticationError, AuthService, matches_root_key
from service.migration.instance import InstanceMigration
from service.migration.jobs import InstanceJobs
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

    def public_state(state, outcome):
        if not state:
            return None
        outcome = outcome or {}
        return dict(id=state['id'], mode=state['mode'], phase=state['phase'],
                    data_phase=outcome.get('phase'), modified=outcome.get('phase') in {'modifying', 'succeeded', 'restored'})

    @api.get('/status')
    def status():
        queue = jobs()
        cfg = queue.migration.cfg
        recent = queue.recent()
        active = queue.gate.status()
        return jsonify(mode='online', storage=cfg.storage_backend,
                       vector='none' if getattr(cfg, 'agfs_retrieval_enabled', False) else cfg.vector_db_type,
                       maintenance=public_state(active, queue.gate.outcome(active['id']) if active else None), jobs=recent)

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
        if body.get('kind') != 'export':
            raise PackageError('当前在线接口仅支持导出。')
        identity = body.get('request_id')
        if not isinstance(identity, str):
            raise PackageError('request_id must be a UUID string')
        headers = dict(request.headers)
        job = jobs().submit('export', identity=str(UUID(identity)), authorize=lambda: authorize(headers))
        return jsonify(job_id=job['id']), 202

    @api.get('/jobs/<identity>')
    def job(identity):
        queue = jobs()
        queue.recent()
        result = queue.get(identity)
        task = result.get('recover_task') or result['id']
        active = queue.gate.status(task)
        outcome = queue.gate.outcome(task)
        result['maintenance'] = public_state(active, outcome)
        if active is None and outcome is not None:
            result['maintenance'] = dict(id=task, mode='import', phase=outcome['phase'],
                                         modified=outcome['phase'] in {'succeeded', 'restored'})
        return jsonify(result)

    @api.get('/jobs/<identity>/download')
    def download(identity):
        queue = jobs()
        task = queue.get(identity)
        if task['kind'] != 'export' or task['status'] != 'succeeded':
            raise PackageError('导出任务尚未完成。')
        path = queue.root / f'export-{UUID(identity)}.tar.gz'
        return send_file(path, as_attachment=True, download_name='ogmemory-snapshot.tar.gz')

    return api
