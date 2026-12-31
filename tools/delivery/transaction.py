"""Journal irreversible site steps before invoking Helm, a migration or an admission change."""

import subprocess
from dataclasses import dataclass

from workbench.storage.capacity import save


class ConfirmationBlocked(RuntimeError):
    """Keep the observed revision pending if its authorization can no longer be verified."""


def predates_collection_intent(actual, declared):
    """Pre-010 controls infer deletion authority from visibility alone."""
    return (
        isinstance(actual, list)
        and len(actual) >= 10
        and (not isinstance(declared, list) or len(declared) < 10)
    )


def obsolete_control(previous, target):
    if not previous:
        return False
    if "control" not in previous["builds"]:
        return predates_collection_intent(target.get("schema"), None)
    declared = previous["target"].get("schema")
    if not predates_collection_intent(target.get("schema"), declared):
        return False
    if not isinstance(declared, list) or not declared:
        raise ValueError("control baseline lacks a schema")
    return True


def recovering_migration(previous, pending):
    return pending["phase"] == "migrate" or (
        pending["phase"] in ("apply", "prepare-rollback")
        and obsolete_control(previous, pending["target"])
    )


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

    def confirm(self, *, guard=None):
        values = self.job["values"]
        revision, report = self.platform.verify(values)
        if revision != self.job["expected"]:
            raise RuntimeError("unexpected Helm revision")
        if guard:
            try:
                guard()
            except (RuntimeError, subprocess.CalledProcessError, ValueError) as exc:
                raise ConfirmationBlocked(str(exc)) from exc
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
        rollback = (
            None if obsolete_control(self.baseline, self.job["target"]) else self.job["baseline"]
        )
        self.state.update(active=key, rollback=rollback)
        self.step("confirmed")
        return key

    def apply(self, *, guard=None):
        self.step("apply")
        try:
            try:
                self.platform.apply(self.job["values"])
            except subprocess.CalledProcessError:
                # A failed client may have lost the response after Helm deployed.
                if observe(self.platform) != (self.job["expected"], self.job["values"], "deployed"):
                    raise
            self.confirm(guard=guard)
        except ConfirmationBlocked:
            # A successful probe can outlive the permit. Do not initiate a rollback.
            raise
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
        if obsolete_control(prior, self.job["target"]):
            # The migration committed before apply. Keep the hold and the original
            # permit for explicit recovery only. Pending itself excludes automation.
            self.step("prepare-rollback")
            raise RuntimeError("prior incompatible with explicit collection decisions")
        self.pause()
        self.step("prepare-rollback")
        self.transition("rollback", prior)
        self.step("rollback")
        self.platform.rollback(prior["revision"])
        return self.restored()

    def withdraw(self):
        prior = self.baseline
        if self.job["phase"] == "apply" and obsolete_control(prior, self.job["target"]):
            raise RuntimeError("prior incompatible with explicit collection decisions")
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

    def migration_revision(self, decision, observed):
        """Return the next permitted revision, or None for confirmation without replay."""
        prior = self.baseline
        revision, values = self.job["expected"], self.job["values"]
        first = prior["revision"] + 1 if prior else 1
        baseline = (first - 1, prior["values"], "deployed") if prior else (None, None, None)
        if self.job["phase"] == "migrate":
            if decision == "resume" and revision == first and observed == baseline:
                return revision
        elif revision >= first:
            if decision == "resume" and observed == (revision, values, "deployed"):
                return None
            if decision == "retry-upgrade":
                if observed == (revision, values, "failed"):
                    return revision + 1
                # The apply marker was saved before Helm created a history entry.
                before = baseline if revision == first else (revision - 1, values, "failed")
                if self.job["phase"] == "apply" and observed == before:
                    return revision
        raise RuntimeError("unexpected Helm state before migration")

    def resume_migration(self, decision, guard):
        if not (
            guard
            and self.operator
            and self.job["maintain"]
            and "control" in self.job["values"]["images"]
            and self.job["target"].get("schema")
        ):
            raise RuntimeError("expected a guarded control migration")
        observed = observe(self.platform)
        revision = self.migration_revision(decision, observed)
        # Recheck the closed gate, operation ownership and exact committed schema.
        guard()
        self.transition("migrate")
        if observe(self.platform) != observed:
            raise RuntimeError("Helm changed during migration")
        guard()
        if revision is None:
            self.confirm(guard=guard)
            return self.finish()
        self.job["expected"] = revision
        return self.apply(guard=guard)

    def reconcile(self, decision, *, guard=None):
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
        elif decision in ("resume", "retry-upgrade") and recovering_migration(
            self.baseline, self.job
        ):
            return self.resume_migration(decision, guard)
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
                self.confirm(guard=guard)
                return self.finish()
            if decision == "retry-install" and not self.baseline:
                revision, values, status = observe(self.platform)
                if (revision, values, status) == (
                    self.job["expected"],
                    self.job["values"],
                    "failed",
                ):
                    if guard:
                        guard()
                    self.job["expected"] += 1
                    return self.apply(guard=guard)
        raise RuntimeError("inspect the pending step and live state before proceeding")
