"""Internal, site-bound inputs for the single-Job development trial."""

from pathlib import PurePosixPath
from typing import Annotated, Self

from pydantic import Field, StringConstraints, model_serializer, model_validator

from contracts import Contract, Id, Sha256, Version
from contracts.api import CreateRun, Manifest
from contracts.api.production import Recipe, TrainingParent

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
        if (
            set(self.images) not in ({"benchmark", "policy", "data"}, {"benchmark", "data"})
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

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # Keep the activated M2 template hash and previous dispatch snapshots stable.
        values = handler(self)
        if not self.production:
            values.pop("production", None)
        return values

    def native(self, request):
        return next((p for p in self.production if p.request == request), None)

    def bundle(self, request):
        item = self.native(request)
        return item.inputs if item else self.inputs

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if "policy" not in self.inputs.images or len(
            {p.recipe.benchmark for p in self.production}
        ) != len(self.production):
            raise ValueError("invalid trial recipes")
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
        if request == self.default:
            return ()
        if request == self.selected:
            return (request.config.work[0].work_id,)
        if self.native(request):
            return tuple(w.work_id for w in request.config.work)
        raise ValueError("outside the fixed trial")
