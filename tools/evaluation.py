"""Build a candidate trial from previously staged inputs. Never activate or download anything."""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path

from pydantic import Field

from contracts import Contract, Id, Sha256
from contracts.api import External, Manifest, Upload
from contracts.api.evaluation import Provider
from contracts.api.production import Recipe
from contracts.api.trial import DigestImage, Inputs, Inventory, Profile, Trial
from contracts.artifacts import Member
from contracts.execution import Layout
from workbench.benchmarks import libero, production
from workbench.benchmarks.evaluation import (
    checkpoint,
    layout,
    policy,
    programs,
    validate,
    validate_scenes,
)
from workbench.storage.content import BoundCatalog, read_catalog


class Installation(Contract):
    benchmark: Provider
    directory: Id
    seed: int = Field(ge=0, le=7)
    environment: Sha256
    weights: Sha256
    minimum_mib: int = Field(ge=13660)
    simulation: DigestImage


class Demonstration(Contract):
    directory: Id
    recipe: Recipe
    layout: Layout
    instruction: str
    environment: Sha256
    simulation: DigestImage


def inventory(folder):
    if not folder.is_absolute() or folder.resolve() != folder or not folder.is_dir():
        raise ValueError("expected a staged local directory")
    names = []
    for f in folder.rglob("*"):
        if f.is_symlink():
            raise ValueError("linked input")
        if not f.is_dir():
            names.append(f.relative_to(folder).as_posix())
    if not names:
        raise ValueError("no input members")
    return Manifest(members=tuple(Member.measure(folder, p) for p in sorted(names)))


def seal(path, payload):
    if path.resolve() != path:
        raise ValueError("linked output")
    if path.exists():
        if not path.is_file() or path.read_bytes() != payload:
            raise ValueError("staged content changed")
    else:
        with path.open("xb") as stream:
            stream.write(payload)
    return path


class Launch(Contract):
    role: Id
    image: DigestImage
    code: Sha256
    protocol: Sha256
    materials: Sha256


class Catalogue:
    """Only add rows from a validated binding. Keep earlier catalogue locations stable."""

    def __init__(self, site, catalog, config, directory, name):
        self.catalog = catalog
        self.config = config
        self.project = site.inputs.project
        self.directory = directory
        self.name = name
        self.rows = {}

    def register(self, tag, folder, asset, kind="material"):
        origin = (
            ("-" + sha256(self.directory.encode()).hexdigest()[:12])
            if folder != self.config
            else ""
        )
        version = asset.version(self.name + "-" + tag + "-" + asset.digest()[:24] + origin)
        row = dict(
            root=str(folder),
            project=self.project,
            asset=Upload(kind=kind, manifest=asset).model_dump(mode="json"),
        )
        if self.catalog.get(version.version_id, row) != row:
            raise ValueError("ambiguous catalogue entry")
        self.rows[version.version_id] = row
        return version

    def spec(self, tag, data):
        name = self.name + "-" + tag + "-" + data.digest() + ".json"
        seal(self.config / name, data.canonical_bytes())
        return self.register(
            tag, self.config, Manifest(members=(Member.measure(self.config, name),))
        )


def stage(site, catalog, root, config, item):
    """Only a prepared private copy may receive an inventory. Existing evidence is immutable."""
    key = item.benchmark
    base = root / item.directory
    provider = base / key
    entries = Catalogue(site, catalog, config, item.directory, "eval-" + key)
    register, spec = entries.register, entries.spec
    program = next((p for p in programs(key) if {s.seed for s in p.scenarios} == {item.seed}), None)
    if program is None:
        raise ValueError("no matching native protocol")
    environment = inventory(provider)
    members = tuple(f for f in environment.members if f.path != "wb-inventory.json")
    env = Manifest(members=members)
    if not members or env.digest() != item.environment:
        raise ValueError("unexpected simulation assets")
    validate_scenes(program, env)
    source = inventory(base / "input")
    files = tuple(m.model_copy(update={"path": "input/" + m.path}) for m in source.members)
    model, norm = checkpoint(key, files, seed=item.seed)
    if model.digest() != item.weights:
        raise ValueError("different weights")
    folder = base / "input" if key == "libero" else base / "input" / key
    weights = register("weights", folder, model, "weights")
    stats = register("norm", folder, Manifest(members=(norm,)))
    seal(provider / "wb-inventory.json", env.canonical_bytes())
    index = Member.measure(base, key + "/wb-inventory.json")
    scenes = register("scenes", base, Manifest(members=(index,)))
    inputs = Inputs(
        project=site.inputs.project,
        node=site.inputs.node,
        namespace=site.inputs.namespace,
        account=site.inputs.account,
        code=site.inputs.code,
        images=dict(site.inputs.images, benchmark=item.simulation),
        directory=item.directory,
        inventory=Inventory(index=index, size=sum(m.size for m in members)),
        files=Manifest(members=tuple(sorted([*files, index], key=lambda m: m.path))),
    )
    launches = {}
    for role in ("policy", "benchmark"):
        launches[role] = spec(
            role,
            Launch(
                role=role,
                image=inputs.images[role],
                code=inputs.code,
                protocol=program.digest(),
                materials=inputs.files.digest(),
            ),
        )
    profile = Profile(
        program=program,
        inputs=inputs,
        protocol=spec("protocol", program),
        policy=policy(key, weights, stats),
        environment=scenes,
        layout=layout(key),
        launches=launches,
        minimum_mib=item.minimum_mib,
    )
    validate(profile)
    catalog.update(entries.rows)
    return profile


def stage_production(site, catalog, root, config, item):
    """Keep control files explicit and large simulation assets in a verified manifest."""
    recipe = item.recipe
    key = recipe.benchmark
    base = root / item.directory
    folder = base / key
    entries = Catalogue(site, catalog, config, item.directory, "demo-" + key)
    measured = inventory(folder)
    members = tuple(m for m in measured.members if m.path != "wb-inventory.json")
    full = Manifest(
        members=tuple(m.model_copy(update={"path": key + "/" + m.path}) for m in members)
    )
    if not members or full.digest() != item.environment:
        raise ValueError("unexpected production materials")

    indexed = None
    if key == "libero":
        task = f"libero/libero/bddl_files/{libero.SUITE}/{recipe.task}.bddl"
        initial = f"libero/libero/init_files/{libero.SUITE}/{recipe.task}.pruned_init"
        files = full
        environment = entries.register("scenes", folder, Manifest(members=members))
    else:
        task = "task.json"
        initial = "source.hdf5" if recipe.parent else "demo_clean.yml"
        if json.loads((folder / task).read_bytes()) != dict(
            task=recipe.task,
            revision=recipe.revision,
            instruction=item.instruction,
            layout_sha256=item.layout.digest(),
        ):
            raise ValueError("unexpected task, instruction or native channels")
        prefix = "objects/" if key == "robocasa" else "assets/"
        scenes = Manifest(members=tuple(m for m in members if m.path.startswith(prefix)))
        other = [m for m in full.members if not m.path.startswith(key + "/" + prefix)]
        expected = {task, initial} | ({"parent.json"} if recipe.parent else set())
        if not scenes.members or {m.path.split("/", 1)[1] for m in other} != expected:
            raise ValueError("unexpected production layout")
        seal(folder / "wb-inventory.json", scenes.canonical_bytes())
        index = Member.measure(base, key + "/wb-inventory.json")
        indexed = Inventory(index=index, size=sum(m.size for m in scenes.members))
        files = Manifest(members=tuple(sorted([*other, index], key=lambda m: m.path)))
        environment = entries.register("scenes", base, Manifest(members=(index,)))

    inputs = Inputs(
        project=site.inputs.project,
        node=site.inputs.node,
        namespace=site.inputs.namespace,
        account=site.inputs.account,
        code=site.inputs.code,
        images=dict(benchmark=item.simulation, data=site.inputs.images["data"]),
        directory=item.directory,
        inventory=indexed,
        files=files,
    )
    versions = {"environment": environment, "protocol": entries.spec("protocol", recipe)}
    for tag, path in (("task", task), ("initial", initial)):
        versions[tag] = entries.register(
            tag, folder, Manifest(members=(Member.measure(folder, path),))
        )
    for role, image in inputs.images.items():
        versions[role] = entries.spec(
            role,
            Launch(
                role=role,
                image=image,
                code=inputs.code,
                protocol=recipe.digest(),
                materials=inputs.digest(),
            ),
        )
    item = production.bind(recipe, inputs, versions, item.layout, item.instruction)
    catalog.update(entries.rows)
    return item


def registrations(candidate, include_production):
    for profile in candidate.evaluations:
        validate(profile)
        for ref in (
            profile.protocol,
            profile.environment,
            profile.policy.normalization,
            *profile.launches.values(),
        ):
            yield ref, "material", "eval-"
        yield profile.policy.weights, "weights", "eval-"
    if include_production:
        from workbench.execution.runs import inputs

        for item in candidate.production:
            production.validate(item)
            for ref, kind in inputs(item.request):
                yield ref, kind, "demo-"


def register(db, candidate, catalog, *, owner, origin, active, include_production=False):
    """Register only the selected inputs. Retries revalidate previous entries."""
    from workbench.access import Conflict, User, member
    from workbench.resources.versions import Registry
    from workbench.storage.content import Entry

    project = candidate.inputs.project
    entries = {}
    versions = {}
    for ref, kind, prefix in registrations(candidate, include_production):
        name = ref.version_id
        row = catalog[name]
        asset = Upload.model_validate_json(json.dumps(row["asset"]))
        if (
            ref != asset.manifest.version(name)
            or row["project"] != project
            or row.get("library", "trial") != "trial"
            or asset.kind != kind
            or not name.startswith(prefix)
            or versions.get(name, ref) != ref
        ):
            raise ValueError("catalogue differs from installation binding")
        entries[project, "trial", name] = Entry(Path(row["root"]), asset)
        versions[name] = ref
    if not entries:
        raise ValueError("missing evaluated installation")
    registry = Registry(db, entries, None)
    actor = User(owner)

    def identify():
        with db.session() as session, session.transaction():
            member(session, project, actor, "manage")
            state = session.execute(
                """SELECT origin::text, template FROM recovery_state
              CROSS JOIN active_bindings WHERE project=%s AND hold IS NULL AND operation IS NULL""",
                (project,),
            ).fetchone()
            if not state or (state["origin"], state["template"]) != (origin, active):
                raise Conflict("unexpected database or active installation")
        return actor

    for name, ref in versions.items():
        registry.register(
            project, identify, name, External(library="trial", entry=name, sha256=ref.sha256)
        )
    return len(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "installation", type=Path, help="array of selected prepared runtime bindings"
    )
    parser.add_argument(
        "--production", type=Path, help="optional array of native production bindings"
    )
    parser.add_argument("--config", type=Path, default=Path("/config"))
    parser.add_argument("--inputs", type=Path, default=Path("/original"))
    parser.add_argument(
        "--register-as",
        help="register candidate versions as an existing project owner, without switching the active template",
    )
    parser.add_argument("--origin", help="approved source database origin UUID")
    parser.add_argument("--active", help="expected current site binding SHA-256")
    args = parser.parse_args()
    guard = (args.register_as, args.origin, args.active)
    if any(x is not None for x in guard) and not all(guard):
        parser.error("registration requires --register-as, --origin and --active")
    config = args.config
    site = Trial.model_validate_json((config / "trial.json").read_bytes())
    catalog, objects = read_catalog(config / "catalog.json")
    selections = [
        Installation.model_validate(x) for x in json.loads(args.installation.read_bytes())
    ]
    if not selections or len({x.directory for x in selections}) != len(selections):
        raise ValueError("require one independent staged directory per selected weight")
    updates = {}
    if args.production:
        plans = [
            Demonstration.model_validate_json(json.dumps(row))
            for row in json.loads(args.production.read_bytes())
        ]
        if not plans or len({p.recipe.benchmark for p in plans}) != len(plans):
            raise ValueError("expected one production plan per enabled benchmark")
        folders = [p.directory for p in [*plans, *selections]]
        if len(set(folders)) != len(folders):
            raise ValueError("use separate private directories for production and evaluation")
        updates["production"] = tuple(
            stage_production(site, catalog, args.inputs, config, plan) for plan in plans
        )
    profiles = tuple(stage(site, catalog, args.inputs, config, item) for item in selections)
    updates["evaluations"] = profiles
    candidate = Trial.model_validate_json(site.model_copy(update=updates).canonical_bytes())
    document = (
        BoundCatalog(
            format="workbench-catalog/1", objects=objects, entries=catalog
        ).canonical_bytes()
        if objects
        else json.dumps(catalog, sort_keys=True).encode()
    )
    seal(config / "catalog.candidate.json", document)
    seal(config / "trial.candidate.json", candidate.canonical_bytes())
    registered = 0
    if args.register_as:
        from workbench.storage.database import Database

        registered = register(
            Database(os.environ["PG_DSN"]),
            candidate,
            catalog,
            owner=args.register_as,
            origin=args.origin,
            active=args.active,
            include_production=bool(args.production),
        )
    print(
        json.dumps(
            dict(
                previous=site.digest(),
                registered=registered,
                template=candidate.digest(),
                profiles=[p.digest() for p in profiles],
            )
        )
    )


if __name__ == "__main__":
    main()
