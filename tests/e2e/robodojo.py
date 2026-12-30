"""Isolated RoboDojo simulator probe. Requires the operator's Isaac 5.1 entitlement.

Run from a writable private working directory in the offline simulation role,
with the pinned RoboDojo/XPolicyLab tree on PYTHONPATH. There is no learned
policy here. The command comes from XPolicyLab's unmodified demo policy.

Use --layouts sample or --layouts all with a read-only material root for a CPU
layout preflight in the readback image. Neither option loads the simulator.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

from workers.benchmarks.robodojo import (
    CAMERAS,
    SAMPLE_LAYOUTS,
    Episode,
    _license,
    _simulate,
    verify_layout,
    verify_layouts,
)


def preflight(directory, selection):
    from contracts.api import Manifest
    from contracts.artifacts import Member
    from workbench.benchmarks.protocols import required_protocols

    if selection == "all":
        tree = Manifest(members=verify_layouts(directory))
    else:
        members = []
        for case in required_protocols()["RoboDojo"]["cases"]:
            if case["task"] in SAMPLE_LAYOUTS:
                path = verify_layout(dict(case, index=0, work_id="preflight"), directory)
                members.append(Member.measure(directory, str(path.relative_to(directory))))
        assert len(members) == 18
        tree = Manifest(members=tuple(sorted(members, key=lambda row: row.path)))
    print(len(tree.members), sum(row.size for row in tree.members), tree.digest())


def main(directory):
    _license()
    case = dict(
        task="align_blocks",
        group="Open",
        seed=0,
        index=0,
        max_steps=200,
        work_id="probe",
    )
    raw = directory / "probe.raw"
    demo = None

    def infer(_):
        from XPolicyLab.policy.demo_policy.model import Model
        from XPolicyLab.utils.process_data import pack_robot_state

        nonlocal demo
        if demo is None:
            demo = Model(dict(action_type="joint", env_cfg_type="arx_x5"))
            demo.reset()
        (command,) = demo.get_action()
        return pack_robot_state({"state": command}, "joint", demo.robot_action_dim_info)[None, :]

    def report(result):
        import cv2
        import torch

        assert torch.cuda.is_available() and torch.cuda.device_count() == 1
        n = result["steps"]
        with np.load(raw / "arrays.npz", allow_pickle=False) as data:
            state = data["state"]
            assert state.shape == (n + 1, 14) and data["actions"].shape == (n, 14)
            assert np.all(data["actions"] == 0) and np.max(np.ptp(state, axis=0)) > 1e-4
            np.testing.assert_array_equal(data["ns"], np.arange(n + 1) * 40_000_000)
        video = cv2.VideoCapture(str(directory / "probe.mp4"))
        diffs = {key: 0 for key in CAMERAS}
        first = {}
        try:
            assert video.get(cv2.CAP_PROP_FPS) == 25
            for i in range(n + 1):
                good, bgr = video.read()
                assert good and bgr.shape == (480, 640, 3)
                with np.load(raw / f"frame-{i}.npz", allow_pickle=False) as frame:
                    for key in CAMERAS:
                        rgb = frame[key]
                        assert rgb.shape == (480, 640, 3) and np.ptp(rgb) > 0
                        first.setdefault(key, rgb)
                        diffs[key] += int(not np.array_equal(first[key], rgb))
                    assert (
                        np.mean(np.abs(bgr[:, :, ::-1].astype(np.int16) - frame["cam_high"])) < 25
                    )
            assert not video.read()[0] and all(diffs.values())
        finally:
            video.release()
        result.update(
            changed_frames=diffs,
            state_range=np.ptp(state, axis=0).tolist(),
            device=torch.cuda.get_device_name(),
            probe="demo_policy",
        )
        (directory / "probe.json").write_text(json.dumps(result, allow_nan=False))
        print(result, flush=True)

    _simulate(case, Episode(infer, raw, horizon=1), directory, report)


def probe(directory):
    # Kit can terminate the engine process with status zero from close(), even
    # after a failed assertion. Require a fresh report from the end of report().
    _license()
    receipt = directory / "probe.json"
    if not __debug__ or not directory.is_dir() or receipt.exists() or receipt.is_symlink():
        raise ValueError("expected assertions enabled and a fresh probe directory")
    subprocess.run([sys.executable, __file__, str(directory), "--engine"], check=True)
    if not receipt.is_file() or receipt.is_symlink():
        raise RuntimeError("Kit exited without a probe report")
    data = json.loads(receipt.read_bytes())
    if data["probe"] != "demo_policy" or data["observation_count"] != data["steps"] + 1:
        raise ValueError("incomplete probe report")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--layouts", choices=("sample", "all"))
    parser.add_argument("--engine", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.layouts:
        preflight(args.directory.resolve(), args.layouts)
    elif args.engine:
        main(args.directory.resolve())
    else:
        probe(args.directory.resolve())
