# 轨迹数据契约

## 存储与读取

固定频率的平台轨迹使用 LeRobot Dataset v2.1 主体及配套附属文件，目标兼容[原版 OpenPI 固定的依赖](https://github.com/Physical-Intelligence/openpi/blob/215abfb217dbac7d5f1273282331b9b1866c0479/pyproject.toml#L70)和[对应版本的读取器](https://github.com/huggingface/lerobot/blob/0cf864870cf29f4738d3ade893e6fd13fbd7cdb5/lerobot/common/datasets/lerobot_dataset.py#L77)。训练侧可单独读取主体。交付包沿用 v2.1，首版不提供通用 HDF5 导出。

[原生评测请求](../README.md#原生评测请求)默认保留逐回合判定、原生计分证据和预览录像。每个运行可预选一个回合另存观测与动作，RoboTwin 评测仅保留原生变频记录。缺少原始观测和动作时不得从录像还原训练数据。[原生生产请求](../README.md#原生生产请求)每条示范都须有原生文件和可读的平台轨迹。

| 内容 | 生产与消费 |
| --- | --- |
| 基准原生文件 | 基准执行器原样保留上游要求的 HDF5 等文件，供计分、回放与复核。具备完整记录时可重新转换 |
| 平台主体 | 基准执行器或 `workers/data/` 每次指定一方转换。API 与前端只消费已发布的转换结果及索引，无需基准专用读取器 |
| 附属文件 | 与主体同版发布，保存训练接口未表达的时间、反馈、末步观测和来源。放在 LeRobot 数据集根目录之外，避免被上游读取器作为额外回合枚举 |

## 主体

遵循[上游目录及元数据定义](https://github.com/huggingface/lerobot/blob/0cf864870cf29f4738d3ade893e6fd13fbd7cdb5/lerobot/common/datasets/utils.py#L49-L57)。每回合一个 Parquet 文件。`meta/` 下的 `info.json`、`tasks.jsonl`、`episodes.jsonl` 和 `episodes_stats.jsonl` 随版本发布。每个可独立读取的集合固定机器人配置、特征定义、相机布局和控制频率。

| 字段或通道 | 语义 |
| --- | --- |
| `episode_index`、`frame_index`、`index` | 集合内回合、回合内控制步及集合内行号，分别从零连续编号。来源身份独立于这些编号 |
| `task_index`、`timestamp` | 任务索引指向指令。时间以秒计，取步号除以声明的 fps，回合重置时归零 |
| 状态、动作 | 主通道采用 `float32` 向量。按布局声明顺序、形状、单位、参考系、控制模式及含义，区分绝对量、增量和速度。按臂区分关节、末端和夹爪。只记实际下发的指令，控制器缩放、裁剪后的量或实际达到的位置另行标识 |
| 相机图像 | 每台相机独立的 `image` 特征。RGB、每通道 8 位、H×W×3，原始分辨率，逐帧无损 PNG，压缩级别 6，禁用调色板量化。图像嵌入回合 Parquet，训练主体不使用有损视频 |

状态与动作优先按 m、rad、m/s、rad/s 表示，保留原单位及转换关系。姿态声明变换方向与四元数顺序。无量纲指令保留原定义与范围。特征名及映射匹配选定的 OpenPI 数据配置，例如 [LIBERO 样例](https://github.com/Physical-Intelligence/openpi/blob/215abfb217dbac7d5f1273282331b9b1866c0479/examples/libero/convert_libero_data_to_lerobot.py#L43-L90)的 `image`、`wrist_image`、`state` 和 `actions`。附属记录按相机声明来源、编码和已有损失。当前 `calibration` 可能只有原生相机说明，依赖内外参的用途须另核对标定数据。深度图另记尺度与无效值。

**数据划分以附属记录为准。** [运行内转换](../../workers/data/libero.py)对固定频率原生评测使用 `<基准>-eval-v2`，在计算文件摘要前把 LeRobot 的 `info.json.splits` 写为 `eval`。旧版 `<基准>-eval-v1` 和 OpenPI 示例沿用写入器的默认 `train` 行区间，不能据此授予训练用途。旧文件按原摘要读回。质检按 `Sidecar.split` 区分 `eval` 和 `train`，交付包按实际划分重写索引。基准自身的场景划分（如 RoboCasa365 的 `pretrain`）单独核对。

## 时序与附属文件

- 第 `i` 行使用下发动作前已经可用的观测，动作在 `[t_i, t_{i+1})` 生效。后观测的采集时刻不得早于 `t_{i+1}`。省略 `post` 时，下一行的前观测必须满足这个条件。若下一行采集过早或与实际后观测不同，须显式提供时序正确的 `post`。终止观测单独保存或标明缺失原因，不补虚假动作，不跨回合关联。
- 按稳定轨迹 ID、回合及步号关联附属记录。附属清单标明契约版本、文件位置、长度与摘要。保留原始时间戳、时钟与单位，用相对回合起点的整数纳秒标记采集、可用和执行时刻。记录异步对齐误差、丢帧、裁剪及重采样规则。不能可靠对齐到固定频率时保留原生记录，禁止直接标为训练可用。
- 保留实际提供的高频反馈及量测来源。接触数据注明对象、位置、方向、力（N）与力矩（N·m）。区分策略可见信息、控制器反馈和仅用于生成或判定的仿真真值。缺失项注明原因，禁止补零或推测成功。
- 按[批次来源](../README.md#批次读回)关联业务版本、文件摘要、回合与步区间。用 `config_sha256` 回查任务、环境、布局和初始条件，用 `Result` 回查终止与原生判定。附属记录的 `parent_id`、`processing_version` 和 `split` 分别标明父轨迹、转换版本与数据划分。

## 评测回合

以下约定用于含 `config.evaluation` 的运行。令 `w` 为工作项 `episode-{i}`，`n` 为实际下发的动作数。每回合发布 `w.json` 和 `w.mp4`。JSON 绑定运行实例、场景、回合序号、实际权重摘要和指令，包含原生判定与时序。未留存回合的 `Source.member` 指向 JSON。留存时按[转换入口](../../workers/data/evaluation.py)改为下列来源。

- LIBERO、RoboCasa365 和 RoboDojo 指向 `w.npz`，另生成主体和标明 `split=eval` 的附属文件。主表恰有 `n` 行，最后一次动作后的状态与 PNG 存入末观测。实际指令取回合 JSON。工作项名称、`Source.episode` 和 LeRobot 集合内的 `episode_index` 分别核对。只留存第 4 个回合时，三者依次为 `episode-3`、3 和 0。
- RoboTwin 指向 `w.zip`，内含 `arrays.npz` 以及从 `frame-0.npz` 到 `frame-{n}.npz` 的逐相机 RGB。保留变频间隔和末观测，`trajectory` 为空，不进入固定频率轨迹目录。
- 两种来源的数组均含 `ns`、`state` 和 `actions`。`ns` 为非负、严格递增的 `int64` 纳秒值。时间和状态各有 `n+1` 项，动作有 `n` 项，按[评测布局](../../src/workbench/benchmarks/evaluation.py)校验列数与有限值。重规划窗口内未下发的动作不写入。MP4 的 `frame_count` 与 `observation_count=n+1` 分开核验。

| 基准 | 初态与重置证据 | 记录时钟与录像 |
| --- | --- | --- |
| [LIBERO](../../workers/benchmarks/libero_eval.py) | `native_seed` 为协议种子加回合序号。`initial_sha256` 核对选定仿真初态的原始数组字节。首次推理使用 `set_init_state` 的观测，留存时用 `w-initial.npz` 单列 `sim_state`、`ns`、8 维状态与两路 128×128 图像 | 五次零控制后才执行首条策略动作，`ns[0]=settled_ns=first_decision_ns+250000000`。主表首行保存稳定后的执行前观测，之后每步 50 ms。录像有 `n` 帧 |
| [RoboCasa365](../../workers/benchmarks/robocasa.py) | 从指定种子连续重置到所选回合，核对 `split=pretrain`、`layout_id`、`style_id` 及实际初态摘要。16 维机器人状态不能单独确定物体位置。12 维指令保留夹爪和底盘模式离散化前的值 | `initial_simulation_ns` 记首步前仿真时钟，数组从该时刻归零，每步 50 ms。录像有 `⌊n/2⌋+1` 帧 |
| [RoboTwin](../../workers/benchmarks/robotwin.py) | 保存连续筛除的种子与原因、实际通过专家筛选的 `native_seed` 及 `next_seed` | 从零累计物理步，每个间隔为 4 ms 的正整数倍。10 fps 仅用于录像，成功时 `n+1` 帧，失败时 `n` 帧 |
| [RoboDojo](../../workers/benchmarks/robodojo.py) | `layout_id` 与回合序号一致，`layout_sha256` 核对场景布局文件，结束后再次核对 | 从零累计物理步，每个动作 10 个 4 ms 物理步。25 Hz 固定频率，录像有 `n+1` 帧 |

RoboCasa365 1.0.1 使用 robosuite 1.5.2 的原生重放表示。在最终重置后、首动作前，用 SHA-256 依次散列字节前缀 `b"robocasa365/1.0.1/reset/1\x00"`、以 UTF-8 编码的模型 XML 的 SHA-256 摘要（32 个原始字节），以及 `sim.get_state().flatten()` 的小端 float64 字节。展开顺序为仿真时间、`qpos`、`qvel`。结果为 `initial_state_sha256`，只存摘要，不能据此重建物体位置。

[原生校验](../artifacts/evaluation.py)把指令、计数、耗时和判定写入 `Measurement`。其中 `scene_sha256` 取 LIBERO 初态摘要、RoboDojo 布局摘要或 RoboCasa365 的 `[split,layout_id,style_id]` 紧凑 JSON 的 SHA-256。RoboCasa365 另需 `initial_state_sha256`，RoboTwin 使用筛选后的种子。旧记录缺少必需的对照证据时仍保留已提交判定，禁止据任务名或相同种子补作跨权重对照。

`timing.seconds` 记录回合经过时间，含重置、等待策略、录像和适用的专家筛选，排除仿真器启动与结果提交。报告对串行回合累加已提交时间，LIBERO 向量批从共同起点计到最晚一个槽结束。该值不能替代仿真时钟、录像时长或端到端运行时间。

## 生产示范

[原生生产](../../src/workbench/benchmarks/production.py)按一个配方生成单条 `demo-0`。同批发布 `demo-0.hdf5`、`demo-0.json`、`demo-0.npz`、`demo-0.mp4` 和标准轨迹。脚本生成还须发布 `generator.log`，日志可能没有末尾统计，判定须回查原生文件与回合 JSON。`Source.member` 指向 HDF5，JSON 保存实例、配方、实际步数及终止原因。NPZ 保存 `n` 条动作和 `n+1` 个区间边界 `ns`，录像每个控制步一帧。附属文件使用 `split=train`，实际任务指令取固定工作项。

| 来源 | 原生证据与检查 | 时钟与末观测 |
| --- | --- | --- |
| [LIBERO 人工示范](../../workers/benchmarks/capture.py) | HDF5 的 `data/demo_1` 逐步核对执行前仿真状态和动作。NPZ 另存逐步 `native_success`，末尾连续 11 步为真才判成功。人工结束、步数上限和时限分别保留 `operator_stop`、`step_limit` 和 `time_limit` | 20 Hz。取 MuJoCo 仿真时刻，人工操作间隔不写入仿真时钟。两路 256×256 图像，另存末观测 |
| [RoboTwin 专家](../../workers/benchmarks/generate.py) | 从 0 开始原生种子筛选，记录入选种子、筛除数、指令和场景。按双臂关节及夹爪顺序读取 14 维状态和指令，核对下一状态与前一动作。相机按原生解码器读 JPEG，附属记录标明已有损失 | 核对 `additional_info/frequency` 为 15 Hz。按原生帧号除以频率换算纳秒，仅有动作前观测 |
| [RoboCasa365 MimicGen](../../workers/benchmarks/generate.py) | `data/demo_0` 对应唯一父示范，两段 `src_demo_inds` 和逐步 `src_demo_labels` 都应指向 0。核对 16 维状态、12 维动作与三台相机。按原生成功或失败文件及 `important_stats.json` 确认仅一次有效尝试，统计保存在回合 JSON 中 | 对照声明频率检查 `states[:, 0]` 的 MuJoCo 秒数。若有 `control_freq` 还须相等，若无则至少两步。按帧号换算纳秒，仅有动作前观测 |

脚本示范的最后一个时间边界按频率计算，`terminal_missing` 标明原生文件缺少动作后图像与状态。不得重复末帧补成末观测。生产的 `native_result` 保留原生原因，成功对应 `terminated`，其余对应 `truncated`。原生失败与采集、转换或上传故障分开处理。

RoboCasa365 的[输入绑定](../api/trial.py)以 `source.hdf5` 摘要作为初始条件，`parent.json` 绑定训练来源、任务、父轨迹 ID 和同一摘要。`parent_id` 指向该父轨迹。配方种子只约束生成器接收的参数，不能保证原生准备阶段的槽位选择或重置时的物体位置逐次相同。复核时比较各自的 HDF5 初态、`ep_meta`、动作和生成统计，不能用相同配方的另一条结果替代。

## 批次与交付

已提交的回合文件保持不可变。批次清单关联主体、附属文件和原生引用，按已提交前缀生成一致的元数据快照，不并发追加同一份已发布索引。临时文件遵循[批次提交规则](../../docs/architecture.md#分批执行与续跑)。同批要求留存时，转换失败时整批停止发布。已提交批次的评测判定仍保留，后续读回或质检失败另记。

数据集组合先保存回合清单与映射，交付或训练需要时再生成完整副本。原件、编码临时帧与交付副本按同时占用量计入[各卷峰值](../../docs/delivery.md#容量与保留)。生成时只合并兼容的特征与频率，重建索引、统计和来源映射。按目标模型配置核对观测、指令、状态和动作窗口，缺项时标明适用限制。预览录像仅供展示。交付前按[组合与导出](../../docs/architecture.md#组合与导出)检查独立读回。

### 质检与交付包

[质检执行器](../../workers/data/datasets.py)核对输入成员摘要、来源区间、逐帧索引、时钟、图像、状态和动作。非有限数值或结构错误标为 `invalid_data`，时序错误标为 `alignment`。记录所有动作分量的最大绝对值。设有上限且超限时标为 `action_limit`，不同量纲的轨迹应分别设置。原生失败和手动停止仍可保留，检查通过不构成成功判定。

内容指纹按布局、逐帧小端 float32 状态和动作、各相机解码后的 RGB 顺序计算 SHA-256，不含任务名、版本号或回合序号。重复项指向本次首条相同内容，组合时最多保留一份。按父示范标识分组，缺少父示范时用轨迹标识。同组或同内容跨划分时，报告标记 `split_conflict`。交付只接受无异常、布局完全相同且同属 `train` 或 `eval` 的轨迹。[登记服务](../../src/workbench/datasets/service.py)在提交请求和发布结果时复查项目中已知的划分。旧版记录只有经检查后才补登记，内容指纹也只覆盖已检查项。

`report.json` 按输入顺序记录检查，交付时另附 `dataset.zip` 的长度与摘要。执行器按选择重新检查并写出以下文件。

- `lerobot/` 只含主体。工作项可以重名，按选择顺序重排回合和全局帧索引，按指令首次出现顺序生成任务表，重新计算逐回合统计。保留原有划分。
- `sidecars/{序号}.json` 从零编号。保留轨迹标识、源配置、时钟与反馈，重定位图像并核对摘要。训练读取器只打开主体目录。
- `lineage.json` 保存[交付计划](../api/datasets.py)，第 i 项对应新回合 i。保留筛选阈值、质检版本与原序号、检查记录、运行与任务版本、原生引用及结果。原始文件仍从源版本读取。
- `contents.json` 按 [Manifest](../api/__init__.py) 列出包内其余文件的路径、长度和摘要。先核对整包摘要，再在空目录核对清单。读回方法见[独立测试](../../tests/integration/test_datasets.py)。

## 固定频率读回

[trajectory/1](__init__.py) 覆盖原生固定频率、同一纳秒时钟、逐步对应的 RGB 轨迹。快照下的 `lerobot/` 只放主体和元数据，`sidecars/` 保存与各回合配对的 JSON、终止图像和必要的后观测。[批次](../README.md#批次读回)提供原生区间、终止原因和原生判定，按工作项回查初始条件、任务与环境。状态、动作及相机按运行配置的声明顺序解析。

附属记录保存时钟原点和采集原始值。采集、可用和施加依次发生，允许同刻。采集和执行分别对照首步与声明频率，容许整数换算产生的 1 ns 舍入差。反馈按时间排序且落在对应动作区间内。无法可靠对齐、需异步重采样或另有深度、接触通道时，保留原件，补充映射并验证读取器后再开放相应训练用途。

[读回样例](../../tests/integration/sample.py)用固定版本 LeRobot 写入草稿，每批复制独立快照，仅供小样例使用。[检查入口](../../workers/data/trajectory.py)核对文件、索引、统计字段与计数、时序及图像格式。[独立测试](../../tests/integration/test_readback.py)还通过 LeRobot 和 OpenPI 的 `create_torch_dataset` 逐行核对指令、动作、填充掩码和像素。运行方式见[开发与测试容器](../../docs/delivery.md#开发与测试容器)。

### 已发布版本核验

读回以受控的独立快照为输入。在 `/snapshot` 下保留原始运行回执 `run.json` 和按版本清单取得的成员，原始帧另放。用独立取得的运行 ID 和回执原始字节 SHA-256 核对身份。隔离测试目录中的中间文件、控制消息和临时帧不会自动成为业务版本成员。

- [评测读回](../../tests/e2e/evaluation_readback.py)检查已完成运行、已知协议与布局、全部批次及来源、原生判定、录像解码帧数和文件集合。RoboTwin 单独核对 ZIP、相机和物理时钟。固定频率留存用 LeRobot、OpenPI 读回，提供 `--original` 时另核对原始数值文件和逐帧像素。未提供原始帧时，只能证明发布内容内部一致。历史协议可查不代表当前读取器接受其布局。
- [生产读回](../../tests/e2e/production.py)的已发布模式同时需要 `--original`、`--run-id`、`--sha256`。保留仿真端的 `sealed`、原生 HDF5 和 `frame-0-{i}.npz` 作为独立对照，核对发布清单、配方、录像、时钟、LeRobot 指令、动作、状态、相机和可用的末观测。无参数模式会重新转换仿真输出，只用于隔离副本。

读回失败时报告出错的版本、成员和回合，保留原始回执与已提交判定。不得从录像补帧、用重跑样本覆盖或仅凭保护选择认定附件已恢复。
