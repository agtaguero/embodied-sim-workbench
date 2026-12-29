"""Versioned M5 planning inputs. No simulator imports and no execution authority."""

from dataclasses import asdict, dataclass

from workbench.benchmarks.libero_tasks import (
    LIBERO_COMMIT,
    LIBERO_TASKS,
    OPENPI_COMMIT,
    OPENPI_LIMITS,
)
from workbench.benchmarks.task_limits import ROBOCASA, ROBODOJO, ROBOTWIN

# Content digests use contracts.api.Manifest. Candidates are not admissions.
LIBERO_WEIGHTS = "3dcff11ccf34a48b46e78aed51d62cb86d8513e9dcee783be38cd1ad3a034f3c"
DOJO_WEIGHTS = (
    "df0788c6f5f6660eb117c3b9ed2110ea56c638a3da7196ce465d767dcbda04aa",
    "f44c20bb6a3f7b18acd282e218eba9d5811a6dc498e7f07743cc43c5fc04a5bc",
    "1bebeadd62c84486778a695805180db592f9b470f1262a763aeb3cb99a8edc05",
)


@dataclass(frozen=True)
class Case:
    group: str
    task: str
    seed: int
    repetitions: int
    max_steps: int
    weights: str


def _dojo():
    for dimension, tasks in ROBODOJO.items():
        for task, limit in tasks:
            paired = dimension == "Generalization"
            for seed, weights in enumerate(DOJO_WEIGHTS):
                yield Case(dimension, task, seed, 25 if paired else 50, limit, weights)
                if paired:
                    yield Case(dimension, task + "_random", seed, 25, limit, weights)


def _protocol(source, policy, initialization, metric, blocker, cases):
    cases = list(cases)
    keys = {(case.group, case.task, case.seed) for case in cases}
    if (
        not cases
        or len(keys) != len(cases)
        or any(min(c.repetitions, c.max_steps) < 1 for c in cases)
    ):
        raise ValueError("empty, duplicate or invalid evaluation cases")
    return dict(
        source=source,
        policy=policy,
        initialization=initialization,
        metric=metric,
        pending=blocker,
        cases=[asdict(case) for case in cases],
        episodes=sum(c.repetitions for c in cases),
    )


def required_protocols():
    """One entry per benchmark. Never add example or probe repetitions to this set."""
    return {
        "LIBERO": _protocol(
            LIBERO_COMMIT,
            f"openpi@{OPENPI_COMMIT} pi05_libero",
            "order 0, native evaluate.py, states 0..19, 20 vector environments, "
            "five zero-action steps, default eval config, planning seed 7",
            "native done per environment, success rate by task and suite",
            "Check the vectorized policy bridge, memory and observation timing before full runs.",
            (
                Case(suite, name, 7, 20, 600, LIBERO_WEIGHTS)
                for suite, names in LIBERO_TASKS.items()
                for name in names
            ),
        ),
        "RoboTwin": _protocol(
            "11702113eb0ef07d57222e2de88770d020b925c5",
            "XPolicyLab@e17e8b0934d193374a1aa16d90c9f0c64ca46d2e Pi_05, ALOHA AgileX 29999 candidate",
            "native seed search from 100000, demo_clean seen and demo_randomized unseen",
            "100 trials per task and condition, report the two means separately",
            "Match the AgileX training config, cameras, joint order and normalization. "
            "The default ARX X5 59999 binding is incompatible.",
            (
                Case(
                    condition,
                    name,
                    0,
                    100,
                    limit,
                    "c2cc70e608ee8f4c2df5db0f4e272225dfc6939dddd0238d0455f9cea674b683",
                )
                for condition in ("demo_clean", "demo_randomized")
                for name, limit in ROBOTWIN
            ),
        ),
        "RoboCasa365": _protocol(
            "8471065f52d088a0070d310c0d6ed599d099089e",
            "openpi@5a6beda9ff99da30b4e1b59320f6a32971d7c397 pi05_pretrain_human300 75000 candidate",
            "pretrain scenes, seeded resets with native per-task horizons",
            "binary success per rollout, per task and by task set",
            "Check three camera streams, state, action mapping, normalization and runtime versions.",
            (
                Case(
                    group,
                    name,
                    7,
                    50,
                    limit,
                    "024864447ac584d4aea46bca16839572a1ccd87c3e8a0122632819dd5625f8e1",
                )
                for group, tasks in ROBOCASA.items()
                for name, limit in tasks
            ),
        ),
        "RoboDojo": _protocol(
            "90cdf710580e4fa6585961dbec0fdb881050fd2b",
            "XPolicyLab@ef2cc0de8604a901b9491cf166bb9e1f26d72e0b Pi_05 ARX X5 59999 seeds 0..2",
            "numeric layout order per seed, EVAL_NUM=native, paired base/random variants",
            "pair 25+25 or use 50 per seed, summarize success and score by capability",
            "Resolve layout revision, verify Isaac Sim and each seed-specific weight binding.",
            _dojo(),
        ),
    }


def example():
    return _protocol(
        OPENPI_COMMIT,
        "pi05_libero",
        "OpenPI example, 10 settling steps, one environment, states 0..49",
        "example success rates only",
        "Outside the required M5 scope.",
        (
            Case(suite, name, 7, 50, OPENPI_LIMITS[suite], LIBERO_WEIGHTS)
            for suite, names in LIBERO_TASKS.items()
            for name in names
        ),
    )
