"""Check RoboDojo's local client, recording and failure handling without Kit."""

import json
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from workers.benchmarks import robodojo as dojo


def frame():
    views = {
        name: {"color": np.full((480, 640, 3), i, dtype=np.uint8)}
        for i, name in enumerate(("cam_head", "cam_left_wrist", "cam_right_wrist"), 1)
    }
    return dict(instruction="Align the blocks", vision=views, state=np.arange(14))


@pytest.fixture
def client(monkeypatch, tmp_path):
    # The separate e2e reference exercises the unmodified XPolicyLab packer.
    packer = SimpleNamespace(
        pack_robot_state=lambda obs, *args, **kwargs: obs["state"],
        unpack_robot_state=lambda x, *args, **kwargs: list(x),
    )
    monkeypatch.setitem(sys.modules, "XPolicyLab.utils.process_data", packer)
    actions = np.arange(700, dtype=np.float32).reshape(50, 14)
    return dojo.Episode(lambda _: actions, tmp_path / "trial.raw")


def test_terminal_frame_and_executed_actions_only(client):
    client.call("reset")
    first = frame()
    client.observe(301, first)
    client.call("update_obs_batch", [dict(first, env_idx=0)])
    (actions,) = client.call("get_action_batch", [0])
    assert len(actions) == 50
    client.observe(311, frame())
    with pytest.raises(ValueError, match="policy call"):
        client.call("get_action_batch", [0])
    with pytest.raises(ValueError, match="terminal"):
        client.finish(2)
    client.finish(1)
    with np.load(client.raw / "arrays.npz", allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays["ns"], [0, 40_000_000])
        np.testing.assert_array_equal(arrays["state"], [first["state"]] * 2)
        np.testing.assert_array_equal(arrays["actions"], actions[:1])
    with np.load(client.raw / "frame-1.npz", allow_pickle=False) as terminal:
        assert set(terminal.files) == set(dojo.CAMERAS)
        np.testing.assert_array_equal(terminal["cam_high"], first["vision"]["cam_head"]["color"])


def test_bad_chunk_clock_and_instruction_stop_the_episode(client):
    client.observe(100, frame())
    client.infer = lambda _: np.full((50, 14), np.nan)
    with pytest.raises(ValueError, match="joint actions"):
        client.call("get_action_batch", [0])
    with pytest.raises(ValueError, match="clock"):
        client.observe(111, frame())
    with pytest.raises(ValueError, match="instruction"):
        client.observe(110, dict(frame(), instruction="other"))
    with pytest.raises(ValueError, match="image"):
        client.observe(
            110,
            dict(frame(), vision={k: {"color": np.zeros(1)} for k in frame()["vision"]}),
        )


def test_native_score_requires_the_requested_layout(tmp_path):
    data = dict(
        eval_time=1,
        details={"0": dict(layout_id=2, success=False, score=0.375)},
        score=37.5,
        success_rate=0.0,
    )
    path = tmp_path / "_result.json"
    path.write_text(json.dumps(data))
    assert dojo._result(tmp_path, 2)["score"] == 0.375
    with pytest.raises(ValueError, match="score"):
        dojo._result(tmp_path, 0)
    path.write_text(json.dumps(dict(data, score=0.375)))
    with pytest.raises(ValueError, match="score"):
        dojo._result(tmp_path, 2)


@pytest.mark.parametrize("layout,score", [(0, 0.75), (False, 1.0), (0.0, 1.0), (0, True), (0, 1.0)])
def test_native_success_requires_full_score_and_integer_layout(tmp_path, layout, score):
    data = dict(
        eval_time=1,
        details={"0": dict(layout_id=layout, success=True, score=score)},
        score=100 * score,
        success_rate=1.0,
    )
    (tmp_path / "_result.json").write_text(json.dumps(data))
    if type(layout) is int and type(score) is float and score == 1.0:
        assert dojo._result(tmp_path, 0)["success"]
    else:
        with pytest.raises(ValueError, match="score"):
            dojo._result(tmp_path, 0)


def test_missing_or_unsafe_layout_is_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("ROBODOJO_MATERIALS", str(tmp_path))
    case = dict(group="Generalization", task="stack_blocks", seed=0, index=0, work_id="abc")
    path = tmp_path / "Assets/Eval_Layout/RoboDojo/arx_x5/0/stack_blocks_0.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="sample layout digest"):
        dojo.verify_layout(case)
    monkeypatch.setitem(dojo.SAMPLE_LAYOUTS, "stack_blocks", (dojo.digest(path.read_bytes()),) * 3)
    assert dojo.verify_layout(case) == path
    for change in [
        dict(index=25),
        dict(index=1),
        dict(seed=True),
        dict(task="../a"),
        dict(work_id="../a"),
    ]:
        with pytest.raises(ValueError, match="layout"):
            dojo.verify_layout(dict(case, **change))
    monkeypatch.delenv("OMNI_KIT_ACCEPT_EULA", raising=False)
    with pytest.raises(RuntimeError, match="EULA"):
        dojo._simulate(case, None, tmp_path, print)
    with pytest.raises(RuntimeError, match="EULA"):
        dojo.run(case, pytest.fail, tmp_path)


def test_controller_targets_include_native_gripper_clipping():
    robots = []
    keys = []
    action = np.linspace(-1, 2, 14)
    action[[6, 13]] = [-0.5, 1.1]
    for index, target in enumerate((-0.01, 0.044)):
        robot = SimpleNamespace(
            name=("left_arm", "right_arm")[index],
            arm_joint_indices=list(range(6)),
            gripper_joint_indices=[6, 7],
            gripper_scale=(-0.01, 0.044),
            gripper_move={"sign": 1, "mimic": ["joint8", 1, 0]},
        )
        robots.append(robot)
        start = index * 7
        position = np.r_[action[start : start + 6], target, target]
        tensor = SimpleNamespace(cpu=lambda p=position: SimpleNamespace(numpy=lambda: p))
        keys.append(SimpleNamespace(data=SimpleNamespace(joint_pos_target=[tensor])))
    manager = SimpleNamespace(
        robot_list=robots,
        robot_key=keys,
        get_robot_by_arm_name=lambda arm: next(r for r in robots if r.name == arm),
    )
    assert dojo._check_targets(manager, action) == [-0.01, -0.01, 0.044, 0.044]
    action[6] = 0.5
    with pytest.raises(AssertionError):
        dojo._check_targets(manager, action)


def test_unsampled_layout_requires_verified_tree(tmp_path, monkeypatch):
    from contracts.api import Manifest
    from contracts.artifacts import Member

    case = dict(group="Open", task="align_blocks", seed=1, index=1, work_id="abc")
    path = tmp_path / dojo.LAYOUT_ROOT / "1/align_blocks_1.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="incomplete tree"):
        dojo.verify_layout(case, tmp_path)
    member = Member.measure(tmp_path, str(path.relative_to(tmp_path)))
    trusted = Manifest(members=(member,)).digest()
    monkeypatch.setattr(dojo, "LAYOUT_TREE", trusted)
    assert dojo.verify_layout(case, tmp_path) == path
    path.write_text("[]")
    with pytest.raises(ValueError, match="revision"):
        dojo.verify_layout(case, tmp_path)
    path.with_name("other").symlink_to(path)
    with pytest.raises(ValueError, match="indirect"):
        dojo.verify_layouts(tmp_path)
