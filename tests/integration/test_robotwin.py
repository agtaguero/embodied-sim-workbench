"""Seed cursors, policy observations, action counting and native failure handling."""

import io
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from workers.benchmarks import robotwin as twin

CASE = dict(
    index=0,
    seed=0,
    task="beat_block_hammer",
    group="demo_clean",
    work_id="trial",
    max_steps=400,
)


def observation():
    state = dict(
        left_arm_joint_state=np.arange(6),
        left_ee_joint_state=[0.5],
        right_arm_joint_state=np.arange(10, 16),
        right_ee_joint_state=[1.0],
    )
    vision = {
        k: {"color": np.full(twin.IMAGE_SHAPE, i, dtype=np.uint8)}
        for i, k in enumerate(("cam_head", "cam_left_wrist", "cam_right_wrist"), 1)
    }
    return {"instruction": "hit the block", "state": state, "vision": vision}


def test_seed_cursor_continues_after_native_screening():
    assert twin._start(CASE) == 100000
    assert twin._start(dict(CASE, index=1, start_seed=100003, group="demo_randomized")) == 100003
    for override in (
        dict(index=1),
        dict(start_seed=100004),
        dict(seed=1),
        dict(group="train"),
        dict(task="escape/path"),
        dict(index=100, start_seed=100200),
    ):
        with pytest.raises(ValueError, match="cursor"):
            twin._start(dict(CASE, **override))


def test_native_observation_joint_order_and_exact_cameras():
    source = observation()
    obs = twin._observation(source)
    assert obs["prompt"] == source["instruction"] and obs["state"].dtype == np.float32
    np.testing.assert_array_equal(obs["state"], [*range(6), 0.5, *range(10, 16), 1.0])
    for idx, key in enumerate(twin.CAMERAS, 1):
        assert np.all(obs[key] == idx)
    source["state"]["left_arm_joint_state"] = np.zeros(7)
    with pytest.raises(ValueError, match="dimensions"):
        twin._observation(source)
    source = observation()
    source["vision"]["cam_head"]["color"] = np.zeros((480, 640, 3), np.uint8)
    with pytest.raises(ValueError, match="RGB"):
        twin._observation(source)


@pytest.mark.parametrize("success", [True, False])
def test_terminal_observation_actual_ticks_and_native_video(monkeypatch, tmp_path, success):
    class PolicyError(Exception):
        pass

    native = SimpleNamespace(
        is_episode_end=lambda _: True,
        robotwin_obs_to_xpolicylab=lambda frame, **kwargs: frame,
        PolicyEvaluationError=PolicyError,
    )
    encoder = SimpleNamespace(stdin=io.BytesIO(), returncode=0)
    finger = SimpleNamespace(get_drive_target=lambda: [0.02])
    robot = SimpleNamespace(
        left_gripper=[[finger]],
        right_gripper=[[finger]],
        left_gripper_scale=[-0.01, 0.045],
        right_gripper_scale=[-0.01, 0.045],
    )
    scene = SimpleNamespace(step=lambda: None, timestep=0.004)

    def take_action(action, action_type):
        for _ in range(37):
            scene.step()

    env = SimpleNamespace(
        robot=robot,
        scene=scene,
        step_lim=400,
        eval_video_ffmpeg=encoder,
        _del_eval_video_ffmpeg=lambda: None,
        get_instruction=lambda: "hit the block",
        take_action=take_action,
        eval_success=success,
        take_action_cnt=1,
        now_obs=observation() if success else None,
        get_obs=pytest.fail if success else observation,
    )
    actions = np.arange(700, dtype=np.float32).reshape(50, 14)
    episode = twin.Episode(native, env, CASE, lambda _: actions, tmp_path / "trial.raw")
    events = []
    monkeypatch.setattr(
        twin, "event", lambda name, index: events.append((name, index, episode.ticks))
    )
    episode.call("reset")
    episode.call("update_obs", observation())
    np.testing.assert_array_equal(episode.call("get_action"), actions)
    with pytest.raises(ValueError, match="unexpected"):
        episode.call("get_action")
    assert not events
    env.take_action(actions[0], action_type="qpos")
    assert events == [("first-action", CASE["index"], 37)]
    assert episode.terminal and len(episode.actions) == 1
    assert episode.ns == [0, 148_000_000]
    with pytest.raises(PolicyError, match="controller"):
        env.take_action(actions[1], action_type="ee")

    frames = 1 + int(success)
    reader = SimpleNamespace(get={1: frames, 2: 10}.get, release=lambda: None)
    video = SimpleNamespace(VideoCapture=lambda _: reader, CAP_PROP_FRAME_COUNT=1, CAP_PROP_FPS=2)
    monkeypatch.setitem(sys.modules, "cv2", video)
    env._del_eval_video_ffmpeg()
    (tmp_path / "episode0.mp4").touch()
    row = episode.finish(tmp_path, {"success": success})
    assert row["score"] == float(success)
    assert row["frame_count"] == frames and row["observation_count"] == 2
    assert row["remaining_actions_discarded"] == 49
    assert (tmp_path / "trial.mp4").exists()
    assert (episode.raw / "frame-1.npz").is_file()
    with np.load(episode.raw / "arrays.npz", allow_pickle=False) as records:
        np.testing.assert_array_equal(records["ns"], episode.ns)
        np.testing.assert_array_equal(records["actions"], actions[:1])
    encoder.returncode = 1
    with pytest.raises(ValueError, match="video"):
        episode.finish(tmp_path, {"success": success})
