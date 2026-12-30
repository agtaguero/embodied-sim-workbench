"""Read a completed evaluation from a read-only /snapshot, without the source service.

Run in the offline readback image after tests/e2e/readback.py restore. Optionally
mount the retained episode's unconverted .raw directory at /original and pass
--original /original. A separately recorded --sha256 pins the run.json receipt.
For RoboDojo, pass --inventory /path/to/wb-inventory.json to verify the
selected layouts against the original environment without mounting its assets.
"""

import argparse
import json
import re
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import av
import numpy as np

from contracts.api import Manifest, Run
from contracts.api.evaluation import DEFAULT_MEMORY
from contracts.artifacts import Member
from contracts.artifacts.evaluation import check_record, check_results
from contracts.execution import Assignment
from contracts.trajectory import Sidecar
from workbench.benchmarks import evaluation
from workbench.execution.batches import check_batch
from workers.benchmarks import garment_check, robodojo
from workers.common.session import canonical


def movie(path, cfg, count):
    # LIBERO's native 30 Hz preview is independent of the control clock.
    fps = 30 if cfg.evaluation.benchmark == "libero" else cfg.layout.fps
    camera = cfg.layout.cameras[0]
    with av.open(str(path), format="mp4") as video:
        (stream,) = video.streams.video
        stream.thread_count = 1
        if stream.average_rate != fps:
            raise ValueError("unexpected video rate")
        decoded = 0
        for frame in video.decode(stream):
            if (frame.height, frame.width) != (camera.height, camera.width) or frame.is_corrupt:
                raise ValueError("invalid video frame")
            decoded += 1
        if decoded != count:
            raise ValueError("decoded frame count differs from native evidence")


def arrays(path, cfg, record):
    layout, steps = cfg.layout, record["steps"]
    with np.load(path, allow_pickle=False) as data:
        if sorted(data.files) != ["actions", "ns", "state"]:
            raise ValueError("unexpected trace fields")
        ns, states, actions = data["ns"], data["state"], data["actions"]
    if (
        ns.dtype != np.int64
        or ns.shape != (steps + 1,)
        or (ns < 0).any()
        or (np.diff(ns) <= 0).any()
        or states.shape != (steps + 1, len(layout.state))
        or actions.shape != (steps, len(layout.actions))
        or not np.isfinite(states).all()
        or not np.isfinite(actions).all()
    ):
        raise ValueError("invalid retained commands, observations or times")
    key = cfg.evaluation.benchmark
    if ns[0] != (record["settled_ns"] if key == "libero" else 0):
        raise ValueError("incorrect first control timestamp")
    if key in ("robotwin", "robodojo") and (
        ns[-1] != record["physics_steps"] * 4_000_000 or (np.diff(ns) % 4_000_000).any()
    ):
        raise ValueError("unmatched physics ticks")
    if "gripper_outside" in record:
        if key == "libero":
            outside = np.count_nonzero(np.abs(actions[:, 6]) > 1.00001)
        else:
            commands = actions[:, [6, 13]]
            outside = np.count_nonzero((commands < -1e-5) | (commands > 1.00001))
        if outside != record["gripper_outside"]:
            raise ValueError("different gripper command count")
    return ns, states, actions


def images(data, layout):
    pixels = []
    for camera in layout.cameras:
        array = data[camera.name]
        if array.dtype != np.uint8 or array.shape != (camera.height, camera.width, 3):
            raise ValueError("invalid native RGB observation")
        pixels.append(array.tobytes())
    return pixels


def twin(path, cfg, record):
    # The variable-rate zip has one more observation than command, even
    # when the native failure video ends before the terminal observation.
    names = [f"frame-{i}.npz" for i in range(record["steps"] + 1)]
    with ZipFile(path) as archive:
        if sorted(archive.namelist()) != sorted(["arrays.npz", *names]):
            raise ValueError("unexpected native archive members")
        with archive.open("arrays.npz") as stream:
            ns, _, _ = arrays(stream, cfg, record)
        for name in names:
            with archive.open(name) as stream, np.load(stream, allow_pickle=False) as data:
                if sorted(data.files) != sorted(c.name for c in cfg.layout.cameras):
                    raise ValueError("unexpected native cameras")
                images(data, cfg.layout)
    return dict(
        format="native-zip",
        observations=len(ns),
        physics_steps=record["physics_steps"],
        end_ns=int(ns[-1]),
        shortest_ns=int(np.diff(ns).min()),
        longest_ns=int(np.diff(ns).max()),
    )


def initial(path, cfg, record):
    with np.load(path, allow_pickle=False) as data:
        sim, state, ns = data["sim_state"], data["state"], data["ns"]
        if (
            sim.ndim != 1
            or sim.size < 2
            or not np.isfinite(sim).all()
            or sha256(sim.tobytes()).hexdigest() != record["initial_sha256"]
            or state.shape != (len(cfg.layout.state),)
            or not np.isfinite(state).all()
            or ns.shape != ()
            or ns.dtype != np.int64
            or ns.item() != record["first_decision_ns"]
            or round(sim[0] * 10**9) != ns.item()
        ):
            raise ValueError("invalid first LIBERO decision state or clock")
        images(data, cfg.layout)


def fixed(root, cfg, batches, sources, row, record, original):
    from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
    from openpi.models.pi0_config import Pi0Config
    from openpi.training import config, data_loader
    from PIL import Image

    from workers.data.trajectory import check_rows, verify_snapshot

    key = cfg.evaluation.benchmark
    verify_snapshot(root, cfg, batches, sources)
    trace = row.trajectory
    side = Sidecar.model_validate_json((root / trace.sidecar.path).read_bytes())
    terminal = side.terminal
    ns, states, actions = arrays(root / row.source.member.path, cfg, record)
    if (
        side.split != "eval"
        or not terminal
        or side.origin_ns != ns[0]
        or [f.raw_ns for f in side.frames] + [terminal.raw_ns] != ns.tolist()
        or any(f.captured_ns != f.applied_ns for f in side.frames)
        or terminal.relative_ns != side.frames[-1].until_ns
        or not np.array_equal(terminal.state, states[-1])
        or not set(terminal.images) <= {m for b in batches for m in b.attachments}
    ):
        raise ValueError("trajectory and native observations disagree")
    if key == "libero":
        initial(root / (row.work_id + "-initial.npz"), cfg, record)

    def compare_raw(step, pixels):
        if original is not None:
            path = original / f"frame-{step}.npz"
            if path.resolve() != path:
                raise ValueError("indirect frame source")
            with np.load(path, allow_pickle=False) as data:
                if images(data, cfg.layout) != pixels:
                    raise ValueError("original camera pixels changed")

    if original is not None:
        if Member.measure(original, "arrays.npz").sha256 != row.source.member.sha256:
            raise ValueError("original numeric trace changed")
        if key == "libero":
            expected = Member.measure(root, row.work_id + "-initial.npz")
            if Member.measure(original, "initial.npz").sha256 != expected.sha256:
                raise ValueError("original first decision changed")
        terminal_pixels = []
        for image in terminal.images:
            with Image.open(root / image.path) as frame:
                terminal_pixels.append(frame.tobytes())
        compare_raw(row.steps, terminal_pixels)

    # Stock dataset APIs, using this run's horizon. No checkpoint loading,
    # normalization, tokenizer or model execution is needed for readback.
    dataset = root / "lerobot"
    layout, horizon = cfg.layout, cfg.policy.horizon
    reader = LeRobotDataset(
        "workbench/" + key,
        root=dataset,
        video_backend="pyav",
        delta_timestamps={"actions": [i / layout.fps for i in range(horizon)]},
    )
    loader = data_loader.create_torch_dataset(
        config.DataConfig(repo_id=str(dataset), prompt_from_task=True),
        horizon,
        Pi0Config(pi05=True, action_horizon=horizon),
    )
    if len(reader) != row.steps or len(loader) != row.steps:
        raise ValueError("reader length differs from retained episode")
    commands = actions.astype(np.float32)

    def compare(item, pixels):
        i = item["frame_index"]
        compare_raw(i, pixels)
        window = np.arange(i, i + horizon)
        expected = commands[np.minimum(window, row.steps - 1)]
        for stream in (reader, loader):
            sample = stream[i]
            if (
                sample["task"] != record["instruction"]
                or stream is loader
                and sample["prompt"] != sample["task"]
                or sample["timestamp"].item() != item["timestamp"]
                or not np.array_equal(sample["state"], states[i].astype(np.float32))
                or not np.array_equal(sample["actions"], expected)
                or not np.array_equal(sample["actions_is_pad"], window >= row.steps)
            ):
                raise ValueError("reader task, clock, state or action window mismatch")
            for camera, expected_pixels in zip(layout.cameras, pixels, strict=True):
                values = sample[camera.name].permute(1, 2, 0).numpy()
                if (values * 255).round().astype(np.uint8).tobytes() != expected_pixels:
                    raise ValueError("reader pixels differ from stored PNG")

    check_rows(root / trace.data.path, layout, 0, 0, row.steps, 0, observe=compare)
    return dict(
        format="LeRobot v2.1",
        readers=["LeRobot", "OpenPI"],
        horizon=horizon,
        observations=len(ns),
        start_ns=int(ns[0]),
        end_ns=int(ns[-1]),
        original_frames=original is not None,
    )


def dojo_inventory(path, cfg, program):
    if program.benchmark != "robodojo" or path.resolve() != path.absolute():
        raise ValueError("expected a direct RoboDojo inventory")
    content = path.read_bytes()
    if sha256(content).hexdigest() != cfg.environment.sha256:
        raise ValueError("different RoboDojo environment inventory")
    manifest = Manifest.model_validate_json(content)
    if manifest.canonical_bytes() != content:
        raise ValueError("noncanonical RoboDojo inventory")
    evaluation.validate_scenes(program, manifest)
    return {m.path: m.sha256 for m in manifest.members}


def check_dojo_scene(files, scenario, index, record):
    name = f"{robodojo.LAYOUT_ROOT}/{scenario.seed}/{scenario.task}_{index}.json"
    if files.get(name) != record["layout_sha256"]:
        raise ValueError("different RoboDojo layout")
    split = garment_check.FOLD.get(scenario.task)
    if split is None:
        if "garment" in record:
            raise ValueError("unexpected garment evidence")
        return
    # With just the inventory we can check membership in the correct split.
    # The actual layout-to-material selection is checked in the live stage.
    evidence = record.get("garment")
    if not isinstance(evidence, dict) or not isinstance(evidence.get("material"), str):
        raise ValueError("missing garment evidence")
    match = re.fullmatch(r"([A-Za-z0-9]+)_1K_JPG\.usd", evidence["material"])
    folder = f"Assets/Material/Garment/{split}/"
    if not match or folder + evidence["material"] not in files:
        raise ValueError("different garment material")
    folder += match[1] + "_1K-JPG/"
    textures = {k: files.get(folder + k) for k in ("BaseColor.jpg", "Roughness.jpg")}
    if (
        None in textures.values()
        or evidence.get("textures") != textures
        or type(evidence.get("subsets")) is not int
        or evidence["subsets"] not in (0, 2)
    ):
        raise ValueError("invalid garment textures or face subsets")


def recorded_policy(key, actual):
    expected = evaluation.policy(key, actual.weights, actual.normalization)
    # Recover completed 40% runs with their original binding. New profiles
    # still go through evaluation.validate, including the allocation check.
    if key == "robodojo" and actual.memory == DEFAULT_MEMORY:
        expected = expected.model_copy(update={"memory": DEFAULT_MEMORY})
    return actual == expected


def verify(root, *, original=None, run_id=None, expected=None, inventory=None):
    if (
        root.resolve() != root
        or not (root / "run.json").is_file()
        or any(p.is_symlink() for p in root.rglob("*"))
    ):
        raise ValueError("expected a direct snapshot directory")
    payload = (root / "run.json").read_bytes()
    digest = sha256(payload).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError("different run receipt")
    run = Run.model_validate_json(payload)
    cfg = run.request.config
    plan = cfg.evaluation
    if (
        not plan
        or run.request.sources
        or run.state != "completed"
        or run.next_work_id is not None
        or not run.results
        or len({part.version.version_id for part in run.results}) != len(run.results)
        or run.config_sha256 != cfg.digest()
        or run_id is not None
        and run.run_id != run_id
    ):
        raise ValueError("expected a completed evaluation with matching identity")
    key = plan.benchmark
    program = next((p for p in evaluation.programs(key) if p.digest() == cfg.protocol.sha256), None)
    if (
        not program
        or plan.scenario not in program.scenarios
        or cfg.task != cfg.protocol
        or any(w.initial_condition != cfg.environment for w in cfg.work)
        or cfg.layout != evaluation.layout(key)
        or not recorded_policy(key, cfg.policy)
        or {p.role for p in cfg.participants} != {"benchmark", "policy"}
    ):
        raise ValueError("different evaluation protocol or layout")
    scene_files = dojo_inventory(inventory, cfg, program) if inventory else None
    history = ()
    sources = {}
    receipts = []
    files = {"run.json"}
    selected = None
    for part in run.results:
        batch = part.batch
        task = Assignment(
            schema_version="execution/1", kind="task", binding=batch.binding, config=cfg
        )
        manifest = Manifest.from_batch(batch)
        if (
            part.attachment_state not in ("ready", "hidden")
            or batch.binding.run_id != run.run_id
            or part.sha256 != batch.digest()
            or manifest.version(part.version.version_id) != part.version
            or not check_batch(task, history, batch, cancelled=False)
        ):
            raise ValueError("inconsistent batch, version or binding")
        check_results(cfg, history, batch)
        for member in manifest.members:
            if member.path in files:
                raise ValueError("overlapping evaluation members")
            member.verify(root)
            files.add(member.path)
        for row in batch.results:
            source = row.source
            if source.version != part.version or (source.first_step, source.stop_step) != (
                0,
                row.steps,
            ):
                raise ValueError("inconsistent source version or interval")
            sources[row.work_id] = source
            content = (root / (row.work_id + ".json")).read_bytes()
            check_record(content, batch, row, cfg)
            record = json.loads(content)
            if canonical(record) != content:
                raise ValueError("noncanonical native evidence")
            if key == "robodojo":
                if not (
                    record.get("source") == program.revision == robodojo.SOURCE
                    and record.get("assets") == robodojo.ASSETS
                ):
                    raise ValueError("different RoboDojo revision")
                if scene_files is not None:
                    check_dojo_scene(scene_files, plan.scenario, source.episode, record)
            m = row.measurement
            movie(root / (row.work_id + ".mp4"), cfg, m.frame_count)
            if source.episode == plan.retain:
                selected = row, record
            receipts.append(
                dict(
                    episode=source.episode,
                    steps=row.steps,
                    frames=m.frame_count,
                    requests=m.requests,
                    success=m.success,
                    score=m.score,
                    native_seed=m.native_seed,
                )
            )
        history += (batch,)
    if len(receipts) != len(cfg.work) or files != {
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
    }:
        raise ValueError("missing results or unexpected snapshot files")
    trace = None
    if original and (not selected or key == "robotwin" or original.resolve() != original):
        raise ValueError("expected an original fixed-rate episode directory")
    if selected:
        row, record = selected
        if key == "robotwin":
            trace = twin(root / row.source.member.path, cfg, record)
        else:
            trace = fixed(root, cfg, history, sources, row, record, original)
        trace.update(episode=plan.retain, cameras=len(cfg.layout.cameras))
        if key == "libero":
            trace.update(
                first_decision_ns=record["first_decision_ns"],
                initial_sha256=record["initial_sha256"],
            )
        if key == "robocasa":
            trace.update(initial_simulation_ns=record["initial_simulation_ns"])
    return dict(
        run_id=run.run_id,
        sha256=digest,
        config=run.config_sha256,
        benchmark=key,
        task=plan.scenario.task,
        group=plan.scenario.group,
        seed=plan.scenario.seed,
        protocol=cfg.protocol.sha256,
        weights=cfg.policy.weights.sha256,
        reference=program.reference_weights == cfg.policy.weights.sha256,
        vectorized=plan.vectorized,
        batches=len(history),
        episodes=receipts,
        successes=sum(r["success"] for r in receipts),
        frames=sum(r["frames"] for r in receipts),
        steps=sum(r["steps"] for r in receipts),
        trace=trace,
        **({"inventory_sha256": cfg.environment.sha256} if inventory else {}),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--sha256")
    args = parser.parse_args()
    output = verify(
        Path("/snapshot"),
        original=args.original,
        run_id=args.run_id,
        expected=args.sha256,
        inventory=args.inventory,
    )
    print(json.dumps(output, sort_keys=True))
