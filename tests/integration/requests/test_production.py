"""Native scheduling, live control and ownership against the real request store."""

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api import create_app
from apps.orchestrator.trial import bind
from apps.web.gateway import gateway
from contracts.api import Manifest, Upload
from contracts.api.production import Recipe
from contracts.api.trial import Trial
from contracts.artifacts import Member
from workbench.access import Pod
from workbench.benchmarks import libero, production
from workbench.benchmarks.libero_tasks import LIBERO_COMMIT
from workbench.execution import gates, queue
from workbench.storage.content import Entry

from .test_scheduler import free, registered, trial_api


@pytest.fixture
def native_site(site, enabled, tmp_path):
    recipe = Recipe(
        schema_version="production/1",
        benchmark="libero",
        recording_seconds=120,
        task=libero.TASK,
        seed=7,
        revision=LIBERO_COMMIT,
        limit=80,
        split="train",
    )
    (tmp_path / "recipe.json").write_bytes(recipe.canonical_bytes())
    manifest = Manifest(members=(Member.measure(tmp_path, "recipe.json"),))
    site.registry.catalog[site.project, "fixtures", "protocol"] = Entry(
        tmp_path, Upload(kind="material", manifest=manifest)
    )
    site.call(
        "PUT",
        "versions/recipe/external",
        {"library": "fixtures", "entry": "protocol", "sha256": recipe.digest()},
    )
    versions = {
        k: enabled.default.config.task
        for k in ("task", "initial", "environment", "benchmark", "data")
    }
    versions["protocol"] = manifest.version("recipe")
    files = Manifest(
        members=tuple(Member(path=k, sha256=h, size=1) for k, h in production.CAPTURE_FILES.items())
    )
    inputs = enabled.inputs.model_copy(
        update={
            "images": {k: enabled.inputs.images[k] for k in ("benchmark", "data")},
            "files": files,
        }
    )
    native = production.bind(
        recipe, inputs, versions, libero.layout(), libero.TASK.replace("_", " ")
    )
    template = Trial.model_validate_json(
        enabled.model_copy(update={"production": (native,)}).canonical_bytes()
    )
    with site.db.session() as db:
        gates.activate(db, template, enabled.digest())
    with TestClient(create_app(site.registry, site.tokens.get, site=template)) as api:
        site.api = api
        yield template


def test_only_the_live_pod_and_its_owner_may_drive(site, native_site):
    (plan,) = native_site.production
    catalog = site.call("GET", "production")
    assert [i["id"] for i in catalog if not i["reason"]] == ["libero"]
    assert not any(i["digest"] for i in catalog[1:])
    path = "production/" + plan.digest() + "/new"
    site.call("PUT", "production/other/new", code=409)
    site.call("PUT", "production/" + plan.recipe.digest() + "/new", code=409)
    site.call("PUT", path, who="reader", code=403)
    info = site.call("PUT", path)
    assert site.call("PUT", path) == info
    assert info["request"]["config"]["policy"] is None
    assert site.call("GET", "runs")[0]["action_source"] == "operator"
    url = "runs/" + info["run_id"]
    site.call("GET", url + "/preview", code=404)
    with site.db.session() as db:
        prep = registered(site, db, "prepare")
        spec = prep.job.body["spec"]["template"]["spec"]
        assert [i["name"] for i in spec["initContainers"]] == ["fetch-benchmark"]
        free(db, prep, "succeeded")
        job = registered(site, db, "device")
        pod = job.job.body["spec"]["template"]["spec"]
        assert [c["name"] for c in pod["containers"]] == ["benchmark", "data"]
        for role in pod["containers"]:
            assert ("claims" in role["resources"]) == (role["name"] == "benchmark")
            env = {e["name"]: e.get("value") for e in role["env"]}
            assert env["BUNDLE_KEY"] == plan.inputs.digest()
        assert not any("policy" in v["name"] for v in pod["volumes"])
        uid = uuid4().hex
        bind(db, job.key, job.attempt, uid, False)
        frame = dict(
            attempt=job.attempt,
            sequence=0,
            phase="preview",
            recording_seconds=120,
            steps=0,
            limit=80,
            jpeg="/9j/2Q==",
        )
        site.call("POST", url + "/exchange", frame, who="worker", code=403)
        site.tokens["worker"] = Pod(uid)
        site.call("POST", url + "/exchange", frame, who="worker")
        site.call("GET", url + "/preview", who="editor", code=403)
        site.call("GET", url + "/preview", who="worker", code=403)
        assert site.call("GET", url + "/preview") == frame
        cmd = dict(
            attempt=job.attempt,
            sequence=1,
            expires_ms=time.time_ns() // 1000000 + 800,
            kind="start",
            action=[],
        )
        site.call("POST", url + "/control", dict(cmd, attempt="other"), code=409)
        site.call("POST", url + "/control", dict(cmd, kind="step", action=[2] * 7), code=422)
        with ThreadPoolExecutor(max_workers=1) as pool:
            ack = pool.submit(site.call, "POST", url + "/control", cmd)
            assert site.call("POST", url + "/exchange", frame, who="worker") == {"command": cmd}
            next_frame = dict(frame, phase="recording", sequence=1)
            site.call("POST", url + "/exchange", next_frame, who="worker")
            assert ack.result() == next_frame
        site.call("POST", url + "/control", cmd, code=409)
        gates.maintenance(db, "draining")
        assert queue.boundary(db, job.key, True, 1) == "maintenance"
        assert site.call("POST", url + "/exchange", next_frame, who="worker") == {}
        db.execute(
            "DELETE FROM project_members WHERE project=%s AND subject='alice'", (site.project,)
        )
        site.call("POST", url + "/exchange", next_frame, who="worker", code=403)
        site.call("GET", url + "/preview", code=403)
        free(db, job, "role-error")
        site.call("POST", url + "/exchange", next_frame, who="worker", code=404)


def test_native_gateway_and_pinned_worker_assignment(site, native_site, tmp_path, monkeypatch):
    with site.db.session() as db:
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (site.project,))
    app = trial_api(site, native_site, monkeypatch, tmp_path)
    origin = "http://127.0.0.1:8111"
    monkeypatch.setattr(
        "apps.api.trial.cluster.review", lambda kube, token, ns, account: Pod(token)
    )
    with (
        site.db.session() as db,
        TestClient(app, headers={"Authorization": "Bearer local"}) as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"),
            base_url=origin,
            headers={"Origin": origin},
        ) as web,
    ):
        recipe = web.get("/api/production").json()[0]
        url = "/api/production/" + recipe["digest"] + "/test"
        assert web.put(url, headers={"Origin": "https://other.test"}).status_code == 403
        run = web.put(url).raise_for_status().json()
        free(db, registered(site, db, "prepare"), "succeeded")
        job = registered(site, db, "device")
        uid = uuid4().hex
        bind(db, job.key, job.attempt, uid, False)
        assigned = (
            upstream.get("/instance", headers={"Authorization": "Bearer " + uid})
            .raise_for_status()
            .json()
        )
        assert assigned["recipe"] == recipe["recipe"]
        assert assigned["bundle"] == native_site.production[0].inputs.digest()
        assert assigned["task"]["binding"]["run_id"] == run["run_id"]
        path = "/api/runs/" + run["run_id"]
        assert web.post(path + "/control", json={"command": "x" * 4096}).status_code == 413
        assert web.post(path + "/control", json={"command": "x"}).status_code == 422
        assert web.get(path + "/preview").status_code == 404
        assert web.post(path + "/exchange", json={}).status_code >= 400
        web.post(path + "/pause").raise_for_status()
        assert upstream.post(
            f"/v1/projects/{site.project}/runs/{run['run_id']}/exchange",
            headers={"Authorization": "Bearer " + uid},
            json=dict(
                attempt=job.attempt,
                sequence=0,
                phase="preview",
                recording_seconds=120,
                steps=0,
                limit=80,
                jpeg="/9j/2Q==",
            ),
        ).json() == {"yielding": "paused"}
        free(db, job, "paused")


def test_aged_background_run_takes_device_from_preview(site, native_site):
    (native,) = native_site.production
    run = site.call("PUT", "production/" + native.digest() + "/interactive")
    waiting = site.call("PUT", "requests/background", native_site.default)
    with site.db.session() as db:
        for _ in range(2):
            free(db, registered(site, db, "prepare"), "succeeded")
        owner = registered(site, db, "device")
        assert owner.key[1] == run["run_id"]
        uid = uuid4().hex
        site.tokens["worker"] = Pod(uid)
        bind(db, owner.key, owner.attempt, uid, False)
        assert queue.boundary(db, owner.key, True, 300) is None
        db.execute(
            "UPDATE dispatch SET ready_at=clock_timestamp()-interval '6 minutes' WHERE project=%s AND run_id=%s",
            (site.project, waiting["run_id"]),
        )
        assert queue.boundary(db, owner.key, True, 300) == "priority"
        path = "runs/" + run["run_id"]
        frame = dict(
            attempt=owner.attempt,
            sequence=0,
            phase="preview",
            recording_seconds=120,
            steps=0,
            limit=80,
            jpeg="/9j/2Q==",
        )
        assert site.call("POST", path + "/exchange", frame, who="worker") == {
            "yielding": "priority"
        }
        site.call(
            "POST",
            path + "/control",
            dict(
                attempt=owner.attempt,
                sequence=1,
                kind="start",
                expires_ms=time.time_ns() // 1000000 + 800,
                action=[],
            ),
            code=409,
        )
        free(db, owner, "priority")
        assert site.call("GET", path)["results"] == []
        background = registered(site, db, "device")
        assert background.key[1] == waiting["run_id"]
        site.call("POST", path + "/exchange", frame, who="worker", code=404)
        free(db, background, "role-error")


def test_demonstrations_require_live_binding_permission_and_all_inputs(site, native_site, enabled):
    from workbench.execution.runs import inputs

    (plan,) = native_site.production
    path = f"production/{plan.digest()}/blocked"

    def blocked(who, reason, code=409):
        row = site.call("GET", "production", who=who)[0]
        assert reason in row["reason"] and not row["digest"] and not row["recipe"]
        site.call("PUT", path, who=who, code=code)

    blocked("reader", "查看权限", 403)
    site.call("GET", "production", who="worker", code=403)
    other = site.call("GET", "production", project=site.project + "2", who="other")
    assert all(row["reason"] and not row["recipe"] for row in other)
    with site.db.session() as db:
        gates.maintenance(db, "draining")
        blocked("editor", "维护")
        gates.maintenance(db, "open")
        gates.activate(db, enabled, native_site.digest())
        blocked("editor", "未启用")
        gates.activate(db, native_site, enabled.digest())
        for ref, _ in inputs(plan.request):
            args = (site.project, ref.version_id)
            db.execute("UPDATE versions SET available=false WHERE project=%s AND id=%s", args)
            blocked("editor", "材料")
            db.execute("UPDATE versions SET available=true WHERE project=%s AND id=%s", args)
    assert not site.call("GET", "runs")
    assert site.call("GET", "production")[0]["digest"] == plan.digest()
    assert site.call("PUT", path)["run_id"]
