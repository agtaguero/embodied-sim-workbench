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
from contracts.api.trial import DigestImage, Inputs, Inventory, Profile, Trial
from contracts.artifacts import Member
from workbench.benchmarks.evaluation import (
    checkpoint,
    layout,
    policy,
    programs,
    validate,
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


def stage(site, catalog, root, config, item):
    """Only a prepared private copy may receive an inventory. Existing evidence is immutable."""
    key = item.benchmark
    base = root / item.directory
    provider = base / key
    rows = {}

    def register(tag, folder, asset, kind="material"):
        origin = (
            ("-" + sha256(item.directory.encode()).hexdigest()[:12]) if folder != config else ""
        )
        version = asset.version("eval-" + key + "-" + tag + "-" + asset.digest()[:24] + origin)
        row = dict(
            root=str(folder),
            project=site.inputs.project,
            asset=Upload(kind=kind, manifest=asset).model_dump(mode="json"),
        )
        if catalog.get(version.version_id, row) != row:
            raise ValueError("ambiguous catalogue entry")
        rows[version.version_id] = row
        return version

    def spec(tag, data):
        name = "eval-" + key + "-" + tag + "-" + data.digest() + ".json"
        seal(config / name, data.canonical_bytes())
        return register(tag, config, Manifest(members=(Member.measure(config, name),)))

    program = next((p for p in programs(key) if {s.seed for s in p.scenarios} == {item.seed}), None)
    if program is None:
        raise ValueError("no matching native protocol")
    environment = inventory(provider)
    members = tuple(f for f in environment.members if f.path != "wb-inventory.json")
    env = Manifest(members=members)
    if not members or env.digest() != item.environment:
        raise ValueError("unexpected simulation assets")
    source = inventory(base / "input")
    files = tuple(m.model_copy(update={"path": "input/" + m.path}) for m in source.members)
    model, norm = checkpoint(key, files)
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
    catalog.update(rows)
    return profile


def register(db, candidate, catalog, *, owner, origin, active):
    """Register only the checked evaluation inputs. Retries revalidate previous entries."""
    from workbench.access import Conflict, User, member
    from workbench.resources.versions import Registry
    from workbench.storage.content import Entry

    project = candidate.inputs.project
    entries = {}
    versions = {}
    for profile in candidate.evaluations:
        validate(profile)
        for ref in (
            profile.protocol,
            profile.environment,
            profile.policy.weights,
            profile.policy.normalization,
            *profile.launches.values(),
        ):
            name = ref.version_id
            row = catalog[name]
            asset = Upload.model_validate_json(json.dumps(row["asset"]))
            if (
                ref != asset.manifest.version(name)
                or row["project"] != project
                or row.get("library", "trial") != "trial"
                or asset.kind != ("weights" if ref == profile.policy.weights else "material")
                or not name.startswith("eval-")
                or versions.get(name, ref) != ref
            ):
                raise ValueError("catalogue differs from evaluation binding")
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
    profiles = tuple(stage(site, catalog, args.inputs, config, item) for item in selections)
    candidate = Trial.model_validate_json(
        site.model_copy(update={"evaluations": profiles}).canonical_bytes()
    )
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
