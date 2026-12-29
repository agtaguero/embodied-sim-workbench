"""Offline readback of a retained, unmodified simulator output directory."""

from pathlib import Path

import av
import numpy as np
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from PIL import Image

from contracts.api import Manifest
from contracts.api.production import Recipe
from contracts.execution import Assignment
from contracts.trajectory import Sidecar
from workers.data.production import convert


def check(root, task, recipe):
    batch, _ = convert(root, task, recipe, (root / "sealed").read_text())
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
        with np.load(root / f"frame-0-{i}.npz", allow_pickle=False) as raw:
            np.testing.assert_array_equal(item["state"], raw["state"].astype(np.float32))
            for camera in task.config.layout.cameras:
                pixels = item[camera.name].permute(1, 2, 0).numpy()
                np.testing.assert_array_equal(
                    (pixels * 255).round().astype(np.uint8), raw[camera.name]
                )
    if side.terminal:
        with np.load(root / f"frame-0-{row.steps}.npz", allow_pickle=False) as raw:
            np.testing.assert_array_equal(side.terminal.state, raw["state"])
            for camera, member in zip(
                task.config.layout.cameras, side.terminal.images, strict=True
            ):
                with Image.open(member.verify(root)) as img:
                    np.testing.assert_array_equal(np.asarray(img), raw[camera.name])
    print(recipe.benchmark, row.native_result, row.steps, trace.trajectory_id, flush=True)
    return batch


if __name__ == "__main__":
    root = Path("/snapshot")
    check(
        root,
        Assignment.model_validate_json((root / "task.json").read_bytes()),
        Recipe.model_validate_json((root / "plan.json").read_bytes()),
    )
