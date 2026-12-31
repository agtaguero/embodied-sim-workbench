import json
from hashlib import sha256
from pathlib import Path

import pytest

from tools.delivery.build import Registry as ImageRegistry
from tools.delivery.build import inputs, scope
from tools.delivery.records import Records
from tools.delivery.release import check_retention, qualify, release
from workbench.storage.capacity import Full, identity, load, save


class Registry:
    def __init__(self):
        self.missing = set()
        self.copies = 0

    def inspect(self, side, ref, config):
        if ref in self.missing:
            raise ValueError("unavailable")

    def promote(self, row, existing):
        ref = row["image"].replace("candidate/", "online/")
        if ref != existing:
            self.copies += 1
        return ref


class Platform:
    def __init__(self):
        self.history = []
        self.broken = None

    def live(self):
        return (len(self.history), self.history[-1]) if self.history else (None, None)

    def apply(self, values):
        self.history.append(values)
        if self.broken == "interrupt":
            raise InterruptedError

    def verify(self, values):
        assert values == self.history[-1]
        if self.broken == values["runtime"]:
            raise RuntimeError("probe failed")
        return len(self.history), {"passed": True}

    def rollback(self, revision):
        self.history.append(self.history[revision - 1])


def image(i):
    return "candidate/web@sha256:" + str(i) * 64


def test_only_effective_dependencies_change_role_and_test_scope(tmp_path):
    def write(name, value):
        file = tmp_path / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(value)

    for name in (
        "deploy/images/roles.hcl",
        "deploy/images/Dockerfile.role",
        "workers/common/x.py",
        "workers/data/data.py",
        "workers/policy/adapter.py",
    ):
        write(name, "v1")

    def plan(role):
        return inputs(tmp_path, role, ["workers/" + role, "workers/common"], "base", {})

    base = [plan("policy"), plan("data")]
    write("workers/policy/adapter.py", "v2")
    assert plan("policy") != base[0] and plan("data") == base[1]
    write("workers/common/x.py", "v2")
    assert plan("data") != base[1]
    for provider in ("robotwin", "robocasa"):
        assert set(scope(["worker-sim-" + provider])) == {
            "gpu",
            "simulation",
            "software",
            "readback",
        }
    assert "browser" in scope(["worker-sim-libero"])
    assert set(scope(["web"])) == {"browser", "software"}
    assert {"gpu", "policy", "memory"} <= set(scope([], ["compilation"]))


def test_quota_counts_manifests_including_paused_and_rollback():
    assert (
        len(
            check_retention({"web": image(1)}, [{"web": image(1).replace("candidate", "online")}])[
                "web"
            ]
        )
        == 1
    )
    with pytest.raises(ValueError, match="quota"):
        check_retention({"web": image(4)}, [{"web": image(i)} for i in (1, 2, 3)])
    with pytest.raises(ValueError, match="target count"):
        check_retention({str(i): image(1) for i in range(9)}, [])


def test_full_release_sequence_stale_baseline_and_failed_readback(tmp_path):
    store = Records(tmp_path / "records")
    store.initialize()
    site = Platform()
    registry = Registry()

    def issue(i, runtime):
        target = {"runtime": runtime, "services": {}}
        key = store.record("BuildResult", dict(image=image(i), config=str(i), target="web"))
        checks = {t: [t] for t in ("browser", "software", "render")}
        proof = qualify(
            store,
            {"web": key},
            target,
            checks,
            lambda argv, images, settings: {"passed": True, "evidence": "isolated test"},
        )
        return proof, target

    def apply(args):
        return release(store, registry, site, *args, lambda: [])

    a = issue(1, "a")
    first = apply(a)
    with pytest.raises(ValueError, match="stale"):
        apply(a)
    second = apply(issue(2, "b"))
    assert load(store.pointer)["rollback"] == first
    active = store.read("Release", second)
    registry.missing.add(active["values"]["images"]["web"])
    c = issue(3, "c")
    with pytest.raises(ValueError, match="unavailable"):
        apply(c)
    assert load(store.pointer)["active"] == second
    registry.missing.clear()
    site.broken = "c"
    with pytest.raises(RuntimeError, match="probe"):
        apply(c)
    state = load(store.pointer)
    assert state["rollback"] == first and state["pending"] is None
    assert store.read("Release", state["active"])["values"] == active["values"]
    assert site.history[-1] == active["values"] and len(site.history) == 4
    copies = registry.copies
    apply(issue(2, "d"))
    assert registry.copies == copies
    site.broken = "interrupt"
    with pytest.raises(InterruptedError):
        apply(issue(2, "e"))
    assert load(store.pointer)["pending"]["phase"] == "apply"
    with pytest.raises(RuntimeError, match="pending"):
        apply(c)


def test_content_addressed_records_reject_replacement(tmp_path):
    store = Records(tmp_path / "records")
    store.initialize()
    key = store.record("BuildResult", {"abc": 123})
    assert key == store.record("BuildResult", {"abc": 123})
    with pytest.raises(ValueError, match="unexpected"):
        store.read("Qualification", key)
    (store.root / key).write_bytes((store.root / key).read_bytes().replace(b"123", b"321"))
    with pytest.raises(ValueError):
        store.read("BuildResult", key)


def test_build_proof_is_bound_to_selected_source_and_base(tmp_path):
    from tools.delivery.build import verify_inputs

    files = tmp_path / "deploy/images"
    files.mkdir(parents=True)
    (files / "roles.json").write_text('{"control":["main.py"]}')
    for file in ("roles.hcl", "Dockerfile.role"):
        (files / file).write_text("template")
    source = tmp_path / "main.py"
    source.write_text("v1")
    store = Records(tmp_path / "records")
    store.initialize()
    builds = {
        "control": store.record(
            "BuildResult",
            dict(
                target="control",
                tools={},
                platform="linux/amd64",
                inputs=inputs(tmp_path, "control", ["main.py"], "stable", {}),
            ),
        )
    }
    verify_inputs(tmp_path, {"control": "stable"}, store, builds)
    with pytest.raises(ValueError, match="target set"):
        verify_inputs(tmp_path, {"control": "stable"}, store, {})
    with pytest.raises(ValueError, match="revision"):
        verify_inputs(tmp_path, {"control": "other"}, store, builds)
    source.write_text("v2")
    with pytest.raises(ValueError, match="revision"):
        verify_inputs(tmp_path, {"control": "stable"}, store, builds)


def test_missing_evidence_and_unconfirmed_open_block_promotion(tmp_path):
    store = Records(tmp_path / "records")
    store.initialize()
    platform = Platform()
    target = {"runtime": "a", "services": {}}
    builds = {"web": store.record("BuildResult", dict(image=image(1), config="x", target="web"))}
    checks = {test: [test] for test in ("render", "browser", "software")}
    for result in ({"passed": True}, {"passed": "false", "evidence": "failed"}):
        with pytest.raises(ValueError, match="evidence"):
            qualify(store, builds, target, checks, lambda *args, report=result: report)
    proof = qualify(store, builds, target, checks, lambda *args: dict(passed=True, evidence="log"))

    def gate(mode):
        if mode == "open":
            raise RuntimeError("offline")

    with pytest.raises(RuntimeError, match="offline"):
        release(store, Registry(), platform, proof, target, lambda: [], maintenance=gate)
    state = load(store.pointer)
    assert state["pending"]["phase"] == "reopen"
    assert store.read("Release", state["active"])["revision"] == 1
    with pytest.raises(ValueError, match="pinned"):
        check_retention({"web": image(2)}, [{"web": "ambiguous:latest"}])


def test_runtime_only_change_retests_memory_without_copy_and_binds_compatibility(tmp_path):
    from tools.delivery.release import required_checks

    store = Records(tmp_path / "evidence")
    store.initialize()
    platform, registry = Platform(), Registry()
    builds = {
        "worker-policy-pi05": store.record(
            "BuildResult",
            dict(
                image=image(1).replace("web", "worker-policy-pi05"),
                config="x",
                target="worker-policy-pi05",
            ),
        )
    }
    initial = {"runtime": "locked", "services": {}, "compatible": False}
    updated = dict(initial, runtime="retested", compatible=True)

    def qualify_target(target, previous=None):
        tests = required_checks(previous, builds, target)
        assert {"gpu", "memory", "policy", "simulation"} <= set(tests)
        proof = qualify(
            store,
            builds,
            target,
            {k: [k] for k in tests},
            lambda *args: dict(passed=True, evidence="fixture"),
        )
        return proof

    proof = qualify_target(initial)
    with pytest.raises(ValueError, match="configuration"):
        release(store, registry, platform, proof, dict(initial, compatible=True), lambda: [])
    key = release(
        store, registry, platform, proof, initial, lambda: [], maintenance=lambda mode: None
    )
    proof = qualify_target(updated, store.read("Release", key))
    assert "compatibility" in store.read("Qualification", proof)["checks"]
    platform.broken = "retested"
    with pytest.raises(RuntimeError, match="probe"):
        release(store, registry, platform, proof, updated, lambda: [])
    assert platform.live()[1]["runtime"] == "locked"
    assert registry.copies == 1


@pytest.mark.parametrize("manual", (False, True), ids=["automatic", "manual"])
@pytest.mark.parametrize(
    "change",
    [
        "control",
        "scheduler",
        "alias-control",
        "alias-scheduler",
        "alias-api",
        "alias-web",
        "web-dispatch",
        "wrapper",
        "chart",
        "binding",
        "remove",
        "add",
        "registry",
        "worker-data",
        "add-worker",
        "remove-worker",
        "worker-registry",
        "web",
        "api",
        "display-only",
    ],
)
def test_compatible_release_preserves_scheduler_and_bound_workers(tmp_path, change, manual):
    from tools.delivery.release import required_checks
    from workbench.storage.capacity import digest

    store = Records(tmp_path / "records")
    store.initialize()
    registry, platform = Registry(), Platform()
    name = "dispatch" if change.startswith("alias-") else "scheduler"
    change = change.removeprefix("alias-")
    services = {
        "web": dict(
            revision="1", command=["python", "-m", "uvicorn", "apps.web.gateway:application"]
        ),
        "api": dict(
            revision="1", command=["python", "-m", "uvicorn", "apps.api.trial:application"]
        ),
    }
    if change == "web-dispatch":
        services["web"]["command"] = ["python", "-u", "-m", "apps.orchestrator.scheduler"]
    elif change == "wrapper":
        services["dispatch"] = dict(revision="1", command=["/bin/sh", "/start"])
    elif change != "add":
        services[name] = dict(
            revision="1", recreate=True, command=["python", "-m", "apps.orchestrator.scheduler"]
        )
    initial = dict(chart={"template": "v1"}, services=services, runtime={"template": "a"})
    if change == "display-only":
        web = dict(revision="1", command=["python", "-m", "http.server", "8080"])
        initial.update(services={"web": web}, runtime={"template": ""})

    def build(role, version):
        ref = image(version).replace("/web@", f"/{role}@")
        return store.record("BuildResult", dict(target=role, image=ref, config=str(version)))

    roles = ("web",) if change == "display-only" else ("web", "control", "worker-data")
    builds = {k: build(k, 1) for k in roles}

    def qualified(previous, target):
        checks = {k: [k] for k in required_checks(previous, builds, target)}
        return qualify(store, builds, target, checks, lambda *_: dict(passed=True, evidence="ok"))

    first = release(store, registry, platform, qualified(None, initial), initial, lambda: [])
    current = store.read("Release", first)
    updated = dict(initial, compatible=True, services=initial["services"].copy())
    if change in ("control", "web", "worker-data"):
        builds[change] = build(change, 2)
    elif change in ("display-only", "web-dispatch"):
        builds["web"] = build("web", 2)
    elif change == "wrapper":
        builds["control"] = build("control", 2)
    elif change == "add-worker":
        builds["worker-policy-pi05"] = build("worker-policy-pi05", 1)
    elif change == "remove-worker":
        del builds["worker-data"]
    elif change in ("scheduler", "api", "add"):
        key = "api" if change == "api" else name
        updated["services"][key] = dict(services.get(key, {}), revision="2")
    elif change == "remove":
        del updated["services"][name]
    elif change == "chart":
        updated["chart"] = {"template": "v2"}
    elif change == "binding":
        updated["runtime"] = {"template": "b"}
    elif change in ("registry", "worker-registry"):
        promote = registry.promote
        role = "control" if change == "registry" else "worker-data"
        registry.promote = lambda *args: promote(*args).replace(
            "online/" + role, "online/new/" + role
        )

    allowed = change in ("web", "api", "display-only")
    if allowed or change in ("registry", "worker-registry"):
        proof = qualified(current, updated)
    else:
        with pytest.raises(ValueError, match="maintenance"):
            qualified(current, updated)
        # An older tool could have issued a matching qualification without this check.
        proof = store.record(
            "Qualification",
            dict(
                baseline=first,
                builds=builds,
                target=digest(updated),
                checks=dict.fromkeys(required_checks(current, builds, updated), True),
                images={k: store.read("BuildResult", v)["image"] for k, v in builds.items()},
            ),
        )

    events = []

    def promote_candidate():
        return release(
            store,
            registry,
            platform,
            proof,
            updated,
            lambda: [],
            operator=None if manual else lambda action, *_: events.append(action),
            maintenance=events.append if manual and not updated["compatible"] else None,
        )

    if allowed:
        assert promote_candidate() != first
        assert events == ([] if manual else ["open"])
        assert len(platform.history) == 2
    else:
        with pytest.raises(ValueError, match="maintenance"):
            promote_candidate()
        assert not events
        assert platform.history == [current["values"]]
        state = load(store.pointer)
        assert state["active"] == first and not state["pending"]

    if change == "control":
        # A new qualification can use the maintenance path, including rollback.
        assert registry.copies == len(roles)  # The first install only.
        updated = dict(updated, compatible=False, runtime={"template": "b"})
        proof = qualified(current, updated)
        platform.broken = updated["runtime"]
        with pytest.raises(RuntimeError, match="probe"):
            promote_candidate()
        assert events == (["closed", "open"] if manual else ["closed", "rollback", "open"])
        assert platform.live() == (3, current["values"])
        assert load(store.pointer)["pending"] is None


def worker_site():
    return dict(
        site="example",
        namespace="lab",
        name="lab",
        runtime={},
        services={"web": dict(command=["python", "-m", "http.server"])},
        compatible=True,
        bases={"web": "base", "worker-data": "base"},
        maintenance={"open": ["python", "-m", "tools.delivery.admission", "open"]},
    )


def test_first_worker_build_precedes_binding(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tools.delivery import __main__ as manual

    config = dict(worker_site(), work=str(tmp_path), registry={}, capacity={"build": {}})
    config["maintenance"]["open"].extend(["--bindings", "/lab"])
    ledger = Mock()
    build = Mock(return_value={"worker-data": "first"})
    monkeypatch.setattr(manual, "export", lambda *_: None)
    monkeypatch.setattr(manual, "build", build)
    args = SimpleNamespace(action="build", operation="first", revision="a" * 40, builds=None)
    assert manual.manual(args, config, Mock(), ledger) == build.return_value
    build.assert_called_once()
    ledger.release.assert_called_once_with("build-first", confirmed=True)


@pytest.mark.parametrize("entry", ["auto", "verify", "release"])
@pytest.mark.parametrize("operator", ["unbound", "bound", "external"])
def test_worker_binding_checked_at_delivery_entry(tmp_path, monkeypatch, entry, operator):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tools.delivery import __main__ as manual
    from tools.delivery import automatic

    store = Records(tmp_path / "records")
    store.initialize()
    config = dict(worker_site(), work=str(tmp_path), registry={}, capacity={entry: {}})
    if operator == "external":
        config["maintenance"]["open"] = ["python", "-m", "external.admission", "open"]
    elif operator == "bound":
        config["runtime"]["template"] = "a" * 64
        config["maintenance"]["open"].append("--bindings=/lab")

    # A correctly configured site continues to the ordinary build checks.
    module = automatic if entry == "auto" else manual
    monkeypatch.setattr(module, "export", lambda *_: None)
    monkeypatch.setattr(module, "verify_inputs", Mock(side_effect=RuntimeError("verify inputs")))
    expected = (
        pytest.raises(ValueError, match="runtime.template")
        if operator == "unbound"
        else pytest.raises(RuntimeError, match="verify inputs")
    )
    with expected:
        if entry == "auto":
            save(store.pointer, dict(load(store.pointer), automation={"completed": None}))
            monkeypatch.setattr(automatic, "head", lambda: "a" * 40)
            monkeypatch.setattr(automatic, "Helm", lambda *_: Platform())
            controller = Mock(store=store, config=config)
            controller.current.return_value = None
            automatic.Delivery.auto(controller)
        else:
            builds = tmp_path / "builds.json"
            builds.write_text("{}")
            args = SimpleNamespace(
                action=entry,
                revision="a" * 40,
                operation="fixture",
                builds=builds,
                qualification=store.record("Qualification", {"builds": {}}),
            )
            manual.manual(args, config, store, Mock())
    state = load(store.pointer)
    assert state["active"] is state["pending"] is None


@pytest.mark.parametrize(
    ("template", "options", "valid"),
    [
        ("", ["--bindings", "/lab"], False),
        ("x" * 64, ["--bindings", "/lab"], False),
        ("a" * 64, [], False),
        ("a" * 64, ["--bindings="], False),
        ("a" * 64, ["--bindings", "--seconds", "4"], False),
        ("a" * 64, ["--bindings", "/lab", "--seconds", "bad"], False),
        ("a" * 64, ["--bindings", "/lab", "--seconds=-1"], False),
        ("a" * 64, ["--bindings", "/lab", "open"], False),
        ("a" * 64, ["--bindings", "/lab", "--bogus"], False),
        ("a" * 64, ["--bindings", "/lab", "--help"], False),
        ("a" * 64, ["--bindings", "/lab", "--seconds", "0"], True),
        ("a" * 64, ["--bindings=/lab"], True),
        ("a" * 64, ["--bindings", "/lab"], True),
    ],
)
def test_builtin_worker_settings_require_template_and_binding_argument(
    tmp_path, template, options, valid
):
    from tools.delivery.release import settings

    config = worker_site()
    config["maintenance"]["open"] = [
        "/usr/bin/python3",
        "-u",
        "-m",
        "tools.delivery.admission",
        "open",
        *options,
    ]
    config["runtime"]["template"] = template
    if valid:
        assert settings(config, tmp_path)["runtime"] == config["runtime"]
    else:
        with pytest.raises(ValueError, match="runtime.template|--bindings"):
            settings(config, tmp_path)


@pytest.mark.parametrize(
    "invocation",
    [
        ["-X", "utf8", "-m", "tools.delivery.admission"],
        ["-W", "ignore", "-m", "tools.delivery.admission"],
        ["--check-hash-based-pycs", "always", "-m", "tools.delivery.admission"],
        ["-uX", "utf8", "-Wignore", "-mtools.delivery.admission"],
        ["-um", "tools.delivery.admission"],
    ],
)
def test_admission_after_python_startup_options(tmp_path, invocation):
    from tools.delivery.release import settings

    config = worker_site()
    config["maintenance"]["open"] = ["python3", *invocation, "open", "--bindings", "/lab"]
    with pytest.raises(ValueError, match="runtime.template"):
        settings(config, tmp_path)
    config["runtime"]["template"] = "a" * 64
    assert settings(config, tmp_path)["compatible"]


def test_worker_requirements_are_specific_to_builtin_admission(tmp_path):
    from tools.delivery.release import settings

    config = worker_site()
    assert settings(dict(config, bases={"web": "base"}), tmp_path)["compatible"]
    for prefix in (["-m", "external.admission"], ["wrapper.py"], ["-c", "pass"], ["--", "x"]):
        config["maintenance"]["open"] = [
            "python",
            *prefix,
            "-m",
            "tools.delivery.admission",
            "open",
        ]
        assert settings(config, tmp_path)["compatible"]


def test_site_readback_checks_the_local_peak_and_each_blob(tmp_path, monkeypatch):
    def descriptor(body):
        return {"digest": "sha256:" + sha256(body).hexdigest(), "size": len(body)}

    config, layer = b"control", b"layer"
    manifest = {"config": descriptor(config), "layers": [descriptor(layer)]}
    raw = json.dumps(manifest).encode()
    image_ref = "registry/control@sha256:" + sha256(raw).hexdigest()
    device, ino = identity(tmp_path)
    capacity = {
        "volumes": {
            "cache": {"identity": [device, ino]},
            "work": {"identity": [device, ino]},
            "other": {"identity": [device + 1, ino]},
        },
        "release": {"cache": len(config), "work": len(layer) - 1, "other": 10_000},
    }
    registry = ImageRegistry(
        {"site": {"host": "registry", "auth": "a", "cert": "b"}},
        readback=tmp_path,
        capacity=capacity,
    )
    copies = []
    data = [config, b"wrong"]

    def run(action, *args):
        if action == "inspect":
            return raw
        assert action == "copy"
        copies.append(args)
        out = Path(args[-1].removeprefix("dir:"))
        for original, actual in zip((config, layer), data, strict=True):
            (out / sha256(original).hexdigest()).write_bytes(actual)

    monkeypatch.setattr(registry, "run", run)
    with pytest.raises(Full, match="readback budget"):
        registry.inspect("site", image_ref, descriptor(config)["digest"])
    assert not copies
    capacity["release"]["work"] += 1
    with pytest.raises(ValueError, match="corrupt"):
        registry.inspect("site", image_ref, descriptor(config)["digest"])
    data[1] = layer
    assert registry.inspect("site", image_ref, descriptor(config)["digest"]) in image_ref
    assert len(copies) == 2 and not list(tmp_path.iterdir())


def test_qualification_cannot_be_reused_on_another_commit_policy_or_tool(tmp_path):
    store = Records(tmp_path / "records")
    store.initialize(tool=image(1))
    platform, registry = Platform(), Registry()
    target = {"runtime": "a", "services": {}}
    builds = {"web": store.record("BuildResult", dict(image=image(1), config="x", target="web"))}
    source, policy = "a" * 40, "b" * 64
    proof = qualify(
        store,
        builds,
        target,
        {t: [t] for t in ("browser", "software", "render")},
        lambda *args: dict(passed=True, evidence="isolated"),
        source=source,
        policy=policy,
    )

    def promote(revision, approval):
        return release(
            store, registry, platform, proof, target, lambda: [], source=revision, policy=approval
        )

    with pytest.raises(ValueError, match="source commit"):
        promote("c" * 40, policy)
    with pytest.raises(ValueError, match="policy"):
        promote(source, "d" * 64)
    state = load(store.pointer)
    state["tools"]["current"] = image(2)
    save(store.pointer, state)
    with pytest.raises(ValueError, match="tool"):
        promote(source, policy)
    assert not registry.copies and not platform.history
    state["tools"]["current"] = image(1)
    save(store.pointer, state)
    active = store.read("Release", promote(source, policy))
    assert (active["source"], active["policy"], active["tool"]) == (source, policy, image(1))
