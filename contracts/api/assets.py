"""User declarations are immutable annotations, never proof of model qualification."""

from typing import Annotated, Literal, Self

from pydantic import StringConstraints, model_validator

from contracts import Contract, Sha256, Version
from contracts.api import External

Kind = Literal["material", "weights"]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class Registration(Contract):
    kind: Kind
    external: External
    private: bool


class Annotation(Contract):
    version: Version
    label: Label
    source: Description
    family: Literal["pi05"] | None = None
    training: Description | None = None
    dependencies: tuple[Version, ...] = ()

    @model_validator(mode="after")
    def distinct(self) -> Self:
        ids = [dep.version_id for dep in self.dependencies]
        if self.version.version_id in ids or ids != sorted(set(ids)):
            raise ValueError("expected distinct ordered dependencies")
        if any("\x00" in field for field in (self.label, self.source, self.training or "")):
            raise ValueError("unexpected control character")
        return self


class Decision(Contract):
    version: Version
    action: Literal["protect", "unprotect", "hide", "release"]
    review: Sha256
