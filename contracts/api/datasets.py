"""Dataset jobs consume committed episodes. The server resolves all storage paths."""

from typing import Annotated, Literal, Self

from pydantic import Field, NonNegativeInt, PositiveFloat, model_validator

from contracts import Contract, Id, Sha256, Text, Version
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from contracts.execution import Layout

Index = Annotated[int, Field(ge=0, lt=64)]


class Pick(Contract):
    version: Version
    work_id: Id


class Inspect(Contract):
    items: tuple[Pick, ...] = Field(min_length=1, max_length=64)
    action_limit: PositiveFloat | None = None


class Export(Contract):
    review: Version
    indices: tuple[Index, ...] = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")


class Episode(Contract):
    version: Version
    run_id: Id
    config_sha256: Sha256
    task: Version
    environment: Version
    protocol: Version
    initial: Version
    layout: Layout
    instruction: Text
    result: Result
    offset: NonNegativeInt
    task_index: NonNegativeInt
    images: tuple[Member, ...]

    def files(self):
        ref = self.result.trajectory
        return (ref.data, ref.sidecar, *self.images)


Issue = Literal["alignment", "invalid_data", "action_limit", "split_conflict"]


class Check(Contract):
    split: Id | None
    parent_id: Id | None
    fingerprint: Sha256 | None
    peak: Annotated[float, Field(ge=0)] | None
    issues: tuple[Issue, ...]
    duplicate_of: Index | None = None


class Plan(Contract):
    schema_version: Literal["dataset/1"] = "dataset/1"
    episodes: tuple[Episode, ...] = Field(min_length=1, max_length=64)
    action_limit: PositiveFloat | None
    export: Export | None = None
    expected: tuple[Check, ...] = ()

    @property
    def operation(self):
        return "export" if self.export else "quality"

    def sources(self):
        refs = [e.version for e in self.episodes]
        if self.export:
            refs.append(self.export.review)
        return tuple(dict.fromkeys(refs))

    def workspace_bytes(self):
        # Downloads coexist with the reconstructed dataset, PNG scratch and uncompressed ZIP.
        inputs = sum(m.size for e in self.episodes for m in e.files())
        if not self.export:
            return inputs
        decoded = sum(
            e.result.steps
            * (
                sum(3 * c.width * c.height for c in e.layout.cameras)
                + 4 * (len(e.layout.state) + len(e.layout.actions))
                + 4096
            )
            for e in self.episodes
        )
        return inputs + 4 * (inputs + decoded + len(self.canonical_bytes()))

    def batch(self, binding, attachments):
        first = self.episodes[0]
        result = Result(
            work_id=self.operation,
            steps=len(self.episodes),
            termination="terminated",
            native_result="exported" if self.export else "inspected",
            source=Source(
                version=first.version,
                member=first.result.trajectory.data,
                episode=first.result.trajectory.episode_index,
                first_step=0,
                stop_step=first.result.steps,
            ),
            trajectory=None,
        )
        return Batch(
            schema_version="artifacts/1",
            binding=binding,
            batch_index=0,
            results=(result,),
            attachments=attachments,
            next_work_id=None,
            metadata=(),
            checkpoints=(
                Checkpoint(role="data", work_id=result.work_id, steps=len(self.episodes)),
            ),
        )

    @model_validator(mode="after")
    def coherent(self) -> Self:
        rows = self.episodes
        if any(not e.result.trajectory for e in rows) or len(
            {(e.version, e.result.work_id) for e in rows}
        ) != len(rows):
            raise ValueError("expected distinct recorded episodes")
        if self.export:
            if (
                len(self.expected) != len(rows)
                or len(set(self.export.indices)) != len(rows)
                or len(self.export.indices) != len(rows)
                or any(e.layout != rows[0].layout for e in rows)
                or len({e.result.trajectory.trajectory_id for e in rows}) != len(rows)
                or any(
                    c.issues
                    or c.duplicate_of is not None
                    or c.fingerprint is None
                    or c.peak is None
                    for c in self.expected
                )
                or len({c.fingerprint for c in self.expected}) != len(rows)
                or len({c.split for c in self.expected}) != 1
                or self.expected[0].split not in ("train", "eval")
            ):
                raise ValueError("unsafe selection or incompatible episodes")
        elif self.expected:
            raise ValueError("checks require a review")
        return self


class Report(Contract):
    schema_version: Literal["quality/1"] = "quality/1"
    plan_sha256: Sha256
    checks: tuple[Check, ...] = Field(min_length=1, max_length=64)
    archive: Member | None = None

    def verify(self, plan, archive):
        if (
            self.plan_sha256 != plan.digest()
            or len(self.checks) != len(plan.episodes)
            or self.archive != archive
            or bool(plan.export) != bool(archive)
            or (plan.export and self.checks != plan.expected)
        ):
            raise ValueError("dataset report does not match job")
        for i, check in enumerate(self.checks):
            if not check.issues and (
                check.fingerprint is None
                or check.peak is None
                or not check.split
                or (plan.action_limit is not None and check.peak > plan.action_limit)
            ):
                raise ValueError("incomplete check")
            k = check.duplicate_of
            if k is not None and (k >= i or self.checks[k].fingerprint != check.fingerprint):
                raise ValueError("invalid duplicate reference")
