"""Pure batch sequencing rules. The caller owns authorization, file checks and persistence."""

from contracts.artifacts import Batch
from contracts.execution import Assignment


def check_batch(
    task: Assignment, committed: tuple[Batch, ...], candidate: Batch, *, cancelled: bool
) -> bool:
    """Return True for a new batch, False for an exact replay. Reject conflicts."""
    binding = task.binding
    for previous in committed:
        old = previous.binding
        if (old.project_id, old.run_id, old.config_sha256) != (
            binding.project_id,
            binding.run_id,
            binding.config_sha256,
        ):
            raise ValueError("incompatible run history")
    index = candidate.batch_index
    if index < len(committed):
        if committed[index] != candidate:
            raise ValueError("conflicting batch")
        return False
    if cancelled or candidate.binding != binding:
        raise ValueError("inactive instance")
    if index != len(committed):
        raise ValueError("batch gap")
    work = task.config.work
    start = sum(len(batch.results) for batch in committed)
    stop = start + len(candidate.results)
    if [item.work_id for item in work[start:stop]] != [r.work_id for r in candidate.results]:
        raise ValueError("work out of order or already committed")
    if candidate.next_work_id != (work[stop].work_id if stop < len(work) else None):
        raise ValueError("incorrect resume position")
    if {cp.role for cp in candidate.checkpoints} != {p.role for p in task.config.participants}:
        raise ValueError("incomplete role checkpoints")
    ids = {r.trajectory.trajectory_id for b in committed for r in b.results if r.trajectory}
    for item in candidate.results:
        ref = item.trajectory
        if ref:
            if ref.trajectory_id in ids or ref.episode_index != len(ids):
                raise ValueError("duplicate or out-of-order trajectory")
            ids.add(ref.trajectory_id)
    return True
