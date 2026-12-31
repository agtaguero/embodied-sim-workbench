"""Export an explicit Git revision. Bake consumes only a role's selected files."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from workbench.storage.capacity import Full, digest, natural

SHA = re.compile(r"sha256:[0-9a-f]{64}")
BAKE = "deploy/images/roles.hcl"
RECIPE = "deploy/images/Dockerfile.role"


def migrations(directory):
    return [
        sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("[0-9][0-9][0-9].sql"))
    ]


def command(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, **kwargs).stdout


def git_environment():
    # The mounted repository is the only source. Ignore ambient worktree, object
    # database and replacement settings, and never fetch a missing object.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    return env


def git(*args):
    return command("git", *args, env=git_environment())


def export(revision, directory):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("expected a full Git commit")
    if git("rev-parse", revision + "^{commit}").decode().strip() != revision:
        raise ValueError("commit mismatch")
    files = git(
        "ls-tree",
        "--full-tree",
        "-rz",
        revision,
        "--",
        "apps",
        "workers",
        "contracts",
        "src",
        "deploy",
    )
    directory.mkdir(mode=0o700)
    for record in files.split(b"\0"):
        if not record:
            continue
        meta, name = record.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        if (
            kind != "blob"
            or mode not in ("100755", "100644")
            or Path(name).is_absolute()
            or ".." in Path(name).parts
        ):
            raise ValueError("unexpected source entry")
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("cat-file", "blob", oid))
        target.chmod(int(mode, 8) & 0o777)


def paths(tree, patterns):
    for name in patterns:
        source = tree / name
        if not source.is_relative_to(tree) or ".." in source.parts or not source.exists():
            raise ValueError("missing or unsafe role input")
        if source.is_file():
            yield name
        else:
            for file in source.rglob("*"):
                if file.is_file() and file.suffix in (".py", ".sql"):
                    yield file.relative_to(tree).as_posix()


def inputs(tree, role, patterns, base, versions):
    files = set(paths(tree, patterns)) | {BAKE, RECIPE}
    if role == "web":
        files.update(
            p.relative_to(tree).as_posix() for p in (tree / "apps/web").iterdir() if p.is_file()
        )
        files.add("deploy/images/web.sh")
    return digest(
        {
            "role": role,
            **({"control_access": "nonroot/1"} if role in ("control", "web") else {}),
            "runtime": base,
            "tools": versions,
            "files": {name: sha256((tree / name).read_bytes()).hexdigest() for name in files},
        }
    )


def verify_inputs(tree, bases, store, builds):
    """Previously built roles may come from older commits with identical effective inputs."""
    if not builds or builds.keys() != bases.keys():
        raise ValueError("target set differs")
    patterns = json.loads((tree / "deploy/images/roles.json").read_bytes())
    for role, key in builds.items():
        row = store.read("BuildResult", key)
        expected = inputs(tree, role, patterns[role], bases[role], row["tools"])
        if row["target"] != role or row["inputs"] != expected or row["platform"] != "linux/amd64":
            raise ValueError("build does not match selected revision or base: " + role)


def scope(changes, settings=()):
    tests = {"software"}
    for role in changes:
        tests.update(
            {
                "web": {"browser"},
                "control": {"api", "migration", "scheduler", "cpu", "gpu"},
                "worker-data": {"cpu", "prepare", "readback"},
                "worker-sim-libero": {"gpu", "simulation", "browser", "readback"},
                "worker-sim-robotwin": {"gpu", "simulation", "readback"},
                "worker-sim-robodojo": {"gpu", "simulation", "readback"},
                "worker-sim-robocasa": {"gpu", "simulation", "readback"},
                "worker-policy-pi05": {"gpu", "policy", "readback"},
            }[role]
        )
    if settings:
        tests.add("render")
        if set(settings) - {"web"}:
            tests.update(("gpu", "policy", "simulation", "memory"))
    return sorted(tests)


class Registry:
    """Skopeo only. The trusted caller supplies separate registry credentials and trust."""

    def __init__(self, config, *, readback=None, capacity=None):
        self.config = config
        self.readback = readback
        self.capacity = capacity

    def run(self, *args):
        return command(self.config["skopeo"], "--policy", self.config["policy"], *args)

    def flags(self, side, prefix=""):
        row = self.config[side]
        return ["--" + prefix + "authfile", row["auth"], "--" + prefix + "cert-dir", row["cert"]]

    def inspect(self, side, ref, config):
        if not ref.startswith(self.config[side]["host"] + "/"):
            raise ValueError("wrong registry")
        raw = self.run("inspect", "--raw", *self.flags(side), "docker://" + ref)
        data = json.loads(raw)
        actual = "sha256:" + sha256(raw).hexdigest()
        if (
            not data.get("layers")
            or data["config"]["digest"] != config
            or "@" in ref
            and ref.split("@")[1] != actual
        ):
            raise ValueError("registry manifest or configuration differs from build")
        if self.readback and side == "site":
            # Skopeo reads one complete image at a time. Its compressed blobs alone
            # must fit the release peak declared for the destination filesystem.
            descriptors = [data["config"], *data["layers"]]
            if not all(SHA.fullmatch(d["digest"]) and natural(d["size"]) for d in descriptors):
                raise ValueError("unexpected descriptor")
            if self.capacity is not None:
                device = Path(self.readback).stat().st_dev
                budget = sum(
                    natural(size)
                    for key, size in self.capacity["release"].items()
                    if self.capacity["volumes"][key]["identity"][0] == device
                )
                if budget < sum(d["size"] for d in descriptors):
                    raise Full("image exceeds release readback budget")
            with TemporaryDirectory(dir=self.readback) as out:
                self.run("copy", *self.flags(side, "src-"), "docker://" + ref, "dir:" + out)
                for d in descriptors:
                    expected = d["digest"][7:]
                    with (Path(out) / expected).open("rb") as stream:
                        checksum = sha256()
                        while chunk := stream.read(1024 * 1024):
                            checksum.update(chunk)
                        if stream.tell() != d["size"] or checksum.hexdigest() != expected:
                            raise ValueError("incomplete or corrupt layer readback")
        return actual

    def upload(self, role, key, archive, config):
        repo = self.config["candidate"]["host"] + "/" + role
        tag = repo + ":" + key
        self.run(
            "copy",
            *self.flags("candidate", "dest-"),
            "docker-archive:" + str(archive),
            "docker://" + tag,
        )
        manifest = self.inspect("candidate", tag, config)
        return repo + "@" + manifest

    def promote(self, build, existing):
        name = build["target"]
        ref = build["image"]
        manifest = ref.split("@")[1]
        repo = self.config["site"]["host"] + "/" + name
        target = repo + "@" + manifest
        if existing != target:
            self.inspect("candidate", ref, build["config"])
            self.run(
                "copy",
                *self.flags("candidate", "src-"),
                *self.flags("site", "dest-"),
                "docker://" + ref,
                "docker://" + repo + ":" + manifest[7:],
            )
        self.inspect("site", target, build["config"])
        return target


def bake(tree, role, patterns, base, key, registry, work):
    start = time.monotonic()
    actual = (
        command("docker", "image", "inspect", base["image"], "--format", "{{.Id}}").decode().strip()
    )
    if not SHA.fullmatch(actual) or actual != base["config"]:
        raise ValueError("base configuration differs from lock")
    payload = work / "files"
    for name in paths(tree, patterns):
        out = payload / "code" / name
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tree / name, out)
        out.chmod(0o644)
    if role == "web":
        subprocess.run(
            ["bash", "deploy/images/web.sh"],
            cwd=tree,
            check=True,
            stdout=sys.stderr,
            env={**os.environ, "WEB_DIST": str(payload / "dist")},
        )
    # The caller may use umask 077. BuildKit copies these directories as root.
    # The control and gateway processes run under the configured non-root UID.
    for entry in payload.rglob("*"):
        if entry.is_symlink():
            raise ValueError("unexpected symlink in role payload")
        if entry.is_dir():
            entry.chmod(0o755 if role in ("control", "web") else 0o700)
        else:
            entry.chmod(0o644)
    archive = work / "candidate.tar"
    metadata = work / "metadata.json"
    subprocess.run(
        [
            "docker",
            "buildx",
            "bake",
            "--file",
            BAKE,
            "--metadata-file",
            str(metadata),
            "--set",
            "role.output=type=docker",
            "--set",
            "role.tags="
            + registry.config.get("local_prefix", "localhost/workbench")
            + "/"
            + role
            + ":"
            + key,
            "--progress=plain",
            "--provenance=false",
            "--sbom=false",
            "role",
        ],
        cwd=tree,
        check=True,
        stdout=sys.stderr,
        env={
            **os.environ,
            "ROLE": role,
            "RUNTIME": base["image"],
            "PAYLOAD": str(payload),
            "EXPORT": str(archive),
        },
    )
    cfg = json.loads(metadata.read_bytes())["role"]["containerimage.config.digest"]
    subprocess.run(["docker", "image", "save", "--output", str(archive), cfg], check=True)
    image = registry.upload(role, key, archive, cfg)
    return dict(
        target=role,
        inputs=key,
        platform="linux/amd64",
        config=cfg,
        image=image,
        seconds=round(time.monotonic() - start, 3),
        export_bytes=archive.stat().st_size,
    )


def tool_versions(config):
    return {
        "buildx": command("docker", "buildx", "version").decode().strip(),
        "engine": command("docker", "version", "--format", "{{.Server.Version}}").decode().strip(),
        "skopeo": command(config["registry"]["skopeo"], "--version").decode().strip(),
    }


def build(tree, revision, config, store, previous, registry):
    patterns = json.loads((tree / "deploy/images/roles.json").read_bytes())
    versions = tool_versions(config)
    if not 0 < len(config["bases"]) <= 8:
        raise ValueError("invalid target count")
    results = {}
    for role, base in config["bases"].items():
        key = inputs(tree, role, patterns[role], base, versions)
        if role in previous:
            prior = store.read("BuildResult", previous[role])
            if prior["inputs"] == key and prior["target"] == role:
                registry.inspect("candidate", prior["image"], prior["config"])
                results[role] = previous[role]
                continue
        with TemporaryDirectory(dir=tree) as tmp:
            row = bake(tree, role, patterns[role], base, key, registry, Path(tmp))
            results[role] = store.record("BuildResult", dict(row, source=revision, tools=versions))
    return results
