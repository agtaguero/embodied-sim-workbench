from pathlib import Path

import pytest

from contracts.execution import Assignment

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def task():
    return Assignment.model_validate_json((FIXTURES / "task.json").read_bytes())


@pytest.fixture
def staged_evaluation(tmp_path, monkeypatch):
    """Synthetic files exercise installation without staging a real scene or model."""
    from hashlib import sha256

    from tools.evaluation import Installation, inventory, stage
    from workbench.benchmarks import evaluation

    monkeypatch.setattr(evaluation, "TOKENIZER", sha256(b"tiny").hexdigest())
    original = tmp_path / "prepared"
    config = tmp_path / "configuration"
    config.mkdir()
    records = {}

    def install(site, key="libero", seed=7, name="candidate"):
        base = original / name
        provider = base / key
        provider.mkdir(parents=True)
        (provider / "tiny.xml").write_bytes(b"scene")
        weights = base / "input" / key
        sub = {
            "robotwin": "RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999",
            "robodojo": f"seed-{seed}/59999",
        }.get(key, ".")
        checkpoint = weights / sub
        (checkpoint / "assets").mkdir(parents=True)
        (checkpoint / "assets" / "norm_stats.json").write_text("{}")
        (checkpoint / "params").write_text(name)
        tokenizer = base / "input/tokenizer"
        tokenizer.mkdir()
        (tokenizer / "paligemma_tokenizer.model").write_bytes(b"tiny")
        item = Installation(
            benchmark=key,
            directory=name,
            seed=seed,
            environment=inventory(provider).digest(),
            weights=inventory(weights.parent if key == "libero" else weights).digest(),
            minimum_mib=evaluation.ADAPTER[key][3],
            simulation=site.inputs.images["benchmark"],
        )
        return stage(site, records, original, config, item)

    return install, records, original
