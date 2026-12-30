"""Selections reference an installed protocol and model. No client-provided launch fields."""

from typing import Literal, Self

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from contracts import Contract, Id, Sha256
from contracts.execution import Scenario

Provider = Literal["libero", "robotwin", "robocasa", "robodojo"]

# Part of Policy.memory and therefore of each immutable run configuration.
DEFAULT_MEMORY = "JAX 0.5.3 BFC 40%"
ROBODOJO_MEMORY = "JAX 0.5.3 BFC 36%"


class Program(Contract):
    benchmark: Provider
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    adapter: Id
    reference_weights: Sha256
    scenarios: tuple[Scenario, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def schedule(self) -> Self:
        if len({(s.group, s.task, s.seed) for s in self.scenarios}) != len(self.scenarios):
            raise ValueError("duplicate evaluation scenario")
        return self


class Choice(Contract):
    group: Id
    task: Id
    seed: NonNegativeInt
    count: PositiveInt = Field(le=100)
    retain: NonNegativeInt | None = None

    @model_validator(mode="after")
    def within_run(self) -> Self:
        if self.retain is not None and self.retain >= self.count:
            raise ValueError("retained episode must be in the selected prefix")
        return self

    def accepts(self, case):
        return (self.group, self.task, self.seed) == (
            case.group,
            case.task,
            case.seed,
        ) and self.count <= case.repetitions


class Selection(Contract):
    benchmark: Provider
    binding: Sha256
    profiles: tuple[Sha256, ...] = Field(min_length=1, max_length=3)
    cases: tuple[Choice, ...] = Field(min_length=1, max_length=252)
    interactive: bool = False

    @model_validator(mode="after")
    def unique_cases(self) -> Self:
        if len(set(self.profiles)) != len(self.profiles) or len(
            {(c.group, c.task, c.seed) for c in self.cases}
        ) != len(self.cases):
            raise ValueError("duplicate weight or task")
        if self.interactive and (
            len(self.profiles) != 1 or len(self.cases) != 1 or self.cases[0].count != 1
        ):
            raise ValueError("interactive priority is only for a single episode")
        return self
