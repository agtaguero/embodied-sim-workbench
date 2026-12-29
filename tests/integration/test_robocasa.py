"""Replay dimensions, model views and early termination with real MP4 encoding."""

from types import SimpleNamespace

import av
import numpy as np
import pytest

from workers.benchmarks import robocasa as casa
from workers.policies import robocasa as policy


def observation(index=0):
    obs = {"annotation.human.task_description": "press start"}
    for i, (field, n) in enumerate(casa.STATE):
        obs["state." + field] = np.full(n, index + i, dtype=np.float32)
    for i, name in enumerate(casa.CASA_CAMERAS):
        image = np.full((256, 256, 3), 20 * (i + 1) + index, dtype=np.uint8)
        image[:16] = 255
        obs["video." + name] = image
    return obs


def test_only_the_selected_pretrain_task_group_and_native_limits():
    case = dict(
        group="atomic_seen", task="TurnOnMicrowave", seed=7, max_steps=450, index=0, work_id="first"
    )
    groups = {"atomic_seen": ["TurnOnMicrowave"], "composite_seen": []}
    casa.validate(case, groups, lambda _: 450)
    for change in (
        dict(group="composite_seen"),
        dict(task="unregistered"),
        dict(seed=6),
        dict(index=False),
        dict(index=50),
        dict(work_id="../case"),
        dict(max_steps=2),
    ):
        with pytest.raises(ValueError):
            casa.validate(case | change, groups, lambda _: 450)


def test_three_unrotated_views_relative_pose_and_padding():
    obs = observation()
    state, images = casa.frame(obs)
    expected = np.repeat(range(5), [3, 4, 3, 4, 2])
    np.testing.assert_array_equal(state, expected)
    data = casa.policy_input(state, images, "press start")
    result = policy.policy_input(data)
    np.testing.assert_array_equal(result["state"], np.pad(expected, (0, 16)))
    assert all(result["image_mask"].values())
    for slot, intensity in (
        ("base_0_rgb", 20),
        ("right_wrist_0_rgb", 40),
        ("left_wrist_0_rgb", 60),
    ):
        image = result["image"][slot]
        assert image.shape == (224, 224, 3) and image.dtype == np.uint8
        assert np.all(image[0] == 255) and np.all(image[-1] == intensity)
    for change in (
        {"prompt": ""},
        {"observation/state": np.zeros(14, dtype=np.float32)},
        {"observation/right_image": np.zeros((224, 224, 3))},
    ):
        with pytest.raises(ValueError):
            policy.policy_input(data | change)
    obs["video.robot0_eye_in_hand"].fill(0)
    with pytest.raises(ValueError, match="camera"):
        casa.frame(obs)
    obs = observation()
    obs["state.base_rotation"][0] = np.nan
    with pytest.raises(ValueError, match="rotation"):
        casa.frame(obs)


class Scene:
    def __init__(self, stop):
        self.log = []
        self.resets = 0
        self.stop = stop
        self.clock = SimpleNamespace(time=0.5)
        self.unwrapped = SimpleNamespace(
            env=SimpleNamespace(
                sim=SimpleNamespace(
                    data=self.clock,
                    model=SimpleNamespace(nq=1, nv=1, get_xml=lambda: "<mujoco/>"),
                    get_state=lambda: np.array([self.clock.time, self.resets, 0.0]),
                ),
                control_freq=20,
                obj_instance_split="pretrain",
                layout_id=20,
                style_id=26,
            )
        )

    def reset(self):
        self.resets += 1
        return observation(), {}

    def step(self, action):
        self.log.append(action)
        index = len(self.log)
        self.clock.time += 0.05
        # Gym termination and sparse reward cannot replace this benchmark's success field.
        return observation(index), 1, True, False, {"success": index == self.stop}


def test_reset_digest_is_exact_and_independent_of_machine_endianness():
    sim = Scene(None).unwrapped.env.sim
    state = np.array([0.5, 1.0, 0.0], dtype=">f8")
    sim.get_state = lambda: state
    first = casa.initial_digest(sim)
    assert first == "2b8954b4eee300062ce7f6404ceb9e0c099b6722a6912a77393ea54af77740a4"
    for col in range(3):
        original = state[col]
        state[col] = np.nextafter(original, np.inf)
        assert casa.initial_digest(sim) != first
        state[col] = original
    sim.model.get_xml = lambda: '<mujoco model="changed"/>'
    assert casa.initial_digest(sim) != first
    for bad in [np.zeros(2), np.array([0.5, 1.0, np.nan]), np.zeros(3, np.float32)]:
        sim.get_state = lambda values=bad: values
        with pytest.raises(ValueError, match="initial simulation state"):
            casa.initial_digest(sim)


@pytest.mark.parametrize(
    ("stop", "steps", "success"), [(1, 1, True), (6, 6, True), (None, 7, False)]
)
def test_action_boundaries_and_terminal_observation(tmp_path, stop, steps, success):
    case = dict(task="TurnOnMicrowave", work_id="trial", index=2, max_steps=7)
    env = Scene(stop)

    def infer(obs):
        current = obs["observation/state"][0]
        return np.arange(50, dtype=np.float32)[:, None] + np.full(
            (50, 12), current, dtype=np.float32
        )

    result = casa.episode(case, env, infer, lambda a: a.copy(), tmp_path, retain=True)
    assert env.resets == 3
    # This is the third reset at t=0.5, before the first command, even on early success.
    assert result["initial_state_sha256"] == (
        "be8029c62b04d704c9a1e33b6ce2ae3485325f380e719eec71907285998a443c"
    )
    assert result["steps"] == steps and result["success"] is success
    assert result["score"] == int(success) and result["replan_steps"] == 5
    assert result["remaining_actions_discarded"] == (-steps) % 5
    assert result["observation_count"] == steps + 1
    assert result["requests"] == (steps + 4) // 5
    np.testing.assert_array_equal(np.stack(env.log)[:, 0], np.arange(steps))
    raw = tmp_path / "trial.raw"
    with np.load(raw / "arrays.npz", allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays["actions"], env.log)
        np.testing.assert_array_equal(arrays["ns"], np.arange(steps + 1) * 50_000_000)
        assert arrays["state"].shape == (steps + 1, 16)
        assert arrays["state"][-1, 0] == steps
    with np.load(raw / f"frame-{steps}.npz", allow_pickle=False) as data:
        assert set(data.files) == set(casa.CASA_CAMERAS)
        assert data["robot0_eye_in_hand"][-1, 0, 0] == 60 + steps
    with av.open(str(tmp_path / "trial.mp4")) as video:
        assert sum(1 for _ in video.decode(video=0)) == result["frame_count"] == steps // 2 + 1
    with pytest.raises(ValueError, match="exists"):
        casa.episode(case, env, infer, lambda x: x, tmp_path, retain=False)


def test_bad_action_chunk_does_not_advance_the_environment(tmp_path):
    env = Scene(1)
    case = dict(task="TurnOnMicrowave", work_id="invalid", index=0, max_steps=1)
    with pytest.raises(ValueError, match="chunk"):
        casa.episode(case, env, lambda obs: np.full((50, 12), np.nan), None, tmp_path, retain=False)
    assert env.log == [] and not (tmp_path / "invalid.raw").exists()
