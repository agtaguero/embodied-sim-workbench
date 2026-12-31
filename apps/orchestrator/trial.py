"""Run one approved trial in the foreground. No scheduler, automatic retry or credential forwarding."""

import argparse
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import httpx

from contracts.api import CreateRun
from contracts.api.trial import Trial
from workbench.access import Conflict, Denied, User, member
from workbench.execution import cluster
from workbench.execution.jobs import Startup, specification
from workbench.storage.database import Database


def authorize(db, key):
    row = db.execute("SELECT * FROM runs WHERE project=%s AND id=%s FOR UPDATE", key).fetchone()
    if not row or row["state"] != "preparing":
        raise ValueError("run not pending")
    member(db, key[0], User(row["created_by"]), "write")
    versions = db.execute(
        """SELECT state,available FROM run_inputs i JOIN versions v
        ON (i.project,i.version_id)=(v.project,v.id) WHERE i.project=%s AND i.run_id=%s FOR SHARE""",
        key,
    )
    if any(v["state"] != "ready" or not v["available"] for v in versions):
        raise ValueError("input withdrawn")
    return CreateRun.model_validate_json(row["request"])


def bind(db, key, attempt, pod_uid, cpu, *, lease=3600):
    with db.transaction():
        authorize(db, key)
        bound = db.execute(
            """UPDATE native_jobs SET pod_uid=%s WHERE attempt=%s AND released IS NULL
               AND pod_uid IS NULL AND project=%s AND run_id=%s AND preparation=%s""",
            (pod_uid, attempt, *key, cpu),
        )
        if bound.rowcount != 1:
            raise ValueError("unknown or already bound attempt")
        if not cpu:
            db.execute(
                "INSERT INTO instances VALUES (%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s))",
                (*key, attempt, pod_uid, lease),
            )
            db.execute("UPDATE preparations SET pending=false WHERE project=%s AND run_id=%s", key)
            db.execute("UPDATE runs SET state='running' WHERE project=%s AND id=%s", key)


def release(db, key, attempt, cpu, reason, details):
    with db.transaction():
        run = db.execute(
            "SELECT state FROM runs WHERE project=%s AND id=%s FOR UPDATE", key
        ).fetchone()
        db.execute(
            "DELETE FROM instances WHERE project=%s AND run_id=%s AND attempt_id=%s",
            (*key, attempt),
        )
        if run["state"] == "cancelling":
            db.execute("UPDATE runs SET state='cancelled' WHERE project=%s AND id=%s", key)
        elif run["state"] == "running":
            db.execute("UPDATE runs SET state='preparing' WHERE project=%s AND id=%s", key)
        if reason in ("missing-input", "missing-image") and run["state"] in (
            "preparing",
            "running",
        ):
            db.execute("UPDATE preparations SET pending=true WHERE project=%s AND run_id=%s", key)
        if cpu and reason == "succeeded":
            db.execute("UPDATE preparations SET pending=false WHERE project=%s AND run_id=%s", key)
        db.execute(
            """UPDATE native_jobs SET phase=%s,details=%s,released=clock_timestamp()
           WHERE attempt=%s""",
            (reason, json.dumps(details), attempt),
        )


def events(log):
    decoder = json.JSONDecoder()
    for line in log.splitlines():
        while line.startswith('{"event":'):
            try:
                record, length = decoder.raw_decode(line)
            except json.JSONDecodeError:
                break
            if isinstance(record.get("event"), str) and isinstance(record.get("at"), (int, float)):
                yield record
            line = line[length:].lstrip()


def save_details(db, attempt, details):
    details["log"] = [
        {"role": name, "event": entry["event"][:80], "at": entry["at"]}
        for name in ("benchmark", "policy", "data")
        for entry in details.get(name, ())[-8:]
    ]
    if "event_warning" in details:
        details["log"].append(details["event_warning"])
    db.execute(
        "UPDATE native_jobs SET details=%s WHERE attempt=%s",
        (json.dumps(details), attempt),
    )


def clear_event_warning(db, attempt, details):
    if details.pop("event_warning", None):
        details.pop("event_errors")
        save_details(db, attempt, details)


def poll_events(job, key, db, attempt, details):
    """Only the optional Events read may back off. Identity and release stay strict."""
    retry_after = 0
    try:
        details[key] = job.observations()
    except (
        httpx.TimeoutException,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
    ) as exc:
        error = type(exc).__name__
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code not in (408, 429, 500, 502, 503, 504):
            raise
        error = f"HTTP {code}"
        header = exc.response.headers.get("Retry-After", "")
        if header.isdecimal() and len(header) <= 9:
            retry_after = int(header)
    else:
        clear_event_warning(db, attempt, details)
        return 3

    # Job and Pod queries use different UIDs and independent retry budgets.
    previous = details.get("event_errors", 0) if key in details else 0
    details[key] = []
    count = details["event_errors"] = previous + 1
    delay = max(retry_after, 3 * 2 ** min(count - 1, 4))
    details["event_warning"] = {
        "role": "scheduler",
        "event": f"Events {error}, retry {count} in {delay}s",
        "at": time.time(),
    }
    save_details(db, attempt, details)
    return delay


def watch(db, key, attempt, job, clock, details, begin, *, preparation, scheduled_run=False):
    """One poll per iteration so preparation and execution can progress independently."""
    bound = False
    phase = None
    seen = {}
    next_events = next_job_events = 0
    while True:
        progress = db.execute(
            "SELECT state,next_work_id FROM runs WHERE project=%s AND id=%s", key
        ).fetchone()
        state = progress["state"]
        if state in ("cancelling", "cancelled"):
            return "cancelled"
        if scheduled_run:
            row = db.execute(
                "SELECT paused,yielding FROM dispatch WHERE project=%s AND run_id=%s", key
            ).fetchone()
            reason = "paused" if row["paused"] else row["yielding"]
            if reason and (preparation or not bound):
                return reason
        pod = job.current()
        if pod is None:
            # A Job can be admitted even when its controller cannot create a Pod.
            for condition in job.conditions:
                if condition["status"] == "True" and condition["type"] in (
                    "Failed",
                    "FailureTarget",
                ):
                    details["job_failure"] = condition.get("reason", condition["type"])
                    return "job-failed"
            now = time.monotonic() - begin
            if now >= next_job_events:
                delay = poll_events(job, "job_events", db, attempt, details)
                next_job_events = time.monotonic() - begin + delay
                if any(event["reason"] == "FailedCreate" for event in details["job_events"]):
                    # A controller retry may already have created a Pod since our list.
                    pod = job.current()
                    if pod is None:
                        return "pod-create-failed"
        if pod:
            status = pod["status"]
            scheduled = any(
                c["type"] == "PodScheduled" and c["status"] == "True"
                for c in status.get("conditions", [])
            )
            allocated = not clock.cpu and job.allocated(pod)
            now = time.monotonic() - begin
            if phase != "running" and now >= next_events:
                # A new UID has a separate event stream. Do not delay its first
                # mount check behind a Job retry that could outlast startup.
                delay = poll_events(job, "events", db, attempt, details)
                next_events = time.monotonic() - begin + delay
                for record in details["events"]:
                    if record["reason"] in ("FailedMount", "FailedAttachVolume"):
                        return "missing-input" if record["ready_path"] else "volume-error"
                    if record["reason"] in ("NodeNotReady", "NodeLost"):
                        return "node-unavailable"
            if scheduled and (clock.cpu or allocated) and not bound:
                try:
                    bind(
                        db,
                        key,
                        attempt,
                        job.pod_uid,
                        preparation,
                        lease=45 if scheduled_run else 3600,
                    )
                except (ValueError, Denied, Conflict):
                    state = db.execute(
                        "SELECT state FROM runs WHERE project=%s AND id=%s", key
                    ).fetchone()
                    if state["state"] in ("cancelled", "cancelling"):
                        return "cancelled"
                    if db.execute("SELECT mode FROM admission").fetchone()["mode"] != "open":
                        return "maintenance"
                    return "binding-denied"
                bound = True
            if (
                scheduled_run
                and bound
                and not preparation
                and not db.execute(
                    """UPDATE instances SET valid_until=clock_timestamp()+interval '45 seconds'
                  WHERE project=%s AND run_id=%s AND attempt_id=%s AND pod_uid=%s AND valid_until>clock_timestamp()""",
                    (*key, attempt, job.pod_uid),
                ).rowcount
            ):
                return "lease-expired"
            roles = status.get("containerStatuses", [])
            init = status.get("initContainerStatuses", [])
            details["containers"] = {r["name"]: r["state"] for r in roles + init}
            for row in roles + init:
                waiting = row["state"].get("waiting", {}).get("reason")
                if waiting in ("ErrImageNeverPull", "ImagePullBackOff", "ErrImagePull"):
                    return "missing-image"
                if waiting in (
                    "CreateContainerConfigError",
                    "CreateContainerError",
                    "RunContainerError",
                ):
                    return "container-error"
            for row in roles:
                role = row["name"]
                if "waiting" not in row["state"] and (
                    phase != "running"
                    or "terminated" in row["state"]
                    or scheduled_run
                    and now >= details.get("poll", 0)
                ):
                    records = list(events(job.log(pod, role)))
                    for record in records[seen.get(role, 0) :]:
                        print(role, json.dumps(record), flush=True)
                    seen[role] = len(records)
                    details[role] = records
            if scheduled_run and now >= details.get("poll", 0):
                details["poll"] = now + 3
                save_details(db, attempt, details)
            codes = [
                r["state"]["terminated"]["exitCode"]
                for r in roles + init
                if "terminated" in r["state"]
            ]
            if 44 in codes:
                return "missing-input"
            if any(c != 0 and c != 42 for c in codes):
                return "role-error"
            if 42 in codes:
                return "insufficient"
            if status["phase"] in ("Succeeded", "Failed"):
                if status["phase"] != "Succeeded" or (
                    not preparation
                    and not db.execute(
                        "SELECT 1 FROM runs WHERE project=%s AND id=%s AND state='completed'", key
                    ).fetchone()
                ):
                    if scheduled_run and status["phase"] == "Succeeded" and not preparation:
                        for record in [*details.get("policy", ()), *details.get("benchmark", ())]:
                            if record["event"] == "yield" and record.get("reason") in (
                                "paused",
                                "window",
                                "maintenance",
                                "priority",
                                "device",
                                "capacity",
                            ):
                                return record["reason"]
                    return "incomplete"
                return "succeeded"
            ready = (
                any("running" in r["state"] for r in roles)
                if clock.cpu
                else all(
                    any(e["event"] == "ready" for e in details.get(role, ()))
                    for role in (
                        c["name"] for c in job.body["spec"]["template"]["spec"]["containers"]
                    )
                )
            )
            stage = clock.observe(now, scheduled, allocated, ready)
            if stage != phase:
                phase = stage
                if phase == "running":
                    clear_event_warning(db, attempt, details)
                print(phase, job.pod_uid, round(now, 3), job.claim, flush=True)
                db.execute("UPDATE native_jobs SET phase=%s WHERE attempt=%s", (stage, attempt))
            if phase == "startup-timeout" or clock.stalled(
                now, progress["next_work_id"] if scheduled_run and not preparation else None
            ):
                return "startup-timeout" if phase == "startup-timeout" else "execution-timeout"
        yield


def monitor(db, key, attempt, job, clock, details, begin):
    polls = watch(db, key, attempt, job, clock, details, begin, preparation=clock.cpu)
    while True:
        try:
            next(polls)
        except StopIteration as end:
            return end.value
        time.sleep(0.4)


def execute(db, kube, trial, key, cpu, timeout, make_job=specification):
    attempt = uuid4().hex
    job = cluster.Job(kube, make_job(trial, key[1], attempt, cpu))
    details = {"input": trial.inputs.digest()}
    with db.transaction():
        trial.retained(authorize(db, key))
        if db.execute("SELECT 1 FROM native_jobs WHERE released IS NULL").fetchone():
            raise RuntimeError("inspect unreleased jobs first")
        db.execute(
            """INSERT INTO native_jobs (project,run_id,attempt,preparation,job_name,phase)
                     VALUES (%s,%s,%s,%s,%s,'creating')""",
            (*key, attempt, cpu, job.name),
        )
    begin = time.monotonic()
    print("creating", job.name, time.time(), flush=True)
    clock = Startup(cpu, timeout)
    outcome = "interrupted"
    try:
        job.create()
        db.execute("UPDATE native_jobs SET job_uid=%s WHERE attempt=%s", (job.uid, attempt))
        outcome = monitor(db, key, attempt, job, clock, details, begin)
    finally:
        details.update(asdict(clock), elapsed=time.monotonic() - begin, claim=job.claim)
        try:
            db.execute(
                "UPDATE instances SET valid_until=clock_timestamp() WHERE attempt_id=%s", (attempt,)
            )
        finally:
            job.release()
        details["released"] = time.monotonic() - begin
        release(db, key, attempt, cpu, outcome, details)
        print(outcome, job.name, asdict(clock), details["released"], flush=True)
    return outcome


def main(make_job=specification):
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    parser.add_argument("--timeout", default=45, type=int)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    trial = Trial.model_validate_json(Path("/config/trial.json").read_bytes())
    key = (trial.inputs.project, args.run_id)
    with (
        Database(os.environ["PG_DSN"]).session() as db,
        cluster.client(os.environ["KUBE_SERVER"], Path("/auth")) as kube,
    ):
        if not db.execute("SELECT pg_try_advisory_lock(581671) AS owned").fetchone()["owned"]:
            raise RuntimeError("trial slot in use")
        with db.transaction():
            trial.retained(authorize(db, key))
            latest = db.execute(
                """SELECT phase FROM native_jobs WHERE released IS NOT NULL
                 AND ((preparation AND phase='succeeded') OR phase IN ('missing-input','missing-image'))
                 AND details->>'input'=%s ORDER BY released DESC LIMIT 1""",
                (trial.inputs.digest(),),
            ).fetchone()
            ready = latest and latest["phase"] == "succeeded"
        if not ready and execute(db, kube, trial, key, True, args.timeout, make_job) != "succeeded":
            raise SystemExit(1)
        if (
            not args.prepare_only
            and execute(db, kube, trial, key, False, args.timeout, make_job) != "succeeded"
        ):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
