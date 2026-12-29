"""Project-scoped read-back evidence, independent of the selection on Inventory."""

from typing import Literal, Self

from pydantic import NonNegativeInt, model_validator

from contracts import Contract, Id, Text, Version

Scope = Literal["none", "evidence", "full"]


class BatchChoice(Contract):
    version: Version
    epoch: NonNegativeInt
    scope: Scope


class Receipt(Version):
    scope: Scope
    epoch: NonNegativeInt
    state: Literal["unprotected", "pending", "protected", "incomplete"]
    checked_at: Text | None
    reason: Text | None

    @model_validator(mode="after")
    def evidence(self) -> Self:
        if (self.scope == "none") != (self.state == "unprotected"):
            raise ValueError("selection and protection state differ")
        if self.state == "protected" and not self.checked_at:
            raise ValueError("protection requires a successful read-back")
        return self


class Protection(Contract):
    database_at: Text | None
    database_overdue: bool | None
    verified_point: Id | None
    issue: Text | None
    versions: list[Receipt]
