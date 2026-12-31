"""Check RoboDojo's local client, recording and failure handling without Kit."""

import json
import sys
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest
from e2e import robodojo as simulator

from tools import robodojo_assets as assets
from workers.benchmarks import robodojo as dojo
from workers.benchmarks import robodojo_mdl as mdl
from workers.benchmarks.garment_check import selection, validate_garment


def test_overlay_receipt_is_recoverable_only_for_the_exact_tree(tmp_path, monkeypatch):
    # Synthetic payloads exercise the offline path checks without importing USD.
    data = b"layer"
    checksum = sha256(data).hexdigest()
    monkeypatch.setattr(assets, "DERIVED", dict.fromkeys(assets.SOURCES, checksum))
    monkeypatch.setattr(assets, "LOCAL", checksum)
    monkeypatch.setattr(assets, "MDL_FILES", dict.fromkeys(assets.MDL_FILES, checksum))
    root = tmp_path / "output"
    names = set(assets.layers()) | {f"{assets.STAND}/Base/{key}" for key in assets.MDL_FILES}
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    receipt = assets.inventory(root)
    assert [r["path"] for r in receipt] == sorted(names)
    assert len(receipt) == 16 and {r["sha256"] for r in receipt} == {checksum}
    layout = root / dojo.LAYOUT_ROOT / "0/fold_clothes_0.json"
    layout.parent.mkdir(parents=True)
    layout.write_bytes(b"{}")
    with pytest.raises(ValueError, match="unexpected overlay entry"):
        assets.inventory(root)
    layout.unlink()
    for folder in layout.parents:
        if folder.name == "Assets":
            break
        folder.rmdir()
    path = root / assets.STAND / "object.usd"
    path.write_bytes(b"Layer")
    with pytest.raises(ValueError, match="wrong derivative"):
        assets.inventory(root)
    path.unlink()
    path.symlink_to(root / sorted(names)[0])
    with pytest.raises(ValueError, match="unexpected overlay entry"):
        assets.inventory(root)


def test_probe_rejects_successful_exit_without_a_fresh_report(tmp_path, monkeypatch):
    report = tmp_path / "probe.json"
    monkeypatch.setattr(simulator, "_license", lambda: None)
    monkeypatch.setattr(simulator.subprocess, "run", lambda cmd, check: None)
    with pytest.raises(RuntimeError, match="without a probe report"):
        simulator.probe(tmp_path)

    def finish(cmd, check):
        assert check and cmd[-2:] == [str(tmp_path), "--engine"]
        report.write_text(json.dumps(dict(probe="demo_policy", steps=200, observation_count=201)))

    monkeypatch.setattr(simulator.subprocess, "run", finish)
    simulator.probe(tmp_path)
    with pytest.raises(ValueError, match="fresh probe"):
        simulator.probe(tmp_path)


@pytest.mark.parametrize("task,split", [("fold_clothes", "train"), ("fold_clothes_random", "test")])
def test_garment_uses_the_layout_selection_and_requires_the_right_seed(tmp_path, task, split):
    folder = tmp_path / "2"
    folder.mkdir()
    layout = folder / f"{task}_0.json"
    name = f"Material/Garment/{split}/Fabric001_1K_JPG.usd"
    visual = dict(visible=True, visual_usd_path="$Robodojo_ASSETS/" + name)

    def write(**changes):
        item = dict(category_idx=4, physics=dict(type="garment"), visual={**visual, **changes})
        layout.write_text(json.dumps({"Garment": {"Top_Long": [item]}}))

    write()
    assert selection(layout, task) == (
        "Assets/Object/RoboDojo/Garment/Top_Long/00004/object.usdz",
        "Assets/" + name,
    )
    assert validate_garment(None, {"task": "stack_blocks"}, layout) is None
    with pytest.raises(ValueError, match="wrong garment layout"):
        validate_garment(None, dict(task=task, index=0, seed=1), layout)
    for invalid in (
        dict(visible=False),
        dict(color=[0, 0, 0]),
        dict(visual_usd_path=visual["visual_usd_path"].replace(split, "other")),
        dict(visual_usd_path=visual["visual_usd_path"].replace("Fabric", "../Fabric")),
    ):
        write(**invalid)
        with pytest.raises(ValueError, match="selection"):
            selection(layout, task)


@pytest.mark.parametrize("count", [25, 50])
@pytest.mark.parametrize("abort", [False, True])
def test_launcher_passes_native_count_to_copied_config(monkeypatch, count, abort):
    native_client = object()
    module = SimpleNamespace(WsModelClient=native_client)
    monkeypatch.setitem(sys.modules, "src.eval_client", SimpleNamespace(eval_env=module))
    episode = object()
    launcher = SimpleNamespace(simulation_app=object())

    def process(config, task_name):
        assert task_name == "selected"
        return config, count

    def build(config, app):
        assert app is launcher.simulation_app
        assert config.eval_cfg["eval_num"] == count
        assert module.WsModelClient() is episode
        if abort:
            raise RuntimeError("failed to load robot")
        return config

    def main():
        original = {}
        config = SimpleNamespace(eval_cfg=original.copy())
        config, n = launcher.process_config(config, task_name="selected")
        original["eval_num"] = n
        launcher.create_eval_env(config, launcher.simulation_app, resume_state=None)

    launcher.main = main
    launcher.create_eval_env = build
    launcher.process_config = process
    if abort:
        with pytest.raises(RuntimeError, match="failed to load robot"):
            dojo._environment(launcher, episode)
    else:
        assert dojo._environment(launcher, episode).eval_cfg == {"eval_num": count}
    assert launcher.process_config is process and launcher.create_eval_env is build
    assert module.WsModelClient is native_client


def frame():
    views = {
        name: {"color": np.full((480, 640, 3), i, dtype=np.uint8)}
        for i, name in enumerate(("cam_head", "cam_left_wrist", "cam_right_wrist"), 1)
    }
    return dict(instruction="Align the blocks", vision=views, state=np.arange(14))


@pytest.fixture
def client(monkeypatch, tmp_path):
    # The separate e2e reference exercises the unmodified XPolicyLab packer.
    packer = SimpleNamespace(
        pack_robot_state=lambda obs, *args, **kwargs: obs["state"],
        unpack_robot_state=lambda x, *args, **kwargs: list(x),
    )
    monkeypatch.setitem(sys.modules, "XPolicyLab.utils.process_data", packer)
    actions = np.arange(700, dtype=np.float32).reshape(50, 14)
    return dojo.Episode(lambda _: actions, tmp_path / "trial.raw")


def test_terminal_frame_and_executed_actions_only(client):
    client.call("reset")
    first = frame()
    client.observe(301, first)
    client.call("update_obs_batch", [dict(first, env_idx=0)])
    (actions,) = client.call("get_action_batch", [0])
    assert len(actions) == 50
    client.observe(311, frame())
    with pytest.raises(ValueError, match="policy call"):
        client.call("get_action_batch", [0])
    with pytest.raises(ValueError, match="terminal"):
        client.finish(2)
    client.finish(1)
    with np.load(client.raw / "arrays.npz", allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays["ns"], [0, 40_000_000])
        np.testing.assert_array_equal(arrays["state"], [first["state"]] * 2)
        np.testing.assert_array_equal(arrays["actions"], actions[:1])
    with np.load(client.raw / "frame-1.npz", allow_pickle=False) as terminal:
        assert set(terminal.files) == set(dojo.CAMERAS)
        np.testing.assert_array_equal(terminal["cam_high"], first["vision"]["cam_head"]["color"])


def test_bad_chunk_clock_and_instruction_stop_the_episode(client):
    client.observe(100, frame())
    client.infer = lambda _: np.full((50, 14), np.nan)
    with pytest.raises(ValueError, match="joint actions"):
        client.call("get_action_batch", [0])
    with pytest.raises(ValueError, match="clock"):
        client.observe(111, frame())
    with pytest.raises(ValueError, match="instruction"):
        client.observe(110, dict(frame(), instruction="other"))
    with pytest.raises(ValueError, match="image"):
        client.observe(
            110,
            dict(frame(), vision={k: {"color": np.zeros(1)} for k in frame()["vision"]}),
        )


def test_native_score_requires_the_requested_layout(tmp_path):
    data = dict(
        eval_time=1,
        details={"0": dict(layout_id=2, success=False, score=0.375)},
        score=37.5,
        success_rate=0.0,
    )
    path = tmp_path / "_result.json"
    path.write_text(json.dumps(data))
    assert dojo._result(tmp_path, 2)["score"] == 0.375
    with pytest.raises(ValueError, match="score"):
        dojo._result(tmp_path, 0)
    path.write_text(json.dumps(dict(data, score=0.375)))
    with pytest.raises(ValueError, match="score"):
        dojo._result(tmp_path, 2)


@pytest.mark.parametrize("layout,score", [(0, 0.75), (False, 1.0), (0.0, 1.0), (0, True), (0, 1.0)])
def test_native_success_requires_full_score_and_integer_layout(tmp_path, layout, score):
    data = dict(
        eval_time=1,
        details={"0": dict(layout_id=layout, success=True, score=score)},
        score=100 * score,
        success_rate=1.0,
    )
    (tmp_path / "_result.json").write_text(json.dumps(data))
    if type(layout) is int and type(score) is float and score == 1.0:
        assert dojo._result(tmp_path, 0)["success"]
    else:
        with pytest.raises(ValueError, match="score"):
            dojo._result(tmp_path, 0)


def test_missing_or_unsafe_layout_is_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("ROBODOJO_MATERIALS", str(tmp_path))
    case = dict(group="Generalization", task="stack_blocks", seed=0, index=0, work_id="abc")
    path = tmp_path / "Assets/Eval_Layout/RoboDojo/arx_x5/0/stack_blocks_0.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="sample layout digest"):
        dojo.verify_layout(case)
    monkeypatch.setitem(dojo.SAMPLE_LAYOUTS, "stack_blocks", (dojo.digest(path.read_bytes()),) * 3)
    assert dojo.verify_layout(case) == path
    for change in [
        dict(index=25),
        dict(index=1),
        dict(seed=True),
        dict(task="../a"),
        dict(work_id="../a"),
    ]:
        with pytest.raises(ValueError, match="layout"):
            dojo.verify_layout(dict(case, **change))
    monkeypatch.delenv("OMNI_KIT_ACCEPT_EULA", raising=False)
    with pytest.raises(RuntimeError, match="EULA"):
        dojo._simulate(case, None, tmp_path, print)
    with pytest.raises(RuntimeError, match="EULA"):
        dojo.run(case, pytest.fail, tmp_path)


@pytest.mark.parametrize(
    "positions, expected",
    [
        ((-0.005, 0.040), (-0.01, 0.044)),  # reached both clipped targets
        ((0.036, -0.001), (0.0252, 0.0098)),  # rate limited both ways
        ((0.0008, 0.0332), (-0.01, 0.044)),  # exactly 20% of the stroke
    ],
)
def test_controller_targets_include_native_gripper_clipping(positions, expected):
    robots = []
    keys = []
    action = np.linspace(-1, 2, 14)
    action[[6, 13]] = [-0.5, 1.1]
    for index, target in enumerate(expected):
        robot = SimpleNamespace(
            name=("left_arm", "right_arm")[index],
            arm_joint_indices=list(range(6)),
            gripper_joint_indices=[6, 7],
            gripper_scale=(-0.01, 0.044),
            gripper_move={"sign": 1, "mimic": ["joint8", 1, 0]},
        )
        robots.append(robot)
        start = index * 7
        position = np.r_[action[start : start + 6], target, target]
        tensor = SimpleNamespace(cpu=lambda p=position: SimpleNamespace(numpy=lambda: p))
        keys.append(SimpleNamespace(data=SimpleNamespace(joint_pos_target=[tensor])))
    manager = SimpleNamespace(
        robot_list=robots,
        robot_key=keys,
        get_robot_by_arm_name=lambda arm: next(r for r in robots if r.name == arm),
    )
    before = dict(zip(("left_arm", "right_arm"), positions, strict=True))
    assert dojo._check_targets(manager, action, before) == np.repeat(expected, 2).tolist()
    with pytest.raises(ValueError, match="gripper feedback"):
        dojo._check_targets(manager, action, dict(before, right_arm=np.nan))
    action[6] = 1.0
    with pytest.raises(AssertionError):
        dojo._check_targets(manager, action, before)


def test_unsampled_layout_requires_verified_tree(tmp_path, monkeypatch):
    from contracts.api import Manifest
    from contracts.artifacts import Member

    case = dict(group="Open", task="align_blocks", seed=1, index=1, work_id="abc")
    path = tmp_path / dojo.LAYOUT_ROOT / "1/align_blocks_1.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="incomplete tree"):
        dojo.verify_layout(case, tmp_path)
    member = Member.measure(tmp_path, str(path.relative_to(tmp_path)))
    trusted = Manifest(members=(member,)).digest()
    monkeypatch.setattr(dojo, "LAYOUT_TREE", trusted)
    assert dojo.verify_layout(case, tmp_path) == path
    path.write_text("[]")
    with pytest.raises(ValueError, match="revision"):
        dojo.verify_layout(case, tmp_path)
    path.with_name("other").symlink_to(path)
    with pytest.raises(ValueError, match="indirect"):
        dojo.verify_layouts(tmp_path)


def test_installer_and_standalone_role_pin_the_same_layout_revision():
    from workbench.benchmarks import evaluation

    assert f"{dojo.LAYOUT_ROOT}/" == evaluation.ROBODOJO_LAYOUT_ROOT
    assert evaluation.ROBODOJO_LAYOUT_TREE == dojo.LAYOUT_TREE


def test_role_without_contracts_rechecks_pinned_layout_and_complete_tree(tmp_path, monkeypatch):
    from contracts.api import Manifest
    from contracts.artifacts import Member

    case = dict(group="Open", task="align_blocks", seed=1, index=1, work_id="ep1")
    folder = tmp_path / dojo.LAYOUT_ROOT
    files = [
        folder / name for name in ("2/other_0.json", "1/align_blocks_1.json", "0/other_2.json")
    ]
    for i, path in enumerate(files):
        path.parent.mkdir(parents=True)
        path.write_text(str(i))
    manifest = Manifest(
        members=tuple(Member.measure(tmp_path, str(p.relative_to(tmp_path))) for p in sorted(files))
    )
    monkeypatch.setattr(dojo, "LAYOUT_TREE", manifest.digest())
    # Only the CPU preflight has the control-side contracts.
    for name in ("contracts", "contracts.api", "contracts.artifacts", "pydantic"):
        monkeypatch.setitem(sys.modules, name, None)
    assert Manifest(members=dojo.verify_layouts(tmp_path)) == manifest
    layout, checksum = dojo._checked_layout(case, tmp_path)
    assert layout == files[1] and checksum == manifest.members[1].sha256
    assert dojo.verify_layout(dict(case, task="other", seed=2, index=0), tmp_path) == files[0]

    # A value in the job itself never authenticates an incomplete or changed tree.
    files[0].write_text("9")
    with pytest.raises(ValueError, match="revision"):
        dojo.verify_layout(dict(case, verified_layout=checksum), tmp_path)

    # The private child receives the actual parent pin and hashes the current bytes.
    monkeypatch.setattr(dojo, "verify_layouts", pytest.fail)
    assert dojo._checked_layout(case, tmp_path, expected=checksum) == (layout, checksum)
    layout.write_text("8")
    with pytest.raises(ValueError, match="digest"):
        dojo._checked_layout(case, tmp_path, expected=checksum)


def test_tree_rejects_indirect_seed_unsupported_name_or_oversize_layout(tmp_path):
    root = tmp_path / dojo.LAYOUT_ROOT
    target = tmp_path / "elsewhere"
    root.mkdir(parents=True)
    target.mkdir()
    seed = root / "0"
    seed.symlink_to(target)
    with pytest.raises(ValueError, match="indirect"):
        dojo.verify_layouts(tmp_path)
    seed.unlink()
    seed.mkdir()
    path = seed / "bad:name_0.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="unexpected"):
        dojo.verify_layouts(tmp_path)
    path.unlink()
    (seed / "other_0.json").write_bytes(b"0" * 65537)
    with pytest.raises(ValueError, match="oversize"):
        dojo.verify_layouts(tmp_path)


@pytest.fixture
def native_episode(tmp_path, monkeypatch):
    layout = tmp_path / "scene.json"
    layout.write_text("{}")
    case = dict(index=3, seed=0, task="align", group="fixture", max_steps=50)
    monkeypatch.setattr(dojo, "_checked_layout", lambda case, *, expected: (layout, expected))
    events = []
    monkeypatch.setattr(dojo, "event", lambda name, index: events.append((name, index)))
    env = SimpleNamespace(
        config_name="arx_x5",
        task_name="align",
        eval_seed=0,
        eval_batch=True,
        num_envs=1,
        eval_num=50,
        unstable_nums=0,
        unstable_envs=set(),
        robot_action_dim_info=dojo.DIMENSIONS,
        step_lim=50,
        obs_manager=SimpleNamespace(collect_freq=25, collect_interval=10),
        seed_manager=SimpleNamespace(
            seed_info={3: dict(scene_layout=layout)},
            get_seeds=lambda max_count: [3],
            get_seed_scene_info=pytest.fail,
        ),
        reset=lambda seed: None,
        sim=SimpleNamespace(physics_dt=0.004, _sim_step_counter=301),
        _stream_vision=lambda *_: None,
        save_video=None,
        run_eval=pytest.fail,
        step=lambda: setattr(env.sim, "_sim_step_counter", env.sim._sim_step_counter + 1),
        robot_manager=SimpleNamespace(
            get_robot_by_arm_name=lambda name: name,
            get_end_effector_real_val=lambda name, env_idx_list: {
                0: [env.sim._sim_step_counter if name == "left_arm" else 0]
            },
        ),
    )
    return env, case, events


def test_other_egg_layouts_keep_native_placement(native_episode, client, tmp_path, monkeypatch):
    env, case, events = native_episode
    env.task_name = case["task"] = "fill_egg_holder"

    class Holder:
        def apply_saved_pose(self):
            pytest.fail("not in the mock reset")

    original = Holder.apply_saved_pose
    monkeypatch.setitem(
        sys.modules,
        "env.scene_manager.objects.articulation",
        SimpleNamespace(ArticulationObject=Holder),
    )

    def reset(*, seed):
        assert seed == [case["index"]]
        assert Holder.apply_saved_pose is original
        raise StopIteration("native placement")

    env.reset = reset
    env.seed_manager.seed_info = dict.fromkeys(range(50), env.seed_manager.seed_info[3])
    env.seed_manager.get_seeds = lambda max_count: [case["index"]]
    for seed in range(3):
        env.eval_seed = case["seed"] = seed
        for index in range(50):
            if seed == 2 and index in (0, 1):
                continue
            case["index"] = index
            checksum = dojo.SAMPLE_LAYOUTS[case["task"]][seed] if index == 0 else "fixture"
            with pytest.raises(StopIteration, match="native placement"):
                dojo._episode(env, case, client, tmp_path, checksum)
    assert not events and not client.ticks and not client.actions


@pytest.mark.parametrize(
    "index, pinned",
    [
        (0, dojo.SAMPLE_LAYOUTS["fill_egg_holder"][2]),
        (1, "ed7741bf38174fd380f4b81e6d2872488939278fb926be0cc0dd81a836aff0e5"),
    ],
    ids=["layout-0", "layout-1"],
)
@pytest.mark.parametrize(
    "fault, error, message",
    [
        (None, StopIteration, "reached evaluation"),
        ("already-off", StopIteration, "reached evaluation"),
        ("unknown", ValueError, "unknown automatic physics"),
        ("layout", ValueError, "egg holder layout digest"),
        ("update", RuntimeError, "Kit update failed"),
        ("advanced", ValueError, "physics advanced"),
        ("missing", ValueError, "missing egg holder"),
        ("other", ValueError, "unexpected articulation"),
        ("duplicate", ValueError, "unexpected articulation"),
        ("disable", ValueError, "disable automatic"),
        ("restore", ValueError, "restore automatic"),
        ("unstable", RuntimeError, "All scene Unstable Error"),
    ],
)
def test_egg_holder_update_cannot_advance_unplaced_basket(
    native_episode, client, tmp_path, monkeypatch, index, pinned, fault, error, message
):
    env, case, events = native_episode
    case.update(task="fill_egg_holder", seed=2, index=index)
    env.task_name, env.eval_seed = case["task"], case["seed"]
    checksum = pinned
    if fault == "layout":
        checksum = dojo.SAMPLE_LAYOUTS["fill_egg_holder"][2] if index else "0" * 64
    monkeypatch.setattr(dojo, "event", lambda name, **fields: events.append((name, fields)))
    env.seed_manager.seed_info[index] = env.seed_manager.seed_info.pop(3)
    env.seed_manager.get_seeds = lambda max_count: [index]
    setting = "/app/player/playSimulations"
    initial = {"already-off": False, "unknown": None}.get(fault, True)
    settings = {setting: initial}

    def set_setting(key, value):
        if fault != ("restore" if value else "disable"):
            settings[key] = value

    sim = SimpleNamespace(
        current_time_step_index=342,
        get_setting=settings.__getitem__,
        set_setting=set_setting,
    )
    backend, env.sim = env.sim, None
    updates = []

    class Holder:
        category_name = "other" if fault == "other" else "egg_holder"

        def apply_saved_pose(self):
            updates.append(settings[setting])
            if fault == "update":
                raise RuntimeError("Kit update failed")
            if settings[setting] or fault == "advanced":
                sim.current_time_step_index += 4

    original = Holder.apply_saved_pose
    monkeypatch.setitem(
        sys.modules,
        "env.scene_manager.objects.articulation",
        SimpleNamespace(ArticulationObject=Holder),
    )

    def reset(*, seed):
        assert fault != "layout"
        assert seed == [index] and settings[setting] is initial
        # The first native reset creates the simulation backend.
        env.sim = backend
        env.sim.sim = sim
        if fault != "missing":
            Holder().apply_saved_pose()
        if fault == "duplicate":
            Holder().apply_saved_pose()
        # Native stability checks must see the original auto-step setting.
        assert settings[setting] is initial and sim.current_time_step_index == 342
        if fault == "unstable":
            raise RuntimeError("All scene Unstable Error!")

    def run():
        raise StopIteration("reached evaluation")

    env.reset = reset
    env.run_eval = run
    with pytest.raises(error, match=message):
        dojo._episode(env, case, client, tmp_path, checksum)
    assert updates == (
        [] if fault in ("missing", "other", "unknown", "disable", "layout") else [False]
    )
    assert settings == {setting: False if fault == "restore" else initial}
    assert Holder.apply_saved_pose is original
    assert env.seed_manager.get_seed_scene_info is pytest.fail
    if fault in (None, "already-off"):
        assert events == [
            (
                "egg-holder-placement",
                dict(
                    seed=2,
                    index=index,
                    layout_sha256=checksum,
                    automatic=initial,
                    before=342,
                    after=342,
                ),
            )
        ]
    else:
        assert not events
    assert not client.ticks and not client.actions


def test_unstable_reset_cannot_produce_an_episode(native_episode, client, tmp_path):
    env, case, events = native_episode

    def reject(*, seed):
        assert seed == [case["index"]]
        raise RuntimeError("All scene Unstable Error!")

    env.reset = reject
    with pytest.raises(RuntimeError, match="All scene Unstable Error"):
        dojo._episode(env, case, client, tmp_path, "fixture")
    assert env.seed_manager.get_seed_scene_info is pytest.fail
    assert not events and not client.ticks and not client.actions


@pytest.mark.parametrize("unstable_nums, unstable_envs", [(1, []), (0, [0])])
@pytest.mark.parametrize("phase", ["reset", "evaluation"])
def test_unstable_scene_cannot_be_scored_as_completed(
    native_episode, client, tmp_path, unstable_nums, unstable_envs, phase
):
    env, case, events = native_episode

    def unstable():
        env.end_flag = [True]
        env.unstable_nums = unstable_nums
        env.unstable_envs = unstable_envs

    if phase == "reset":
        env.reset = lambda *, seed: unstable()
    else:
        env.run_eval = unstable
        env.seed_manager.eval_step = lambda: None
    with pytest.raises(ValueError, match="unstable or incomplete RoboDojo episode"):
        dojo._episode(env, case, client, tmp_path, "fixture")
    assert not events and not client.ticks and not client.actions


@pytest.mark.parametrize("clock", [310, 311])
def test_first_action_event_requires_a_verified_post_action_frame(
    native_episode, client, tmp_path, monkeypatch, clock
):
    env, case, events = native_episode
    targets = []

    def check(_, action, before):
        if clock == 311:
            assert before == dict(left_arm=env.sim._sim_step_counter - 1, right_arm=0)
        targets.append(action.copy())
        return [0, 0]

    monkeypatch.setattr(dojo, "_check_targets", check)

    def run():
        env._stream_vision(0, frame())
        client.call("get_action_batch", [0])
        assert not events
        for tick in (clock, clock + 10):
            while env.sim._sim_step_counter < tick:
                env.step()
            env._stream_vision(0, frame())
        raise StopIteration

    env.run_eval = run
    with pytest.raises(StopIteration) if clock == 311 else pytest.raises(ValueError, match="clock"):
        dojo._episode(env, case, client, tmp_path, "fixture")
    assert events == ([("first-action", 3)] if clock == 311 else [])
    np.testing.assert_array_equal(targets, client.actions[: len(targets)])


@pytest.mark.parametrize("abort", [False, True])
def test_reset_adapts_only_known_material_aliases_and_restores_reader(tmp_path, abort):
    wrong = "$Robodojo_ASSETS/Material/"
    right = "$RoboDojo_ASSETS/Material/"
    train = "Garment/train/Leather020_1K_JPG.usd"
    test = "Garment/test/Fabric045_1K_JPG.usd"
    fluid = "Fluid/Linen_Blue.mdl"
    others = [
        right + train,
        "$ROBODOJO_ASSETS/Material/" + train,
        "other/" + wrong + train,
        wrong + "Garment/train/../test/Fabric045_1K_JPG.usd",
        wrong + train + ".bak",
        wrong + fluid,
        None,
    ]
    data = {
        "Garment": {
            "Top_Long": [
                {"visual": {"visual_usd_path": path}}
                for path in [wrong + train, wrong + test, *others]
            ]
        },
        "Fluid": {"water": [{"visual": {"visual_mdl_path": wrong + fluid}}]},
        "Rigid": {"box": [{"visual": {"visual_usd_path": wrong + train}}]},
    }
    path = tmp_path / "scene.json"
    path.write_text(json.dumps(data))
    checksum = dojo.digest(path.read_bytes())

    def read(index):
        assert index == 3
        return json.loads(path.read_bytes())

    manager = SimpleNamespace(get_seed_scene_info=read)
    scenes = []

    def reset(*, seed):
        scenes.append(manager.get_seed_scene_info(seed[0]))
        if abort:
            raise RuntimeError("native reset")

    env = SimpleNamespace(seed_manager=manager, reset=reset)
    if abort:
        with pytest.raises(RuntimeError, match="native reset"):
            dojo._reset(env, [3])
    else:
        dojo._reset(env, [3])
    assert manager.get_seed_scene_info is read
    assert dojo.digest(path.read_bytes()) == checksum and read(3) == data
    (scene,) = scenes
    paths = [entry["visual"]["visual_usd_path"] for entry in scene["Garment"]["Top_Long"]]
    assert paths == [right + train, right + test, *others]
    assert scene["Fluid"]["water"][0]["visual"]["visual_mdl_path"] == right + fluid
    assert scene["Rigid"] == data["Rigid"]


def test_ordinary_layout_does_not_load_kit_or_replace_materials(tmp_path, monkeypatch):
    layout = tmp_path / "ordinary.json"
    layout.write_text('{"Table": {"default": "material_0290"}}')
    monkeypatch.setitem(sys.modules, "env.scene_manager.objects", None)
    with mdl.bind_materials(None, layout):
        assert mdl.selections(json.loads(layout.read_bytes())) == {
            "table": "material_0290",
            "ground": None,
        }


@pytest.mark.parametrize(
    "fault", [None, "source", "identifier", "wrong-path", "abort", "fallback", "wrong-export"]
)
def test_pinned_mdl_exports_are_scoped_to_the_selected_reset(tmp_path, monkeypatch, fault):
    layout = tmp_path / "layout.json"
    layout.write_text(
        json.dumps(
            dict(
                Table=dict(default="material_0291"),
                Ground=dict(materials=dict(default="material_0508")),
            )
        )
    )
    monkeypatch.setenv("ROBODOJO_MATERIALS", str(tmp_path))
    modules, selections, events = {}, {}, []

    def create(path, entry, target):
        selections[target] = (path, entry)

    paths = {}
    for kind, folder in mdl.selections(json.loads(layout.read_bytes())).items():
        filename, entry, _ = mdl.BASES[folder]
        path = tmp_path / "Assets/Material" / folder / filename
        path.parent.mkdir(parents=True)
        path.write_bytes(entry.encode())
        monkeypatch.setitem(mdl.BASES, folder, (filename, entry, dojo.digest(path.read_bytes())))
        modules[kind] = SimpleNamespace(create_mdl_material=create)
        paths[kind] = path
    if fault == "source":
        paths["ground"].write_bytes(b"changed")
    monkeypatch.setitem(sys.modules, "env.scene_manager.objects", SimpleNamespace(**modules))
    monkeypatch.setattr(
        mdl, "event", lambda event, **data: events.append((event, data["material"]))
    )

    def shader(_, kind):
        path, entry = selections[kind]
        source = SimpleNamespace(resolvedPath="", path=str(path))
        return SimpleNamespace(
            GetSourceAsset=lambda key: None if fault == "fallback" else source,
            GetSourceAssetSubIdentifier=lambda key: "other" if fault == "wrong-export" else entry,
        )

    monkeypatch.setattr(mdl, "_shader", shader)

    def reset():
        with mdl.bind_materials(None, layout):
            for kind, module in modules.items():
                path = paths[kind]
                module.create_mdl_material(
                    str(path.parent if fault == "wrong-path" else path),
                    "other" if fault == "identifier" else path.stem,
                    kind,
                )
            if fault == "abort":
                raise ValueError("aborted")

    if fault:
        with pytest.raises(ValueError, match="MDL|aborted"):
            reset()
        assert not events
    else:
        reset()
        assert events == [("mdl-binding", "Rug_Carpet_Base"), ("mdl-binding", "Rubber")]
    assert all(module.create_mdl_material is create for module in modules.values())
