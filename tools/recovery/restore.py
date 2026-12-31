"""Rebuild into an isolated target. No command here transfers production write authority."""

import json
import os
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryFile

from pydantic import TypeAdapter

from contracts.api import CreateRun
from contracts.api.trial import DigestImage, Trial
from tools.delivery.records import Records
from tools.recovery import dependencies, postgres, sources
from tools.recovery.backup import report, reserve
from tools.recovery.media import Vault, atomic, directory, exclusive, files, name, read
from workbench.storage.capacity import Full, digest, encode, identity, save
from workbench.storage.content import BoundCatalog, ObjectLocation


def trial(config, index):
    source = index.get("trial")
    rollback = sources.site_rollback(index)
    target = sources.template(config)
    moves = TypeAdapter(dict[DigestImage, DigestImage]).validate_python(
        config.get("pending_images", {})
    )
    if not source:
        if target or moves:
            raise ValueError("unknown target template")
        return None, None, None
    old = Trial.model_validate_json(encode(source))
    sources.check_profiles(old, index["business"])
    if not target and moves:
        raise ValueError("pending images require a target template")
    if not target or (target == old and not moves):
        return old, rollback, None

    compatible(old, target)
    if "pending_images" in index and set(moves) != set(index["pending_images"]):
        raise ValueError("provide the exact pending image mappings reported by verify")
    if any(k.split("@")[1] != v.split("@")[1] for k, v in moves.items()):
        raise ValueError("pending image digest changed")
    for before, after in zip(sources.bundles(old), sources.bundles(target), strict=True):
        for role, image in before.images.items():
            new = after.images[role]
            if moves.setdefault(image, new) != new:
                raise ValueError("inconsistent target for the same pinned image")
    if rollback:
        rollback = relocated(rollback, target, moves)
    return target, rollback, moves


def bundle_rows(row):
    yield row["inputs"]
    for key in ("production", "evaluations"):
        for item in row.get(key, ()):
            yield item["inputs"]


def compatible(old, target):
    def immutable(template):
        row = template.model_dump(mode="json")
        for key in ("root", "control_url"):
            del row[key]
        for bundle in bundle_rows(row):
            for key in ("node", "namespace", "account"):
                del bundle[key]
            bundle["images"] = {k: v.split("@")[1] for k, v in bundle["images"].items()}
        return row

    if immutable(old) != immutable(target):
        raise ValueError("restoration cannot change a task, material, image or runtime binding")
    return target


def relocated(pinned, target, moves):
    """Move each queued installation as a whole, even after a recipe or image rotation."""
    if (
        pinned.inputs.project != target.inputs.project
        or pinned.packaged != target.packaged
        or (not pinned.packaged and pinned.inputs.code != target.inputs.code)
    ):
        raise ValueError("incompatible queued execution site")
    row = pinned.model_dump(mode="json")
    row.update(root=target.root, control_url=target.control_url)
    for bundle in bundle_rows(row):
        for key in ("node", "namespace", "account"):
            bundle[key] = getattr(target.inputs, key)
        for role, image in bundle["images"].items():
            if image not in moves:
                raise ValueError("missing target for a pending image")
            bundle["images"][role] = moves[image]
    return compatible(pinned, Trial.model_validate_json(encode(row)))


def check_site(config, index, output):
    if (
        config.get("isolated") is not True
        or not index["database"]["boundary"].get("origin")
        or name(config["site"]) == index["site"]
        or config["s3"]["stage"] == config["s3"]["final"]
    ):
        raise ValueError("an independent, isolated target is required")
    cap = config["capacity"]
    paths = cap["volumes"]
    if any(identity(v["path"]) != v["identity"] for v in paths.values()):
        raise ValueError("changed target volume")
    remaining = Counter()
    for key, amount in cap["restore"].items():
        remaining[paths[key]["identity"][0]] += amount
    local = output.stat().st_dev
    db = paths[config.get("database_volume", "nvme")]["identity"][0]
    s3 = paths[config.get("object_volume", "hdd")]["identity"][0]
    remaining[db] -= index["database"]["bytes"]
    remaining[local] -= len(encode(index)) + 2 * index.get("git", {}).get("dump", {}).get("size", 0)
    # Unpacked scene directories can contain hundreds of thousands of small
    # files. Count whole filesystem blocks and check inodes before rebuilding.
    filesystem = os.statvfs(output)
    block = filesystem.f_frsize
    local_files = 0
    for group, _, member in files(index):
        if group["type"] == "object":
            remaining[s3] -= member.size
        else:
            local_files += 1
            remaining[local] -= member.size + (-member.size % block)
    if filesystem.f_files and local_files > filesystem.f_favail and not any(output.iterdir()):
        raise Full("insufficient restoration inodes")
    if min(remaining.values()) < 0:
        raise Full("insufficient declared restoration peak")


def bucket_keys(store, bucket):
    client = store.publisher
    uploads = client.list_multipart_uploads(Bucket=bucket, MaxUploads=1)
    if uploads.get("Uploads"):
        raise ValueError("pending target multipart upload")
    return {
        x["Key"]
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
        for x in page.get("Contents", [])
    }


def compare_buckets(store, expected):
    if bucket_keys(store, store.stage) or bucket_keys(store, store.final) != expected:
        raise ValueError("unexpected target objects")


def asset(output, group, config, catalog):
    kind = group["type"]
    if kind == "inputs":
        return output / "original"
    if kind == "files":
        return output / "files" / name(group["name"])
    if kind == "image":
        return output / "images" / name(group["image"].split("@sha256:")[1])
    if kind != "catalog":
        raise ValueError("unknown archived material")
    project = name(group["project"])
    key = name(group["name"])
    relative = Path("materials") / project / name(group["library"]) / key
    row = dict(
        project=project,
        library=group["library"],
        root=str(Path(config.get("catalog_root", output)) / relative),
        asset=dict(kind=group["kind"], manifest=dict(members=group["members"])),
    )
    if catalog.setdefault(key, row) != row:
        raise ValueError("conflicting catalog entries")
    return output / relative


class Recovery:
    def __init__(self, config, point, expected, *, survivor=None):
        self.config = config
        self.records = Records(config["records"])
        self.expected = expected
        self.output = directory(config["output"], private=True)
        self.vault = Vault(config, survivor=survivor)
        self.index = self.vault.active(point, expected)
        if survivor and (survivor != "hdd" or self.index["scope"] != "daily"):
            raise ValueError("single-medium database restore requires the surviving daily dump")
        check_site(config, self.index, self.output)
        self.point = point
        self.store = sources.objects(config["s3"])
        self.trial, self.rollback_trial, self.moves = trial(config, self.index)
        self.pending = dict(
            phase="restore",
            point=point,
            sha256=expected,
            output=identity(self.output),
            media=self.vault.identities,
            records=identity(self.records.root),
            ledger=identity(config["capacity"]["root"]),
            volumes=digest(config["capacity"]["volumes"]),
            binding=sources.binding(config),
            survivor=survivor,
        )
        self.original = sources.reader(config["surviving"], None) if survivor else None

    @contextmanager
    def lease(self):
        with self.vault.lease():
            self.vault.active(self.point, self.expected)
            yield

    def target_origin(self, db, point):
        origin = self.index["database"]["boundary"].get("origin")
        row = db.execute(
            """SELECT origin::text FROM recovery_state WHERE hold=%s
            AND operation IS NULL FOR UPDATE""",
            (point,),
        ).fetchone()
        if not row or not origin or row["origin"] == origin:
            raise ValueError("unexpected target database or hold")
        return row["origin"]

    @contextmanager
    def stream(self, group, number, item):
        if group["backup"] in self.vault.sides:
            path = self.vault.blob(group["backup"], item)
            with path.open("rb") as stream:
                yield stream
        else:
            with TemporaryFile(dir=self.output) as stream:
                self.original(group, number, item, stream)
                stream.seek(0)
                yield stream

    def install(self, db, group, number, item):
        key = sources.logical(group, number)
        if not self.store.confirmed(db, key, item):
            with self.stream(group, number, item) as stream:
                self.store.install(db, key, item, stream)
            if not self.store.confirmed(db, key, item):
                raise ValueError("restored object missing after publication")
        return self.store.destination(key)

    def materialize(self, db, *, check=False):
        output = self.output
        catalog = {}
        expected = set()
        roots = {}
        for group, number, item in files(self.index):
            if group["type"] == "object":
                if check:
                    key = sources.logical(group, number)
                    if not self.store.read(key, item):
                        raise ValueError("missing restored object")
                    expected.add(self.store.destination(key))
                else:
                    expected.add(self.install(db, group, number, item))
                continue
            if id(group) not in roots:
                roots[id(group)] = asset(output, group, self.config, catalog)
            path = roots[id(group)] / item.path
            if check or path.exists():
                read(path, item)
                continue
            if path.resolve() != path:
                raise ValueError("unsafe restoration path")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            from workbench.storage.content import verify

            with self.stream(group, number, item) as stream:
                atomic(path, lambda out, m=item, s=stream: verify(s, m, out))
            read(path, item)
        compare_buckets(self.store, expected)
        if self.index["scope"] != "daily":
            templates = postgres.pending_trials(db)
            if self.trial:
                templates.append(self.trial)
            if self.rollback_trial:
                templates.append(self.rollback_trial)
            inputs = sources.installation_inputs(output / "original", templates)
            for group in self.index["groups"]:
                if group["type"] == "inputs":
                    for raw in group["members"]:
                        member = inputs.pop(raw["path"], None)
                        if not member or member.model_dump() != raw:
                            raise ValueError("restored inputs differ from installation")
            if inputs:
                raise ValueError("incomplete restored installation")
        settings = {
            "catalog.json": BoundCatalog(
                format="workbench-catalog/1",
                objects=ObjectLocation.from_site(self.config["s3"]),
                entries=catalog,
            ).model_dump(mode="json")
        }
        if self.trial:
            settings["trial.json"] = self.trial.model_dump(mode="json")
        if self.rollback_trial:
            settings["rollback-trial.json"] = self.rollback_trial.model_dump(mode="json")
        if self.index.get("state"):
            settings["state.json"] = self.index["state"]
        for file, value in settings.items():
            path = output / file
            if not check:
                atomic(path, lambda out, v=value: out.write(encode(v)))
            if path.resolve() != path or json.loads(path.read_bytes()) != value:
                raise ValueError("restored configuration differs")
        for g in self.index["groups"]:
            if g["type"] == "image":
                members = dependencies.image(roots[id(g)], g["image"])
                if [m.model_dump() for m in members] != g["members"]:
                    raise ValueError("restored OCI closure differs")
        if self.index.get("git"):
            dependencies.restore_git(
                self.vault.folder("hdd", self.point), self.index["git"], output, check=check
            )
        for ref, record in self.index.get("releases", {}).items():
            kind = record["kind"]
            if check:
                if self.records.read(kind, ref) != record["body"]:
                    raise ValueError("release differs")
            elif self.records.record(kind, record["body"]) != ref:
                raise ValueError("release digest mismatch")
        return expected

    def restore(self):
        with (
            self.lease(),
            exclusive(self.records),
            self.records.exclusive(reclaim=True) as state,
            postgres.connect() as db,
        ):
            if (
                state["active"]
                or state["rollback"]
                or state.get("delivery")
                or any(self.output.iterdir())
            ):
                raise ValueError("expected a new, isolated target")
            self.vault.check(self.index)
            postgres.empty(db, self.index["database"])
            compare_buckets(self.store, set())
            operation = "restore-" + self.expected
            ledger = reserve(self.config, operation, "restore")
            state["pending"] = self.pending
            save(self.records.pointer, state)
            postgres.rebuild(
                db, self.vault.folder("hdd", self.point), self.index["database"], self.point
            )
            with postgres.publication_journal(db):
                installed = self.materialize(db)
            if postgres.compare_set(db) != self.index["database"]["check"]:
                raise ValueError("database changed during restore")
            if self.index["scope"] == "daily":
                covered = {
                    (item["project"], item["id"])
                    for item in self.index["business"]["coverage"]
                    if item["mode"] == "full"
                }
                with db.transaction(), db.cursor() as cur:
                    cur.executemany(
                        "UPDATE versions SET available=false WHERE project=%s AND id=%s",
                        [
                            (v["project"], v["id"])
                            for v in self.index["business"]["versions"]
                            if (v["project"], v["id"]) not in covered
                        ],
                    )
            state["pending"] = dict(
                self.pending, phase="restored", origin=self.target_origin(db, self.point)
            )
            ledger.release(operation, confirmed=True)
            save(self.records.pointer, state)
            return dict(
                report(self.index, self.expected),
                objects=len(installed),
                write_authority=False,
                target="closed",
                database=postgres.compare_set(db)["tables"],
            )

    def exercise(self):
        if self.index["scope"] == "daily":
            raise ValueError("daily copies cannot authorize a site")
        with (
            self.lease(),
            exclusive(self.records),
            self.records.exclusive(reconcile=True, reclaim=True) as state,
            postgres.connect() as db,
        ):
            origin = self.target_origin(db, self.point)
            if state["pending"] != dict(self.pending, phase="restored", origin=origin):
                raise ValueError("target restoration not verified")
            self.vault.check(self.index)
            self.materialize(db, check=True)
            with db.transaction():
                if (
                    not db.execute(
                        "SELECT 1 FROM admission WHERE mode='closed' FOR UPDATE"
                    ).fetchone()
                    or self.target_origin(db, self.point) != origin
                    or postgres.compare_set(db) != self.index["database"]["check"]
                    or postgres.grants(db) != self.index["database"]["grants"]
                    or db.execute("SELECT FROM instances").fetchone() is not None
                ):
                    raise ValueError("database, privileges or restoration gate changed")
                if self.trial:
                    previous = Trial.model_validate_json(encode(self.index["trial"]))
                    self.relocate(db, previous)
                db.execute("UPDATE recovery_state SET hold=NULL,issue='unverified'")
                db.execute("UPDATE admission SET mode='open'")
                # Persist the evidence before committing the gate change. A failed
                # file write must leave this database closed, even on a full disk.
                state["pending"] = None
                state["exercise"] = dict(point=self.point, sha256=self.expected, origin=origin)
                if self.rollback_trial:
                    state["exercise"]["rollback_pin"] = self.rollback_trial.digest()
                save(self.records.pointer, state)
            return dict(
                point=self.point,
                target="isolated",
                write_authority=False,
                template=self.trial.digest() if self.trial else None,
            )

    def relocate(self, db, previous):
        project = self.trial.inputs.project
        if not db.execute(
            """UPDATE active_bindings SET template=%s WHERE project=%s AND template=%s""",
            (self.trial.digest(), project, previous.digest()),
        ).rowcount:
            raise ValueError("active binding changed")
        for row in db.execute(
            """SELECT d.site, array_agg(d.run_id) AS jobs,
             array_agg(r.request) FILTER (WHERE d.gpu) AS tasks FROM dispatch d JOIN runs r
             ON (d.project,d.run_id)=(r.project,r.id) WHERE d.project=%s AND r.state='preparing'
             GROUP BY d.site""",
            (project,),
        ):
            pinned = Trial.model_validate_json(row["site"])
            target = pinned if self.moves is None else relocated(pinned, self.trial, self.moves)
            for request in row["tasks"] or ():
                target.retained(CreateRun.model_validate_json(request))
            if pinned != target:
                db.execute(
                    "UPDATE dispatch SET site=%s WHERE project=%s AND run_id=ANY(%s)",
                    (target.model_dump_json(), project, row["jobs"]),
                )
        # Prepared replicas are excluded from the recovery point. Recheck on this node;
        # preserve the user's pause, cursor, results, attempts and immutable run request.
        db.execute(
            """UPDATE preparations p SET pending=true FROM dispatch d JOIN runs r
            ON (d.project,d.run_id)=(r.project,r.id) WHERE (p.project,p.run_id)=(d.project,d.run_id)
            AND d.project=%s AND d.gpu AND r.state='preparing'""",
            (project,),
        )
        db.execute(
            """UPDATE dispatch d SET ready_at=NULL FROM preparations p
            WHERE (d.project,d.run_id)=(p.project,p.run_id) AND p.pending AND d.project=%s""",
            (project,),
        )
