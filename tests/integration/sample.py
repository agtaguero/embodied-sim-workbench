"""Small synthetic source. No site, model, simulator or business result."""

import json
import shutil
from pathlib import Path

import numpy as np
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from PIL import Image

from contracts import Version
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source, TrajectoryRef
from contracts.trajectory import CameraSource, Feedback, Frame, Observation, Sidecar
from workers.data.trajectory import META, features

FIXTURES = Path(__file__).parents[1] / "fixtures"
PERIOD = 50_000_000


def source_inventory():
    entry = json.loads((FIXTURES / "source.json").read_bytes())
    version = Version(**entry["version"])
    member = Member(**entry["member"])
    records = [json.loads(line) for line in member.verify(FIXTURES).read_text().splitlines()]
    assert version.sha256 == member.sha256
    return {
        r["work_id"]: Source(
            version=version, member=member, episode=r["episode"], first_step=0, stop_step=r["steps"]
        )
        for r in records
    }, records


def rgb(seed, step, camera):
    y, x, c = np.indices((32, 48, 3))
    return ((x * 17 + y * 31 + c * 79 + seed + 23 * step + 61 * camera) % 256).astype(np.uint8)


def state(seed, step):
    return np.array([seed / 100, step / 100, 0.2, 0, 0.1, -0.1, 0.01, -0.01], dtype=np.float32)


def executed(seed, step):
    command = np.array(
        [seed / 1e4, step / 1000, -0.01, 0.02, -0.03, 0.04, (-1) ** step * 0.7], dtype=np.float32
    )
    command[-1] = np.sign(command[-1])
    return command


def timing(origin, i):
    t = PERIOD * i
    return Frame(
        step=i,
        raw_ns=origin + t,
        captured_ns=t,
        available_ns=t,
        applied_ns=t,
        until_ns=t + PERIOD,
        feedback=tuple(
            Feedback(
                source="controller",
                channel="arm.finger.left",
                unit="m",
                raw_ns=origin + ns,
                relative_ns=ns,
                value=(ns / 1e11,),
            )
            for ns in range(t, t + PERIOD, 10_000_000)
        ),
        feedback_missing=None,
    )


def write_sidecar(directory, task, record):
    layout = task.config.layout
    i, steps, origin = record["episode"], record["steps"], record["origin_ns"]
    images = []
    for j, camera in enumerate(layout.cameras):
        path = f"sidecars/{i}-{camera.name}.png"
        Image.fromarray(rgb(record["seed"], steps, j)).save(directory / path, compress_level=6)
        images.append(Member.measure(directory, path))
    sidecar = Sidecar(
        schema_version="trajectory/1",
        trajectory_id=f"trace-{record['seed']}",
        episode_index=i,
        config_sha256=task.binding.config_sha256,
        parent_id=None,
        processing_version="fixture-v1",
        split="train",
        clock="synthetic-clock",
        origin_ns=origin,
        alignment="native-fixed-rate",
        cameras=tuple(
            CameraSource(
                name=c.name,
                calibration="synthetic uncalibrated",
                encoding="RGB8",
                prior_loss="none",
            )
            for c in layout.cameras
        ),
        frames=tuple(timing(origin, k) for k in range(steps)),
        terminal=Observation(
            raw_ns=origin + steps * PERIOD,
            relative_ns=steps * PERIOD,
            state=tuple(state(record["seed"], steps).tolist()),
            images=tuple(images),
        ),
        terminal_missing=None,
    )
    path = f"sidecars/{i}.json"
    (directory / path).write_bytes(sidecar.canonical_bytes())
    return sidecar.trajectory_id, Member.measure(directory, path), tuple(images)


def snapshots(parent, task):
    """The upstream writer modifies only its draft. Each submission gets a frozen copy."""
    layout = task.config.layout
    sources, records = source_inventory()
    draft = parent / "draft"
    writer = LeRobotDataset.create(
        repo_id="fixture/lerobot",
        root=draft / "lerobot",
        robot_type=layout.robot,
        fps=layout.fps,
        features=features(layout),
        use_videos=False,
        video_backend="pyav",
    )
    (draft / "sidecars").mkdir()
    for i, (item, record) in enumerate(zip(task.config.work, records, strict=True)):
        assert (i, item.seed) == (record["episode"], record["seed"])
        steps = record["steps"]
        for k in range(steps):
            writer.add_frame(
                {
                    "image": rgb(item.seed, k, 0),
                    "wrist_image": rgb(item.seed, k, 1),
                    "state": state(item.seed, k),
                    "actions": executed(item.seed, k),
                    "task": item.instruction,
                }
            )
        writer.save_episode()
        trace_id, sidecar, images = write_sidecar(draft, task, record)
        root = parent / f"prefix-{i}"
        shutil.copytree(draft, root)
        data = writer.meta.get_data_file_path(i)
        result = Result(
            work_id=item.work_id,
            steps=steps,
            termination=record["termination"],
            native_result=record["result"],
            source=sources[item.work_id],
            trajectory=TrajectoryRef(
                schema_version="trajectory/1",
                trajectory_id=trace_id,
                episode_index=i,
                data=Member.measure(root, f"lerobot/{data}"),
                sidecar=sidecar,
            ),
        )
        batch = Batch(
            schema_version="artifacts/1",
            binding=task.binding,
            batch_index=i,
            results=(result,),
            metadata=tuple(Member.measure(root, "lerobot/" + p) for p in META),
            attachments=images,
            checkpoints=tuple(
                Checkpoint(role=r, work_id=item.work_id, steps=steps)
                for r in ("benchmark", "policy")
            ),
            next_work_id=task.config.work[i + 1].work_id if i + 1 < len(records) else None,
        )
        path = root / "batch.json"
        path.write_bytes(batch.canonical_bytes())
        yield root, Batch.model_validate_json(path.read_bytes())
