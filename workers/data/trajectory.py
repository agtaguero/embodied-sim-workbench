"""Offline checks for an immutable LeRobot v2.1 prefix and its external sidecars."""

from io import BytesIO
from itertools import chain
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from lerobot.common.datasets import compute_stats, utils
from lerobot.common.datasets.lerobot_dataset import CODEBASE_VERSION
from PIL import Image

from contracts.artifacts import Batch, Member, Result, Source
from contracts.execution import Camera, Layout, RunConfig
from contracts.trajectory import Sidecar

META = (utils.INFO_PATH, utils.TASKS_PATH, utils.EPISODES_PATH, utils.EPISODES_STATS_PATH)


def seal_metadata(root: Path, split: str, count: int) -> tuple[Member, ...]:
    """Correct the writer's default training index before any version digest is computed."""
    if split != "train":
        info = utils.load_info(root / "lerobot")
        info["splits"] = {split: f"0:{count}"}
        utils.write_info(info, root / "lerobot")
    return tuple(Member.measure(root, f"lerobot/{path}") for path in META)


def features(layout: Layout) -> dict:
    result = {
        name: {"dtype": "float32", "shape": (len(channels),), "names": [c.name for c in channels]}
        for name, channels in (("state", layout.state), ("actions", layout.actions))
    }
    for camera in layout.cameras:
        if camera.name in result or camera.name in utils.DEFAULT_FEATURES or camera.name == "task":
            raise ValueError("reserved camera name")
        result[camera.name] = {
            "dtype": "image",
            "shape": (camera.height, camera.width, 3),
            "names": ["height", "width", "channel"],
        }
    return result


def _check_image(content: bytes, camera: Camera, *, pixels=False):
    with Image.open(BytesIO(content)) as image:
        if (
            image.format != "PNG"
            or image.mode != "RGB"
            or image.size != (camera.width, camera.height)
        ):
            raise ValueError("expected an original-size RGB PNG")
        image.load()
        if pixels:
            return image.tobytes()


def check_rows(
    path: Path, layout: Layout, episode: int, offset: int, count: int, task: int, observe=None
) -> None:
    table = pq.ParquetFile(path)
    schema = utils.get_hf_features_from_features(
        features(layout) | utils.DEFAULT_FEATURES
    ).arrow_schema
    if table.metadata.num_rows != count or table.schema_arrow != schema:
        raise ValueError("unexpected Parquet length or schema")
    index = 0
    for chunk in table.iter_batches(batch_size=32):
        for row in chunk.to_pylist():
            if (
                row["episode_index"],
                row["frame_index"],
                row["index"],
                row["task_index"],
                row["timestamp"],
            ) != (episode, index, offset + index, task, float(np.float32(index / layout.fps))):
                raise ValueError("row index or timestamp mismatch")
            for name in ("state", "actions"):
                if not np.isfinite(row[name]).all():
                    raise ValueError("nonfinite state or action")
            pixels = [
                _check_image(row[c.name]["bytes"], c, pixels=observe is not None)
                for c in layout.cameras
            ]
            if observe is not None:
                observe(row, pixels)
            index += 1


def check_sidecar(root: Path, result: Result, layout: Layout, digest: str) -> Sidecar:
    ref = result.trajectory
    if not ref or not ref.sidecar.path.startswith("sidecars/"):
        raise ValueError("sidecar must be outside LeRobot")
    sidecar = Sidecar.model_validate_json(ref.sidecar.verify(root).read_bytes())
    sidecar.check_binding(ref, digest, layout, result.steps)
    if result.measurement and sidecar.split != "eval":
        raise ValueError("native evaluation trajectory cannot be training data")
    for obs in chain([sidecar.terminal], (f.post for f in sidecar.frames)):
        if obs is not None:
            if len(obs.state) != len(layout.state) or len(obs.images) != len(layout.cameras):
                raise ValueError("post-observation layout mismatch")
            for member, camera in zip(obs.images, layout.cameras, strict=True):
                if not member.path.startswith("sidecars/"):
                    raise ValueError("post-observation must be outside LeRobot")
                _check_image(member.verify(root).read_bytes(), camera)
    return sidecar


def verify_snapshot(
    root: Path,
    config: RunConfig,
    batches: tuple[Batch, ...],
    sources: dict[str, Source],
) -> None:
    """Read a sequenced prefix against an independent, already verified source inventory."""
    digest = config.digest()
    episodes = []
    instructions = {item.work_id: item.instruction for item in config.work}
    metadata = ()
    for batch in batches:
        if batch.binding.config_sha256 != digest:
            raise ValueError("wrong configuration")
        for file in batch.attachments:
            file.verify(root)
        for item in batch.results:
            if item.source != sources.get(item.work_id):
                raise ValueError("unknown native source")
            if item.trajectory:
                if item.source.stop_step - item.source.first_step != item.steps:
                    raise ValueError("native interval differs from fixed-rate trajectory")
                episodes.append(
                    (
                        item,
                        item.measurement.instruction
                        if item.measurement
                        else instructions[item.work_id],
                        digest,
                    )
                )
        if batch.metadata:
            metadata = batch.metadata
    split = "train"
    if config.evaluation and episodes:
        # Each installed evaluation retains at most one fixed-rate episode.
        ((retained, _, _),) = episodes
        side = Sidecar.model_validate_json(retained.trajectory.sidecar.verify(root).read_bytes())
        split = side.evaluation_index(config.evaluation.benchmark)
    verify_dataset(root, config.layout, episodes, metadata, split)


def verify_dataset(root, layout, episodes, metadata, split):
    """An export can contain different run bindings and repeated work IDs."""
    if not episodes or {m.path for m in metadata} != {f"lerobot/{p}" for p in META}:
        raise ValueError("incomplete trajectory snapshot")
    for member in metadata:
        member.verify(root)
    dataset = root / "lerobot"
    files = {path.relative_to(root).as_posix() for path in dataset.rglob("*") if not path.is_dir()}
    if files != {m.path for m in metadata} | {r.trajectory.data.path for r, _, _ in episodes}:
        raise ValueError("unlisted or missing dataset members")

    tasks = list(dict.fromkeys(text for _, text, _ in episodes))
    task_index = {text: i for i, text in enumerate(tasks)}
    info = utils.create_empty_dataset_info(
        "v2.1",
        layout.fps,
        layout.robot,
        features(layout) | utils.DEFAULT_FEATURES,
        use_videos=False,
    )
    info.update(
        total_episodes=len(episodes),
        total_frames=sum(r.steps for r, _, _ in episodes),
        total_tasks=len(tasks),
        total_chunks=(len(episodes) - 1) // utils.DEFAULT_CHUNK_SIZE + 1,
        splits={split: f"0:{len(episodes)}"},
    )
    if CODEBASE_VERSION != "v2.1" or utils.load_info(dataset) != info:
        raise ValueError("inconsistent dataset metadata")
    if utils.load_jsonlines(dataset / utils.TASKS_PATH) != [
        {"task_index": i, "task": value} for i, value in enumerate(tasks)
    ]:
        raise ValueError("inconsistent task mapping")
    summaries = utils.load_jsonlines(dataset / utils.EPISODES_PATH)
    stats = utils.load_jsonlines(dataset / utils.EPISODES_STATS_PATH)
    offset = 0
    for i, ((item, instruction, digest), summary, stat) in enumerate(
        zip(episodes, summaries, stats, strict=True)
    ):
        if summary != {"episode_index": i, "tasks": [instruction], "length": item.steps}:
            raise ValueError("inconsistent episode summary")
        if stat["episode_index"] != i or stat["stats"].keys() != info["features"].keys():
            raise ValueError("inconsistent episode statistics")
        for key, values in stat["stats"].items():
            count = (
                compute_stats.estimate_num_samples(item.steps)
                if info["features"][key]["dtype"] == "image"
                else item.steps
            )
            if values.get("count") != [count] or not all(
                name in values and np.isfinite(values[name]).all()
                for name in ("min", "max", "mean", "std")
            ):
                raise ValueError("invalid feature statistics")
        ref = item.trajectory
        expected = utils.DEFAULT_PARQUET_PATH.format(
            episode_chunk=i // utils.DEFAULT_CHUNK_SIZE, episode_index=i
        )
        if ref.episode_index != i or ref.data.path != f"lerobot/{expected}":
            raise ValueError("inconsistent episode member")
        check_sidecar(root, item, layout, digest)
        check_rows(ref.data.verify(root), layout, i, offset, item.steps, task_index[instruction])
        offset += item.steps
