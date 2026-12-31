"""Resources and models share immutable versions and the same ownership boundary."""

from dataclasses import replace
from hashlib import sha256

import psycopg
import pytest
from fastapi.testclient import TestClient

from apps.web.gateway import gateway
from contracts import Version
from contracts.api import Manifest, Upload
from contracts.artifacts import Member
from workbench.access import Conflict
from workbench.benchmarks.protocols import LIBERO_WEIGHTS
from workbench.execution import gates
from workbench.execution.retention import collect, sweep
from workbench.models.compatibility import candidates
from workbench.storage.content import Entry

from .test_scheduler import trial_api
from .test_versions import age, upload


def publish(site, key, data=b"body", kind="material", who="owner"):
    request = upload(data).model_copy(update={"kind": kind})
    ref = site.call("PUT", "uploads/" + key, request, who=who)
    site.stage(key, data, who=who)
    assert site.call("POST", "uploads/" + key + "/commit", who=who) == ref
    return ref


def path(ref, action="detail"):
    return f"assets/{ref['version_id']}/{action}?sha256={ref['sha256']}"


def note(ref, *deps, **options):
    return dict(version=ref, label="示范", source="本地登记", dependencies=list(deps), **options)


def review(site, ref, action, *, code=200, prior=None, who="owner"):
    row = prior or site.call("GET", path(ref))
    return site.call(
        "POST",
        "assets/decisions",
        dict(version=ref, review=row["review"], action=action),
        code=code,
        who=who,
    )


def test_library_permissions_pagination_and_provenance(site):
    a = publish(site, "a")
    b = publish(site, "b", who="editor")
    weights = publish(site, "pi", b"weights", "weights")
    cards = site.call("GET", "assets?kind=material&limit=1", who="reader")
    assert cards["access"] == "reader" and cards["after"] == "a"
    assert cards["items"][0]["version_id"] == "a" and "manifest" not in cards["items"][0]
    assert site.call("GET", "assets?kind=material&after=a")["items"][0]["version_id"] == "b"
    assert [x["version_id"] for x in site.call("GET", "assets?kind=weights")["items"]] == ["pi"]
    assert not site.call("GET", "assets?kind=material&q=%25")["items"]
    site.call("GET", "assets?kind=weights", who="worker", code=403)
    site.call("GET", path(a), who="other", code=403)
    site.call("GET", path(a), who="other", project=site.project + "2", code=404)
    site.call("GET", path(dict(a, sha256="0" * 64)), code=409)
    site.call("PUT", "assets/source", note(a), who="editor", code=403)
    site.call("PUT", "assets/source", note(b, a), who="reader", code=403)
    site.call("PUT", "assets/source", note(a, training="wrong kind"), code=409)
    site.call("PUT", "assets/source", note(b, b), code=422)
    site.call("PUT", "assets/source", note(b, dict(a, sha256="0" * 64)), code=409)
    site.call("PUT", "assets/source", note(b, dict(a, version_id="other-project")), code=409)
    assert site.call("PUT", "assets/source", note(b, a), who="editor") == b
    assert site.call("PUT", "assets/source", note(b, a), who="editor") == b
    site.call("PUT", "assets/source", note(a, b), code=409)
    site.call("PUT", "assets/source", note(b), code=409)
    site.call("PUT", "assets/source", note(weights, b, family="pi05", training="batch3"))
    detail = site.call("GET", path(weights))
    assert detail["note"]["training"] == "batch3" and not detail["can_declare"]
    assert not detail["candidates"] and not detail["runs"] and detail["inventory"]["protected"]
    assert site.call("GET", "assets?kind=weights&q=batch3")["items"][0]["family"] == "pi05"
    assert detail["dependencies"][0]["sha256"] == b["sha256"]
    assert site.call("GET", path(b))["dependents"][0]["version_id"] == "pi"


def test_review_cas_retention_and_legacy_guard(site):
    primary = publish(site, "base")
    child = publish(site, "model", kind="weights")
    for ref in (primary, child):
        age(site, ref["version_id"])
        review(site, ref, "unprotect", who="editor", code=403)
        review(site, ref, "unprotect")
    prior = site.call("GET", path(primary))
    site.call("PUT", "assets/source", note(child, primary, training="manual"))
    review(site, primary, "hide", prior=prior, code=409)
    review(site, primary, "hide")
    review(site, primary, "release", code=409)
    with pytest.raises(Conflict, match="retained"):
        collect(site.registry, site.project, site.tokens["owner"], "base")
    with site.db.session() as db, pytest.raises(psycopg.errors.RaiseException, match="dependent"):
        db.execute(
            "UPDATE versions SET state='deleting' WHERE project=%s AND id='base'", (site.project,)
        )
    assert not site.call("GET", "assets?kind=material")["items"]
    assert (
        site.call("GET", "assets?kind=material&show_hidden=true")["items"][0]["state"] == "hidden"
    )
    review(site, child, "hide")
    for ref in (child, primary):
        prior = site.call("GET", path(ref))
        assert "release" in prior["actions"]
        review(site, ref, "release")
        assert "queued" in site.call("GET", path(ref))["blocked"]
        review(site, ref, "release", prior=prior, code=409)
        assert sweep(site.registry)
        after = site.call("GET", path(ref))
        assert not after["actions"] and after["inventory"]["state"] == "released"


def test_selection_race_and_recovery_fence(site):
    ref = publish(site, "v")
    review(site, ref, "hide")
    review(site, ref, "release", code=409)
    review(site, ref, "unprotect")
    assert "grant" in site.call("GET", path(ref))["blocked"]
    age(site, "v")
    prior = site.call("GET", path(ref))
    review(site, ref, "protect")
    review(site, ref, "unprotect")
    review(site, ref, "release", prior=prior, code=409)
    with site.db.session() as db:
        db.execute("UPDATE recovery_state SET operation='archiving'")
        try:
            assert "recovery" in site.call("GET", path(ref))["blocked"]
            review(site, ref, "release", code=409)
        finally:
            db.execute("UPDATE recovery_state SET operation=NULL")


def test_file_input_stays_visible_through_queue_and_pause(site, enabled):
    ref = publish(site, "file")
    prior = site.call("GET", path(ref))
    assert "hide" in prior["actions"]
    run = site.call("PUT", "inspections/queued", ref)
    run_path = "runs/" + run["run_id"]
    review(site, ref, "hide", prior=prior, code=409)
    for action in ("pause", "resume"):
        site.call("POST", run_path + "/actions/" + action)
        current = site.call("GET", path(ref))
        assert "active_input" in current["blocked"] and "hide" not in current["actions"]
        review(site, ref, "hide", code=409)
        site.call("DELETE", "versions/file", code=409)
        assert site.call("GET", "versions/file/members/0?sha256=" + ref["sha256"]) == b"body"
    assert site.call("POST", run_path + "/cancel")["state"] == "cancelled"
    review(site, ref, "hide")
    hidden = site.call("GET", path(ref))
    assert "active_input" not in hidden["blocked"] and "referenced" in hidden["blocked"]
    assert hidden["inventory"]["state"] == "hidden"


def test_catalog_scope_symlinks_recheck_and_removal(site, tmp_path):
    root = tmp_path / "materials"
    root.mkdir()
    original = root / "weights"
    original.write_bytes(b"original")
    manifest = Manifest(members=(Member.measure(root, "weights"),))
    obj = Entry(root, Upload(kind="weights", manifest=manifest))
    site.registry.catalog[site.project, "local", "pi05"] = obj
    site.registry.catalog[site.project + "2", "private", "secret"] = obj
    catalog = "assets/catalog?kind=weights"
    site.call("GET", catalog, who="reader", code=403)
    site.call("GET", catalog, who="worker", code=403)
    result = site.call("GET", catalog)
    assert result["total"] == 1 and "secret" not in str(result) and str(root) not in str(result)
    ext = result["items"][0]["external"]
    assert ext["entry"] == "pi05"
    body = dict(kind="weights", external=ext, private=True)
    url = "assets/trained/external"
    site.call("PUT", url, body, who="reader", code=403)
    site.call("PUT", url, body, who="other", project=site.project + "2", code=409)
    site.call("PUT", url, dict(body, kind="material"), code=409)
    site.call("PUT", url, dict(body, external=dict(ext, library=str(root))), code=422)
    site.call("PUT", url, dict(body, external=dict(ext, entry="../secret")), code=422)
    saved = site.call("PUT", url, body)
    ref = saved["version"]
    assert site.call("PUT", url, dict(body, private=False))["protected"]
    assert saved["protected"] and not site.objects.publisher.list_objects_v2(
        Bucket="final", Prefix=site.project + "/"
    ).get("Contents")
    alias = site.call("PUT", "assets/another/external", dict(body, private=False))["version"]
    site.call("POST", path(ref, "check"), who="reader", code=403)
    hidden = tmp_path / "elsewhere"
    original.rename(hidden)
    original.symlink_to(hidden)
    assert not site.call("POST", path(ref, "check"))["valid"]
    assert not site.call("GET", path(alias))["inventory"]["available"]
    assert not site.call("GET", path(ref))["checked"]["valid"]
    review(site, alias, "hide")
    assert "release" not in site.call("GET", path(alias))["actions"]
    original.unlink()
    original.write_bytes(b"changed!")
    assert not site.call("POST", path(ref, "check"))["valid"]
    original.write_bytes(b"original")
    assert site.call("POST", path(ref, "check"))["valid"]
    assert site.call("GET", path(ref))["checked"]["valid"]
    # Restore a missing original without making its hidden alias usable again.
    site.call("POST", path(alias, "check"), who="reader", code=403)
    assert site.call("POST", path(alias, "check"))["valid"]
    assert site.call("GET", path(alias))["inventory"]["state"] == "hidden"
    site.call("GET", "versions/another/members/0?sha256=" + alias["sha256"], code=409)
    review(site, alias, "release")
    assert sweep(site.registry)
    site.call("POST", path(alias, "check"), code=409)
    review(site, ref, "unprotect")
    review(site, ref, "hide")
    review(site, ref, "release")
    assert sweep(site.registry)
    assert site.call("GET", path(ref))["inventory"]["state"] == "released"
    assert original.read_bytes() == b"original"


@pytest.mark.parametrize("key", ["weights", "material"])
def test_template_input_safe_before_first_run(site, enabled, key):
    ref = site.call("GET", "versions/" + key)["version"]
    assert site.call("GET", path(ref))["bindings"]
    site.call("DELETE", "versions/" + key, who="reader", code=403)
    site.call("DELETE", "versions/" + key, code=409)
    assert site.call("GET", "versions/" + key)["state"] == "ready"


def test_hidden_template_input_cannot_be_queued(site, enabled):
    ref = enabled.default.config.policy.weights
    # Simulate an earlier client that hid the weight before installing the fix.
    with site.db.session() as db:
        db.execute(
            "UPDATE versions SET state='hidden' WHERE project=%s AND id=%s",
            (site.project, ref.version_id),
        )
    site.call("PUT", "versions/weights/collection?discard=false&release=" + ref.sha256, code=409)
    assert not sweep(site.registry)


def test_activation_and_collection_recheck_same_template_inputs(site, enabled, monkeypatch):
    from workbench.storage.objects import Objects

    ref = publish(site, "candidate")
    age(site, "candidate")
    review(site, ref, "unprotect")
    site.call("DELETE", "versions/candidate")
    url = "versions/candidate/collection?discard=false&release=" + ref["sha256"]
    site.call("PUT", url, code=202)
    changed = enabled.model_copy(update={"recipe": Version(**ref)})
    with site.db.session() as db:
        with pytest.raises(Conflict, match="template input"):
            gates.activate(db, changed, enabled.digest())
        # Old installations could switch despite a queued release. Neither
        # a stale collector nor a current one may act on that old decision.
        db.execute(
            "UPDATE active_bindings SET template=%s WHERE project=%s",
            (changed.digest(), site.project),
        )
        with pytest.raises(Conflict, match="template input"):
            gates.activate(db, changed, changed.digest())
        for template in (None, enabled, changed):
            assert sweep(site.registry, site=template)
            assert site.call("GET", "versions/candidate")["state"] == "hidden"
            retry = db.execute(
                """UPDATE collection SET due=now() WHERE project=%s AND version_id='candidate'
                RETURNING reason""",
                (site.project,),
            ).fetchone()
            assert retry == {"reason": "Conflict"}
        gates.activate(db, enabled, changed.digest())

    clear = Objects.clear

    def activate_during_cleanup(*args, **kwargs):
        with site.db.session() as db, pytest.raises(Conflict, match="template input"):
            gates.activate(db, changed, enabled.digest())
        return clear(*args, **kwargs)

    monkeypatch.setattr(Objects, "clear", activate_during_cleanup)
    assert sweep(site.registry, site=enabled)
    assert site.call("GET", "versions/candidate")["state"] == "released"


def test_unconfigured_collector_retains_hidden_input(site, enabled, tmp_path, monkeypatch):
    from apps.orchestrator import collector

    ref = publish(site, "unrelated")
    age(site, "unrelated")
    review(site, ref, "unprotect")
    review(site, ref, "hide")
    review(site, ref, "release")
    assert sweep(site.registry)
    assert site.call("GET", "versions/unrelated")["state"] == "hidden"
    with site.db.session() as db:
        db.execute("UPDATE collection SET due=now() WHERE project=%s", (site.project,))

    # Start a collector with the active project configuration and real storage.
    (tmp_path / "s3.json").write_text("{}")
    (tmp_path / "trial.json").write_bytes(enabled.canonical_bytes())
    monkeypatch.setattr(collector, "Path", lambda name: tmp_path / name.rsplit("/", 1)[1])
    monkeypatch.setattr(collector, "database", lambda: site.db)
    monkeypatch.setattr(collector, "make_registry", lambda *_: site.registry)

    def once(registry, **kwargs):
        assert sweep(registry, **kwargs)
        raise SystemExit

    monkeypatch.setattr(collector, "sweep", once)
    with pytest.raises(SystemExit):
        collector.main()
    assert site.call("GET", "versions/unrelated")["state"] == "released"


def test_other_project_with_same_input_can_retire_its_copy(site, enabled):
    other = replace(site, project=site.project + "2")
    other.registry.catalog[other.project, "fixtures", "weights"] = site.registry.catalog[
        site.project, "fixtures", "weights"
    ]
    ref = enabled.default.config.policy.weights
    other.call(
        "PUT",
        "versions/weights/external",
        dict(library="fixtures", entry="weights", sha256=ref.sha256),
        who="other",
    )
    other.call("DELETE", "versions/weights", who="other")
    other.call(
        "PUT",
        "versions/weights/collection?discard=false&release=" + ref.sha256,
        who="other",
        code=202,
    )
    assert sweep(site.registry, site=enabled)
    assert other.call("GET", "versions/weights", who="other")["state"] == "released"
    assert site.call("GET", "versions/weights")["state"] == "ready"


def test_actual_template_and_policy_history(site, enabled):
    weights = enabled.default.config.policy.weights.model_dump()
    material = enabled.default.config.task.model_dump()
    run = site.call("PUT", "requests/sample", enabled.default)
    for ref in (weights, material):
        row = site.call("GET", path(ref))
        assert row["bindings"] and "binding" in row["blocked"] and "hide" not in row["actions"]
        review(site, ref, "hide", code=409)
        assert run["run_id"] in row["inventory"]["referenced_by"]
    record = site.call("GET", path(weights))
    assert record["runs"][0]["config"] == run["config_sha256"] and not record["runs"][0]["released"]
    assert not record["candidates"]
    matches = candidates(LIBERO_WEIGHTS)
    assert len(matches) == 40 and all(r["name"] == "LIBERO" and r["seed"] == 7 for r in matches)
    assert not candidates(sha256(b"pi05").hexdigest())


def test_gateway_streamed_manifest_retry_and_review(site, enabled, monkeypatch, tmp_path):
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
        root = "/api/assets"
        assert web.get(root + "?kind=material").status_code == 200
        assert web.get(root + "/catalog?kind=weights").json()["total"] == 1
        assert (
            web.post(
                root + "/hash", content=b"a", headers={"Origin": "https://elsewhere"}
            ).status_code
            == 403
        )
        data = [b"metadata", b"x" * (2**20 + 1)]
        members = [
            dict(path=f"input/{i}", **web.post(root + "/hash", content=chunk).json())
            for i, chunk in enumerate(data)
        ]
        upload = dict(kind="weights", manifest=dict(members=members))
        url = root + "/gateway"
        assert (
            web.put(
                url + "/upload", content=b"x", headers={"Content-Type": "text/plain"}
            ).status_code
            == 415
        )
        ref = web.put(url + "/upload", json=upload).json()
        assert ref["version_id"] == "gateway"
        assert web.put(url + "/members/0", content=b"wrong").status_code == 409
        for i, chunk in enumerate(data):
            assert web.put(url + f"/members/{i}", content=chunk).json() == dict(closed=False)
        assert web.post(url + "/commit").json() == ref
        assert web.put(url + "/upload", json=upload).json() == ref
        assert web.put(url + "/members/1", content=data[1]).json() == dict(closed=True)
        assert web.post(url + "/commit").json() == ref
        assert (
            web.put(
                root + "/source", json=note(ref, training="Recorded by owner", family="pi05")
            ).json()
            == ref
        )
        pin = "?sha256=" + ref["sha256"]
        assert web.post(url + "/check" + pin).json()["valid"]
        response = web.get(url + "/members/1" + pin)
        assert (
            response.content == data[1] and "attachment" in response.headers["content-disposition"]
        )
        body = web.get(url + "/detail" + pin).json()
        assert (
            web.post(
                root + "/decisions", json=dict(version=ref, review=body["review"], action="hide")
            ).json()
            == ref
        )
        assert web.get(url + "/members/1" + pin).status_code == 409


def test_recheck_requires_live_identity_and_exact_content(site, monkeypatch):
    from workbench.storage.objects import Objects, object_key

    ref = publish(site, "immutable")
    expected = upload(b"body")
    with monkeypatch.context() as patch:
        read = Objects.read

        def revoke(*args):
            result = read(*args)
            site.tokens["editor"] = site.tokens["owner"]
            return result

        patch.setattr(Objects, "read", revoke)
        site.call("POST", path(ref, "check"), who="editor", code=401)
    assert site.call("GET", path(ref))["checked"] is None
    key = object_key(site.project, "immutable", expected.manifest.digest(), 0)
    site.objects.publisher.put_object(Bucket="final", Key=key, Body=b"drift")
    assert not site.call("POST", path(ref, "check"))["valid"]
    state = site.call("GET", path(ref))
    assert not state["inventory"]["available"] and not state["checked"]["valid"]
    assert "unavailable" in state["blocked"]
    site.objects.publisher.put_object(Bucket="final", Key=key, Body=b"body")
    assert site.call("POST", path(ref, "check"))["valid"]
    assert site.call("GET", path(ref))["inventory"]["available"]


def test_model_history_has_only_committed_policy_results(site, running, request_body):
    from .test_runs import prepare

    weights = request_body.config.policy.weights.model_dump()
    prepare(site, running, 0)
    before = site.call("GET", path(weights))["runs"][0]
    assert before["outcomes"] == {} and before["batches"] == 0
    site.call("POST", "uploads/part0/commit", who="worker")
    after = site.call("GET", path(weights))["runs"][0]
    assert after["outcomes"] == {"goal_reached": 1} and after["batches"] == 1
    assert not after["released"] and after["state"] == "running"
