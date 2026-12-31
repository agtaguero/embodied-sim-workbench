"""One small, immutable uploaded file, one CPU Job, one verified histogram."""

import base64
import json
import os
from collections import Counter
from pathlib import Path

from contracts.artifacts import Batch, Checkpoint, Member, Result, Source
from contracts.execution import Assignment
from workers.common.publish import publish
from workers.common.session import authorized, digest, event, request


def inspect(root, task, member, data):
    if (
        len(task.config.work) != 1
        or task.config.work[0].work_id != "inspect"
        or tuple(p.role for p in task.config.participants) != ("data",)
    ):
        raise ValueError("expected one data-only inspection")
    ref = task.config.work[0].initial_condition
    if (
        not 0 < len(data) <= 2**20
        or member.size != len(data)
        or digest(data) != member.sha256
        or ref.sha256 != member.sha256
    ):
        raise ValueError("unverified source")
    counts = Counter(data)
    report = {
        "bytes": len(data),
        "distinct": len(counts),
        "histogram": [counts[i] for i in range(256)],
        "sha256": member.sha256,
    }
    (root / "summary.json").write_text(json.dumps(report, sort_keys=True))
    source = Source(version=ref, member=member, episode=0, first_step=0, stop_step=len(data))
    result = Result(
        work_id="inspect",
        steps=len(data),
        termination="terminated",
        native_result="inspected",
        source=source,
        trajectory=None,
    )
    return Batch(
        schema_version="artifacts/1",
        binding=task.binding,
        batch_index=0,
        results=(result,),
        metadata=(),
        attachments=(Member.measure(root, "summary.json"),),
        next_work_id=None,
        checkpoints=(Checkpoint(role="data", work_id="inspect", steps=len(data)),),
    )


def main():
    if list(Path("/dev").glob("nvidia[0-9]*")):
        raise RuntimeError("CPU only")
    row = authorized("/instance")
    task = Assignment.model_validate_json(json.dumps(row["task"]))
    if (task.binding.run_id, task.binding.pod_uid) != (os.environ["RUN_ID"], os.environ["POD_UID"]):
        raise PermissionError
    event("ready")
    root = Path("/out") / task.binding.pod_uid
    root.mkdir()
    source = request("/source")
    batch = inspect(
        root,
        task,
        Member.model_validate(source["member"]),
        base64.b64decode(source["data"], validate=True),
    )
    (root / "batch.json").write_bytes(batch.canonical_bytes())
    publish(root, batch, "batch-" + task.binding.attempt_id)


if __name__ == "__main__":
    main()
