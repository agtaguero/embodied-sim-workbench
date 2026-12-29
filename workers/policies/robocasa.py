"""Inference transforms for robocasa-benchmark/openpi 5a6beda9, pi05_pretrain_human300."""

import os
from pathlib import Path

import numpy as np

from workers.common.session import event


def policy_input(obs):
    state = obs["observation/state"]
    if state.shape != (16,) or state.dtype != np.float32 or not np.isfinite(state).all():
        raise ValueError("invalid RoboCasa365 input state")
    images = {
        "base_0_rgb": obs["observation/image"],
        "left_wrist_0_rgb": obs["observation/wrist_image"],
        # This is the right external view despite OpenPI's canonical slot name.
        "right_wrist_0_rgb": obs["observation/right_image"],
    }
    for image in images.values():
        if image.shape != (224, 224, 3) or image.dtype != np.uint8:
            raise ValueError("invalid RoboCasa365 policy image")
    if not isinstance(obs["prompt"], str) or not obs["prompt"].strip():
        raise ValueError("missing RoboCasa365 instruction")
    return dict(
        state=np.pad(state, (0, 16)),
        image=images,
        image_mask=dict.fromkeys(images, np.True_),
        prompt=obs["prompt"],
    )


def normalization(stats):
    """This checkpoint uses 32-dimensional moments, with state padding before normalization."""
    from openpi import transforms

    for key in ("state", "actions"):
        pair = stats[key]
        if (
            any(v.shape != (32,) or not np.isfinite(v).all() for v in (pair.mean, pair.std))
            or (pair.std < 0).any()
        ):
            raise ValueError("invalid RoboCasa365 normalization statistics")
    normalize = transforms.Normalize(stats, use_quantiles=False)
    unnormalize = transforms.Unnormalize(stats, use_quantiles=False)

    def encode(obs):
        values = policy_input(obs)
        state = stats["state"]
        expected = (values["state"] - state.mean) / (state.std + 1e-6)
        result = normalize(values)
        np.testing.assert_allclose(result["state"], expected, rtol=1e-5, atol=1e-5)
        return result

    def decode(output):
        raw = np.asarray(output["actions"])
        if raw.shape != (50, 32) or not np.isfinite(raw).all():
            raise ValueError("invalid RoboCasa365 model output")
        actions = stats["actions"]
        expected = raw[:, :12] * (actions.std[:12] + 1e-6) + actions.mean[:12]
        result = unnormalize(output)["actions"][:, :12]
        if not np.isfinite(result).all():
            raise ValueError("non-finite RoboCasa365 controls")
        np.testing.assert_allclose(result, expected, rtol=1e-5, atol=1e-5)
        return {"actions": result}

    return encode, decode


def load(case):
    from workers.policies.inputs import checkpoint, tokenizer

    root = Path(os.environ.get("ROBOCASA_INPUTS", "/inputs"))
    model_root = checkpoint(root / "robocasa", ".", case["weights"])
    tokenizer(root)

    import jax
    import jax.numpy as jnp
    from openpi.models import model, pi0_config
    from openpi.policies.policy import Policy
    from openpi.shared import normalize
    from openpi.training.config import ModelTransformFactory

    cfg = pi0_config.Pi0Config(pi05=True, max_token_len=200)
    if (
        jax.__version__ != "0.5.3"
        or len(jax.devices("gpu")) != 1
        or not cfg.discrete_state_input
        or cfg.action_horizon != 50
        or cfg.action_dim != 32
        or str(cfg.dtype) != "bfloat16"
        or os.environ["XLA_PYTHON_CLIENT_MEM_FRACTION"] != "0.4"
        or os.environ["XLA_PYTHON_CLIENT_PREALLOCATE"] != "true"
        or os.environ["XLA_FLAGS"] != "--xla_gpu_autotune_level=0"
    ):
        raise RuntimeError("unverified RoboCasa365 inference configuration")
    # The shared OpenPI defaults would apply quantiles. Build the upstream inference
    # chain explicitly without the fork's training data discovery or a second runtime.
    encode, decode = normalization(normalize.load(model_root / "assets"))
    pipeline = ModelTransformFactory()(cfg)
    policy = Policy(
        cfg.load(model.restore_params(model_root / "params", dtype=jnp.bfloat16)),
        transforms=[encode, *pipeline.inputs],
        output_transforms=[*pipeline.outputs, decode],
    )
    event("loaded", jax=jax.__version__, precision=str(cfg.dtype), seed=case["seed"])

    def infer(obs, *, noise=None):
        return policy.infer(obs, noise=noise)["actions"]

    return infer
