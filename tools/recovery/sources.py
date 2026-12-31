"""Resolve only approved catalog entries, pinned dependencies and committed final keys."""

import json
from collections import defaultdict
from pathlib import Path

import boto3
from botocore.config import Config

from contracts.api import CreateRun, External, Manifest, Upload
from contracts.api.evaluation import Selection
from contracts.api.trial import Trial
from tools.delivery.admission import roles
from tools.recovery import dependencies
from tools.recovery.media import directory, name, read
from workbench.benchmarks.evaluation import resolve
from workbench.execution.runs import inputs as run_inputs
from workbench.storage.capacity import digest, encode
from workbench.storage.content import Mismatch, ObjectLocation, read_catalog
from workbench.storage.objects import Objects, object_key


def objects(settings):
    key = json.loads(Path(settings["credentials"]).read_bytes())
    client = boto3.client(
        "s3",
        endpoint_url=settings["endpoint"],
        region_name="us-east-1",
        aws_access_key_id=key["accessKey"],
        aws_secret_access_key=key["secretKey"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=5,
            read_timeout=120,
            retries={"max_attempts": 1},
        ),
    )
    return Objects(None, client, **ObjectLocation.from_site(settings).model_dump())


def logical(group, number):
    return object_key(group["project"], group["version"], group["manifest"], number)


def template(config, key="trial"):
    if not config.get(key):
        return None
    path = Path(config[key])
    if key == "rollback_trial" and path.resolve() != path:
        raise ValueError("unsafe rollback template path")
    return Trial.model_validate_json(path.read_bytes())


def catalog(config):
    if not config.get("catalog"):
        return {}
    entries = {}
    rows, location = read_catalog(Path(config["catalog"]))
    if location and "s3" in config and location != ObjectLocation.from_site(config["s3"]):
        raise ValueError("catalog object location differs from site")
    for entry, item in rows.items():
        key = (name(item["project"]), name(item.get("library", "trial")), name(entry))
        entries[key] = (Path(item["root"]), Upload.model_validate_json(json.dumps(item["asset"])))
    return entries


def origin(config, entries, group):
    kind = group["type"]
    if kind == "catalog":
        key = group["project"], group["library"], group["name"]
        if key not in entries:
            raise ValueError("missing catalog binding for registered version: " + "/".join(key))
        root, asset = entries[key]
        if asset.kind != group["kind"] or asset.manifest.digest() != group["manifest"]:
            raise ValueError("catalog binding changed")
        return directory(root)
    if kind == "inputs":
        return directory(config["inputs"])
    if kind == "files":
        return directory(config["files"][group["name"]]["root"])
    if kind == "image":
        return directory(config["images"][group["image"]])
    raise ValueError("unknown source")


def check_profiles(site, business):
    """Installed choices must still name registered, readable, project-local versions."""
    if not site:
        return
    versions = {v["id"]: v for v in business["versions"] if v["project"] == site.inputs.project}

    def require(ref, kind, installation):
        row = versions.get(ref.version_id)
        if (
            not row
            or row["sha256"] != ref.sha256
            or row["kind"] != kind
            or row["state"] != "ready"
            or not row["available"]
        ):
            raise ValueError(f"missing or changed {installation} version")

    if site.recipe:
        require(site.recipe, "material", "CPU recipe")
    for request in (site.default, site.selected):
        for ref, kind in run_inputs(request):
            require(ref, kind, "base trial")
    for item in site.production:
        for ref, kind in run_inputs(item.request):
            require(ref, kind, "production")

    for profile in site.evaluations:
        materials = (
            profile.environment,
            profile.protocol,
            profile.policy.normalization,
            *profile.launches.values(),
        )
        for ref in materials:
            require(ref, "material", "evaluation")
        require(profile.policy.weights, "weights", "evaluation")

    # A queued GPU job can outlive its installed recipe. The dispatcher still
    # requires ready versions when resuming it, even if the user paused it.
    for row in business["runs"]:
        if row["project"] != site.inputs.project or row["state"] != "preparing":
            continue
        request = CreateRun.model_validate_json(row["request"])
        if request.requirements.gpus:
            for ref, kind in run_inputs(request):
                require(ref, kind, "queued")

    if not site.evaluations:
        return
    # Resolve only selections made against this exact template. Older completed
    # runs retain their submitted identities and may predate this installation.
    binding = site.digest()
    runs = {(r["project"], r["id"]): r for r in business["runs"]}
    groups = defaultdict(list)
    for link in business.get("evaluation_runs", ()):
        groups[link["project"], link["request_key"]].append(link)
    for row in business.get("evaluation_sets", ()):
        selection = Selection.model_validate_json(row["selection"])
        if selection.binding != binding:
            continue
        group = groups[row["project"], row["request_key"]]
        requests = [
            CreateRun.model_validate_json(runs[item["project"], item["run_id"]]["request"])
            for item in sorted(group, key=lambda r: r["ordinal"])
        ]
        if row["project"] != site.inputs.project or requests != resolve(site, selection):
            raise ValueError("installed selection and submitted runs differ")


def bundles(site):
    return (site.inputs, *(p.inputs for p in (*site.production, *site.evaluations)))


def release_trial(index, slot):
    """Bind each archived installation to its own Release, including worker roles."""
    if not (ref := index["state"].get(slot)):
        return None
    release = index["releases"][ref]["body"]
    values = release["values"]
    pin = values.get("runtime", {}).get("template")
    workers = {k: v for k, v in values["images"].items() if k.startswith("worker-")}
    raw = index["trial"]
    if slot == "rollback":
        if not pin and not workers and not index.get("rollback_trial"):
            return None
        raw = index.get("rollback_trial", raw)
    if not pin and not workers and not raw:
        return None
    site = Trial.model_validate_json(encode(raw)) if raw else None
    if (
        not site
        or not site.packaged
        or site.digest() != pin
        or not index["trial"]
        or site.inputs.project != index["trial"]["inputs"]["project"]
        or site.inputs.namespace != release.get("target", {}).get("namespace")
        or roles(site) != workers
    ):
        raise ValueError(f"missing or inconsistent {slot} release template")
    return site


def site_rollback(index):
    """Only a distinct rollback installation needs extra inputs and a second file."""
    if index["scope"] == "site":
        active = release_trial(index, "active")
        previous = release_trial(index, "rollback")
        if previous and previous != active:
            check_profiles(previous, index["business"])
            return previous
    return None


def installation_inputs(root, templates, required=None):
    """Expand a shared inventory once per material tree, including queued older bindings."""
    inputs = {}
    seen = set()
    for site in templates:
        for bundle in bundles(site):
            if required is not None:
                required.update(bundle.images.values())
            key = bundle.directory, bundle.files.digest(), bundle.inventory
            if key in seen:
                continue
            seen.add(key)
            for member in bundle.members(bundle.origin(root)):
                if bundle.directory:
                    member = member.model_copy(
                        update={"path": bundle.directory + "/" + member.path}
                    )
                if inputs.setdefault(member.path, member) != member:
                    raise ValueError("inconsistent pinned input paths")
    return inputs


def bind(config, vault, index, snapshots, required):
    entries = catalog(config)
    groups = index["groups"] = []
    versions = {(v["project"], v["id"]): v for v in index["business"]["versions"]}
    settings = config["s3"]
    if settings["stage"] == settings["final"]:
        raise ValueError("separate staging and final buckets required")
    volumes = config["capacity"]["volumes"]
    object_root = volumes[config.get("object_volume", "hdd")]["path"]
    object_backup = vault.opposite(Path(object_root))
    for item in index["business"]["coverage"]:
        project, version = name(item["project"]), name(item["id"])
        v = versions[project, version]
        manifest = Manifest.model_validate_json(v["manifest"])
        group = dict(
            project=project,
            version=version,
            mode=item["mode"],
            kind=v["kind"],
            manifest=manifest.digest(),
            members=manifest.model_dump(mode="json")["members"],
        )
        if v["external_entry"]:
            ext = External.model_validate_json(v["external_entry"])
            if ext.sha256 != v["sha256"]:
                raise ValueError("external version mismatch")
            group.update(type="catalog", library=ext.library, name=ext.entry)
            root = origin(config, entries, group)
            group["backup"] = vault.opposite(root / manifest.members[0].path)
        else:
            # The S3 and database volume mapping is part of the approved site configuration.
            group.update(
                type="object",
                bucket=settings["final"],
                prefix=settings.get("prefix", ""),
                backup=object_backup,
            )
        groups.append(group)
    if index["scope"] == "daily":
        return
    trial = template(config)
    active = {r["project"]: r["template"] for r in index["database"]["active"]}
    if trial and active.get(trial.inputs.project) != trial.digest():
        raise ValueError("trial is not the active template")
    if active and (not trial or set(active) != {trial.inputs.project}):
        raise ValueError("supply the active trial and material roots")
    index["trial"] = trial.model_dump(mode="json") if trial else None
    check_profiles(trial, index["business"])
    templates = list(snapshots)
    if index["scope"] == "site" and index["state"].get("rollback"):
        previous = template(config, "rollback_trial")
        if previous and previous != trial:
            index["rollback_trial"] = previous.model_dump(mode="json")
    if previous := site_rollback(index):
        templates.append(previous)
    if trial:
        # Report discontinued images before operators start rebuilding the database.
        pending = {i for t in templates for b in bundles(t) for i in b.images.values()}
        current = {i for b in bundles(trial) for i in b.images.values()}
        index["pending_images"] = sorted(pending - current)
        templates.append(trial)
    if templates:
        root = directory(config["inputs"])
        inputs = installation_inputs(root, templates, required)
        by_volume = {}
        for member in inputs.values():
            target = vault.opposite(root / member.path)
            by_volume.setdefault(target, []).append(member.model_dump())
        groups.extend(
            dict(type="inputs", backup=label, members=members)
            for label, members in by_volume.items()
        )
    for key, entry in config.get("files", {}).items():
        assets = Upload.model_validate_json(
            json.dumps(dict(kind="material", manifest=entry["manifest"]))
        )
        root = directory(entry["root"])
        label = vault.opposite(root / assets.manifest.members[0].path)
        groups.append(
            dict(
                type="files",
                name=name(key),
                backup=label,
                members=assets.manifest.model_dump(mode="json")["members"],
            )
        )
    selected = config.get("images", {})
    required.update(config.get("infrastructure_images", {}).values())
    if index["scope"] == "site":
        if not index["state"].get("active") or not index["state"].get("tools", {}).get("current"):
            raise ValueError("site recovery requires an active release and operations image")
        if (
            not {"installation", "cluster", "volumes", "network", "certificates"}
            <= config.get("files", {}).keys()
        ):
            raise ValueError("missing reconstruction dependencies")
        if not required.issubset(selected):
            raise ValueError("missing pinned image for startup, rollback or resumption")
        selected = {ref: selected[ref] for ref in sorted(required)}
    expected = {
        b["body"]["image"].split("@")[-1]: b["body"]["config"]
        for b in index["releases"].values()
        if b["kind"] == "BuildResult"
    }
    index["unarchived_images"] = sorted(required - set(selected))
    for ref, path in selected.items():
        members = dependencies.image(path, ref, expected_config=expected.get(ref.split("@")[-1]))
        groups.append(
            dict(
                type="image",
                image=ref,
                backup=vault.opposite(Path(path)),
                members=[m.model_dump() for m in members],
            )
        )


def reader(config, vault):
    entries = catalog(config)
    store = objects(config["s3"])
    roots = {}

    def fetch(group, number, member, stream):
        if group["type"] == "object":
            if store.final != group["bucket"] or store.prefix != group["prefix"]:
                raise ValueError("changed source bucket")
            if not store.read(logical(group, number), member, stream):
                raise Mismatch("missing committed object")
        else:
            if id(group) not in roots:
                roots[id(group)] = origin(config, entries, group)
            path = roots[id(group)] / member.path
            if vault and vault.opposite(path) != group["backup"]:
                raise ValueError("source and destination on same disk")
            read(path, member, stream)

    return fetch


def binding(config):
    """Changing an endpoint or root requires a fresh boundary. Credentials may rotate."""
    return digest({k: v for k, v in config.items() if k not in ("capacity", "max_age_seconds")})
