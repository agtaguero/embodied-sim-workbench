"""Attended storage maintenance. This module cannot send a stop or start command."""

import argparse
import json
import os
import re
from hashlib import sha256
from pathlib import Path

from contracts.api import Manifest
from tools.delivery.records import Records
from tools.delivery.release import run_check
from workbench.access import Conflict
from workbench.execution import gates
from workbench.storage.capacity import digest, identity, load, save
from workbench.storage.content import ObjectLocation
from workbench.storage.objects import Objects, object_key


def require(report, *conditions):
    for condition in conditions:
        if report.get(condition) is not True:
            raise Conflict("unconfirmed storage condition: " + condition)


def clean(report):
    """A zero exit alone does not establish a complete SeaweedFS shutdown."""
    return (
        report.get("signal") == "SIGTERM"
        and type(report.get("elapsed_ms")) is int
        and 0 < report["elapsed_ms"] <= 60000
        and all(type(report.get(k)) is int and report[k] == 0 for k in ("exit_code", "replayed"))
        and report.get("components_closed") is True
        and report.get("metadata_durable") is True
        and report.get("forced") is False
        and report.get("oom") is False
    )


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

    def observe(self, action, audit):
        volume = self.cfg["volume"]
        if identity(volume["path"]) != volume["identity"]:
            raise Conflict("wrong storage volume")
        target = dict(site=self.site, service=self.cfg["service"])
        context = dict(
            operation=self.job["operation"],
            previous=self.job["instance"],
            action=action,
            audit=audit,
        )
        report = self.check(self.cfg["observe"], {}, target, context=context)
        require(report, "passed", "single_instance", "ready", "writable_volume")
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

    def execute(self, action, operation, *, attended=False, audit=None):
        if not operation or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", operation):
            raise ValueError("expected a storage operation ID")
        if action in ("handoff", "reopen", "recover") and attended is not True:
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
                if action == "drain" and phase == "enter" and mode in ("open", "draining"):
                    if mode == "open":
                        gates.maintenance(db, "draining")
                        db.execute("UPDATE recovery_state SET hold=%s", (self.hold,))
                elif action == "close" and phase in ("draining", "closed"):
                    gates.maintenance(db, "closed")
                elif action == "defer" and phase in ("draining", "closed", "opening"):
                    pass
                elif mode != "closed" and not (phase == "opening" and mode == "open"):
                    raise Conflict("close admission before storage maintenance")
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
                if report["instance"] != self.job["instance"]:
                    raise Conflict("storage instance changed")
                if action == "handoff" and phase == "closed":
                    require(report, "requests_idle", "multipart_idle", "metadata_durable")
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
                if report["instance"] == self.job["instance"]:
                    raise Conflict("expected a distinct recovered instance")
                require(
                    report,
                    "old_stopped",
                    "requests_idle",
                    "multipart_idle",
                    "bindings_valid",
                    "isolated_write",
                    "denial",
                )
                if action == "reopen":
                    if phase not in ("handoff", "opening") or not clean(report):
                        if phase != "opening":
                            self.step("recovery", shutdown=digest(report))
                        raise Conflict("abnormal shutdown requires independent recovery review")
                elif not re.fullmatch("[0-9a-f]{64}", audit or "") or report.get("review") != audit:
                    raise Conflict("independent recovery review required")
                else:
                    require(
                        report, "references_reconciled", "logs_reconciled", "authority_reconciled"
                    )
                if action == "recover":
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


def client(config):
    import boto3
    from botocore.config import Config

    key = json.loads(Path(os.environ["WB_STORAGE_READER"]).read_bytes())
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
    return Objects(None, reader, **location.model_dump())


def main():
    from workbench.storage.database import Database

    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument(
        "action", choices=("drain", "close", "defer", "handoff", "reopen", "recover")
    )
    parser.add_argument("--operation", required=True)
    parser.add_argument("--attended", action="store_true")
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    config = json.loads(args.site.read_bytes())
    reader = client(config["storage"]) if args.action in ("reopen", "recover") else None
    control = Maintenance(config, Database(os.environ["PG_DSN"]), reader)
    result = control.execute(args.action, args.operation, attended=args.attended, audit=args.audit)
    print(json.dumps(dict(operation=args.operation, status=result)))


if __name__ == "__main__":
    main()
