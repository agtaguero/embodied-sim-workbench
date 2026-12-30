"""Single-site scheduler. The PostgreSQL session owns all dispatch and reconciliation."""

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from apps.orchestrator.device import Device
from apps.orchestrator.trial import authorize, release, watch
from contracts.api.trial import Trial
from workbench.access import Denied
from workbench.datasets.service import for_run
from workbench.execution import cluster, queue
from workbench.execution.inspection import valid_cpu
from workbench.execution.jobs import Startup, specification
from workbench.storage.capacity import DispatchBudget, Full
from workbench.storage.database import Database


@dataclass
class Attempt:
    key: tuple
    attempt: str
    job: cluster.Job
    preparation: bool
    device: bool
    details: dict
    polls: object = None
    clock: Startup | None = None
    begin: float = 0
    outcome: str | None = None


class Scheduler:
    def __init__(self, db, kube, *, aging=300, timeout=None, budget=None, device=None, site=None):
        if not db.execute("SELECT pg_try_advisory_lock(581671) AS owned").fetchone()["owned"]:
            raise RuntimeError("another dispatcher owns the site")
        self.db, self.kube = db, kube
        self.aging, self.timeout = aging, timeout
        self.budget = budget
        self.device = device
        self.site = (site.inputs.project, site.digest()) if site else None
        self.active = {}

    def recover(self):
        rows = self.db.execute(
            "SELECT * FROM native_jobs WHERE released IS NULL ORDER BY started"
        ).fetchall()
        for row in rows:
            if not row["expected"]:
                raise RuntimeError("foreground job requires inspection")
            job = cluster.Job(self.kube, row["expected"])
            key = (row["project"], row["run_id"])
            attempt = row["attempt"]
            self.db.execute(
                "UPDATE instances SET valid_until=now() WHERE attempt_id=%s", (attempt,)
            )
            job.claim = row["details"].get("claim")
            job.recover(row["job_uid"], row["pod_uid"])
            current = Attempt(key, attempt, job, row["preparation"], row["device"], row["details"])
            self.active[attempt] = current
            self.stop(current, row["outcome"] or "interrupted")

    def register(self, lane):
        db = self.db
        device = lane == "device"
        preparation = lane == "prepare"
        with db.transaction():
            gate = db.execute("SELECT * FROM admission FOR SHARE").fetchone()
            if gate["mode"] != "open" or (device and gate["window_id"]):
                return
            if (
                self.site
                and not db.execute(
                    "SELECT 1 FROM active_bindings WHERE project=%s AND template=%s FOR SHARE",
                    self.site,
                ).fetchone()
            ):
                return
            row = queue.candidate(db, lane, self.aging, project=self.site[0] if self.site else None)
            if not row:
                return
            site = Trial.model_validate_json(row["site"])
            key = (row["project"], row["run_id"])
            try:
                request = authorize(db, key)
                dataset = None if row["gpu"] else for_run(db, *key)
                if row["gpu"]:
                    site.retained(request)
                elif not valid_cpu(site, request, dataset):
                    raise ValueError("invalid CPU recipe")
            except (Denied, ValueError):
                queue.finish(db, key, preparation, "input-withdrawn")
                return
            profile = site.profile(request)
            vectorized = bool(profile and request.config.evaluation.vectorized)
            if device and self.device:
                available = self.device.available(idle=True)
                minimum = profile.required_mib(vectorized) if profile else site.minimum_mib
                if available is None or available < minimum:
                    return
            if db.execute(queue.PENDING, key).fetchone():
                queue.finish(db, key, preparation, "pending-upload")
                return
            cursor = db.execute(
                "SELECT next_work_id FROM runs WHERE project=%s AND id=%s", key
            ).fetchone()
            start = next(
                i for i, w in enumerate(request.config.work) if w.work_id == cursor["next_work_id"]
            )
            attempt = uuid4().hex
            production = site.native(request)
            body = specification(
                site,
                key[1],
                attempt,
                preparation,
                data=not row["gpu"],
                dataset=bool(dataset),
                start=start,
                production=production,
                evaluation=profile,
                vectorized=vectorized,
            )
            job = cluster.Job(self.kube, body)
            info = {
                "input": site.bundle(request).digest(),
                "queue_seconds": row["waited"].total_seconds() if row["waited"] else None,
                "cursor": start,
            }
            if self.budget:
                try:
                    extra = dataset.workspace_bytes() if dataset else 0
                    self.budget.reserve(attempt, lane, production or profile or site, extra)
                except Full:
                    return
            db.execute(
                """INSERT INTO native_jobs(project,run_id,attempt,preparation,device,job_name,phase,expected,details)
              VALUES (%s,%s,%s,%s,%s,%s,'creating',%s,%s)""",
                (*key, attempt, preparation, device, job.name, json.dumps(body), json.dumps(info)),
            )
        clock = Startup.for_dispatch(device, profile, self.timeout)
        return Attempt(key, attempt, job, preparation, device, info, clock=clock)

    def start(self, item):
        job = item.job
        self.active[item.attempt] = item
        item.begin = time.monotonic()
        try:
            job.create()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 401, 403, 422) or not job.gone():
                raise
            self.complete(item, "admission-denied")
            return
        self.db.execute(
            "UPDATE native_jobs SET job_uid=%s WHERE attempt=%s", (job.uid, item.attempt)
        )
        item.polls = watch(
            self.db,
            item.key,
            item.attempt,
            job,
            item.clock,
            item.details,
            item.begin,
            preparation=item.preparation,
            scheduled_run=True,
        )

    def stop(self, item, reason):
        job = item.job
        if item.clock:
            item.details.update(asdict(item.clock), elapsed=time.monotonic() - item.begin)
        item.details["claim"] = job.claim
        with self.db.transaction():
            self.db.execute(
                "UPDATE instances SET valid_until=clock_timestamp() WHERE attempt_id=%s",
                (item.attempt,),
            )
            self.db.execute(
                """UPDATE native_jobs SET outcome=%s,phase='releasing',job_uid=%s,details=%s
                WHERE attempt=%s AND released IS NULL""",
                (reason, job.uid, json.dumps(item.details), item.attempt),
            )
        item.outcome = reason
        job.delete()

    def complete(self, item, reason):
        with self.db.transaction():
            release(self.db, item.key, item.attempt, item.preparation, reason, item.details)
            queue.finish(self.db, item.key, item.preparation, reason)
        # The Pod and claim are gone. An outstanding publisher still owns its budget.
        if self.budget and not self.db.execute(queue.PENDING, item.key).fetchone():
            self.budget.release(item.attempt)
        del self.active[item.attempt]

    def step(self):
        for item in list(self.active.values()):
            if item.outcome:
                if item.job.gone():
                    self.complete(item, item.outcome)
                continue
            reason = None
            if item.device:
                if self.device:
                    available = self.device.available(idle=False)
                    if available is not None and available < 2048:
                        self.stop(item, "memory-limit")
                        continue
                    if available is None or available < 3072:
                        reason = "device"
                if self.budget:
                    try:
                        self.budget.recheck(item.attempt)
                    except Full:
                        reason = "capacity"
            with self.db.transaction():
                queue.boundary(self.db, item.key, item.device, self.aging, constraint=reason)
            try:
                next(item.polls)
            except StopIteration as end:
                self.stop(item, end.value)
        for lane in ("prepare", "cpu", "device"):
            if any(
                (a.preparation, a.device) == (lane == "prepare", lane == "device")
                for a in self.active.values()
            ):
                continue
            if item := self.register(lane):
                self.start(item)


def main():
    with (
        Database(os.environ["PG_DSN"]).session() as db,
        cluster.client(os.environ["KUBE_SERVER"], Path("/auth")) as kube,
    ):
        config = json.loads(Path("/config/capacity.json").read_bytes())
        budget = DispatchBudget(config)
        scheduler = Scheduler(
            db,
            kube,
            aging=int(os.environ.get("AGING_SECONDS", "300")),
            budget=budget,
            device=Device(**config["device"]),
            site=Trial.model_validate_json(Path("/config/trial.json").read_bytes()),
        )
        scheduler.recover()
        while True:
            scheduler.step()
            time.sleep(0.5)


if __name__ == "__main__":
    main()
