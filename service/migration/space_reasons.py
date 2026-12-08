"""Stable shared-space skip codes and their operator-facing descriptions."""
from enum import Enum


class SpaceSkipReason(str, Enum):
    def __new__(cls, code, zh, en):
        member = str.__new__(cls, code)
        member._value_ = code
        member.labels = {'zh': zh, 'en': en}
        return member

    DISABLED = ('target_shared_spaces_disabled', '目标未启用共享空间',
                'shared spaces are disabled on the target')
    CONTENT_BACKEND = ('content_backend_differs', '源端和目标的内容存储后端不同',
                       'source and target content backends differ')
    DATABASE = ('database_type_differs', '源端和目标的数据库类型不同',
                'source and target database types differ')
    SCHEMA = ('shared_schema_differs', '共享空间目录结构不兼容',
              'shared-space schemas are incompatible')
    NOT_EMPTY = ('target_business_not_empty', '目标已有业务数据',
                 'the target already contains business data')
    IDENTITY = ('target_identity_missing', '目标缺少有效的成员或授权主体',
                'the target lacks an active member or authorization principal')
    AUTHORITY = ('target_source_authority_changed', '目标授权主体权限已变化',
                 'authorization on the target has changed')

    @classmethod
    def describe(cls, code):
        try:
            return cls(code).labels
        except ValueError:
            return None
