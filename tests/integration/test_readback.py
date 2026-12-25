import json
import shutil
from dataclasses import replace
from io import BytesIO

import numpy as np
import pyarrow.parquet as pq
import pytest
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from openpi.training import config, data_loader
from PIL import Image

from contracts.api import Manifest
from contracts.artifacts import Batch, Member
from contracts.trajectory import Sidecar
from workbench.execution.batches import check_batch
from workers.data.trajectory import verify_snapshot

from .sample import PERIOD, executed, rgb, snapshots, source_inventory, state


@pytest.fixture(scope="module")
def prefixes(tmp_path_factory, task):
    return tuple(snapshots(tmp_path_factory.mktemp("fixture"), task))


def test_commit_replay_and_read_old_prefix(task, prefixes):
    sources, _ = source_inventory()
    committed = ()
    for root, batch in prefixes:
        assert check_batch(task, committed, batch, cancelled=False)
        verify_snapshot(root, task.config, committed + (batch,), sources)
        committed += (batch,)
        assert not check_batch(task, committed, batch, cancelled=False)
        assert batch.digest() == Member.measure(root, "batch.json").sha256
    assert len(committed) == 2
    assert [r.native_result for b in committed for r in b.results] == ["goal_reached", "step_limit"]
    verify_snapshot(prefixes[0][0], task.config, committed[:1], sources)
    assert not check_batch(task, committed, committed[0], cancelled=True)


@pytest.mark.parametrize("prefix", [0, 1])
def test_readers(task, prefixes, prefix):
    root = prefixes[prefix][0] / "lerobot"
    _, records = source_inventory()
    preset = config.get_config("pi05_libero")
    horizon = preset.model.action_horizon
    assert horizon == task.config.policy.horizon == 10
    # Use the stock task-to-prompt transform. No weights, tokenizer or patched loader.
    cfg = replace(preset.data.base_config, repo_id=str(root))
    openpi = data_loader.create_torch_dataset(cfg, horizon, preset.model)
    native = LeRobotDataset(
        "fixture/lerobot",
        root=root,
        video_backend="pyav",
        delta_timestamps={"actions": [i / 20 for i in range(horizon)]},
    )
    offset = 0
    for i, record in enumerate(records[: prefix + 1]):
        seed, steps = record["seed"], record["steps"]
        for k in range(steps):
            expected = np.stack([executed(seed, min(k + j, steps - 1)) for j in range(horizon)])
            pad = [k + j >= steps for j in range(horizon)]
            for reader in (native, openpi):
                row = reader[offset + k]
                assert [
                    int(row[key]) for key in ("index", "frame_index", "episode_index", "task_index")
                ] == [offset + k, k, i, i]
                assert row["timestamp"].item() == float(np.float32(k / 20))
                assert row["task"] == task.config.work[i].instruction
                if reader is openpi:
                    assert row["prompt"] == row["task"]
                np.testing.assert_array_equal(row["state"], state(seed, k))
                np.testing.assert_array_equal(row["actions"], expected)
                np.testing.assert_array_equal(row["actions_is_pad"], pad)
                for camera, key in enumerate(("image", "wrist_image")):
                    pixels = (row[key].numpy().transpose(1, 2, 0) * 255).round().astype(np.uint8)
                    np.testing.assert_array_equal(pixels, rgb(seed, k, camera))
        offset += steps
    assert len(native) == len(openpi) == offset


def test_native_time_feedback_terminal_and_png(prefixes):
    _, records = source_inventory()
    root = prefixes[-1][0]
    for (_, batch), record in zip(prefixes, records, strict=True):
        ref = batch.results[0].trajectory
        sidecar = Sidecar.model_validate_json(ref.sidecar.verify(root).read_bytes())
        seed, steps, origin = record["seed"], record["steps"], record["origin_ns"]
        rows = pq.read_table(ref.data.verify(root)).to_pylist()
        assert len(rows) == len(sidecar.frames) == steps
        for k, frame in enumerate(sidecar.frames):
            assert frame.raw_ns == origin + k * PERIOD
            assert frame.step == k
            assert len(frame.feedback) == 5
            for j, sample in enumerate(frame.feedback):
                t = k * PERIOD + j * 10_000_000
                assert sample.source == "controller"
                assert (sample.raw_ns, sample.relative_ns, sample.value) == (
                    origin + t,
                    t,
                    (t / 1e11,),
                )
            for camera, key in enumerate(("image", "wrist_image")):
                expected = BytesIO()
                Image.fromarray(rgb(seed, k, camera)).save(expected, format="PNG", compress_level=6)
                assert rows[k][key]["bytes"] == expected.getvalue()
        last = sidecar.terminal
        assert set(last.images) <= set(Manifest.from_batch(batch).members)
        assert last.raw_ns == origin + steps * PERIOD
        np.testing.assert_array_equal(last.state, state(seed, steps))
        for camera, file in enumerate(last.images):
            with Image.open(file.verify(root)) as image:
                np.testing.assert_array_equal(np.asarray(image), rgb(seed, steps, camera))


def test_conflicting_duplicate_and_stale_trajectory(task, prefixes):
    first, second = (batch for _, batch in prefixes)
    raw = second.model_dump()
    raw["results"][0]["native_result"] = "different"
    with pytest.raises(ValueError, match="conflicting batch"):
        check_batch(task, (first, second), Batch(**raw), cancelled=False)
    raw = second.model_dump()
    raw["results"][0]["trajectory"]["trajectory_id"] = first.results[0].trajectory.trajectory_id
    with pytest.raises(ValueError, match="duplicate"):
        check_batch(task, (first,), Batch(**raw), cancelled=False)


@pytest.fixture
def candidate(tmp_path, prefixes):
    original, batch = prefixes[1]
    root = shutil.copytree(original, tmp_path / "damaged")
    return root, prefixes[0][1], batch.model_dump()


def reject(candidate, task, message):
    root, first, raw = candidate
    sources, _ = source_inventory()
    with pytest.raises(ValueError, match=message):
        verify_snapshot(root, task.config, (first, Batch(**raw)), sources)


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("missing_sidecar", "missing file"),
        ("missing_metadata", "incomplete trajectory"),
        ("extra_episode", "unlisted"),
        ("digest", "content mismatch"),
        ("length", "content mismatch"),
        ("source", "unknown native"),
        ("configuration", "wrong configuration"),
        ("missing_terminal", "missing file"),
        ("replaced_prefix", "content mismatch"),
    ],
)
def test_reject_invalid_snapshot(candidate, task, fault, message):
    root, first, raw = candidate
    result = raw["results"][0]
    ref = result["trajectory"]
    side_path = root / ref["sidecar"]["path"]
    match fault:
        case "missing_sidecar":
            side_path.unlink()
        case "missing_metadata":
            raw["metadata"] = raw["metadata"][:-1]
        case "extra_episode":
            (root / "lerobot/data/extra.parquet").write_bytes(b"unexpected")
        case "digest":
            ref["data"]["sha256"] = "0" * 64
        case "length":
            ref["data"]["size"] += 1
        case "source":
            result["source"]["episode"] = 0
        case "configuration":
            raw["binding"]["config_sha256"] = "1" * 64
        case "missing_terminal":
            side = json.loads(side_path.read_bytes())
            (root / side["terminal"]["images"][0]["path"]).unlink()
        case "replaced_prefix":
            (root / first.results[0].trajectory.data.path).write_bytes(b"changed")
    reject(candidate, task, message)


def test_resealed_parquet_cannot_restart_global_index(candidate, task):
    root, _, raw = candidate
    member = raw["results"][0]["trajectory"]["data"]
    file = root / member["path"]
    table = pq.read_table(file)
    table = table.set_column(table.schema.get_field_index("index"), "index", table["frame_index"])
    pq.write_table(table, file)
    member.update(Member.measure(root, member["path"]).model_dump())
    reject(candidate, task, "row index")


@pytest.mark.parametrize(
    ("filename", "message"),
    [
        ("episodes.jsonl", "episode summary"),
        ("episodes_stats.jsonl", "feature statistics"),
        ("tasks.jsonl", "task mapping"),
        ("info.json", "dataset metadata"),
    ],
)
def test_resealed_prefix_metadata(candidate, task, filename, message):
    root, _, raw = candidate
    meta = next(m for m in raw["metadata"] if m["path"] == f"lerobot/meta/{filename}")
    path = root / meta["path"]
    if filename == "info.json":
        info = json.loads(path.read_bytes())
        info["total_episodes"] = 1
        path.write_text(json.dumps(info))
    else:
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        match filename:
            case "episodes.jsonl":
                lines[0]["length"] += 1
            case "episodes_stats.jsonl":
                lines[0]["stats"]["actions"]["count"] = [0]
            case "tasks.jsonl":
                lines[0]["task"] = "other"
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    meta.update(Member.measure(root, meta["path"]).model_dump())
    reject(candidate, task, message)


def post_at(side, ns):
    # Reuse a complete synthetic observation so only the clock changes.
    return {**side["terminal"], "relative_ns": ns, "raw_ns": side["origin_ns"] + ns}


@pytest.mark.parametrize(
    ("delay_ns", "post_offset_ns", "error"),
    [
        (0, None, None),
        (1, None, "implicit post-observation"),
        (100_000_000, None, "implicit post-observation"),
        (100_000_000, -1, "invalid post-observation timestamp"),
        (100_000_000, 0, None),
    ],
)
def test_resealed_post_observation_timing(candidate, task, delay_ns, post_offset_ns, error):
    root, first, raw = candidate
    member = raw["results"][0]["trajectory"]["sidecar"]
    path = root / member["path"]
    side = json.loads(path.read_bytes())
    # Keep both streams at 20 Hz. Delay delivery and execution, but not capture.
    for frame in side["frames"]:
        frame["available_ns"] += delay_ns
        frame["applied_ns"] += delay_ns
        frame["until_ns"] += delay_ns
        for sample in frame["feedback"]:
            sample["relative_ns"] += delay_ns
            sample["raw_ns"] += delay_ns
    side["terminal"] = post_at(side, side["frames"][-1]["until_ns"])
    if post_offset_ns is not None:
        for frame in side["frames"][:-1]:
            frame["post"] = post_at(side, frame["until_ns"] + post_offset_ns)
    path.write_text(json.dumps(side))
    member.update(Member.measure(root, member["path"]).model_dump())
    if error:
        reject(candidate, task, error)
    else:
        sources, _ = source_inventory()
        verify_snapshot(root, task.config, (first, Batch(**raw)), sources)


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("step", "misaligned frame"),
        ("late", "unavailable"),
        ("clock", "raw timestamp"),
        ("gap", "discontinuous"),
        ("cadence", "cadence"),
        ("duplicate_capture", "cadence"),
        ("feedback", "outside execution"),
        ("feedback_clock", "feedback timestamp"),
        ("early_terminal", "post-observation timestamp"),
        ("no_terminal", "supply terminal"),
        ("no_feedback", "supply feedback"),
        ("identity", "binding mismatch"),
        ("version", "trajectory/1"),
        ("camera", "camera order"),
        ("terminal_shape", "layout mismatch"),
    ],
)
def test_resealed_sidecar(candidate, task, fault, message):
    root, _, raw = candidate
    member = raw["results"][0]["trajectory"]["sidecar"]
    path = root / member["path"]
    side = json.loads(path.read_bytes())
    frame = side["frames"][1]
    match fault:
        case "step":
            frame["step"] += 1
        case "late":
            frame["available_ns"] += 1
        case "clock":
            frame["raw_ns"] += 1
        case "gap":
            frame["until_ns"] -= 1
        case "cadence":
            side["frames"][-1]["until_ns"] -= 1000
        case "duplicate_capture":
            # Keep the previous post valid to test capture cadence independently.
            previous = side["frames"][0]
            previous["post"] = post_at(side, previous["until_ns"])
            frame["captured_ns"] = 0
            frame["raw_ns"] = side["origin_ns"]
        case "feedback":
            frame["feedback"][-1]["relative_ns"] = frame["until_ns"]
        case "feedback_clock":
            frame["feedback"][1]["raw_ns"] += 1
        case "early_terminal":
            side["terminal"]["relative_ns"] -= 1
        case "no_terminal":
            side["terminal"] = None
        case "no_feedback":
            frame["feedback"] = []
        case "identity":
            side["trajectory_id"] = "unknown"
        case "version":
            side["schema_version"] = "trajectory/2"
        case "camera":
            side["cameras"].reverse()
        case "terminal_shape":
            side["terminal"]["state"].pop()
    path.write_text(json.dumps(side))
    member.update(Member.measure(root, member["path"]).model_dump())
    reject(candidate, task, message)


def test_explicitly_missing_optional_observations(prefixes):
    root, batch = prefixes[0]
    ref = batch.results[0].trajectory
    raw = json.loads(ref.sidecar.verify(root).read_bytes())
    raw.update(terminal=None, terminal_missing="not provided by source")
    raw["frames"][0].update(feedback=[], feedback_missing="sensor offline")
    sidecar = Sidecar.model_validate_json(json.dumps(raw))
    assert sidecar.terminal is None and not sidecar.frames[0].feedback
