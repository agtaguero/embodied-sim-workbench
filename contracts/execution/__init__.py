"""Execution v1. The binding identifies an instance, not an authorization token."""

from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    NonNegativeInt,
    PositiveInt,
    model_serializer,
    model_validator,
)

from contracts import Contract, Id, Sha256, Text, Version

Role = Literal["benchmark", "policy", "data"]
Vector = Annotated[tuple[float, ...], Field(min_length=1)]


class Channel(Contract):
    """One scalar, in wire order. Name includes the arm and component."""

    name: Id
    unit: Text
    frame: Text
    mode: Literal["absolute", "delta", "velocity", "command"]
    meaning: Text


class Camera(Contract):
    name: Id
    height: PositiveInt
    width: PositiveInt


class Layout(Contract):
    robot: Id
    fps: PositiveInt
    cameras: tuple[Camera, ...]
    state: tuple[Channel, ...] = Field(min_length=1)
    actions: tuple[Channel, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        for group in (self.cameras, self.state, self.actions):
            if len({item.name for item in group}) != len(group):
                raise ValueError("duplicate feature name")
        return self


class Policy(Contract):
    weights: Version
    normalization: Version
    entry: Id
    precision: Text
    memory: Text
    compilation: Text
    preprocessing: Text
    sampling: Text
    action_mapping: Text
    horizon: PositiveInt


class WorkItem(Contract):
    work_id: Id
    seed: NonNegativeInt
    instruction: Text
    initial_condition: Version


class Participant(Contract):
    role: Role
    image_sha256: Sha256
    launch_spec: Version


class Scenario(Contract):
    group: Id
    task: Id
    seed: NonNegativeInt
    repetitions: PositiveInt = Field(le=100)
    max_steps: PositiveInt


class Evaluation(Contract):
    benchmark: Literal["libero", "robotwin", "robocasa", "robodojo"]
    scenario: Scenario
    vectorized: bool = False
    # A retained native trajectory can have a variable physical clock.
    retain: NonNegativeInt | None


class RunConfig(Contract):
    schema_version: Literal["execution/1"]
    task: Version
    environment: Version
    protocol: Version
    participants: tuple[Participant, ...] = Field(min_length=1)
    layout: Layout
    action_source: Literal["policy", "operator", "script", "recording"]
    policy: Policy | None
    work: tuple[WorkItem, ...] = Field(min_length=1)
    evaluation: Evaluation | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        values = handler(self)
        if self.evaluation is None:
            values.pop("evaluation", None)
        return values

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if self.evaluation:
            plan = self.evaluation
            if (
                self.action_source != "policy"
                or plan.vectorized != (plan.benchmark == "libero" and len(self.work) == 20)
                or len(self.work) > plan.scenario.repetitions
                or plan.retain is not None
                and plan.retain >= len(self.work)
                or any(
                    w.seed != plan.scenario.seed or w.work_id != f"episode-{i}"
                    for i, w in enumerate(self.work)
                )
            ):
                raise ValueError("invalid evaluation sequence")
        if (self.action_source == "policy") != (self.policy is not None):
            raise ValueError("policy binding must match the action source")
        roles = {p.role for p in self.participants}
        if len(roles) != len(self.participants) or ("policy" in roles) != bool(self.policy):
            raise ValueError("inconsistent execution roles")
        if len({item.work_id for item in self.work}) != len(self.work):
            raise ValueError("duplicate work item")
        return self


class Binding(Contract):
    project_id: Id
    run_id: Id
    attempt_id: Id
    pod_uid: Id
    config_sha256: Sha256


class Message(Contract):
    schema_version: Literal["execution/1"]
    binding: Binding


class Assignment(Message):
    kind: Literal["task"]
    config: RunConfig

    @model_validator(mode="after")
    def check_config(self) -> Self:
        if self.config.digest() != self.binding.config_sha256:
            raise ValueError("run configuration digest mismatch")
        return self


class Progress(Message):
    kind: Literal["progress"]
    role: Role
    sequence: NonNegativeInt
    phase: Literal["starting", "ready", "running", "uploading", "stopped", "failed"]
    completed: NonNegativeInt


class Cancel(Message):
    kind: Literal["cancel"]
    reason: Text


class Step(Contract):
    work_id: Id
    reset_id: Id
    step: NonNegativeInt


class Observation(Message):
    """Envelope for a native observation payload transported within a Pod."""

    kind: Literal["observation"]
    cursor: Step
    payload_sha256: Sha256


class ActionChunk(Message):
    kind: Literal["actions"]
    cursor: Step
    observation_sha256: Sha256
    actions: tuple[Vector, ...] = Field(min_length=1)

    def check_response(self, task: Assignment, request: Observation) -> None:
        if self.binding != task.binding or request.binding != task.binding:
            raise ValueError("inactive instance or configuration")
        if self.cursor != request.cursor or self.observation_sha256 != request.payload_sha256:
            raise ValueError("stale observation or step")
        if not any(item.work_id == self.cursor.work_id for item in task.config.work):
            raise ValueError("unknown work item")
        policy = task.config.policy
        if policy is None or len(self.actions) != policy.horizon:
            raise ValueError("unexpected action source or horizon")
        if any(len(row) != len(task.config.layout.actions) for row in self.actions):
            raise ValueError("action dimension mismatch")


ExecutionMessage = Annotated[
    Assignment | Progress | Cancel | Observation | ActionChunk, Field(discriminator="kind")
]
