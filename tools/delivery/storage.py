"""Attended storage maintenance. This module cannot send a stop or start command."""

import argparse
import json
import os
import re
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Literal

from contracts import Contract, Id, Sha256, Text, Version
from contracts.api import Manifest
from tools.delivery.records import Records
from tools.delivery.release import run_check
from workbench.access import Conflict, User
from workbench.execution import gates, retention
from workbench.resources.versions import Registry
from workbench.storage.capacity import digest, identity, load, save
from workbench.storage.content import ObjectLocation
from workbench.storage.objects import Objects, object_key


class Resolution(Contract):
    site: Id
    operation: Id
    instance: Text
    owner: Text
    project: Id
    version: Version
    manifest: Sha256
    state: Literal["pending", "discarding", "deleting"]
    review: Sha256

    def resumes(self, log, checkpoint):
        """Only a fresh review of the same interrupted, approved abort can retire its ID."""
        if self.state != "discarding" or not checkpoint:
            return False
        for approval, entry in log.items():
            if (
                entry.get("aborting") != checkpoint
                or "outcome" in entry
                or not entry.get("evidence")
            ):
                continue
            prior = Resolution.model_validate(entry["request"])
            if (
                approval == prior.digest()
                and prior.state in ("pending", "discarding")
                and prior.review != self.review
                and prior.model_copy(update={"review": self.review, "state": self.state}) == self
            ):
                return True
        return False


def require(report, *conditions):
    for condition in conditions:
        if report.get(condition) is not True:
            raise Conflict("unconfirmed storage condition: " + condition)


HEALTH = ("passed", "single_instance", "ready", "writable_volume")


def clean(report, *, partial=False):
    """During startup, distinguish missing evidence from an explicit shutdown fault."""
    checks = dict(
        signal=report.get("signal") == "SIGTERM",
        elapsed_ms=type(report.get("elapsed_ms")) is int and 0 < report["elapsed_ms"] <= 60000,
        exit_code=type(report.get("exit_code")) is int and report["exit_code"] == 0,
        replayed=type(report.get("replayed")) is int and report["replayed"] == 0,
        components_closed=report.get("components_closed") is True,
        metadata_durable=report.get("metadata_durable") is True,
        forced=report.get("forced") is False,
        oom=report.get("oom") is False,
    )
    if any(k in report and not ok for k, ok in checks.items()):
        return False
    if partial and not all(checks.values()):
        return None
    return all(checks.values())


def review(db, reader):
    from tools.recovery.inspection import inspect_locked

    return inspect_locked(db, reader)


def sample(db, spec, reader):
    project, version, index = spec["project"], spec["version"], spec["index"]
    row = db.execute(
        """SELECT manifest,sha256 FROM versions WHERE project=%s AND id=%s
        AND protected AND available AND state='ready' AND external_entry IS NULL""",
        (project, version),
    ).fetchone()
    if not row:
        raise Conflict("protected readback sample unavailable")
    manifest = Manifest.model_validate_json(row["manifest"])
    if (
        manifest.digest() != spec["manifest"]
        or manifest.version(version).sha256 != row["sha256"]
        or type(index) is not int
        or not 0 <= index < len(manifest.members)
    ):
        raise Conflict("sample binding differs from the independent manifest")
    member = manifest.members[index]
    if not reader.read(object_key(project, version, manifest.digest(), index), member):
        raise Conflict("protected sample missing")
    return dict(size=member.size, sha256=member.sha256)


def fence(db):
    gate = db.execute("SELECT mode,window_id FROM admission FOR UPDATE").fetchone()
    site = db.execute("SELECT * FROM recovery_state FOR UPDATE").fetchone()
    if not gate or not site or gate["window_id"] or site["operation"]:
        raise Conflict("site not exclusively available")
    bindings = db.execute("SELECT * FROM active_bindings ORDER BY project FOR SHARE").fetchall()
    return gate["mode"], site["hold"], digest([str(site["origin"]), bindings])


class Maintenance:
    def __init__(self, config, database, reader=None, check=run_check):
        self.store = Records(config["records"])
        self.site = config["site"]
        self.cfg = config["storage"]
        if not (
            isinstance(self.cfg["instance"], str)
            and self.cfg["instance"]
            and re.fullmatch("[a-f0-9]{64}", self.cfg["service"])
        ):
            raise ValueError("expected the current instance and service digest")
        self.database = database
        self.reader = reader
        self.check = check

    def step(self, phase, **fields):
        self.job.update(phase=phase, **fields)
        save(self.store.pointer, self.state)

    def assert_owner(self, db):
        mode, hold, origin = fence(db)
        if origin != self.job["origin"] or hold != (self.hold if mode != "open" else None):
            raise Conflict("database, binding or maintenance owner changed")
        return mode

    def begin(self, db, operation):
        with db.transaction():
            mode, hold, origin = fence(db)
            if mode != "open" or hold is not None:
                raise Conflict("site already suspended")
            self.job = dict(
                kind="storage/1",
                operation=operation,
                baseline=self.state["active"],
                policy=digest([self.site, self.cfg]),
                origin=origin,
                instance=self.cfg["instance"],
            )
            self.state["pending"] = self.job
            if self.state.get("automation"):
                self.state["automation"]["paused"] = True
            self.step("enter")
            gates.maintenance(db, "draining")
            db.execute("UPDATE recovery_state SET hold=%s", (self.hold,))
        self.step("draining")

    def check_volume(self):
        volume = self.cfg["volume"]
        if identity(volume["path"]) != volume["identity"]:
            raise Conflict("wrong storage volume")

    def observe(self, action, audit, resolution=None):
        self.check_volume()
        target = dict(site=self.site, service=self.cfg["service"])
        context = dict(
            operation=self.job["operation"],
            previous=self.job["instance"],
            action=action,
            audit=audit,
        )
        if resolution:
            context["resolution"] = resolution.model_dump(mode="json")
        report = self.check(self.cfg["observe"], {}, target, context=context)
        self.check_volume()
        if (
            report.get("target") != target
            or report.get("context") != context
            or not report.get("evidence")
            or not isinstance(report.get("instance"), str)
            or not report["instance"]
        ):
            raise Conflict("unbound or incomplete observation")
        return report

    def finish(self, db, action, report):
        # If the transaction committed but the response was lost, recheck the same service
        # before dropping the journal. Never infer that another instance is equivalent.
        completing = self.job["phase"] == "opening"
        if completing and (
            action != self.job["decision"] or report["instance"] != self.job["observed"]
        ):
            raise Conflict("reconcile the prior reopening decision")
        with db.transaction():
            mode = self.assert_owner(db)
            if mode != "closed" and not (
                action == "defer" and mode == "draining" or completing and mode == "open"
            ):
                raise Conflict("unrecognized admission state")
            self.step(
                "opening", decision=action, observed=report["instance"], evidence=digest(report)
            )
            if mode == "closed":
                gates.maintenance(db, "closed")
            self.check_volume()
            if mode != "open":
                db.execute("UPDATE recovery_state SET hold=NULL WHERE hold=%s", (self.hold,))
                gates.maintenance(db, "open")
        completed = dict(self.job, phase="complete")
        if self.receipt.exists():
            receipt = load(self.receipt)
            if any(
                receipt.get(k) != completed.get(k)
                for k in ("operation", "origin", "decision", "observed", "review")
            ):
                raise Conflict("maintenance receipt differs")
            completed = receipt
        else:
            save(self.receipt, completed)
        self.state["last_storage"] = completed
        self.state["pending"] = None
        save(self.store.pointer, self.state)

    def resolve(self, db, audit, decision):
        """Only an explicitly abandoned upload or already started collection can finish."""
        from tools.recovery.inspection import checkpoint

        if self.job["phase"] != "draining" or not audit or not decision:
            raise Conflict("expected a reviewed interruption during drain")
        if (
            audit.is_symlink()
            or not audit.is_file()
            or decision.is_symlink()
            or not decision.is_file()
        ):
            raise Conflict("expected regular resolution and audit files")
        request = Resolution.model_validate_json(decision.read_bytes())
        payload = audit.read_bytes()
        if (
            request.site != self.site
            or request.operation != self.job["operation"]
            or request.instance == self.job["instance"]
            or request.review != sha256(payload).hexdigest()
        ):
            raise Conflict("different service, operation or review")
        report = self.observe("resolve", request.review, request)
        require(report, *HEALTH)
        approval = request.digest()
        if report["instance"] != request.instance or report.get("approval") != approval:
            raise Conflict("independent decision required for the exact version")
        require(
            report,
            "old_stopped",
            "requests_idle",
            "bindings_valid",
            "denial",
            "logs_reconciled",
            "authority_reconciled",
            "references_reconciled",
        )
        self.job["sample"] = sample(db, self.cfg["sample"], self.reader)
        live = review(db, self.reader)
        prior = json.loads(payload)
        log = self.job.setdefault("resolutions", {})
        pending = {item["key"]: item for item in live["pending"]}
        if (
            {k: v for k, v in live.items() if k != "checked_at"}
            != {k: v for k, v in prior.items() if k != "checked_at"}
            or live["gate"] != "draining"
            or live["active"]
            or any(
                live[k]
                for k in (
                    "unregistered",
                    "unknown_staging",
                    "unknown_multipart",
                    "staging_multipart",
                    "unmatched_transfers",
                )
            )
            or any(item["reason"] != "deletion-in-progress" for item in live["invalid"])
            or any(
                item["state"] == "upload-unknown" and not request.resumes(log, item["checkpoint"])
                for item in pending.values()
            )
        ):
            raise Conflict("unresolved or changed storage review")
        with db.transaction():
            if self.assert_owner(db) != "draining":
                raise Conflict("changed maintenance state")
            self.check_volume()
        entry = dict(request=request.model_dump(mode="json"), evidence=digest(report))
        log[approval] = entry
        self.step("draining")

        def before_clear(connection, key, uploads):
            # Called only after the owner, retention and grace checks, under the version lock.
            self.check_volume()
            item = pending.get(key, {})
            if "checkpoint" in item:
                row = connection.execute(
                    "SELECT upload_id FROM transfers WHERE object_key=%s", (key,)
                ).fetchone()
                if (
                    not row
                    or checkpoint(connection, key, row["upload_id"])[0] != item["checkpoint"]
                ):
                    raise Conflict("changed multipart checkpoint")
                if item["state"] == "incomplete-multipart":
                    if uploads != [row["upload_id"]]:
                        raise Conflict("changed multipart upload")
                    entry["aborting"] = item["checkpoint"]
                    self.step("draining")
                    self.check_volume()
                    return
            if uploads:
                raise Conflict("unreviewed multipart upload")

        self.check_volume()
        result = retention.collect(
            Registry(self.database, {}, replace(self.reader, before_clear=before_clear)),
            request.project,
            User(request.owner),
            request.version.version_id,
            discard=request.state != "deleting",
            interrupted=request,
        )
        entry["outcome"] = result
        self.step("draining")
        return result

    def execute(self, action, operation, *, attended=False, audit=None, decision=None):
        if not operation or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", operation):
            raise ValueError("expected a storage operation ID")
        if action in ("handoff", "reopen", "recover", "resolve") and attended is not True:
            raise ValueError("attended review required")
        self.hold = "storage:" + operation
        self.receipt = self.store.root / ("storage-" + digest(operation) + ".json")
        with (
            self.store.exclusive(reclaim=True, reconcile=True) as state,
            self.database.session() as db,
        ):
            self.state = state
            self.job = state["pending"]
            if state.get("delivery") or (
                state.get("tools") and state["tools"]["current"] != os.environ.get("WB_TOOL_IMAGE")
            ):
                raise Conflict("delivery active or wrong operator")
            if not self.job:
                if (
                    action != "drain"
                    or self.receipt.exists()
                    or self.receipt.is_symlink()
                    or state.get("last_storage", {}).get("operation") == operation
                ):
                    raise Conflict("expected a new storage drain")
                self.begin(db, operation)
                return "draining"
            if (
                self.job.get("kind") != "storage/1"
                or self.job["operation"] != operation
                or self.job["baseline"] != state["active"]
                or self.job["policy"] != digest([self.site, self.cfg])
            ):
                raise Conflict("another operation or configuration owns this site")
            phase = self.job["phase"]
            with db.transaction():
                mode = self.assert_owner(db)
                if (
                    phase == "opening"
                    and self.job["decision"] == "defer"
                    and (
                        mode == "draining"
                        and action in ("close", "resolve")
                        or mode == "closed"
                        and action in ("close", "handoff", "recover")
                    )
                ):
                    # The prior defer never committed. Keep its evidence even when
                    # the original service is gone and can no longer be reopened.
                    interrupted = {k: self.job.pop(k) for k in ("decision", "observed", "evidence")}
                    self.job.setdefault("interrupted", []).append(interrupted)
                    phase = mode
                    self.step(phase)
                if action == "drain" and phase == "enter" and mode in ("open", "draining"):
                    if mode == "open":
                        gates.maintenance(db, "draining")
                        db.execute("UPDATE recovery_state SET hold=%s", (self.hold,))
                elif action == "close" and phase in ("draining", "closed"):
                    gates.maintenance(db, "closed")
                elif (
                    action == "resolve"
                    and mode == "draining"
                    or action == "defer"
                    and phase in ("draining", "closed", "opening")
                ):
                    pass
                elif mode != "closed" and not (phase == "opening" and mode == "open"):
                    raise Conflict("close admission before storage maintenance")
            if action == "resolve":
                return self.resolve(db, audit, decision)
            if action in ("drain", "close"):
                if (action, phase) not in (
                    ("drain", "enter"),
                    ("close", "draining"),
                    ("close", "closed"),
                ):
                    raise Conflict("unexpected storage phase")
                self.step("draining" if action == "drain" else "closed")
                return self.job["phase"]
            if action == "recover":
                if not audit or audit.is_symlink() or not audit.is_file():
                    raise Conflict("independent recovery review file required")
                payload = audit.read_bytes()
                receipt = json.loads(payload)
                if (
                    receipt.get("schema") != "storage-review/1"
                    or receipt.get("consistent") is not True
                    or not receipt.get("boundary")
                ):
                    raise Conflict("incomplete recovery review")
                audit = sha256(payload).hexdigest()
                if phase == "opening" and self.job.get("review") != audit:
                    raise Conflict("reopen review changed")
            report = self.observe(action, audit)
            if action in ("defer", "handoff"):
                require(report, *HEALTH)
                if report["instance"] != self.job["instance"]:
                    raise Conflict("storage instance changed")
                if action == "handoff" and phase == "closed":
                    require(report, "requests_idle", "multipart_idle", "metadata_durable")
                    # The external observation ran outside the admission transaction.
                    with db.transaction():
                        if self.assert_owner(db) != "closed":
                            raise Conflict("admission changed during storage observation")
                        gates.maintenance(db, "closed")
                        self.check_volume()
                        self.step("handoff", preflight=digest(report))
                    return "attended-handoff"
                if action != "defer" or phase not in ("draining", "closed", "opening"):
                    raise Conflict("cannot withdraw after handing over storage")
            elif action in ("reopen", "recover") and phase in (
                "closed",
                "handoff",
                "recovery",
                "opening",
            ):
                # A durable opening intent does not mean the transaction committed.
                # Keep the first fault even if a later observation appears clean.
                changed = (
                    phase == "opening"
                    and mode == "closed"
                    and report["instance"] != self.job["observed"]
                )
                result = clean(report, partial=True)
                if mode == "closed" and result is False:
                    # A container may restart in the same Pod. Preserve the first
                    # explicit fault even when the instance check below fails.
                    self.job.setdefault("shutdown", digest(report))
                    self.step("recovery")
                if not changed and report["instance"] == self.job["instance"]:
                    raise Conflict("expected a distinct recovered instance")
                if not changed and result is None:
                    # Retry readiness when the observer has no shutdown verdict yet.
                    require(report, *HEALTH)
                if changed or (
                    action == "reopen"
                    and (phase not in ("handoff", "opening") or result is not True)
                ):
                    if mode == "closed" and result is not False:
                        self.job.setdefault("shutdown", digest(report))
                        self.step("recovery")
                    raise Conflict("abnormal shutdown or replacement requires independent review")
                require(
                    report,
                    *HEALTH,
                    "old_stopped",
                    "requests_idle",
                    "multipart_idle",
                    "bindings_valid",
                    "isolated_write",
                    "denial",
                )
                if action == "recover":
                    if (
                        not re.fullmatch("[0-9a-f]{64}", audit or "")
                        or report.get("review") != audit
                    ):
                        raise Conflict("independent recovery review required")
                    require(
                        report, "references_reconciled", "logs_reconciled", "authority_reconciled"
                    )
                    if mode == "closed":
                        current = review(db, self.reader)
                        if (
                            current.get("consistent") is not True
                            or current.get("boundary") != receipt["boundary"]
                            or current.get("schema") != receipt["schema"]
                        ):
                            raise Conflict("live storage differs from the reviewed boundary")
                    self.job["review"] = audit
                self.job["sample"] = sample(db, self.cfg["sample"], self.reader)
            else:
                raise Conflict("unexpected storage transition")
            self.finish(db, action, report)
            return "open"


def client(config, *, resolving=False):
    import boto3
    from botocore.config import Config

    key = json.loads(
        Path(os.environ["WB_STORAGE_RESOLVER" if resolving else "WB_STORAGE_READER"]).read_bytes()
    )
    reader = boto3.client(
        "s3",
        endpoint_url=config["endpoint"],
        region_name="us-east-1",
        aws_access_key_id=key["accessKey"],
        aws_secret_access_key=key["secretKey"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=4,
            read_timeout=60,
            retries={"max_attempts": 0},
        ),
    )
    location = ObjectLocation.from_site(dict(config, final=config["bucket"]))
    return Objects(reader if resolving else None, reader, **location.model_dump())


def main():
    from workbench.storage.database import Database

    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument(
        "action", choices=("drain", "close", "defer", "handoff", "reopen", "recover", "resolve")
    )
    parser.add_argument("--operation", required=True)
    parser.add_argument("--attended", action="store_true")
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--decision", type=Path)
    args = parser.parse_args()
    config = json.loads(args.site.read_bytes())
    if (args.action == "resolve") != bool(args.decision):
        parser.error("only resolve requires --decision")
    reader = (
        client(config["storage"], resolving=args.action == "resolve")
        if args.action in ("reopen", "recover", "resolve")
        else None
    )
    control = Maintenance(config, Database(os.environ["PG_DSN"]), reader)
    result = control.execute(
        args.action,
        args.operation,
        attended=args.attended,
        audit=args.audit,
        decision=args.decision,
    )
    print(json.dumps(dict(operation=args.operation, status=result)))


if __name__ == "__main__":
    main()
