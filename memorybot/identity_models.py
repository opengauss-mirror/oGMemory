"""Dedicated memoryBot identity request contracts."""

from typing import Literal

from pydantic import Field, field_validator

from memorybot.models import Contract, Scope


class IdentityCreate(Contract):
    mode: Literal["default", "isolated"] = "default"
    display_name: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=240)

    @field_validator("display_name", "description")
    @classmethod
    def trim_text(cls, value):
        return value.strip()


class IdentityUpdate(Contract):
    expected_revision: int = Field(ge=1)
    default_scope: Scope

    @field_validator("default_scope")
    @classmethod
    def explicit_sources(cls, value):
        if value.memory_owners is None:
            raise ValueError("请选择明确的记忆来源")
        return value
