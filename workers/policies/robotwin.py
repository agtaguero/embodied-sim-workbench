"""RoboTwin ALOHA AgileX joint candidate, using the released co-training weights.

RoboTwin issue 539 identifies the seed, dataset, Pi0Config and training step.
The named AgileX training config is absent from XPolicyLab e17e8b09. Its
LeRobotAlohaDataConfig inference transforms are checked against the upstream
Model with AgileX observations and normalization. Training remains unverified.
"""

import os
from pathlib import Path

from workers.policies.xpolicylab import load_joint


def load(case):
    if type(case["seed"]) is not int or case["seed"] != 0:
        raise ValueError("unknown RoboTwin co-training seed")
    return load_joint(
        case,
        Path(os.environ.get("ROBOTWIN_INPUTS", "/inputs")) / "robotwin",
        "RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999",
        "RoboTwin_lerobot_v30",
        "RoboTwin_lerobot_v30",
        (240, 320, 3),
        memory_fraction="0.4",
    )
