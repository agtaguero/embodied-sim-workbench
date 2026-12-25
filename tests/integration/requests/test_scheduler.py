import json
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api import create_app
from apps.orchestrator.scheduler import Scheduler
from apps.orchestrator.trial import bind, release
from contracts.api import Manifest, Upload
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Member
from contracts.execution import Assignment, Binding
from workbench.access import Conflict, Pod
from workbench.execution import gates, queue, retention
from workers.data.inspect_file import inspect

from .test_runs import prepare


@pytest.fixture
def enabled(site, request_body):
    ref = request_body.config.task
    data = Member(path="data", size=1, sha256=ref.sha256)
    roles = {
        p.role: "local/image@sha256:" + p.image_sha256 for p in request_body.config.participants
    }
    inputs = Inputs(
        project=site.project,
        node="node",
        namespace="lab",
        account="worker",
        code=ref.sha256,
        images={**roles, "data": "local/data@sha256:" + ref.sha256},
        files=Manifest(members=(data,)),
    )
    default = request_body.model_copy(
        update={"requirements": request_body.requirements.model_copy(update={"gpus": 1})}
    )
    selected = default.model_copy(
        update={"config": default.config.model_copy(update={"protocol": default.sources[0]})}
    )
    trial = Trial(
        inputs=inputs,
        default=default,
        selected=selected,
        root="/lab",
        minimum_mib=14000,
        control_url="https://test",
        recipe=ref,
    )
    with TestClient(create_app(site.registry, site.tokens.get, site=trial)) as api:
        site.api = api
        yield trial
    with site.db.session() as db:
        db.execute("UPDATE admission SET mode='open',window_id=NULL,window_until=NULL")
        db.execute("UPDATE dispatch SET paused=true WHERE project=%s", (site.project,))


def registered(site, db, lane):
    item = Scheduler(db, None).register(lane)
    assert item and item.key[0] == site.project
    return item


def free(db, item, reason):
    with db.transaction():
        release(db, item.key, item.attempt, item.preparation, reason, {})
        queue.finish(db, item.key, item.preparation, reason)


def test_age_order_waiting_controls_and_window(site, enabled):
    ids = [
        site.call("PUT", f"requests/t{i}?interactive={int(i == 1)}", enabled.default)["run_id"]
        for i in range(3)
    ]
    expected = site.call("GET", "runs?limit=2")
    assert [r["run_id"] for r in expected] == ids[:0:-1]
    assert [r["run_id"] for r in site.call("GET", f"runs?before={expected[1]['seq']}")] == ids[:1]
    site.call("GET", "runs", who="other", code=403)
    site.call("PUT", "requests/t0?interactive=true", enabled.default, code=409)
    with site.db.session() as db:
        assert queue.candidate(db, "device", 1) is None
        for _ in ids:
            item = registered(site, db, "prepare")
            assert not item.job.body["spec"]["template"]["spec"].get("resourceClaims")
            free(db, item, "succeeded")
        assert queue.candidate(db, "device", 300)["run_id"] == ids[1]
        db.execute(
            "UPDATE dispatch SET ready_at=now()-interval '1 hour' WHERE run_id=%s", (ids[0],)
        )
        assert queue.candidate(db, "device", 300)["run_id"] == ids[0]
        site.call("POST", f"runs/{ids[0]}/actions/pause", who="reader", code=403)
        site.call("POST", f"runs/{ids[0]}/actions/pause")
        assert gates.window(db, "accept", seconds=5) == "ready"
        assert not Scheduler(db, None).register("device")
        with pytest.raises(Conflict):
            gates.window(db, "other", seconds=10)
        db.execute("UPDATE admission SET window_until=now()")
        assert gates.window(db, "accept") == "expired"
        assert not Scheduler(db, None).register("device")
        gates.window(db, "accept", released=True)
        first = registered(site, db, "device")
        assert first.key[1] == ids[1]
        assert gates.window(db, "handover", seconds=60) == "draining"
        assert queue.boundary(db, first.key, True, 100) == "window"
        site.call("POST", f"runs/{ids[1]}/cancel")
        free(db, first, "cancelled")
        gates.window(db, "handover", released=True)
        assert site.call("GET", f"runs/{ids[0]}/status")["paused"]
        assert site.call("GET", f"runs/{ids[1]}")["state"] == "cancelled"


def test_resume_two_attempts_idempotency_and_late_callback(site, enabled):
    run = site.call("PUT", "requests/one", enabled.default)
    path = "runs/" + run["run_id"]
    with site.db.session() as db:
        free(db, registered(site, db, "prepare"), "succeeded")
        for i in range(2):
            item = registered(site, db, "device")
            assert item.details["cursor"] == i
            uid = uuid4().hex
            site.tokens["worker"] = Pod(uid)
            bind(db, item.key, item.attempt, uid, False)
            binding = Binding(
                project_id=site.project,
                run_id=run["run_id"],
                attempt_id=item.attempt,
                pod_uid=uid,
                config_sha256=run["config_sha256"],
            )
            expected = prepare(site, binding, i)
            if not i:
                site.call("POST", path + "/actions/pause")
                assert queue.boundary(db, item.key, True, 100) == "paused"
            for _ in range(2):
                assert site.call("POST", f"uploads/part{i}/commit", who="worker") == expected
            free(db, item, "paused" if i == 0 else "succeeded")
            site.call("POST", f"uploads/part{i}/commit", who="worker", code=403)
            if not i:
                assert queue.candidate(db, "device", 1) is None
                site.call("POST", path + "/actions/resume")
        result = site.call("GET", path)
        assert result["state"] == "completed"
        assert [r["batch"]["batch_index"] for r in result["results"]] == [0, 1]
        assert len(site.call("GET", path + "/status")["attempts"]) == 3


def test_pending_upload_blocks_retry_and_maintenance(site, enabled):
    run = site.call("PUT", "requests/one", enabled.default)
    path = "runs/" + run["run_id"]
    with site.db.session() as db:
        free(db, registered(site, db, "prepare"), "succeeded")
        item = registered(site, db, "device")
        uid = site.tokens["worker"].uid
        bind(db, item.key, item.attempt, uid, False)
        prepare(
            site,
            Binding(
                project_id=site.project,
                run_id=run["run_id"],
                attempt_id=item.attempt,
                pod_uid=uid,
                config_sha256=run["config_sha256"],
            ),
        )
        gates.maintenance(db, "draining")
        site.call("PUT", "requests/late", enabled.default, code=409)
        with pytest.raises(Conflict):
            gates.maintenance(db, "closed")
        free(db, item, "interrupted")
        gates.maintenance(db, "open")
        assert site.call("GET", path + "/status")["uploads"] == ["part0"]
        site.call("POST", path + "/actions/retry", code=409)
        site.call("POST", "uploads/part0/commit", who="worker", code=403)


def test_uploaded_cpu_task_and_checked_collection(site, enabled, tmp_path):
    data = b"input"
    member = Member(path="input.bin", size=len(data), sha256=sha256(data).hexdigest())
    asset = Upload(kind="material", manifest=Manifest(members=(member,)))
    site.call("PUT", "uploads/sample", asset)
    site.stage("sample", data)
    version = site.call("POST", "uploads/sample/commit")
    run = site.call("PUT", "inspections/inspect", version)
    with site.db.session() as db:
        item = registered(site, db, "cpu")
        pod = item.job.body["spec"]["template"]["spec"]
        assert "resourceClaims" not in pod and len(pod["containers"]) == 1
        uid = site.tokens["worker"].uid
        bind(db, item.key, item.attempt, uid, False)
        task = Assignment.model_validate_json(
            json.dumps(
                {
                    "schema_version": "execution/1",
                    "kind": "task",
                    "config": run["request"]["config"],
                    "binding": dict(
                        project_id=site.project,
                        run_id=run["run_id"],
                        attempt_id=item.attempt,
                        pod_uid=uid,
                        config_sha256=run["config_sha256"],
                    ),
                }
            )
        )
        with pytest.raises(ValueError):
            inspect(tmp_path, task, member, b"other")
        batch = inspect(tmp_path, task, member, data)
        site.call("PUT", "batches/report", batch, who="worker")
        report = (tmp_path / "summary.json").read_bytes()
        site.stage("report", report, who="worker")
        result = site.call("POST", "uploads/report/commit", who="worker")
        free(db, item, "succeeded")
        assert site.call("GET", "versions/report/members/0?sha256=" + result["sha256"]) == report
        assert site.call("GET", "versions/report")["produced_by"] == run["run_id"]
        site.call("DELETE", "versions/report")
        db.execute(
            "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
            (site.project,),
        )
        retention.schedule(db, site.project, site.tokens["owner"], "report")
        assert retention.sweep(site.registry)
        assert site.call("GET", "versions/report")["state"] == "released"
        retention.schedule(db, site.project, site.tokens["owner"], "report")
        assert retention.sweep(site.registry)
        assert not retention.sweep(site.registry)
