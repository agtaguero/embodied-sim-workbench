"""XPolicyLab Pi_05 inference for the two 6+1 dual-arm joint profiles."""

import os
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np

from workers.common.session import event


def checkpoint(root, relative, weights):
    from contracts.api import Manifest
    from contracts.artifacts import Member

    path = root / relative
    names = sorted(str(p.relative_to(root)) for p in path.rglob("*") if p.is_file())
    if not names:
        raise ValueError("missing XPolicyLab checkpoint")
    manifest = Manifest(members=tuple(Member.measure(root, name) for name in names))
    if manifest.digest() != weights:
        raise ValueError("checkpoint differs from the selected XPolicyLab weights")
    return path


def policy_input(obs, image_shape):
    images = {}
    for key in ("cam_high", "cam_left_wrist", "cam_right_wrist"):
        image = obs[key]
        if image.dtype != np.uint8 or image.shape != image_shape:
            raise ValueError("invalid dual-arm RGB frame")
        images[key] = image.transpose(2, 0, 1)
    state = obs["state"]
    if (
        state.shape != (14,)
        or state.dtype != np.float32
        or not np.isfinite(state).all()
    ):
        raise ValueError("invalid dual-arm joint state")
    prompt = obs["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("missing dual-arm instruction")
    return {"images": images, "state": state, "prompt": prompt}


def checked_output(transform, stats):
    """Verify OpenPI's quantile and relative-joint transforms before applying dual-arm commands."""

    def bounds(key):
        lo, hi = (np.asarray(getattr(stats[key], q)) for q in ("q01", "q99"))
        if (
            any(x.shape != (14,) or not np.isfinite(x).all() for x in (lo, hi))
            or (lo > hi).any()
        ):
            raise ValueError("invalid dual-arm quantile statistics")
        return lo, hi - lo + 1e-6

    minimum, scale = bounds("actions")
    offset, span = bounds("state")

    def checked(output):
        raw = np.asarray(output["actions"], dtype=np.float32)
        state = np.asarray(output["state"], dtype=np.float32)
        if (
            raw.shape != (50, 32)
            or state.shape != (32,)
            or not np.isfinite(raw).all()
            or not np.isfinite(state).all()
        ):
            raise ValueError("invalid dual-arm model output")
        # The two gripper coordinates are absolute. The other 12 coordinates
        # are offsets from the state at the start of the entire action chunk.
        start = (state[:14] + 1) / 2 * span + offset
        start[[6, 13]] = 0
        expected = (raw[:, :14] + 1) / 2 * scale + minimum + start
        result = transform(output)
        actions = result["actions"]
        if actions.shape != (50, 14) or not np.isfinite(actions).all():
            raise ValueError("invalid dual-arm action chunk")
        np.testing.assert_allclose(actions, expected, rtol=1e-5, atol=1e-5)
        return result

    return checked


def load_joint(case, root, relative, dataset, asset, image_shape):
    model_root = checkpoint(root, relative, case["weights"])
    cache = Path(os.environ["OPENPI_DATA_HOME"]) / "big_vision"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        root.parent / "tokenizer/paligemma_tokenizer.model",
        cache / "paligemma_tokenizer.model",
    )

    import jax
    from openpi.policies import policy_config
    from openpi.shared import normalize
    from openpi.training import config

    # The pinned XPolicyLab adapter uses the same Pi0Config(pi05=True)
    # as OpenPI pi05_aloha. Neither profile applies the Trossen gripper conversion.
    original = config.get_config("pi05_aloha")
    if (
        jax.__version__ != "0.5.3"
        or len(jax.devices("gpu")) != 1
        or not original.model.pi05
        or original.model.action_horizon != 50
        or original.model.action_dim != 32
        or original.model.max_token_len != 200
        or str(original.model.dtype) != "bfloat16"
        or os.environ["XLA_PYTHON_CLIENT_MEM_FRACTION"] != "0.4"
        or os.environ["XLA_PYTHON_CLIENT_PREALLOCATE"] != "true"
        or os.environ["XLA_FLAGS"] != "--xla_gpu_autotune_level=0"
    ):
        raise RuntimeError("unverified dual-arm inference configuration")
    assets = config.AssetsConfig(assets_dir=str(model_root / "assets"), asset_id=asset)
    data = config.LeRobotAlohaDataConfig(
        repo_id=dataset,
        assets=assets,
        adapt_to_pi=False,
        use_delta_joint_actions=True,
    )
    cfg = replace(original, data=data, seed=case["seed"], policy_metadata={})
    stats = normalize.load(model_root / "assets" / assets.asset_id)
    policy = policy_config.create_trained_policy(cfg, str(model_root), norm_stats=stats)
    policy._output_transform = checked_output(policy._output_transform, stats)
    event(
        "loaded", jax=jax.__version__, precision=str(cfg.model.dtype), seed=case["seed"]
    )

    def infer(obs, *, noise=None):
        return policy.infer(policy_input(obs, image_shape), noise=noise)["actions"]

    return infer
