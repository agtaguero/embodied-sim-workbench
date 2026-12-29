"""Convert a sealed episode, validate the complete prefix and publish with the Pod's identity."""

import json
import os
from pathlib import Path

import numpy as np
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from PIL import Image

from contracts.api import Manifest
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source, TrajectoryRef
from contracts.artifacts.evaluation import measure
from contracts.execution import Assignment
from contracts.trajectory import CameraSource, Frame, Observation, Sidecar
from workers.common.publish import publish
from workers.common.session import assignment
from workers.data.trajectory import META, features, verify_snapshot


def convert(root, task, episode, record, writer, dataset_idx, recipe=None):
    layout = task.config.layout
    item = task.config.work[episode]
    name = item.work_id
    count = record["steps"]
    plan = task.config.evaluation
    provider = plan.benchmark if plan else recipe.benchmark if recipe else "libero"
    with np.load(root / (name + ".npz"), allow_pickle=False) as trace:
        ns = trace["ns"].tolist()
        commands = trace["actions"]
    if len(ns) != count + 1 or commands.shape != (count, len(layout.actions)):
        raise ValueError("incomplete native trace")
    origin = ns[0]
    frames = []
    for i in range(count):
        with np.load(root / f"frame-{episode}-{i}.npz", allow_pickle=False) as f:
            writer.add_frame(
                {
                    **{c.name: f[c.name] for c in layout.cameras},
                    "state": f["state"].astype(np.float32),
                    "actions": commands[i].astype(np.float32),
                    "task": record["instruction"] if plan else item.instruction,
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
    terminal = None
    if provider == "libero" or plan:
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
        parent_id=recipe.parent if recipe else None,
        processing_version=provider + "-eval-v1"
        if plan
        else provider + "-native-v1"
        if recipe
        else "libero-v1",
        split=recipe.split if recipe else "eval",
        cameras=tuple(
            CameraSource(
                name=c.name,
                calibration=provider + " native camera"
                if recipe or plan
                else "LIBERO native camera",
                encoding="RGB8",
                prior_loss="native JPEG" if provider == "robotwin" else "none",
            )
            for c in layout.cameras
        ),
        clock="native simulation time in ns"
        if plan
        else "MuJoCo simulation time in ns"
        if provider == "libero"
        else "native frame index at declared Hz, converted to ns",
        origin_ns=origin,
        alignment="native-fixed-rate",
        frames=tuple(frames),
        terminal=terminal,
        terminal_missing=None if terminal else "native file contains pre-action observations only",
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


def build(root, task, retain, upload, episode=None, *, recipe=None):
    work = task.config.work
    start = 0 if episode is None else episode
    stop = len(work) if episode is None else episode + 1
    if not 0 <= start < stop <= len(work):
        raise ValueError("invalid batch position")
    retain = set(retain).intersection(w.work_id for w in work[start:stop])
    layout = task.config.layout
    writer = None
    plan = task.config.evaluation
    if retain and not (plan and plan.benchmark == "robotwin"):
        writer = LeRobotDataset.create(
            repo_id="workbench/"
            + (plan.benchmark if plan else recipe.benchmark if recipe else "libero"),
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
    for i, item in enumerate(work[start:stop], start):
        name = item.work_id
        record = json.loads((root / f"{name}.json").read_bytes())
        if (record["episode"], record["work_id"]) != (i, name):
            raise ValueError("wrong native episode")
        files.extend(Member.measure(root, f"{name}.{ext}") for ext in ("json", "mp4"))
        source = files[-2]
        ref = None
        if name in retain:
            if plan:
                from workers.data.evaluation import retain_trace

                native = retain_trace(root, task, i, record)
                source = native[0]
                files.extend(native)
            else:
                source = Member.measure(root, f"{name}.npz")
                files.append(source)
            if recipe:
                source = Member.measure(root, name + ".hdf5")
                files.append(source)
                if recipe.benchmark != "libero":
                    files.append(Member.measure(root, "generator.log"))
            if writer is not None:
                ref, images = convert(root, task, i, record, writer, traces, recipe)
                files.extend(images)
                traces += 1
        rows.append((record, source, ref))
    metadata = (
        tuple(Member.measure(root, f"lerobot/{path}") for path in META)
        if writer is not None
        else ()
    )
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
            native_result=row["reason"]
            if recipe
            else "success"
            if row["success"]
            else "native_failure"
            if plan
            else ("engine_limit" if row["engine_done"] else "step_limit"),
            measurement=measure(row) if plan else None,
            source=Source(
                version=version, member=source, episode=i, first_step=0, stop_step=row["steps"]
            ),
            trajectory=ref,
        )
        for i, (row, source, ref) in enumerate(rows, start)
    )
    batch = Batch(
        schema_version="artifacts/1",
        binding=task.binding,
        batch_index=start,
        results=results,
        metadata=metadata,
        attachments=tuple(files),
        next_work_id=work[stop].work_id if stop < len(work) else None,
        checkpoints=tuple(
            Checkpoint(role=r.role, work_id=results[-1].work_id, steps=results[-1].steps)
            for r in task.config.participants
        ),
    )
    if writer is not None:
        verify_snapshot(root, task.config, (batch,), {r.work_id: r.source for r in results})
    return batch


def main():
    record, keep = assignment()
    task = Assignment.model_validate_json(json.dumps(record))
    root = Path("/out") / os.environ["POD_UID"]
    upload = "batch-" + task.binding.attempt_id
    episode = None
    path = "batch.json"
    if "BATCH_INDEX" in os.environ:
        episode = int(os.environ["BATCH_INDEX"])
        upload += f"-{episode}"
        path = f"batch-{episode}.json"
    batch = build(root, task, keep, upload, episode)
    (root / path).write_bytes(batch.canonical_bytes())
    publish(root, batch, upload)


if __name__ == "__main__":
    main()
