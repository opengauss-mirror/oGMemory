"""Restartable shared-file cleanup within the tenant purge external stage."""

from memorybot.files import AGFSFileStore


def purge_account_files(account_id, *, config):
    files = AGFSFileStore(config.files_base_url, config.files_mount_prefix,
                          timeout=config.http_timeout_seconds)
    return files.delete_account_objects(account_id)
