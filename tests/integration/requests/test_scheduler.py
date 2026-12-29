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
from workers.data import prepare as preparation
from workers.data.inspect_file import inspect

from .test_runs import prepare


@pytest.fixture
def enabled(site, request_body):
    ref = request_body.config.task
    data = Member(path="data", size=1, sha256=sha256(b"a").hexdigest())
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
    with site.db.session() as db:
        gates.activate(db, trial)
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
        site.call("PUT", "versions/report/collection?discard=false", who="reader", code=403)
        site.call("PUT", "versions/report/collection?discard=false", who="owner", code=202)
        assert retention.sweep(site.registry)
        assert site.call("GET", "versions/report")["state"] == "released"
        retention.schedule(db, site.project, site.tokens["owner"], "report")
        assert retention.sweep(site.registry)
        assert not retention.sweep(site.registry)


def test_binding_switch_preserves_paused_work_and_blocks_old_writes(site, enabled):
    before = site.call("PUT", "requests/before", enabled.default)["run_id"]
    site.call("POST", f"runs/{before}/actions/pause")
    changed = enabled.model_copy(update={"minimum_mib": enabled.minimum_mib + 128})
    with site.db.session() as db:
        with pytest.raises(Conflict):
            gates.activate(db, changed, "0" * 64)
        gates.activate(db, changed, enabled.digest())
        site.call("PUT", "requests/stale", enabled.default, code=409)
        with db.transaction():
            after = queue.enqueue(
                db, site.project, site.tokens["owner"], "after", changed.default, changed
            )
        site.call("POST", f"runs/{before}/actions/resume")
        assert Scheduler(db, None, site=enabled).register("prepare") is None
        scheduler = Scheduler(db, None, site=changed)
        item = scheduler.register("prepare")
        assert item.key[1] == before
        free(db, item, "succeeded")
        item = scheduler.register("prepare")
        assert item.key[1] == after.run_id
        free(db, item, "succeeded")
        values = db.execute(
            "SELECT site FROM dispatch WHERE project=%s ORDER BY seq", (site.project,)
        ).fetchall()
        assert [Trial.model_validate_json(v["site"]) for v in values] == [enabled, changed]
        gates.activate(db, enabled, changed.digest())
        assert scheduler.register("device") is None


def test_device_capacity_and_priority_yield(site, enabled, tmp_path):
    import time

    from apps.orchestrator.device import Device
    from workbench.storage.capacity import Full, save

    class NoSpace:
        def reserve(self, *args):
            raise Full

    site.call("PUT", "requests/a", enabled.default)
    observation = tmp_path / "device"
    with site.db.session() as db:
        free(db, registered(site, db, "prepare"), "succeeded")
        scheduler = Scheduler(db, None, device=Device(observation, "expected"))
        assert scheduler.register("device") is None
        for fields in (
            dict(idle=False),
            dict(uuid="other"),
            dict(sampled=time.time() - 30),
            dict(free=enabled.minimum_mib - 1),
            dict(sampled=time.time() + 60),
        ):
            value = dict(sampled=time.time(), uuid="expected", idle=True, free=enabled.minimum_mib)
            save(observation, {**value, **fields})
            assert scheduler.register("device") is None
        save(observation, value)
        assert Scheduler(db, None, budget=NoSpace()).register("device") is None
        item = scheduler.register("device")
        site.call("PUT", "requests/b?interactive=true", enabled.default)
        free(db, registered(site, db, "prepare"), "succeeded")
        assert queue.boundary(db, item.key, True, 600) == "priority"
        assert queue.boundary(db, item.key, True, 600, constraint="capacity") == "capacity"
        gates.maintenance(db, "draining")
        site.call("POST", "runs/" + item.key[1] + "/actions/pause")
        assert queue.boundary(db, item.key, True, 600) == "paused"
        free(db, item, "maintenance")
        db.execute("UPDATE admission SET mode='closed'")
        with pytest.raises(Conflict):
            gates.window(db, "late", seconds=5)
        site.call("POST", "runs/" + item.key[1] + "/actions/resume", code=409)
        gates.maintenance(db, "open")
        assert site.call("GET", "runs/" + item.key[1] + "/status")["paused"]


def test_spurious_pod_and_revoked_owner_cannot_publish(site, enabled):
    run = site.call("PUT", "requests/one", enabled.default)
    with site.db.session() as db:
        free(db, registered(site, db, "prepare"), "succeeded")
        item = registered(site, db, "device")
        uid = site.tokens["worker"].uid
        bind(db, item.key, item.attempt, uid, False)
        with pytest.raises(ValueError):
            bind(db, item.key, item.attempt, uuid4().hex, False)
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
        site.tokens["unrelated"] = Pod(uuid4().hex)
        site.call("POST", "uploads/part0/commit", who="unrelated", code=403)
        db.execute(
            "UPDATE project_members SET access='reader' WHERE project=%s AND subject=%s",
            (site.project, site.tokens["owner"].subject),
        )
        site.call("POST", "uploads/part0/commit", who="worker", code=403)
        free(db, item, "interrupted")
        assert not site.call("GET", "runs/" + run["run_id"])["results"]


def trial_api(site, template, monkeypatch, tmp_path):
    from apps.api import trial

    (tmp_path / "config").mkdir()
    (tmp_path / "auth").mkdir()
    (tmp_path / "config/trial.json").write_bytes(template.canonical_bytes())
    (tmp_path / "auth/user").write_text("local")
    (tmp_path / "auth/s3.json").write_text("{}")
    monkeypatch.setattr(trial, "Path", lambda name: tmp_path / name.lstrip("/"))
    monkeypatch.setattr(trial, "database", lambda: site.db)
    monkeypatch.setattr(trial, "make_registry", lambda *args: site.registry)
    monkeypatch.setenv("KUBE_SERVER", "https://kube.test")
    monkeypatch.setattr(trial.cluster, "client", lambda *args: None)
    return trial.application()


@pytest.mark.parametrize("cached", [False, True])
def test_preparation_uses_queued_inputs_after_template_switch(
    site, enabled, monkeypatch, tmp_path, cached
):
    original = tmp_path / "original"
    cache = tmp_path / "cache"
    original.mkdir()
    cache.mkdir()
    (original / "data").write_bytes(b"a")
    before = site.call("PUT", "requests/before", enabled.default)["run_id"]
    if cached:
        assert preparation.prepare(enabled.inputs, original, cache) == "prepared"
        (original / "data").unlink()

    (original / "new").write_bytes(b"b")
    files = Manifest(members=(Member.measure(original, "new"),))
    changed = enabled.model_copy(
        update={"inputs": enabled.inputs.model_copy(update={"files": files})}
    )
    app = trial_api(site, changed, monkeypatch, tmp_path)
    # Same root. The current file can no longer describe the queued run.
    (tmp_path / "config/inputs.json").write_bytes(changed.inputs.canonical_bytes())
    monkeypatch.setattr(preparation, "Path", lambda name: tmp_path / name.lstrip("/"))

    def review(kube, token, namespace, account):
        assert (namespace, account) == (enabled.inputs.namespace, "prepare")
        return Pod(token)

    monkeypatch.setattr("apps.api.trial.cluster.review", review)
    with site.db.session() as db, TestClient(app) as api:
        monkeypatch.setattr(
            preparation, "authorized", lambda path: api.get(path).raise_for_status().json()
        )
        gates.activate(db, changed, enabled.digest())
        with db.transaction():
            after = queue.enqueue(
                db, site.project, site.tokens["owner"], "after", changed.default, changed
            )
        scheduler = Scheduler(db, None, site=changed)
        for run_id, inputs in ((before, enabled.inputs), (after.run_id, changed.inputs)):
            item = scheduler.register("prepare")
            assert item.key[1] == run_id
            uid = uuid4().hex
            bind(db, item.key, item.attempt, uid, True)
            pod = item.job.body["spec"]["template"]["spec"]
            env = {v["name"]: v.get("value") for v in pod["containers"][0]["env"]}
            assert env["BUNDLE_KEY"] == inputs.digest()
            monkeypatch.setenv("BUNDLE_KEY", env["BUNDLE_KEY"])
            monkeypatch.setenv("POD_UID", uid)
            api.headers["Authorization"] = "Bearer " + uid
            assert api.get("/preparation").json() == {"key": inputs.digest(), "pod": uid}
            preparation.main()
            bundle = cache / inputs.digest()
            assert (bundle / "ready").read_text() == inputs.digest()
            inputs.files.members[0].verify(bundle)
            free(db, item, "succeeded")
            assert api.get("/preparation?include_inputs=true").status_code == 425


def test_gateway_can_restart_read_only_when_closed(site, enabled, monkeypatch, tmp_path):
    from apps.web.gateway import gateway

    app = trial_api(site, enabled, monkeypatch, tmp_path)
    origin = "http://127.0.0.1:8111"
    with site.db.session() as db:
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (site.project,))
        db.execute("UPDATE admission SET mode='closed'")
    with (
        TestClient(app, headers={"Authorization": "Bearer local"}) as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"), base_url=origin
        ) as web,
    ):
        assert web.get("/api/runs").json() == []
        assert (
            web.put(
                "/api/requests/closed", headers={"Origin": origin}, json={"keep": False}
            ).status_code
            == 409
        )


@pytest.mark.parametrize("failure", ["missing-input", "missing-image"])
def test_only_one_automatic_repair_after_confirmed_loss(site, enabled, failure):
    run = site.call("PUT", "requests/one", enabled.default)
    with site.db.session() as db:
        for _ in range(2):
            free(db, registered(site, db, "prepare"), "succeeded")
            free(db, registered(site, db, "device"), failure)
        assert not Scheduler(db, None).register("prepare")
        assert not Scheduler(db, None).register("device")
        assert site.call("GET", "runs/" + run["run_id"] + "/status")["failure"] == failure
