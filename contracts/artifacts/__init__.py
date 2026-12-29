"""Artifact and batch manifests. Paths name members of an isolated snapshot."""

from hashlib import file_digest
from pathlib import Path, PurePosixPath
from typing import Literal, Self

from pydantic import (
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_serializer,
    model_validator,
)

from contracts import Contract, Id, Sha256, Text, Version
from contracts.execution import Binding, Role


class Member(Contract):
    path: str
    size: NonNegativeInt
    sha256: Sha256

    @field_validator("path")
    @classmethod
    def relative_name(cls, name: str) -> str:
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or str(path) != name
            or any(c in name for c in ("\\", ":", "\x00"))
        ):
            raise ValueError("expected a normalized relative member path")
        return name

    @classmethod
    def measure(cls, root: Path, path: str) -> Self:
        current = root
        for part in PurePosixPath(cls.relative_name(path)).parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f"symlink in member path: {path}")
        if not current.is_file():
            raise ValueError(f"missing file: {path}")
        with current.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        return cls(path=path, size=current.stat().st_size, sha256=digest)

    def verify(self, root: Path) -> Path:
        if self != self.measure(root, self.path):
            raise ValueError(f"artifact content mismatch: {self.path}")
        return root / self.path


class Source(Contract):
    version: Version
    member: Member
    episode: NonNegativeInt
    first_step: NonNegativeInt
    stop_step: PositiveInt

    @model_validator(mode="after")
    def nonempty(self) -> Self:
        if self.stop_step <= self.first_step:
            raise ValueError("empty native interval")
        return self


class TrajectoryRef(Contract):
    schema_version: Literal["trajectory/1"]
    trajectory_id: Id
    episode_index: NonNegativeInt
    data: Member
    sidecar: Member


class Measurement(Contract):
    """Native outcome of a completed evaluation episode, including normal failures."""

    success: bool
    score: float = Field(ge=0, le=1)
    instruction: Text
    frame_count: PositiveInt
    observation_count: PositiveInt
    requests: PositiveInt
    seconds: float = Field(gt=0)
    native_seed: NonNegativeInt | None = None
    next_seed: NonNegativeInt | None = None
    screened: NonNegativeInt | None = None
    scene_sha256: Sha256 | None = None
    initial_state_sha256: Sha256 | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # Preserve the canonical bytes of published batches without a scene fingerprint.
        values = handler(self)
        for name in ("scene_sha256", "initial_state_sha256"):
            if values.get(name) is None:
                values.pop(name, None)
        return values


class Result(Contract):
    work_id: Id
    steps: PositiveInt
    termination: Literal["terminated", "truncated"]
    native_result: Text
    source: Source
    trajectory: TrajectoryRef | None
    measurement: Measurement | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        values = handler(self)
        if self.measurement is None:
            values.pop("measurement", None)
        return values


class Checkpoint(Contract):
    role: Role
    work_id: Id
    steps: PositiveInt


class Batch(Contract):
    schema_version: Literal["artifacts/1"]
    binding: Binding
    batch_index: NonNegativeInt
    results: tuple[Result, ...] = Field(min_length=1)
    # Unchanged episodes are inherited. The metadata snapshot always covers the whole prefix.
    metadata: tuple[Member, ...]
    attachments: tuple[Member, ...]
    checkpoints: tuple[Checkpoint, ...] = Field(min_length=1)
    next_work_id: Id | None

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        refs = [item.trajectory for item in self.results if item.trajectory]
        if bool(refs) != bool(self.metadata):
            raise ValueError("trajectory data and metadata must be published together")
        files = [*self.metadata, *self.attachments]
        for ref in refs:
            files.extend((ref.data, ref.sidecar))
        if len({f.path for f in files}) != len(files):
            raise ValueError("duplicate artifact path")
        last = self.results[-1]
        if len({cp.role for cp in self.checkpoints}) != len(self.checkpoints) or any(
            (cp.work_id, cp.steps) != (last.work_id, last.steps) for cp in self.checkpoints
        ):
            raise ValueError("roles disagree on the batch boundary")
        return self
