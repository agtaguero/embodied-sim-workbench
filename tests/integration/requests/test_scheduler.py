import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.scheduler import Scheduler
from apps.orchestrator.trial import bind, release
from contracts.api import Manifest, Upload
from contracts.api.trial import Trial
from contracts.artifacts import Member
from contracts.execution import Assignment, Binding
from workbench.access import Conflict, Pod
from workbench.execution import cluster, gates, queue, retention
from workers.data import prepare as preparation
from workers.data.inspect_file import inspect

from .test_runs import prepare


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


@pytest.mark.parametrize("signal", ["FailedCreate", "FailureTarget", "Failed"])
def test_no_pod_creation_failure_reclaims_job_before_manual_retry(
    site, enabled, signal, monkeypatch
):
    run_id = site.call("PUT", "requests/one", enabled.default)["run_id"]
    uid = uuid4().hex
    conditions = [{"type": "Failed", "status": "False"}]
    events = [{"involvedObject": {"uid": "old"}, "reason": "FailedCreate"}]
    claims = []
    deleted = False
    gone = False

    def respond(request):
        nonlocal deleted
        path = request.url.path
        if request.method == "POST":
            assert path.endswith("/jobs")
            body = json.loads(request.content)
            body["metadata"]["uid"] = uid
            return httpx.Response(201, json=body)
        if request.method == "DELETE":
            assert path.endswith("/jobs/" + job.name)
            assert json.loads(request.content) == {
                "propagationPolicy": "Foreground",
                "preconditions": {"uid": uid},
            }
            deleted = True
            return httpx.Response(202)
        if path.endswith("/jobs/" + job.name):
            if gone:
                return httpx.Response(404)
            body = {**job.body, "metadata": {**job.body["metadata"], "uid": uid}}
            return httpx.Response(200, json={**body, "status": {"conditions": conditions}})
        if path.endswith("/events"):
            assert request.url.params["fieldSelector"] == "involvedObject.uid=" + uid
            return httpx.Response(200, json={"items": events})
        if path.endswith("/resourceclaims"):
            return httpx.Response(200, json={"items": claims})
        assert path.endswith("/pods")
        return httpx.Response(200, json={"items": []})

    budget = Mock()
    with (
        site.db.session() as db,
        httpx.Client(transport=httpx.MockTransport(respond), base_url="https://kube.test") as kube,
    ):
        scheduler = Scheduler(db, kube, timeout=1, budget=budget, site=enabled)
        free(db, registered(site, db, "prepare"), "succeeded")
        item = scheduler.register("device")
        job = item.job
        scheduler.start(item)
        clock = Mock()
        clock.monotonic.return_value = item.begin + 600
        monkeypatch.setattr("apps.orchestrator.trial.time", clock)
        scheduler.step()
        assert not deleted and item.clock.start is None
        if signal == "FailedCreate":
            events.append(
                {"involvedObject": {"uid": uid}, "reason": "FailedCreate", "message": "private"}
            )
            failure = "pod-create-failed"
        else:
            conditions.append({"type": signal, "status": "True", "reason": "BackoffLimitExceeded"})
            failure = "job-failed"
        # Recovery still needs to verify and remove a Job that failed before binding.
        recovered = cluster.Job(kube, job.body)
        with pytest.raises(RuntimeError, match="identity changed"):
            recovered.recover("replaced", None)
        recovered.recover(uid, None)
        assert recovered.uid == uid and recovered.pod_uid is None
        clock.monotonic.return_value += 4
        scheduler.step()
        assert deleted and item.outcome == failure
        if signal == "FailedCreate":
            [event] = item.details["job_events"]
            assert event == {"reason": "FailedCreate", "count": 1, "time": None}
        else:
            assert item.details["job_failure"] == "BackoffLimitExceeded"
        scheduler.step()
        assert item.attempt in scheduler.active
        budget.release.assert_not_called()
        path = "runs/" + run_id
        site.call("POST", path + "/actions/retry", code=409)
        # A delayed claim may be the only evidence of a Pod we never saw.
        gone = True
        owner = dict(kind="Pod", name=job.name + "-abcde", uid=uuid4().hex)
        claims.append({"metadata": {"name": "one", "ownerReferences": [owner]}})
        scheduler.step()
        assert item.attempt in scheduler.active
        budget.release.assert_not_called()
        consumer = dict(resource="pods", name=owner["name"], uid=owner["uid"])
        claims[:] = [{"metadata": {"name": "two"}, "status": {"reservedFor": [consumer]}}]
        scheduler.step()
        assert item.attempt in scheduler.active
        budget.release.assert_not_called()
        consumer.update(name="trial-" + uuid4().hex + "-abcde", uid=uuid4().hex)
        scheduler.step()
        assert not scheduler.active
        budget.release.assert_called_once_with(item.attempt)
        status = site.call("GET", path + "/status")
        assert status["failure"] == failure
        attempt = status["attempts"][0]
        assert attempt["released"] and attempt["job_uid"] == uid and attempt["pod_uid"] is None
        site.call("POST", path + "/actions/retry")
        assert queue.candidate(db, "device", 1, project=site.project)["run_id"] == run_id


@pytest.fixture
def waiting_job(site, enabled, monkeypatch):
    site.call("PUT", "requests/poll", enabled.default)
    state = SimpleNamespace(pods=[], fault=None, events=Mock())

    def respond(request):
        assert request.method == "GET"
        path = request.url.path
        if state.fault and state.fault[0] in path.split("/"):
            return httpx.Response(state.fault[1])
        if path == job.jobs + "/" + job.name:
            return httpx.Response(200, json={"metadata": {"uid": job.uid}})
        if path == job.pods:
            return httpx.Response(200, json={"items": state.pods})
        assert path == job.events and request.extensions["timeout"]["read"] == 2
        uid = job.pod_uid or job.uid
        assert request.url.params["fieldSelector"] == "involvedObject.uid=" + uid
        return state.events(uid)

    with (
        site.db.session() as db,
        httpx.Client(transport=httpx.MockTransport(respond), base_url="https://kube.test") as kube,
    ):
        scheduler = Scheduler(db, kube, site=enabled, timeout=1)
        item = scheduler.register("prepare")
        job = item.job
        job.uid = uuid4().hex
        monkeypatch.setattr(job, "create", lambda: None)
        pod = {
            "metadata": {
                "uid": uuid4().hex,
                "ownerReferences": [{"controller": True, "uid": job.uid}],
            },
            "spec": job.body["spec"]["template"]["spec"],
            "status": {"phase": "Pending"},
        }
        scheduler.start(item)
        yield scheduler, item, state, pod
        free(db, item, "interrupted")


@pytest.mark.parametrize("valid", [True, False])
def test_transient_failed_create_rechecks_pod_identity(waiting_job, valid):
    scheduler, item, state, pod = waiting_job
    if not valid:
        pod["metadata"]["ownerReferences"][0]["uid"] = "unrelated"

    def events(uid):
        if not state.pods:
            # The controller recovered between the first list and the event lookup.
            state.pods.append(pod)
            row = {"involvedObject": {"uid": uid}, "reason": "FailedCreate"}
            return httpx.Response(200, json={"items": [row]})
        assert uid == pod["metadata"]["uid"]
        return httpx.Response(200, json={"items": []})

    state.events.side_effect = events
    if valid:
        scheduler.step()
        assert item.job.pod_uid == pod["metadata"]["uid"] and item.details["events"] == []
    else:
        with pytest.raises(RuntimeError, match="unverified Pod"):
            scheduler.step()
        assert item.job.pod_uid is None
    assert item.clock.start is None and item.outcome is None


@pytest.mark.parametrize("fault", [429, 503, httpx.ReadTimeout, httpx.RemoteProtocolError])
@pytest.mark.parametrize("pending", [False, True])
def test_optional_events_back_off_without_blocking_pod_discovery(
    site, waiting_job, monkeypatch, fault, pending
):
    scheduler, item, state, pod = waiting_job
    if pending:
        state.pods.append(pod)

    def events(uid):
        if state.events.call_count <= 2:
            if isinstance(fault, type):
                raise fault("private details")
            headers = {"Retry-After": "9"} if fault == 429 else {}
            return httpx.Response(fault, headers=headers, text="private error")
        row = {"involvedObject": {"uid": uid}, "reason": "FailedScheduling", "message": "private"}
        return httpx.Response(200, json={"items": [row]})

    state.events.side_effect = events
    clock = Mock()
    clock.monotonic.return_value = item.begin + 600
    clock.time.return_value = 12345
    monkeypatch.setattr("apps.orchestrator.trial.time", clock)
    key = "events" if pending else "job_events"
    item.details[key] = [{"reason": "NodeLost" if pending else "FailedCreate"}]
    scheduler.step()
    assert item.details[key] == []
    assert state.events.call_count == 1
    assert item.outcome is None and item.clock.start is None
    delay = 9 if fault == 429 else 3
    clock.monotonic.return_value += delay - 1
    scheduler.step()
    assert state.events.call_count == 1
    clock.monotonic.return_value += 1
    scheduler.step()
    assert state.events.call_count == 2
    clock.monotonic.return_value += 4
    scheduler.step()
    assert state.events.call_count == 2 and item.outcome is None
    status = site.call("GET", "runs/" + item.key[1] + "/status")
    [warning] = status["attempts"][0]["log"]
    assert warning["role"] == "scheduler" and "Events" in warning["event"]
    assert (fault.__name__ if isinstance(fault, type) else str(fault)) in warning["event"]
    clock.monotonic.return_value += 60
    scheduler.step()
    assert state.events.call_count == 3 and item.details["log"] == []
    assert item.details[key][0]["reason"] == "FailedScheduling"
    assert "private" not in json.dumps(item.details)
    assert item.outcome is None and item.clock.start is None


@pytest.mark.parametrize(
    ("target", "code"),
    [("events", 401), ("events", 403), ("events", 422), ("jobs", 503), ("pods", 429)],
)
def test_permanent_events_errors_and_identity_failures_propagate(waiting_job, target, code):
    scheduler, item, state, _ = waiting_job
    state.fault = (target, code)
    with pytest.raises(httpx.HTTPStatusError) as error:
        scheduler.step()
    assert error.value.response.status_code == code
    assert item.outcome is None and item.job.pod_uid is None


@pytest.mark.parametrize("ready", [False, True])
def test_mount_events_keep_classification_without_logging_raw_messages(waiting_job, ready):
    _, item, state, pod = waiting_job
    state.pods.append(pod)
    row = {
        "involvedObject": {"uid": pod["metadata"]["uid"]},
        "reason": "FailedMount",
        "message": "private /ready/inputs" if ready else "private /other",
    }
    state.events.return_value = httpx.Response(200, json={"items": [row]})
    with pytest.raises(StopIteration) as end:
        next(item.polls)
    assert end.value.value == ("missing-input" if ready else "volume-error")
    assert "private" not in json.dumps(item.details)


def test_job_backoff_does_not_hide_new_pod_mount_error(waiting_job):
    _, item, state, pod = waiting_job
    row = {
        "involvedObject": {"uid": pod["metadata"]["uid"]},
        "reason": "FailedMount",
        "message": "private /ready/inputs",
    }
    state.events.side_effect = [
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(200, json={"items": [row]}),
    ]
    next(item.polls)
    pod["status"]["conditions"] = [{"type": "PodScheduled", "status": "True"}]
    state.pods.append(pod)
    with pytest.raises(StopIteration) as end:
        next(item.polls)
    assert end.value.value == "missing-input"
    assert [call.args[0] for call in state.events.call_args_list] == [
        item.job.uid,
        item.job.pod_uid,
    ]
    assert "event_warning" not in item.details and "private" not in json.dumps(item.details)


def test_ready_stops_pending_event_retries(site, waiting_job, monkeypatch):
    _, item, state, pod = waiting_job
    state.pods.append(pod)
    state.events.return_value = httpx.Response(503)
    monkeypatch.setattr(item.job, "log", lambda *args: "")
    next(item.polls)
    assert "event_warning" in item.details
    pod["status"].update(
        phase="Running",
        conditions=[{"type": "PodScheduled", "status": "True"}],
        containerStatuses=[{"name": "data", "state": {"running": {}}}],
    )
    next(item.polls)
    assert item.clock.ready is not None
    assert state.events.call_count == 1
    assert "event_warning" not in item.details and "event_errors" not in item.details
    status = site.call("GET", "runs/" + item.key[1] + "/status")
    assert not status["attempts"][0]["log"]
