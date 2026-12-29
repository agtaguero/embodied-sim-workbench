# 执行与产物契约

字段、枚举和结构校验由下表中的 Python 类型定义。收发双方使用同一份定义，契约层只依赖 Pydantic。JSON Schema 可从模型的 `model_json_schema()` 或联合类型的 `TypeAdapter(...).json_schema()` 生成。

| 版本与定义 | 生产方 → 消费方 | 绑定与校验 |
| --- | --- | --- |
| [API v1](api/__init__.py) | 项目用户、执行实例 ↔ [FastAPI](../apps/api/__init__.py) | `/v1/projects/{project}` 下的请求、授权、版本与结果。路由和请求模型由应用生成 OpenAPI |
| [execution/1](execution/__init__.py) | 控制面 → 执行器发任务和取消，执行器 → 控制面报进度。基准与推理执行器在 Pod 内交换观测和动作 | `ExecutionMessage` 按 `kind` 解析。任务携带配置，其余消息携带绑定 |
| [artifacts/1](artifacts/__init__.py) | 执行器 → 控制面、数据执行器 | `Batch` 列举本批结果、来源、附件、可选轨迹、元数据快照与下一工作项 |
| [trajectory/1](trajectory/README.md) | 基准或数据执行器 → 数据执行器与数据消费者 | 轨迹引用与附属文件同版。主体另按 LeRobot 版本读回 |

各版本只接受本行定义，未知字段、未知版本和非有限值拒收。升级先用旧样例验证新消费者，再启用新写入。当前首版没有更早的工作台格式。

## 项目请求

通过 [Database.initialize](../src/workbench/storage/database.py) 依次应用[首版结构](../src/workbench/storage/001.sql)、[Job 记录](../src/workbench/storage/002.sql)、[调度与维护](../src/workbench/storage/003.sql)、[生效模板](../src/workbench/storage/004.sql)和[数据集记录](../src/workbench/storage/005.sql)。已有库只补齐未应用的迁移，同一结构可重入，未知版本或迁移摘要冲突时停止。装配 `create_app(registry, verify)` 时传入项目材料目录、分桶的 S3 客户端及验证 Bearer 凭据的可信函数。用户身份只包含主体，权限从项目成员表读取。读者可查，编辑者可登记、创建与取消，所有者另可隐藏版本和修改保护选择。实例只按经核实的 Pod UID 和当前尝试操作本批次。参见[隔离装配样例](../tests/integration/requests/conftest.py)。

1. `PUT versions/{id}/external` 仅接受库、条目和摘要。站点按项目限定可登记清单及材料或权重类型，原件缺失或变化时重新核验相同登记。成员路径按字符串升序排列且唯一，单文件版本取原始文件摘要，多文件版本取 `Manifest` 的规范摘要。
2. `PUT uploads/{id}` 预约平台材料或权重，执行实例用 `PUT batches/{id}` 预约批次。上传 ID 即项目内版本 ID。按 `Manifest.from_batch` 列出本批文件，终止和后观测图片列入附件。对每个从零计数的成员请求 `POST uploads/{id}/members/{index}`，按返回长度向限时地址 PUT 暂存字节。调用 `POST uploads/{id}/commit` 后才可按版本和摘要读取。批次提交只登记结果及核验过的文件，轨迹可用性还需[独立读回](#批次读回)。
3. `PUT requests/{key}` 固定配置、资源需求和原生来源版本。预先提供的来源文件须在绑定的材料清单内。原生运行可不指定输入来源，此时按[同批来源](#批次读回)核验。用 `GET runs/{id}` 查询已提交批次及续跑位置，`POST runs/{id}/cancel` 按[取消规则](../docs/architecture.md#任务生命周期)处理。未派发时直接取消，存在在途实例时先持久化意图。
4. 提交响应不明时，先查原版本或运行，沿用原 ID 和清单重试。只在原键缺失时补传。摘要或条件冲突时保留现场，身份失效后停止写入。按[受控发布](../docs/architecture.md#业务版本与对象发布)核验完成后再登记。
5. 启用[后台调度](../docs/delivery.md#单节点后台调度)后，创建请求可附带 `interactive=true`。同键重放不得修改优先级。对已上传的单文件材料，可用 `PUT inspections/{key}` 传入 `Version`，由 CPU 统计 1 字节至 1 MiB 的字节分布。用 `GET runs?limit=20` 倒序查询，每页 1 至 100 项，续页传入 `before=<末项 seq>`。`GET runs/{id}/status` 返回暂停意图、维护状态、未决上传和最近 20 次准备或执行记录。`POST runs/{id}/actions/{action}` 支持 `pause`、`resume` 和 `retry`。恢复或重试前须核清在途尝试和未决上传。
6. 先查版本详情中的产生运行、使用方和保护选择。`DELETE versions/{id}` 只隐藏版本。`protected` 表示禁止回收，平台上传的材料和权重默认选中，不证明已有跨盘副本。[回收](../src/workbench/execution/retention.py)须先按[保留规则](../docs/architecture.md#业务数据保留与回收)排除在途写入、故障保留和恢复点引用。暂存授权 5 分钟，预约 24 小时，过期后另留 5 分钟宽限。未登记上传须明确确认放弃，提交竞争或删除失败时按原 ID 重查。所有者用 `PUT versions/{id}/collection?discard=false` 登记后台回收，仅在明确放弃未登记上传时设为 `true`。202 表示已入队，后台再次核对权限和引用，受阻原因保存在 `collection.reason`。

### 原生生产请求

启用后台调度后，项目成员用 `GET production` 查询[站点操作](api/production.py)。不可用项返回原因。可用项返回单条示范参数及[整项绑定](api/trial.py)摘要，包含材料、角色镜像和运行请求。用 `PUT production/{digest}/{key}` 提交，沿用项目请求的幂等规则。换配置后先刷新目录。调用方不能传入路径、脚本或镜像。

- 每个请求只有一个工作项 `demo-0`。动作来自 `operator` 或 `script`。角色为 `benchmark` 和 `data`。协议版本取规范编码的 `Recipe` 摘要。扩增使用一个训练父示范，绑定原生内容及规范编码的 `TrainingParent`。无原生生产项时从站点编码省略 `production`，保留已有模板的摘要。
- 创建人读取 `GET runs/{id}/preview`，按 `POST runs/{id}/control` 依次发送 `start`、`step` 和 `finish`。只有步进带七维有限动作，各分量在闭区间 `[-1,1]`。命令绑定当前尝试、下一序号和 Unix 毫秒失效时间，剩余有效期至多一秒。响应包含当前阶段、已执行步数、上限、已确认序号和 JPEG 画面。409 或响应丢失时先重读，禁止重发旧动作。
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

- 对经校验的记录按[公共编码](__init__.py)输出 UTF-8 JSON，字段名递归排序，保留数组次序、默认值和空值，无额外空白。配置和批次分别对这份字节串取 SHA-256。文件按原始字节核对长度和 SHA-256。摘要使用小写十六进制。
- 项目、运行、尝试、Pod UID 和配置摘要共同定位实例。[身份核验](../docs/architecture.md#实例身份与双容器退出)由调用方负责。进度序号在实例和角色内递增，进度不计作已提交结果。取消后的提交按[生命周期](../docs/architecture.md#任务生命周期)裁决。
- `Observation` 关联原生载荷摘要，载荷沿用选定的原生接口。`ActionChunk.check_response` 对照当前请求检查实例、工作项、重置标识、步序、观测摘要和动作矩阵形状。重置后换标识、丢弃未执行动作。训练轨迹只记录实际执行量。

[固定闭环试验](api/trial.py)从 `GET /trial` 取得两种协议模板。准备和执行 Pod 均由[服务端](../apps/api/trial.py)复查投射令牌，等待绑定时返回 425。

- 准备 Pod 用 `GET /preparation?include_inputs=true` 取得 Pod UID（`pod`）、输入摘要（`key`）和 [Inputs](api/trial.py) 快照（`inputs`）。后台任务使用入队时保存的模板，前台单次试验使用该次站点模板。访问原件或缓存前，须核对 Pod UID，且快照摘要、`key` 与 Job 固定的 `BUNDLE_KEY` 三者一致。省略参数时仅返回 `pod` 和 `key`，兼容已派发的旧准备进程。
- 执行 Pod 从 `GET /instance` 取得绑定、留存项和本地核对信息。容器间使用[本机连接](../workers/common/session.py)，每段以四字节大端长度开头，上限 1 MiB。观测消息后跟 OpenPI 客户端编码的原生载荷。动作响应沿用同一游标。最后一次返回后由仿真端发送 `finish`，收到批次确认 `committed` 后发送 `stop`。任何一方提前断开均结束会话。

## 批次读回

1. 按[顺序校验](../src/workbench/execution/batches.py)处理同一运行内从零开始的批次。已提交前缀由调用方提供，精确重发返回原记录，同号异内容、工作项乱序、角色边界不齐、续跑位置错误或失效实例新增提交均拒绝。样例按工作项种子和初始条件从回合边界重建。
2. `Source` 按原生版本、文件、文件内回合与左闭右开的步区间定位。清单成员使用快照内的 POSIX 相对路径。只在受控且不可并发改写的目录中核对文件，拒绝符号链接。预置来源另与独立来源清单核对。对于同批生成的原生来源，先确定上传 ID，按全批文件清单生成该 ID 的版本，来源必须引用这个版本及本批附件，回合号与工作项顺序一致，步区间为 `[0, steps)`。批次 JSON 不作为自身的文件成员。
3. [轨迹检查](../workers/data/trajectory.py)使用本次前缀的最新元数据及各批已固定的回合文件。检查通过才接受新快照。失败时保留上次已确认的前缀，禁止把失败快照标为可用。无轨迹的原生结果可独立提交。

[集成样例](../tests/integration/test_readback.py)用静态目录和内存中的批次前缀演示以上约束。[对象发布](../docs/architecture.md#业务版本与对象发布)、持久化事务与实例授权由业务入口另行执行。
