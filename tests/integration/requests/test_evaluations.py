"""Exercise the public selection API and its scheduler and publication boundaries."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api import create_app
from apps.orchestrator.trial import bind
from contracts.api import Manifest, Upload
from contracts.api.evaluation import Choice, Selection
from contracts.api.trial import Trial
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from contracts.artifacts.evaluation import measure
from contracts.execution import Binding
from workbench.access import Pod
from workbench.execution import gates
from workbench.storage.content import Entry
from workers.common.session import canonical

from .test_scheduler import free, registered


@pytest.fixture
def installed(site, enabled, staged_evaluation):
    install, records, _ = staged_evaluation
    profiles = tuple(install(enabled, name=name) for name in ("first", "second"))
    for name, row in records.items():
        asset = (
            Upload.model_validate(row["asset"])
            if isinstance(row["asset"], Upload)
            else Upload.model_validate_json(canonical(row["asset"]))
        )
        site.registry.catalog[site.project, "fixtures", name] = Entry(Path(row["root"]), asset)
        site.call(
            "PUT",
            f"versions/{name}/external",
            dict(library="fixtures", entry=name, sha256=asset.manifest.version(name).sha256),
        )
    candidate = Trial.model_validate_json(
        enabled.model_copy(update={"evaluations": profiles, "packaged": True}).canonical_bytes()
    )
    with site.db.session() as db:
        gates.activate(db, candidate, enabled.digest())
    with TestClient(create_app(site.registry, site.tokens.get, site=candidate)) as api:
        site.api = api
        yield candidate


def selection(site):
    profile = site.evaluations[0]
    s = profile.program.scenarios[0]
    return Selection(
        benchmark="libero",
        binding=site.digest(),
        profiles=(profile.digest(),),
        cases=(Choice(group=s.group, task=s.task, seed=s.seed, count=1),),
    )


def test_competing_matrix_requests_and_stale_binding(site, installed):
    catalog = site.call("GET", "benchmarks")
    assert catalog["binding"] == installed.digest()
    assert len(catalog["benchmarks"][0]["programs"][0]["profiles"]) == 2
    assert sum(b["episodes"] for b in catalog["benchmarks"]) == 19600
    site.call("GET", "benchmarks", who="other", code=403)
    body = selection(installed)
    both = body.model_copy(update={"profiles": tuple(p.digest() for p in installed.evaluations)})
    path = "evaluations/test"
    site.call("PUT", path, both, who="reader", code=403)
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: site.call("PUT", path, both), range(3)))
    assert results[0] == results[1] == results[2] and len(results[0]["runs"]) == 2
    site.call("PUT", path, body, code=409)
    site.call("PUT", path, both, who="editor", code=409)
    site.call("PUT", "evaluations/missing", body.model_copy(update={"binding": "0" * 64}), code=409)
    site.call(
        "PUT", "evaluations/missing", body.model_copy(update={"profiles": ("0" * 64,)}), code=409
    )
    site.call("PUT", "requests/bypass", installed.evaluations[0].request(body.cases[0]), code=409)
    site.call("GET", path, who="other", code=403)
    report = site.call("GET", path)
    assert len(report["groups"]) == 2 and all(
        g["success_rate"] is None and g["missing"] == 1 for g in report["groups"]
    )
    assert len({r["comparison"] for r in report["runs"]}) == 1
    assert site.call("GET", "evaluations")[0]["jobs"] == 2
    assert {r["evaluation_key"] for r in site.call("GET", "runs")} == {"test"}
    with site.db.session() as db:
        revoked = installed.evaluations[-1].policy.weights
        db.execute(
            "UPDATE versions SET available=false WHERE project=%s AND id=%s",
            (site.project, revoked.version_id),
        )
    site.call("PUT", "evaluations/revoked", both, code=409)
    site.call("GET", "evaluations/revoked", code=404)
    assert len(site.call("GET", "runs")) == 2


def live(site, installed, db):
    body = selection(installed)
    run_id = site.call("PUT", "evaluations/session", body)["runs"][0]
    run = site.call("GET", "runs/" + run_id)
    prepare = registered(site, db, "prepare")
    assert prepare.details["input"] == installed.evaluations[0].inputs.digest()
    free(db, prepare, "succeeded")
    job = registered(site, db, "device")
    assert (
        job.job.body["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        == "workers.benchmarks.evaluate"
    )
    uid = uuid4().hex
    site.tokens["worker"] = Pod(uid)
    bind(db, job.key, job.attempt, uid, False)
    return (
        job,
        Binding(
            project_id=site.project,
            run_id=run_id,
            pod_uid=uid,
            attempt_id=job.attempt,
            config_sha256=run["config_sha256"],
        ),
        run["request"]["config"],
    )


def native(tmp, binding, cfg, *, corrupt=False):
    record = dict(
        binding=binding.model_dump(),
        case=dict(
            cfg["evaluation"]["scenario"],
            index=0,
            work_id="episode-0",
            weights=cfg["policy"]["weights"]["sha256"],
        ),
        benchmark="libero",
        episode=0,
        work_id="episode-0",
        vectorized=False,
        instruction="actual native prompt",
        frame_count=600,
        observation_count=601,
        requests=120,
        native_seed=7,
        steps=600,
        success=False,
        score=0.0,
        timing={"seconds": 2.5},
    )
    (tmp / "episode-0.json").write_bytes(canonical(dict(record, success=corrupt)))
    (tmp / "episode-0.mp4").write_bytes(b"fixture")
    files = tuple(Member.measure(tmp, f"episode-0.{ext}") for ext in ("json", "mp4"))
    version = Manifest(members=files).version("sealed")
    result = Result(
        work_id="episode-0",
        steps=600,
        termination="truncated",
        native_result="native_failure",
        source=Source(version=version, member=files[0], episode=0, first_step=0, stop_step=600),
        trajectory=None,
        measurement=measure(record),
    )
    return Batch(
        schema_version="artifacts/1",
        binding=binding,
        batch_index=0,
        results=(result,),
        attachments=files,
        metadata=(),
        checkpoints=tuple(
            Checkpoint(role=k, work_id="episode-0", steps=600) for k in ("benchmark", "policy")
        ),
        next_work_id=None,
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_measurement_is_derived_from_committed_native_file(site, installed, tmp_path, corrupt):
    with site.db.session() as db:
        job, binding, cfg = live(site, installed, db)
        batch = native(tmp_path, binding, cfg, corrupt=corrupt)
        result = batch.results[0]
        for field, value in (
            ("native_seed", 8),
            ("score", 1.0),
            ("requests", 119),
            ("frame_count", 0 + 599),
        ):
            wrong = result.measurement.model_copy(update={field: value})
            item = result.model_copy(update={"measurement": wrong})
            site.call(
                "PUT",
                "batches/sealed",
                batch.model_copy(update={"results": (item,)}),
                who="worker",
                code=409,
            )
        expected = site.call("PUT", "batches/sealed", batch, who="worker")
        for i, f in enumerate(batch.attachments):
            site.stage("sealed", (tmp_path / f.path).read_bytes(), i, who="worker")
        answer = site.call(
            "POST", "uploads/sealed/commit", who="worker", code=409 if corrupt else 200
        )
        if not corrupt:
            assert answer == expected
            free(db, job, "succeeded")
        report = site.call("GET", "evaluations/session")
        group = report["groups"][0]
        assert group["valid"] == int(not corrupt)
        assert group["success_rate"] == (None if corrupt else 0.0)
        assert group["mean_score"] == (None if corrupt else 0.0)
        assert report["runs"][0]["state"] == ("running" if corrupt else "completed")
