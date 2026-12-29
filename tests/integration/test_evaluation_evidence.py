"""Independent clock, frame and source checks for retained observations."""

from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest

from workbench.benchmarks.evaluation import layout
from workers.data.evaluation import retain_trace


def setup_evidence(root, provider, ns):
    fmt = layout(provider)
    config = SimpleNamespace(
        layout=fmt,
        evaluation=SimpleNamespace(benchmark=provider),
        work=[SimpleNamespace(work_id="episode")],
    )
    raw = root / "episode.raw"
    raw.mkdir()
    frames = {c.name: np.zeros((c.height, c.width, 3), np.uint8) for c in fmt.cameras}
    for i in range(2):
        np.savez(raw / f"frame-{i}.npz", **frames)
    np.savez(
        raw / "arrays.npz",
        ns=np.array(ns, np.int64),
        state=np.zeros((2, len(fmt.state))),
        actions=np.zeros((1, len(fmt.actions))),
    )
    return SimpleNamespace(config=config), frames


@pytest.mark.parametrize("provider,period", [("robotwin", 8_000_000), ("robodojo", 40_000_000)])
def test_dual_arm_record_must_end_at_last_physics_tick(tmp_path, provider, period):
    task, _ = setup_evidence(tmp_path, provider, [0, period])
    row = {"steps": 1, "physics_steps": period // 4_000_000}
    with pytest.raises(ValueError, match="physics tick"):
        retain_trace(tmp_path, task, 0, dict(row, physics_steps=row["physics_steps"] + 1))
    assert len(retain_trace(tmp_path, task, 0, row)) == 1


def test_libero_separates_first_policy_input_and_settled_state(tmp_path):
    task, frames = setup_evidence(tmp_path, "libero", [250_000_000, 300_000_000])
    initial = np.array([0.0, 1.0, 2.0])
    row = dict(
        steps=1,
        first_decision_ns=0,
        settled_ns=250_000_000,
        initial_sha256=sha256(initial.tobytes()).hexdigest(),
    )
    np.savez(
        tmp_path / "episode.raw/initial.npz", sim_state=initial, state=np.zeros(8), ns=0, **frames
    )
    for k, v in [("settled_ns", 0), ("first_decision_ns", 1), ("initial_sha256", "0" * 64)]:
        with pytest.raises(ValueError):
            retain_trace(tmp_path, task, 0, {**row, k: v})
    assert len(retain_trace(tmp_path, task, 0, row)) == 2


def test_casa_commands_are_before_discrete_conversion_and_controller_scaling():
    fmt = layout("robocasa")
    assert [c.mode for c in fmt.actions] == ["delta"] * 6 + ["command"] + ["velocity"] * 3 + [
        "delta",
        "command",
    ]
    assert [fmt.state[i].frame for i in (0, 7, 14)] == ["base", "world", "gripper"]
    assert all("0.5" in fmt.actions[i].meaning for i in (6, 11))
