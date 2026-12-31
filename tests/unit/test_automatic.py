"""Failure injection at the boundaries of a single trusted delivery invocation."""

import json
import time

import pytest

from tools.delivery import automatic
from tools.delivery.build import scope
from tools.delivery.transaction import obsolete_control
from workbench.storage.capacity import Full, identity, load, save


def tool(i):
    return "registry/ops@sha256:" + str(i) * 64


class Harness:
    def __init__(self, tmp_path, monkeypatch):
        self.history = []
        self.status = None
        self.events = []
        self.actions = {}
        self.rev = "1" * 40
        self.ancestors = set()
        self.v = 1
        state = tmp_path / "state"
        state.mkdir(mode=0o700)
        self.config = dict(
            site="example",
            registry={},
            records=str(tmp_path / "records"),
            capacity=dict(
                root=str(state),
                volumes={
                    "work": dict(
                        path=str(tmp_path),
                        identity=identity(tmp_path),
                        reserve=0,
                        runtime=0,
                        eviction=0,
                    )
                },
                build={"work": 1024},
                verify={"work": 2048},
                release={"work": 512},
            ),
            work=str(tmp_path),
            bases={"web": "pinned"},
            runtime={"generation": 1},
            checks={name: [name] for name in ("software", "browser", "render")},
            maintenance={
                name: [name] for name in ("closed", "open", "rollback", "idle", "migrate")
            },
            references=["references"],
            tool_check=["tool_check"],
        )
        self.path = tmp_path / "private.json"
        self.write_config()
        self.controller = automatic.Delivery(self.path)
        self.controller.store.initialize(tool=tool(1))
        self.controller.ledger.initialize()
        self.store = self.controller.store
        self.controller.registry = self
        monkeypatch.setenv("WB_TOOL_IMAGE", tool(1))
        for name, value in dict(
            git=self.git,
            repository=lambda: [1, 10],
            export=lambda *args: None,
            settings=lambda cfg, tree: dict(runtime=cfg["runtime"], services={}),
            build=self.build,
            verify_inputs=lambda *args: None,
            Helm=lambda cfg, tree: self,
            run_check=self.check,
        ).items():
            monkeypatch.setattr(automatic, name, value)

    def write_config(self):
        self.path.write_text(json.dumps(self.config))

    @property
    def state(self):
        return load(self.store.pointer)

    def authorize(self):
        self.controller.authorize(self.rev, self.state["active"] or "none", int(time.time()) + 120)

    def main(self, i):
        self.ancestors.add(self.rev)
        self.rev = str(i) * 40

    def git(self, *args):
        if args[0] == "rev-parse":
            return self.rev.encode()
        assert args[:2] == ("merge-base", "--is-ancestor")
        if args[2] not in self.ancestors:
            raise RuntimeError("not a descendant")

    def event(self, name):
        self.events.append(name)
        action = self.actions.pop(name, None)
        if isinstance(action, Exception):
            raise action
        if action:
            action()

    def build(self, tree, rev, config, store, previous, registry):
        self.event("build")
        return {
            role: store.record(
                "BuildResult",
                dict(image=f"registry/{role}@sha256:" + str(self.v) * 64, target=role, config="id"),
            )
            for role in config["bases"]
        }

    def check(self, argv, images, target, *, context=None):
        self.event(argv[0])
        return dict(
            passed=True,
            evidence="isolated",
            images=[],
            tested=target,
            delivery=True,
            recovery=True,
            interruption=True,
            fallback=True,
        )

    def inspect(self, *args):
        self.event("inspect")

    def promote(self, row, previous):
        self.event("copy")
        return row["image"]

    def observed(self):
        return (*self.live(), self.status)

    def live(self):
        return (len(self.history), self.history[-1]) if self.history else (None, None)

    def apply(self, values):
        self.history.append(values)
        self.status = "deployed"
        self.event("apply")

    def verify(self, values):
        if self.status != "deployed" or self.history[-1] != values:
            raise RuntimeError("site drift")
        self.event("probe")
        return len(self.history), dict(passed=True, evidence="isolated")

    def rollback(self, version):
        self.history.append(self.history[version - 1])
        self.status = "deployed"
        self.event("undo")

    def reconcile(self, decision="resume"):
        return self.controller.reconcile(self.state["delivery"]["operation"], decision)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


@pytest.mark.parametrize("previous_release", [False, True])
def test_fast_forward_requires_fresh_authorization_before_export(
    lab, monkeypatch, previous_release
):
    lab.authorize()
    if previous_release:
        assert lab.controller.auto()["status"] == "released"
    previous = lab.state
    events = lab.events.copy()
    exported = []
    monkeypatch.setattr(automatic, "export", lambda source, tree: exported.append(source))
    lab.main(2)
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()
    assert exported == []
    assert lab.state == previous and lab.events == events
    assert not load(lab.controller.ledger.path)["operations"]
    lab.authorize()
    lab.v = 2
    assert lab.controller.auto()["status"] == "released"
    assert exported == [lab.rev]


def test_authorized_fast_forward_only_and_no_repeated_apply(lab, monkeypatch):
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()
    with pytest.raises(ValueError, match="deadline"):
        lab.controller.authorize(lab.rev, "none", 1)
    lab.authorize()
    with lab.store.invocation():
        assert lab.controller.auto() == {"status": "busy"}
    seed = lab.controller.auto()
    assert seed["status"] == "released"
    assert lab.state["rollback"] is None
    assert lab.controller.auto()["status"] == "unchanged"
    assert lab.events.count("build") == 1
    lab.main(2)
    lab.authorize()
    assert lab.controller.auto()["status"] == "unchanged"
    assert lab.events.count("copy") == 1
    lab.rev = "3" * 40
    with pytest.raises(RuntimeError, match="descendant"):
        lab.authorize()
    lab.rev = "2" * 40
    monkeypatch.setenv("WB_TOOL_IMAGE", tool(2))
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()
    assert lab.state["delivery"] is None


def test_authorization_cannot_overtake_manual_work_or_follow_a_different_mirror(lab, monkeypatch):
    with lab.store.invocation(), pytest.raises(RuntimeError, match="still active"):
        lab.authorize()
    assert "automation" not in lab.state
    lab.authorize()
    monkeypatch.setattr(automatic, "repository", lambda: [1, 11])
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()
    assert lab.state.get("delivery") is None and not lab.events


def test_authorization_rejects_an_unknown_active_source(lab):
    lab.authorize()
    current = lab.controller.auto()["active"]
    row = lab.store.read("Release", current)
    del row["source"]
    state = lab.state
    state["active"] = lab.store.record("Release", row)
    save(lab.store.pointer, state)
    with pytest.raises(ValueError, match="source commit"):
        lab.authorize()


@pytest.mark.parametrize("step", ["build", "software", "copy", "closed"])
def test_stale_or_incomplete_operation_retains_budget_until_withdrawal(lab, step):
    lab.authorize()
    lab.actions[step] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    assert lab.state["active"] is None
    with pytest.raises(RuntimeError):
        lab.controller.auto()
    with pytest.raises(RuntimeError, match="wrong"):
        lab.controller.reconcile("different", "withdraw")
    lab.actions["idle"] = RuntimeError("unknown GPU release")
    with pytest.raises(RuntimeError, match="GPU"):
        lab.reconcile("withdraw")
    assert load(lab.controller.ledger.path)["operations"]
    assert lab.reconcile("withdraw")["status"] == "withdrawn"
    assert not load(lab.controller.ledger.path)["operations"]
    assert lab.state["automation"]["paused"]
    assert "apply" not in lab.events and "open" not in lab.events


@pytest.mark.parametrize("step", ["software", "copy"])
def test_head_advances_during_qualification_or_promotion(lab, step):
    lab.authorize()
    lab.actions[step] = lambda: lab.main(2)
    with pytest.raises(ValueError, match="main"):
        lab.controller.auto()
    assert "apply" not in lab.events
    lab.reconcile("withdraw")
    lab.authorize()
    lab.controller.auto()
    assert lab.state["automation"]["head"] == lab.rev


def test_configuration_is_checked_again_after_copy(lab):
    lab.authorize()
    lab.config["runtime"]["generation"] = 2
    lab.actions["copy"] = lab.write_config
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()
    assert "closed" not in lab.events


@pytest.mark.parametrize("step", ["apply", "open"])
def test_confirm_lost_helm_response_or_resume_confirmed_cleanup(lab, step):
    lab.authorize()
    lab.actions[step] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    assert bool(lab.state["active"]) == (step == "open")
    assert lab.reconcile()["status"] == "released"
    assert lab.controller.auto()["status"] == "unchanged"
    assert lab.events.count("apply") == 1 and "undo" not in lab.events


def test_first_install_cannot_confirm_with_an_expired_permit(lab):
    lab.authorize()
    lab.actions["apply"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    state = lab.state
    state["automation"]["until"] = 1
    save(lab.store.pointer, state)
    lab.events.clear()
    with pytest.raises(RuntimeError, match="authorized"):
        lab.reconcile()
    assert state == lab.state and not {"apply", "probe", "open"}.intersection(lab.events)


def test_recheck_failed_install_without_replaying_ambiguous_apply(lab):
    lab.authorize()
    lab.actions["apply"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    lab.status = "pending-install"
    with pytest.raises(RuntimeError, match="inspect"):
        lab.reconcile("retry-install")
    assert lab.events.count("apply") == 1
    lab.status = "failed"
    lab.reconcile("retry-install")
    assert lab.events.count("apply") == 2
    assert lab.state["active"] and lab.state["rollback"] is None


def test_interrupted_rollback_returns_to_preupgrade_version_and_pauses(lab):
    lab.authorize()
    first = lab.controller.auto()
    lab.main(2)
    lab.authorize()
    lab.v = 2
    lab.controller.auto()
    lab.main(3)
    lab.authorize()
    lab.v = 3
    lab.actions.update(probe=RuntimeError("failed smoke"), undo=InterruptedError())
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    assert lab.state["pending"]["phase"] == "rollback"
    lab.reconcile()
    assert lab.state["automation"]["paused"] is True
    assert lab.state["rollback"] == first["active"]
    assert lab.history[-1] == lab.history[1] and lab.events.count("undo") == 1
    with pytest.raises(RuntimeError, match="authorized"):
        lab.controller.auto()


def test_switch_uses_confirmed_tool_and_can_restore_predecessor(lab, monkeypatch):
    lab.authorize()
    lab.controller.auto()
    monkeypatch.setenv("WB_TOOL_IMAGE", tool(2))
    with pytest.raises(ValueError, match="active tool"):
        automatic.select_tool(lab.store, lab.config, tool(2))
    monkeypatch.setenv("WB_TOOL_IMAGE", tool(1))
    lab.actions["tool_check"] = RuntimeError("incompatible")
    with pytest.raises(RuntimeError, match="incompatible"):
        automatic.select_tool(lab.store, lab.config, tool(2))
    assert lab.state["tools"]["current"] == tool(1)
    automatic.select_tool(lab.store, lab.config, tool(2))
    assert lab.state["automation"]["paused"]
    automatic.select_tool(lab.store, lab.config, tool(1), takeover=True)
    assert lab.state["tools"]["current"] == tool(1)
    assert lab.state["tools"]["previous"] is None


def test_site_and_recovery_locks_do_not_confuse_snapshots_with_reclamation(lab):
    with lab.store.exclusive(), pytest.raises(BlockingIOError), lab.store.exclusive():
        pass
    (lab.store.root / "recovery.json").touch()
    with pytest.raises(RuntimeError, match="recovery"), lab.store.exclusive(reclaim=True):
        pass
    with lab.store.exclusive() as state:
        assert state["pending"] is None


def test_timeout_rechecks_the_prior_application_and_withdraws_only_this_drain(lab, monkeypatch):
    lab.authorize()
    existing = lab.controller.auto()
    lab.main(2)
    lab.authorize()
    lab.v = 2

    def defer(argv, *args, **kwargs):
        if argv == ["closed"]:
            return dict(passed=False, deferred=True, evidence="unexpired grants")
        return lab.check(argv, *args, **kwargs)

    monkeypatch.setattr(automatic, "run_check", defer)
    result = lab.controller.auto()
    assert result["status"] == "withdrawn" and result["active"] == existing["active"]
    assert lab.events[-3:] == ["rollback", "probe", "open"]
    assert lab.state["automation"]["paused"] and not lab.state["delivery"]
    assert len(lab.history) == 1


def test_helm_client_error_after_deployment_requires_live_confirmation(lab):
    import subprocess

    lab.authorize()
    lab.actions["apply"] = subprocess.CalledProcessError(1, ["helm"])
    assert lab.controller.auto()["status"] == "released"
    assert lab.events[-2:] == ["probe", "open"]
    assert lab.events.count("apply") == 1


def test_cleanup_failure_preserves_confirmation_and_never_replays_deployment(lab, monkeypatch):
    lab.authorize()
    original = lab.controller.ledger.release

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise InterruptedError

    monkeypatch.setattr(lab.controller.ledger, "release", interrupt)
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    assert lab.state["delivery"]["phase"] == "cleanup" and lab.state["active"]
    monkeypatch.setattr(lab.controller.ledger, "release", original)
    assert lab.reconcile()["status"] == "released"
    assert lab.events.count("apply") == 1 and lab.events.count("open") == 1


@pytest.mark.parametrize("unsafe", [{}, {"work": 0}, {"work": -1}, {"work": True}])
def test_larger_build_budget_cannot_hide_an_invalid_release_budget(lab, unsafe):
    lab.controller.config["capacity"]["release"] = unsafe
    lab.path.write_text(json.dumps(lab.controller.config))
    lab.authorize()
    with pytest.raises(ValueError):
        lab.controller.auto()
    assert not lab.state.get("delivery") and not lab.events


def test_other_large_operation_defers_only_the_initial_reservation(lab):
    ledger = lab.controller.ledger
    ledger.reserve("backup", {"work": 123}, large=True)
    lab.authorize()
    with pytest.raises(Full, match="another large"):
        lab.controller.auto()
    assert lab.state["delivery"] is None and not lab.events
    assert list(load(ledger.path)["operations"]) == ["backup"]
    ledger.release("backup", confirmed=True)
    assert lab.controller.auto()["status"] == "released"


def test_lost_reservation_is_not_silently_recreated_between_phases(lab):
    lab.authorize()

    def lose_reservation():
        job = lab.state["delivery"]
        lab.controller.ledger.release(job["operation"], confirmed=True)

    lab.actions["software"] = lose_reservation
    with pytest.raises(ValueError, match="reservation"):
        lab.controller.auto()
    assert not load(lab.controller.ledger.path)["operations"]
    assert not lab.history and "copy" not in lab.events
    assert lab.reconcile("withdraw")["status"] == "withdrawn"


def test_drift_in_exported_chart_after_checks_blocks_promotion(lab, monkeypatch):
    lab.authorize()

    def change_chart():
        monkeypatch.setattr(
            automatic, "settings", lambda cfg, tree: dict(runtime=cfg["runtime"], services={"x": 1})
        )

    lab.actions["software"] = change_chart
    with pytest.raises(RuntimeError, match="installation target"):
        lab.controller.auto()
    assert "copy" not in lab.events and not lab.history


def test_missing_active_image_with_a_good_rollback_pointer_blocks_upgrade(lab):
    lab.authorize()
    first = lab.controller.auto()["active"]
    lab.main(2)
    lab.authorize()
    lab.v = 2
    second = lab.controller.auto()["active"]
    lab.main(3)
    lab.authorize()
    lab.v = 3
    lab.actions["inspect"] = ValueError("missing active layer")
    with pytest.raises(ValueError, match="missing active"):
        lab.controller.auto()
    assert lab.state["active"] == second and lab.state["rollback"] == first
    assert lab.events.count("copy") == len(lab.history) == 2
    assert lab.reconcile("withdraw")["active"] == second


def test_retry_requires_an_intact_reservation_and_all_promoted_layers(lab):
    lab.authorize()
    lab.actions["apply"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    lab.status = "failed"
    lab.actions["inspect"] = ValueError("missing site image")
    with pytest.raises(ValueError, match="missing site"):
        lab.reconcile("retry-install")
    operation = lab.state["delivery"]["operation"]
    ledger = lab.controller.ledger
    ledger.release(operation, confirmed=True)
    with pytest.raises(ValueError, match="reservation"):
        lab.reconcile("retry-install")
    assert len(lab.history) == 1 and lab.state["pending"]["expected"] == 1
    ledger.reserve(operation, {"work": 2048}, large=True)
    assert lab.reconcile("retry-install")["status"] == "released"


def test_lost_open_reply_after_withdrawal_never_claims_a_release(lab):
    lab.authorize()
    initial = lab.controller.auto()["active"]
    lab.main(2)
    lab.authorize()
    lab.v = 2
    lab.actions.update(closed=InterruptedError(), open=InterruptedError())
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    with pytest.raises(InterruptedError):
        lab.reconcile("withdraw")
    assert lab.state["pending"]["phase"] == "reopen"
    assert lab.reconcile("resume")["status"] == "withdrawn"
    assert lab.state["active"] == initial and lab.state["automation"]["paused"]
    assert len(lab.history) == 1 and not load(lab.controller.ledger.path)["operations"]


def test_resume_checks_the_exact_source_and_qualified_image(lab):
    lab.authorize()
    lab.actions["apply"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    state = lab.state
    state["pending"]["source"] = "f" * 40
    save(lab.store.pointer, state)
    with pytest.raises(RuntimeError, match="different pending"):
        lab.reconcile()
    state["pending"]["source"] = lab.rev
    state["pending"]["values"]["images"]["web"] = "registry/web@sha256:" + "f" * 64
    save(lab.store.pointer, state)
    with pytest.raises(ValueError, match="qualification"):
        lab.reconcile()
    assert lab.state["active"] is None and "open" not in lab.events


@pytest.fixture
def upgrade(lab, monkeypatch):
    """The old control cannot run once the tenth migration has committed."""
    lab.config.update(
        bases={"control": "pinned"},
        checks={k: [k] for k in scope(["control"], ["schema"])},
    )
    lab.controller.config = lab.config
    lab.write_config()

    def target(cfg, tree):
        versions = 9 if lab.v == 1 else 10
        return dict(
            runtime=cfg["runtime"], services={}, schema=[f"{n:064x}" for n in range(versions)]
        )

    monkeypatch.setattr(automatic, "settings", target)
    lab.authorize()
    lab.controller.auto()
    lab.main(2)
    lab.v = 2
    lab.authorize()
    lab.events.clear()
    return lab


def test_migration_boundary_does_not_publish_an_unsafe_rollback(upgrade):
    lab = upgrade
    first = lab.state["active"]
    second = lab.controller.auto()["active"]
    assert lab.state["rollback"] is None
    assert len(lab.store.read("Release", first)["target"]["schema"]) == 9
    lab.main(3)
    lab.v = 3
    lab.authorize()
    lab.controller.auto()
    assert lab.state["rollback"] == second


def test_control_boundary_requires_a_migration_operator_before_copy(upgrade):
    lab = upgrade
    target = automatic.settings(lab.config, None)
    builds = lab.build(None, lab.rev, lab.config, lab.store, {}, lab)
    proof = automatic.qualify(lab.store, builds, target, lab.config["checks"], lab.check)
    args = lab.store, lab, lab, proof, target, lambda: []
    prior = lab.state
    with pytest.raises(RuntimeError, match="migration operator"):
        automatic.release(*args, maintenance=lab.event)
    assert lab.state == prior and "copy" not in lab.events

    def transition(action, desired, previous):
        assert desired["operation"] == "manual"
        assert len(previous["target"]["schema"]) == 9
        lab.event(action)

    key = automatic.release(*args, operator=transition, operation="manual")
    assert key == lab.state["active"] and lab.state["rollback"] is None
    assert lab.events[-5:] == ["closed", "migrate", "apply", "probe", "open"]


@pytest.mark.parametrize("declared", [None, [], "unknown-version"])
def test_unknown_control_schema_cannot_establish_rollback_eligibility(declared):
    previous = {"builds": {"control": "baseline"}, "target": {"schema": declared}}
    with pytest.raises(ValueError, match="baseline lacks a schema"):
        obsolete_control(previous, {"schema": list(range(10))})


def test_web_only_baseline_cannot_serve_as_rollback_after_control_installation():
    previous = {"builds": {"web": "baseline"}, "target": {}}
    assert obsolete_control(previous, {"schema": list(range(10))})
    assert not obsolete_control(previous, {})


def test_resume_revalidates_same_migration_and_exports_the_qualified_chart(upgrade, monkeypatch):
    lab = upgrade
    lab.actions["migrate"] = InterruptedError("lost commit reply")
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    assert lab.state["pending"]["phase"] == "migrate"
    lab.actions["rollback"] = RuntimeError("prior incompatible")
    with pytest.raises(RuntimeError, match="incompatible"):
        lab.reconcile("withdraw")
    operation = lab.state["delivery"]["operation"]
    seen = []

    def export(source, tree):
        assert source == lab.rev
        seen.append(tree)

    def helm(cfg, tree):
        if seen:
            assert tree == seen[-1]
            lab.event("chart")
        return lab

    monkeypatch.setattr(automatic, "export", export)
    monkeypatch.setattr(automatic, "Helm", helm)
    monkeypatch.setattr(automatic, "verify_inputs", lambda *a: lab.event("inputs"))
    lab.events.clear()
    assert lab.reconcile()["status"] == "released"
    assert len(seen) == 1 and lab.events.count("inspect") == 2
    assert lab.events.index("inputs") < lab.events.index("migrate") < lab.events.index("apply")
    assert "chart" in lab.events and lab.events[-4:] == ["apply", "probe", "inputs", "open"]
    assert lab.store.read("Release", lab.state["active"])["operation"] == operation
    assert lab.state["pending"] is None and not load(lab.controller.ledger.path)["operations"]


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("paused", "authorized"),
        ("expired", "authorized"),
        ("helm", "Helm"),
        ("candidate", "qualification"),
        ("values", "qualification"),
        ("owner", "maintenance ownership"),
        ("main", "trusted main"),
        ("changed", "Helm changed"),
    ],
)
def test_migration_resume_stops_before_helm_on_drift(upgrade, fault, message):
    lab = upgrade
    lab.actions["migrate"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    state = lab.state
    if fault == "paused":
        state["automation"]["paused"] = True
    elif fault == "expired":
        state["automation"]["until"] = 1
    elif fault == "helm":
        lab.history.append(lab.history[-1])
    elif fault == "candidate":
        state["pending"]["values"]["images"]["control"] = "registry/control@sha256:" + "a" * 64
    elif fault == "values":
        state["pending"]["values"]["unqualified"] = True
    elif fault == "owner":
        lab.actions["migrate"] = RuntimeError("maintenance ownership changed")
    elif fault == "changed":
        lab.actions["migrate"] = lambda: lab.history.append(lab.history[-1])
    else:
        lab.actions["migrate"] = lambda: lab.main(3)
    save(lab.store.pointer, state)
    lab.events.clear()
    with pytest.raises((RuntimeError, ValueError), match=message):
        lab.reconcile()
    assert lab.events.count("migrate") == int(fault in ("owner", "main", "changed"))
    assert "apply" not in lab.events and "open" not in lab.events
    assert lab.state == state and load(lab.controller.ledger.path)["operations"]


@pytest.mark.parametrize("status", ["deployed", "failed", "pending-upgrade"])
def test_incompatible_rollback_allows_only_observed_forward_recovery(upgrade, status):
    lab = upgrade
    lab.actions["probe"] = RuntimeError("smoke")
    with pytest.raises(RuntimeError, match="incompatible"):
        lab.controller.auto()
    assert lab.state["pending"]["phase"] == "prepare-rollback" and "undo" not in lab.events
    lab.status = status
    lab.events.clear()
    if status != "deployed":
        with pytest.raises(RuntimeError):
            lab.reconcile()
    if status != "failed":
        with pytest.raises(RuntimeError):
            lab.reconcile("retry-upgrade")
    assert "apply" not in lab.events and "open" not in lab.events
    if status == "pending-upgrade":
        return
    result = lab.reconcile("resume" if status == "deployed" else "retry-upgrade")
    assert result["status"] == "released" and lab.state["rollback"] is None
    assert lab.events.count("apply") == int(status == "failed")
    assert lab.events.count("migrate") == 1 and lab.events[-2:] == ["probe", "open"]
    assert "undo" not in lab.events and lab.history[-1] == lab.history[1]


def test_failed_upgrade_cannot_bypass_a_pause_or_reuse_unknown_state(upgrade):
    lab = upgrade
    lab.actions["probe"] = RuntimeError("smoke")
    with pytest.raises(RuntimeError, match="incompatible"):
        lab.controller.auto()
    lab.status = "failed"
    lab.events.clear()
    state = lab.state
    state["automation"]["paused"] = True
    save(lab.store.pointer, state)
    for decision in ("resume", "retry-upgrade"):
        with pytest.raises(RuntimeError, match="authorized"):
            lab.reconcile(decision)
    with pytest.raises(RuntimeError, match="incompatible"):
        lab.reconcile("rollback")
    assert lab.state == state
    assert not set(lab.events) & {"migrate", "apply", "undo", "open"}


@pytest.mark.parametrize("retry", [False, True])
def test_interruption_before_helm_history_reuses_the_pending_revision(upgrade, monkeypatch, retry):
    lab = upgrade
    if retry:
        lab.actions["apply"] = InterruptedError()
        with pytest.raises(InterruptedError):
            lab.controller.auto()
        lab.status = "failed"

    def interrupt(values):
        raise InterruptedError("before Helm history")

    with monkeypatch.context() as patch, pytest.raises(InterruptedError, match="before Helm"):
        patch.setattr(lab, "apply", interrupt)
        if retry:
            lab.reconcile("retry-upgrade")
        else:
            lab.controller.auto()
    pending = lab.state["pending"]
    assert pending["phase"] == "apply" and pending["expected"] == len(lab.history) + 1
    lab.events.clear()
    with pytest.raises(RuntimeError):
        lab.reconcile()
    if not retry:
        with pytest.raises(RuntimeError, match="incompatible"):
            lab.reconcile("withdraw")
    actual = lab.history[-1]
    lab.history[-1] = dict(actual, runtime={"other": True})
    with pytest.raises(RuntimeError, match="Helm"):
        lab.reconcile("retry-upgrade")
    assert "apply" not in lab.events and "migrate" not in lab.events
    lab.history[-1] = actual
    result = lab.reconcile("retry-upgrade")
    assert result["status"] == "released" and lab.events.count("apply") == 1
    assert len(lab.history) == pending["expected"] and lab.history[-1] == pending["values"]


@pytest.mark.parametrize("start", ["initial", "migrate", "failed"])
def test_expiry_during_new_helm_probe_keeps_the_migrated_station_closed(
    upgrade, monkeypatch, start
):
    lab = upgrade
    if start != "initial":
        lab.actions["migrate" if start == "migrate" else "apply"] = InterruptedError()
        with pytest.raises(InterruptedError):
            lab.controller.auto()
        if start == "failed":
            lab.status = "failed"
    original = lab.state["active"]
    until = lab.state["automation"]["until"]

    def expire():
        monkeypatch.setattr(automatic.time, "time", lambda: until)

    lab.actions["probe"] = expire
    lab.events.clear()
    with pytest.raises(RuntimeError, match="authorized"):
        if start == "initial":
            lab.controller.auto()
        else:
            lab.reconcile("resume" if start == "migrate" else "retry-upgrade")
    assert lab.events.count("apply") == lab.events.count("probe") == 1
    assert not {"open", "undo", "rollback"}.intersection(lab.events)
    assert lab.state["active"] == original and lab.state["pending"]["phase"] == "apply"
    assert load(lab.controller.ledger.path)["operations"]


@pytest.mark.parametrize("fault", ["paused", "expired", "during-probe", None])
def test_deployed_migration_needs_live_authorization_until_confirmation(
    upgrade, monkeypatch, fault
):
    lab = upgrade
    lab.actions["apply"] = InterruptedError()
    with pytest.raises(InterruptedError):
        lab.controller.auto()
    state = lab.state
    assert state["pending"]["phase"] == "apply"
    if fault == "paused":
        state["automation"]["paused"] = True
    elif fault == "expired":
        state["automation"]["until"] = 1
    elif fault == "during-probe":

        def expire():
            monkeypatch.setattr(automatic.time, "time", lambda: state["automation"]["until"])

        lab.actions["probe"] = expire
    save(lab.store.pointer, state)
    lab.events.clear()
    if fault:
        with pytest.raises(RuntimeError, match="authorized"):
            lab.reconcile()
        assert lab.state == state and "open" not in lab.events
    else:
        lab.actions["open"] = InterruptedError()
        with pytest.raises(InterruptedError):
            lab.reconcile()
        assert "migrate" in lab.events and lab.state["pending"]["phase"] == "reopen"
        state = lab.state
        state["automation"]["paused"] = True
        save(lab.store.pointer, state)
        assert lab.reconcile()["status"] == "released"
    assert "apply" not in lab.events


@pytest.mark.parametrize("compatible", [True, False])
@pytest.mark.parametrize("loss", ["old", "missing", "control"])
def test_refuse_downgrade_before_copy_even_for_manual_release(upgrade, compatible, loss):
    lab = upgrade
    lab.controller.auto()
    lab.v = 3
    target = dict(automatic.settings(lab.config, None), compatible=compatible)
    if loss == "missing":
        del target["schema"]
    elif loss == "old":
        target["schema"].pop()
    else:
        lab.config["bases"] = {"web": "pinned"}
    builds = lab.build(None, lab.rev, lab.config, lab.store, {}, lab)
    checks = dict(lab.config["checks"], compatibility=["compatibility"], browser=["browser"])
    proof = automatic.qualify(lab.store, builds, target, checks, lab.check)
    state = lab.state
    lab.events.clear()
    with pytest.raises(ValueError, match="explicit collection"):
        automatic.release(
            lab.store,
            lab,
            lab,
            proof,
            target,
            lambda: [],
            maintenance=None if compatible else lab.event,
        )
    assert lab.state == state and "copy" not in lab.events and "apply" not in lab.events
