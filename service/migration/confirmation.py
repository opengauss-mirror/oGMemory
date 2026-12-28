"""The preflight result bound to a migration import and its durable receipt."""
from dataclasses import dataclass

from service.migration.package import PackageError


@dataclass(frozen=True)
class PreflightConfirmation:
    expected_sha256: str | None = None
    shared_selection: dict | None = None
    preflight_created_at: float | None = None

    @classmethod
    def resolve(cls, confirmation, legacy_fields):
        if confirmation is None:
            return cls(**legacy_fields)
        if legacy_fields:
            raise TypeError('pass either confirmation or individual preflight fields')
        return confirmation

    @classmethod
    def from_preview(cls, preview):
        result = preview.get('result') or {}
        if not result.get('archive_sha256'):
            raise PackageError('请重新预检以确认迁移包摘要。')
        return cls(result['archive_sha256'], result.get('shared_spaces'), preview['created_at'])

    @classmethod
    def from_job(cls, job):
        return cls(job.get('expected_sha256'), job.get('shared_selection'))

    def fields(self):
        fields = {'expected_sha256': self.expected_sha256}
        if self.shared_selection is not None:
            fields['shared_selection'] = self.shared_selection
        return fields

    def check_replay(self, previous):
        if self.expected_sha256 is not None and previous.expected_sha256 not in (None, self.expected_sha256):
            raise PackageError('request identity is already bound to another preflight digest')
        if previous.shared_selection != self.shared_selection:
            raise PackageError('request identity is already bound to another shared-space selection')
