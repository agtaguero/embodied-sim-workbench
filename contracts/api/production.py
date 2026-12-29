"""Closed native production recipes. Only a site can bind them to images and inputs."""

from typing import Literal, Self

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from contracts import Contract, Id, Sha256


class Recipe(Contract):
    schema_version: Literal["production/1"]
    benchmark: Literal["libero", "robotwin", "robocasa"]
    task: Id
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    seed: int = Field(ge=0, le=4294967295)
    split: Literal["train"]
    limit: int = Field(ge=1, le=1200)
    recording_seconds: Literal[120] | None = None
    parent: Id | None = None
    template: Id | None = None

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.benchmark == "libero") != bool(self.recording_seconds):
            raise ValueError("only interactive sessions have a recording timeout")
        if self.benchmark == "robocasa":
            if self.seed > 42949672:
                raise ValueError("the native worker multiplies this seed by 100")
            if not self.parent or not self.template:
                raise ValueError("MimicGen requires one registered training parent and template")
        elif self.parent or self.template:
            raise ValueError("unexpected augmentation source")
        if self.benchmark == "robotwin" and self.seed != 0:
            raise ValueError("native expert seed search starts at zero")
        return self


class TrainingParent(Contract):
    trajectory_id: Id
    task: Id
    split: Literal["train"]
    sha256: Sha256


class Control(Contract):
    attempt: Id
    sequence: PositiveInt
    expires_ms: PositiveInt
    kind: Literal["start", "step", "finish"]
    action: tuple[float, ...] = ()

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.kind == "step":
            if len(self.action) != 7 or any(abs(x) > 1 for x in self.action):
                raise ValueError("expected seven normalized controls")
        elif self.action:
            raise ValueError("only steps may carry an action")
        return self


class Preview(Contract):
    attempt: Id
    sequence: NonNegativeInt
    phase: Literal["preview", "recording", "sealed"]
    steps: NonNegativeInt
    limit: int = Field(ge=1, le=1200)
    recording_seconds: Literal[120]
    jpeg: str = Field(max_length=512 * 1024, min_length=4)
