"""A completed copy cannot certify itself. Verify externally observed release and run evidence."""

import json
import os
import re
import stat
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from contracts.api import Manifest, Run
from contracts.api.trial import Trial
from contracts.artifacts import Member
from tools.delivery.admission import roles
from tools.delivery.records import Records
from tools.recovery import postgres, rehearsal, sources
from tools.recovery.authority import Source
from tools.recovery.backup import now
from tools.recovery.media import Vault, checksum, directory, exclusive, name, sync
from workbench.execution.runs import snapshot
from workbench.storage.capacity import encode, save
from workbench.storage.objects import object_key


def record(path, payload):
    with path.open("xb") as stream:
        stream.write(encode(payload))
        stream.flush()
        os.fsync(stream.fileno())
    sync(path.parent)
    return sha256(path.read_bytes()).hexdigest()


def manifest(ref):
    repo, at, pin = ref.partition("@sha256:")
    if not repo or not at:
        raise ValueError("unbound image")
    return checksum(pin)


def read_trial(path):
    """Open only the named regular file, without following any indirect path."""
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("unsafe trial path")
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            parent = None
            for part in path.parts[:-1]:
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("irregular file")
                return Trial.model_validate_json(stream.read())
    except (OSError, ValueError):
        raise ValueError("missing, unsafe or invalid trial file") from None


def config_dir(mounts, volumes):
    """Both application entry points load /config/trial.json on startup."""
    covering = [m for m in mounts if Path("/config/trial.json").is_relative_to(m["mountPath"])]
    if len(covering) != 1:
        raise ValueError("missing or shadowed /config mount")
    mount = covering[0]
    hosts = [v.get("hostPath") for v in volumes if v["name"] == mount["name"]]
    if (
        mount["mountPath"] != "/config"
        or mount.get("readOnly") is not True
        or mount.get("subPath")
        or mount.get("subPathExpr")
        or len(hosts) != 1
        or not hosts[0]
        or hosts[0]["type"] != "Directory"
    ):
        raise ValueError("expected read-only /config directory")
    path = Path(hosts[0]["path"])
    if path.anchor != "/" or ".." in path.parts or str(path) != hosts[0]["path"] or not path.name:
        raise ValueError("unsafe /config directory")
    return path


def mount_key(mount):
    return mount["name"], mount.get("subPath", ""), mount.get("subPathExpr", "")


def observe(root, slot, values, pods, *, config_dirs=()):
    """Retain no Pod environment, tokens, raw logs or credentials."""
    captured = []
    for component, settings in values["services"].items():
        role = "web" if component == "web" else "control"
        live = [
            p
            for p in pods["items"]
            if p["metadata"].get("labels", {}).get("app", "").endswith("-" + component)
            and not p["metadata"].get("deletionTimestamp")
            and p["status"]["phase"] == "Running"
        ]
        if len(live) != 1:
            raise ValueError("expected a unique deployed Pod")
        pod = live[0]
        meta = pod["metadata"]
        containers = pod["spec"]["containers"]
        status = pod["status"]["containerStatuses"]
        if len(status) != 1 or len(containers) != 1:
            raise ValueError("unexpected application containers")
        container = containers[0]
        revision = meta["annotations"]["workbench/config"]
        if (
            container["name"] != component
            or not meta.get("uid")
            or not meta.get("namespace")
            or status[0]["name"] != component
            or not status[0]["ready"]
            or not status[0]["imageID"]
            or values["images"][role] != container["image"]
            or pod["spec"]["serviceAccountName"] != settings["account"]
            or container["command"] != settings["command"]
            or revision != settings["revision"]
            or pod["spec"].get("automountServiceAccountToken") is not False
            or [e.get("secretRef", {}).get("name") for e in container.get("envFrom", [])]
            != [settings["secret"]]
        ):
            raise ValueError("application, role, revision or image drift")
        mounted = {
            mount_key(v): (v["mountPath"], v.get("readOnly", False))
            for v in container["volumeMounts"]
        }
        volumes = {v["name"]: v.get("hostPath") for v in pod["spec"]["volumes"]}
        if (
            len(mounted) != len(settings["mounts"])
            or len(mounted) != len(container["volumeMounts"])
            or len(volumes) != len(settings["volumes"])
            or len(volumes) != len(pod["spec"]["volumes"])
            or any(
                mounted.get(mount_key(m)) != (m["mountPath"], m.get("readOnly", False))
                for m in settings["mounts"]
            )
            or any(volumes[v["name"]] != v.get("hostPath") for v in settings["volumes"])
        ):
            raise ValueError("restored volume mapping differs from Helm")
        pin = values.get("runtime", {}).get("template")
        if component in ("api", "scheduler") and pin:
            location = config_dir(container["volumeMounts"], pod["spec"]["volumes"])
            if location not in config_dirs:
                raise ValueError("Pod config directory was not approved")
            trial = read_trial(location / "trial.json")
            if trial.digest() != pin or trial.inputs.namespace != meta["namespace"]:
                raise ValueError("mounted trial does not match the release")
        else:
            trial = None
        captured.append(
            dict(
                component=component,
                uid=meta["uid"],
                namespace=meta["namespace"],
                image=container["image"],
                image_id=status[0]["imageID"],
                revision=revision,
                **({"trial_sha256": trial.digest()} if trial else {}),
            )
        )
    if (
        not captured
        or len({p["namespace"] for p in captured}) != 1
        or len({p["uid"] for p in captured}) != len(captured)
    ):
        raise ValueError("incomplete application observation")
    body = dict(schema="restored-release/1", slot=slot, values=values, pods=captured, at=now())
    return dict(slot=slot, sha256=record(directory(root, private=True) / (slot + ".json"), body))


def normalized(values, *, original=None):
    """Allow deployment locations to change, preserving targets, privileges and runtime options."""
    result = deepcopy(values)
    result["images"] = {k: manifest(v) for k, v in result["images"].items()}
    for key, service in result["services"].items():
        if not service.pop("revision"):
            raise ValueError("missing certificate/configuration revision")
        volumes = {v["name"]: v for v in service["volumes"]}
        mounts = {mount_key(m): m for m in service["mounts"]}
        if len(volumes) != len(service["volumes"]) or len(mounts) != len(service["mounts"]):
            raise ValueError("duplicate volume or mount")
        for vol in volumes.values():
            if host := vol.get("hostPath"):
                path = Path(host["path"])
                if (
                    host["type"] != "Directory"
                    or not path.is_absolute()
                    or ".." in path.parts
                    or path == Path("/")
                ):
                    raise ValueError("unsafe restored volume")
                host["path"] = "<volume>"
        if original and key == "api":
            prior = {mount_key(m) for m in original["services"][key]["mounts"]}
            for extra in set(mounts) - prior:
                if (
                    mounts[extra].get("readOnly") is not True
                    or mounts[extra]["mountPath"] != "/restored"
                    or any(extra[1:])
                    or "hostPath" not in volumes[extra[0]]
                ):
                    raise ValueError("unexpected restored mount")
                del volumes[extra[0]], mounts[extra]
        for mount in mounts.values():
            path = Path(mount["mountPath"])
            if not path.is_absolute() or ".." in path.parts or path == Path("/"):
                raise ValueError("unsafe restored mount point")
            if "hostPath" in volumes[mount["name"]]:
                mount["mountPath"] = "<mount>"
        service.update(volumes=volumes, mounts=mounts)
    return result


def release(index, slot, observation, template, *, rollback_pin=None):
    if observation["schema"] != "restored-release/1" or observation["slot"] != slot:
        raise ValueError("unexpected release observation")
    pointer = "active" if slot == "restarted" else slot
    release = index["releases"][index["state"][pointer]]["body"]
    expected = release["values"]
    actual = observation["values"]
    original = normalized(expected)
    previous = sources.release_trial(index, pointer)
    if previous:
        from tools.recovery.restore import relocated

        if not template:
            raise ValueError("missing target execution template")
        workers = {k: v for k, v in actual["images"].items() if k.startswith("worker-")}
        target = template
        if pointer == "rollback":
            active = sources.release_trial(index, "active")
            current = roles(template)
            moves = {ref: current[k] for k, ref in roles(active).items()}
            for role, ref in roles(previous).items():
                image = workers.get(role)
                if not image or moves.setdefault(ref, image) != image:
                    raise ValueError("inconsistent rollback image mapping")
            target = relocated(previous, template, moves)
            if index.get("rollback_trial") and target.digest() != rollback_pin:
                raise ValueError("rollback differs from the restored template")
        if workers != roles(target):
            raise ValueError("worker images differ from the target template")
        original["runtime"]["template"] = target.digest()
    if original != normalized(actual, original=expected):
        raise ValueError("runtime or component differs from archived release")
    pods = observation["pods"]
    if {p["component"] for p in pods} != set(expected["services"]) or len(pods) != len(
        expected["services"]
    ):
        raise ValueError("incomplete restored release")
    for pod in pods:
        key = pod["component"]
        role = "web" if key == "web" else "control"
        image = actual["images"][role]
        if (
            key in ("api", "scheduler")
            and (index.get("rollback_trial") or "trial_sha256" in pod)
            and pod.get("trial_sha256") != actual["runtime"]["template"]
        ):
            raise ValueError("missing or changed mounted trial observation")
        build = index["releases"][release["builds"][role]]["body"]
        pin = re.search(r"sha256:([0-9a-f]{64})$", pod["image_id"])
        if (
            not pin
            or pin[1] not in (manifest(image), build["config"].removeprefix("sha256:"))
            or pod["image"] != image
            or pod["revision"] != actual["services"][key]["revision"]
            or not pod["uid"]
            or template
            and pod["namespace"] != template.inputs.namespace
        ):
            raise ValueError("live Pod or image ID not bound to release")
    return {p["component"]: p["uid"] for p in pods}


def run_proof(db, project, run, store):
    with db.transaction():
        if snapshot(db, project, run.run_id) != run:
            raise ValueError("API and restored database disagree")
        jobs = db.execute(
            """SELECT attempt,job_uid,pod_uid,phase,device,released::text,
            expected,details FROM native_jobs WHERE project=%s AND run_id=%s AND NOT preparation
            ORDER BY started""",
            (project, run.run_id),
        ).fetchall()
        if db.execute(
            "SELECT 1 FROM instances WHERE project=%s AND run_id=%s", (project, run.run_id)
        ).fetchone():
            raise ValueError("execution authorization still active")
    for result in run.results:
        members = Manifest.from_batch(result.batch)
        for i, item in enumerate(members.members):
            key = object_key(project, result.version.version_id, members.digest(), i)
            if not store.read(key, item):
                raise ValueError("missing result after restart")
    summaries = []
    for row in jobs:
        details = row.pop("details")
        spec = row.pop("expected")["spec"]["template"]
        images = {c["name"]: c["image"] for c in spec["spec"]["containers"]}
        summaries.append(
            dict(
                row,
                images=images,
                claim=details.get("claim"),
                events={
                    role: sorted({e["event"] for e in details.get(role, [])}) for role in images
                },
            )
        )
    return summaries


def validate_run(index, run, project, jobs, gpu):
    binding = run.request.config
    released = {v["version_id"] for v in index["business"]["batches"] if v["project"] == project}
    if (
        run.state != "completed"
        or not run.results
        or run.config_sha256 != binding.digest()
        or bool(run.request.requirements.gpus) != gpu
        or any(r["project"] == project and r["id"] == run.run_id for r in index["business"]["runs"])
    ):
        raise ValueError("no new completed exercise result")
    if not gpu and (
        len(jobs) != 1 or len(run.results) != 1 or len(run.results[0].batch.results) != 1
    ):
        raise ValueError("expected exactly one CPU execution and result")
    roles = {p.role: p.image_sha256 for p in binding.participants}
    archived = {manifest(g["image"]) for g in index["groups"] if g["type"] == "image"}
    if not set(roles.values()) <= archived:
        raise ValueError("run depends on an unarchived image")
    by_attempt = {j["attempt"]: j for j in jobs}
    if any(len({j[k] for j in jobs}) != len(jobs) for k in ("job_uid", "pod_uid")):
        raise ValueError("non-unique Job or Pod identity")
    if len(by_attempt) != len(jobs) or {r.batch.binding.attempt_id for r in run.results} != set(
        by_attempt
    ):
        raise ValueError("execution and result sets differ")
    for i, result in enumerate(run.results):
        batch = result.batch
        job = by_attempt[batch.binding.attempt_id]
        if (
            job["phase"] != "succeeded"
            or not job["released"]
            or job["device"] != gpu
            or not job["job_uid"]
            or not job["pod_uid"]
            or job["pod_uid"] != batch.binding.pod_uid
            or {k: manifest(v) for k, v in job["images"].items()} != roles
            or batch.binding.project_id != project
            or batch.binding.run_id != run.run_id
            or batch.binding.config_sha256 != run.config_sha256
            or result.version.version_id in released
            or result.sha256 != batch.digest()
            or batch.batch_index != i
            or result.attachment_state != "ready"
            or Manifest.from_batch(batch).version(result.version.version_id) != result.version
        ):
            raise ValueError("task identity, release, result or image mismatch")
        if gpu and (
            not job["claim"]
            or not {"first-action", "episode"} <= set(job["events"]["benchmark"])
            or "forward" not in job["events"]["policy"]
        ):
            raise ValueError("missing claimed device or closed-loop observations")
    if [r.work_id for part in run.results for r in part.batch.results] != [
        w.work_id for w in binding.work
    ]:
        raise ValueError("incomplete or repeated work")


def evaluate(index, root, project, template, *, db=None, store=None, prior=None, rollback_pin=None):
    evidence = []

    def artifact(path):
        item = Member.measure(root, path)
        if not item.size:
            raise ValueError("empty recovery evidence")
        evidence.append(item.model_dump())
        return (root / path).read_bytes()

    if index["scope"] != "site" or index.get("unarchived_images"):
        raise ValueError("only a complete site point can be accepted")
    if template:
        if index["trial"]["inputs"]["namespace"] == template.inputs.namespace:
            raise ValueError("exercise must use a separate namespace")
        original = Trial.model_validate_json(encode(index["trial"]))
        from tools.recovery.restore import compatible

        compatible(original, template)
    elif index["trial"]:
        raise ValueError("missing execution template")
    locations = {}

    def observed(slot):
        row = json.loads(artifact(slot + ".json"))
        if index.get("rollback_trial"):
            services = row["values"]["services"]
            if not {"api", "scheduler"} <= services.keys():
                raise ValueError("missing application configuration observation")
            locations[slot] = {
                config_dir(services[k]["mounts"], services[k]["volumes"])
                for k in ("api", "scheduler")
            }
        return release(index, slot, row, template, rollback_pin=rollback_pin)

    active = observed("active")
    restarted = observed("restarted")
    if not {"api", "scheduler"} <= set(active) or any(
        active[k] == restarted[k] for k in ("api", "scheduler")
    ):
        raise ValueError("missing independent API and scheduler restart")
    if index["state"]["rollback"]:
        rollback = observed("rollback")
        if locations and locations["rollback"] & (locations["active"] | locations["restarted"]):
            raise ValueError("rollback requires independent configuration directories")
        if (
            active == rollback
            or restarted == rollback
            or (
                locations
                and any(rollback[k] in (active[k], restarted[k]) for k in ("api", "scheduler"))
            )
        ):
            raise ValueError("no independent rollback observation")
    if len(artifact("readback.log").strip()) < 16:
        raise ValueError("missing original readback evidence")
    cases = rehearsal.validate(json.loads(artifact("rehearsal.json")))
    cpu = Run.model_validate_json(artifact("cpu-before.json"))
    if Run.model_validate_json(artifact("cpu-after.json")) != cpu:
        raise ValueError("CPU result changed across the restart")
    tasks = {"cpu": cpu}
    if template:
        tasks["gpu"] = Run.model_validate_json(artifact("gpu.json"))
    jobs = {}
    for role, run in tasks.items():
        jobs[role] = run_proof(db, project, run, store) if db else prior[role]
        validate_run(index, run, project, jobs[role], role == "gpu")
    return dict(files=evidence, cases=cases, jobs=jobs)


def exercised_templates(index, output, rollback_pin):
    if index.get("rollback_trial"):
        if not rollback_pin or read_trial(output / "rollback-trial.json").digest() != rollback_pin:
            raise ValueError("missing or changed exercised rollback template")
    elif rollback_pin is not None:
        raise ValueError("unexpected exercised rollback template")
    return read_trial(output / "trial.json") if index["trial"] else None


def witness(config, point, expected, root, project):
    records = Records(config["records"])
    root = directory(root, private=True)
    with (
        exclusive(records),
        records.exclusive(reclaim=True) as state,
        postgres.connect() as db,
        Vault(config).lease() as vault,
    ):
        fence = db.execute(
            "SELECT origin::text FROM recovery_state WHERE hold IS NULL AND operation IS NULL"
        ).fetchone()
        exercise = dict(state.get("exercise") or {})
        rollback_pin = (
            checksum(exercise.pop("rollback_pin")) if "rollback_pin" in exercise else None
        )
        if (
            not fence
            or exercise != {"point": point, "sha256": expected, "origin": fence["origin"]}
            or config.get("isolated") is not True
        ):
            raise ValueError("exercise the independent target first")
        index = vault.active(point, expected)
        vault.check(index)
        template = exercised_templates(index, Path(config["output"]), rollback_pin)
        origin = fence["origin"]
        if origin == index["database"]["boundary"]["origin"]:
            raise ValueError("source database is not an exercise target")
        if (
            template
            and not db.execute(
                "SELECT 1 FROM active_bindings WHERE project=%s AND template=%s",
                (project, template.digest()),
            ).fetchone()
        ):
            raise ValueError("exercise has an unverified active template")
        result = evaluate(
            index,
            root,
            project,
            template,
            db=db,
            store=sources.objects(config["s3"]),
            rollback_pin=rollback_pin,
        )
        report = dict(
            schema="recovery-witness/1",
            point=point,
            sha256=expected,
            target=config["site"],
            origin=origin,
            project=project,
            at=now(),
            template=template.model_dump(mode="json") if template else None,
            rollback_pin=rollback_pin,
            evidence=result,
        )
        return dict(point=point, receipt=record(root / "witness.json", report))


def accept(config, point, expected, root, receipt, approver):
    root = directory(root, private=True)
    raw = Member.measure(root, "witness.json")
    if raw.sha256 != checksum(receipt):
        raise ValueError("unapproved witness")
    proof = json.loads(raw.verify(root).read_bytes())
    records = Records(config["records"])
    with (
        exclusive(records),
        records.exclusive(reclaim=True) as state,
        postgres.connect() as db,
        (source := Source(config, records, db)).vault.lease() as vault,
    ):
        source.idle(state)
        source.receipt(point, expected)
        index = vault.active(point, expected)
        source.check(index)
        vault.check(index)
        if (
            proof["schema"] != "recovery-witness/1"
            or proof["point"] != point
            or proof["sha256"] != expected
            or proof["target"] == name(config["site"])
            or index["site"] != config["site"]
            or proof["origin"] == index["database"]["boundary"]["origin"]
        ):
            raise ValueError("witness is not bound to this archive")
        template = (
            Trial.model_validate_json(encode(proof["template"])) if proof["template"] else None
        )
        result = evaluate(
            index,
            root,
            proof["project"],
            template,
            prior=proof["evidence"]["jobs"],
            rollback_pin=proof.get("rollback_pin"),
        )
        if result != proof["evidence"]:
            raise ValueError("changed exercise evidence")
        approved = dict(point=point, sha256=expected, receipt=receipt, approver=approver, at=now())
        with db.transaction():
            if not db.execute(
                """SELECT 1 FROM project_members WHERE project=%s
                AND subject=%s AND access='owner' FOR SHARE""",
                (proof["project"], approver),
            ).fetchone():
                raise ValueError("project owner approval required")
            if not db.execute(
                """UPDATE recovery_state SET verified_point=%s
                WHERE origin::text=%s AND hold IS NULL AND operation IS NULL""",
                (point, index["database"]["boundary"]["origin"]),
            ).rowcount:
                raise ValueError("cannot attest another origin or a busy site")
            for side in vault.sides:
                save(vault.folder(side, point) / ("accepted-" + receipt + ".json"), approved)
        return approved
