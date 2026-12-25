"""Internal, site-bound inputs for the single-Job development trial."""

from pathlib import PurePosixPath
from typing import Annotated, Self

from pydantic import Field, StringConstraints, model_validator

from contracts import Contract, Id, Sha256, Version
from contracts.api import CreateRun, Manifest

DigestImage = Annotated[str, StringConstraints(pattern=r"^[^@\s]+@sha256:[0-9a-f]{64}$")]


class Inputs(Contract):
    project: Id
    node: Id
    namespace: Id
    account: Id
    code: Sha256
    images: dict[str, DigestImage]
    files: Manifest

    @model_validator(mode="after")
    def pinned(self) -> Self:
        if set(self.images) != {"benchmark", "policy", "data"} or not self.files.members:
            raise ValueError("incomplete input bundle")
        return self


class Trial(Contract):
    inputs: Inputs
    # Conservative floor derived from the isolated, fixed 4090 experiment only.
    minimum_mib: int = Field(ge=13660)
    control_url: str = Field(pattern=r"^https://[^/\s@?#]+$")
    root: str
    default: CreateRun
    selected: CreateRun
    recipe: Version | None = None
    packaged: bool = False

    @model_validator(mode="after")
    def coherent(self) -> Self:
        root = PurePosixPath(self.root)
        if (
            not root.is_absolute()
            or len(root.parts) < 2
            or ".." in root.parts
            or str(root) != self.root
        ):
            raise ValueError("expected a dedicated absolute trial directory")
        config = self.default.config
        other = self.selected.config
        if (
            config.protocol == other.protocol
            or self.default.model_copy(
                update={"config": config.model_copy(update={"protocol": other.protocol})}
            )
            != self.selected
        ):
            raise ValueError("only the retention protocol may differ")
        if {p.role: p.image_sha256 for p in config.participants} != {
            role: self.inputs.images[role].split("@sha256:")[1] for role in ("benchmark", "policy")
        }:
            raise ValueError("role images differ from run binding")
        return self

    def retained(self, request: CreateRun):
        if request == self.default:
            return ()
        if request == self.selected:
            return (request.config.work[0].work_id,)
        raise ValueError("outside the fixed trial")
