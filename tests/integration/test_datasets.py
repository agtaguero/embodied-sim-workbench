"""The consumers see the exported archive only, never the drafts or source run."""

import json
import shutil
from dataclasses import replace
from zipfile import ZipFile

import numpy as np
import pytest
from lerobot.common.datasets import utils
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
from openpi.training import config, data_loader

from contracts.api import Manifest
from contracts.api.datasets import Episode, Export, Plan, Report
from contracts.artifacts import Member
from contracts.trajectory import Sidecar
from workers.data.datasets import build, reviews

from .sample import executed, rgb, snapshots, state


@pytest.fixture
def pair(tmp_path, task):
    episodes = []
    roots = []
    offset = 0
    cfg = task.config
    for i, (root, batch) in enumerate(snapshots(tmp_path, task)):
        item = cfg.work[i]
        episodes.append(
            Episode(
                version=Manifest.from_batch(batch).version(f"v{i}"),
                run_id=task.binding.run_id,
                config_sha256=cfg.digest(),
                task=cfg.task,
                environment=cfg.environment,
                initial=item.initial_condition,
                protocol=cfg.protocol,
                layout=cfg.layout,
                instruction=item.instruction,
                result=batch.results[0],
                offset=offset,
                task_index=i,
                images=batch.attachments,
            )
        )
        offset += batch.results[0].steps
        roots.append(root)
    return Plan(episodes=tuple(episodes), action_limit=None), roots


def selected(plan, checks, indices=(1, 0)):
    return Plan(
        episodes=tuple(plan.episodes[i] for i in indices),
        action_limit=plan.action_limit,
        export=Export(review=plan.episodes[0].version, indices=indices, name="trial"),
        expected=tuple(checks[i] for i in indices),
    )


def job(task, plan):
    work = task.config.work[0].model_copy(
        update=dict(work_id=plan.operation, instruction=plan.digest())
    )
    cfg = task.config.model_copy(update={"work": (work,)})
    return task.model_copy(
        update={
            "config": cfg,
            "binding": task.binding.model_copy(update={"config_sha256": cfg.digest()}),
        }
    )


def test_training_archive_reordered_and_read_independently(pair, task, tmp_path):
    plan, roots = pair
    reviewed = build(tmp_path, job(task, plan), plan, roots)
    report = Report.model_validate_json(reviewed.attachments[0].verify(tmp_path).read_bytes())
    assert all(not c.issues and c.peak for c in report.checks)
    export = selected(plan, report.checks)
    out = tmp_path / "delivery"
    out.mkdir()
    batch = build(out, job(task, export), export, roots[::-1])
    assert batch.results[0].native_result == "exported" and not batch.results[0].trajectory
    report = Report.model_validate_json(batch.attachments[0].verify(out).read_bytes())
    report.verify(export, batch.attachments[1])
    dest = tmp_path / "clean"
    with ZipFile(report.archive.verify(out)) as archive:
        assert archive.testzip() is None
        archive.extractall(dest)
    assert Plan.model_validate_json((dest / "lineage.json").read_bytes()) == export
    contents = Manifest.model_validate_json((dest / "contents.json").read_bytes())
    assert {m.verify(dest) for m in contents.members} == {
        p for p in dest.rglob("*") if p.is_file()
    } - {dest / "contents.json"}
    assert export.workspace_bytes() > plan.workspace_bytes() > 0
    directory = dest / "lerobot"
    native = LeRobotDataset("test/delivery", root=directory, video_backend="pyav")
    preset = config.get_config("pi05_libero")
    training = data_loader.create_torch_dataset(
        replace(preset.data.base_config, repo_id=str(directory)), 10, preset.model
    )
    stats = utils.load_jsonlines(directory / utils.EPISODES_STATS_PATH)
    assert len(training) == len(native) == 17
    offset = 0
    for i, e in enumerate(export.episodes):
        side = Sidecar.model_validate_json((dest / f"sidecars/{i}.json").read_bytes())
        original = Sidecar.model_validate_json(
            e.result.trajectory.sidecar.verify(roots[1 - i]).read_bytes()
        )
        assert (side.episode_index, side.trajectory_id, side.frames) == (
            i,
            original.trajectory_id,
            original.frames,
        )
        for m, old in zip(side.terminal.images, original.terminal.images, strict=True):
            assert m.verify(dest).read_bytes() == old.verify(roots[1 - i]).read_bytes()
        seed = task.config.work[1 - i].seed
        n = e.result.steps
        expected = np.stack([executed(seed, k) for k in range(n)])
        np.testing.assert_allclose(
            stats[i]["stats"]["actions"]["mean"], expected.mean(axis=0), atol=1e-6
        )
        for j in range(n):
            row = native[offset + j]
            assert int(row["episode_index"]) == i and int(row["index"]) == offset + j
            assert row["timestamp"].item() == np.float32(j / e.layout.fps)
            np.testing.assert_array_equal(row["state"], state(seed, j))
            np.testing.assert_array_equal(row["actions"], expected[j])
            for channel, key in enumerate(["image", "wrist_image"]):
                np.testing.assert_array_equal(
                    (row[key].numpy().transpose(1, 2, 0) * 255).round().astype(np.uint8),
                    rgb(seed, j, channel),
                )
            sample = training[offset + j]
            assert sample["prompt"] == e.instruction
            assert not {
                "native_result",
                "parent_id",
                "feedback",
                "terminal",
                "success",
            }.intersection(sample)
            np.testing.assert_array_equal(
                sample["actions"], expected[np.minimum(np.arange(j, j + 10), n - 1)]
            )
        offset += n


def test_content_duplicate_despite_different_id_and_version(pair, tmp_path):
    plan, roots = pair
    e = plan.episodes[0]
    copied = tmp_path / "copied"
    shutil.copytree(roots[0], copied)
    ref = e.result.trajectory
    path = ref.sidecar.verify(copied)
    side = Sidecar.model_validate_json(path.read_bytes())
    path.write_bytes(side.model_copy(update={"trajectory_id": "other"}).canonical_bytes())
    ref = ref.model_copy(
        update={"trajectory_id": "other", "sidecar": Member.measure(copied, ref.sidecar.path)}
    )
    other = e.model_copy(
        update={
            "version": plan.episodes[1].version,
            "result": e.result.model_copy(update={"trajectory": ref}),
        }
    )
    dup = plan.model_copy(update={"episodes": (e, other)})
    checks = reviews(dup, [roots[0], copied])
    assert checks[1].duplicate_of == 0 and not checks[0].issues
    with pytest.raises(ValueError, match="unsafe"):
        selected(dup, checks)


@pytest.mark.parametrize("case", ["timestamp", "schema", "limit", "nan", "sidecar", "digest"])
def test_bad_episode_is_reported_and_cannot_be_exported(pair, case):
    import pyarrow as pa
    import pyarrow.parquet as pq

    plan, roots = pair
    e = plan.episodes[0]
    ref = e.result.trajectory
    if case == "limit":
        plan = plan.model_copy(update={"action_limit": 0.0001})
    elif case == "sidecar":
        p = ref.sidecar.verify(roots[0])
        data = json.loads(p.read_bytes())
        data["frames"][1]["raw_ns"] += 5
        p.write_text(json.dumps(data))
        ref = ref.model_copy(update={"sidecar": Member.measure(roots[0], ref.sidecar.path)})
    else:
        p = ref.data.verify(roots[0])
        table = pq.read_table(p)
        if case == "schema":
            table = table.drop(["actions"])
        else:
            k = "actions" if case == "nan" else "timestamp"
            values = table[k].to_pylist()
            if case == "nan":
                values[1][0] = np.nan
            else:
                values[1] = 10.0
            idx = table.schema.get_field_index(k)
            field = table.schema.field(idx)
            table = table.set_column(idx, field, pa.array(values, type=field.type))
        pq.write_table(table, p)
        if case != "digest":
            ref = ref.model_copy(update={"data": Member.measure(roots[0], ref.data.path)})
    bad = e.model_copy(update={"result": e.result.model_copy(update={"trajectory": ref})})
    plan = plan.model_copy(update={"episodes": (bad, plan.episodes[1])})
    checks = reviews(plan, roots)
    assert checks[0].issues
    if case == "limit":
        assert checks[0].issues == ("action_limit",)
    if case == "timestamp":
        assert checks[0].issues == ("alignment",)
    with pytest.raises(ValueError, match="unsafe"):
        selected(plan, checks)


def test_shared_training_parent_cannot_cross_splits(pair):
    plan, roots = pair
    episodes = []
    for i, (e, root) in enumerate(zip(plan.episodes, roots, strict=True)):
        ref = e.result.trajectory
        path = ref.sidecar.verify(root)
        side = Sidecar.model_validate_json(path.read_bytes())
        path.write_bytes(
            side.model_copy(
                update=dict(parent_id="shared", split="eval" if i else "train")
            ).canonical_bytes()
        )
        ref = ref.model_copy(update={"sidecar": Member.measure(root, ref.sidecar.path)})
        episodes.append(
            e.model_copy(update={"result": e.result.model_copy(update={"trajectory": ref})})
        )
    plan = Plan(episodes=tuple(episodes), action_limit=None)
    checks = reviews(plan, roots)
    assert all(c.issues == ("split_conflict",) for c in checks)
    with pytest.raises(ValueError):
        selected(plan, checks, (0,))


def test_layout_mismatch_and_recheck(pair, tmp_path, task):
    plan, roots = pair
    checks = reviews(plan, roots)
    e = plan.episodes[1]
    other = e.model_copy(update={"layout": e.layout.model_copy(update={"fps": 30})})
    with pytest.raises(ValueError):
        selected(plan.model_copy(update={"episodes": (plan.episodes[0], other)}), checks)
    export = selected(plan, checks)
    e.result.trajectory.data.verify(roots[1]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="content mismatch"):
        build(tmp_path, job(task, export), export, roots[::-1])
    assert not (tmp_path / "dataset.zip").exists()


def test_eval_delivery_never_becomes_train(pair, task, tmp_path):
    plan, roots = pair
    e = plan.episodes[0]
    ref = e.result.trajectory
    side = ref.sidecar.verify(roots[0])
    original = Sidecar.model_validate_json(side.read_bytes())
    side.write_bytes(original.model_copy(update={"split": "eval"}).canonical_bytes())
    ref = ref.model_copy(update={"sidecar": Member.measure(roots[0], ref.sidecar.path)})
    e = e.model_copy(update={"result": e.result.model_copy(update={"trajectory": ref})})
    plan = Plan(episodes=(e,), action_limit=None)
    export = selected(plan, reviews(plan, roots[:1]), (0,))
    batch = build(tmp_path, job(task, export), export, roots[:1])
    with ZipFile(batch.attachments[1].verify(tmp_path)) as archive:
        assert json.loads(archive.read("lerobot/meta/info.json"))["splits"] == {"eval": "0:1"}
        assert json.loads(archive.read("sidecars/0.json"))["split"] == "eval"
