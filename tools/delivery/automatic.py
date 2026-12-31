"""One local, operator-authorized pass over a trusted main branch. No scheduler or fetches."""

import json
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from tools.delivery.build import (
    SHA,
    Registry,
    build,
    export,
    git,
    tool_versions,
    verify_inputs,
)
from tools.delivery.records import Records, pinned
from tools.delivery.release import (
    Helm,
    changes,
    check_release,
    qualify,
    release,
    run_check,
    settings,
)
from tools.delivery.transaction import Rollout, recovering_migration, require_live
from workbench.storage.capacity import (
    Capacity,
    Full,
    digest,
    identity,
    load,
    natural,
    save,
)


def repository():
    """Bind automation to the approved local mirror, including across invocations."""
    folder = Path.cwd()
    if git("rev-parse", "--is-bare-repository", "--absolute-git-dir").decode().splitlines() != [
        "true",
        str(folder),
    ]:
        raise ValueError("automatic delivery requires the trusted bare repository")
    return identity(folder)


def head():
    return git("rev-parse", "--verify", "refs/heads/main^{commit}").decode().strip()


def require_head(revision, previous=None):
    if not revision or not re.fullmatch("[0-9a-f]{40}", revision) or head() != revision:
        raise ValueError("trusted main has changed")
    if previous and previous != revision:
        if not re.fullmatch("[0-9a-f]{40}", previous):
            raise ValueError("invalid source baseline")
        git("merge-base", "--is-ancestor", previous, revision)


def accepted(result, name):
    if result.get("passed") is not True or not result.get("evidence"):
        raise RuntimeError("unconfirmed operator check: " + name)
    return result["evidence"]


def peaks(capacity):
    """Hold the largest declared remaining peak on each volume across all phases."""
    result = {}
    for phase in ("build", "verify", "release"):
        amounts = capacity[phase]
        if not isinstance(amounts, dict) or not sum(natural(n) for n in amounts.values()):
            raise ValueError("missing capacity budget for " + phase)
        for name, size in amounts.items():
            if name not in capacity["volumes"]:
                raise ValueError("unknown volume " + name)
            result[name] = max(result.get(name, 0), size)
    return result


def check_records(store, state):
    for role in ("active", "rollback"):
        if state[role]:
            check_release(store, store.read("Release", state[role]))


def select_tool(store, config, candidate, *, takeover=False):
    """Only the current tool can admit a candidate. Recovery only restores its predecessor."""
    with store.invocation() as owned, store.exclusive(reclaim=True) as state:
        if not owned or state.get("delivery"):
            raise RuntimeError("delivery not reconciled")
        tools = state["tools"]
        current = tools["current"]
        candidate = pinned(candidate)
        if candidate == current:
            raise ValueError("already selected")
        running = pinned(os.environ.get("WB_TOOL_IMAGE"))
        if takeover:
            if running != candidate or candidate != tools["previous"]:
                raise ValueError("only the confirmed predecessor may take over")
        elif running != current:
            raise ValueError("only the active tool can approve a new tool")
        check_records(store, state)
        context = dict(
            current=current,
            candidate=candidate,
            takeover=takeover,
            active=state["active"],
            rollback=state["rollback"],
        )
        result = run_check(config["tool_check"], {}, context)
        evidence = accepted(result, "tool_check")
        if result.get("tested") != context or not all(
            result.get(name) is True
            for name in ("delivery", "recovery", "interruption", "fallback")
        ):
            raise ValueError("missing tool compatibility evidence")
        state["tools"] = dict(
            current=candidate, previous=None if takeover else current, evidence=evidence
        )
        if state.get("automation"):
            state["automation"]["paused"] = True
        save(store.pointer, state)
        return state["tools"]


class Delivery:
    def __init__(self, path):
        self.path = path
        self.config = json.loads(path.read_bytes())
        self.store = Records(self.config["records"])
        cap = self.config["capacity"]
        self.registry = Registry(
            self.config["registry"], readback=self.config["work"], capacity=cap
        )
        self.ledger = Capacity(cap["root"], cap["volumes"])

    def current(self, state):
        if state["active"]:
            return self.store.read("Release", state["active"])
        return None

    def authorize(self, revision, active, until):
        with self.store.invocation() as owned, self.store.exclusive() as state:
            if not owned:
                raise RuntimeError("delivery still active")
            if (
                active != (state["active"] or "none")
                or state.get("delivery")
                or not until
                or until <= time.time()
            ):
                raise ValueError("expected the active release and a future authorization deadline")
            tool = pinned(os.environ.get("WB_TOOL_IMAGE"))
            if tool != state["tools"]["current"]:
                raise ValueError("wrong tool")
            current = self.current(state)
            require_head(revision, state.get("automation", {}).get("head"))
            if current:
                if not current.get("source"):
                    raise ValueError("active release has no source commit")
                require_head(revision, current["source"])
            require_live(Helm(self.config, Path(".")), current)
            check_records(self.store, state)
            for name in ("closed", "open", "rollback", "idle"):
                if not self.config["maintenance"].get(name):
                    raise ValueError("missing maintenance check " + name)
            if "control" in self.config["bases"] and not self.config["maintenance"].get("migrate"):
                raise ValueError("missing migration operator")
            if digest(self.config) != digest(json.loads(self.path.read_bytes())):
                raise ValueError("site policy changed during authorization")
            state["automation"] = dict(
                head=revision,
                repository=repository(),
                active=state["active"],
                tool=tool,
                until=until,
                policy=digest(self.config),
                paused=False,
                completed=None,
            )
            save(self.store.pointer, state)
            return state["automation"]

    def guard(self, state):
        permit = state.get("automation")
        if (
            not permit
            or permit["paused"]
            or permit.get("head") != self.job["source"]
            or permit["until"] <= time.time()
            or permit["active"] != state["active"]
            or permit["tool"] != state["tools"]["current"]
            or permit["tool"] != pinned(os.environ.get("WB_TOOL_IMAGE"))
            or permit.get("repository") != repository()
            or permit["policy"] != digest(self.config)
            or permit["policy"] != digest(json.loads(self.path.read_bytes()))
        ):
            raise RuntimeError("automatic delivery is not authorized for this site baseline")
        # Ancestry is checked when issuing a permit. Never run a newer build recipe on it.
        require_head(self.job["source"])
        if state.get("delivery") and state["delivery"]["operation"] != self.job["operation"]:
            raise RuntimeError("unexpected operation")

    def operator(self, action, desired, previous):
        context = dict(self.job, action=action, previous=previous and previous["values"])
        result = run_check(
            self.config["maintenance"][action],
            desired["values"]["images"],
            desired["target"],
            context=context,
        )
        if (
            action == "closed"
            and result.get("passed") is False
            and result.get("deferred") is True
            and result.get("evidence")
        ):
            return False
        accepted(result, action)

    def guard_inputs(self, state, tree, target):
        if settings(self.config, tree) != target:
            raise RuntimeError("installation target differs")
        verify_inputs(tree, self.config["bases"], self.store, self.job["builds"])
        self.guard(state)

    def references(self):
        result = run_check(self.config["references"], {}, self.target, context=self.job)
        if result.get("passed") is not True or not isinstance(result.get("images"), list):
            raise RuntimeError("incomplete reference inventory")
        return result["images"]

    def stage(self, phase):
        self.job["phase"] = phase
        budget = peaks(self.config["capacity"])
        with self.store.exclusive() as state:
            self.guard(state)
            state["delivery"] = self.job
            save(self.store.pointer, state)
            try:
                self.ledger.reserve(
                    self.job["operation"],
                    budget,
                    large=True,
                    exclusive=phase == "build",
                    previous=None if phase == "build" else budget,
                )
            except Full:
                if phase == "build":
                    # No writer has started and the reservation was refused.
                    state["delivery"] = None
                    save(self.store.pointer, state)
                raise

    def candidates(self, tree, current):
        """A fresh bake can change digests even when all effective inputs are identical."""
        source = self.job["source"]
        staged = self.config.get("staged_builds")
        if staged is not None and (
            not isinstance(staged, dict)
            or not isinstance(staged.get("source"), str)
            or not re.fullmatch("[0-9a-f]{40}", staged["source"])
            or not isinstance(staged.get("builds"), dict)
        ):
            raise ValueError("invalid staged build selection")
        if staged is None or staged["source"] != source:
            return build(
                tree,
                source,
                self.config,
                self.store,
                current["builds"] if current else {},
                self.registry,
            )
        selected = staged["builds"]
        verify_inputs(tree, self.config["bases"], self.store, selected)
        versions = tool_versions(self.config)
        host = self.config["registry"]["candidate"]["host"]
        for role, key in selected.items():
            row = self.store.read("BuildResult", key)
            repo, _, manifest = row["image"].partition("@")
            if (
                row["tools"] != versions
                or repo != f"{host}/{role}"
                or not SHA.fullmatch(manifest)
                or not SHA.fullmatch(row["config"])
            ):
                raise ValueError("staged build tools or image differ: " + role)
            self.registry.inspect("candidate", row["image"], row["config"])
        return selected

    def auto(self):
        with self.store.invocation() as owned:
            if not owned:
                return {"status": "busy"}
            with self.store.exclusive() as state:
                if state.get("delivery"):
                    raise RuntimeError("reconcile interrupted delivery")
                self.job = dict(
                    operation="auto-" + uuid4().hex,
                    source=head(),
                    baseline=state["active"],
                    policy=digest(self.config),
                )
                self.guard(state)
                current = self.current(state)
                require_live(Helm(self.config, Path(".")), current)
                if state["automation"]["completed"] == self.job["source"]:
                    return dict(status="unchanged", active=state["active"])
            self.stage("build")
            with TemporaryDirectory(dir=self.config["work"]) as work:
                tree = Path(work) / "source"
                export(self.job["source"], tree)
                self.target = settings(self.config, tree)
                builds = self.candidates(tree, current)
                verify_inputs(tree, self.config["bases"], self.store, builds)
                changed = any(changes(current, builds, self.target))
                if changed:
                    self.job["builds"] = builds
                    self.stage("verify")

                    def check(argv, images, target):
                        return run_check(argv, images, target, context=self.job)

                    proof = qualify(
                        self.store,
                        builds,
                        self.target,
                        self.config["checks"],
                        check,
                        source=self.job["source"],
                        policy=self.job["policy"],
                    )
                    self.job["qualification"] = proof
                    self.stage("release")

                    def guard(state):
                        self.guard_inputs(state, tree, self.target)

                    promoted = release(
                        self.store,
                        self.registry,
                        Helm(self.config, tree),
                        proof,
                        self.target,
                        self.references,
                        operator=self.operator,
                        guard=guard,
                        operation=self.job["operation"],
                        source=self.job["source"],
                        policy=self.job["policy"],
                    )
            if changed and not promoted:
                return self.complete("withdrawn")
            return self.complete("released" if changed else "unchanged")

    def complete(self, status):
        with self.store.exclusive() as state:
            job = state["delivery"]
            if job["operation"] != self.job["operation"]:
                raise RuntimeError("another operation is pending")
            current = self.current(state)
            if (
                current
                and current.get("operation") == job["operation"]
                and current.get("restored_from")
            ):
                status = "withdrawn"
            elif status == "released" and (
                not current or current.get("operation") != job["operation"]
            ):
                # The operator may have lost the response while reopening after withdrawal.
                if not state["automation"]["paused"] or job["baseline"] != state["active"]:
                    raise RuntimeError("unconfirmed release")
                status = "withdrawn"
            if status == "withdrawn":
                state["automation"]["paused"] = True
            elif not state["automation"]["paused"]:
                state["automation"].update(completed=job["source"], active=state["active"])
            job.update(phase="cleanup", status=status)
            save(self.store.pointer, state)
            self.ledger.release(job["operation"], confirmed=True)
            state["delivery"] = None
            save(self.store.pointer, state)
            return dict(status=status, active=state["active"], operation=job["operation"])

    def recheck(self, state, decision):
        """Revalidate reservations and images. Return whether an exported chart is required."""
        pending = state["pending"]
        phase = pending["phase"]
        if decision == "retry-install" and (phase != "apply" or pending["baseline"] is not None):
            raise RuntimeError("only an interrupted first install may be retried")
        current = self.current(state)
        migration = recovering_migration(current, pending)
        if decision == "retry-upgrade" and (not migration or phase == "migrate"):
            raise RuntimeError("only an interrupted incompatible upgrade may be retried")
        if phase == "copy":
            return False
        chart = decision in ("retry-install", "retry-upgrade") or (
            decision == "resume" and (migration or phase == "apply")
        )
        if chart:
            self.guard(state)
        budget = peaks(self.config["capacity"])
        self.ledger.reserve(self.job["operation"], budget, large=True, previous=budget)
        if current:
            check_release(self.store, current, self.registry)
        if chart:
            proof = self.store.read("Qualification", pending["qualification"])
            if (
                set(pending["values"]) != {"images", "qualification", "runtime", "services"}
                or pending["values"]["qualification"] != pending["qualification"]
                or proof["baseline"] != pending["baseline"]
                or pending["tool"] != state["tools"]["current"]
            ):
                raise RuntimeError("pending qualification differs")
            check_release(self.store, dict(pending, builds=self.job["builds"]), self.registry)
        return chart

    def reconcile(self, operation, decision):
        with self.store.invocation() as owned:
            if not owned:
                raise RuntimeError("delivery still active")
            state = load(self.store.pointer)
            job = state.get("delivery")
            if (
                not job
                or job["operation"] != operation
                or job["policy"] != digest(self.config)
                or pinned(os.environ.get("WB_TOOL_IMAGE"))
                not in (state["tools"]["current"], state["tools"].get("previous"))
            ):
                raise RuntimeError("wrong operation, configuration or tool")
            self.job = job
            accepted(run_check(self.config["maintenance"]["idle"], {}, {}, context=job), "idle")
            with self.store.exclusive(reconcile=True) as state:
                if job != state["delivery"] or job["policy"] != digest(
                    json.loads(self.path.read_bytes())
                ):
                    raise RuntimeError("delivery changed")
                pending = state["pending"]
                platform = Helm(self.config, Path("."))
                status = "withdrawn" if decision in ("withdraw", "rollback") else "released"
                if pending:
                    if pending.get("kind") != "application/1" or any(
                        pending[k] != job[k]
                        for k in ("operation", "policy", "source", "baseline", "qualification")
                    ):
                        raise RuntimeError("different pending site operation")
                    if self.recheck(state, decision):
                        self.guard(state)
                        with TemporaryDirectory(dir=self.config["work"]) as work:
                            tree = Path(work) / "source"
                            export(job["source"], tree)

                            def guard():
                                self.guard_inputs(state, tree, pending["target"])

                            Rollout(
                                self.store, state, Helm(self.config, tree), self.operator
                            ).reconcile(decision, guard=guard)
                    else:
                        Rollout(self.store, state, platform, self.operator).reconcile(decision)
                else:
                    current = self.current(state)
                    require_live(platform, current)
                    if job["phase"] == "cleanup":
                        status = job["status"]
                    elif current and current.get("operation") == operation:
                        platform.verify(current["values"])
                        status = "withdrawn" if current.get("restored_from") else "released"
                    elif decision != "withdraw" or job["baseline"] != state["active"]:
                        raise RuntimeError("only withdrawal of an unchanged site is possible")
            return self.complete(status)
