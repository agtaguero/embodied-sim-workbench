import pytest
from pydantic import ValidationError

from contracts import Version
from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from workbench.execution.batches import check_batch


@pytest.mark.parametrize(
    "path", ["", ".", "../data", "/abs", "a//b", "a/./b", "a/../b", "C:/a", "a\\b"]
)
def test_relative_member(path):
    with pytest.raises(ValidationError):
        Member(path=path, size=0, sha256="a" * 64)


def test_member_verification(tmp_path):
    original = tmp_path / "input"
    original.write_bytes(b"abc")
    ref = Member.measure(tmp_path, "input")
    assert ref.verify(tmp_path) == original
    original.write_bytes(b"abd")
    with pytest.raises(ValueError, match="content mismatch"):
        ref.verify(tmp_path)
    (tmp_path / "alias").symlink_to(original)
    (tmp_path / "child").symlink_to(tmp_path, target_is_directory=True)
    for path in ("alias", "child/input"):
        with pytest.raises(ValueError, match="symlink"):
            Member.measure(tmp_path, path)


def result(work_id):
    source = Source(
        version=Version(version_id="native", sha256="a" * 64),
        member=Member(path="data", size=5, sha256="b" * 64),
        episode=int(work_id[-1]),
        first_step=0,
        stop_step=5,
    )
    return Result(
        work_id=work_id,
        steps=5,
        termination="terminated",
        native_result="failed",
        source=source,
        trajectory=None,
    )


def batch(task, index, work_ids, resume):
    return Batch(
        schema_version="artifacts/1",
        binding=task.binding,
        batch_index=index,
        results=tuple(result(key) for key in work_ids),
        metadata=(),
        attachments=(),
        checkpoints=tuple(
            Checkpoint(role=role, work_id=work_ids[-1], steps=5) for role in ("benchmark", "policy")
        ),
        next_work_id=resume,
    )


def test_multiple_results_and_no_trajectory(task):
    full = batch(task, 0, ["trial-0", "trial-1"], None)
    assert check_batch(task, (), full, cancelled=False)
    assert not check_batch(
        task, (full,), Batch.model_validate_json(full.canonical_bytes()), cancelled=False
    )
    with pytest.raises(ValueError, match="conflicting"):
        check_batch(task, (full,), batch(task, 0, ["trial-0"], "trial-1"), cancelled=False)


def test_resume_with_new_attempt_and_cancel(task):
    first = batch(task, 0, ["trial-0"], "trial-1")
    second = batch(task, 1, ["trial-1"], None)
    next_binding = task.binding.model_copy(update={"attempt_id": "attempt-2", "pod_uid": "pod-2"})
    resumed = task.model_copy(update={"binding": next_binding})
    replacement = second.model_copy(update={"binding": next_binding})
    assert check_batch(resumed, (first,), replacement, cancelled=False)
    with pytest.raises(ValueError, match="inactive"):
        check_batch(resumed, (first,), second, cancelled=False)
    with pytest.raises(ValueError, match="inactive"):
        check_batch(resumed, (first,), replacement, cancelled=True)
    for new in (
        batch(task, 2, ["trial-1"], None),
        batch(task, 1, ["trial-0"], None),
        batch(task, 1, ["trial-1"], "trial-1"),
        second.model_copy(update={"checkpoints": second.checkpoints[:1]}),
        second.model_copy(update={"binding": task.binding.model_copy(update={"pod_uid": "wrong"})}),
    ):
        with pytest.raises(ValueError):
            check_batch(task, (first,), new, cancelled=False)


@pytest.mark.parametrize("problem", ["step", "role", "path", "interval", "version", "digest"])
def test_reject_inconsistent_batch(task, problem):
    raw = batch(task, 0, ["trial-0"], "trial-1").model_dump()
    match problem:
        case "step":
            raw["checkpoints"][0]["steps"] += 1
        case "role":
            raw["checkpoints"][0]["role"] = "policy"
        case "path":
            raw["attachments"] = (raw["results"][0]["source"]["member"],) * 2
        case "interval":
            raw["results"][0]["source"]["first_step"] = 5
        case "version":
            raw["schema_version"] = "artifacts/2"
        case "digest":
            raw["results"][0]["source"]["member"]["sha256"] = "bad"
    with pytest.raises(ValidationError):
        Batch(**raw)
