"""Offline readback of a retained, unmodified simulator output directory."""

import argparse
import hashlib
import json
from pathlib import Path

import av
import numpy as np
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from PIL import Image

from contracts.api import Manifest, Run
from contracts.api.production import Recipe
from contracts.execution import Assignment
from contracts.trajectory import Sidecar
from workers.data.production import convert
from workers.data.trajectory import verify_snapshot


def check(root, task, recipe):
    batch, _ = convert(root, task, recipe, (root / "sealed").read_text())
    return compare(root, root, task, recipe, batch)


def compare(root, original, task, recipe, batch):
    for file in Manifest.from_batch(batch).members:
        file.verify(root)
    (row,) = batch.results
    name = row.work_id
    trace = row.trajectory
    side = Sidecar.model_validate_json(trace.sidecar.verify(root).read_bytes())
    assert side.parent_id == recipe.parent and side.split == recipe.split
    assert row.source.member.path == name + ".hdf5"
    with av.open(str(root / (name + ".mp4"))) as video:
        assert video.streams.video[0].average_rate == task.config.layout.fps
        assert sum(1 for _ in video.decode(video=0)) == row.steps
    reader = LeRobotDataset(
        "workbench/" + recipe.benchmark, root=root / "lerobot", video_backend="pyav"
    )
    assert len(reader) == row.steps
    with np.load(root / (name + ".npz"), allow_pickle=False) as data:
        actions = data["actions"].astype(np.float32)
        np.testing.assert_array_equal(data["ns"][:-1], [f.raw_ns for f in side.frames])
    for i in range(row.steps):
        item = reader[i]
        assert item["task"] == task.config.work[0].instruction
        np.testing.assert_array_equal(item["actions"], actions[i])
        with np.load(original / f"frame-0-{i}.npz", allow_pickle=False) as raw:
            np.testing.assert_array_equal(item["state"], raw["state"].astype(np.float32))
            for camera in task.config.layout.cameras:
                pixels = item[camera.name].permute(1, 2, 0).numpy()
                np.testing.assert_array_equal(
                    (pixels * 255).round().astype(np.uint8), raw[camera.name]
                )
    if side.terminal:
        with np.load(original / f"frame-0-{row.steps}.npz", allow_pickle=False) as raw:
            np.testing.assert_array_equal(side.terminal.state, raw["state"])
            for camera, member in zip(
                task.config.layout.cameras, side.terminal.images, strict=True
            ):
                with Image.open(member.verify(root)) as img:
                    np.testing.assert_array_equal(np.asarray(img), raw[camera.name])
    print(recipe.benchmark, row.native_result, row.steps, trace.trajectory_id, flush=True)
    return batch


def published(root, original, run_id, expected):
    """Compare the API version with simulator frames, without re-encoding the published files."""
    raw = (root / "run.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == expected
    run = Run.model_validate_json(raw)
    assert run.run_id == run_id and run.state == "completed" and run.next_work_id is None
    (part,) = run.results
    batch = part.batch
    assert batch.binding.run_id == run_id and part.sha256 == batch.digest()
    assert Manifest.from_batch(batch).version(part.version.version_id) == part.version
    assert batch.binding.config_sha256 == run.config_sha256
    task = Assignment(
        schema_version="execution/1", kind="task", config=run.request.config, binding=batch.binding
    )
    (work,) = task.config.work
    (row,) = batch.results
    assert work.work_id == row.work_id and row.source.version == part.version
    payload = (root / (work.work_id + ".json")).read_bytes()
    assert hashlib.sha256(payload).hexdigest() == (original / "sealed").read_text()
    record = json.loads(payload)
    recipe = Recipe.model_validate_json(json.dumps(record["recipe"]))
    assert recipe.digest() == task.config.protocol.sha256
    assert record["binding"] == batch.binding.model_dump(mode="json")
    assert record["steps"] == row.steps and record["reason"] == row.native_result
    assert record["success"] is (row.native_result == "success")
    assert record["episode"] == 0 and record["work_id"] == work.work_id
    row.source.member.verify(original)
    verify_snapshot(root, task.config, (batch,), {row.work_id: row.source})
    return compare(root, original, task, recipe, batch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--sha256")
    args = parser.parse_args()
    root = Path("/snapshot")
    if args.original and args.run_id and args.sha256:
        published(root, args.original, args.run_id, args.sha256)
    elif any(vars(args).values()):
        parser.error("published readback needs --original, --run-id and --sha256")
    else:
        check(
            root,
            Assignment.model_validate_json((root / "task.json").read_bytes()),
            Recipe.model_validate_json((root / "plan.json").read_bytes()),
        )
