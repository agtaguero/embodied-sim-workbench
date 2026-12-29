"""Offline adapter comparison in the policy image, using the selected upstream source file."""

import argparse
import importlib.util
import json
from hashlib import sha256
from pathlib import Path

import numpy as np

from workers.benchmarks import robocasa as simulator
from workers.policies import robocasa as policy


def original(path):
    # robocasa-benchmark/openpi 5a6beda9, src/openpi/policies/robocasa_policy.py
    if (
        sha256(path.read_bytes()).hexdigest()
        != "c3e781a803395a20541ed8af2197356bf9be23272250f5e6c72a256c1c3a542c"
    ):
        raise ValueError("unverified RoboCasa365 reference adapter")
    spec = importlib.util.spec_from_file_location("reference_policy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compare(reference, root, weights):
    from workers.policies.inputs import checkpoint, tokenizer

    model_root = checkpoint(root / "robocasa", ".", weights)
    tokenizer(root)
    from openpi import transforms
    from openpi.models.pi0_config import Pi0Config
    from openpi.shared import normalize
    from openpi.training.config import ModelTransformFactory
    from openpi_client import image_tools

    adapter = original(reference)
    cfg = Pi0Config(pi05=True, max_token_len=200)
    stats = normalize.load(model_root / "assets")
    encode, decode = policy.normalization(stats)
    prepare = transforms.compose(ModelTransformFactory()(cfg).inputs)
    before = adapter.RobocasaInputs(action_dim=32, model_type=cfg.model_type)
    after = adapter.RobocasaOutputs()
    rng = np.random.default_rng(7)
    views = {k: rng.integers(0, 256, (256, 256, 3), dtype=np.uint8) for k in simulator.CASA_CAMERAS}
    native = simulator.policy_input(rng.random(16, dtype=np.float32), views, "press start")
    for key, view in zip(("image", "right_image", "wrist_image"), views.values(), strict=True):
        expected = image_tools.convert_to_uint8(image_tools.resize_with_pad(view, 224, 224))
        np.testing.assert_array_equal(native["observation/" + key], expected)
    reference_input = transforms.Normalize(stats, use_quantiles=False)(before(native))
    actual = encode(native)
    np.testing.assert_array_equal(actual["state"], reference_input["state"])
    for key in reference_input["image"]:
        assert actual["image_mask"][key] == reference_input["image_mask"][key]
        np.testing.assert_array_equal(actual["image"][key], reference_input["image"][key])
    a, b = prepare(actual), prepare(reference_input)
    for key in ("tokenized_prompt", "tokenized_prompt_mask", "state"):
        np.testing.assert_array_equal(a[key], b[key])
    raw = dict(state=a["state"], actions=rng.normal(size=(50, 32)).astype(np.float32))
    expected = after(transforms.Unnormalize(stats, use_quantiles=False)(raw))
    np.testing.assert_array_equal(decode(raw)["actions"], expected["actions"])
    return dict(
        views=len(views),
        prompt=len(a["tokenized_prompt"]),
        state=len(a["state"]),
        commands=list(expected["actions"].shape),
        weights=weights,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("reference", type=Path)
    parser.add_argument("weights")
    parser.add_argument("--root", type=Path, default=Path("/inputs"))
    args = parser.parse_args()
    print(json.dumps(compare(args.reference, args.root, args.weights)))
