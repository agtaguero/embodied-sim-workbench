"""List the required protocols and optionally estimate a serial timing scenario."""

import argparse
import json
import math
from pathlib import Path
from statistics import fmean
from typing import Literal, Self

from pydantic import NonNegativeFloat, PositiveFloat, PositiveInt, model_validator

from contracts import Contract, Sha256
from workbench.benchmarks.libero_tasks import LIBERO_TASKS, OPENPI_LIMITS
from workbench.benchmarks.protocols import LIBERO_WEIGHTS, example, required_protocols


class Episode(Contract):
    suite: str
    task: str
    steps: PositiveInt
    success: bool
    engine_done: bool
    calls: tuple[PositiveFloat, ...]
    seconds: PositiveFloat
    wall: PositiveFloat
    reset: NonNegativeFloat
    recording: NonNegativeFloat
    score_bytes: PositiveInt
    video_bytes: PositiveInt

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.task not in LIBERO_TASKS.get(self.suite, ()):
            raise ValueError("task outside this suite")
        limit = OPENPI_LIMITS[self.suite]
        if self.steps > limit or (self.steps < limit and not (self.success or self.engine_done)):
            raise ValueError("unexpected episode boundary")
        if len(self.calls) != math.ceil(self.steps / 5):
            raise ValueError("incomplete inference trace")
        if self.reset + self.recording + sum(self.calls) > self.seconds or self.seconds > self.wall:
            raise ValueError("inconsistent episode clocks")
        return self


class Profile(Contract):
    schema_version: Literal["libero-profile/1"]
    manifest: Sha256
    evidence: Sha256
    weights: Literal[LIBERO_WEIGHTS]
    concurrency: Literal[1]
    cold: PositiveFloat
    samples: tuple[Episode, ...]

    @model_validator(mode="after")
    def complete(self) -> Self:
        actual = [(s.suite, s.task) for s in self.samples]
        expected = [(k, task) for k, names in LIBERO_TASKS.items() for task in names]
        if actual != expected:
            raise ValueError("expected one sample per task in pinned suite order")
        return self


class Budget(Contract):
    hours_per_day: PositiveFloat
    preparation_seconds: NonNegativeFloat
    handoff_seconds: NonNegativeFloat

    @model_validator(mode="after")
    def valid_day(self) -> Self:
        if self.hours_per_day > 24:
            raise ValueError("more than 24 hours per day")
        return self


def summarize(samples):
    """Nearest-rank P95. All native outcomes, including unsuccessful episodes, count."""
    durations = sorted(s.seconds for s in samples)
    return dict(
        tasks=len(samples),
        successes=sum(s.success for s in samples),
        steps=sum(s.steps for s in samples),
        forwards=sum(len(s.calls) for s in samples),
        forward_seconds=sum(sum(s.calls) for s in samples),
        reset_seconds=sum(s.reset for s in samples),
        recording_seconds=sum(s.recording for s in samples),
        mean_episode_seconds=fmean(durations),
        p95_episode_seconds=durations[math.ceil(len(samples) * 0.95) - 1],
        max_episode_seconds=durations[-1],
        wall_seconds=sum(s.wall for s in samples),
        score_bytes=sum(s.score_bytes for s in samples),
        video_bytes=sum(s.video_bytes for s in samples),
    )


def scenario(profile: Profile, budget: Budget, episodes: int):
    """Repeat the measured 40-task mix including one process start per pass.

    The estimate applies only to the serial platform workload.
    The first inference includes compilation and is already in the measured wall time.
    """
    summary = summarize(profile.samples)
    passes, remainder = divmod(episodes, len(profile.samples))
    if remainder or passes <= 0:
        raise ValueError("a scenario must contain complete passes")
    wall = profile.cold + summary["wall_seconds"]
    pass_seconds = wall + budget.handoff_seconds + budget.preparation_seconds
    seconds = passes * pass_seconds
    output = summary["score_bytes"] + summary["video_bytes"]
    return dict(
        profile_sha256=profile.digest(),
        manifest_sha256=profile.manifest,
        evidence_sha256=profile.evidence,
        assumptions=budget.model_dump(),
        concurrency=profile.concurrency,
        cold_seconds=profile.cold,
        first_call_seconds=profile.samples[0].calls[0],
        observed=summary,
        suites={
            suite: summarize([s for s in profile.samples if s.suite == suite])
            for suite in LIBERO_TASKS
        },
        measured_episodes_per_hour=len(profile.samples) * 3600 / wall,
        seconds_per_pass=pass_seconds,
        serial_passes=passes,
        serial_hours=seconds / 3600,
        working_days=math.ceil(seconds / (3600 * budget.hours_per_day)),
        retained_bytes=passes * output,
        score_copy_bytes=passes * summary["score_bytes"],
        staging_bytes_per_pass=output,
    )


def schedule(profile=None, budget=None):
    targets = required_protocols()
    result = dict(
        schema_version="evaluation-plan/1",
        required=targets,
        required_episodes=sum(v["episodes"] for v in targets.values()),
        official_hours={k: None for k in targets},
        openpi_example=example(),
        serial_libero=None,
    )
    if (profile is None) != (budget is None):
        raise ValueError("provide both measurements and operating assumptions")
    if profile is not None:
        result["serial_libero"] = scenario(profile, budget, targets["LIBERO"]["episodes"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--hours-per-day", type=float)
    parser.add_argument("--preparation-seconds", type=float)
    parser.add_argument("--handoff-seconds", type=float)
    args = vars(parser.parse_args())
    path = args.pop("profile")
    if not path and any(v is not None for v in args.values()):
        parser.error("estimates require --profile")
    if path and any(v is None for v in args.values()):
        parser.error("specify daily hours, preparation and handoff per pass")
    try:
        if path:
            result = schedule(Profile.model_validate_json(path.read_bytes()), Budget(**args))
        else:
            result = schedule()
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
