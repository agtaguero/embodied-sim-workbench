"""Journal irreversible site steps before invoking Helm, a migration or an admission change."""

import subprocess
from dataclasses import dataclass

from workbench.storage.capacity import save


def require_live(platform, current):
    expected = (current["revision"], current["values"]) if current else (None, None)
    if platform.live() != expected:
        raise ValueError("site drift")


def observe(platform):
    if hasattr(platform, "observed"):
        return platform.observed()
    revision, values = platform.live()
    return revision, values, "deployed" if revision else None


@dataclass
class Rollout:
    """Operates only under Records.exclusive. All data needed for recovery is in pending."""

    store: object
    state: dict
    platform: object
    operator: object = None
    maintenance: object = None

    @property
    def job(self):
        return self.state["pending"]

    @property
    def baseline(self):
        key = self.job["baseline"]
        return self.store.read("Release", key) if key else None

    def step(self, phase):
        self.job["phase"] = phase
        save(self.store.pointer, self.state)

    def transition(self, action, release=None):
        if self.operator:
            return self.operator(action, release or self.job, self.baseline)
        elif self.maintenance and action in ("closed", "open"):
            self.maintenance(action)

    def pause(self):
        if self.state.get("automation"):
            self.state["automation"]["paused"] = True

    def finish(self):
        if (
            self.state["active"]
            and self.job["phase"] != "copy"
            and (self.job.get("maintain") or self.operator)
        ):
            self.step("reopen")
            self.transition("open", self.store.read("Release", self.state["active"]))
        self.state["pending"] = None
        save(self.store.pointer, self.state)
        return self.state["active"]

    def confirm(self):
        values = self.job["values"]
        revision, report = self.platform.verify(values)
        if revision != self.job["expected"]:
            raise RuntimeError("unexpected Helm revision")
        proof = self.store.read("Qualification", self.job["qualification"])
        key = self.store.record(
            "Release",
            dict(
                builds=proof["builds"],
                target=self.job["target"],
                values=values,
                revision=revision,
                report=report,
                source=self.job["source"],
                policy=self.job["policy"],
                tool=self.job.get("tool"),
                operation=self.job["operation"],
            ),
        )
        self.state.update(active=key, rollback=self.job["baseline"])
        self.step("confirmed")
        return key

    def apply(self):
        self.step("apply")
        try:
            try:
                self.platform.apply(self.job["values"])
            except subprocess.CalledProcessError:
                # A failed client may have lost the response after Helm deployed.
                if observe(self.platform) != (self.job["expected"], self.job["values"], "deployed"):
                    raise
            self.confirm()
        except (RuntimeError, subprocess.CalledProcessError, ValueError):
            if self.baseline and self.job["phase"] == "apply":
                self.rollback()
            raise
        # A reopen failure must never roll back a confirmed release.
        return self.finish()

    def restored(self):
        prior = self.baseline
        revision, report = self.platform.verify(prior["values"])
        if revision != self.job["expected"] + 1:
            raise RuntimeError("unexpected rollback revision")
        key = self.store.record(
            "Release",
            dict(
                prior,
                revision=revision,
                report=report,
                restored_from=self.job["baseline"],
                operation=self.job["operation"],
            ),
        )
        self.state["active"] = key
        self.step("confirmed")
        return self.finish()

    def rollback(self):
        prior = self.baseline
        if not prior or self.job["phase"] != "apply":
            raise RuntimeError("no confirmed rollback or already attempted")
        revision, values, status = observe(self.platform)
        if (
            revision != self.job["expected"]
            or values != self.job["values"]
            or status not in ("deployed", "failed")
        ):
            raise RuntimeError("unrecognized Helm state, retain maintenance")
        self.pause()
        self.step("prepare-rollback")
        self.transition("rollback", prior)
        self.step("rollback")
        self.platform.rollback(prior["revision"])
        return self.restored()

    def withdraw(self):
        prior = self.baseline
        require_live(self.platform, prior)
        self.pause()
        if self.job["phase"] != "copy" and prior:
            self.transition("rollback", prior)
            self.platform.verify(prior["values"])
        elif self.job["phase"] != "copy" and self.operator and "schema" in self.job["target"]:
            # No prior application. Leave the entrance closed and release only our PG hold.
            self.transition("rollback")
        if self.job["phase"] == "copy":
            self.job["maintain"] = False
        return self.finish()

    def reconcile(self, decision):
        """A previous invocation is known to be idle. Never repeat an ambiguous apply."""
        phase = self.job["phase"]
        if self.job["kind"] != "application/1":
            raise RuntimeError("unknown operation")
        if phase in ("confirmed", "reopen"):
            current = self.store.read("Release", self.state["active"])
            require_live(self.platform, current)
            self.platform.verify(current["values"])
            if decision == "resume":
                return self.finish()
        elif self.job["baseline"] != self.state["active"]:
            raise RuntimeError("baseline changed during release")
        elif phase == "rollback" and decision == "resume":
            return self.restored()
        elif phase in ("copy", "drain", "migrate", "apply") and decision == "withdraw":
            return self.withdraw()
        elif phase in ("apply", "prepare-rollback"):
            if decision == "rollback":
                # prepare-rollback has not invoked Helm. Recheck the old application's safety.
                self.job["phase"] = "apply"
                return self.rollback()
            if phase == "apply" and decision == "resume":
                self.confirm()
                return self.finish()
            if decision == "retry-install" and not self.baseline:
                revision, values, status = observe(self.platform)
                if (revision, values, status) == (
                    self.job["expected"],
                    self.job["values"],
                    "failed",
                ):
                    self.job["expected"] += 1
                    return self.apply()
        raise RuntimeError("inspect the pending step and live state before proceeding")
