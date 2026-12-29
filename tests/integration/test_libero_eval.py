"""Check the standalone vector loop without MuJoCo, torch or a learned policy."""

import sys
from types import SimpleNamespace

import numpy as np
import pytest

from workers.benchmarks import libero_eval as native


def item(i):
    return dict(
        group="libero_goal",
        task="fixture",
        index=i,
        max_steps=600,
        seed=7,
        weights="fixture",
        work_id=f"sample-{i}",
    )


def observation(step):
    camera = np.arange(128 * 128 * 3, dtype=np.uint8).reshape(128, 128, 3)
    return {
        "robot0_eef_pos": np.array([step, 0, 0]),
        "robot0_eef_quat": np.array([0, 0, 0, 1]),
        "robot0_gripper_qpos": np.zeros(2),
        "agentview_image": camera,
        "robot0_eye_in_hand_image": 255 - camera,
    }


@pytest.fixture
def world(monkeypatch):
    state = SimpleNamespace(
        closed=False,
        writers={},
        calls=[],
        clock_error=0,
        finish=list(range(1, 21)),
        fault=None,
    )

    state.events = []
    monkeypatch.setattr(native, "event", lambda name, index: state.events.append((name, index)))

    class Vector:
        def __init__(self, factories):
            self.n = len(factories)
            self.t = 0

        def close(self):
            state.closed = True

        def reset(self):
            state.calls.append("reset")

        def seed(self, seed):
            state.calls.append(seed)

        def set_init_state(self, states):
            state.initial = states.copy()
            return [observation(0)] * self.n

        def step(self, commands, id=None):
            slots = list(range(self.n)) if id is None else id
            self.t += 1
            if self.t <= 5:
                np.testing.assert_array_equal(commands, np.zeros((self.n, 7)))
            else:
                state.calls.append((slots, commands.copy()))
            done = [self.t == 5 + state.finish[i] for i in slots]
            infos = [
                dict(
                    env_id=i,
                    clock_ns=self.t * 50_000_000 + state.clock_error,
                    gripper=(-0.2, 0.2),
                    engine_done=False,
                    renderer="fixture",
                )
                for i in slots
            ]
            if state.fault:
                state.fault(self.t, infos, done)
            return [observation(self.t)] * len(slots), np.zeros(len(slots)), done, infos

    class Writer:
        def __init__(self, path, **kwargs):
            assert kwargs["fps"] == 30
            self.path = path
            self.count = 0
            state.writers[path] = self

        def append_data(self, pixels):
            assert pixels[0, 0, 0] == observation(0)["agentview_image"][-1, 0, 0]
            self.count += 1

        def close(self):
            with open(self.path, "xb") as handle:
                handle.write(b"fixture")

    monkeypatch.setitem(sys.modules, "imageio", SimpleNamespace(get_writer=Writer))
    monkeypatch.setitem(sys.modules, "libero.libero.envs", SimpleNamespace(SubprocVectorEnv=Vector))
    monkeypatch.setitem(
        sys.modules, "examples.libero.main", SimpleNamespace(_quat2axisangle=lambda q: np.zeros(3))
    )
    states = np.column_stack((np.zeros(20), np.arange(20)))
    monkeypatch.setattr(native, "_task", lambda *args: ("fixture", states, "Lift the cup"))
    monkeypatch.setattr(native, "policy_input", lambda frame, prompt: dict(frame, prompt=prompt))
    return state


def test_vector_stops_slots_independently_and_records_real_initial_observation(tmp_path, world):
    calls = []

    def infer(case, obs):
        calls.append((case["index"], obs["state"][0]))
        assert obs["prompt"] == "Lift the cup"
        return np.tile(np.arange(10, dtype=float)[:, None], (1, 7))

    rows = native.run_vector([item(i) for i in range(20)], infer, tmp_path, retain={"sample-6"})
    assert world.closed and world.calls[:2] == ["reset", 7]
    assert world.events == [("first-action", i) for i in range(20)]
    np.testing.assert_array_equal(world.initial[:, 1], np.arange(20))
    for step, (slots, commands) in enumerate(world.calls[2:]):
        assert slots == list(range(step, 20))
        assert np.all(commands == step % 5)
    assert calls == [
        (i, step + 5 if step else 0) for step in range(0, 20, 5) for i in range(step, 20)
    ]
    assert [row["steps"] for row in rows] == list(range(1, 21))
    assert all(row["success"] and row["score"] == 1.0 and row["reward"] == 0 for row in rows)
    for i, row in enumerate(rows):
        assert row["requests"] == i // 5 + 1
        assert row["native_seed"] == 7 + i
        assert row["frame_count"] == world.writers[str(tmp_path / f"sample-{i}.mp4")].count == i + 1
    raw = tmp_path / "sample-6.raw"
    assert list(tmp_path.glob("*.raw")) == [raw]
    with np.load(raw / "initial.npz", allow_pickle=False) as initial:
        assert initial["ns"] == 0 and initial["state"][0] == 0
        np.testing.assert_array_equal(initial["sim_state"], [0, 6])
    with np.load(raw / "arrays.npz", allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays["state"][:, 0], np.arange(5, 13))
        np.testing.assert_array_equal(arrays["ns"], np.arange(5, 13) * 50_000_000)
        np.testing.assert_array_equal(arrays["actions"][:, 0], [0, 1, 2, 3, 4, 0, 1])
    with np.load(raw / "frame-7.npz", allow_pickle=False) as last:
        assert set(last.files) == {"image", "wrist_image"}
        np.testing.assert_array_equal(last["image"], observation(12)["agentview_image"][::-1, ::-1])


def test_single_sample_uses_original_slot_seed_and_state(tmp_path, world):
    row = native.run(item(17), lambda obs: np.zeros((10, 7)), tmp_path)
    assert row["steps"] == 1 and row["native_seed"] == 24
    assert world.calls[:2] == ["reset", 24] and world.closed
    assert world.events == [("first-action", 17)]
    np.testing.assert_array_equal(world.initial, [[0, 17]])
    assert not list(tmp_path.glob("*.raw"))


@pytest.mark.parametrize(
    "chunk", [np.full((10, 7), np.nan), np.zeros((5, 7)), np.zeros((10, 7), int)]
)
def test_bad_action_chunk_closes_vector_and_recording(tmp_path, world, chunk):
    with pytest.raises(ValueError, match="action chunk"):
        native.run(item(0), lambda obs: chunk, tmp_path)
    assert world.closed and len(world.calls) == 2 and not world.events


def test_wrong_settling_interval_fails_before_inference(tmp_path, world):
    world.clock_error = 1
    with pytest.raises(ValueError, match="clock"):
        native.run(item(0), pytest.fail, tmp_path)
    assert world.closed


def test_unverified_initial_state_never_reaches_torch_load(tmp_path, monkeypatch):
    folder = tmp_path / "libero_goal"
    folder.mkdir()
    (folder / "task.bddl").write_text("fixture")
    (folder / "task.pruned_init").write_bytes(b"unverified")
    task = SimpleNamespace(
        language="Lift the cup",
        problem_folder="libero_goal",
        bddl_file="task.bddl",
        init_states_file="task.pruned_init",
    )
    suite = SimpleNamespace(get_task_names=lambda: ["task"], get_task=lambda i: task)
    benchmark = SimpleNamespace(get_benchmark_dict=lambda: {"libero_goal": lambda **_: suite})
    monkeypatch.setitem(
        sys.modules,
        "libero.libero",
        SimpleNamespace(benchmark=benchmark, get_libero_path=lambda _: str(tmp_path)),
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(load=pytest.fail))
    with pytest.raises(ValueError, match="modified"):
        native._task("libero_goal", "task")


def test_noncontiguous_slots_keep_their_own_action_chunks(tmp_path, world):
    world.finish = [7 if i % 3 == 0 else 1 if i % 3 == 1 else 2 for i in range(20)]

    def infer(case, obs):
        return np.full((10, 7), case["index"], dtype=np.float64)

    rows = native.run_vector([item(i) for i in range(20)], infer, tmp_path)
    assert [r["steps"] for r in rows] == world.finish
    for step, (slots, commands) in enumerate(world.calls[2:]):
        assert slots == [i for i, end in enumerate(world.finish) if end > step]
        np.testing.assert_array_equal(commands[:, 0], slots)


@pytest.mark.parametrize("at", [1, 5, 6, 8])
@pytest.mark.parametrize("change", ["wrong-slot", "missing", "bad-done", "engine"])
def test_vector_corruption_aborts_all_slots(tmp_path, world, at, change):
    def fault(tick, infos, done):
        if tick == at:
            if change == "wrong-slot":
                infos[0]["env_id"] = 19
            elif change == "missing":
                infos.pop()
            elif change == "bad-done":
                done[0] = "false"
            elif change == "engine":
                infos[0]["engine_done"] = True

    world.fault = fault
    infer = pytest.fail if at <= 5 else lambda *_: np.zeros((10, 7))
    with pytest.raises(ValueError, match="vector environment reply"):
        native.run_vector([item(i) for i in range(20)], infer, tmp_path)
    assert world.closed
    assert len(world.events) == (20 if at > 6 else 0)
    assert all((tmp_path / f"sample-{i}.mp4").exists() for i in range(len(world.writers)))


def test_simulator_chooses_spawn_before_loading_egl(monkeypatch):
    from workers.benchmarks.evaluate import engine

    current = []
    monkeypatch.setattr(
        native.multiprocessing,
        "get_start_method",
        lambda *, allow_none: current[-1] if current else None,
    )
    monkeypatch.setattr(native.multiprocessing, "set_start_method", current.append)
    assert engine("libero") is native
    assert engine("libero") is native
    assert current == ["spawn"]
    current[:] = ["fork"]
    with pytest.raises(RuntimeError, match="spawn"):
        engine("libero")
    assert current == ["fork"]
