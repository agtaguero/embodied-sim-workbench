"""CPU companion to the native benchmark. Publish only the sealed episode."""

import json
import os
import time
from pathlib import Path

from contracts.api.production import Recipe
from contracts.execution import Assignment
from workers.common.publish import publish
from workers.common.session import canonical, digest, event, native_assignment
from workers.data.libero import build


def convert(root, task, recipe, seal):
    work = task.config.work[0]
    name = work.work_id
    raw = (root / (name + ".json")).read_bytes()
    result = json.loads(raw)
    if (
        digest(raw) != seal
        or recipe.digest() != task.config.protocol.sha256
        or result["binding"] != task.binding.model_dump(mode="json")
        or result["recipe"] != recipe.model_dump(mode="json")
        or not 0 < result["steps"] <= recipe.limit
        or result["success"] is not (result["reason"] == "success")
    ):
        raise ValueError("mismatched native result")
    if recipe.benchmark == "libero":
        import numpy as np

        with np.load(root / (name + ".npz"), allow_pickle=False) as trace:
            scores = trace["native_success"]
            if (
                scores.dtype != np.bool_
                or scores.shape != (result["steps"],)
                or int(scores.sum()) != result["success_steps"]
                or bool(len(scores) >= 11 and scores[-11:].all()) != result["success"]
            ):
                raise ValueError("native success evidence differs")
    upload = "batch-" + task.binding.attempt_id
    batch = build(root, task, [name], upload, recipe=recipe)
    return batch, upload


def main():
    if list(Path("/dev").glob("nvidia[0-9]*")):
        raise RuntimeError("CPU converter must not have GPU access")
    raw, plan = native_assignment("data")
    task = Assignment.model_validate_json(canonical(raw))
    recipe = Recipe.model_validate_json(canonical(plan))
    root = Path("/out") / os.environ["POD_UID"]
    event("ready")
    start = time.monotonic()
    while not (root / "sealed").is_file():
        if time.monotonic() - start > 570:
            raise TimeoutError("missing native recording")
        time.sleep(0.1)
    seal = (root / "sealed").read_text()
    if seal == "yield":
        return
    batch, upload = convert(root, task, recipe, seal)
    (root / "batch.json").write_bytes(batch.canonical_bytes())
    publish(root, batch, upload)


if __name__ == "__main__":
    main()
