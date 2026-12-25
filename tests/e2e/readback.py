"""Recover the published result via version-bound reads, then verify offline in the readback image."""

import json
import os
import ssl
import sys
import urllib.request
from dataclasses import replace
from pathlib import Path

from contracts.api import Inventory, Manifest, Run
from contracts.trajectory import Sidecar


def restore(root, project, run_id):
    auth = Path("/auth")
    context = ssl.create_default_context(cafile=str(auth / "api.crt"))

    def fetch(path):
        url = os.environ["CONTROL"] + f"/v1/projects/{project}/" + path
        req = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + (auth / "user").read_text().strip()}
        )
        with urllib.request.urlopen(req, timeout=90, context=context) as response:
            return response.read()

    run = Run.model_validate_json(fetch("runs/" + run_id))
    assert run.state == "completed" and run.run_id == run_id
    for part in run.results:
        version = part.version
        path = "versions/" + version.version_id
        info = Inventory.model_validate_json(fetch(path))
        assert info.produced_by == run_id and info.version == version
        assert info.manifest == Manifest.from_batch(part.batch)
        assert info.manifest.version(version.version_id) == version
        assert part.sha256 == part.batch.digest()
        for i, member in enumerate(info.manifest.members):
            target = root / member.path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(fetch(f"{path}/members/{i}?sha256={version.sha256}"))
            member.verify(root)
        print(
            run_id, version, len(info.manifest.members), sum(m.size for m in info.manifest.members)
        )
    (root / "run.json").write_bytes(run.canonical_bytes())


def check(root, selected, original):
    import av
    import numpy as np
    from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
    from openpi.training import config, data_loader
    from PIL import Image

    from workers.data.trajectory import verify_snapshot

    run = Run.model_validate_json((root / "run.json").read_bytes())
    batches = tuple(part.batch for part in run.results)
    rows = [(part, row) for part in run.results for row in part.batch.results]
    assert len(rows) == 2 and run.next_work_id is None
    for i, batch in enumerate(batches):
        assert batch.batch_index == i and batch.binding.run_id == run.run_id
        assert batch.binding.config_sha256 == run.request.config.digest()
        assert batch.next_work_id == (
            batches[i + 1].results[0].work_id if i + 1 < len(batches) else None
        )
    resets = set()
    for i, (part, row) in enumerate(rows):
        assert row.work_id == run.request.config.work[i].work_id
        keep = i == 0 and selected
        assert bool(row.trajectory) == keep
        name = row.work_id
        assert row.source.version == part.version
        assert row.source.member.path == name + (".npz" if keep else ".json")
        native = json.loads((root / (name + ".json")).read_bytes())
        assert native["episode"] == i and native["steps"] == row.steps
        assert native["success"] == (row.native_result == "success")
        assert native["remaining_actions_discarded"] == (-row.steps) % 5
        assert native["reset_id"] not in resets
        resets.add(native["reset_id"])
        with av.open(str(root / (name + ".mp4"))) as movie:
            frames = list(movie.decode(video=0))
            assert len(frames) == row.steps and movie.streams.video[0].average_rate == 20
            assert all((f.width, f.height) == (256, 256) for f in frames)
            assert not np.array_equal(frames[0].to_ndarray(), frames[-1].to_ndarray())
        print(
            name,
            row.native_result,
            row.steps,
            "discarded",
            native["remaining_actions_discarded"],
            "retained",
            keep,
        )
    if not selected:
        assert {m.path for b in batches for m in Manifest.from_batch(b).members} == {
            r.work_id + ext for _, r in rows for ext in (".json", ".mp4")
        }
        return
    verify_snapshot(root, run.request.config, batches, {r.work_id: r.source for _, r in rows})
    row = rows[0][1]
    trace = row.trajectory
    sidecar = Sidecar.model_validate_json(trace.sidecar.verify(root).read_bytes())
    dataset = root / "lerobot"
    cfg = config.get_config("pi05_libero")
    loader = data_loader.create_torch_dataset(
        replace(cfg.data.base_config, repo_id=str(dataset)), 10, cfg.model
    )
    reader = LeRobotDataset(
        "workbench/libero",
        root=dataset,
        video_backend="pyav",
        delta_timestamps={"actions": [i / 20 for i in range(10)]},
    )
    assert len(reader) == len(loader) == row.steps
    with np.load(row.source.member.verify(root), allow_pickle=False) as source:
        commands = source["actions"].astype(np.float32)
        assert source["scaled_arm"].shape == (row.steps, 6)
        assert np.abs(source["gripper"]).max() <= 1
        np.testing.assert_array_equal(
            source["ns"], [f.raw_ns for f in sidecar.frames] + [sidecar.terminal.raw_ns]
        )
    for i in range(row.steps):
        expected = commands[np.minimum(np.arange(i, i + 10), row.steps - 1)]
        with np.load(original / f"frame-0-{i}.npz", allow_pickle=False) as raw:
            for stream in (reader, loader):
                item = stream[i]
                assert item["task"] == run.request.config.work[0].instruction
                if stream is loader:
                    assert item["prompt"] == item["task"]
                np.testing.assert_array_equal(item["actions"], expected)
                np.testing.assert_array_equal(
                    item["actions_is_pad"], np.arange(i, i + 10) >= row.steps
                )
                np.testing.assert_array_equal(item["state"], raw["state"].astype(np.float32))
                for key in ("image", "wrist_image"):
                    pixels = (item[key].numpy().transpose(1, 2, 0) * 255).round().astype(np.uint8)
                    np.testing.assert_array_equal(pixels, raw[key])
    with np.load(original / f"frame-0-{row.steps}.npz", allow_pickle=False) as raw:
        np.testing.assert_array_equal(sidecar.terminal.state, raw["state"])
        for key, image in zip(("image", "wrist_image"), sidecar.terminal.images, strict=True):
            with Image.open(image.verify(root)) as terminal:
                np.testing.assert_array_equal(terminal, raw[key])
    print(
        "verified LeRobot and OpenPI",
        row.steps,
        "rows, padding, both cameras, timestamps and terminal",
    )


if __name__ == "__main__":
    if sys.argv[1] == "restore":
        restore(Path("/snapshot"), sys.argv[2], sys.argv[3])
    else:
        check(Path("/snapshot"), sys.argv[1] == "selected", Path("/original"))
