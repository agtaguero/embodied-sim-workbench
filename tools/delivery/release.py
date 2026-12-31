"""Validate an entire release against current evidence before entering the site transaction."""

import argparse
import json
import os
import re

from tools.delivery.build import SHA, command, migrations, scope
from tools.delivery.transaction import Rollout, require_live
from workbench.storage.capacity import digest, load


def chart_snapshot(directory):
    return {
        str(f.relative_to(directory)): f.read_text() for f in directory.rglob("*") if f.is_file()
    }


def admission_args(argv):
    """Find a direct Python module invocation, never a wrapper's arguments."""
    if not argv or not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)?)?", os.path.basename(argv[0])):
        return None
    args = iter(argv[1:])
    for arg in args:
        if arg == "--check-hash-based-pycs":
            next(args, None)
        elif not arg.startswith("-") or arg == "-" or arg.startswith("--"):
            break
        elif option := re.fullmatch(r"-[^cmWX]*([cmWX])(.*)", arg):
            # Python accepts grouped switches and both separate and attached
            # operands. -W and -X consume a value, -c and -m end option parsing.
            flag, attached = option.groups()
            value = attached or next(args, None)
            if flag == "m" and value == "tools.delivery.admission":
                return list(args)
            if flag in ("c", "m"):
                break
    return None


class SettingsParser(argparse.ArgumentParser):
    def error(self, message):
        # Do not print operator arguments or exit the delivery process.
        raise ValueError("invalid admission open --bindings command")


def check_worker_settings(config):
    # Only the built-in open command uses admission.binding(). Independent sites
    # own their operator contract. verify_inputs ties these roles to the builds.
    if not any(role.startswith("worker-") for role in config.get("bases", {})):
        return
    args = admission_args(config.get("maintenance", {}).get("open", []))
    if args is None:
        return
    runtime = config["runtime"]
    template = runtime.get("template") if isinstance(runtime, dict) else None
    if not isinstance(template, str) or not re.fullmatch("[a-f0-9]{64}", template):
        raise ValueError("worker images require an approved runtime.template")
    # Check the argument here. The operator still validates the immutable file,
    # namespace and complete promoted references when opening admission.
    from tools.delivery.admission import parse_args

    options = parse_args(SettingsParser(add_help=False, allow_abbrev=False), args)
    if options.action != "open" or options.bindings is None:
        raise ValueError("worker images require admission open --bindings")


def settings(config, tree):
    check_worker_settings(config)
    return dict(
        site=config["site"],
        namespace=config["namespace"],
        name=config["name"],
        chart=chart_snapshot(tree / "deploy/chart"),
        runtime=config["runtime"],
        services=config["services"],
        compatible=config.get("compatible") is True,
        **(
            {"schema": migrations(tree / "src/workbench/storage")}
            if "control" in config.get("bases", {})
            else {}
        ),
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


def scheduler_templates(services):
    # Component names are configurable. Exclude only known non-dispatching
    # entry points. A wrapper or an unfamiliar command might run the scheduler.
    def independent(command):
        if command[:2] in (["python", "-m"], ["python3", "-m"]):
            command = command[2:]
            if command[:1] in (["apps.orchestrator.collector"], ["http.server"]):
                return True
        return command[:2] in (
            ["uvicorn", "apps.api.trial:application"],
            ["uvicorn", "apps.web.gateway:application"],
        )

    return {
        name: spec
        for name, spec in services.items()
        if name == "scheduler" or not independent(spec.get("command") or [])
    }


def compatible_images(previous, target, images):
    """Return the site refs that a no-drain upgrade must preserve."""
    if not previous or target.get("compatible") is not True:
        return {}
    old = previous["target"]
    live = previous["values"]["images"]
    before, after = (
        runtime.get("template") if isinstance(runtime, dict) else None
        for runtime in (old["runtime"], target["runtime"])
    )
    fixed = set()
    prior = scheduler_templates(old["services"])
    proposed = scheduler_templates(target["services"])
    if prior or proposed:
        # The chart recreates the scheduler on Pod template changes. Its startup
        # recovery interrupts live Jobs, and it reads the dispatch template once.
        if (
            digest(prior) != digest(proposed)
            or old.get("chart") != target.get("chart")
            or before != after
        ):
            raise ValueError("scheduler change requires maintenance and requalification")
        # The chart selects the role by key, independently of the command.
        fixed.update("web" if name == "web" else "control" for name in prior)
    if before and before == after:
        # Admission checks the entire worker map against the immutable trial.
        # Include added roles as well as removed ones, before changing active.
        fixed.update(role for role in live.keys() | images.keys() if role.startswith("worker-"))
    if any(
        role not in live
        or role not in images
        or live[role].partition("@")[2] != images[role].partition("@")[2]
        for role in fixed
    ):
        raise ValueError("bound image change requires maintenance and requalification")
    return {role: live[role] for role in fixed}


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


def qualify(store, builds, target, checks, runner, *, source=None, policy=None):
    state = load(store.pointer)
    if state["pending"]:
        raise RuntimeError("pending site operation")
    prior = store.read("Release", state["active"]) if state["active"] else None
    images = {role: store.read("BuildResult", key)["image"] for role, key in builds.items()}
    compatible_images(prior, target, images)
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
            source=source,
            policy=policy,
            tool=state.get("tools", {}).get("current"),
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

    def observed(self):
        rows = json.loads(command(*self.cmd, "list", "--max", "0", "--output", "json"))
        row = next((r for r in rows if r["name"] == self.name), None)
        if not row:
            return None, None, None
        revision = int(row["revision"])
        values = json.loads(
            command(
                *self.cmd, "get", "values", self.name, "--revision", str(revision), "-o", "json"
            )
        )
        return revision, values, row["status"]

    def live(self):
        revision, values, status = self.observed()
        if status not in (None, "deployed"):
            raise RuntimeError("Helm state unknown")
        return revision, values

    def verify(self, values):
        revision, actual = self.live()
        if not revision or values != actual:
            raise RuntimeError("actual revision or bindings differ")
        report = run_check(self.config["probe"], values["images"], values["runtime"])
        if report.get("passed") is not True or not report.get("evidence"):
            raise RuntimeError("live smoke test failed")
        return revision, report


def run_check(argv, images, target, *, context=None):
    # Site-owned argv only. No shell strings from a candidate or uploaded input.
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise ValueError("missing trusted check")
    return json.loads(
        command(
            *argv,
            env={
                **os.environ,
                "WB_IMAGES": json.dumps(images),
                "WB_TARGET": json.dumps(target),
                "WB_CONTEXT": json.dumps(context or {}),
            },
        )
    )


def qualified_builds(store, proof):
    builds = {role: store.read("BuildResult", key) for role, key in proof["builds"].items()}
    if builds.keys() != proof["images"].keys() or any(
        b["target"] != role or b["image"] != proof["images"][role] for role, b in builds.items()
    ):
        raise ValueError("different builds")
    return builds


def check_release(store, row, registry=None):
    """Follow the release chain, allowing only the registry prefix to change."""
    values, target = row["values"], row["target"]
    proof = store.read("Qualification", values["qualification"])
    if (
        proof["builds"] != row["builds"]
        or proof["target"] != digest(target)
        or any(proof[k] != row.get(k) for k in ("source", "policy", "tool") if k in proof)
        or any(target[k] != values[k] for k in ("runtime", "services"))
        or values["images"].keys() != row["builds"].keys()
    ):
        raise ValueError("release evidence disagrees with the stored target")
    for role, build in qualified_builds(store, proof).items():
        image = values["images"][role]
        manifest = image.partition("@")[2]
        if (
            not SHA.fullmatch(manifest)
            or manifest != build["image"].partition("@")[2]
            or not image.partition("@")[0].endswith("/" + role)
        ):
            raise ValueError("site image differs from qualification")
        if registry is not None:
            registry.inspect("site", image, build["config"])


def release(
    store,
    registry,
    platform,
    qualification,
    target,
    bindings,
    *,
    maintenance=None,
    operator=None,
    guard=None,
    operation=None,
    source=None,
    policy=None,
):
    """Promotion is the first site mutation. Qualification alone never authorizes it."""
    with store.exclusive() as state:
        if guard:
            guard(state)
        proof = store.read("Qualification", qualification)
        tool = state.get("tools", {}).get("current")
        if (proof.get("source"), proof.get("policy"), proof.get("tool")) != (source, policy, tool):
            raise ValueError("unverified source commit, policy or tool")
        if proof["baseline"] != state["active"] or proof["target"] != digest(target):
            raise ValueError("stale baseline or different configuration")
        current = store.read("Release", state["active"]) if state["active"] else None
        if current and any(
            current["target"].get(key) != target.get(key) for key in ("site", "name", "namespace")
        ):
            raise ValueError("an application release cannot switch sites")
        require_live(platform, current)
        old = current["values"]["images"] if current else {}
        if current:
            check_release(store, current, registry)
        roles, fields = changes(current, proof["builds"], target)
        if not roles and not fields:
            return state["active"]
        if not set(required_checks(current, proof["builds"], target)).issubset(proof["checks"]):
            raise ValueError("incomplete qualification")
        previous = (
            store.read("Release", state["rollback"])["values"]["images"]
            if state["rollback"]
            else {}
        )
        check_retention(proof["images"], [old, previous, *bindings()])
        builds = qualified_builds(store, proof)
        fixed = compatible_images(current, target, proof["images"])
        if guard:
            guard(state)
        state["pending"] = dict(
            kind="application/1",
            baseline=state["active"],
            qualification=qualification,
            operation=operation,
            source=source,
            policy=policy,
            tool=tool,
            target=target,
            expected=1 if not current else current["revision"] + 1,
            maintain=bool(maintenance)
            or (operator is not None and (not current or not target.get("compatible"))),
        )
        rollout = Rollout(store, state, platform, operator, maintenance)
        rollout.step("copy")
        images = {role: registry.promote(row, old.get(role)) for role, row in builds.items()}
        if any(images[role] != ref for role, ref in fixed.items()):
            # Even a renamed registry path changes the Pod template or
            # violates the active worker binding. Helm has not run yet.
            rollout.withdraw()
            raise ValueError("site image change requires maintenance and requalification")
        state["pending"]["values"] = dict(
            images=images,
            qualification=qualification,
            runtime=target["runtime"],
            services=target["services"],
        )
        check_release(store, dict(state["pending"], builds=proof["builds"]))
        if guard:
            guard(state)
        if state["pending"]["maintain"]:
            rollout.step("drain")
            if rollout.transition("closed") is False:
                if not current:
                    raise RuntimeError("initial installation not drained")
                rollout.withdraw()
                return None
        if (
            operator
            and "control" in builds
            and (not current or current["target"].get("schema") != target.get("schema"))
        ):
            if not state["pending"]["maintain"]:
                raise RuntimeError("schema changes require a maintenance window")
            if guard:
                guard(state)
            rollout.step("migrate")
            rollout.transition("migrate")
        if guard:
            guard(state)
        return rollout.apply()


def reconcile_copy(store, platform):
    """Compatibility entry for a manual copy that did not start an application change."""
    with store.exclusive(reconcile=True) as state:
        pending = state["pending"]
        if (
            not pending
            or pending["phase"] != "copy"
            or pending["baseline"] != state["active"]
            or pending.get("kind") not in (None, "application/1")
            or state.get("delivery")
        ):
            raise RuntimeError("manual recovery required")
        Rollout(store, state, platform).withdraw()
