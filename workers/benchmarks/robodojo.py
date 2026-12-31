"""Isolated, single-layout ARX X5 episode using RoboDojo 90cdf710 and XPolicyLab."""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import traceback
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter

import numpy as np

from workers.benchmarks.garment_check import validate_garment
from workers.benchmarks.joint_episode import CAMERAS, run_child, serve
from workers.benchmarks.robodojo_mdl import bind_materials
from workers.common.session import canonical, digest, event

DIMENSIONS = {"arm_dim": [6, 6], "ee_dim": [1, 1]}
SOURCE = "90cdf710580e4fa6585961dbec0fdb881050fd2b"
ASSETS = "7289160159f99f9a65d3dc56921b053e14676326"

LAYOUT_ROOT = Path("Assets/Eval_Layout/RoboDojo/arx_x5")

# HF RoboDojo-Benchmark/RoboDojo at ASSETS. Manifest uses LFS payload sizes
# and SHA-256, with Assets/... names, for all 8,070 layouts (6,300 scheduled).
LAYOUT_TREE = "f5c3325152256b986d8484b940e112e8e860e418adc054abf6cbf8d73c8f3d55"
# Layout 0 digests in seed order 0, 1, 2. Verify the actual file, never a
# manifest supplied alongside an untrusted layout.
SAMPLE_LAYOUTS = {
    "align_blocks": (
        "57c4d644783d0607dfb204523cf98ade746938f810c112b63b89598342654aeb",
        "bfedcd86c6629031f1063d57a78c3416180a21b80b71f94f6801da3f0462b6a0",
        "12e71d6adcda571939cdcf50031b1073a651e494b1a82ba7800e7ab0def1933a",
    ),
    "deposit_coin": (
        "3d9d552dc8b7c7e60d2cba0234dc314406536ac3ad1a380d220bfb3d0caae2df",
        "3ac4f485dcb6d90c446e9849b6d90efdfa2c8a48a060d40000f3e9e863845945",
        "46ed2bb4f572d542f9b376c1a1c47368227a48386f996345838348b41103b42e",
    ),
    "fill_egg_holder": (
        "0f9f1c053f25ba6f872bfc192db9ee5251d4ebd8bbd9f86c3387fde47e900956",
        "4e3f5593c10ce958262d9d45ac4c3ffa32872b3010ad2c70d5b7af207adad256",
        "3d8915f8a13aa6ce84a3f61f8792ffe01bf677590dd3e81cba016ffd3f72ddf7",
    ),
    "stack_blocks": (
        "6b58b81e4dd483ea4b30ff2fa92464fdbea76a50939c12520a11439e58de5798",
        "b64cad7e88e4bc341bf89ac842168c1c9dfefae97dab0446fb25c5cd53c00880",
        "2fd31d9386d9a99673fa4eb24a4bd4854bf8dc0db0631ed8ce0dff2a325b7ad9",
    ),
    "stack_blocks_random": (
        "d0247b96816eb93d96e3e711fc3f8d16b53064ad1192b45203066f6938b7422a",
        "ba246988ec15c74d2f85d5ed8bb75b1a110d33b8c0a9d56fcfbad056ef264d96",
        "0c7dea53bab3214a6b41eec8d6254abbcb12de8ec6decd7ce55c3fab55c09aa7",
    ),
    "swap_T": (
        "dc6a5dd510bb4927cd38a2007ac1aaf8febb1c419ce695c83e075c62ab29655a",
        "c983516254fbde029b965bc53bca317e82d59fca5c9ff2b62b91ed487362a04f",
        "68145ce4cab1c9471710c31f3617c32d18b3b34dd43ab1552bfc19230f6e0626",
    ),
}


def _layout_bytes(path):
    # The largest JSON layout in the pinned tree is 41,485 bytes.
    with open(path, "rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("oversize RoboDojo layout")
    return data


def verify_layouts(root: Path):
    """Return measured Manifest members in canonical order without importing control packages."""
    directory = root / LAYOUT_ROOT
    if not directory.is_dir() or directory.resolve() != directory:
        raise ValueError("missing or indirect RoboDojo layout tree")
    members = []
    with os.scandir(directory) as seeds:
        for seed in seeds:
            if seed.name not in ("0", "1", "2") or not seed.is_dir(follow_symlinks=False):
                raise ValueError("unexpected or indirect RoboDojo layout directory")
            with os.scandir(seed.path) as layouts:
                for item in layouts:
                    if not item.is_file(follow_symlinks=False) or not re.fullmatch(
                        r"[A-Za-z0-9_]+_[0-9]+\.json", item.name
                    ):
                        raise ValueError("unexpected or indirect RoboDojo layout member")
                    name = f"{LAYOUT_ROOT}/{seed.name}/{item.name}"
                    data = _layout_bytes(item.path)
                    members.append(dict(path=name, size=len(data), sha256=digest(data)))
    members.sort(key=lambda member: member["path"])
    if digest(canonical({"members": members})) != LAYOUT_TREE:
        raise ValueError("wrong RoboDojo layout revision or incomplete tree")
    return tuple(members)


def _checked_layout(case, root=None, *, expected=None):
    task, seed, index = case["task"], case["seed"], case["index"]
    if (
        not re.fullmatch(r"[A-Za-z0-9_]+", task)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", case["work_id"])
        or type(seed) is not int
        or seed not in (0, 1, 2)
        or type(index) is not int
        or not 0 <= index < (25 if case["group"] == "Generalization" else 50)
    ):
        raise ValueError("invalid RoboDojo layout selection")
    if root is None:
        root = Path(os.environ.get("ROBODOJO_MATERIALS", "/materials"))
    layout = root / LAYOUT_ROOT / str(seed) / f"{task}_{index}.json"
    if not layout.is_file() or layout.resolve() != layout:
        raise ValueError("missing or indirect RoboDojo layout")
    if expected is None:
        if index == 0 and task in SAMPLE_LAYOUTS:
            expected = SAMPLE_LAYOUTS[task][seed]
        else:
            name = str(layout.relative_to(root))
            expected = next((m["sha256"] for m in verify_layouts(root) if m["path"] == name), None)
    if digest(_layout_bytes(layout)) != expected:
        raise ValueError("wrong RoboDojo sample layout digest")
    return layout, expected


def verify_layout(case, root=None):
    """Validate one staged sample or require the full pinned tree for any other index."""
    return _checked_layout(case, root)[0]


class Episode:
    """Adapt XPolicyLab's single-environment batch client to a workbench inference call."""

    def __init__(self, infer, raw=None, horizon=50):
        self.infer = infer
        self.horizon = horizon
        self.raw = raw
        self.latest = None
        self.prompt = None
        self.ticks = []
        self.states = []
        self.actions = []
        if raw is not None:
            raw.mkdir()

    def observe(self, tick, frame):
        from XPolicyLab.utils.process_data import pack_robot_state

        prompt = frame["instruction"]
        if not isinstance(prompt, str) or not prompt.strip() or self.prompt not in (None, prompt):
            raise ValueError("missing or inconsistent task instruction")
        state = pack_robot_state(frame, "joint", DIMENSIONS, source_type="obs").astype(np.float32)
        if state.shape != (14,) or not np.isfinite(state).all():
            raise ValueError("invalid ARX X5 observation")
        images = {
            key: frame["vision"]["cam_head" if key == "cam_high" else key]["color"]
            for key in CAMERAS
        }
        if any(x.shape != (480, 640, 3) or x.dtype != np.uint8 for x in images.values()):
            raise ValueError("invalid ARX X5 image")
        if self.ticks and tick - self.ticks[-1] != 10:
            raise ValueError("discontinuous RoboDojo physics clock")
        if self.raw is not None:
            np.savez_compressed(self.raw / f"frame-{len(self.ticks)}.npz", **images)
        self.states.append(state)
        self.ticks.append(tick)
        self.prompt = prompt
        self.latest = dict(images, state=state, prompt=prompt)

    def call(self, func_name, obs=None):
        from XPolicyLab.utils.process_data import unpack_robot_state

        if func_name == "reset" and not self.ticks:
            return
        if func_name == "update_obs_batch" and len(obs) == 1 and obs[0]["env_idx"] == 0:
            return  # observe() already captured this frame, including the final observation.
        if (
            func_name != "get_action_batch"
            or obs != [0]
            or self.latest is None
            or len(self.ticks) != len(self.actions) + 1
        ):
            raise ValueError("unexpected RoboDojo policy call")
        chunk = self.infer(self.latest)
        if (
            chunk.shape != (self.horizon, 14)
            or chunk.dtype.kind != "f"
            or not np.isfinite(chunk).all()
        ):
            raise ValueError("invalid RoboDojo joint actions")
        self.actions.extend(chunk)
        return [unpack_robot_state(chunk, "joint", DIMENSIONS, source_type="obs")]

    def finish(self, steps):
        if (
            steps < 1
            or len(self.ticks) != steps + 1
            or not 0 <= len(self.actions) - steps < self.horizon
        ):
            raise ValueError("missing RoboDojo step or terminal observation")
        if self.raw is not None:
            ns = (np.asarray(self.ticks, dtype=np.int64) - self.ticks[0]) * 4_000_000
            np.savez(
                self.raw / "arrays.npz",
                ns=ns,
                state=np.stack(self.states),
                actions=np.stack(self.actions[:steps]),
            )


def _result(path, index):
    result = json.loads((path / "_result.json").read_bytes())
    entry = result["details"]["0"]
    if (
        result["eval_time"] != 1
        or len(result["details"]) != 1
        or type(entry["layout_id"]) is not int
        or entry["layout_id"] != index
        or type(entry["success"]) is not bool
        or type(entry["score"]) not in (int, float)
        or not 0 <= entry["score"] <= 1
        or (entry["success"] and entry["score"] != 1.0)
        or result["success_rate"] != float(entry["success"])
        or not math.isclose(result["score"], entry["score"] * 100)
    ):
        raise ValueError("inconsistent native RoboDojo score")
    return entry


def _check_targets(manager, action, before):
    """Read the last native joint command after the ten physics substeps."""
    grippers = []
    for side, start in (("left_arm", 0), ("right_arm", 7)):
        robot = manager.get_robot_by_arm_name(side)
        arm = manager.robot_key[manager.robot_list.index(robot)]
        targets = arm.data.joint_pos_target[0].cpu().numpy()
        np.testing.assert_allclose(
            targets[robot.arm_joint_indices],
            action[start : start + 6],
            rtol=1e-5,
            atol=1e-5,
        )
        finger = targets[robot.gripper_joint_indices]
        lo, hi = robot.gripper_scale
        fraction = np.clip(action[start + 6], 0, 1)
        if robot.gripper_move["sign"] != 1:
            fraction = 1 - fraction
        value = lo + fraction * (hi - lo)
        # MetaControl.get_action limits each substep to 20% of the stroke
        # from the measured primary finger, before applying the mimic joint.
        position = before[side]
        if not math.isfinite(position) or not lo < hi:
            raise ValueError("invalid native gripper feedback")
        limit = (hi - lo) * 0.2
        value = np.clip(value, position - limit, position + limit)
        _, scale, offset = robot.gripper_move["mimic"]
        np.testing.assert_allclose(finger, [value, scale * value + offset], rtol=1e-5, atol=1e-5)
        if (
            not np.isfinite(finger).all()
            or np.any(finger < lo - 1e-5)
            or np.any(finger > hi + 1e-5)
        ):
            raise ValueError("invalid native gripper target")
        grippers.extend(finger)
    return grippers


# Keep native timing elsewhere. Applying the guard to seed 1, layout 0
# makes its final 100-step stability check fail. Layouts beyond index 0
# must still pass the full tree check in _checked_layout.
EGG_HOLDER_LAYOUTS = {
    ("fill_egg_holder", 2, 0): SAMPLE_LAYOUTS["fill_egg_holder"][2],
    ("fill_egg_holder", 2, 1): "ed7741bf38174fd380f4b81e6d2872488939278fb926be0cc0dd81a836aff0e5",
}


@contextmanager
def _egg_holder_placement(env, index, checksum):
    """Prevent premature free fall only for the verified layouts."""
    expected = EGG_HOLDER_LAYOUTS.get((env.task_name, env.eval_seed, index))
    if expected is None:
        yield
        return
    if checksum != expected:
        raise ValueError("unexpected RoboDojo egg holder layout digest")

    # 90cdf710 restores eggs, then the articulated holder, then the static
    # basket. The holder calls Kit's app.update() in the middle of placement.
    # Follow Isaac Lab's render guard for this update only, in the single
    # episode Kit child. Keep table settling and all native checks unchanged.
    from env.scene_manager.objects.articulation import ArticulationObject

    option = "/app/player/playSimulations"
    original = ArticulationObject.apply_saved_pose
    placement = None

    def place(holder):
        nonlocal placement
        if placement is not None or holder.category_name != "egg_holder":
            raise ValueError("unexpected articulation in RoboDojo egg holder layout")
        # BaseEnv creates the simulation during the first reset.
        sim = env.sim.sim
        enabled = sim.get_setting(option)
        if type(enabled) is not bool:
            raise ValueError("unknown automatic physics setting")
        before = sim.current_time_step_index
        try:
            sim.set_setting(option, False)
            if sim.get_setting(option) is not False:
                raise ValueError("could not disable automatic physics")
            original(holder)
        finally:
            sim.set_setting(option, enabled)
            if sim.get_setting(option) is not enabled:
                raise ValueError("could not restore automatic physics")
        after = sim.current_time_step_index
        if after != before:
            raise ValueError("RoboDojo physics advanced during egg holder placement")
        placement = dict(automatic=enabled, before=int(before), after=int(after))

    ArticulationObject.apply_saved_pose = place
    try:
        yield
        if placement is None:
            raise ValueError("missing egg holder placement")
    finally:
        ArticulationObject.apply_saved_pose = original
    event(
        "egg-holder-placement", seed=env.eval_seed, index=index, layout_sha256=checksum, **placement
    )


def _reset(env, seeds):
    # 72891601 spells the material prefix differently from utils.path in
    # 90cdf710. Translate only these fields of the freshly decoded layout.
    # The native resolver expands the alias without editing the pinned JSON.
    manager = env.seed_manager
    read = manager.get_seed_scene_info

    def scene(seed):
        layout = read(seed)
        for kind, field, suffix in (
            ("Garment", "visual_usd_path", r"Garment/(?:train|test)/[A-Za-z0-9]+_1K_JPG\.usd"),
            ("Fluid", "visual_mdl_path", r"Fluid/Linen_(?:Blue|Red|Yellow)\.mdl"),
        ):
            for instances in layout.get(kind, {}).values():
                for instance in instances:
                    visual = instance.get("visual") or {}
                    path = visual.get(field)
                    if isinstance(path, str) and re.fullmatch(
                        r"\$Robodojo_ASSETS/Material/" + suffix, path
                    ):
                        visual[field] = path.replace("$Robodojo_ASSETS/", "$RoboDojo_ASSETS/", 1)
        return layout

    manager.get_seed_scene_info = scene
    try:
        env.reset(seed=seeds)
    finally:
        manager.get_seed_scene_info = read


def _episode(env, case, episode, directory, expected):
    layout, checksum = _checked_layout(case, expected=expected)
    index = case["index"]
    if (
        env.config_name != "arx_x5"
        or env.task_name != case["task"]
        or env.eval_seed != case["seed"]
        or not env.eval_batch
        or env.num_envs != 1
        or env.eval_num != (25 if case["group"] == "Generalization" else 50)
        or env.robot_action_dim_info != DIMENSIONS
        or env.step_lim != case["max_steps"]
        or env.obs_manager.collect_freq != 25
        or env.obs_manager.collect_interval != 10
        or Path(env.seed_manager.seed_info[index]["scene_layout"]).resolve() != layout
    ):
        raise ValueError("RoboDojo environment differs from the planned case")
    env.seed_manager.idx = index
    seeds = env.seed_manager.get_seeds(max_count=1)
    if seeds != [index]:
        raise ValueError("unexpected native layout order")
    started = perf_counter()
    with bind_materials(env, layout), _egg_holder_placement(env, index, checksum):
        _reset(env, seeds)
    if env.unstable_nums or env.unstable_envs:
        raise ValueError("unstable or incomplete RoboDojo episode")
    garment = validate_garment(env, case, layout)
    reset = perf_counter() - started
    if not math.isclose(env.sim.physics_dt, 0.004, rel_tol=1e-6):
        raise ValueError("unexpected RoboDojo simulation rate")
    stream = env._stream_vision
    finalize = env.save_video
    advance = env.step
    grippers = []
    before_hold = {}
    recording = 0.0

    def step(*args, **kwargs):
        # On the last hold substep, sample exactly the state the upstream
        # controller will use. A later observation is already one step ahead.
        if episode.ticks and env.sim._sim_step_counter == episode.ticks[-1] + 9:
            manager = env.robot_manager
            for side in ("left_arm", "right_arm"):
                robot = manager.get_robot_by_arm_name(side)
                before_hold[side] = manager.get_end_effector_real_val(robot, env_idx_list=[0])[0][0]
        return advance(*args, **kwargs)

    def capture(env_idx, frame):
        nonlocal recording
        if episode.ticks:
            action = episode.actions[len(episode.ticks) - 1]
            grippers.extend(_check_targets(env.robot_manager, action, before_hold))
            before_hold.clear()
        before = perf_counter()
        episode.observe(env.sim._sim_step_counter, frame)
        if len(episode.ticks) == 2:
            event("first-action", index=index)
        stream(env_idx, frame)
        recording += perf_counter() - before

    def save(*args, **kwargs):
        nonlocal recording
        before = perf_counter()
        finalize(*args, **kwargs)
        recording += perf_counter() - before

    env._stream_vision = capture
    env.save_video = save
    env.step = step
    env.run_eval()
    env.seed_manager.eval_step()
    if env.unstable_nums or env.unstable_envs or not env.end_flag[0]:
        raise ValueError("unstable or incomplete RoboDojo episode")
    steps = int(env.take_action_cnt[0])
    if steps > case["max_steps"]:
        raise ValueError("RoboDojo exceeded its step limit")
    before = perf_counter()
    episode.finish(steps)
    recording += perf_counter() - before
    path = Path(env.save_dir)
    entry = _result(path, index)
    if digest(_layout_bytes(layout)) != checksum:
        raise ValueError("RoboDojo layout changed during the episode")
    tag = "success" if entry["success"] else "fail"
    video = path / f"episode_0000000_cam_head_{tag}.mp4"
    import cv2

    reader = cv2.VideoCapture(str(video))
    try:
        if (
            int(reader.get(cv2.CAP_PROP_FRAME_COUNT)) != len(episode.ticks)
            or reader.get(cv2.CAP_PROP_FPS) != env.obs_manager.collect_freq
        ):
            raise ValueError("invalid native RoboDojo video")
    finally:
        reader.release()
    shutil.copyfile(video, directory / f"{case['work_id']}.mp4")
    commanded = np.asarray(episode.actions[:steps])[:, [6, 13]]
    return dict(
        **entry,
        **({"garment": garment} if garment else {}),
        timing=dict(seconds=perf_counter() - started, reset=reset, recording=recording),
        replan_steps=episode.horizon,
        remaining_actions_discarded=len(episode.actions) - steps,
        gripper_outside=int(np.sum((commanded < -1e-5) | (commanded > 1.00001))),
        native_gripper_bounds=[float(min(grippers)), float(max(grippers))],
        steps=steps,
        instruction=episode.prompt,
        frame_count=len(episode.ticks),
        observation_count=len(episode.ticks),
        physics_steps=int(episode.ticks[-1] - episode.ticks[0]),
        layout_sha256=checksum,
        source=SOURCE,
        assets=ASSETS,
    )


def _environment(launcher, episode):
    from src.eval_client import eval_env

    # Use upstream CLI and configuration assembly. Take over at the environment
    # factory so the native retry loop cannot skip a requested layout or restart
    # the process. The parent owns retry decisions for this one work item.
    class Configured(Exception):
        pass

    def configure(config, app, resume_state):
        if resume_state is not None:
            raise ValueError("unexpected RoboDojo resume")
        raise Configured(config)

    # 90cdf710 writes the native count into the original dict *after*
    # OmegaConf copied it. Pass the count from _task.yml to the live config
    # too, or Generalization silently falls back to 50 instead of 25.
    process = launcher.process_config

    def with_count(*args, **kwargs):
        config, count = process(*args, **kwargs)
        config.eval_cfg["eval_num"] = count
        return config, count

    build = launcher.create_eval_env
    launcher.process_config = with_count
    launcher.create_eval_env = configure
    try:
        launcher.main()
        raise RuntimeError("missing RoboDojo configuration")
    except Configured as ready:
        config = ready.args[0]
    finally:
        launcher.process_config = process
        launcher.create_eval_env = build
    client = eval_env.WsModelClient
    eval_env.WsModelClient = lambda **_: episode
    try:
        return build(config, launcher.simulation_app)
    finally:
        eval_env.WsModelClient = client


def _license():
    if os.environ.get("OMNI_KIT_ACCEPT_EULA", "").lower() != "yes":
        raise RuntimeError("Isaac Sim 5.1 requires explicit Omniverse EULA acceptance")


def _simulate(case, episode, directory, report, *, expected=None):
    _license()
    started = perf_counter()
    os.environ.update(ROBODOJO_RUN_ID=case["work_id"], EVAL_NUM="native")
    kit = (
        " --enable isaacsim.replicator.behavior --enable isaacsim.sensors.camera"
        " --/app/extensions/registryEnabled=false --/app/extensions/syncRegistryOnStartup=false"
        " --/exts/omni.kit.pipapi/allowOnlineIndex=false --portable-root /tmp"
    )
    sys.argv = [
        "src/eval_client/main.py",
        "--task_name",
        case["task"],
        "--env_cfg_type",
        "arx_x5",
        "--num_envs",
        "1",
        "--enable_cameras",
        "--kit_args",
        kit,
        "--device_id",
        "0",
        "--policy_name",
        "Pi_05",
        "--port",
        "6000",
        "--host",
        "127.0.0.1",
        "--protocol",
        "ws",
        "--additional_info",
        "action_type=joint",
        "--seed",
        str(case["seed"]),
        "--headless",
    ]
    from src.eval_client import main as launcher

    try:
        with closing(_environment(launcher, episode)) as env:
            if launcher.enable_monitor:
                launcher.get_monitor().reset()
            startup = perf_counter() - started
            result = _episode(env, case, episode, directory, expected)
        result["timing"]["startup"] = startup
        # Kit may exit the process from close() when fast shutdown is active.
        # The parent checks both this report and a clean child exit.
        report(result)
    except Exception:
        # Fast shutdown can exit before Python prints the original exception.
        traceback.print_exc()
        raise
    finally:
        launcher.simulation_app.close()


def run(case, infer, directory, *, retain=False):
    """Run the selected zero-based native layout in a fresh Kit process."""
    _license()
    # Only the private socket receives this pin. Never accept it from the assignment.
    # Kit rechecks the selected bytes without rescanning all 8,070 files.
    _, checksum = _checked_layout(case)
    child_case = dict(case, verified_layout=checksum)
    with tempfile.TemporaryDirectory() as cwd:
        return run_child(__name__, child_case, infer, directory, retain, (480, 640, 3), cwd)


def _child(case, infer, raw, directory, report):
    expected = case.pop("verified_layout")
    _simulate(case, Episode(infer, raw), directory, report, expected=expected)


if __name__ == "__main__":
    serve(int(sys.argv[1]), _child)
