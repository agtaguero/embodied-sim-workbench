"""Check bound training inputs, then materialize a selected immutable dataset on CPU."""

import hashlib
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
from lerobot.common.datasets import utils
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset

from contracts.api import Manifest
from contracts.api.datasets import Check, Plan, Report
from contracts.artifacts import Member
from contracts.execution import Assignment
from workers.common.publish import publish
from workers.common.session import authorized, download, event
from workers.data.trajectory import (
    META,
    check_rows,
    check_sidecar,
    features,
    verify_dataset,
)


def inspect_episode(root, episode, limit, writer=None):
    result = episode.result
    ref = result.trajectory
    layout = episode.layout
    side = check_sidecar(root, result, layout, episode.config_sha256)
    if result.source.stop_step - result.source.first_step != result.steps:
        raise ValueError("native interval differs")
    # Exclude row, task and episode IDs. The same motion can be copied into another run.
    fingerprint = hashlib.sha256(layout.canonical_bytes())
    peak = 0.0

    def observe(row, pixels):
        nonlocal peak
        frame = {}
        for name in ("state", "actions"):
            frame[name] = np.asarray(row[name], dtype="<f4")
            fingerprint.update(frame[name].tobytes())
        peak = max(peak, float(np.abs(frame["actions"]).max()))
        for camera, rgb in zip(layout.cameras, pixels, strict=True):
            fingerprint.update(rgb)
            if writer is not None:
                frame[camera.name] = (
                    np.frombuffer(rgb, np.uint8).reshape(camera.height, camera.width, 3).copy()
                )
        if writer is not None:
            writer.add_frame({**frame, "task": episode.instruction})

    check_rows(
        ref.data.verify(root),
        layout,
        ref.episode_index,
        episode.offset,
        result.steps,
        episode.task_index,
        observe,
    )
    return side, Check(
        split=side.split,
        parent_id=side.parent_id,
        fingerprint=fingerprint.hexdigest(),
        peak=peak,
        issues=("action_limit",) if limit is not None and peak > limit else (),
    )


def reviews(plan, roots):
    checks = []
    seen = {}
    for episode, root in zip(plan.episodes, roots, strict=True):
        try:
            _, check = inspect_episode(root, episode, plan.action_limit)
        except (ValueError, OSError, TypeError, KeyError, OverflowError) as exc:
            timing = any(
                k in str(exc) for k in ("timestamp", "cadence", "interval", "clock", "alignment")
            )
            check = Check(
                split=None,
                parent_id=None,
                fingerprint=None,
                peak=None,
                issues=("alignment" if timing else "invalid_data",),
            )
        else:
            if check.fingerprint in seen:
                check = check.model_copy(update={"duplicate_of": seen[check.fingerprint]})
            else:
                seen[check.fingerprint] = len(checks)
        checks.append(check)
    families = {}
    for episode, check in zip(plan.episodes, checks, strict=True):
        if check.split:
            for key in (
                check.parent_id or episode.result.trajectory.trajectory_id,
                check.fingerprint,
            ):
                families.setdefault(key, set()).add(check.split)
    for i, (episode, check) in enumerate(zip(plan.episodes, checks, strict=True)):
        keys = (check.parent_id or episode.result.trajectory.trajectory_id, check.fingerprint)
        if any(len(families.get(key, ())) > 1 for key in keys):
            checks[i] = check.model_copy(update={"issues": (*check.issues, "split_conflict")})
    return tuple(checks)


def reindex(side, root, output, index):
    """Preserve original trajectory/configuration IDs and clocks. Relocate post images."""

    def relocate(observation, step):
        if not observation:
            return None
        images = []
        for camera, member in enumerate(observation.images):
            name = f"sidecars/{index}-{step}-{camera}.png"
            shutil.copyfile(member.verify(root), output / name)
            images.append(member.model_copy(update={"path": name}))
        return observation.model_copy(update={"images": tuple(images)})

    frames = tuple(f.model_copy(update={"post": relocate(f.post, f.step)}) for f in side.frames)
    return side.model_copy(
        update=dict(
            episode_index=index, frames=frames, terminal=relocate(side.terminal, "terminal")
        )
    )


def materialize(plan, roots, output):
    """The stock writer regenerates global indices, tasks and per-episode statistics."""
    layout = plan.episodes[0].layout
    split = plan.expected[0].split
    writer = LeRobotDataset.create(
        repo_id="workbench/delivery",
        root=output / "lerobot",
        robot_type=layout.robot,
        fps=layout.fps,
        features=features(layout),
        use_videos=False,
        video_backend="pyav",
    )
    (output / "sidecars").mkdir()
    mapped = []
    for index, (episode, root, expected) in enumerate(
        zip(plan.episodes, roots, plan.expected, strict=True)
    ):
        side, check = inspect_episode(root, episode, plan.action_limit, writer)
        if check != expected or check.issues:
            raise ValueError("quality evidence changed")
        writer.save_episode()
        path = f"sidecars/{index}.json"
        (output / path).write_bytes(reindex(side, root, output, index).canonical_bytes())
        ref = episode.result.trajectory.model_copy(
            update=dict(
                episode_index=index,
                data=Member.measure(
                    output, "lerobot/" + str(writer.meta.get_data_file_path(index))
                ),
                sidecar=Member.measure(output, path),
            )
        )
        mapped.append(
            (
                episode.result.model_copy(update={"trajectory": ref}),
                episode.instruction,
                episode.config_sha256,
            )
        )
    if split != "train":
        info = utils.load_info(output / "lerobot")
        info["splits"] = {split: f"0:{len(mapped)}"}
        utils.write_info(info, output / "lerobot")
    metadata = tuple(Member.measure(output, f"lerobot/{path}") for path in META)
    verify_dataset(output, layout, mapped, metadata, split)
    (output / "lineage.json").write_bytes(plan.canonical_bytes())
    paths = sorted(
        path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()
    )
    contents = Manifest(members=tuple(Member.measure(output, path) for path in paths))
    (output / "contents.json").write_bytes(contents.canonical_bytes())


def build(root, task, plan, roots):
    if task.config.work[0].instruction != plan.digest():
        raise ValueError("selection not bound to assignment")
    archive = None
    if plan.export:
        with TemporaryDirectory(dir=root) as temp:
            output = Path(temp)
            materialize(plan, roots, output)
            with ZipFile(root / "dataset.zip", "x") as zipfile:
                for path in sorted(output.rglob("*")):
                    if path.is_file():
                        zipfile.write(path, path.relative_to(output))
        archive = Member.measure(root, "dataset.zip")
        checks = plan.expected
    else:
        checks = reviews(plan, roots)
    report = Report(plan_sha256=plan.digest(), checks=checks, archive=archive)
    report.verify(plan, archive)
    (root / "report.json").write_bytes(report.canonical_bytes())
    attachments = (Member.measure(root, "report.json"),) + ((archive,) if archive else ())
    return plan.batch(task.binding, attachments)


def main():
    if list(Path("/dev").glob("nvidia[0-9]*")):
        raise RuntimeError("expected a CPU-only Pod")
    row = authorized("/instance")
    task = Assignment.model_validate_json(json.dumps(row["task"]))
    plan = Plan.model_validate_json(json.dumps(row["dataset"]))
    binding = task.binding
    if (binding.run_id, binding.pod_uid) != (os.environ["RUN_ID"], os.environ["POD_UID"]):
        raise PermissionError
    event("ready")
    root = Path("/out") / binding.pod_uid
    root.mkdir()
    with TemporaryDirectory(dir=root) as temp:
        roots = []
        for i, episode in enumerate(plan.episodes):
            folder = Path(temp) / str(i)
            roots.append(folder)
            for j, member in enumerate(episode.files()):
                path = folder / member.path
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    download(f"/v1/projects/{binding.project_id}/dataset-inputs/{i}/{j}", stream)
                member.verify(folder)
        batch = build(root, task, plan, roots)
    (root / "batch.json").write_bytes(batch.canonical_bytes())
    publish(root, batch, "batch-" + binding.attempt_id)


if __name__ == "__main__":
    main()
