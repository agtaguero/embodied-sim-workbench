"""Internal, site-bound inputs for the single-Job development trial."""

from pathlib import Path, PurePosixPath
from typing import Annotated, Self

from pydantic import Field, StringConstraints, model_serializer, model_validator

from contracts import Contract, Id, Sha256, Version
from contracts.api import CreateRun, Manifest, Requirements
from contracts.api.evaluation import DEFAULT_MEMORY, ROBODOJO_MEMORY, Choice, Program
from contracts.api.production import Recipe, TrainingParent
from contracts.artifacts import Member
from contracts.execution import (
    Evaluation,
    Layout,
    Participant,
    Policy,
    RunConfig,
    WorkItem,
)

DigestImage = Annotated[str, StringConstraints(pattern=r"^[^@\s]+@sha256:[0-9a-f]{64}$")]


class Inventory(Contract):
    """A CPU-verified environment manifest, separate from the small dispatch record."""

    index: Member
    size: int = Field(gt=0)

    def expand(self, root: Path):
        import hashlib

        path = self.index.verify(root)
        content = path.read_bytes()
        files = Manifest.model_validate_json(content)
        if (
            hashlib.sha256(content).hexdigest() != self.index.sha256
            or files.canonical_bytes() != content
            or sum(m.size for m in files.members) != self.size
        ):
            raise ValueError("invalid environment inventory")
        folder = self.index.path.split("/")[0]
        return tuple(m.model_copy(update={"path": folder + "/" + m.path}) for m in files.members)


class Inputs(Contract):
    project: Id
    node: Id
    namespace: Id
    account: Id
    code: Sha256
    images: dict[str, DigestImage]
    files: Manifest
    inventory: Inventory | None = None
    directory: Id | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        values = handler(self)
        for field in ("inventory", "directory"):
            if getattr(self, field) is None:
                values.pop(field, None)
        return values

    def origin(self, root: Path):
        path = root / self.directory if self.directory else root
        if path.resolve() != path:
            raise ValueError("indirect input directory")
        return path

    def members(self, root: Path):
        if not self.inventory:
            return self.files.members
        other = self.inventory.expand(root)
        return Manifest(
            members=tuple(sorted((*self.files.members, *other), key=lambda f: f.path))
        ).members

    def required_bytes(self):
        return sum(f.size for f in self.files.members) + (
            self.inventory.size if self.inventory else 0
        )

    @model_validator(mode="after")
    def pinned(self) -> Self:
        if (
            set(self.images) not in ({"benchmark", "policy", "data"}, {"benchmark", "data"})
            or self.inventory
            and (
                self.inventory.index not in self.files.members
                or self.inventory.index.path
                not in {
                    f"{b}/wb-inventory.json" for b in ("libero", "robotwin", "robocasa", "robodojo")
                }
            )
            or not self.files.members
        ):
            raise ValueError("incomplete input bundle")
        return self


class Production(Contract):
    recipe: Recipe
    inputs: Inputs
    request: CreateRun

    @model_validator(mode="after")
    def coherent(self) -> Self:
        r = self.recipe
        c = self.request.config
        prefix = r.benchmark + "/"
        if (
            set(self.inputs.images) != {"benchmark", "data"}
            or {p.role: p.image_sha256 for p in c.participants}
            != {role: image.split("@sha256:")[1] for role, image in self.inputs.images.items()}
            or c.action_source != ("operator" if r.benchmark == "libero" else "script")
            or c.protocol.sha256 != r.digest()
            or (
                self.inputs.inventory
                and (
                    r.benchmark == "libero"
                    or self.inputs.inventory.index.sha256 != c.environment.sha256
                )
            )
            or self.request.requirements.gpus != 1
            or self.request.sources
            or len(c.work) != 1
            or c.work[0].seed != r.seed
            or c.work[0].work_id != "demo-0"
            or any(not m.path.startswith(prefix) for m in self.inputs.files.members)
        ):
            raise ValueError("inconsistent production binding")
        if r.benchmark == "robocasa":
            parent = next(
                (m for m in self.inputs.files.members if m.path == prefix + "source.hdf5"), None
            )
            if not parent or parent.sha256 != c.work[0].initial_condition.sha256:
                raise ValueError("unbound parent demonstration")
            record = TrainingParent(
                trajectory_id=r.parent, task=r.task, split=r.split, sha256=parent.sha256
            )
            if not any(
                m.path == prefix + "parent.json" and m.sha256 == record.digest()
                for m in self.inputs.files.members
            ):
                raise ValueError("missing registered training provenance")
        return self


class Profile(Contract):
    program: Program
    inputs: Inputs
    protocol: Version
    environment: Version
    policy: Policy
    layout: Layout
    launches: dict[str, Version]
    minimum_mib: int = Field(ge=13660)

    @model_validator(mode="after")
    def pins(self) -> Self:
        if (
            set(self.launches) != {"policy", "benchmark"}
            or "policy" not in self.inputs.images
            or self.program.digest() != self.protocol.sha256
            or self.inputs.inventory
            and self.inputs.inventory.index.sha256 != self.environment.sha256
        ):
            raise ValueError("missing evaluation protocol or role")
        return self

    def memory_fraction(self):
        if self.program.benchmark == "robodojo" and self.policy.memory == ROBODOJO_MEMORY:
            return "0.36"
        if self.policy.memory == DEFAULT_MEMORY:
            return "0.4"
        raise ValueError("unsupported evaluation memory allocation")

    def required_mib(self, vectorized=False):
        # Workstation floors for this workload include headroom. Preserve a stricter
        # site binding without rewriting historical serialized templates.
        if vectorized:
            if self.program.benchmark != "libero":
                raise ValueError("only LIBERO supports a vectorized run")
            return max(self.minimum_mib, 24048)
        if self.program.benchmark == "robodojo":
            # Existing 40% installations cannot meet the measured budget on
            # this workstation. Never silently change a queued run to 36%.
            floor = 24048 if self.memory_fraction() == "0.36" else 24576
            return max(self.minimum_mib, floor)
        floor = {"libero": 13824, "robotwin": 18944}.get(self.program.benchmark, 0)
        return max(self.minimum_mib, floor)

    def simulator_gib(self, vectorized):
        if vectorized and self.program.benchmark != "libero":
            raise ValueError("only LIBERO supports a vectorized run")
        return 48 if vectorized else 32

    def request(self, choice: Choice) -> CreateRun:
        scenario = next((s for s in self.program.scenarios if choice.accepts(s)), None)
        if scenario is None:
            raise ValueError("task or episode count outside this installation")
        roles = tuple(
            Participant(
                role=role,
                launch_spec=self.launches[role],
                image_sha256=self.inputs.images[role].split("@sha256:")[1],
            )
            for role in ("benchmark", "policy")
        )
        config = RunConfig(
            schema_version="execution/1",
            task=self.protocol,
            protocol=self.protocol,
            environment=self.environment,
            layout=self.layout,
            policy=self.policy,
            action_source="policy",
            participants=roles,
            evaluation=Evaluation(
                benchmark=self.program.benchmark,
                scenario=scenario,
                retain=choice.retain,
                vectorized=self.program.benchmark == "libero" and choice.count == 20,
            ),
            work=tuple(
                WorkItem(
                    work_id=f"episode-{i}",
                    seed=choice.seed,
                    instruction=scenario.task.replace("_", " "),
                    initial_condition=self.environment,
                )
                for i in range(choice.count)
            ),
        )
        return CreateRun(
            config=config,
            requirements=Requirements(
                cpu_millis=14000,
                memory_bytes=(32 + self.simulator_gib(config.evaluation.vectorized)) * 1024**3,
                gpus=1,
            ),
        )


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
    production: tuple[Production, ...] = ()
    evaluations: tuple[Profile, ...] = ()
    evaluation_only: bool = False

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # Keep the activated M2 template hash and previous dispatch snapshots stable.
        values = handler(self)
        if not self.production:
            values.pop("production", None)
        if not self.evaluations:
            values.pop("evaluations", None)
        if not self.evaluation_only:
            values.pop("evaluation_only", None)
        return values

    def native(self, request):
        return next((p for p in self.production if p.request == request), None)

    def profile(self, request):
        plan = request.config.evaluation
        if not plan:
            return None
        s = plan.scenario
        choice = Choice(
            group=s.group,
            task=s.task,
            seed=s.seed,
            count=len(request.config.work),
            retain=plan.retain,
        )
        for item in self.evaluations:
            if (
                item.program.benchmark == plan.benchmark
                and item.protocol == request.config.protocol
                and item.policy == request.config.policy
                and request == item.request(choice)
            ):
                return item
        raise ValueError("unknown evaluation binding")

    def bundle(self, request):
        item = self.native(request) or self.profile(request)
        return item.inputs if item else self.inputs

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.evaluation_only and (not self.evaluations or self.production):
            raise ValueError("evaluation-only sites require profiles and no production recipes")
        if self.inputs.directory or self.inputs.inventory:
            raise ValueError("unexpected directory or inventory for the example")
        if "policy" not in self.inputs.images or len(
            {p.recipe.benchmark for p in self.production}
        ) != len(self.production):
            raise ValueError("invalid trial recipes")
        if self.evaluations:
            if not self.recipe or not self.packaged:
                raise ValueError("evaluations need a packaged, scheduled site")
            if len({(e.protocol.sha256, e.policy.weights.sha256) for e in self.evaluations}) != len(
                self.evaluations
            ):
                raise ValueError("duplicate evaluation profile")
            for profile in self.evaluations:
                if (
                    any(
                        getattr(profile.inputs, k) != getattr(self.inputs, k)
                        for k in ("node", "namespace", "account", "project", "code")
                    )
                    or profile.inputs.images["data"] != self.inputs.images["data"]
                ):
                    raise ValueError("different evaluation site")
        for p in self.production:
            if not self.recipe or any(
                getattr(self.inputs, k) != getattr(p.inputs, k)
                for k in ("node", "account", "namespace", "project", "code")
            ):
                raise ValueError("production requires the same scheduled site")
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
        if self.profile(request):
            keep = request.config.evaluation.retain
            return () if keep is None else (request.config.work[keep].work_id,)
        if request == self.default:
            return ()
        if request == self.selected:
            return (request.config.work[0].work_id,)
        if self.native(request):
            return tuple(w.work_id for w in request.config.work)
        raise ValueError("outside the fixed trial")
