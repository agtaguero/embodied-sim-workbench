"""Drive the pinned native evaluator. The policy acknowledges a durable batch before continuing."""

import os
from pathlib import Path

from workers.common.device import admit
from workers.common.evaluation import case_for, query
from workers.common.session import (
    assignment,
    canonical,
    connect,
    digest,
    event,
    receive,
    send,
)


def engine(provider):
    if provider == "libero":
        from workers.benchmarks import libero_eval as implementation

        implementation.configure_processes()
    elif provider == "robotwin":
        from workers.benchmarks import robotwin as implementation
    elif provider == "robocasa":
        from workers.benchmarks import robocasa as implementation
    elif provider == "robodojo":
        from workers.benchmarks import robodojo as implementation
    else:
        raise ValueError("unknown native benchmark")
    return implementation


def run(stream, task, keep, seed, first, root, adapter):
    cfg = task["config"]
    plan = cfg["evaluation"]
    provider = plan["benchmark"]
    vector = plan["vectorized"]
    count = len(cfg["work"])
    if (
        type(first) is not int
        or not 0 <= first < count <= plan["scenario"]["repetitions"]
        or vector is not (provider == "libero" and count == 20)
        or (vector and first)
    ):
        raise ValueError("unexpected evaluation cursor")
    retain = plan["retain"]
    if list(keep) != ([] if retain is None else [cfg["work"][retain]["work_id"]]):
        raise ValueError("retention does not match the assignment")
    ready = False

    def signal_ready():
        nonlocal ready
        if not ready:
            event("ready", benchmark=provider)
            ready = True

    stride = 50 if provider in ("robotwin", "robodojo") else 5
    for start in range(first, count, count if vector else 1):
        cases = [case_for(task, i, seed) for i in range(start, count if vector else start + 1)]
        calls = {c["index"]: 0 for c in cases}
        prompts = {}

        def predict(case, obs, invocations=calls, expected=prompts):
            i = case["index"]
            if type(i) is not int or i not in invocations:
                raise ValueError("unexpected active episode")
            if expected.setdefault(i, obs["prompt"]) != obs["prompt"]:
                raise ValueError("instruction changed during a native episode")
            values = query(stream, task, i, invocations[i] * stride, obs, on_ready=signal_ready)
            invocations[i] += 1
            return values

        if vector:
            records = adapter.run_vector(cases, predict, root, retain=set(keep))
        else:
            case = cases[0]
            records = [
                adapter.run(
                    case,
                    lambda obs, c=case, fn=predict: fn(c, obs),
                    root,
                    retain=case["work_id"] in keep,
                )
            ]
        if len(records) != len(cases):
            raise ValueError("missing native result")
        hashes = []
        for offset, current in enumerate(cases):
            row = records[offset]
            i = current["index"]
            steps = row["steps"]
            if (
                type(steps) is not int
                or not 0 < steps <= current["max_steps"]
                or calls[i] != (steps + stride - 1) // stride
                or row.get("requests", calls[i]) != calls[i]
                or prompts[i] != row["instruction"]
                or (provider == "libero" and row["native_seed"] != current["seed"] + i)
            ):
                raise ValueError("native episode, prompt or policy count changed")
            if provider == "robotwin":
                seed = row["next_seed"]
            row.update(
                episode=i,
                case=current,
                work_id=current["work_id"],
                requests=calls[i],
                binding=task["binding"],
                benchmark=provider,
                vectorized=vector,
            )
            content = canonical(row)
            hashes.append(digest(content))
            (root / (current["work_id"] + ".json")).write_bytes(content)
            event(
                "episode", index=i, steps=row["steps"], success=row["success"], score=row["score"]
            )
        send(
            stream,
            canonical(dict(kind="seal", binding=task["binding"], start=start, records=hashes)),
        )
        response = receive(stream)
        if response == b"committed":
            send(stream, b"stop")
            return
        if response != b"continue" or vector or start + 1 >= count:
            raise ValueError("missing or unexpected commit acknowledgement")
    raise ValueError("unexpected extra work")


def main():
    task, keep, seed = assignment(evaluation=True)
    admit(True)
    root = Path("/out") / os.environ["POD_UID"]
    root.mkdir()
    provider = task["config"]["evaluation"]["benchmark"]
    with connect() as stream:
        stream.settimeout(1200)
        run(stream, task, keep, seed, int(os.environ["WORK_INDEX"]), root, engine(provider))
    event("closed")


if __name__ == "__main__":
    main()
