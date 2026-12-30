"""Published sources, binding and rollback across real storage and scheduler boundaries."""

from hashlib import sha256
from uuid import uuid4

import pytest
from psycopg.errors import InsufficientPrivilege

from apps.orchestrator.trial import bind
from contracts.api import Manifest
from contracts.api.datasets import Check, Report
from contracts.artifacts import Batch, Member
from contracts.execution import Binding
from workbench.access import Conflict, Pod
from workbench.datasets.service import for_run, register
from workbench.execution.retention import collect

from .test_runs import publish_snapshots
from .test_scheduler import free, registered


@pytest.fixture
def library(site, running, enabled):
    publish_snapshots(site, running)
    with site.db.session() as db:
        db.execute("DELETE FROM instances WHERE project=%s", (site.project,))
    cards = site.call("GET", "datasets", who="reader")
    assert [x["steps"] for x in cards["episodes"]] == [4, 13]
    return {"items": [{k: x[k] for k in ("version", "work_id")} for x in cards["episodes"]]}


def assign(site, run):
    with site.db.session() as db:
        item = registered(site, db, "cpu")
        uid = uuid4().hex
        site.tokens["worker"] = Pod(uid)
        assert item.key == (site.project, run["run_id"])
        spec = item.job.body["spec"]["template"]["spec"]
        assert not spec.get("resourceClaims") and "workers.data.datasets" in str(spec)
        bind(db, item.key, item.attempt, uid, False)
        plan = for_run(db, *item.key)
    binding = Binding(
        project_id=site.project,
        run_id=run["run_id"],
        attempt_id=item.attempt,
        pod_uid=uid,
        config_sha256=run["config_sha256"],
    )
    return item, plan, binding


def finish(site, run, key, *, invalid=False):
    item, plan, binding = assign(site, run)
    files = {}

    def add(path, data):
        files[path] = data
        return Member(path=path, size=len(data), sha256=sha256(data).hexdigest())

    for i, e in enumerate(plan.episodes):
        for j, m in enumerate(e.files()):
            data = site.call("GET", f"dataset-inputs/{i}/{j}", who="worker")
            assert sha256(data).hexdigest() == m.sha256
    site.call("GET", "dataset-inputs/0/0", code=403)
    site.call("GET", "dataset-inputs/-1/0", who="worker", code=404)
    site.call("GET", "dataset-inputs/0/999", who="worker", code=404)
    # Minimal stand-in for the CPU process. Archive decoding is tested with actual readers.
    archive = add("dataset.zip", b"archive") if plan.export else None
    with site.db.session() as db:
        labels = db.execute(
            "SELECT * FROM trajectory_labels WHERE project=%s ORDER BY version_id", (site.project,)
        ).fetchall()
    checks = plan.expected or tuple(
        Check(
            split=r["split"],
            parent_id=r["family"],
            fingerprint=e.result.trajectory.data.sha256,
            peak=1.0,
            issues=(),
        )
        for e, r in zip(plan.episodes, labels, strict=True)
    )
    report = Report(
        plan_sha256="f" * 64 if invalid else plan.digest(), checks=checks, archive=archive
    )
    member = add("report.json", report.canonical_bytes())
    batch = plan.batch(binding, (member, archive) if archive else (member,))
    ref = site.call("PUT", "batches/" + key, batch, who="worker")
    for i, m in enumerate(Manifest.from_batch(batch).members):
        site.stage(key, files[m.path], i, who="worker")
    site.call("POST", f"uploads/{key}/commit", who="worker", code=409 if invalid else 200)
    if not invalid:
        with site.db.session() as db:
            free(db, item, "succeeded")
        site.call("GET", "dataset-inputs/0/0", who="worker", code=403)
    return ref


def test_evaluation_label_permissions(site, library):
    # Replay a published trajectory in a transaction that also rolls back the test role.
    key = (site.project, "trajectory-0")
    with site.db.session() as db, db.transaction(force_rollback=True):
        record = db.execute("SELECT batch FROM versions WHERE project=%s AND id=%s", key).fetchone()
        batch = Batch.model_validate_json(record["batch"])
        [source] = db.execute(
            """DELETE FROM trajectory_labels WHERE project=%s AND version_id=%s
               RETURNING version_id,work_id,family,split""",
            key,
        ).fetchall()
        label = (source["version_id"], source["work_id"], source["family"], source["split"])
        db.execute("CREATE ROLE label_writer NOLOGIN")
        db.execute("GRANT SELECT ON dataset_jobs, trajectory_labels TO label_writer")
        db.execute("GRANT INSERT ON trajectory_labels TO label_writer")
        # Even a new label needs permission for the conflict branch of the insert.
        with pytest.raises(InsufficientPrivilege), db.transaction():
            db.execute("SET LOCAL ROLE label_writer")
            register(db, batch, [(*label, None)], None)

        db.execute("GRANT UPDATE (fingerprint) ON trajectory_labels TO label_writer")
        db.execute("SET LOCAL ROLE label_writer")
        register(db, batch, [(*label, None)], None)
        fingerprint = batch.results[0].trajectory.data.sha256
        register(db, batch, [(*label, fingerprint)], None)
        register(db, batch, [(*label, fingerprint)], None)
        assert db.execute(
            "SELECT fingerprint FROM trajectory_labels WHERE project=%s AND version_id=%s", key
        ).fetchall() == [{"fingerprint": fingerprint}]
        with pytest.raises(InsufficientPrivilege), db.transaction():
            db.execute("UPDATE trajectory_labels SET split=split WHERE project=%s", (site.project,))
        with pytest.raises(InsufficientPrivilege), db.transaction():
            db.execute("DELETE FROM trajectory_labels WHERE project=%s", (site.project,))


def test_project_and_pinned_selection(site, library):
    path = "datasets/quality/job"
    site.call("GET", "datasets", who="other", code=403)
    site.call("PUT", path, library, who="reader", code=403)
    site.call("PUT", path, dict(library, action_limit=0), code=422)
    site.call("PUT", path, {"items": library["items"] * 2}, code=409)
    bad = dict(library["items"][0])
    bad["version"] = dict(bad["version"], sha256="f" * 64)
    site.call("PUT", path, {"items": [bad]}, code=409)
    run = site.call("PUT", path, library, who="editor")
    assert site.call("PUT", path, library) == run
    site.call("PUT", "requests/forged", run["request"], code=409)
    site.call("PUT", path, dict(library, action_limit=1), code=409)
    assert run["run_id"] in site.call("GET", "versions/trajectory-0")["referenced_by"]
    site.call("POST", "runs/" + run["run_id"] + "/cancel")
    assert not site.call("GET", "datasets")["jobs"]


def test_report_export_protection_and_retention(site, library):
    run = site.call("PUT", "datasets/quality/job", library)
    ref = finish(site, run, "report")
    detail = "datasets/report?sha256="
    site.call("GET", detail + "f" * 64, code=404)
    assert len(site.call("GET", detail + ref["sha256"])["report"]["checks"]) == 2
    body = {"review": ref, "indices": [1, 0], "name": "训练集"}
    for indices in [[2], [1, 1]]:
        site.call("PUT", "datasets/export/order", dict(body, indices=indices), code=409)
    run = site.call("PUT", "datasets/export/order", body)
    assert run["run_id"] in site.call("GET", "versions/report")["referenced_by"]
    archive = finish(site, run, "delivery")
    assert site.call("GET", "datasets/delivery?sha256=" + archive["sha256"])["export"] == body
    path = "versions/delivery/protection?enabled=true&sha256="
    site.call("PUT", path + "a" * 64, code=409)
    site.call("PUT", path + archive["sha256"], who="editor", code=403)
    assert site.call("PUT", path + archive["sha256"])["protected"]
    jobs = site.call("GET", "datasets")["jobs"]
    assert [j["protected"] for j in jobs] == [True, False]
    site.call("DELETE", "versions/delivery")
    with site.db.session() as db:
        db.execute(
            "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
            (site.project,),
        )
    with pytest.raises(Conflict, match="version retained"):
        collect(site.registry, site.project, site.tokens["owner"], "delivery")
    assert not site.call("PUT", path.replace("true", "false") + archive["sha256"])["protected"]
    assert collect(site.registry, site.project, site.tokens["owner"], "delivery") == "released"
    assert len(site.call("GET", "datasets")["jobs"]) == 1


def test_no_partial_publication(site, library):
    run = site.call("PUT", "datasets/quality/job", library)
    finish(site, run, "bad", invalid=True)
    assert not site.call("GET", "datasets")["jobs"]
    assert not site.call("GET", "runs/" + run["run_id"])["results"]


def test_gateway_dataset_routes(site, library, enabled, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from apps.web.gateway import gateway

    from .test_scheduler import trial_api

    with site.db.session() as db:
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (site.project,))
    app = trial_api(site, enabled, monkeypatch, tmp_path)
    origin = "http://127.0.0.1:8111"
    with (
        TestClient(app, headers={"Authorization": "Bearer local"}) as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"),
            base_url=origin,
            headers={"Origin": origin},
        ) as web,
    ):
        assert len(web.get("/api/datasets").json()["episodes"]) == 2
        url = "/api/datasets/quality/test"
        assert (
            web.put(url, json=library, headers={"Origin": "https://example.org"}).status_code == 403
        )
        assert (
            web.put(
                url, content=b"x" * 65537, headers={"content-type": "application/json"}
            ).status_code
            == 413
        )
        ref = finish(site, web.put(url, json=library).raise_for_status().json(), "checked")
        path = "/api/datasets/checked"
        assert web.get(path + "?sha256=" + ref["sha256"]).json()["report"]["checks"]

        def choose(ref):
            return web.put(
                "/api/datasets/"
                + ref["version_id"]
                + "/protection/selection?enabled=true&sha256="
                + ref["sha256"]
            )

        assert choose(ref).status_code == 404
        result = web.put(
            "/api/datasets/export/pinned", json={"review": ref, "indices": [0], "name": "subset"}
        )
        out = finish(site, result.raise_for_status().json(), "ready")
        assert choose(out).json()["protected"]
        paths = [m["path"] for m in web.get("/api/versions/ready").json()["manifest"]["members"]]
        assert (
            web.get(
                f"/api/versions/ready/members/{paths.index('dataset.zip')}?sha256=" + out["sha256"]
            ).content
            == b"archive"
        )


@pytest.mark.parametrize("relation", ["family", "content"])
def test_source_hidden_or_split_conflict_after_review(site, library, relation):
    run = site.call("PUT", "datasets/quality/job", library)
    ref = finish(site, run, "checked")
    body = {"review": ref, "indices": [0], "name": "subset"}
    with site.db.session() as db:
        db.execute(
            """INSERT INTO trajectory_labels
                   SELECT project,'trajectory-1','another',
                     CASE WHEN %s THEN family ELSE 'different-parent' END,'eval',
                     CASE WHEN %s THEN fingerprint END
                   FROM trajectory_labels WHERE project=%s AND version_id='trajectory-0'""",
            (relation == "family", relation == "content", site.project),
        )
    site.call("PUT", "datasets/export/order", body, code=409)
    with site.db.session() as db:
        db.execute(
            "DELETE FROM trajectory_labels WHERE project=%s AND work_id='another'", (site.project,)
        )
    site.call("DELETE", "versions/trajectory-0")
    site.call("PUT", "datasets/export/order", body, code=409)
    assert len(site.call("GET", "datasets")["episodes"]) == 1


def test_revoked_editor_cannot_read_bound_source(site, library, monkeypatch):
    run = site.call("PUT", "datasets/quality/user", library, who="editor")
    item, _, _ = assign(site, run)
    original = site.objects.read

    def revoke(*args):
        result = original(*args)
        with site.db.session() as db:
            db.execute(
                "DELETE FROM project_members WHERE project=%s AND subject='carol'", (site.project,)
            )
        return result

    monkeypatch.setattr(type(site.objects), "read", lambda self, *args: revoke(*args))
    site.call("GET", "dataset-inputs/0/0", who="worker", code=403)
    site.call("POST", "runs/" + run["run_id"] + "/cancel")
    with site.db.session() as db:
        free(db, item, "cancelled")
