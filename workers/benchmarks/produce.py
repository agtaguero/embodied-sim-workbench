"""One native episode in the simulation container. The CPU converter publishes it."""

import os
from pathlib import Path

from workers.common.device import admit
from workers.common.session import canonical, digest, event, native_assignment


def run(root, task, recipe, exchange=None):
    if recipe["benchmark"] == "libero":
        from workers.benchmarks.capture import capture, live_exchange

        result = capture(root, task, recipe, exchange or live_exchange(task["binding"]))
    else:
        from workers.benchmarks.generate import generate

        result = generate(root, task, recipe)
    if result is not None:
        name = task["config"]["work"][0]["work_id"]
        result.update(work_id=name, episode=0, recipe=recipe, binding=task["binding"])
        raw = canonical(result)
        (root / (name + ".json")).write_bytes(raw)
        stamp = digest(raw)
    else:
        stamp = "yield"
    marker = root / "seal.tmp"
    marker.write_text(stamp)
    marker.rename(root / "sealed")
    event("sealed", outcome=stamp)


def main():
    task, recipe = native_assignment("benchmark")
    admit(True)
    root = Path("/out") / os.environ["POD_UID"]
    root.mkdir(exist_ok=False)
    run(root, task, recipe)


if __name__ == "__main__":
    main()
