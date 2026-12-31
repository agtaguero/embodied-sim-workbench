import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from contracts import Version
from contracts.artifacts import Member
from contracts.execution import Assignment
from workbench.execution.inspection import inspection
from workers.data.inspect_file import inspect


def test_inspection_rejects_unrelated_assignments(task, tmp_path):
    data = bytes([0, 255, 0])
    member = Member(path="input.bin", size=len(data), sha256=sha256(data).hexdigest())
    source = Version(version_id="input", sha256=member.sha256)
    inputs = SimpleNamespace(images={"data": "worker@sha256:" + "a" * 64})
    config = inspection(SimpleNamespace(recipe=task.config.task, inputs=inputs), source).config

    def assignment(cfg):
        return Assignment(
            schema_version="execution/1",
            kind="task",
            binding=task.binding.model_copy(update={"config_sha256": cfg.digest()}),
            config=cfg,
        )

    work = config.work[0]
    other = work.model_copy(update={"work_id": "quality"})
    role = config.participants[0]
    benchmark = role.model_copy(update={"role": "benchmark"})
    for change in (
        {"work": (work, other)},
        {"work": (other,)},
        {"participants": (benchmark,)},
        {"participants": (role, benchmark)},
    ):
        with pytest.raises(ValueError, match="one data-only inspection"):
            inspect(tmp_path, assignment(config.model_copy(update=change)), member, data)
        assert not (tmp_path / "summary.json").exists()

    batch = inspect(tmp_path, assignment(config), member, data)
    expected = {
        "bytes": 3,
        "distinct": 2,
        "histogram": [2] + [0] * 254 + [1],
        "sha256": member.sha256,
    }
    report = (tmp_path / "summary.json").read_bytes()
    assert report == json.dumps(expected, sort_keys=True).encode()
    assert batch.attachments[0].sha256 == sha256(report).hexdigest()
