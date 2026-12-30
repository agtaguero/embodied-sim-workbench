"""RoboDojo ARX X5 inference, matching XPolicyLab ef2cc0de."""

import os
from pathlib import Path

from workers.policies.xpolicylab import load_joint


def load(case):
    seed = case["seed"]
    if type(seed) is not int or seed not in (0, 1, 2):
        raise ValueError("unknown RoboDojo checkpoint seed")
    return load_joint(
        case,
        Path(os.environ.get("ROBODOJO_INPUTS", "/inputs")) / "robodojo",
        f"seed-{seed}/59999",
        "RoboDojo_sim_arx-x5_v30",
        "arx_x5_sim",
        (480, 640, 3),
        memory_fraction="0.36",
    )
