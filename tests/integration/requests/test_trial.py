import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.orchestrator.trial import authorize, bind, events, release
from apps.web.gateway import gateway, startup_template
from contracts.api import Manifest
from workbench.access import Denied, Pod
from workbench.execution import cluster

from .test_runs import submission


@pytest.mark.parametrize("result", [200, 401, 403, None])
def test_gateway_installed_before_control(monkeypatch, result):
    delays = []
    monkeypatch.setattr("apps.web.gateway.time.sleep", delays.append)

    def respond(request):
        assert request.method == "GET" and request.url.path == "/trial"
        if result is None or (result == 200 and len(delays) < 2):
            raise httpx.ConnectError("connection refused")
        return httpx.Response(result, json={"project": "test"})

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="https://control") as client:
        if result == 200:
            assert startup_template(client) == {"project": "test"}
            assert delays == [0.5, 1]
        elif result is None:
            with pytest.raises(httpx.ConnectError):
                startup_template(client)
            assert sum(delays) == 15.5
        else:
            with pytest.raises(httpx.HTTPStatusError):
                startup_template(client)
            assert not delays


def test_worker_events_can_share_a_log_line():
    log = 'library log\n{"event":"ready","at":12}{"event":"low-water","at":12.1}\n{"event":'
    assert [row["event"] for row in events(log)] == ["ready", "low-water"]


@pytest.mark.parametrize(
    "fault", ["none", "namespace", "account", "audience", "unauthenticated", "unbound", "ambiguous"]
)
def test_token_review(fault):
    def respond(req):
        assert req.url.path == "/apis/authentication.k8s.io/v1/tokenreviews"
        assert json.loads(req.content)["spec"] == {"token": "example", "audiences": ["workbench"]}
        uid = {"unbound": [], "ambiguous": ["one", "two"]}.get(fault, ["one"])
        name = "system:serviceaccount:lab:actor"
        status = dict(
            authenticated=fault != "unauthenticated",
            audiences=["wrong" if fault == "audience" else "workbench"],
            user={"username": name, "extra": {"authentication.kubernetes.io/pod-uid": uid}},
        )
        return httpx.Response(200, json={"status": status})

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="https://test") as kube:
        actual = cluster.review(
            kube,
            "example",
            "other" if fault == "namespace" else "lab",
            "prepare" if fault == "account" else "actor",
        )
        assert actual == (Pod("one") if fault == "none" else None)


def test_immutable_spec_and_lost_create_response():
    body = {
        "metadata": {"namespace": "lab", "name": "test", "labels": {"workbench-attempt": "a"}},
        "spec": {"template": {"spec": {"containers": [{"name": "one", "command": ["server"]}]}}},
    }

    def handle(request):
        if request.method == "POST":
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json={**body, "metadata": {**body["metadata"], "uid": "job"}})

    with httpx.Client(transport=httpx.MockTransport(handle), base_url="https://test") as client:
        job = cluster.Job(client, body)
        job.create()
        assert job.uid == "job"
    assert not cluster.matches([{"name": "one"}], [{"name": "one"}, {"name": "other"}])
    assert not cluster.matches({"command": ["server"]}, {"command": ["worker"]})


@pytest.mark.parametrize("cpu", [True, False])
def test_cancel_bound_job_waits_for_reclamation(site, request_body, cpu):
    run = site.call("PUT", "requests/trial", request_body)
    key = (site.project, run["run_id"])
    attempt = uuid4().hex
    with site.db.session() as db:
        db.execute(
            """INSERT INTO native_jobs(project,run_id,attempt,preparation,job_name,phase)
             VALUES (%s,%s,%s,%s,%s,'creating')""",
            (*key, attempt, cpu, "trial-" + attempt),
        )
        bind(db, key, attempt, site.tokens["worker"].uid, cpu)
        assert site.call("POST", "runs/" + key[1] + "/cancel")["state"] == "cancelling"
        assert (
            bool(db.execute("SELECT 1 FROM instances WHERE project=%s", (site.project,)).fetchone())
            != cpu
        )
        release(db, key, attempt, cpu, "cancelled", {})
        assert not db.execute(
            "SELECT 1 FROM instances WHERE project=%s", (site.project,)
        ).fetchone()
        assert site.call("GET", "runs/" + key[1])["state"] == "cancelled"
        with pytest.raises(ValueError, match="pending"):
            authorize(db, key)


def test_revocation_prevents_binding(site, request_body):
    run = site.call("PUT", "requests/trial", request_body, who="editor")
    with site.db.session() as db:
        db.execute(
            "UPDATE project_members SET access='reader' WHERE project=%s AND subject='carol'",
            (site.project,),
        )
        with pytest.raises(Denied):
            authorize(db, (site.project, run["run_id"]))


def test_live_sources_only_in_the_owning_batch(site, request_body):
    from contracts.execution import Binding

    request = request_body.model_copy(update={"sources": ()})
    run = site.call("PUT", "requests/live", request)
    key = (site.project, run["run_id"])
    attempt = uuid4().hex
    uid = site.tokens["worker"].uid
    with site.db.session() as db:
        db.execute(
            """INSERT INTO native_jobs(project,run_id,attempt,preparation,job_name,phase)
             VALUES (%s,%s,%s,false,%s,'creating')""",
            (*key, attempt, "trial-" + attempt),
        )
        bind(db, key, attempt, uid, False)
    batch = submission(
        Binding(
            project_id=key[0],
            run_id=key[1],
            attempt_id=attempt,
            pod_uid=uid,
            config_sha256=run["config_sha256"],
        )
    )
    ref = Manifest.from_batch(batch).version("result")
    body = batch.model_dump(mode="json")
    source = body["results"][0]["source"]
    source["version"] = ref.model_dump(mode="json")
    site.call("PUT", "batches/result", body, who="worker", code=403)
    source["member"] = body["attachments"][0]
    site.call("PUT", "batches/different", body, who="worker", code=403)
    source["episode"] = 1
    site.call("PUT", "batches/result", body, who="worker", code=409)
    source["episode"] = 0
    site.call("PUT", "batches/result", body, who="worker")
    site.stage("result", b"clip", who="worker")
    assert site.call("POST", "uploads/result/commit", who="worker") == ref.model_dump(mode="json")


def test_web_only_forwards_fixed_requests_and_versioned_results(tmp_path, request_body):
    origin = "http://127.0.0.1:8111"
    template = request_body.model_dump(mode="json")

    def handle(request):
        if request.url.path == "/trial":
            return httpx.Response(
                200, json={"project": "lab", "default": template, "selected": template}
            )
        if request.method == "PUT":
            assert request.url.path == "/v1/projects/lab/requests/key"
            assert json.loads(request.content) == template
            return httpx.Response(200, json={"run_id": "created"})
        assert request.url.path == "/v1/projects/lab/versions/secret"
        return httpx.Response(200, json={"kind": "weights"})

    with (
        httpx.Client(transport=httpx.MockTransport(handle), base_url="https://test") as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"), base_url=origin
        ) as web,
    ):
        assert web.get("/api/trial").status_code == 200
        assert web.put("/api/requests/key", json={"keep": False}).status_code == 403
        web.headers["origin"] = origin
        assert (
            web.put("/api/requests/key", json={"keep": False, "command": "other"}).status_code
            == 422
        )
        assert web.put("/api/requests/key", json={"keep": True}).json() == {"run_id": "created"}
        assert web.get("/api/versions/secret/members/0?sha256=" + "1" * 64).status_code == 404


def test_running_gateway_requires_the_displayed_release(tmp_path, request_body):
    origin = "http://127.0.0.1:8111"
    body = request_body.model_dump(mode="json")
    trial = {"project": "lab", "default": body, "selected": body}
    submitted = []

    def handle(request):
        if request.url.path == "/trial":
            return httpx.Response(200, json=trial)
        assert request.method == "PUT" and request.url.path == "/v1/projects/lab/requests/one"
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json={"run_id": "one"})

    with (
        httpx.Client(transport=httpx.MockTransport(handle), base_url="https://test") as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"), base_url=origin
        ) as web,
    ):
        web.headers["origin"] = origin
        old = web.get("/api/trial").json()
        body["config"]["work"][0]["seed"] += 1
        fresh = web.get("/api/trial").json()
        assert fresh["seed"] == old["seed"] + 1 and fresh["revision"] != old["revision"]
        path = "/api/requests/one"
        for request in ({"keep": False}, {"keep": False, "revision": old["revision"]}):
            assert web.put(path, json=request).status_code == 412
        assert not submitted
        choice = {"keep": False, "revision": fresh["revision"]}
        assert web.put(path, json=choice).status_code == 200
        assert submitted == [body]
        trial["project"] = "other"
        assert web.get("/api/trial").status_code == 503
        assert web.put(path, json=choice).status_code == 503
        assert submitted == [body]


def test_upgrade_preserves_v1_and_rejects_drift(site):
    from hashlib import sha256
    from pathlib import Path

    from psycopg import sql

    from workbench.storage import database

    schema = "upgrade_" + uuid4().hex
    db = database.Database(site.db.dsn + " options=-csearch_path=" + schema)
    original = Path(database.__file__).with_name("001.sql").read_bytes()
    with site.db.session() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    with db.session() as conn:
        conn.execute(
            "CREATE TABLE schema_version (version integer PRIMARY KEY, checksum text NOT NULL)"
        )
        conn.execute(original.decode())
        conn.execute("INSERT INTO schema_version VALUES (1,%s)", (sha256(original).hexdigest(),))
        conn.execute("INSERT INTO project_members VALUES ('lab','existing','reader')")
    db.initialize()
    db.initialize()
    with db.session() as conn:
        assert conn.execute("SELECT count(*) AS n FROM native_jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT subject FROM project_members").fetchone()["subject"] == "existing"
        )
        conn.execute("UPDATE schema_version SET checksum='wrong' WHERE version=1")
    with pytest.raises(RuntimeError, match="incompatible"):
        db.initialize()
