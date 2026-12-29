"""Offline checks for the standalone LIBERO role. No learned policy runs here.

Use 'inputs' to verify all 40 task definitions and the 20 requested states per
task. 'probe' exercises one simulator with zero commands, including video and
raw readback. A software renderer is development evidence only.
"""

import argparse
from pathlib import Path

import numpy as np

from workbench.benchmarks.libero_tasks import LIBERO_TASKS
from workers.benchmarks import libero_eval as native
from workers.common.session import canonical, digest


def inputs():
    from libero.libero import benchmark

    sizes = {}
    for group, names in LIBERO_TASKS.items():
        suite = benchmark.get_benchmark_dict()[group](task_order_index=0)
        assert tuple(suite.get_task_names()) == names and len(names) == 10
        for i, name in enumerate(names):
            bddl, states, prompt = native._task(group, name)
            assert str(bddl) == suite.get_task_bddl_file_path(i)
            assert prompt and prompt == suite.get_task(i).language
            original = suite.get_task_init_states(i)
            np.testing.assert_array_equal(states[:20], original[np.arange(20) % len(original)])
            sizes[group + "/" + name] = list(states.shape)
    assert len(sizes) == 40
    print(
        canonical(
            dict(tasks=len(sizes), verified_initial_states=20 * len(sizes), shapes=sizes)
        ).decode()
    )


def probe(directory, index):
    import imageio

    directory.mkdir(exist_ok=False)
    case = dict(
        group="libero_spatial",
        task=LIBERO_TASKS["libero_spatial"][0],
        work_id="probe",
        seed=7,
        index=index,
        max_steps=600,
        weights="zero-command-probe",
    )
    observed = []

    def infer(obs):
        assert obs["observation/state"].shape == (8,)
        for key in ("observation/image", "observation/wrist_image"):
            assert obs[key].shape == (224, 224, 3) and obs[key].dtype == np.uint8
        if len(observed) < 2:
            observed.append(obs)
        return np.zeros((10, 7), dtype=np.float64)

    result = native.run(case, infer, directory, retain=True)
    raw = directory / "probe.raw"
    n = result["steps"]
    assert result["requests"] == (n + 4) // 5
    assert result["frame_count"] == n and result["observation_count"] == n + 1
    with np.load(raw / "arrays.npz", allow_pickle=False) as arrays:
        state, actions, ns = arrays["state"], arrays["actions"], arrays["ns"]
        assert state.shape == (n + 1, 8) and actions.shape == (n, 7)
        assert not actions.any() and np.isfinite(state).all()
        np.testing.assert_array_equal(np.diff(ns), np.full(n, 50_000_000))
    with np.load(raw / "initial.npz", allow_pickle=False) as initial:
        assert initial["ns"] + 250_000_000 == ns[0]
        assert digest(initial["sim_state"].tobytes()) == result["initial_sha256"]
        expected = native.policy_input(initial, result["instruction"])
        for key, value in observed[0].items():
            np.testing.assert_array_equal(value, expected[key])
    if len(observed) > 1:
        np.testing.assert_array_equal(observed[1]["observation/state"], state[5])
    with imageio.get_reader(str(directory / "probe.mp4")) as video:
        assert video.get_meta_data()["fps"] == 30
        assert video.count_frames() == n
        for i in range(n + 1):
            with np.load(raw / f"frame-{i}.npz", allow_pickle=False) as frame:
                assert set(frame.files) == {"image", "wrist_image"}
                for key in frame.files:
                    assert frame[key].shape == (128, 128, 3) and frame[key].dtype == np.uint8
                if i:
                    # OpenPI input rotates both axes. Native video flips only the rows.
                    rgb = video.get_next_data()
                    assert np.mean(np.abs(rgb.astype(np.int16) - frame["image"][:, ::-1])) < 25
    result["probe"] = "zero-command"
    (directory / "probe.json").write_bytes(canonical(result))
    print(canonical(result).decode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("inputs")
    check = modes.add_parser("probe")
    check.add_argument("directory", type=Path)
    check.add_argument("--index", type=int, default=0, choices=range(20))
    args = parser.parse_args()
    if args.mode == "inputs":
        inputs()
    else:
        native.configure_processes()
        probe(args.directory, args.index)
