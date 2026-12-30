"""Offline contract checks for the shared XPolicyLab Pi_05 worker."""

from types import SimpleNamespace

import numpy as np
import pytest

from contracts.api import Manifest
from contracts.artifacts import Member
from workers.policies import robodojo, robotwin
from workers.policies.inputs import checkpoint, tokenizer
from workers.policies.xpolicylab import checked_output, policy_input


@pytest.mark.parametrize("module,seed", [(robodojo, 3), (robodojo, False), (robotwin, 1)])
def test_seed_must_select_a_released_checkpoint(module, seed):
    with pytest.raises(ValueError, match="seed"):
        module.load({"seed": seed})


@pytest.mark.parametrize(
    "module,seed,step,asset,shape",
    [
        (
            robotwin,
            0,
            "RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999",
            "RoboTwin_lerobot_v30",
            (240, 320, 3),
        ),
        (robodojo, 2, "seed-2/59999", "arx_x5_sim", (480, 640, 3)),
    ],
)
def test_profile_selects_robot_specific_assets(monkeypatch, module, seed, step, asset, shape):
    def capture(*args, memory_fraction):
        assert memory_fraction == ("0.36" if module is robodojo else "0.4")
        return args

    monkeypatch.setattr(module, "load_joint", capture)
    case, _, path, _, asset_id, image_shape = module.load({"seed": seed})
    assert (case["seed"], path, asset_id, image_shape) == (seed, step, asset, shape)


@pytest.mark.parametrize(
    "module,fraction,preallocate,flags",
    [
        (robodojo, "0.4", "true", "--xla_gpu_autotune_level=0"),
        (robotwin, "0.36", "true", "--xla_gpu_autotune_level=0"),
        (robodojo, "0.36", "false", "--xla_gpu_autotune_level=0"),
        (robodojo, "0.36", "true", "--xla_gpu_autotune_level=1"),
        (robodojo, None, "true", "--xla_gpu_autotune_level=0"),
    ],
)
def test_reject_runtime_drift_before_checkpoint_or_gpu(
    module, fraction, preallocate, flags, monkeypatch
):
    key = "XLA_PYTHON_CLIENT_MEM_FRACTION"
    if fraction is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, fraction)
    monkeypatch.setenv("XLA_PYTHON_CLIENT_PREALLOCATE", preallocate)
    monkeypatch.setenv("XLA_FLAGS", flags)
    with pytest.raises(RuntimeError, match="unverified dual-arm"):
        module.load({"seed": 0})


def test_checkpoint_digest_binds_path_and_content(tmp_path):
    path = "seed-1/59999"
    model = tmp_path / path
    model.mkdir(parents=True)
    (model / "params").write_bytes(b"xyz")
    member = Member.measure(tmp_path, path + "/params")
    weights = Manifest(members=(member,)).digest()
    assert checkpoint(tmp_path, path, weights) == model
    (model / "params").write_bytes(b"abc")
    with pytest.raises(ValueError, match="checkpoint"):
        checkpoint(tmp_path, path, weights)
    (model / "shadow").symlink_to(model / "params")
    with pytest.raises(ValueError, match="symlink"):
        checkpoint(tmp_path, path, weights)


def test_whole_checkpoint_and_offline_tokenizer(tmp_path, monkeypatch):
    root = tmp_path / "inputs"
    model = root / "robocasa"
    model.mkdir(parents=True)
    (model / "params").write_bytes(b"model")
    weights = Manifest(members=(Member.measure(model, "params"),)).digest()
    assert checkpoint(model, ".", weights) == model
    with pytest.raises(ValueError, match="relative"):
        checkpoint(root, "../inputs/robocasa", weights)
    cache = tmp_path / "cache"
    monkeypatch.setenv("OPENPI_DATA_HOME", str(cache))
    source = root / "tokenizer/paligemma_tokenizer.model"
    source.parent.mkdir()
    with pytest.raises(ValueError, match="tokenizer"):
        tokenizer(root)
    source.write_bytes(b"tokenizer")
    tokenizer(root)
    assert (cache / "big_vision" / source.name).read_bytes() == source.read_bytes()


def test_joint_profile_preserves_three_rgb_views_and_state():
    shape = (240, 320, 3)
    names = ("cam_high", "cam_left_wrist", "cam_right_wrist")
    obs = {key: np.full(shape, i + 1, dtype=np.uint8) for i, key in enumerate(names)}
    obs.update(prompt="move", state=np.arange(14, dtype=np.float32))
    obs["cam_high"][4, 3] = [4, 5, 6]
    data = policy_input(obs, shape)
    assert data["prompt"] == "move"
    np.testing.assert_array_equal(data["state"], obs["state"])
    for key in names:
        np.testing.assert_array_equal(data["images"][key], obs[key].transpose(2, 0, 1))
    with pytest.raises(ValueError, match="RGB"):
        policy_input(obs, (480, 640, 3))
    with pytest.raises(ValueError, match="instruction"):
        policy_input(dict(obs, prompt=" "), shape)
    obs["state"][1] = np.nan
    with pytest.raises(ValueError, match="state"):
        policy_input(obs, shape)


def test_check_openpi_delta_mask_preserves_absolute_grippers():
    stats = {
        "state": SimpleNamespace(q01=np.zeros(14), q99=np.full(14, 2.0)),
        "actions": SimpleNamespace(q01=np.zeros(14), q99=np.ones(14)),
    }
    tensors = {"actions": np.zeros((50, 32)), "state": np.zeros(32)}
    actions = np.full((50, 14), 1.500001)
    actions[:, [6, 13]] = 0.5000005
    verify = checked_output(lambda _: {"actions": actions}, stats)
    verify(tensors)
    actions[-1, 13] += 1.0
    with pytest.raises(AssertionError):
        verify(tensors)
    tensors["actions"][1, 5] = np.inf
    with pytest.raises(ValueError, match="model output"):
        verify(tensors)
    stats["state"].q01[0] = 3
    with pytest.raises(ValueError, match="quantile"):
        checked_output(lambda _: {}, stats)
