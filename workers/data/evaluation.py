"""Check a sealed native trace and publish exactly the preselected observations."""

import os
import shutil
import sys
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from contracts.artifacts import Member
from contracts.execution import Assignment
from workers.common.publish import publish


def member(folder, name):
    item = folder / name
    if item.resolve() != item or not item.is_file():
        raise ValueError("indirect or missing native observation")
    return item


def retain_trace(root, task, index, row):
    """Keep true command timestamps for variable-rate controllers, never interpolate them."""
    layout = task.config.layout
    provider = task.config.evaluation.benchmark
    name = task.config.work[index].work_id
    steps = row["steps"]
    raw = root / (name + ".raw")
    arrays = member(raw, "arrays.npz")
    with np.load(arrays, allow_pickle=False) as data:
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
        raise ValueError("invalid native trace")
    if provider in ("robotwin", "robodojo") and (
        ns[0] != 0 or ns[-1] != row["physics_steps"] * 4_000_000 or (np.diff(ns) % 4_000_000).any()
    ):
        raise ValueError("invalid physics tick")
    if provider == "libero" and ns[0] != row["settled_ns"]:
        raise ValueError("first settled frame differs")
    frames = []
    for i in range(steps + 1):
        path = member(raw, f"frame-{i}.npz")
        with np.load(path, allow_pickle=False) as frame:
            images = {c.name: frame[c.name] for c in layout.cameras}
            if any(
                images[c.name].shape != (c.height, c.width, 3) or images[c.name].dtype != np.uint8
                for c in layout.cameras
            ):
                raise ValueError("invalid native camera")
            if provider != "robotwin":
                np.savez(root / f"frame-{index}-{i}.npz", state=states[i], **images)
        frames.append(path)
    if provider == "robotwin":
        with ZipFile(root / (name + ".zip"), "x", allowZip64=True) as out:
            for path in [arrays, *frames]:
                out.write(path, path.name)
        return [Member.measure(root, name + ".zip")]
    if any(
        abs((int(t) - int(ns[0])) * layout.fps - i * 10**9) > layout.fps for i, t in enumerate(ns)
    ):
        raise ValueError("unexpected fixed-rate sample time")
    shutil.copyfile(arrays, root / (name + ".npz"))
    result = [Member.measure(root, name + ".npz")]
    if provider == "libero":
        initial = member(raw, "initial.npz")
        with np.load(initial, allow_pickle=False) as data:
            if (
                data["ns"].shape != ()
                or data["ns"].dtype != np.int64
                or data["ns"].item() != row["first_decision_ns"]
                or data["sim_state"].ndim != 1
                or data["sim_state"].size < 2
                or not np.isfinite(data["sim_state"]).all()
                or sha256(data["sim_state"].tobytes()).hexdigest() != row["initial_sha256"]
                or data["state"].shape != (8,)
                or not np.isfinite(data["state"]).all()
                or any(
                    data[c.name].shape != (c.height, c.width, 3) or data[c.name].dtype != np.uint8
                    for c in layout.cameras
                )
            ):
                raise ValueError("missing initial decision observation")
        shutil.copyfile(initial, root / (name + "-initial.npz"))
        result.append(Member.measure(root, name + "-initial.npz"))
    return result


def main():
    from workers.data.libero import build

    task = Assignment.model_validate_json(sys.stdin.buffer.read())
    if task.binding.pod_uid != os.environ["POD_UID"] or task.binding.run_id != os.environ["RUN_ID"]:
        raise ValueError("wrong evaluation identity")
    root = Path("/out") / task.binding.pod_uid
    index = int(os.environ["BATCH_INDEX"])
    plan = task.config.evaluation
    keep = [] if plan.retain is None else [task.config.work[plan.retain].work_id]
    upload = f"batch-{task.binding.attempt_id}-{index}"
    batch = build(root, task, keep, upload, None if plan.vectorized else index)
    (root / f"batch-{index}.json").write_bytes(batch.canonical_bytes())
    publish(root, batch, upload)


if __name__ == "__main__":
    main()
