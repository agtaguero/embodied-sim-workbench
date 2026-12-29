"""Fixed-rate RGB trajectory v1. Training rows are in LeRobot, not in this record."""

from typing import Literal, Self

from pydantic import Field, NonNegativeInt, model_validator

from contracts import Contract, Id, Sha256, Text
from contracts.artifacts import Member, TrajectoryRef
from contracts.execution import Layout, Vector

SECOND = 1_000_000_000


class CameraSource(Contract):
    name: Id
    calibration: Text
    encoding: Text
    prior_loss: Text


class Feedback(Contract):
    source: Literal["controller", "policy", "simulation"]
    channel: Id
    unit: Text
    raw_ns: int
    relative_ns: NonNegativeInt
    value: Vector


class Observation(Contract):
    raw_ns: int
    relative_ns: NonNegativeInt
    state: Vector
    images: tuple[Member, ...]


class Frame(Contract):
    step: NonNegativeInt
    raw_ns: int
    captured_ns: NonNegativeInt
    available_ns: NonNegativeInt
    applied_ns: NonNegativeInt
    until_ns: NonNegativeInt
    feedback: tuple[Feedback, ...]
    feedback_missing: Text | None
    # Only when the actual post-observation differs from the next pre-observation.
    post: Observation | None = None

    @model_validator(mode="after")
    def check_times(self) -> Self:
        if not self.captured_ns <= self.available_ns <= self.applied_ns < self.until_ns:
            raise ValueError("observation unavailable at action time")
        if bool(self.feedback) == bool(self.feedback_missing):
            raise ValueError("supply feedback or a missing reason")
        last = self.applied_ns
        for sample in self.feedback:
            if not last <= sample.relative_ns < self.until_ns:
                raise ValueError("feedback outside execution interval or out of order")
            last = sample.relative_ns
        return self


class Sidecar(Contract):
    schema_version: Literal["trajectory/1"]
    trajectory_id: Id
    episode_index: NonNegativeInt
    config_sha256: Sha256
    parent_id: Id | None
    processing_version: Id
    split: Id
    cameras: tuple[CameraSource, ...]
    clock: Text
    origin_ns: int
    alignment: Literal["native-fixed-rate"]
    frames: tuple[Frame, ...] = Field(min_length=1)
    terminal: Observation | None
    terminal_missing: Text | None

    @model_validator(mode="after")
    def check_clock(self) -> Self:
        if bool(self.terminal) == bool(self.terminal_missing):
            raise ValueError("supply terminal observation or a missing reason")
        for index, frame in enumerate(self.frames):
            if frame.step != index or frame.raw_ns != self.origin_ns + frame.captured_ns:
                raise ValueError("misaligned frame or raw timestamp")
            if index:
                previous = self.frames[index - 1]
                if frame.applied_ns != previous.until_ns:
                    raise ValueError("discontinuous action intervals")
                if previous.post is None and frame.captured_ns < previous.until_ns:
                    raise ValueError("implicit post-observation predates action end")
            if any(s.raw_ns != self.origin_ns + s.relative_ns for s in frame.feedback):
                raise ValueError("misaligned feedback timestamp")
            if frame.post:
                self._check_post(frame.post, frame.until_ns)
        if self.frames[-1].post:
            raise ValueError("record the last observation as terminal")
        if self.terminal:
            self._check_post(self.terminal, self.frames[-1].until_ns)
        return self

    def _check_post(self, observation: Observation, end: int) -> None:
        if (
            observation.relative_ns < end
            or observation.raw_ns != self.origin_ns + observation.relative_ns
        ):
            raise ValueError("invalid post-observation timestamp")

    def evaluation_index(self, benchmark: str) -> Literal["eval", "train"]:
        """The original conversion left LeRobot's default index on evaluation samples."""
        if self.parent_id or not self.terminal or self.split != "eval":
            raise ValueError("invalid evaluation trajectory lineage")
        if self.processing_version == benchmark + "-eval-v1":
            return "train"
        if self.processing_version == benchmark + "-eval-v2":
            return "eval"
        raise ValueError("wrong evaluation conversion")

    def check_binding(
        self, ref: TrajectoryRef, config_sha256: str, layout: Layout, steps: int
    ) -> None:
        if (self.trajectory_id, self.episode_index, self.config_sha256, len(self.frames)) != (
            ref.trajectory_id,
            ref.episode_index,
            config_sha256,
            steps,
        ):
            raise ValueError("trajectory binding mismatch")
        if [c.name for c in self.cameras] != [c.name for c in layout.cameras]:
            raise ValueError("camera order mismatch")
        first = self.frames[0]
        for i, frame in enumerate(self.frames):
            # Compare against the origin, allowing at most 1 ns of rounding, not cumulative drift.
            capture = frame.captured_ns - first.captured_ns
            end = frame.until_ns - first.applied_ns
            if (
                abs(capture * layout.fps - i * SECOND) > layout.fps
                or abs(end * layout.fps - (i + 1) * SECOND) > layout.fps
            ):
                raise ValueError("capture or action cadence differs from the declared fps")
