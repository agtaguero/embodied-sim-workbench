"""Offline trial bootstrap, used only for a new isolated PostgreSQL and S3 instance."""

import json
from pathlib import Path

from apps.api.trial import database, make_registry, s3
from contracts.api import External, Manifest, Upload
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Member
from workbench.access import User
from workbench.benchmarks.libero import SUITE, TASK, WORK, plan

ROOT = Path("/original")
CONFIG = Path("/config")


def prepare():
    site = json.loads((CONFIG / "site.json").read_text())
    project = site["project"]
    env = ROOT / "libero"
    weights = ROOT / "input"

    def measure(root):
        return tuple(
            Member.measure(root, p.relative_to(root).as_posix())
            for p in sorted(root.rglob("*"), key=str)
            if p.is_file()
        )

    catalog = {}
    versions = {}
    all_files = []
    for name, root in (("environment", env), ("weights", weights)):
        members = measure(root)
        catalog[name] = (root, members)
        all_files.extend(m.model_copy(update={"path": root.name + "/" + m.path}) for m in members)
    for name, root, path in (
        ("initial", env, f"libero/libero/init_files/{SUITE}/{TASK}.pruned_init"),
        ("task", env, f"libero/libero/bddl_files/{SUITE}/{TASK}.bddl"),
        ("normalization", weights, "libero/assets/physical-intelligence/libero/norm_stats.json"),
    ):
        catalog[name] = (root, (Member.measure(root, path),))
    inputs = Inputs(
        project=project,
        node=site["node"],
        namespace=site["namespace"],
        account=site["account"],
        code=site["code"],
        images=site["images"],
        files=Manifest(members=tuple(sorted(all_files, key=lambda m: m.path))),
    )
    expected = json.loads((CONFIG / "expected.json").read_text())
    for item in all_files:
        if item.path.startswith("input/") and expected.get(item.path) != item.sha256:
            raise ValueError("unexpected weight content")
    if set(expected) != {i.path for i in all_files if i.path.startswith("input/")}:
        raise ValueError("incomplete checkpoint")
    scheduled = site.get("scheduled", False)
    for name in ("benchmark", "policy", "default", "selected", "data"):
        record = (
            {
                "role": name,
                "code": inputs.code,
                "image": inputs.images[name],
                "input": inputs.digest(),
            }
            if name in inputs.images
            else {
                "suite": SUITE,
                "task": 0,
                "order": 0,
                "initial": [0, 1],
                "settle": 10,
                "cutoff": 220,
                "retain": [WORK[0]] if name == "selected" else [],
                "source": "OpenPI example",
                "batch": "episode" if scheduled else "whole",
            }
        )
        filename = f"{name}.json"
        (CONFIG / filename).write_text(json.dumps(record, sort_keys=True))
        catalog[name] = (CONFIG, (Member.measure(CONFIG, filename),))
    rows = {}
    for name, (root, members) in catalog.items():
        asset = Upload(
            kind="weights" if name == "weights" else "material", manifest=Manifest(members=members)
        )
        version = asset.manifest.version(name + "-" + asset.manifest.digest()[:24])
        versions[name] = version
        rows[name] = {"project": project, "root": str(root), "asset": asset.model_dump(mode="json")}
    (CONFIG / "catalog.json").write_text(json.dumps(rows))
    (CONFIG / "inputs.json").write_bytes(inputs.canonical_bytes())
    trial = Trial(
        inputs=inputs,
        minimum_mib=site["minimum_mib"],
        control_url=site["control_url"],
        root=site["root"],
        default=plan(versions, inputs.images, False, resumable=scheduled),
        selected=plan(versions, inputs.images, True, resumable=scheduled),
        recipe=versions["data"] if scheduled else None,
        packaged=site.get("packaged", False),
    )
    (CONFIG / "trial.json").write_bytes(trial.canonical_bytes())
    db = database()
    db.initialize()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO project_members VALUES (%s,'operator','owner') ON CONFLICT DO NOTHING",
            (project,),
        )
    keys = {
        i["name"]: i["credentials"][0]
        for i in json.loads(Path("/auth/s3.json").read_text())["identities"]
    }
    bootstrap = s3(keys.pop("bootstrap"))
    existing = {b["Name"] for b in bootstrap.list_buckets().get("Buckets", [])}
    for bucket in ("stage", "final"):
        if bucket not in existing:
            bootstrap.create_bucket(Bucket=bucket)
    registry = make_registry(db, keys)
    for name, version in versions.items():
        registry.register(
            project,
            lambda: User("operator"),
            version.version_id,
            External(library="trial", entry=name, sha256=version.sha256),
        )
    if scheduled:
        from workbench.execution.gates import activate

        with db.session() as conn:
            activate(conn, trial)
    print(
        "registered",
        len(versions),
        "inputs",
        len(all_files),
        "bytes",
        sum(m.size for m in all_files),
    )


if __name__ == "__main__":
    prepare()
