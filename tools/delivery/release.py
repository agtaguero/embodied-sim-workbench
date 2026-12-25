"""Manual, site-locked install, promotion and rollback of an entire verified combination."""

import json
import os
import subprocess

from tools.delivery.build import SHA, command, scope
from workbench.storage.capacity import digest, load, save


def chart_snapshot(directory):
    return {
        str(f.relative_to(directory)): f.read_text() for f in directory.rglob("*") if f.is_file()
    }


def settings(config, tree):
    return dict(
        site=config["site"],
        namespace=config["namespace"],
        name=config["name"],
        chart=chart_snapshot(tree / "deploy/chart"),
        runtime=config["runtime"],
        services=config["services"],
        compatible=config.get("compatible") is True,
    )


def changes(previous, builds, target):
    prior = previous or {"builds": {}, "target": {}}
    roles = {
        k for k in set(prior["builds"]) | set(builds) if prior["builds"].get(k) != builds.get(k)
    }
    fields = {k for k in target if target[k] != prior["target"].get(k)}
    if set(builds) == {"web"} and fields:
        fields = {"web"}
    return roles, fields


def required_checks(previous, builds, target):
    tests = scope(*changes(previous, builds, target))
    if target.get("compatible") is True:
        tests.append("compatibility")
    return tests


def check_retention(images, bindings, exceptions=()):
    if not 0 < len(images) <= 8:
        raise ValueError("target count")
    retained = {}
    for group in [images, *bindings]:
        for role, ref in group.items():
            repository, _, manifest = ref.partition("@")
            if not repository or not SHA.fullmatch(manifest):
                raise ValueError("expected pinned manifest")
            retained.setdefault(role, set()).add(manifest)
    if len(retained) > 8:
        raise ValueError("target count including retained targets")
    for role, versions in retained.items():
        if len(versions) > 3 and role not in exceptions:
            raise ValueError("retained bindings exceed quota: " + role)
    return retained


def qualify(store, builds, target, checks, runner):
    state = load(store.pointer)
    if state["pending"]:
        raise RuntimeError("pending site operation")
    prior = store.read("Release", state["active"]) if state["active"] else None
    images = {role: store.read("BuildResult", key)["image"] for role, key in builds.items()}
    evidence = {}
    for test in required_checks(prior, builds, target):
        argv = checks[test]
        result = runner(argv, images, target)
        if result.get("passed") is not True or not result.get("evidence"):
            raise ValueError("missing or failing evidence for " + test)
        evidence[test] = dict(command=argv, result=result)
    return store.record(
        "Qualification",
        dict(
            baseline=state["active"],
            builds=builds,
            target=digest(target),
            checks=evidence,
            images=images,
        ),
    )


class Helm:
    def __init__(self, config, tree):
        self.cmd = (config["helm"], "--namespace", config["namespace"])
        self.name = config["name"]
        self.chart = tree / "deploy/chart"
        self.config = config

    def apply(self, values):
        command(
            *self.cmd,
            "upgrade",
            "--install",
            self.name,
            str(self.chart),
            "-f",
            "-",
            "--wait=legacy",
            "--timeout",
            "3m",
            input=json.dumps(values).encode(),
        )

    def rollback(self, revision):
        command(*self.cmd, "rollback", self.name, str(revision), "--wait=legacy", "--timeout", "3m")

    def live(self):
        rows = json.loads(command(*self.cmd, "list", "--max", "0", "--output", "json"))
        row = next((r for r in rows if r["name"] == self.name), None)
        if not row:
            return None, None
        if row["status"] != "deployed":
            raise RuntimeError("Helm state unknown")
        return int(row["revision"]), json.loads(
            command(*self.cmd, "get", "values", self.name, "-o", "json")
        )

    def verify(self, values):
        revision, actual = self.live()
        if not revision or values != actual:
            raise RuntimeError("actual revision or bindings differ")
        report = run_check(self.config["probe"], values["images"], values["runtime"])
        if report.get("passed") is not True or not report.get("evidence"):
            raise RuntimeError("live smoke test failed")
        return revision, report


def run_check(argv, images, target):
    # Site-owned argv only. No shell strings from a candidate or uploaded input.
    if not isinstance(argv, list) or not argv:
        raise ValueError("missing trusted check")
    return json.loads(
        command(
            *argv,
            env={**os.environ, "WB_IMAGES": json.dumps(images), "WB_TARGET": json.dumps(target)},
        )
    )


def release(store, registry, platform, qualification, target, bindings, *, maintenance=None):
    with store.exclusive() as state:
        proof = store.read("Qualification", qualification)
        if proof["baseline"] != state["active"] or proof["target"] != digest(target):
            raise ValueError("stale baseline or different configuration")
        current = store.read("Release", state["active"]) if state["active"] else None
        revision, live = platform.live()
        if current:
            if (revision, live) != (current["revision"], current["values"]):
                raise ValueError("site drift")
            # The rollback for this operation is the actual pre-upgrade release.
            for role, image in live["images"].items():
                row = store.read("BuildResult", current["builds"][role])
                registry.inspect("site", image, row["config"])
        elif revision is not None:
            raise ValueError("installation already exists")
        roles, fields = changes(current, proof["builds"], target)
        if not roles and not fields:
            return state["active"]
        if not set(required_checks(current, proof["builds"], target)).issubset(proof["checks"]):
            raise ValueError("incomplete qualification")
        old = live["images"] if live else {}
        previous = (
            store.read("Release", state["rollback"])["values"]["images"]
            if state["rollback"]
            else {}
        )
        check_retention(proof["images"], [old, previous, *bindings()])
        builds = {role: store.read("BuildResult", key) for role, key in proof["builds"].items()}
        if any(
            b["target"] != role or b["image"] != proof["images"][role] for role, b in builds.items()
        ):
            raise ValueError("different builds")

        def step(name):
            state["pending"] = dict(
                phase=name, baseline=state["active"], qualification=qualification
            )
            save(store.pointer, state)

        def finish():
            if maintenance:
                step("reopen")
                maintenance("open")
            state["pending"] = None
            save(store.pointer, state)

        step("copy")
        images = {role: registry.promote(row, old.get(role)) for role, row in builds.items()}
        values = dict(
            images=images,
            qualification=qualification,
            runtime=target["runtime"],
            services=target["services"],
        )
        if maintenance:
            step("drain")
            maintenance("closed")
        step("apply")
        try:
            platform.apply(values)
            new_revision, report = platform.verify(values)
        except (RuntimeError, subprocess.CalledProcessError, ValueError):
            if current is None:
                raise
            step("rollback")
            platform.rollback(revision)
            new_revision, report = platform.verify(live)
            restored = store.record(
                "Release",
                dict(current, revision=new_revision, report=report, restored_from=state["active"]),
            )
            state["active"] = restored
            finish()
            raise
        key = store.record(
            "Release",
            dict(
                builds=proof["builds"],
                target=target,
                values=values,
                revision=new_revision,
                report=report,
            ),
        )
        state.update(active=key, rollback=state["active"])
        finish()
        return key


def reconcile_copy(store, platform):
    """No migration or application change has started. Recheck live state before retry."""
    with store.exclusive(reconcile=True) as state:
        pending = state["pending"]
        if not pending or pending["phase"] != "copy" or pending["baseline"] != state["active"]:
            raise RuntimeError("manual recovery required")
        expected = (None, None)
        if state["active"]:
            old = store.read("Release", state["active"])
            expected = (old["revision"], old["values"])
        if platform.live() != expected:
            raise RuntimeError("site drift during copy")
        state["pending"] = None
        save(store.pointer, state)
