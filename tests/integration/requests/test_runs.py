import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event

import pytest
from botocore.exceptions import EndpointConnectionError

from contracts.api import Manifest
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from workbench.access import Conflict, Pod
from workbench.execution.retention import collect
from workbench.storage.objects import Objects

from ..scenario import NATIVE


def submission(binding, index=0, data=b"clip"):
    root = Path(__file__).parents[2] / "fixtures"
    native = Member.measure(root, "native.jsonl")
    row = json.loads((root / "native.jsonl").read_text().splitlines()[index])
    source = Source(
        version=NATIVE,
        member=native,
        episode=index,
        first_step=0,
        stop_step=row["steps"],
    )
    result = Result(
        work_id=row["work_id"],
        steps=row["steps"],
        termination=row["termination"],
        native_result=row["result"],
        source=source,
        trajectory=None,
    )
    return Batch(
        schema_version="artifacts/1",
        binding=binding,
        batch_index=index,
        results=(result,),
        metadata=(),
        attachments=(Member(path="clip", size=len(data), sha256=sha256(data).hexdigest()),),
        checkpoints=tuple(
            Checkpoint(role=role, work_id=result.work_id, steps=result.steps)
            for role in ("benchmark", "policy")
        ),
        next_work_id="trial-1" if not index else None,
    )


def prepare(site, binding, index=0, data=b"clip"):
    batch = submission(binding, index, data)
    ref = site.call("PUT", f"batches/part{index}", batch, who="worker")
    site.stage(f"part{index}", data, who="worker")
    return ref


def test_concurrent_create_replay_cancel_and_history(site, request_body):
    site.db.initialize()

    def create(_):
        return site.call("PUT", "requests/same", request_body, who="editor")

    with ThreadPoolExecutor(6) as pool:
        runs = list(pool.map(create, range(8)))
    run = runs[0]
    assert run["state"] == "preparing" and run["config_sha256"] == request_body.config.digest()
    assert all(r == run for r in runs)
    with site.db.session() as db:
        assert (
            len(db.execute("SELECT * FROM runs WHERE project=%s", (site.project,)).fetchall()) == 1
        )
        assert db.execute(
            "SELECT run_id,pending FROM preparations WHERE project=%s", (site.project,)
        ).fetchall() == [{"run_id": run["run_id"], "pending": True}]
    body = request_body.model_dump(mode="json")
    body["requirements"]["gpus"] = 1
    site.call("PUT", "requests/same", body, code=409)
    path = "runs/" + run["run_id"]
    site.call("GET", path, who="other", code=403)
    site.call("GET", path, who="other", project=site.project + "2", code=404)
    site.call("POST", path + "/cancel", who="reader", code=403)
    assert site.call("POST", path + "/cancel")["state"] == "cancelled"
    assert create(1) == site.call("POST", path + "/cancel")
    with site.db.session() as db:
        assert not db.execute(
            "SELECT pending FROM preparations WHERE project=%s", (site.project,)
        ).fetchone()["pending"]
    another = site.call("PUT", "requests/another", request_body)
    site.call("DELETE", "versions/material", code=409)
    site.call("POST", f"runs/{another['run_id']}/cancel")
    info = site.call("DELETE", "versions/material")
    assert info["state"] == "hidden" and not info["protected"]
    assert sorted(info["referenced_by"]) == sorted([run["run_id"], another["run_id"]])
    with pytest.raises(Conflict, match="retained"):
        collect(site.registry, site.project, site.tokens["owner"], "material")
    site.call("PUT", "requests/third", request_body, code=409)
    assert site.call("GET", path)["request"] == run["request"]


def test_invalid_input_rolls_back(site, request_body):
    for ref in ({"version_id": "missing"}, {"sha256": "f" * 64}, {"version_id": "material"}):
        data = request_body.model_dump(mode="json")
        data["config"]["policy"]["weights"].update(ref)
        site.call("PUT", "requests/key", data, code=409)
    with site.db.session() as db:
        for table in ("runs", "preparations", "run_inputs"):
            assert not db.execute(
                f"SELECT 1 FROM {table} WHERE project=%s", (site.project,)
            ).fetchone()
    site.call("PUT", "requests/key", request_body, who="reader", code=403)
    site.call(
        "PUT", "requests/key", request_body, who="other", project=site.project + "2", code=409
    )
    site.call("PUT", "requests/key", request_body)
    extra = request_body.model_dump(mode="json")
    extra["config"]["participants"][0]["command"] = "anything"
    site.call("PUT", "requests/extra", extra, code=422)


def test_batch_replays_and_results(site, running):
    run = "runs/" + running.run_id
    ref = prepare(site, running)
    assert site.call("GET", run)["results"] == []
    site.call("GET", "versions/part0", code=404)

    def commit(_):
        return site.call("POST", "uploads/part0/commit", who="worker")

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(commit, range(4))) == [ref] * 4
    result = site.call("GET", run, who="reader")
    assert result["next_work_id"] == "trial-1"
    assert len(result["results"]) == 1
    assert result["results"][0]["sha256"] == submission(running).digest()
    assert site.call("GET", "versions/part0/members/0?sha256=" + ref["sha256"]) == b"clip"
    site.call("PUT", "batches/part0", submission(running, data=b"other"), who="worker", code=409)
    site.call("PUT", "batches/duplicate", submission(running), who="worker", code=409)
    prepare(site, running, 1)
    site.call("POST", "uploads/part1/commit", who="worker")
    final = site.call("GET", run)
    assert final["state"] == "completed" and final["next_work_id"] is None
    assert [r["batch"]["results"][0]["native_result"] for r in final["results"]] == [
        "goal_reached",
        "step_limit",
    ]
    assert commit(0) == ref
    assert site.call("POST", run + "/cancel") == final


def test_untrusted_instance_and_source(site, running):
    batch = submission(running)
    site.tokens["unbound"] = Pod("not-this-pod")
    for who in ("owner", "unbound", "reader"):
        site.call("PUT", "batches/x", batch, who=who, code=403)
    for field in ("project_id", "run_id", "attempt_id", "pod_uid", "config_sha256"):
        data = batch.model_dump(mode="json")
        data["binding"][field] = "3" * 64
        site.call("PUT", "batches/x", data, who="worker", code=403)
    data = batch.model_dump(mode="json")
    data["results"][0]["source"]["member"]["sha256"] = "2" * 64
    site.call("PUT", "batches/x", data, who="worker", code=409)
    data["results"][0]["source"]["version"]["version_id"] = "weights"
    site.call("PUT", "batches/x", data, who="worker", code=403)
    site.call("PUT", "batches/x", submission(running, 1), who="worker", code=409)
    site.call("GET", "versions/material", who="worker", code=403)


@pytest.mark.parametrize("interruption", ["expire", "replace", "cancel", "token", "retry"])
def test_final_object_before_registration(site, running, monkeypatch, interruption):
    data = b"x" * (16 * 1024 * 1024 + 5)
    ref = prepare(site, running, data=data)
    original = site.objects.publisher.complete_multipart_upload

    def complete(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="lost completion")

    monkeypatch.setattr(site.objects.publisher, "complete_multipart_upload", complete)
    commit = "uploads/part0/commit"
    site.call("POST", commit, who="worker", code=503)
    run = "runs/" + running.run_id
    assert site.call("GET", run)["results"] == []
    site.call("GET", "versions/part0", code=404)
    with site.db.session() as db:
        if interruption == "expire":
            db.execute("UPDATE instances SET valid_until=now() WHERE project=%s", (site.project,))
        elif interruption == "replace":
            db.execute(
                "UPDATE instances SET pod_uid=%s WHERE project=%s",
                ("next-" + site.project, site.project),
            )
        elif interruption == "token":
            del site.tokens["worker"]
        elif interruption == "cancel":
            assert site.call("POST", run + "/cancel")["state"] == "cancelling"
    expected = {"expire": 403, "replace": 403, "token": 401, "cancel": 409, "retry": 200}
    response = site.call("POST", commit, who="worker", code=expected[interruption])
    assert len(site.call("GET", run)["results"]) == int(interruption == "retry")
    if interruption == "retry":
        assert response == ref
        assert site.call("POST", commit, who="worker") == ref


def test_cancellation_during_copy_preserves_committed_prefix(site, running, monkeypatch):
    prepare(site, running)
    site.call("POST", "uploads/part0/commit", who="worker")
    prepare(site, running, 1)
    run = "runs/" + running.run_id
    stored = Event()
    resume = Event()
    publish = Objects.publish

    def slow(*args):
        publish(*args)
        stored.set()
        assert resume.wait(10)

    monkeypatch.setattr(Objects, "publish", slow)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(site.call, "POST", "uploads/part1/commit", who="worker", code=409)
        assert stored.wait(10)
        try:
            cancelled = site.call("POST", run + "/cancel")
        finally:
            resume.set()
        pending.result()
    assert len(cancelled["results"]) == 1 and cancelled["next_work_id"] == "trial-1"
    assert site.call("GET", run) == cancelled
    site.call("POST", "uploads/part1/commit", who="worker", code=409)
    site.call("POST", "uploads/part0/commit", who="worker")


@pytest.mark.parametrize("omit_picture", [True, False])
def test_snapshot_round_trip(site, running, omit_picture):
    publish_snapshots(site, running, omit_picture)


def publish_snapshots(site, running, omit_picture=False):
    from zipfile import ZipFile

    restored = {}
    with ZipFile("/fixtures/prefixes.zip") as archive:
        for index in range(2):
            batch = Batch.model_validate_json(archive.read(f"{index}/batch.json"))
            assert batch.binding.config_sha256 == running.config_sha256
            batch = batch.model_copy(update={"binding": running})
            if omit_picture:
                batch = batch.model_copy(update={"attachments": batch.attachments[1:]})
            upload_id = f"trajectory-{index}"
            ref = site.call("PUT", f"batches/{upload_id}", batch, who="worker")
            manifest = Manifest.from_batch(batch)
            for i, item in enumerate(manifest.members):
                site.stage(upload_id, archive.read(f"{index}/{item.path}"), i, who="worker")
            site.call(
                "POST",
                f"uploads/{upload_id}/commit",
                who="worker",
                code=409 if omit_picture else 200,
            )
            run = site.call("GET", "runs/" + running.run_id)
            if omit_picture:
                assert not run["results"]
                return
            assert run["results"][index]["sha256"] == batch.digest()
            for i, item in enumerate(manifest.members):
                path = f"versions/{upload_id}/members/{i}?sha256=" + ref["sha256"]
                restored[item.path] = site.call("GET", path, who="reader")
            expected = {
                name.split("/", 1)[1]: archive.read(name)
                for name in archive.namelist()
                if name.startswith(f"{index}/") and not name.endswith("/batch.json")
            }
            assert restored == expected


def test_failed_transaction_then_lost_success(site, running, monkeypatch):
    from workbench.resources import versions

    ref = prepare(site, running)
    commit = "uploads/part0/commit"
    run = "runs/" + running.run_id
    write = versions.commit_batch

    def rollback(*args):
        write(*args)
        raise EndpointConnectionError(endpoint_url="before database commit")

    with monkeypatch.context() as patch:
        patch.setattr(versions, "commit_batch", rollback)
        site.call("POST", commit, who="worker", code=503)
    assert site.call("GET", run)["results"] == []
    site.call("GET", "versions/part0", code=404)
    publish = versions.Registry.publish

    def lose_response(*args):
        publish(*args)
        raise EndpointConnectionError(endpoint_url="after database commit")

    with monkeypatch.context() as patch:
        patch.setattr(versions.Registry, "publish", lose_response)
        site.call("POST", commit, who="worker", code=503)
    saved = site.call("GET", run)
    assert saved["next_work_id"] == "trial-1" and len(saved["results"]) == 1
    monkeypatch.setattr(Objects, "publish", lambda *args: pytest.fail("unexpected object IO"))
    assert site.call("POST", commit, who="worker") == ref
    assert site.call("GET", run) == saved


def test_active_result_retained_then_history_survives_release(site, running):
    prepare(site, running)
    site.call("POST", "uploads/part0/commit", who="worker")
    assert site.call("DELETE", "versions/part0")["produced_by"] == running.run_id
    with site.db.session() as db:
        db.execute(
            "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
            (site.project,),
        )
    with pytest.raises(Conflict, match="active"):
        collect(site.registry, site.project, site.tokens["owner"], "part0")
    prepare(site, running, 1)
    site.call("POST", "uploads/part1/commit", who="worker")
    with pytest.raises(Conflict, match="active"):
        collect(site.registry, site.project, site.tokens["owner"], "part0")
    with site.db.session() as db:
        db.execute("DELETE FROM instances WHERE project=%s", (site.project,))
    assert collect(site.registry, site.project, site.tokens["owner"], "part0") == "released"
    results = site.call("GET", "runs/" + running.run_id)["results"]
    assert results[0]["attachment_state"] == "released"
    assert results[0]["sha256"] == submission(running).digest()
    assert results[1]["attachment_state"] == "ready"


def test_shared_platform_input_retained_after_logical_delete(site, request_body):
    data = b"pinned weights"
    item = Member(path="weights", size=len(data), sha256=sha256(data).hexdigest())
    ref = site.call(
        "PUT", "uploads/w", {"kind": "weights", "manifest": {"members": [item.model_dump()]}}
    )
    site.stage("w", data)
    site.call("POST", "uploads/w/commit")
    assert site.call("GET", "versions/w")["protected"]
    site.call("PUT", "versions/w/protection?enabled=false")
    body = request_body.model_dump(mode="json")
    body["config"]["policy"]["weights"] = ref
    runs = [site.call("PUT", "requests/" + key, body) for key in ("a", "b")]
    for run in runs:
        site.call("DELETE", "versions/w", code=409)
        site.call("POST", f"runs/{run['run_id']}/cancel")
    assert len(site.call("DELETE", "versions/w")["referenced_by"]) == 2
    with site.db.session() as db:
        db.execute(
            "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
            (site.project,),
        )
    with pytest.raises(Conflict, match="retained"):
        collect(site.registry, site.project, site.tokens["owner"], "w")
