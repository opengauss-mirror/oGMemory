"""Account selection for a worker deployment."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class TenantSelection:
    mode: str = "all"
    accounts: tuple[str, ...] = ()

    @classmethod
    def from_environment(cls):
        value = os.environ.get("OGMEM_TENANT_SCOPE", "all").strip()
        if value == "all":
            return cls()
        mode, separator, identifiers = value.partition(":")
        accounts = tuple(dict.fromkeys(part.strip() for part in identifiers.split(",") if part.strip()))
        if not separator or mode not in {"allow", "deny"} or not accounts:
            raise ValueError("OGMEM_TENANT_SCOPE must be all, allow:<accounts>, or deny:<accounts>")
        return cls(mode, accounts)

    def includes(self, account_id):
        return (self.mode == "all" or
                (account_id in self.accounts if self.mode == "allow" else account_id not in self.accounts))

    def predicate(self, column):
        if self.mode == "all":
            return "", ()
        operator = "= ANY" if self.mode == "allow" else "<> ALL"
        return f" AND {column} {operator}(%s)", (list(self.accounts),)
