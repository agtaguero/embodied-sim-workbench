import json
import socket
import struct
from types import SimpleNamespace

import pytest

from contracts import Version
from contracts.api import Manifest
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Member
from workbench.benchmarks.libero import plan
from workbench.execution.jobs import Startup, specification
from workers.common import device, session
from workers.data import prepare as preparation
from workers.data.prepare import prepare


def test_assignment_tolerates_a_late_service_route(monkeypatch):
    from urllib.error import HTTPError, URLError

    results = iter(
        [
            URLError(ConnectionRefusedError()),
            HTTPError("/instance", 425, "wait", {}, None),
            {"authorized": True},
        ]
    )

    def read(path):
        assert path == "/instance"
        value = next(results)
        if isinstance(value, Exception):
            raise value
        return value

    delays = []
    monkeypatch.setattr(session.time, "sleep", delays.append)
    monkeypatch.setattr(session, "request", read)
    assert session.authorized("/instance") == {"authorized": True}
    assert delays == [0.3, 0.3]


@pytest.mark.parametrize("fault", ["timeout", "tls", "denied"])
def test_assignment_does_not_mask_errors_or_extend_its_deadline(monkeypatch, fault):
    from ssl import SSLCertVerificationError
    from urllib.error import HTTPError, URLError

    errors = {
        "timeout": URLError(ConnectionRefusedError()),
        "tls": URLError(SSLCertVerificationError()),
        "denied": HTTPError("/instance", 403, "no", {}, None),
    }

    def read(path):
        raise errors[fault]

    times = iter([1, 61] if fault == "timeout" else [1])
    monkeypatch.setattr(session.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(session, "request", read)
    with pytest.raises(URLError) as raised:
        session.authorized("/instance")
    assert raised.value is errors[fault]


@pytest.fixture
def trial(tmp_path):
    roles = ("data", "benchmark", "policy")
    images = {role: "localhost/" + role + "@sha256:" + "1" * 64 for role in roles}
    names = (
        "weights",
        "normalization",
        "task",
        "initial",
        "environment",
        "selected",
        "default",
        *roles,
    )
    versions = {name: Version(version_id=name, sha256="0" * 64) for name in names}
    original = tmp_path / "original"
    original.mkdir()
    for filename in ("input", "libero"):
        (original / filename).write_bytes(b"verified")
    manifest = Manifest(members=tuple(Member.measure(original, f) for f in ("input", "libero")))
    inputs = Inputs(
        project="test",
        node="node",
        namespace="test",
        account="worker",
        code="a" * 64,
        images=images,
        files=manifest,
    )
    return Trial(
        inputs=inputs,
        minimum_mib=13660,
        control_url="https://test",
        root="/lab",
        default=plan(versions, images, False),
        selected=plan(versions, images, True),
    )


def test_only_fixed_run_configs(trial):
    assert trial.retained(trial.default) == ()
    assert trial.retained(trial.selected) == ("episode-0",)
    with pytest.raises(ValueError):
        trial.retained(trial.default.model_copy(update={"sources": (trial.default.config.task,)}))


@pytest.mark.parametrize("cpu", [True, False])
def test_job_permissions_and_images(trial, cpu):
    job = specification(trial, "run", "attempt", cpu)
    pod = job["spec"]["template"]["spec"]
    assert job["spec"]["backoffLimit"] == 0 and pod["restartPolicy"] == "Never"
    assert pod["nodeSelector"] == {"kubernetes.io/hostname": "node"}
    assert "nodeName" not in pod and not pod["automountServiceAccountToken"]
    mounts = {c["name"]: {m["name"]: m for m in c["volumeMounts"]} for c in pod["containers"]}
    assert all(v["hostPath"]["type"] == "Directory" for v in pod["volumes"] if "hostPath" in v)
    assert "sock" not in str(pod)
    if cpu:
        assert pod["serviceAccountName"] == "prepare"
        assert "resourceClaims" not in pod and "claims" not in str(pod)
        assert mounts["data"]["original"]["readOnly"]
        assert "config" not in mounts["data"]
        assert not any(
            v.get("hostPath", {}).get("path") == trial.root + "/config" for v in pod["volumes"]
        )
        assert {"name": "BUNDLE_KEY", "value": trial.inputs.digest()} in pod["containers"][0]["env"]
        assert {c["image"] for c in pod["initContainers"]} == {
            trial.inputs.images[k] for k in ("benchmark", "policy")
        }
        return
    assert pod["resourceClaims"] == [{"name": "gpu", "resourceClaimTemplateName": "one-gpu"}]
    assert mounts.keys() == {"benchmark", "policy"}
    for c in pod["containers"]:
        assert c["image"] == trial.inputs.images[c["name"]] and c["imagePullPolicy"] == "Never"
        assert c["resources"]["claims"] == [{"name": "gpu"}]
        access = mounts[c["name"]]
        assert "original" not in access and access.keys() & mounts.keys() == {c["name"]}
        assert access[c["name"]]["readOnly"] and access["out"]["subPathExpr"] == "$(POD_UID)"


@pytest.mark.parametrize("scheduled", [True, False])
def test_wait_is_not_startup(scheduled):
    clock = Startup(False, 20)
    assert clock.observe(1, scheduled, not scheduled, False) == "waiting"
    assert clock.observe(1000, scheduled, not scheduled, False) == "waiting"
    assert clock.observe(1010, True, True, False) == "starting"
    assert clock.start == 1010
    assert clock.observe(1029, True, True, False) == "starting"
    assert clock.observe(1030, True, True, False) == "startup-timeout"


def test_cold_kit_startup_budget_is_limited_to_device_execution():
    dojo = SimpleNamespace(program=SimpleNamespace(benchmark="robodojo"))
    other = SimpleNamespace(program=SimpleNamespace(benchmark="libero"))
    clock = Startup.for_dispatch(True, dojo)
    assert clock.observe(1, True, False, False) == "waiting"
    assert clock.observe(1001, True, True, False) == "starting"
    assert clock.observe(1480, True, True, False) == "starting"
    assert clock.observe(1481, True, True, False) == "startup-timeout"
    assert Startup.for_dispatch(False, dojo) == Startup(True, 90)
    assert Startup.for_dispatch(True, other) == Startup(False, 90)
    assert Startup.for_dispatch(True, None) == Startup(False, 90)
    assert Startup.for_dispatch(True, dojo, 45) == Startup(False, 45)


def test_cpu_start_and_role_readiness():
    cpu = Startup(True, 5)
    assert cpu.observe(7, True, False, False) == "starting"
    assert cpu.observe(10, True, False, True) == "running"
    assert cpu.observe(500, True, False, True) == "running"
    assert cpu.start == 7 and cpu.ready == 10


@pytest.mark.parametrize("fault", ["pod", "key", "inputs", "missing"])
def test_preparation_rejects_wrong_binding_before_cache_access(trial, tmp_path, monkeypatch, fault):
    response = {
        "pod": "worker",
        "key": trial.inputs.digest(),
        "inputs": trial.inputs.model_dump(mode="json"),
    }
    if fault == "missing":
        del response["inputs"]
    elif fault == "inputs":
        response["inputs"]["code"] = "f" * 64
    else:
        response[fault] = "other"
    monkeypatch.setenv("POD_UID", "worker")
    monkeypatch.setenv("BUNDLE_KEY", trial.inputs.digest())
    monkeypatch.setattr(preparation, "Path", lambda name: tmp_path / name.lstrip("/"))
    monkeypatch.setattr(preparation, "authorized", lambda path: response)
    (tmp_path / "cache").mkdir()
    with pytest.raises(PermissionError if fault in ("pod", "key") else ValueError):
        preparation.main()
    assert not list((tmp_path / "cache").iterdir())


def test_prepare_reuse_and_quarantine(trial, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    source = tmp_path / "original"
    inputs = trial.inputs
    assert prepare(inputs, source, cache) == "prepared"
    assert prepare(inputs, source, cache) == "reused"
    path = cache / inputs.digest() / "input"
    path.write_bytes(b"corrupt")
    assert prepare(inputs, source, cache) == "prepared"
    assert path.read_bytes() == b"verified" and len(list(cache.glob("quarantine-*"))) == 1
    path.unlink()
    (source / "input").write_bytes(b"bad source")
    with pytest.raises(ValueError, match="mismatch"):
        prepare(inputs, source, cache)
    assert not path.parent.exists()


def test_gate_denies_both_roles_before_loading(monkeypatch, tmp_path):
    monkeypatch.setattr(device, "Path", lambda _: tmp_path / "device.json")
    monkeypatch.setattr(device, "memory", lambda: ("card", 13659))
    monkeypatch.setenv("MINIMUM_MIB", "13660")
    for leader in (True, False):
        with pytest.raises(SystemExit) as error:
            device.admit(leader)
        assert error.value.code == 42


@pytest.mark.parametrize("size", [0, 2**20 + 1])
def test_frame_bounds(size):
    first, other = socket.socketpair()
    with first, other, pytest.raises(ValueError):
        first.sendall(struct.pack("!I", size))
        session.receive(other)


def test_short_stream():
    first, other = socket.socketpair()
    with first, other, pytest.raises(EOFError):
        first.sendall(struct.pack("!I", 2) + b"a")
        first.shutdown(socket.SHUT_WR)
        session.receive(other)


@pytest.mark.parametrize("changed", ["reset_id", "step", "work_id", "digest", "binding", "horizon"])
def test_old_actions_do_not_cross_reset(task, changed):
    current = task.model_dump(mode="json")
    payload = b"observation"
    cursor = {"reset_id": "new", "step": 0, "work_id": "episode-1"}
    response = {
        "schema_version": "execution/1",
        "kind": "actions",
        "binding": current["binding"].copy(),
        "cursor": cursor.copy(),
        "observation_sha256": session.digest(payload),
        "actions": [[0.0] * 7] * current["config"]["policy"]["horizon"],
    }
    if changed in cursor:
        response["cursor"][changed] = "previous"
    elif changed == "digest":
        response["observation_sha256"] = "0" * 64
    elif changed == "binding":
        response["binding"]["pod_uid"] = "other"
    else:
        response["actions"].pop()
    first, other = socket.socketpair()
    with first, other, pytest.raises(ValueError, match="stale"):
        session.send(first, json.dumps(response).encode())
        session.exchange(other, current, cursor, payload)


def test_fast_check_fails_closed_when_a_prepared_file_disappears(tmp_path, monkeypatch):
    marker = tmp_path / "key"
    marker.write_text("expected")
    model = tmp_path / "weights"
    model.write_bytes(b"read only")
    monkeypatch.setenv("BUNDLE_KEY", "expected")
    monkeypatch.setattr(session, "Path", lambda name: marker if name == "/bundle-key" else tmp_path)
    data = {"bundle": "expected", "sizes": {"input/weights": 9, "libero/artifact": 17}}
    session.check_inputs(data, "policy")
    model.unlink()
    with pytest.raises(ValueError, match="missing"):
        session.check_inputs(data, "policy")
    marker.write_text("other")
    with pytest.raises(ValueError, match="wrong"):
        session.check_inputs(data, "benchmark")


@pytest.mark.parametrize(
    ("key", "fault"),
    [
        ("libero", "missing"),
        ("robotwin", "missing"),
        ("robocasa", "missing"),
        ("robotwin", "length"),
        ("robotwin", "file-link"),
        ("robotwin", "folder-link"),
        ("robotwin", "type"),
        ("robotwin", "digest"),
        ("robotwin", "size"),
        ("robotwin", "binding"),
    ],
)
def test_production_checks_indexed_scenes_and_legacy_direct_files(
    trial, staged_evaluation, staged_demonstration, tmp_path, monkeypatch, key, fault
):
    _, install = staged_demonstration(trial, key)
    native = install()
    inputs = native.inputs
    cache = tmp_path / "cache"
    cache.mkdir()
    assert prepare(inputs, staged_evaluation[2], cache) == "prepared"
    folder = cache / inputs.digest()
    root = folder / key
    mount = "/app/third_party/libero" if key == "libero" else "/materials"
    mounts = {"/bundle-key": folder / "ready", mount: root}
    config = native.request.config
    data = {
        "bundle": inputs.digest(),
        "sizes": {m.path: m.size for m in inputs.files.members},
        "recipe": native.recipe.model_dump(mode="json"),
        "task": {
            "config": config.model_dump(mode="json"),
            "binding": dict(run_id="run", pod_uid="pod", config_sha256=config.digest()),
        },
    }
    if inputs.inventory:
        data["inventory"] = inputs.inventory.model_dump(mode="json")
    monkeypatch.setenv("BUNDLE_KEY", data["bundle"])
    monkeypatch.setenv("POD_UID", "pod")
    monkeypatch.setenv("RUN_ID", "run")
    monkeypatch.setattr(session, "Path", mounts.__getitem__)
    monkeypatch.setattr(session, "authorized", lambda path: data)
    assert session.native_assignment("benchmark") == (data["task"], data["recipe"])
    scene = next(root.rglob("scene.xml" if inputs.inventory else "*.bddl"))
    if fault == "missing":
        scene.unlink()
    elif fault == "length":
        scene.write_bytes(b"")
    elif fault in ("file-link", "folder-link"):
        target = scene if fault == "file-link" else scene.parent
        target.symlink_to(target.rename(tmp_path / "outside"))
    elif fault == "type":
        scene.unlink()
        scene.mkdir()
    elif fault in ("digest", "binding"):
        # Same length and all paths still valid, but a different manifest.
        index = root / "wb-inventory.json"
        content = json.loads(index.read_bytes())
        content["members"][0]["sha256"] = "0" * 64
        index.write_bytes(session.canonical(content))
        if fault == "binding":
            data["inventory"]["index"]["sha256"] = session.digest(index.read_bytes())
    else:
        data["inventory"]["size"] += 1
    assert session.native_assignment("data") == (data["task"], data["recipe"])
    with pytest.raises(SystemExit) as stopped:
        session.native_assignment("benchmark")
    assert stopped.value.code == 44


def test_only_pinned_gpu_configurations(trial):
    for patch in (
        {"minimum_mib": 13659},
        {"root": "/wrong/../root"},
        {"control_url": "http://test"},
    ):
        with pytest.raises(ValueError):
            Trial.model_validate({**trial.model_dump(), **patch})
    data = trial.model_dump()
    data["inputs"]["images"]["policy"] = "localhost/policy:latest"
    with pytest.raises(ValueError):
        Trial.model_validate(data)


@pytest.mark.parametrize(("prep", "data"), [(True, False), (False, True), (False, False)])
def test_packaged_workers_never_shadow_image_code(trial, prep, data):
    packed = trial.model_copy(update={"packaged": True})
    pod = specification(packed, "run", "attempt", prep, data=data, start=1)["spec"]["template"][
        "spec"
    ]
    assert not any(v["name"] == "code" for v in pod["volumes"])
    for role in pod["containers"]:
        assert "@sha256:" in role["image"]
        assert not any(v["mountPath"] == "/code" for v in role["volumeMounts"])
        assert {"name": "WORK_INDEX", "value": "1"} in role["env"]
    assert ("resourceClaims" in pod) == (not prep and not data)


def test_concurrent_prepare_recovers_after_interrupted_copy(trial, tmp_path, monkeypatch):
    import shutil
    from concurrent.futures import ThreadPoolExecutor

    source = tmp_path / "original"
    cache = tmp_path / "stage"
    cache.mkdir()
    inputs = trial.inputs

    def partial(source, dest):
        dest.write_bytes(b"partial")
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", partial)
        with pytest.raises(InterruptedError):
            prepare(inputs, source, cache)
    assert not (cache / inputs.digest()).exists()
    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(lambda _: prepare(inputs, source, cache), range(4)))
    assert sorted(outcomes) == ["prepared", "reused", "reused", "reused"]
    assert (cache / inputs.digest() / "input").read_bytes() == b"verified"


def test_projected_token_is_read_again_after_rotation(tmp_path, monkeypatch):
    from io import BytesIO

    class Opener:
        def open(self, request, *, timeout):
            values.append(request.headers["Authorization"])
            return BytesIO(b"{}")

    values = []
    token = tmp_path / "token"
    monkeypatch.setattr(session, "TOKEN", token)
    monkeypatch.setenv("CONTROL", "https://control.test")
    monkeypatch.setattr(session.ssl, "create_default_context", lambda **kwargs: None)
    monkeypatch.setattr(session.urllib.request, "build_opener", lambda *args: Opener())
    for value in ("initial", "replacement"):
        token.write_text(value)
        session.request("/boundary")
    token.unlink()
    with pytest.raises(FileNotFoundError):
        session.request("/boundary")
    assert values == ["Bearer initial", "Bearer replacement"]


def test_long_jobs_reset_the_deadline_only_at_committed_boundaries():
    clock = Startup(False, 90)
    assert not clock.stalled(1000, "pending")
    assert clock.observe(1001, True, True, True) == "running"
    assert not clock.stalled(1001, "episode-0")
    assert not clock.stalled(1511, "episode-1")
    assert not clock.stalled(2091, "episode-2")
    assert not clock.stalled(2691, "episode-2")
    assert clock.stalled(2692, "episode-2")
    assert clock.ready == 1001
    assert not clock.stalled(2692, None)
    assert clock.stalled(3293, None)
    cpu = Startup(True, 90)
    assert cpu.observe(500, True, False, True) == "running"
    assert cpu.stalled(1101, None)
