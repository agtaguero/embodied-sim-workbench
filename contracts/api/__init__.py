"""API v1. JSON wire types for project members and execution instances."""

from typing import Literal, Self

from pydantic import NonNegativeInt, PositiveInt, model_validator

from contracts import Contract, Id, Sha256, Version
from contracts.artifacts import Batch, Member
from contracts.execution import RunConfig

InputKind = Literal["material", "weights"]


class Manifest(Contract):
    members: tuple[Member, ...]

    @model_validator(mode="after")
    def unique(self) -> Self:
        paths = [m.path for m in self.members]
        if paths != sorted(set(paths)):
            raise ValueError("expected unique member paths in sorted order")
        return self

    @classmethod
    def from_batch(cls, batch: Batch) -> Self:
        files = [*batch.metadata, *batch.attachments]
        for result in batch.results:
            if ref := result.trajectory:
                files.extend((ref.data, ref.sidecar))
        return cls(members=tuple(sorted(files, key=lambda m: m.path)))

    def version(self, version_id: str) -> Version:
        checksum = self.members[0].sha256 if len(self.members) == 1 else self.digest()
        return Version(version_id=version_id, sha256=checksum)


class External(Contract):
    library: Id
    entry: Id
    sha256: Sha256


class Upload(Contract):
    kind: InputKind
    manifest: Manifest

    @model_validator(mode="after")
    def nonempty(self) -> Self:
        if not self.manifest.members:
            raise ValueError("empty input")
        return self


class Grant(Contract):
    url: str
    size: NonNegativeInt
    expires_in: PositiveInt


class Inventory(Contract):
    version: Version
    kind: Literal["material", "weights", "result"]
    manifest: Manifest
    external: External | None
    state: Literal["ready", "hidden", "deleting", "released"]
    available: bool
    protected: bool
    referenced_by: tuple[Id, ...]
    produced_by: Id | None


class Requirements(Contract):
    cpu_millis: PositiveInt
    memory_bytes: PositiveInt
    gpus: NonNegativeInt


class CreateRun(Contract):
    config: RunConfig
    requirements: Requirements
    sources: tuple[Version, ...] = ()


class Submission(Contract):
    version: Version
    batch: Batch
    sha256: Sha256
    attachment_state: Literal["ready", "hidden", "deleting", "released"]


class Run(Contract):
    run_id: Id
    request: CreateRun
    config_sha256: Sha256
    state: Literal["preparing", "running", "cancelling", "cancelled", "completed"]
    next_work_id: Id | None
    results: tuple[Submission, ...]
