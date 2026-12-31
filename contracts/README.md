# 执行与产物契约

字段、枚举和结构校验由下表中的 Python 类型定义。收发双方使用同一份定义，契约层只依赖 Pydantic。JSON Schema 可从模型的 `model_json_schema()` 或联合类型的 `TypeAdapter(...).json_schema()` 生成。

| 版本与定义 | 生产方 → 消费方 | 绑定与校验 |
| --- | --- | --- |
| [API v1](api/__init__.py) | 项目用户、执行实例 ↔ [FastAPI](../apps/api/__init__.py) | `/v1/projects/{project}` 下的请求、授权、版本与结果。路由和请求模型由应用生成 OpenAPI |
| [execution/1](execution/__init__.py) | 控制面 → 执行器发任务和取消，执行器 → 控制面报进度。基准与推理执行器在 Pod 内交换观测和动作 | `ExecutionMessage` 按 `kind` 解析。各消息携带实例绑定，任务另带配置 |
| [artifacts/1](artifacts/__init__.py) | 执行器 → 控制面、数据执行器 | `Batch` 列举本批结果、来源、附件、可选轨迹、元数据快照与下一工作项 |
| [trajectory/1](trajectory/README.md) | 基准或数据执行器 → 数据执行器与数据消费者 | 轨迹引用与附属文件同版。主体另按 LeRobot 版本读回 |

契约模型拒收未知字段、未知版本和非有限值。原生文件按[轨迹契约](trajectory/README.md)和对应的基准适配器读回。增加可选字段时，先验证新消费者能按原摘要读回旧记录，再启用新写入。不得为旧回合补造观测或判定。

## 项目请求

[Database.initialize](../src/workbench/storage/database.py) 在事务锁内按序应用迁移。`schema_version` 中的已应用记录须从 1 开始连续编号，逐项匹配本版 SQL 文件原始字节的 SHA-256。只补齐未应用的迁移，有缺号、未知版本或摘要冲突时停止。`closed=True` 初建即关闭准入，已有站点须先排空并关闭。

| 顺序 | 数据库职责 |
| --- | --- |
| 001–003 | [首版结构](../src/workbench/storage/001.sql)、[Job 记录](../src/workbench/storage/002.sql)、[调度与维护](../src/workbench/storage/003.sql) |
| 004–005 | [生效模板](../src/workbench/storage/004.sql)、[数据集记录](../src/workbench/storage/005.sql) |
| 006–007 | [保护回执与恢复写入限制](../src/workbench/storage/006.sql)、[保护选择变更及回收限制](../src/workbench/storage/007.sql) |
| 008–009 | [资源来源、依赖及核验](../src/workbench/storage/008.sql)、[评测选择与有序运行映射](../src/workbench/storage/009.sql) |
| 010 | [回收意图与删除条件](../src/workbench/storage/010.sql) |

装配 `create_app(registry, verify, site=…)` 时，由 `registry` 提供项目材料目录和分桶的 S3 客户端，`verify` 核验 Bearer 凭据，`site` 提供可选的站点模板。用户身份只包含主体，权限从项目成员表读取。读者可查，编辑者可登记、创建与取消，所有者另可隐藏版本和修改保护选择。实例只按经核实的 Pod UID 和当前尝试操作本批次。参见[隔离装配样例](../tests/integration/requests/conftest.py)。以下相对路由均位于 `/v1/projects/{project}`。

1. `PUT versions/{id}/external` 仅接受库、条目和摘要。站点按项目限定可登记清单及材料或权重类型，原件缺失或变化时重新核验相同登记。成员路径按字符串升序排列且唯一，单文件版本取原始文件摘要，多文件版本取 `Manifest` 的规范摘要。
2. `PUT uploads/{id}` 预约平台材料或权重，执行实例用 `PUT batches/{id}` 预约批次。上传 ID 即项目内版本 ID。按 `Manifest.from_batch` 列出本批文件，终止和后观测图片列入附件。对每个从零计数的成员请求 `POST uploads/{id}/members/{index}`，按返回长度向限时地址 PUT 暂存字节。调用 `POST uploads/{id}/commit` 后才可按版本和摘要读取。批次提交只登记结果及核验过的文件，轨迹可用性还需[独立读回](#批次读回)。
3. `PUT requests/{key}` 固定配置、资源需求和原生来源版本。预先提供的来源文件须在绑定的材料清单内。同批生成的原生记录无需填入 `sources`，按[同批来源](#批次读回)核验。用 `GET runs/{id}` 查询已提交批次及续跑位置，`POST runs/{id}/cancel` 按[取消规则](../docs/architecture.md#任务生命周期)处理。未派发时直接取消，存在在途实例时先持久化意图。
4. 提交响应不明时，先查原版本或运行，沿用原 ID 和清单重试。只在原键缺失时补传。摘要或条件冲突时保留现场，身份失效后停止写入。按[受控发布](../docs/architecture.md#业务版本与对象发布)核验完成后再登记。
5. 启用[后台调度](../docs/delivery.md#单节点后台调度)后，创建请求可附带 `interactive=true`。同键重放不得修改优先级。对已上传的单文件材料，可用 `PUT inspections/{key}` 传入 `Version`，由 CPU 统计 1 字节至 1 MiB 的字节分布。用 `GET runs?limit=20` 倒序查询，每页 1 至 100 项，续页传入 `before=<末项 seq>`。`GET runs/{id}/status` 返回暂停意图、维护状态、未决上传和最近 20 次准备或执行记录。`POST runs/{id}/actions/{action}` 支持 `pause`、`resume` 和 `retry`。恢复或重试前须核清在途尝试和未决上传。
6. 先查版本详情中的产生运行、使用方和保护选择。`DELETE versions/{id}` 只隐藏版本。`protected` 表示禁止回收，平台上传的材料和权重默认选中，不证明已有跨盘副本。[回收](../src/workbench/execution/retention.py)须先按[保留规则](../docs/architecture.md#业务数据保留与回收)排除在途写入、故障保留和恢复点引用。暂存授权 5 分钟，预约 24 小时，过期后另留 5 分钟宽限。未登记上传须明确确认放弃，提交竞争或删除失败时按原 ID 重查。所有者用 `PUT versions/{id}/collection?discard=false` 登记已就绪版本的暂存清理。释放已隐藏版本须另传 `&release={版本的 sha256}`，明确放弃未登记上传只传 `discard=true`。202 表示已入队。后台再次核对意图、保护轮次、权限和引用。已开始的释放或放弃不接受相反请求。若放弃排队后登记先完成，后台只确认过时请求，保留已登记版本。旧队列中若有正在释放的版本被误记为放弃，由所有者核对原摘要后重新提交释放。隐藏及保护变更不会使旧的清理请求获得释放权，受阻原因保存在数据库的 `collection.reason`。

`GET protection` 返回项目[保护回执](api/protection.py)。`Inventory.protected` 是当前选择，回执按版本、摘要和选择代次核对，区分 `unprotected`、`pending`、`protected`、`incomplete`。重新选择不会沿用上一代回执。`scope` 表示 `none`、`evidence` 或 `full`，与读回状态分开。原生运行的项目所有者用 `PUT runs/{run_id}/protection` 提交 `BatchChoice`，带批次版本及摘要、所见 `epoch` 和目标范围。仅本批含原生来源的策略评测允许单独选择证据，不含普通录像。变更冲突时重新读回，不重放旧选择。[恢复点](../docs/recovery.md#一致性恢复点)另行核验。

### 资源与权重

[资源接口](../apps/api/assets.py)按 `kind=material` 或 `weights` 查询。`GET assets/catalog` 用 `page` 分页列出可登记的外部条目，`GET assets` 用 `after` 续查业务版本。两者均支持 `q` 和 `limit`。`PUT assets/{version}/external` 以 [Registration](api/assets.py) 固定类型、外部引用和私有材料的保护选择。

- 版本登记人或项目所有者可用 `PUT assets/source` 追加一次来源说明，按版本 ID 排序列出带摘要的依赖。相同内容可重发，拒绝改写、不可用依赖和依赖环。模型系列、训练说明只适用于权重，声明本身不授予评测资格。
- `GET assets/{version}/detail?sha256=…` 返回当前引用和可执行操作。`POST assets/{version}/check?sha256=…` 重新核验文件。所有者用 `POST assets/decisions` 提交版本、操作和详情中的 `review` 摘要。条件变化时先重读详情。`release` 仅申请回收，引用方尚未释放时仍保护依赖。见[资源服务](../src/workbench/resources/assets.py)。

### 原生评测请求

1. 从 `GET benchmarks` 读取站点 `binding`、[Program](api/evaluation.py) 及可选的 [Profile](api/trial.py) 摘要。每项协议固定修订、适配器、参考权重摘要和场景清单。安装配置另绑定实际权重、归一化、环境、布局和角色启动规格。目录保留不可用原因，提交时再次核对权限、绑定及输入版本。参考摘要匹配不证明训练条件或官方成绩。
2. `PUT evaluations/{key}` 只接收 [Selection](api/evaluation.py)。同一基准选 1 至 3 个不同的配置摘要和 1 至 252 个不重复的 `(group, task, seed)`。每项 `count` 选择从第一个回合开始的非空前缀，不超出该场景上限。`retain` 留空或指定前缀内一个从零计数的回合。`interactive=true` 仅限单配置、单场景、单回合。通用 `PUT requests/{key}` 拒绝携带 `config.evaluation` 的请求。
3. [提交事务](../src/workbench/execution/evaluations.py)按场景顺序、再按所选配置顺序创建所有匹配运行。每项所选场景和配置都须至少匹配一次。整个选择成功后返回 `key` 和有序的 `runs`。同一主体在同项目下以相同键和规范请求重发时返回原运行 ID，改顺序或留存项须换键。用 `GET evaluations` 按 `before` 和 `limit` 分页，`GET evaluations/{key}` 查报告。`GET runs` 用 `evaluation_key`、`benchmark`、`scenario_group`、`scenario_task` 标识关联，非评测项可为空。暂停、取消、恢复和重试按运行 ID 操作。
4. `runs` 和 `groups` 统计已提交回合，`missing` 与 `native_failures` 分列。无有效回合时成功率、平均分为空。`native` 按[协议覆盖](../src/workbench/benchmarks/evaluation.py)另列任务格，未齐全的格子保留计数，分数为空。历史协议无法按当前清单映射时返回空表。完整排程、完整覆盖和成绩核验须分开判断。协议范围见[评测排程](../docs/architecture.md#评测排程)。

跨权重对照要求 `comparison` 非空且一致，并核对权重摘要确实不同。比较键保留协议、环境、角色镜像、控制及推理设置、计划前缀和按序提交的[场景与指令证据](trajectory/README.md#评测回合)，排除权重、归一化、启动文件引用与留存选择。无有效结果或缺少必要证据时返回 `null`。用时、成功和得分不参与匹配。边界与幂等性见[评测请求测试](../tests/integration/requests/test_evaluations.py)。

### 原生生产请求

启用后台调度后，项目成员用 `GET production` 查询[站点操作](api/production.py)。不可用项返回原因。可用项返回单条示范参数及[整项绑定](api/trial.py)摘要，包含材料、角色镜像和运行请求。用 `PUT production/{recipe}/{key}` 提交，沿用项目请求的幂等规则。换配置后先刷新目录。调用方不能传入路径、脚本或镜像。[生产目录](../src/workbench/benchmarks/production.py)对无生成入口的 RoboDojo 返回不可用原因。

- 每个请求只有一个工作项 `demo-0`。动作来自 `operator` 或 `script`。角色为 `benchmark` 和 `data`。`protocol.sha256` 取 `production/1` 的 `Recipe` 规范摘要，路径参数 `recipe` 填目录返回的整项 `Production` 摘要 `digest`。扩增另绑定一个训练父示范的原生文件和 `TrainingParent`。文件及判定见[生产示范](trajectory/README.md#生产示范)。
- 仅 LIBERO 在线示范接受人工控制。创建人读取 `GET runs/{id}/preview`，按 `POST runs/{id}/control` 依次发送 `start`、`step` 和 `finish`。只有步进带七维有限动作，各分量在闭区间 `[-1,1]`。命令绑定当前尝试、下一序号和 Unix 毫秒失效时间，剩余有效期至多一秒。预览包含当前阶段、已执行步数、上限、已确认序号和 JPEG 画面。409 或响应丢失时先重读，禁止重发旧动作。
- 仅绑定的存活 Pod 调用 `POST runs/{id}/exchange`。首帧从预览、序号 0、步数 0 开始。重复轮询不改变序号。收到命令后用下一帧确认，只有步进增加步数。最后一帧为 `sealed`。录制结束与发布成功分别判定，未提交批次不能作为数据集输入。

### 数据集请求

启用后台调度后，沿用项目权限、请求键和批次发布规则。数据结构见[数据集契约](api/datasets.py)，内容检查和交付文件见[轨迹组合](trajectory/README.md#质检与交付包)。

1. 用 `GET datasets` 查询可用轨迹和已提交的检查、交付版本。用 `PUT datasets/quality/{key}` 传入有序的 `items`，每项固定 `version` 和 `work_id`，一次选 1 至 64 条不同记录。可附正数 `action_limit`。服务端从本项目可读的已提交回合解析文件与源配置，调用方不能指定路径。
2. 由 `GET runs/{id}` 获取结果版本，用 `GET datasets/{version_id}?sha256=…` 查看回合与逐项检查。用 `PUT datasets/export/{key}` 指定质检版本 `review`、从零计数的有序 `indices` 和交付名称 `name`。更换选择时另用新键。运行固定源版本，交付另引用质检版本。已隐藏、不可用、越界或不兼容时停止，重新核对目录与报告。
3. 运行配置的唯一工作项为 `quality` 或 `export`，指令为服务端计划摘要。仅当前绑定实例可按计划序号和成员序号读取 `GET dataset-inputs/{index}/{part}`。结果为一条数据处理记录，步数表示处理回合数。批次中的单个 `Source` 指向第一条输入的 Parquet，完整输入以计划为准。发布前核对执行绑定、报告及归档摘要，随批次事务登记。没有新增原生轨迹。
4. 用原版本清单下载成员。先查 `GET versions/{version_id}` 的引用与保护状态。所有者用 `PUT versions/{version_id}/protection?enabled=true&sha256=…` 选择保护，撤销时将 `enabled` 设为 `false`。工作台只对已交付版本提交带摘要的选择。保护和交付互不触发。

[请求集成测试](../tests/integration/requests/test_datasets.py)覆盖范围、绑定、报告事务、回收与权限变化。

## 运行与消息

[配置摘要](execution/__init__.py)覆盖任务、环境、协议、各角色镜像和启动规格、控制布局、动作来源、推理设置和有序工作项。形状由通道数、相机尺寸和动作窗口确定。启动时应将生效配置与任务摘要比对。[静态任务](../tests/fixtures/task.json)的版本、镜像和权重引用均为合成标识。

- 对经校验的记录按[公共编码](__init__.py)输出 UTF-8 JSON，字段名递归排序，保留数组次序，无额外空白。先按模型序列化规则处理默认值和空值。为保持旧摘要，空的 `Trial.production`、`Trial.evaluations` 以及缺省的 `Inputs.inventory`、`Inputs.directory`、`RunConfig.evaluation`、`Result.measurement`、`Measurement.scene_sha256` 和 `Measurement.initial_state_sha256` 均省略。不要对全部字段统一删除空值。配置和批次分别对规范字节串取 SHA-256。文件按原始字节核对长度和 SHA-256。摘要使用小写十六进制。
- 项目、运行、尝试、Pod UID 和配置摘要共同定位实例。[身份核验](../docs/architecture.md#实例身份与双容器退出)由调用方负责。进度序号在实例和角色内递增，进度不计作已提交结果。取消后的提交按[生命周期](../docs/architecture.md#任务生命周期)裁决。
- `Observation` 关联原生载荷摘要，载荷沿用选定的原生接口。`ActionChunk.check_response` 对照当前请求检查实例、工作项、重置标识、步序、观测摘要和动作矩阵形状。重置后换标识、丢弃未执行动作。训练轨迹只记录实际执行量。

[固定闭环试验](api/trial.py)从 `GET /trial` 取得 `default` 和 `selected` 两种样例模板。准备和执行 Pod 均由[服务端](../apps/api/trial.py)复查投射令牌，等待绑定时返回 425。

- 准备 Pod 用 `GET /preparation?include_inputs=true` 取得 Pod UID（`pod`）、输入摘要（`key`）和 [Inputs](api/trial.py) 快照（`inputs`）。后台任务使用入队时保存的模板，前台单次试验使用该次站点模板。访问原件或缓存前，须核对 Pod UID，且快照摘要、`key` 与 Job 固定的 `BUNDLE_KEY` 三者一致。省略参数时仅返回 `pod` 和 `key`，兼容已派发的旧准备进程。
- 执行 Pod 从 `GET /instance` 取得绑定、留存项和本地核对信息，按任务另取 `recipe`、`dataset` 或 RoboTwin 评测的 `start_seed`。使用[环境索引](api/trial.py)时，响应另含 `inventory`，仅给出索引文件记录和成员总字节数。`sizes` 仍只列直接成员。先更新 API，再启用新版仿真角色，才能按绑定的环境摘要核验本地索引，逐项检查路径、类型和长度。CPU 准备时校验所有文件内容。执行时发现缺件以 44 退出，后台调度对每个运行的输入或镜像缺失合计最多自动重备一次。
- 仿真与策略间的[本机连接](../workers/common/session.py)按段发送，每段以四字节大端长度开头，长度为 1 字节至 1 MiB。提前断开时结束会话。
- [LIBERO 固定闭环](../workers/benchmarks/libero.py)的观测头后跟 OpenPI 客户端编码的载荷，动作响应沿用同一游标。按回合发送 `batch` 或整次发送 `finish`。
- [原生评测](../workers/common/evaluation.py)使用独立报文。JSON 头含实例绑定、回合索引、控制步、指令和逐段摘要。按基准形状发送小端浮点状态与 RGB8 图像。JSON 响应回传观测头摘要和动作矩阵。[策略端](../workers/policies/evaluate.py)按协议种子、回合索引和控制步初始化 PCG64 噪声，按槽检查指令和游标。[仿真端](../workers/benchmarks/evaluate.py)按批发送 `seal` 及有序的原生 JSON 摘要，策略端核对后启动 CPU 发布进程。发布后还有工作时经 `GET /boundary` 核对下一工作项，可继续则回复 `continue`。本次实例结束时回复 `committed`，由仿真端发送 `stop`。
- [原生生产](../workers/benchmarks/produce.py)由仿真端写入共享目录，最后原子改名生成 `sealed`。[数据端](../workers/data/production.py)收到 `yield` 时退出，否则核对原生 JSON 的摘要、实例和配方再转换发布。封口标记只用于实例内交接。

## 批次读回

1. 按[顺序校验](../src/workbench/execution/batches.py)处理同一运行内从零开始的批次。已提交前缀由调用方提供，精确重发返回原记录，同号异内容、工作项乱序、角色边界不齐、续跑位置错误或失效实例新增提交均拒绝。样例按工作项种子和初始条件从回合边界重建。
2. `Source` 按版本、文件、回合与左闭右开的步区间定位。清单成员使用快照内的 POSIX 相对路径。只在受控且不可并发改写的目录中核对文件，拒绝符号链接。预置来源另与请求中的来源版本及其清单核对。对于[同批生成的来源](../src/workbench/execution/runs.py)，先确定上传 ID，按全批文件清单生成该 ID 的版本。来源须引用这个版本及本批附件，`episode` 取工作项在运行中的零基序号，步区间为 `[0, steps)`。原生文件内部的示范名和轨迹集中的回合序号可与该值不同。
3. [评测校验](artifacts/evaluation.py)逐批核对步数、终止、分数、推理请求数、原生时钟、种子及留存附件，并将 `Measurement` 与原生 JSON 对照。LIBERO 的 20 槽向量运行只接受一次完整提交，其他原生评测按回合提交。恢复从已提交前缀之后开始，RoboTwin 续用最后一项的 `next_seed`。成功回合的 `score` 为 1。RoboDojo 失败时保留原生成绩，其他基准失败为 0。原生失败可以提交，未完成的回合不补结果。
4. [轨迹检查](../workers/data/trajectory.py)使用已提交前缀中最新的轨迹元数据及各批固定的回合文件。检查失败时保留上次已确认的前缀。无轨迹的原生结果按对应留存规则提交。
5. `GET runs/{id}` 的每项 `Submission.sha256` 核对批次，`version.sha256` 核对内容版本。批次 JSON 和另存的运行回执 `run.json` 均不作为自身的清单成员。`attachment_state` 记录版本状态。读取文件还须检查 `GET versions/{id}` 的 `state` 和 `available`，按 `GET versions/{id}/members/{index}?sha256=…` 传入版本摘要并核对成员。历史结果可查不保证附件齐备，隐藏、回收或缺件时不能据此宣称已完成[独立读回](trajectory/README.md#已发布版本核验)。

[集成样例](../tests/integration/test_readback.py)用静态目录和内存中的批次前缀演示以上约束。[对象发布](../docs/architecture.md#业务版本与对象发布)、持久化事务与实例授权由业务入口另行执行。
