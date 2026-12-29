"""Exercise local camera transfer and shutdown without simulator dependencies."""

import socket
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from workers.benchmarks import joint_episode as channel
from workers.common.session import canonical, send


@pytest.mark.parametrize("shape", [(240, 320, 3), (480, 640, 3)])
def test_three_rgb_views_cross_the_private_channel(shape):
    source = {k: np.full(shape, i, dtype=np.uint8) for i, k in enumerate(channel.CAMERAS, 1)}
    source.update(state=np.arange(14, dtype=np.float32), prompt="Pick up the hammer.")
    expected = np.linspace(-1, 2, 700).reshape(50, 14)

    def infer(obs):
        for key in ("state", *channel.CAMERAS):
            np.testing.assert_array_equal(obs[key], source[key])
        assert obs["prompt"] == source["prompt"]
        return expected

    parent, child = socket.socketpair()
    with ThreadPoolExecutor(max_workers=1) as pool, parent, child:
        parent.settimeout(3)
        child.settimeout(3)
        result = pool.submit(channel.handle, parent, infer, shape)
        np.testing.assert_array_equal(channel.actions(child, source), expected)
        send(child, canonical({"result": {"steps": 1}}))
        assert result.result() == {"steps": 1}


def test_malformed_state_cannot_reach_inference():
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(3)
        send(child, canonical({"prompt": "stack the blocks"}))
        send(child, np.arange(13, dtype=np.float32).tobytes())
        with pytest.raises(ValueError):
            channel.handle(parent, pytest.fail, (240, 320, 3))


def test_simulator_cannot_report_a_result_before_failed_shutdown(tmp_path, monkeypatch):
    from pathlib import Path

    # A trusted fixture emulates Kit's process-wide shutdown, including a bad exit
    # status after it has already sent the final report.
    monkeypatch.setenv("PYTHONPATH", str(Path(channel.__file__).resolve().parents[2]))
    (tmp_path / "sim.py").write_text(
        "import sys\n"
        "from workers.benchmarks.joint_episode import serve\n"
        "def simulate(case, infer, raw, directory, report):\n"
        "    report({'retained': raw is not None})\n"
        "    raise SystemExit(case['exit'])\n"
        "serve(int(sys.argv[1]), simulate)\n"
    )

    def run(exit_code, retain):
        case = dict(work_id="item", exit=exit_code)
        return channel.run_child(
            "sim", case, pytest.fail, tmp_path, retain, (480, 640, 3), tmp_path
        )

    assert run(0, True) == {"retained": True}
    assert run(0, False) == {"retained": False}
    with pytest.raises(RuntimeError, match="shutdown"):
        run(4, False)


@pytest.mark.parametrize(
    "header", [{"result": {}, "prompt": "go"}, {"result": []}, {"prompt": " "}, ["go"]]
)
def test_only_a_complete_message_can_finish_or_request_inference(header):
    parent, child = socket.socketpair()
    with parent, child:
        send(child, canonical(header))
        with pytest.raises(ValueError):
            channel.handle(parent, pytest.fail, (240, 320, 3))


def test_nonfinite_state_aborts_before_camera_or_policy_access():
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(1)
        send(child, canonical({"prompt": "move"}))
        send(child, np.full(14, np.nan, dtype="<f4").tobytes())
        with pytest.raises(ValueError, match="non-finite"):
            channel.handle(parent, pytest.fail, (240, 320, 3))


def test_partial_parent_reply_fails_instead_of_applying_actions():
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(1)
        send(parent, b"broken")
        obs = {k: np.zeros((2, 2, 3), dtype=np.uint8) for k in channel.CAMERAS}
        obs.update(state=np.arange(14, dtype=np.float32), prompt="move")
        with pytest.raises(ValueError):
            channel.actions(child, obs)
