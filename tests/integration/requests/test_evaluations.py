"""Exercise the public selection API and its scheduler and publication boundaries."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from apps.api import create_app
from apps.orchestrator.scheduler import Scheduler
from apps.orchestrator.trial import bind, watch
from contracts.api import Manifest, Upload
from contracts.api.evaluation import Choice, Selection
from contracts.api.trial import Trial
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from contracts.artifacts.evaluation import measure
from contracts.execution import Binding
from workbench.access import Conflict, Pod
from workbench.execution import gates, queue
from workbench.execution.jobs import Startup
from workbench.storage import database
from workbench.storage.content import Entry
from workers.common import session
from workers.common.session import canonical
from workers.data.prepare import prepare as prepare_inputs

from .test_scheduler import free, registered, trial_api


@pytest.fixture
def installed(site, enabled, staged_evaluation):
    install, records, _ = staged_evaluation
    profiles = tuple(install(enabled, name=name) for name in ("first", "second"))
    with evaluation_api(site, enabled, profiles, records) as candidate:
        yield candidate


@contextmanager
def evaluation_api(site, enabled, profiles, records):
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
        benchmark=profile.program.benchmark,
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
    refreshed = site.call("GET", "benchmarks", who="editor")
    assert refreshed["binding"] == both.binding
    libero = refreshed["benchmarks"][0]
    assert "权重" in libero["reason"]
    assert [p["digest"] for p in libero["programs"][0]["profiles"]] == list(body.profiles)
    site.call("PUT", "evaluations/revoked", both, code=409)
    site.call("GET", "evaluations/revoked", code=404)
    assert len(site.call("GET", "runs")) == 2
    assert site.call("PUT", path, both) == results[0]
    assert site.call("PUT", "evaluations/remaining", body, who="editor")["runs"]


def test_benchmarks_require_current_permission_and_binding(site, installed, enabled):
    body = selection(installed)

    def unavailable(who, reason, status):
        current = site.call("GET", "benchmarks", who=who)
        libero = current["benchmarks"][0]
        assert reason in libero["reason"] and not libero["programs"][0]["profiles"]
        assert libero["programs"][0]["program"]["scenarios"]
        site.call("PUT", "evaluations/blocked", body, who=who, code=status)
        return current

    unavailable("reader", "查看权限", 403)
    site.call("GET", "benchmarks", who="worker", code=403)
    other = site.call("GET", "benchmarks", project=site.project + "2", who="other")
    assert not other["binding"] and not any(
        p["profiles"] for b in other["benchmarks"] for p in b["programs"]
    )
    with site.db.session() as db:
        gates.maintenance(db, "draining")
        unavailable("owner", "维护", 409)
        gates.maintenance(db, "open")
        gates.activate(db, enabled, installed.digest())
        assert unavailable("editor", "未启用", 409)["binding"] is None
        gates.activate(db, installed, enabled.digest())
    assert site.call("GET", "benchmarks")["benchmarks"][0]["reason"] is None
    assert not site.call("GET", "runs")


def test_benchmarks_check_all_pinned_inputs_without_material_reads(site, installed, monkeypatch):
    queries = []
    execute = database.psycopg.Connection.execute

    def count(db, query, *args, **kwargs):
        if "versions" in str(query).lower():
            queries.append(str(query).lower())
        return execute(db, query, *args, **kwargs)

    def unexpected(*args, **kwargs):
        pytest.fail("listing profiles must not read the materials")

    with monkeypatch.context() as patch:
        patch.setattr(database.psycopg.Connection, "execute", count)
        patch.setattr(Entry, "read", unexpected)
        patch.setattr(Entry, "check", unexpected)
        site.call("GET", "benchmarks")
    assert len(queries) == 1 and "manifest" not in queries[0]

    first, other = installed.evaluations
    body = selection(installed)
    with site.db.session() as db:
        for ref, field, invalid, valid in (
            (first.environment, "state", "hidden", "ready"),
            (first.policy.normalization, "kind", "weights", "material"),
            (first.launches["policy"], "available", False, True),
            (first.launches["benchmark"], "sha256", "0" * 64, first.launches["benchmark"].sha256),
            (first.protocol, "available", False, True),
        ):
            update = sql.SQL("UPDATE versions SET {}=%s WHERE project=%s AND id=%s").format(
                sql.Identifier(field)
            )
            db.execute(update, (invalid, site.project, ref.version_id))
            current = site.call("GET", "benchmarks")["benchmarks"][0]
            assert "材料" in current["reason"]
            assert [p["digest"] for p in current["programs"][0]["profiles"]] == (
                [] if ref == other.protocol else [other.digest()]
            )
            site.call("PUT", "evaluations/stale", body, code=409)
            db.execute(update, (valid, site.project, ref.version_id))
    assert site.call("GET", "benchmarks")["benchmarks"][0]["reason"] is None


def test_matrix_preserves_selected_task_and_weight_order_across_pages(site, installed):
    profiles = installed.evaluations[::-1]
    cases = tuple(
        Choice(group=s.group, task=s.task, seed=s.seed, count=count)
        for s, count in zip(profiles[0].program.scenarios[:2][::-1], (1, 20), strict=True)
    )
    body = Selection(
        benchmark="libero",
        binding=installed.digest(),
        profiles=tuple(p.digest() for p in profiles),
        cases=cases,
    )
    first = site.call("PUT", "evaluations/first", body)
    site.call("PUT", "evaluations/first", body.model_copy(update={"cases": cases[::-1]}), code=409)
    site.call("PUT", "evaluations/second", selection(installed))
    [latest] = site.call("GET", "evaluations?limit=1")
    assert latest["key"] == "second" and latest["jobs"] == 1
    [earlier] = site.call("GET", f"evaluations?before={latest['seq']}&limit=1")
    assert earlier["key"] == "first" and earlier["jobs"] == 4
    report = site.call("GET", "evaluations/first")
    assert [row["run_id"] for row in report["runs"]] == first["runs"]
    assert [(r["task"], r["weights"]["sha256"], r["requested"]) for r in report["runs"]] == [
        (c.task, p.policy.weights.sha256, c.count) for c in cases for p in profiles
    ]
    assert len(report["native"]) == 2 and all(t["filled"] == 0 for t in report["native"])


def test_schedule_full_protocols_from_public_catalog_without_dispatch(
    site, enabled, staged_evaluation
):
    install, records, _ = staged_evaluation
    seeds = {"libero": (7,), "robotwin": (0,), "robocasa": (7,), "robodojo": (0, 1, 2)}
    profiles = tuple(
        install(enabled, key, seed, f"{key}-{seed}")
        for key, values in seeds.items()
        for seed in values
    )
    with evaluation_api(site, enabled, profiles, records):
        catalog = site.call("GET", "benchmarks")
        assert {b["id"] for b in catalog["benchmarks"]} == set(seeds)
        jobs = set()
        for benchmark in catalog["benchmarks"]:
            assert benchmark["reason"] is None
            programs = benchmark["programs"]
            body = Selection(
                benchmark=benchmark["id"],
                binding=catalog["binding"],
                profiles=tuple(p["profiles"][0]["digest"] for p in reversed(programs)),
                cases=tuple(
                    Choice(group=s["group"], task=s["task"], seed=s["seed"], count=s["repetitions"])
                    for p in programs
                    for s in p["program"]["scenarios"]
                ),
            )
            path = "evaluations/full-" + benchmark["id"]
            receipt = site.call("PUT", path, body)
            assert site.call("PUT", path, body) == receipt
            jobs.update(receipt["runs"])
            report = site.call("GET", path)
            assert [r["run_id"] for r in report["runs"]] == receipt["runs"]
            assert [(r["group"], r["task"], r["seed"]) for r in report["runs"]] == [
                (c.group, c.task, c.seed) for c in body.cases
            ]
            assert sum(g["missing"] for g in report["groups"]) == benchmark["episodes"]
            assert all(
                row["missing"] == row["requested"] == row["maximum"]
                and row["native_failures"] == 0
                and row["success_rate"] is None
                for row in report["runs"]
            )
            assert report["native"] and not any(t["filled"] for t in report["native"])
        assert len(jobs) == sum(e["jobs"] for e in site.call("GET", "evaluations")) == 352
    with site.db.session() as db:
        for table in ("native_jobs", "batches"):
            query = sql.SQL("SELECT 1 FROM {} WHERE project=%s LIMIT 1").format(
                sql.Identifier(table)
            )
            assert db.execute(query, (site.project,)).fetchone() is None


def live(site, installed, db, *, count=1):
    body = selection(installed)
    body = body.model_copy(update={"cases": (body.cases[0].model_copy(update={"count": count}),)})
    run_id = site.call("PUT", "evaluations/session", body)["runs"][0]
    run = site.call("GET", "runs/" + run_id)
    prepare = registered(site, db, "prepare")
    assert prepare.details["input"] == installed.evaluations[0].inputs.digest()
    free(db, prepare, "succeeded")
    return attach(site, db, run)


def attach(site, db, run):
    job = registered(site, db, "device")
    assert job.key == (site.project, run["run_id"])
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
            run_id=run["run_id"],
            pod_uid=uid,
            attempt_id=job.attempt,
            config_sha256=run["config_sha256"],
        ),
        run["request"]["config"],
    )


def test_indexed_scene_loss_triggers_exactly_one_repair(
    site, installed, staged_evaluation, tmp_path, monkeypatch
):
    selected = selection(installed)
    run = site.call("PUT", "evaluations/loss", selected)["runs"][0]
    inputs = installed.evaluations[0].inputs
    cache = tmp_path / "cache"
    cache.mkdir()
    local = cache / inputs.digest()
    mounts = {
        "/bundle-key": local / "ready",
        "/inputs": local / "input",
        "/app/third_party/libero": local / "libero",
    }
    monkeypatch.setattr(session, "Path", mounts.__getitem__)
    monkeypatch.setenv("BUNDLE_KEY", inputs.digest())
    monkeypatch.setenv("RUN_ID", run)
    monkeypatch.setenv("ROLE", "benchmark")
    app = trial_api(site, installed, monkeypatch, tmp_path)
    monkeypatch.setattr("apps.api.trial.cluster.review", lambda k, token, n, a: Pod(token))
    with site.db.session() as db, TestClient(app) as api:
        for _ in range(2):
            prep = registered(site, db, "prepare")
            assert prepare_inputs(inputs, staged_evaluation[2], cache) == "prepared"
            free(db, prep, "succeeded")
            attempt = registered(site, db, "device")
            job = attempt.job
            job.pod_uid = uuid4().hex
            status = dict(phase="Running", conditions=[dict(type="PodScheduled", status="True")])
            monkeypatch.setattr(job, "current", lambda s=status: {"status": s})
            monkeypatch.setattr(job, "observations", list)
            monkeypatch.setattr(job, "allocated", lambda pod: True)
            monkeypatch.setattr(job, "log", lambda pod, role: "")
            polls = watch(
                db,
                attempt.key,
                attempt.attempt,
                job,
                Startup(False, 30),
                {},
                monotonic(),
                preparation=False,
                scheduled_run=True,
            )
            next(polls)
            response = api.get("/instance", headers={"Authorization": "Bearer " + job.pod_uid})
            data = response.raise_for_status().json()
            assert data["inventory"] == inputs.inventory.model_dump(mode="json")
            assert data["sizes"] == {m.path: m.size for m in inputs.files.members}
            assert ".bddl" not in response.text
            monkeypatch.setattr(session, "authorized", lambda path, record=data: record)
            monkeypatch.setenv("POD_UID", job.pod_uid)
            assert session.assignment(evaluation=True)[0] == data["task"]
            case = selected.cases[0]
            scene = local / "libero/libero/libero/bddl_files" / case.group / (case.task + ".bddl")
            scene.unlink()
            session.check_inputs(data, "policy")
            with pytest.raises(SystemExit) as failed:
                session.assignment(evaluation=True)
            assert failed.value.code == 44
            status["containerStatuses"] = [
                dict(name="benchmark", state=dict(terminated=dict(exitCode=failed.value.code)))
            ]
            with pytest.raises(StopIteration) as stopped:
                next(polls)
            assert stopped.value.value == "missing-input"
            free(db, attempt, stopped.value.value)
        assert not queue.candidate(db, "prepare", 1)
        assert not queue.candidate(db, "device", 1)
    [report] = site.call("GET", "evaluations/loss")["runs"]
    assert report["failure"] == "missing-input" and report["missing"] == 1


def native(tmp, binding, cfg, *, corrupt=False, start=0, size=1, upload="sealed"):
    records, files = [], {}
    stop = start + size
    for i in range(start, stop):
        name = f"episode-{i}"
        success = i % 2 == 1
        record = dict(
            binding=binding.model_dump(),
            case=dict(
                cfg["evaluation"]["scenario"],
                index=i,
                work_id=name,
                weights=cfg["policy"]["weights"]["sha256"],
            ),
            benchmark="libero",
            episode=i,
            work_id=name,
            vectorized=cfg["evaluation"]["vectorized"],
            instruction="actual native prompt",
            frame_count=600,
            observation_count=601,
            requests=120,
            replan_steps=5,
            remaining_actions_discarded=0,
            first_decision_ns=0,
            settled_ns=250000000,
            initial_sha256="c" * 64,
            engine_done=False,
            native_seed=7 + i,
            steps=600,
            success=success,
            score=float(success),
            timing={"seconds": 2.5},
        )
        (tmp / (name + ".json")).write_bytes(canonical(dict(record, success=corrupt != success)))
        (tmp / (name + ".mp4")).write_bytes(b"fixture")
        records.append(record)
        for ext in ("json", "mp4"):
            path = name + "." + ext
            files[path] = Member.measure(tmp, path)
    attachments = tuple(files[k] for k in sorted(files))
    version = Manifest(members=attachments).version(upload)
    results = tuple(
        Result(
            work_id=row["work_id"],
            steps=600,
            termination="terminated" if row["success"] else "truncated",
            native_result="success" if row["success"] else "native_failure",
            source=Source(
                version=version,
                member=files[row["work_id"] + ".json"],
                episode=row["episode"],
                first_step=0,
                stop_step=600,
            ),
            trajectory=None,
            measurement=measure(row),
        )
        for row in records
    )
    return Batch(
        schema_version="artifacts/1",
        binding=binding,
        batch_index=start,
        results=results,
        attachments=attachments,
        metadata=(),
        checkpoints=tuple(
            Checkpoint(role=k, work_id=results[-1].work_id, steps=600)
            for k in ("benchmark", "policy")
        ),
        next_work_id=f"episode-{stop}" if stop < len(cfg["work"]) else None,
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
        assert report["runs"][0]["missing"] == int(corrupt)
        assert report["runs"][0]["native_failures"] == int(not corrupt)
        assert report["native"][0]["filled"] == 0
        if corrupt:
            free(db, job, "interrupted")


def submit(site, tmp, batch, upload):
    expected = site.call("PUT", "batches/" + upload, batch, who="worker")
    for i, member in enumerate(batch.attachments):
        site.stage(upload, (tmp / member.path).read_bytes(), i, who="worker")
    for _ in range(2):
        assert site.call("POST", f"uploads/{upload}/commit", who="worker") == expected


def test_evaluation_only_rejects_historical_operator_batch(site, installed):
    from .test_runs import submission

    # A legacy one-GPU operator run and its actual committed batch predate the restriction.
    cfg = installed.default.config
    old = installed.default.model_copy(
        update=dict(
            config=cfg.model_copy(
                update=dict(
                    action_source="operator",
                    policy=None,
                    participants=tuple(p for p in cfg.participants if p.role == "benchmark"),
                )
            )
        )
    )
    with TestClient(create_app(site.registry, site.tokens.get)) as previous:
        site.api = previous
        run = site.call("PUT", "requests/operator", old)
        binding = Binding(
            project_id=site.project,
            run_id=run["run_id"],
            pod_uid=site.tokens["worker"].uid,
            attempt_id="previous",
            config_sha256=run["config_sha256"],
        )
        with site.db.session() as db:
            db.execute("UPDATE runs SET state='running' WHERE id=%s", (binding.run_id,))
            db.execute(
                "INSERT INTO instances VALUES (%s,%s,%s,%s,now()+interval '1 hour')",
                (site.project, binding.run_id, binding.attempt_id, binding.pod_uid),
            )
        batch = submission(binding)
        batch = batch.model_copy(
            update=dict(checkpoints=tuple(c for c in batch.checkpoints if c.role == "benchmark"))
        )
        ref = site.call("PUT", "batches/operator", batch, who="worker")
        site.stage("operator", b"clip", who="worker")
        site.call("POST", "uploads/operator/commit", who="worker")
        path = "runs/" + binding.run_id
        body = dict(version=ref, scope="full", epoch=0)
        site.call("PUT", path + "/protection", body)
        before = site.call("GET", "protection")["versions"]
        row = next(r for r in before if r["version_id"] == "operator")
        assert row["scope"] == "full"
    limited = installed.model_copy(update={"evaluation_only": True})
    with site.db.session() as db:
        gates.activate(db, limited, installed.digest())
    with TestClient(create_app(site.registry, site.tokens.get, site=limited)) as restricted:
        site.api = restricted
        for scope in ("none", "full", "evidence"):
            selection = dict(body, epoch=row["epoch"], scope=scope)
            site.call("PUT", path + "/protection", selection, code=403)
        for action in ("actions/pause", "actions/resume", "actions/retry", "cancel"):
            site.call("POST", path + "/" + action, code=403)
        assert site.call("GET", "protection")["versions"] == before


def test_evaluation_only_binding(site, installed, tmp_path, monkeypatch):
    from unittest.mock import patch

    from apps.web.gateway import gateway
    from tools.delivery.probe import smoke

    from .test_versions import upload

    assert "evaluation_only" not in installed.model_dump()
    data = installed.model_dump(mode="json")
    data["evaluation_only"] = True
    with pytest.raises(ValueError, match="evaluation-only"):
        Trial.model_validate_json(canonical(dict(data, evaluations=[])))
    limited = Trial.model_validate_json(canonical(data))
    assert limited.digest() != installed.digest()
    with site.db.session() as db:
        gates.activate(db, limited, installed.digest())
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (site.project,))
        with pytest.raises(Conflict, match="only installed evaluations"):
            queue.enqueue(db, site.project, site.tokens["owner"], "other", limited.default, limited)
    with TestClient(create_app(site.registry, site.tokens.get, site=limited)) as api:
        site.api = api
        assert site.call("GET", "benchmarks")["binding"] == limited.digest()
        site.call("PUT", "evaluations/old", selection(installed), code=409)
        site.call("PUT", "requests/bypass", limited.default, code=403)
        site.call("PUT", "inspections/sample", limited.recipe, code=403)
        site.call("PUT", "uploads/input", upload(b"example"), code=403)
        site.call("POST", "uploads/input/commit", code=403)
        site.call("POST", "%61ssets/input/check?sha256=" + "1" * 64, code=403)
        site.call("DELETE", "versions/input", code=403)
        assert not site.call("GET", "runs")
        with site.db.session() as db:
            job, binding, cfg = live(site, limited, db)
            batch = native(tmp_path, binding, cfg)
            site.call("PUT", "batches/sealed", batch, code=403)
            submit(site, tmp_path, batch, "sealed")
            free(db, job, "succeeded")
        assert site.call("GET", "evaluations/session")["groups"][0]["valid"] == 1
        path = f"runs/{binding.run_id}/protection"
        body = dict(version=batch.results[0].source.version.model_dump(), epoch=0, scope="full")
        assert site.call("PUT", path, body) == body["version"]
        with site.db.session() as db:
            gates.activate(db, installed, limited.digest())
            site.call("PUT", path, dict(body, scope="none", epoch=1), code=403)
            gates.activate(db, limited, installed.digest())

    app = trial_api(site, limited, monkeypatch, tmp_path)
    origin = "http://127.0.0.1:8111"
    with TestClient(app, headers={"Authorization": "Bearer local"}) as upstream:
        with pytest.raises(ValueError, match="site environment"):
            gateway(upstream, origin, tmp_path, tmp_path, "testclient", environment="unknown")
        with TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient", environment="live"),
            base_url=origin,
            headers={"Origin": origin},
        ) as web:
            template = web.get("/api/trial").raise_for_status().json()
            assert template["evaluation_only"] and template["environment"] == "live"
            assert template["scheduled"] and "work" not in template
            assert web.put("/api/requests/key", json={"keep": False}).status_code == 403
            assert web.get("/api/evaluations/session").status_code == 200
        (tmp_path / "index.html").write_text('<div id="root"></div>')
        with site.db.session() as db:
            # Unexpired upload grants keep the site draining. New submissions
            # must be unavailable while the gateway still verifies its binding.
            gates.maintenance(db, "draining")
        catalog = upstream.get(f"/v1/projects/{site.project}/benchmarks").raise_for_status().json()
        assert not catalog["benchmarks"][0]["programs"][0]["profiles"]
        with patch(
            "httpx.Client",
            side_effect=lambda **kw: TestClient(
                gateway(upstream, origin, tmp_path, tmp_path, "testclient", environment="live"),
                base_url=kw["base_url"],
            ),
        ):
            assert smoke(8111, template=limited.digest())
            with pytest.raises(ValueError, match="evaluation binding"):
                smoke(8111, template=installed.digest())


def assert_memory_threshold(site, installed, count, minimum):
    class Card:
        remaining = minimum - 1

        def available(self, *, idle):
            assert idle
            return self.remaining

    body = selection(installed)
    choice = body.cases[0].model_copy(update={"count": count})
    site.call("PUT", "evaluations/budget", body.model_copy(update={"cases": (choice,)}))
    with site.db.session() as db:
        free(db, registered(site, db, "prepare"), "succeeded")
        card = Card()
        scheduler = Scheduler(db, None, device=card)
        assert scheduler.register("device") is None
        card.remaining = minimum
        job = scheduler.register("device")
        for container in job.job.body["spec"]["template"]["spec"]["containers"]:
            env = {v["name"]: v.get("value") for v in container["env"]}
            assert int(env["MINIMUM_MIB"]) == minimum
        free(db, job, "interrupted")


@pytest.mark.parametrize(("count", "minimum"), [(19, 13824), (20, 24048)])
def test_workload_memory_threshold_is_enforced_before_and_after_allocation(
    site, installed, count, minimum
):
    profile = site.call("GET", "benchmarks")["benchmarks"][0]["programs"][0]["profiles"][0]
    assert profile["minimum_mib"] == 13824 and profile["vectorized_mib"] == 24048
    assert_memory_threshold(site, installed, count, minimum)


def test_robodojo_preserves_the_bound_profile_and_enforces_the_measured_floor(
    site, enabled, staged_evaluation
):
    install, records, _ = staged_evaluation
    profile = install(enabled, "robodojo", 0)
    assert profile.minimum_mib == 22500
    with evaluation_api(site, enabled, (profile,), records) as candidate:
        catalog = site.call("GET", "benchmarks")["benchmarks"]
        dojo = next(item for item in catalog if item["id"] == "robodojo")
        [entry] = dojo["programs"][0]["profiles"]
        assert entry["digest"] == profile.digest() and entry["minimum_mib"] == 24048
        assert_memory_threshold(site, candidate, 1, 24048)


def test_full_libero_vector_commits_once_and_cannot_yield_a_partial_prefix(
    site, installed, tmp_path
):
    with site.db.session() as db:
        job, binding, cfg = live(site, installed, db, count=20)
        assert cfg["evaluation"]["vectorized"]
        truncated = native(tmp_path, binding, cfg, size=19)
        site.call("PUT", "batches/sealed", truncated, who="worker", code=409)
        path = "runs/" + binding.run_id
        site.call("POST", path + "/actions/pause")
        assert site.call("GET", path)["next_work_id"] == "episode-0"
        assert site.call("GET", "evaluations/session")["runs"][0]["valid"] == 0
        submit(site, tmp_path, native(tmp_path, binding, cfg, size=20), "sealed")
        free(db, job, "succeeded")
        run = site.call("GET", path)
        assert run["state"] == "completed" and run["next_work_id"] is None
        assert len(run["results"]) == 1 and len(run["results"][0]["batch"]["results"]) == 20
        report = site.call("GET", "evaluations/session")
        [row] = report["runs"]
        assert row["vectorized"] and row["valid"] == 20 and row["native_failures"] == 10
        assert row["seconds"] == 2.5 and row["comparison"]
        [table] = report["native"]
        assert table["filled"] == 1 and table["required"] == 40 and not table["complete"]
        assert table["groups"][0]["success_rate"] == table["cells"][0]["mean_score"] == 0.5


@pytest.mark.parametrize("reason", ["paused", "interrupted", "cancelled"])
def test_serial_evaluation_preserves_the_committed_prefix(
    site, installed, enabled, tmp_path, reason
):
    with site.db.session() as db:
        job, binding, cfg = live(site, installed, db, count=2)
        path = "runs/" + binding.run_id
        if reason == "paused":
            site.call("POST", path + "/actions/pause")
            assert queue.boundary(db, job.key, True, 300) == "paused"
        submit(site, tmp_path, native(tmp_path, binding, cfg), "sealed")
        if reason == "cancelled":
            site.call("POST", path + "/cancel")
        free(db, job, reason)
        site.call("POST", "uploads/sealed/commit", who="worker", code=403)
        run = site.call("GET", path)
        [partial] = site.call("GET", "evaluations/session")["runs"]
        assert partial["native_failures"] == partial["missing"] == 1
        assert partial["seconds"] == 2.5 and partial["comparison"]
        assert not queue.candidate(db, "device", 1, project=site.project)
        if reason == "cancelled":
            assert run["state"] == "cancelled" and partial["failure"] is None
            site.call("POST", path + "/actions/resume", code=409)
            return
        assert run["state"] == "preparing" and run["next_work_id"] == "episode-1"
        assert partial["failure"] == (None if reason == "paused" else "interrupted")
        # A different template may be active for new work. Reuse this run's frozen profile.
        gates.activate(db, enabled, installed.digest())
        site.call("PUT", "evaluations/stale", selection(installed), code=409)
        site.call("GET", "evaluations/stale", code=404)
        action = "resume" if reason == "paused" else "retry"
        site.call("POST", path + "/actions/" + action)
        second, renewed, same = attach(site, db, run)
        assert second.details["cursor"] == 1 and same == cfg and renewed.attempt_id != job.attempt
        old = native(tmp_path, renewed, cfg, upload="repeated")
        site.call("PUT", "batches/repeated", old, who="worker", code=409)
        submit(site, tmp_path, native(tmp_path, renewed, cfg, start=1, upload="tail"), "tail")
        free(db, second, "succeeded")
        [total] = site.call("GET", "evaluations/session")["runs"]
        assert total["state"] == "completed" and not total["failure"]
        assert total["valid"] == 2 and total["missing"] == 0 and total["success_rate"] == 0.5
        assert total["seconds"] == 5 and total["comparison"] != partial["comparison"]
        assert len(site.call("GET", path)["results"]) == 2


@pytest.mark.parametrize("cancel", [False, True])
def test_terminal_evaluation_preserves_attempt_error_without_double_counting(
    site, installed, tmp_path, cancel
):
    with site.db.session() as db:
        job, binding, cfg = live(site, installed, db, count=2 if cancel else 1)
        path = "runs/" + binding.run_id
        submit(site, tmp_path, native(tmp_path, binding, cfg), "sealed")
        free(db, job, "interrupted")
        if cancel:
            [pending] = site.call("GET", "evaluations")
            assert pending["failed"] == 1
            site.call("POST", path + "/cancel")
        [entry] = site.call("GET", "evaluations")
        assert entry["jobs"] == 1 and entry["failed"] == 0
        assert entry["cancelled"] == int(cancel)
        assert entry["completed"] == int(not cancel)
        [run] = site.call("GET", "evaluations/session")["runs"]
        assert run["state"] == ("cancelled" if cancel else "completed")
        assert run["valid"] == 1 and run["native_failures"] == 1
        assert site.call("GET", path + "/status")["failure"] == "interrupted"
        site.call("POST", path + "/actions/retry", code=409)


def test_migrate_v8_with_existing_dispatch_and_rollback_an_unsafe_attempt(site, enabled):
    schema = "assessment_" + uuid4().hex
    with site.db.session() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    target = database.Database(make_conninfo(site.db.dsn, options="-csearch_path=" + schema))
    with target.session() as db, db.transaction():
        db.execute(
            "CREATE TABLE schema_version (version integer PRIMARY KEY, checksum text NOT NULL)"
        )
        for i in range(1, 9):
            body = Path(database.__file__).with_name(f"{i:03d}.sql").read_bytes()
            db.execute(body.decode())
            db.execute("INSERT INTO schema_version VALUES (%s,%s)", (i, sha256(body).hexdigest()))
        db.execute("INSERT INTO project_members VALUES (%s,'alice','owner')", (site.project,))
        db.execute(
            """INSERT INTO runs(project,id,request_key,created_by,request,config_sha256,state)
               VALUES (%s,'existing','old','alice',%s,%s,'completed')""",
            (
                site.project,
                enabled.default.canonical_bytes().decode(),
                enabled.default.config.digest(),
            ),
        )
        db.execute(
            """INSERT INTO dispatch(project,run_id,site,gpu,interactive)
               VALUES (%s,'existing',%s,true,false)""",
            (site.project, enabled.model_dump_json()),
        )
        db.execute("INSERT INTO preparations VALUES (%s,'existing',false)", (site.project,))
    with pytest.raises(RuntimeError, match="close"):
        target.initialize(closed=True)
    with target.session() as db:
        assert db.execute("SELECT to_regclass('evaluation_sets') AS t").fetchone()["t"] is None
        gates.maintenance(db, "draining")
        gates.maintenance(db, "closed")
    target.initialize(closed=True)
    target.initialize(closed=True)
    with target.session() as db:
        assert db.execute("SELECT count(*) AS n FROM evaluation_runs").fetchone()["n"] == 0
        [row] = queue.listing(db, site.project, site.tokens["owner"], 100, 1)
        assert row["run_id"] == "existing" and row["evaluation_key"] is None


def test_select_native_batch_scope_from_current_receipt(site, installed, tmp_path, monkeypatch):
    from apps.web.gateway import gateway

    from .test_scheduler import trial_api

    with site.db.session() as db:
        job, binding, cfg = live(site, installed, db)
        batch = native(tmp_path, binding, cfg)
        submit(site, tmp_path, batch, "sealed")
        free(db, job, "succeeded")
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (site.project,))
        db.execute(
            """INSERT INTO protection_checks
            (project,version_id,epoch,sha256,point,checked_at)
            SELECT project,id,protection_epoch,sha256,'daily',now()
            FROM versions WHERE project=%s AND id='sealed'""",
            (site.project,),
        )

    def state():
        rows = site.call("GET", "protection")["versions"]
        (row,) = (r for r in rows if r["version_id"] == "sealed")
        return row["scope"], row["epoch"], row["state"]

    path = f"runs/{binding.run_id}/protection"
    ref = batch.results[0].source.version.model_dump()
    body = dict(version=ref, epoch=0, scope="full")
    assert state() == ("evidence", 0, "protected")
    for who in ("reader", "editor", "worker"):
        site.call("PUT", path, body, who=who, code=403)
    site.call("PUT", "runs/wrong/protection", body, code=409)
    site.call("PUT", path, dict(body, version=dict(ref, sha256="0" * 64)), code=409)
    site.call("PUT", path, dict(body, version=installed.recipe.model_dump()), code=409)
    site.call("PUT", path, dict(body, scope="other"), code=422)
    origin = "http://127.0.0.1:8111"
    app = trial_api(site, installed, monkeypatch, tmp_path)
    with (
        TestClient(app, headers={"Authorization": "Bearer local"}) as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"),
            base_url=origin,
            headers={"Origin": origin},
        ) as web,
    ):
        url = "/api/" + path
        assert web.put(url, json=body, headers={"Origin": "https://example.org"}).status_code == 403
        assert web.put(url, json=body).raise_for_status().json() == ref
        assert state() == ("full", 1, "pending")
        assert web.put(url, json=dict(body, scope="none")).status_code == 409
        assert state() == ("full", 1, "pending")
        assert (
            web.put(url, json=dict(body, scope="evidence", epoch=1)).raise_for_status().json()
            == ref
        )
        assert state() == ("evidence", 2, "pending")
        assert web.put(url, json=dict(body, scope="none", epoch=2)).raise_for_status().json() == ref
        assert state() == ("none", 3, "unprotected")
