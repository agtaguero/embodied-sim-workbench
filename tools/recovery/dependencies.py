"""Offline dependencies: immutable Git refs, selected Release records and OCI closures."""

import json
import os
import subprocess

from contracts.artifacts import Member
from tools.recovery.media import checksum, directory, read


def git_bundle(config, vault, folder):
    root = directory(config["repository"])
    if vault.opposite(root) != "hdd":
        raise ValueError("expected source on the NVMe disk")
    path = folder / "source.bundle"

    def git(*args):
        return (
            subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)
            .stdout.decode()
            .strip()
        )

    commit = git("rev-parse", "HEAD")
    git("bundle", "create", path, "--all")
    git("bundle", "verify", path)
    heads = {
        line.split(" ", 1)[1]: line.split(" ", 1)[0]
        for line in git("bundle", "list-heads", path).splitlines()
    }
    if heads.get("HEAD") != commit:
        raise ValueError("source changed during bundle creation")
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    return dict(commit=commit, refs=heads, dump=Member.measure(folder, path.name).model_dump())


def restore_git(folder, meta, output):
    path = Member.model_validate(meta["dump"]).verify(folder)
    dest = output / "source.git"
    subprocess.run(["git", "clone", "--mirror", path, dest], check=True, capture_output=True)
    actual = subprocess.run(
        ["git", "-C", dest, "show-ref"], check=True, stdout=subprocess.PIPE
    ).stdout.decode()
    refs = {line.split(" ", 1)[1]: line.split(" ", 1)[0] for line in actual.splitlines()}
    required = {name: sha for name, sha in meta["refs"].items() if name.startswith("refs/")}
    if any(refs.get(name) != value for name, value in required.items()):
        raise ValueError("Git bundle reference mismatch")
    subprocess.run(["git", "-C", dest, "cat-file", "-e", meta["commit"] + "^{commit}"], check=True)


def declarations(records, state):
    """Follow current pointers only. Do not traverse a Qualification's historical baseline."""
    result = {}
    images = set()
    for slot in ("active", "rollback"):
        if not (ref := state.get(slot)):
            continue
        release = records.read("Release", ref)
        result[ref] = dict(kind="Release", body=release)
        values = release["values"]
        proof = values["qualification"]
        qualification = records.read("Qualification", proof)
        if (
            qualification["builds"] != release["builds"]
            or release["builds"].keys() != values["images"].keys()
        ):
            raise ValueError("release qualification mismatch")
        result[proof] = dict(kind="Qualification", body=qualification)
        for role, key in release["builds"].items():
            build = records.read("BuildResult", key)
            image = values["images"][role]
            if (
                build["target"] != role
                or build["image"] != qualification["images"][role]
                or image.split("@")[-1] != build["image"].split("@")[-1]
            ):
                raise ValueError("unverified release image")
            result[key] = dict(kind="BuildResult", body=build)
            images.add(image)
    tools = state.get("tools") or {}
    images.update(tools[k] for k in ("current", "previous") if tools.get(k))
    return result, images


def image(layout, ref, *, expected_config=None):
    """Never trust the presence of an index alone. Cover each referenced layer."""
    layout = directory(layout)
    repo, at, pin = ref.partition("@sha256:")
    if not at or not repo:
        raise ValueError("expected an image pinned by digest")
    checksum(pin)
    configs = set()
    files = {path: Member.measure(layout, path) for path in ("oci-layout", "index.json")}
    if json.loads((layout / "oci-layout").read_bytes())["imageLayoutVersion"] != "1.0.0":
        raise ValueError("unsupported OCI layout")
    index = json.loads((layout / "index.json").read_bytes())
    if index.get("schemaVersion") != 2 or [m["digest"] for m in index["manifests"]] != [
        "sha256:" + pin
    ]:
        raise ValueError("expected exactly the pinned OCI manifest or index")

    def add(entry, manifest):
        algorithm, _, value = entry["digest"].partition(":")
        if algorithm != "sha256" or entry.get("urls"):
            raise ValueError("missing independent OCI layer")
        item = Member(path="blobs/sha256/" + checksum(value), size=entry["size"], sha256=value)
        if files.setdefault(item.path, item) != item:
            raise ValueError("OCI length conflict")
        path = layout / item.path
        if not path.is_file() or path.resolve() != path or path.stat().st_size != item.size:
            raise ValueError("missing OCI layer")
        if manifest:
            read(path, item)
            payload = json.loads(path.read_bytes())
            if payload.get("schemaVersion") != 2:
                raise ValueError("unsupported OCI manifest")
            if payload.get("manifests"):
                for child in payload["manifests"]:
                    add(child, True)
            else:
                configs.add(payload["config"]["digest"])
                add(payload["config"], False)
                for layer in payload["layers"]:
                    add(layer, False)

    add(index["manifests"][0], True)
    if expected_config and expected_config not in configs:
        raise ValueError("image config differs from release")
    return [files[k] for k in sorted(files)]
