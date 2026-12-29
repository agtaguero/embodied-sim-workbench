"""Check RoboDojo's local client, recording and failure handling without Kit."""

import json
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from workers.benchmarks import robodojo as dojo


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


def test_controller_targets_include_native_gripper_clipping():
    robots = []
    keys = []
    action = np.linspace(-1, 2, 14)
    action[[6, 13]] = [-0.5, 1.1]
    for index, target in enumerate((-0.01, 0.044)):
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
    assert dojo._check_targets(manager, action) == [-0.01, -0.01, 0.044, 0.044]
    action[6] = 0.5
    with pytest.raises(AssertionError):
        dojo._check_targets(manager, action)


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


@pytest.mark.parametrize("clock", [310, 311])
def test_first_action_event_requires_a_verified_post_action_frame(
    client, tmp_path, monkeypatch, clock
):
    layout = tmp_path / "scene.json"
    case = dict(index=3, seed=0, task="align", group="fixture", max_steps=50)
    monkeypatch.setattr(dojo, "_checked_layout", lambda *a, **kw: (layout, "fixture"))
    events = []
    monkeypatch.setattr(dojo, "event", lambda name, index: events.append((name, index)))
    targets = []

    def check(_, action):
        targets.append(action.copy())
        return [0, 0]

    monkeypatch.setattr(dojo, "_check_targets", check)

    def run():
        env._stream_vision(0, frame())
        client.call("get_action_batch", [0])
        assert not events
        for tick in (clock, clock + 10):
            env.sim._sim_step_counter = tick
            env._stream_vision(0, frame())
        raise StopIteration

    env = SimpleNamespace(
        config_name="arx_x5",
        task_name="align",
        eval_seed=0,
        eval_batch=True,
        num_envs=1,
        eval_num=50,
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
        run_eval=run,
        robot_manager=None,
    )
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
