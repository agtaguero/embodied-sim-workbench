"""Run both role loops against each other without simulator, driver, network or weights."""

import json
import shutil
import socket
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace
from zipfile import ZipFile

import av
import numpy as np
import pytest
from e2e import evaluation_readback as offline

from contracts import Version
from contracts.api import Manifest, Run, Submission
from contracts.api.evaluation import Choice
from contracts.api.trial import Inputs
from contracts.artifacts import Member
from contracts.artifacts.evaluation import check_record, check_results
from contracts.execution import Assignment
from contracts.trajectory import Sidecar
from workbench.benchmarks import evaluation
from workbench.execution.batches import check_batch
from workers.benchmarks import robodojo
from workers.benchmarks.evaluate import run
from workers.common.evaluation import decode, query, shape
from workers.common.session import canonical, send
from workers.data.libero import build
from workers.data.trajectory import verify_snapshot
from workers.policies import evaluate


def test_recorded_policy_limits_legacy_allocations_to_the_correct_benchmark():
    weights = Version(version_id="weights", sha256="a" * 64)
    stats = Version(version_id="stats", sha256="b" * 64)
    for key in ("robodojo", "robotwin"):
        current = evaluation.policy(key, weights, stats)
        assert offline.recorded_policy(key, current)
        for percent in (35, 36, 40):
            setting = current.model_copy(update={"memory": f"JAX 0.5.3 BFC {percent}%"})
            allowed = percent == 40 or (key == "robodojo" and percent == 36)
            assert offline.recorded_policy(key, setting) == allowed
            wrong = setting.model_copy(update={"precision": "float16"})
            assert not offline.recorded_policy(key, wrong)


def assignment(task, staged_evaluation, provider, seed, count, keep, group=None):
    install, _, _ = staged_evaluation
    inputs = Inputs(
        project="lab",
        node="node",
        namespace="current",
        account="worker",
        code="a" * 64,
        images={k: "test/" + k + "@sha256:" + "b" * 64 for k in ("benchmark", "policy", "data")},
        files=Manifest(members=(Member(path="test", size=4, sha256="f" * 64),)),
    )
    p = install(SimpleNamespace(inputs=inputs), provider, seed)
    s = next(s for s in p.program.scenarios if group is None or s.group == group)
    request = p.request(Choice(group=s.group, task=s.task, seed=s.seed, count=count, retain=keep))
    cfg = request.config
    return request, Assignment(
        schema_version="execution/1",
        kind="task",
        config=cfg,
        binding=task.binding.model_copy(update={"config_sha256": cfg.digest()}),
    )


def preview(path, layout, provider, count):
    camera = layout.cameras[0]
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libx264", rate=30 if provider == "libero" else layout.fps)
        stream.width, stream.height = camera.width, camera.height
        stream.thread_count = 1
        stream.pix_fmt = "yuv420p"
        for i in range(count):
            pixels = np.full((camera.height, camera.width, 3), i, dtype=np.uint8)
            container.mux(stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
        container.mux(stream.encode())


def snapshot(root, task, request, history):
    folder = root / "snapshot"
    folder.mkdir()
    parts = []
    for batch in history:
        manifest = Manifest.from_batch(batch)
        for member in manifest.members:
            target = folder / member.path
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(member.verify(root), target)
        parts.append(
            Submission(
                batch=batch,
                version=batch.results[0].source.version,
                sha256=batch.digest(),
                attachment_state="ready",
            )
        )
    completed = Run(
        run_id=task.binding.run_id,
        config_sha256=task.binding.config_sha256,
        request=request,
        state="completed",
        next_work_id=None,
        results=tuple(parts),
    )
    (folder / "run.json").write_bytes(completed.canonical_bytes())
    return folder


@pytest.mark.parametrize(
    ("provider", "seed", "count", "keep", "group"),
    [
        ("libero", 7, 2, 1, None),
        ("libero", 7, 20, 9, None),
        ("robotwin", 0, 2, 0, "demo_clean"),
        ("robotwin", 0, 2, None, "demo_randomized"),
        ("robocasa", 7, 1, 0, None),
        ("robocasa", 7, 1, None, None),
        ("robodojo", 1, 1, 0, "Open"),
        ("robodojo", 1, 1, None, "Open"),
    ],
)
def test_stream_seal_readback_and_resume(
    staged_evaluation, task, provider, seed, count, keep, group, tmp_path, monkeypatch
):
    request, task = assignment(task, staged_evaluation, provider, seed, count, keep, group)
    cfg = task.config
    wire = task.model_dump(mode="json")
    layout = cfg.layout
    retained = [] if keep is None else [cfg.work[keep].work_id]
    history = []
    simulator_events = []
    monkeypatch.setattr(
        "workers.benchmarks.evaluate.event",
        lambda name, **fields: simulator_events.append(name),
    )
    events = []
    clock = 1_000_000_000 // layout.fps

    def infer(obs, *, noise):
        assert simulator_events.count("ready") == 1
        expected = np.random.Generator(np.random.PCG64([seed, len(events), 0])).standard_normal(
            (cfg.policy.horizon, 32), dtype=np.float32
        )
        np.testing.assert_array_equal(expected, noise)
        events.append(obs["prompt"])
        return np.full((cfg.policy.horizon, len(layout.actions)), 0.25, dtype=np.float32)

    def episode(case, request, folder, *, retain):
        i = case["index"]
        name = case["work_id"]
        prompt = "native prompt " + str(i)
        if not i:
            assert not simulator_events
        obs = {
            name: np.ones(dims, dtype=np.float32 if len(dims) == 1 else np.uint8)
            for name, dims in shape(provider).items()
        }
        chunk = request(dict(obs, prompt=prompt))
        assert np.all(chunk == 0.25)
        frames = 2 if provider in ("libero", "robocasa") else 3
        preview(folder / (name + ".mp4"), layout, provider, frames)
        initial = np.array([0.0, i])
        if retain:
            raw = folder / (name + ".raw")
            raw.mkdir()
            state = np.zeros((3, len(layout.state)), np.float32)
            times = [0, 4_000_000, 20_000_000] if provider == "robotwin" else [0, clock, 2 * clock]
            if provider == "libero":
                times = [ns + 250_000_000 for ns in times]
            np.savez(raw / "arrays.npz", ns=times, state=state, actions=chunk[:2])
            for index in range(3):
                images = {
                    c.name: np.full((c.height, c.width, 3), index, dtype=np.uint8)
                    for c in layout.cameras
                }
                np.savez(raw / f"frame-{index}.npz", **images)
                if not index and provider == "libero":
                    np.savez(raw / "initial.npz", state=state[0], ns=0, sim_state=initial, **images)
        stride = 50 if provider in ("robotwin", "robodojo") else 5
        row = dict(
            steps=2,
            success=True,
            score=1,
            replan_steps=stride,
            remaining_actions_discarded=stride - 2,
            timing={"seconds": 0.75},
            instruction=prompt,
            observation_count=3,
            frame_count=frames,
        )
        if provider == "libero":
            row.update(
                native_seed=seed + i,
                initial_sha256=sha256(initial.tobytes()).hexdigest(),
                first_decision_ns=0,
                settled_ns=250_000_000,
                engine_done=False,
            )
        elif provider == "robodojo":
            layouts = staged_evaluation[2] / "candidate/robodojo" / robodojo.LAYOUT_ROOT
            path = layouts / str(seed) / f"{case['task']}_{i}.json"
            row.update(
                source=robodojo.SOURCE,
                assets=robodojo.ASSETS,
                layout_id=i,
                layout_sha256=sha256(path.read_bytes()).hexdigest(),
                physics_steps=20,
            )
        elif provider == "robocasa":
            row.update(
                layout_id=20,
                style_id=26,
                split="pretrain",
                initial_simulation_ns=0,
                initial_state_sha256="9" * 64,
            )
        elif provider == "robotwin":
            reasons = () if i else ("unstable", "expert_failed", "expert_error", "setup_error")
            start = case["start_seed"]
            assert start == (100005 if i else 100000)
            row.update(
                physics_steps=5,
                instruction_type="seen" if group == "demo_clean" else "unseen",
                native_seed=start + len(reasons),
                next_seed=start + len(reasons) + 1,
                skipped=[dict(seed=start + n, reason=r) for n, r in enumerate(reasons)],
            )
        return row

    def vector(cases, request, folder, *, retain):
        return [
            episode(
                c, lambda obs, case=c: request(case, obs), folder, retain=c["work_id"] in retain
            )
            for c in cases
        ]

    def publish(raw, start):
        assert raw == wire
        batch = build(
            tmp_path,
            task,
            retained,
            "batch-" + str(start),
            None if cfg.evaluation.vectorized else start,
        )
        assert check_batch(task, tuple(history), batch, cancelled=False)
        check_results(cfg, history, batch)
        for row in batch.results:
            data = (tmp_path / (row.work_id + ".json")).read_bytes()
            check_record(data, batch, row, cfg)
            # Matching shallow scores cannot mask a different raw physical clock,
            # initial state or command count.
            record = json.loads(data)
            if provider == "robotwin":
                missing = dict(record)
                del missing["instruction_type"]
                with pytest.raises(ValueError, match="instruction"):
                    check_record(canonical(missing), batch, row, cfg)
                if record["skipped"]:
                    first, *rest = record["skipped"]
                    for bad in (
                        {"seed": first["seed"]},
                        dict(first, reason="other"),
                        dict(first, seed=100005),
                    ):
                        changed = dict(record, skipped=[bad, *rest])
                        with pytest.raises(ValueError, match="screening"):
                            check_record(canonical(changed), batch, row, cfg)
            if provider == "robocasa":
                assert row.measurement.initial_state_sha256 == "9" * 64
                old = dict(record)
                del old["initial_state_sha256"]
                with pytest.raises(ValueError):
                    check_record(canonical(old), batch, row, cfg)
                previous = row.measurement.model_copy(update={"initial_state_sha256": None})
                legacy = row.model_copy(update={"measurement": previous})
                check_record(canonical(old), batch, legacy, cfg)
            changes = [
                {"steps": 4},
                {"episode": float(record["episode"])},
                {"case": dict(record["case"], index=float(record["episode"]))},
                {"replan_steps": 1},
                {"remaining_actions_discarded": 0},
            ]
            changes.extend(
                {
                    "libero": [
                        {"engine_done": True},
                        {"settled_ns": 250_000_001},
                        {"first_decision_ns": -1},
                        {"initial_sha256": "broken"},
                        {"initial_sha256": "e" * 64},
                    ],
                    "robotwin": [
                        {"physics_steps": 1},
                        {"instruction_type": "unseen" if group == "demo_clean" else "seen"},
                    ],
                    "robocasa": [
                        {"split": "test"},
                        {"style_id": True},
                        {"layout_id": -1},
                        {"style_id": 21},
                        {"layout_id": 26},
                        {"initial_state_sha256": None},
                        {"initial_state_sha256": "incomplete"},
                        {"initial_state_sha256": "b" * 64},
                    ],
                    "robodojo": [
                        {"layout_id": 1},
                        {"layout_id": False},
                        {"physics_steps": 19},
                        {"layout_sha256": "missing"},
                        {"layout_sha256": "e" * 64},
                    ],
                }[provider]
            )
            for patch in changes:
                with pytest.raises(ValueError):
                    check_record(canonical(dict(record, **patch)), batch, row, cfg)
        history.append(batch)

    monkeypatch.setattr(
        evaluate,
        "request",
        lambda _: dict(
            attempt=task.binding.attempt_id, next=cfg.work[len(history)].work_id, yielding=None
        ),
    )
    first = 100000 if provider == "robotwin" else None
    adapter = SimpleNamespace(run=episode, run_vector=vector)
    left, right = socket.socketpair()
    with ThreadPoolExecutor(1) as pool, left, right:
        left.settimeout(12)
        right.settimeout(12)
        thread = pool.submit(evaluate.serve, left, wire, tmp_path, infer, 0, first, publish)
        try:
            run(right, wire, retained, first, 0, tmp_path, adapter)
        finally:
            right.close()
            thread.result(timeout=20)
    results = [row for batch in history for row in batch.results]
    assert simulator_events == ["ready"] + ["episode"] * count
    assert len(results) == count and history[-1].next_work_id is None
    assert events == [r.measurement.instruction for r in results]
    assert len(history) == (1 if count == 20 else count)
    for i, result in enumerate(results):
        assert bool(result.trajectory) == (i == keep and provider != "robotwin")
    if provider == "robodojo" and keep is None:
        check_dojo_inventory(tmp_path, staged_evaluation[2] / "candidate/robodojo", task, request)
    check_download(tmp_path, task, request, history)
    if keep is None:
        return
    source = results[keep].source.member.verify(tmp_path)
    if provider == "robotwin":
        with ZipFile(source) as archive:
            assert set(archive.namelist()) == {"arrays.npz", *(f"frame-{i}.npz" for i in range(3))}
    else:
        with np.load(source, allow_pickle=False) as data:
            assert np.all(data["actions"] == 0.25)
            assert data["ns"][-1] - data["ns"][0] == 2 * clock


def check_download(tmp_path, task, request, history):
    cfg = request.config
    provider, keep = cfg.evaluation.benchmark, cfg.evaluation.retain
    root = snapshot(tmp_path, task, request, history)
    original = (
        tmp_path / f"episode-{keep}.raw" if keep is not None and provider != "robotwin" else None
    )
    report = offline.verify(root, original=original, run_id=task.binding.run_id)
    assert report["successes"] == len(cfg.work)
    assert report["frames"] == sum(r.measurement.frame_count for b in history for r in b.results)
    assert report["batches"] == len(history)
    with pytest.raises(ValueError, match="run receipt"):
        offline.verify(root, expected="1" * 64)
    with pytest.raises(ValueError, match="decoded frame count"):
        offline.movie(root / "episode-0.mp4", cfg, 99)
    if keep is None:
        assert report["trace"] is None
        (root / "episode-0.mp4").write_bytes(b"changed")
        with pytest.raises(ValueError, match="content mismatch"):
            offline.verify(root)
        return
    trace = report["trace"]
    assert trace["episode"] == keep and trace["observations"] == 3
    record = json.loads((root / f"episode-{keep}.json").read_bytes())
    if provider == "robotwin":
        assert (trace["shortest_ns"], trace["longest_ns"]) == (4_000_000, 16_000_000)
        saved = root / f"episode-{keep}.zip"
        with pytest.raises(ValueError, match="physics ticks"):
            offline.twin(saved, cfg, dict(record, physics_steps=4))
        with ZipFile(saved, "a") as archive:
            archive.writestr("unexpected", b"")
        with pytest.raises(ValueError, match="archive members"):
            offline.twin(saved, cfg, record)
    else:
        assert trace["readers"] == ["LeRobot", "OpenPI"] and trace["original_frames"]
        assert trace["horizon"] == cfg.policy.horizon
        check_evaluation_split(tmp_path, cfg, history)
        if provider == "libero":
            with pytest.raises(ValueError, match="decision"):
                offline.initial(
                    original / "initial.npz", cfg, dict(record, initial_sha256="0" * 64)
                )
        if provider == "robocasa":
            assert not offline.verify(root)["trace"]["original_frames"]
            shutil.copyfile(original / "frame-2.npz", original / "frame-0.npz")
            with pytest.raises(ValueError, match="original camera pixels"):
                offline.verify(root, original=original)


def test_dojo_gripper_count_excludes_roundoff_and_preserves_raw_actions(tmp_path):
    # The controller clips at [0, 1]. The native diagnostic allows 1e-5 beyond
    # either endpoint. An arm joint outside that range is not a gripper.
    cfg = SimpleNamespace(
        evaluation=SimpleNamespace(benchmark="robodojo"),
        layout=SimpleNamespace(state=range(14), actions=range(14)),
    )
    actions = np.full((3, 14), 2.0)
    actions[:, 6] = [-1e-5, np.nextafter(-1e-5, -np.inf), 0.0]
    actions[:, 13] = [1.00001, 1.0000090979998113, np.nextafter(1.00001, np.inf)]
    path = tmp_path / "episode-0.npz"
    np.savez(
        path, ns=np.arange(4, dtype=np.int64) * 40_000_000, state=np.zeros((4, 14)), actions=actions
    )
    record = dict(steps=3, physics_steps=30, gripper_outside=2)
    _, _, retained = offline.arrays(path, cfg, record)
    np.testing.assert_array_equal(retained, actions)
    with pytest.raises(ValueError, match="gripper command count"):
        offline.arrays(path, cfg, dict(record, gripper_outside=5))


def check_dojo_inventory(tmp_path, provider, job, request):
    index = provider / "wb-inventory.json"
    record = json.loads((tmp_path / "episode-0.json").read_bytes())

    def read(label, **changes):
        # Reseal the modified result so its batch and attachment hashes all agree.
        root = tmp_path / label
        root.mkdir()
        (root / "episode-0.json").write_bytes(canonical(dict(record, **changes)))
        shutil.copyfile(tmp_path / "episode-0.mp4", root / "episode-0.mp4")
        batch = build(root, job, [], label, 0)
        return offline.verify(snapshot(root, job, request, [batch]), inventory=index)

    assert read("valid")["successes"] == 1
    report = read("failure", success=False, score=0.0)
    assert report["inventory_sha256"] == job.config.environment.sha256
    assert report["episodes"][0]["success"] is False and report["successes"] == 0
    with pytest.raises(ValueError, match="unexpected garment"):
        read("extra", garment={})
    for field in ("source", "assets"):
        with pytest.raises(ValueError, match="RoboDojo revision"):
            read(field, **{field: "f" * 40})
    for label, wrong in (
        ("seed", "2/align_blocks_0.json"),
        ("task", "1/stack_blocks_0.json"),
        ("index", "1/align_blocks_1.json"),
    ):
        with pytest.raises(ValueError, match="RoboDojo layout"):
            path = provider / robodojo.LAYOUT_ROOT / wrong
            read(label, layout_sha256=sha256(path.read_bytes()).hexdigest())
    index.write_bytes(index.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="environment inventory"):
        read("changed")


@pytest.mark.parametrize("variant,split", [("", "train"), ("_random", "test")])
def test_garment_readback_checks_both_textures_in_the_selected_split(variant, split):
    scenario = SimpleNamespace(seed=2, task="fold_clothes" + variant)
    name = "Fabric017_1K_JPG.usd"
    base = "Assets/Material/Garment/" + split + "/"
    folder = base + "Fabric017_1K-JPG/"
    textures = {"BaseColor.jpg": "a" * 64, "Roughness.jpg": "b" * 64}
    files = {
        f"{robodojo.LAYOUT_ROOT}/2/{scenario.task}_1.json": "c" * 64,
        base + name: "d" * 64,
        **{folder + key: value for key, value in textures.items()},
    }
    garment = dict(material=name, textures=textures, subsets=2)
    record = dict(layout_sha256="c" * 64, garment=garment)
    offline.check_dojo_scene(files, scenario, 1, record)
    for change in (
        dict(material="Forge_1K_JPG.usd"),
        dict(textures={**textures, "BaseColor.jpg": "0" * 64}),
        dict(textures={"BaseColor.jpg": "a" * 64}),
        dict(subsets=False),
    ):
        with pytest.raises(ValueError, match="garment"):
            offline.check_dojo_scene(
                files, scenario, 1, dict(record, garment={**garment, **change})
            )
    wrong = "train" if split == "test" else "test"
    swapped = {k.replace(split + "/", wrong + "/"): v for k, v in files.items()}
    with pytest.raises(ValueError, match="garment material"):
        offline.check_dojo_scene(swapped, scenario, 1, record)


def check_evaluation_split(root, cfg, history):
    (part,) = [b for b in history if b.metadata]
    (row,) = [r for r in part.results if r.trajectory]
    ref = row.trajectory
    path = ref.sidecar.verify(root)
    side = Sidecar.model_validate_json(path.read_bytes())
    key = cfg.evaluation.benchmark
    assert side.split == side.evaluation_index(key) == "eval"
    with pytest.raises(ValueError, match="lineage"):
        side.model_copy(update={"split": "train"}).evaluation_index(key)
    with pytest.raises(ValueError, match="conversion"):
        side.evaluation_index("different")
    info = root / "lerobot/meta/info.json"
    data = json.loads(info.read_bytes())
    assert data["splits"] == {"eval": "0:1"}
    data["splits"] = {"train": "0:1"}
    info.write_text(json.dumps(data))
    metadata = tuple(Member.measure(root, m.path) for m in part.metadata)
    sources = {r.work_id: r.source for r in part.results}
    changed = part.model_copy(update={"metadata": metadata})
    with pytest.raises(ValueError, match="inconsistent dataset metadata"):
        verify_snapshot(root, cfg, (changed,), sources)
    # The original converter used the writer's default index, but its sidecar
    # was always evaluation-only. Keep that exact historical combination readable.
    legacy = side.model_copy(update={"processing_version": key + "-eval-v1"})
    assert legacy.split == "eval" and legacy.evaluation_index(key) == "train"
    path.write_bytes(legacy.canonical_bytes())
    trace = ref.model_copy(update={"sidecar": Member.measure(root, ref.sidecar.path)})
    old = row.model_copy(update={"trajectory": trace})
    rows = tuple(old if r == row else r for r in part.results)
    verify_snapshot(root, cfg, (changed.model_copy(update={"results": rows}),), sources)


def test_wire_rejects_wrong_cameras_bad_bytes_and_bad_action(task, staged_evaluation):
    _, task = assignment(task, staged_evaluation, "libero", 7, 1, None)
    task = task.model_dump(mode="json")
    a, b = socket.socketpair()
    with a, b:
        a.settimeout(1)
        b.settimeout(1)
        with pytest.raises(ValueError, match="incomplete"):
            query(a, task, 0, 0, {"prompt": "go"}, on_ready=pytest.fail)
        send(a, b"changed")
        with pytest.raises(ValueError, match="changed"):
            decode(b, "libero", {"prompt": "go", "frames": [sha256(b"x").hexdigest()] * 3})
        send(b, canonical(dict(observation="other", actions=[[0.0] * 7] * 10)))
        obs = {
            name: np.zeros(dims, np.uint8 if len(dims) == 3 else np.float64)
            for name, dims in shape("libero").items()
        }
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1048576)

        def peer():
            from workers.common.session import receive

            header = json.loads(receive(b))
            decode(b, "libero", header)

        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(peer)
            with pytest.raises(ValueError, match="wrong policy"):
                query(a, task, 0, 0, dict(obs, prompt="go"))
            result.result()
