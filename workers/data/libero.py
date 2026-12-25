"""Convert a sealed episode, validate the complete prefix and publish with the Pod's identity."""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from PIL import Image

from contracts.api import Manifest
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source, TrajectoryRef
from contracts.execution import Assignment
from contracts.trajectory import CameraSource, Frame, Observation, Sidecar
from workers.common.session import assignment, event, request
from workers.data.trajectory import META, features, verify_snapshot


def convert(root, task, episode, record, writer, dataset_idx):
    layout = task.config.layout
    item = task.config.work[episode]
    name = item.work_id
    count = record["steps"]
    with np.load(root / (name + ".npz"), allow_pickle=False) as trace:
        ns = trace["ns"].tolist()
        commands = trace["actions"]
    if len(ns) != count + 1 or commands.shape != (count, 7):
        raise ValueError("incomplete native trace")
    origin = ns[0]
    frames = []
    for i in range(count):
        with np.load(root / f"frame-{episode}-{i}.npz", allow_pickle=False) as f:
            writer.add_frame(
                {
                    "image": f["image"],
                    "wrist_image": f["wrist_image"],
                    "state": f["state"].astype(np.float32),
                    "actions": commands[i].astype(np.float32),
                    "task": item.instruction,
                }
            )
        t = ns[i] - origin
        frames.append(
            Frame(
                step=i,
                raw_ns=ns[i],
                captured_ns=t,
                available_ns=t,
                applied_ns=t,
                until_ns=ns[i + 1] - origin,
                feedback=(),
                feedback_missing="No substep observations from this environment",
            )
        )
    writer.save_episode()
    images = []
    (root / "sidecars").mkdir(exist_ok=True)
    with np.load(root / f"frame-{episode}-{count}.npz", allow_pickle=False) as f:
        for camera in layout.cameras:
            path = f"sidecars/{name}-{camera.name}.png"
            Image.fromarray(f[camera.name]).save(root / path, compress_level=6)
            images.append(Member.measure(root, path))
        terminal = Observation(
            raw_ns=ns[-1],
            relative_ns=ns[-1] - origin,
            state=tuple(f["state"].tolist()),
            images=tuple(images),
        )
    tid = f"trace-{task.binding.run_id}-{episode}"
    sidecar = Sidecar(
        schema_version="trajectory/1",
        trajectory_id=tid,
        episode_index=dataset_idx,
        config_sha256=task.binding.config_sha256,
        parent_id=None,
        processing_version="libero-v1",
        split="eval",
        cameras=tuple(
            CameraSource(
                name=c.name, calibration="LIBERO native camera", encoding="RGB8", prior_loss="none"
            )
            for c in layout.cameras
        ),
        clock="MuJoCo simulation time in ns",
        origin_ns=origin,
        alignment="native-fixed-rate",
        frames=tuple(frames),
        terminal=terminal,
        terminal_missing=None,
    )
    path = f"sidecars/{name}.json"
    (root / path).write_bytes(sidecar.canonical_bytes())
    return TrajectoryRef(
        schema_version="trajectory/1",
        trajectory_id=tid,
        episode_index=dataset_idx,
        data=Member.measure(root, f"lerobot/{writer.meta.get_data_file_path(dataset_idx)}"),
        sidecar=Member.measure(root, path),
    ), images


def build(root, task, retain, upload):
    layout = task.config.layout
    writer = None
    if retain:
        writer = LeRobotDataset.create(
            repo_id="workbench/libero",
            root=root / "lerobot",
            robot_type=layout.robot,
            fps=layout.fps,
            features=features(layout),
            use_videos=False,
            video_backend="pyav",
        )
    files = []
    rows = []
    traces = 0
    for i, item in enumerate(task.config.work):
        name = item.work_id
        record = json.loads((root / f"{name}.json").read_bytes())
        if (record["episode"], record["work_id"]) != (i, name):
            raise ValueError("wrong native episode")
        files.extend(Member.measure(root, f"{name}.{ext}") for ext in ("json", "mp4"))
        source = files[-2]
        ref = None
        if name in retain:
            source = Member.measure(root, f"{name}.npz")
            files.append(source)
            ref, images = convert(root, task, i, record, writer, traces)
            files.extend(images)
            traces += 1
        rows.append((record, source, ref))
    metadata = tuple(Member.measure(root, f"lerobot/{path}") for path in META) if writer else ()
    members = [*files, *metadata]
    for _, _, ref in rows:
        if ref:
            members.extend((ref.data, ref.sidecar))
    version = Manifest(members=tuple(sorted(members, key=lambda m: m.path))).version(upload)
    results = tuple(
        Result(
            work_id=row["work_id"],
            steps=row["steps"],
            termination="terminated" if row["success"] else "truncated",
            native_result="success"
            if row["success"]
            else ("engine_limit" if row["engine_done"] else "step_limit"),
            source=Source(
                version=version, member=source, episode=i, first_step=0, stop_step=row["steps"]
            ),
            trajectory=ref,
        )
        for i, (row, source, ref) in enumerate(rows)
    )
    batch = Batch(
        schema_version="artifacts/1",
        binding=task.binding,
        batch_index=0,
        results=results,
        metadata=metadata,
        attachments=tuple(files),
        next_work_id=None,
        checkpoints=tuple(
            Checkpoint(role=r.role, work_id=results[-1].work_id, steps=results[-1].steps)
            for r in task.config.participants
        ),
    )
    if writer:
        verify_snapshot(root, task.config, (batch,), {r.work_id: r.source for r in results})
    return batch


def publish(root, batch, upload):
    api = f"/v1/projects/{batch.binding.project_id}"
    manifest = Manifest.from_batch(batch)
    version = manifest.version(upload).model_dump()
    if request(f"{api}/batches/{upload}", "PUT", batch.canonical_bytes()) != version:
        raise ValueError("reservation mismatch")
    for index, member in enumerate(manifest.members):
        grant = request(f"{api}/uploads/{upload}/members/{index}", "POST")
        with member.verify(root).open("rb") as body:
            req = urllib.request.Request(
                grant["url"], data=body, method="PUT", headers={"Content-Length": str(member.size)}
            )
            with urllib.request.urlopen(req, timeout=60) as response:
                if response.status != 200:
                    raise RuntimeError("staging failed")
    for attempt in range(3):
        try:
            if request(f"{api}/uploads/{upload}/commit", "POST") != version:
                raise ValueError("commit mismatch")
            event(
                "committed",
                version=version["version_id"],
                sha256=version["sha256"],
                members=len(manifest.members),
            )
            return
        except urllib.error.HTTPError as exc:
            if exc.code != 503 or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 2:
                raise
        time.sleep(1)


def main():
    record, keep = assignment()
    task = Assignment.model_validate_json(json.dumps(record))
    root = Path("/out") / os.environ["POD_UID"]
    upload = "batch-" + task.binding.attempt_id
    batch = build(root, task, keep, upload)
    (root / "batch.json").write_bytes(batch.canonical_bytes())
    publish(root, batch, upload)


if __name__ == "__main__":
    main()
