# 构建与发布

构件备齐后，构建、回归、验收、发布与回退须能在断开外网时完成。

## 环境与版本准入

开发、测试和交付均使用容器内的工具链，不依赖宿主业务虚拟环境或云端 CI。各环境共用执行协议，分别核对软件身份和数据边界。

| 环境 | 软件身份 | 允许的操作 |
| --- | --- | --- |
| 开发 | 隔离构建标识、源码快照及固定输入 | 直接用隔离开发镜像和数据走执行路径，不依赖交付工具、正式仓库或发布记录。开发结果不授予正式资格 |
| 验收 | 可信的完整 Git 提交、候选或复用镜像的摘要及固定验收输入 | 由可信工具限定候选、操作、输入和时限，按[验收隔离](#验收隔离)取证。无需预先具备待生成的资格，不授予正式业务或部署权限 |
| 正式 | 已确认的 `Release` 及其角色镜像与运行配置摘要 | 按[站点状态](#站点互斥与维护)受理写入与派发。存量任务按已确认的原绑定继续 |

仅开放基准评测时，在[运行模板](../contracts/api/trial.py)设置 `evaluation_only=true`，至少安装一项经核验的评测配置，生产配方留空。此项纳入模板摘要。控制面只接受已装配置的评测、相应的任务控制与批次保护选择、执行实例的批次发布，保留授权查询。修改历史任务或保护范围时，按当前生效模板重新匹配原始评测请求。示例、文件检查、资源写入、生产和数据集写入保持关闭。换用前先排空其他写入并核对现役绑定。

本机网关的 `WEB_ENVIRONMENT` 取 `development`（默认）、`qualification` 或 `live`。验收和正式站须分别配置，核对页面标识、实际可用组合、越界写入拒绝及结果读回。环境标识仅供辨认，业务资格仍按[准入证据](architecture.md#业务准入)核验。

## 开发与测试容器

[Bake 定义](../deploy/images/docker-bake.hcl)面向 Linux amd64。三个目标共用已锁定的 Python 3.11.18 基础镜像和开发层，均为测试工具，不占业务目标。按[离线材料](#离线材料与仓库)和[卷预算](#容量与保留)检查后，在工程根目录操作。

| 目标 | 只读构建输入 | 默认检查 |
| --- | --- | --- |
| `dev` | `BASE_OCI` 指向含指定清单的 OCI 目录，`WHEELS` 提供 [dev.lock](../deploy/images/dev.lock) 的 wheel | 契约和批次规则单元测试 |
| `readback` | 同一 wheel 目录另备 [readback.lock](../deploy/images/readback.lock) 的 CPU 依赖，`SOURCES` 提供 [两个源码包](../deploy/images/sources.sha256)，修订见[轨迹契约](../contracts/trajectory/README.md#存储与读取) | 单元与轨迹读回测试 |
| `requests` | `REQUEST_WHEELS` 提供 [requests.lock](../deploy/images/requests.lock) 的 wheel，从 PostgreSQL 16.16 Bookworm 镜像复用 libpq 及依赖 | [请求与存储集成](../tests/integration/requests)，使用 `readback` 生成的合成快照 |

先导出上述路径。只向构建器提供选定的输入，不传整个材料库。Buildx 要求确认工程外输入时，按实际目录给构建命令加 `--allow="fs.read=$WHEELS"`、`--allow="fs.read=$SOURCES"` 和 `--allow="fs.read=$REQUEST_WHEELS"`。只构建开发层时不需要源码包目录。

[Dockerfile](../deploy/images/Dockerfile.contracts)禁用安装联网，校验 wheel 和源码包摘要。缺件或不匹配时停止并补核材料。[轻量与读回检查](../deploy/images/check.sh)只读挂载代码与测试目录，关闭网络。完整软件回归还须运行下方的请求与存储检查。

```bash
# 构建器支持 OCI layout 上下文时
docker buildx bake -f deploy/images/docker-bake.hcl --load dev readback

# 仅运行轻量测试时可只构建 dev
deploy/images/check.sh dev
deploy/images/check.sh dev ruff check --select E4,E7,E9,F,I,B,UP,SIM apps contracts src workers tests tools
deploy/images/check.sh dev ruff format --check --line-length 100 apps contracts src workers tests tools
deploy/images/check.sh readback
```

本机 Docker 27.5.1 的默认驱动报 `unknown scheme oci-layout` 时，使用下列离线构建命令替换第一条。用 jq 读取 Bake 解析出的清单位置，首次用 regctl 导入。已有本地标签时只复核镜像配置摘要，冲突即停止。

```bash
set -euo pipefail
base=localhost/workbench-python:cf2dad23925e
if ! docker image inspect "$base" >/dev/null 2>&1; then
  ref=$(docker buildx bake -f deploy/images/docker-bake.hcl --print dev | jq -er '.target.dev.contexts.pythonbase')
  regctl image export "ocidir://${ref#oci-layout://}" --name "$base" | docker image load
fi
test "$(docker image inspect "$base" --format '{{.Id}}')" = sha256:cf2dad23925ed51a00735f57606b2998aedf4705a1634cb9ae1053b5c145d5ba
docker buildx bake -f deploy/images/docker-bake.hcl --load \
  --set "*.contexts.pythonbase=docker-image://$base" dev readback
```

请求与存储检查使用上面的本地 Python 标签和默认 Docker 驱动。`PG_OCI` 指向 PostgreSQL 16.16 Bookworm 的 linux/amd64 OCI 目录，`WEED` 指向[选型试验](m0.1-results.md#大对象受控发布)核验的 SeaweedFS 4.59 可执行文件。两者只读。两个基础镜像均为 Debian 12，使用 Psycopg 的 Python 实现和同发行版客户端库，避免混用 Python 3.10 二进制扩展。

```bash
set -euo pipefail
pg=localhost/workbench-postgres:76500a7555b1
if ! docker image inspect "$pg" >/dev/null 2>&1; then
  regctl image export "ocidir://$PG_OCI@sha256:d755a91aff87574a57060f86ecc0d55f83ccb51ceec6ec6f904c1210d018d998" --name "$pg" | docker image load
fi
test "$(docker image inspect "$pg" --format '{{.Id}}')" = sha256:76500a7555b1f245546af93974bb208366013cf537fa3038f0bdd493efe0c612
docker buildx bake -f deploy/images/docker-bake.hcl --load \
  --set "*.contexts.pythonbase=docker-image://$base" requests
deploy/images/requests.sh
```

[集成脚本](../deploy/images/requests.sh)在独立 Docker 内部网络创建空库及两个桶，不映射宿主端口。每次生成凭据，建桶、暂存写入和发布分用身份。服务与测试容器内存上限合计 8 GiB，数据库与对象目录分别用 512 MiB 和 2 GiB 临时内存卷。脚本退出时按容器和网络 ID 回收本次资源。异常中断须先确认归属再清理。测试数据可丢弃，退出不作为[存储停机](#对象存储维护)或恢复证据。

### 单节点闭环开发验证

仅用于已完成[设备检查](m0.1-validation.md#操作与通过条件)的隔离开发节点。目标工作站须单独按宿主原生 K3s 安装方式复验。临时复用 `requests` 容器运行 API、编排器和本机入口，`dev` 执行 CPU 准备，`readback` 独立读回。两个 GPU 角色沿用[选型试验](m0.1-results.md#显存预分配)的独立运行环境，按摘要锁定。开发验证不新增常规业务镜像目标。

1. **隔离输入。** 按[卷身份](architecture.md#工作站存储布局)和[峰值预算](#容量与保留)核对固定节点和隔离目录。仅将已核验的 LIBERO 目录及配套权重、归一化与分词器分别挂到只读 `/original/libero` 和 `/original/input`。后者包含 `libero/` 与 `tokenizer/`。按独立材料清单提供 `/config/expected.json`，键为以 `input/` 开头的成员路径，值为 SHA-256。按[试验配置](../contracts/api/trial.py)提供私有 `/config/site.json`，平铺 `project`、`namespace`、`node`、`account`、`code`、`images`、`root`、`control_url` 与 `minimum_mib`。角色键为 `benchmark`、`policy`、`data`。按 `LC_ALL=C` 路径排序，对工程根目录下 `workers/` 和 `contracts/` 的 Python 文件生成相对路径版 `sha256sum` 清单，对清单再取 SHA-256 得到 `code`。
2. **准备试验库。** 仅在空白隔离服务上设置 `PG_DSN` 和 `OBJECT_ENDPOINT`。按[请求集成脚本](../deploy/images/requests.sh)分配桶权限。用 `requests` 运行 [bootstrap.py](../tests/e2e/bootstrap.py)，只给该进程完整的 `/auth/s3.json`。API 仅接收按身份名索引的 `uploader` 和 `publisher` 凭据，以及只读材料和生成后的 `/config`。执行节点在 `root` 下预建 `original`、`runtime/<code>`、`trust`、`ready` 和 `output`，分别提供相同输入、对应源码、API 信任证书 `api.crt`、独立缓存和按 Pod 隔离的暂存空间。准备 Job 通过[实例接口](../contracts/README.md#运行与消息)取得输入清单，无需挂载站点配置目录。
3. **实例授权。** 独立命名空间内提供 `prepare`、执行账户和 `one-gpu` ResourceClaimTemplate，申请一张 `gpu.nvidia.com`。API 的集群身份仅创建 TokenReview。编排器仅在试验命名空间创建、查询和删除 Job，读取 Pod、容器日志、事件及 ResourceClaim。两者分别配置 `KUBE_SERVER`、`/auth/kube.crt` 和短期 `/auth/token`。由 Uvicorn 以 `--factory` 启动 [apps.api.trial:application](../apps/api/trial.py)，提供 HTTPS。仅 API 与本机入口共享临时 `/auth/user`，隔离验证客户端仅在读回时复用操作员身份。禁止传入工作 Pod。
4. **浏览器。** Linux amd64 离线 Node 24.13.0 容器使用[前端锁文件](../apps/web/package-lock.json)中的本地 tgz 和完整性校验。设置 `NPM_PACKAGES` 为选定材料目录，`WEB_DIST` 为新目录，运行 [web.sh](../deploy/images/web.sh) 执行 npm ci、类型检查、测试和生产构建。只读挂载构建结果到 `/dist`，已核对的首个初态双路 PNG 到 `/preview/{image,wrist_image}.png`。用 Uvicorn 启动 [apps.web.gateway:application](../apps/web/gateway.py)，指定 `--factory --no-proxy-headers`，提供 `CONTROL`、`/auth/api.crt`、`WEB_PORT` 与本机入口实际来源地址 `WEB_PEER`。只允许 `127.0.0.1` 回环访问，禁止面向其他用户或外网发布。
5. **单次执行。** 在浏览器选择留存后提交。用编排器身份运行 `python -m apps.orchestrator.trial <运行 ID>`。可用 `--prepare-only` 单独准备，`--timeout` 仅控制启动秒数。用 [compare.py](../tests/e2e/compare.py) 分进程对照独立上游生成的六组输入和固定噪声输出。仅在隔离节点使用 [faults.py](../tests/e2e/faults.py) 替代前台入口，按 `SCENARIO` 分别验证 `stall`、`exit`、`insufficient` 与 `near`，显存占用限于已授权的试验 Pod。另在独立命名空间持卡超过启动时限，核对相同的等待 Job 和 Pod UID。
6. **回收与复查。** 通过 [readback.py](../tests/e2e/readback.py) 的 `restore <项目> <运行 ID>` 在空 `/snapshot` 恢复已提交版本。断网切换到 `readback`，只读挂载快照和相应 Pod 的原始帧目录 `/original`，按 `selected` 或 `default` 核对。失败时检查 `native_jobs` 中的阶段、设备申请、事件和退出码。授权或创建响应不明、上传中断或未确认释放时保全暂存及绑定，先核对实际 Job、Pod、设备和提交状态。确认释放且原因消除后才允许人工再派发，禁止直接清库或重跑已提交批次。前台入口不负责后台恢复。

### 单节点后台调度

沿用[单节点闭环](#单节点闭环开发验证)的隔离、材料、身份和读回要求。独立试验项目在 `site.json` 设置 `scheduled: true`，按回合提交。若用[角色镜像](../deploy/images/roles.json)，设 `packaged: true`，不挂载工程源码。首次引导登记 `trial.json` 摘要。已生效的模板不随引导脚本重跑切换。

从文件式输入清单升级时，先更新 API，保留原 `inputs.json`。待所有绑定旧版 `worker-data` 的任务结束后，再切换编排器和准备镜像。切换后须保留存量任务依赖的原件和缓存。缺少快照或摘要不符时停止准备，核对任务绑定和角色版本，禁止改用当前模板补齐。

1. 先核对所用卷的挂载点和 UUID。将[脱敏样例](../deploy/sites/isolated.example.json)中 `capacity` 对象单独提供为编排器的 `/config/capacity.json`。填入真实绝对路径、由 [identity](../src/workbench/storage/capacity.py) 在实际运行环境读出的设备号和目录 inode、各项字节预算、设备 UUID 和观测路径。零值仅为占位。各进程须看见相同路径和卷身份。预建仅属主可读写的状态目录，按下方首次安装方式初始化一次。控制面 API、业务及候选 Pod 均无需挂载预留账本。
2. 在单卡宿主用 `PYTHONPATH=src python3 -m apps.orchestrator.device "$OBSERVATION"` 运行[只读观测](../apps/orchestrator/device.py)，每 2 秒读取一次 `nvidia-smi`。向编排器只读提供观测目录。超过 8 秒、设备不匹配、已有计算进程或显存不足时停止新 GPU 派发。实际用卡仍须 DRA 分配和加载前复核。
3. 在独立控制面进程启动 `python -m apps.orchestrator.scheduler` 和 `python -m apps.orchestrator.collector`。前者使用编排器身份、数据库及预留账本。后者使用项目目录、数据库和有权处理目标桶中指定对象的存储身份。有生效模板时，为回收器只读挂载与 API 一致的 `/config/trial.json`，并允许它核对和锁定项目的生效绑定。模板缺失或摘要不符时暂停材料和权重的正式释放。按[项目请求](../contracts/README.md#项目请求)操作。回收仅处理显式登记项。一个数据库运行一个调度器，单节点试验一次启用一个项目。不要同时用前台编排器派发。重启时先对照预期 Job、实际 UID 和申请，回收后人工重试中断任务。身份或创建结果不明时保留现场。
4. 可信运维进程用 `python -m tools.delivery.gate` 访问对应站点的 `PG_DSN`。用 `window --operation ID --seconds N` 申请 1 至 3600 秒窗口，同 ID 查询须等到 `ready`，再复核双方实例、设备申请和宿主占用。窗口到期禁止新验收派发。取消、过期或工具重启后均须先核清在途验收及设备释放，再用 `end --operation ID` 恢复。该操作依赖运维方核验。维护依次使用 `draining` 和 `closed`，已有授权到期前不得强行关闭。核验通过后才用 `open`。切换已验模板用 `activate --binding 文件 --previous 原摘要`，回退也须核对当前值。存量任务继续使用其快照。

### 原生示范与生成

以下步骤用于[后台调度](#单节点后台调度)隔离站点的首次引导。已部署站点增加独立材料目录时见[评测与生产配置](#评测与生产配置)。按[原生入口](architecture.md#评测与数据生产)逐项启用。生产 Job 没有推理容器，也不复制权重。禁止把测试身份、未经核验的生成环境或占位镜像带入业务站点。

1. **核对材料。** 在私有 `site.json` 增加可选数组 `production`，每个基准最多一项。每项提供 [recipe](../contracts/api/production.py)、`images` 和 `expected`。镜像仅含 `benchmark` 与 `data` 两个按摘要固定的引用。后者使用带 LeRobot v2.1、PyAV、NumPy 和 Pillow 的离线读回环境，LeRobot 源码在 `/opt/lerobot`。目录 `/original/<benchmark>/` 的所有文件按相对 `/original` 的路径排序，按[文件清单](../contracts/api/__init__.py)计算摘要，与独立清单的 `expected` 比较。预算计入输入副本、逐帧中间文件、原生输出、转换及上传期间的并存峰值。缺一项就停用对应入口。
2. **在线采集。** LIBERO 目录另需保留同一修订下的 `scripts/collect_demonstration.py` 和 `scripts/init_path.py`。[绑定检查](../src/workbench/benchmarks/production.py)核对源码摘要、固定任务和通道。配方填 `schema_version` 为 `production/1`、`benchmark` 为 `libero`，按固定版本填 `revision` 和任务名 `task`。示例使用种子 `seed=7`、`split=train`、`limit=80`、`recording_seconds=120`。不填父示范和生成模板。
3. **离线生成。** 额外提供 `layout` 和 `instruction`，使 `task.json` 的四个字段 `task`、`revision`、`instruction` 和 `layout_sha256` 与配方、指令和布局摘要一致。布局通道按[原生顺序](../workers/benchmarks/generate.py)指定。RoboTwin 还需同版 [demo_clean.yml](https://github.com/RoboTwin-Platform/RoboTwin/blob/11702113eb0ef07d57222e2de88770d020b925c5/env_cfg/task_config/demo_clean.yml)，种子从 0 开始。RoboCasa365 需在 `source.hdf5` 仅保留来源已核实的一条 `data/demo_0`，原生状态和环境元数据须可供预处理。配方 `parent` 对应该示范 ID，`template` 为 `PnPCounterToSink`。从已登记的训练来源提供 `parent.json`，内容为规范编码的 [TrainingParent](../contracts/api/production.py)，包含该单条 HDF5 的 SHA-256。另留原始归档摘要与条目号。缺少原生状态、模型或动作时停用，不能从观测或视频猜测。两种生成均不填录制时限。
4. **角色环境。** [镜像选择](../deploy/images/roles.json)区分三个仿真目标。只构建已备齐且需要启用的目标，遵守[版本保留](#镜像版本与退役)。仿真解释器为 `/opt/python/bin/python3`。离线生成使用 Python 3.11 兼容环境，材料只读挂载至 `/materials`。RoboTwin 需要 `/app/robotwin`、与清单相符的资产链接、SAPIEN、Vulkan 和规划环境。RoboCasa365 需要对应引擎、`/app/mimicgen` 下的 [MimicGen](https://github.com/robocasa-benchmark/mimicgen/tree/b89c3b5e02927ceb8599401cc01551a8da21fbf8) 及配套 [robomimic](https://github.com/ARISE-Initiative/robomimic/tree/271a76c2d55c8b0f94d3d589f26fcae0d47f64a1)。先独立核对固定版本、资产及可运行性，再配置站点。
5. **交互和恢复。** 单 API 进程运行[交互会话](architecture.md#交互会话)。浏览器从“数据生产”选择可用任务。进入预览后手动开始，按住控制键调整方向，松开停止移动。失联先核对画面和确认序号。执行中断须查看尝试并核对未决上传，再决定是否重试。用提交版本里的 HDF5、轨迹索引和文件清单核对原生记录。用[独立读回程序](../tests/e2e/production.py)在空白可写的 `/snapshot` 副本中检查封存前后的对应关系，需保留仿真输出、原始帧、分配消息 `task.json` 和配方 `plan.json`。读回完成后再按隔离规则清退。

用[预览探针](../tests/e2e/preview.py)和[配套页面](../tests/e2e/preview.html)比较传输路径。仅在专用断网 Pod 内挂载已核验的 LIBERO、探针、设备检查代码及临时 `/shared`。按单卡准入设置 `MINIMUM_MIB`，用临时回环端口转发到 Pod 的 8878。独立 Chrome 打开根路径，核对两份 `REPORT` 及退出状态。探针没有站点令牌，不能对外开放。

#### 生成角色的离线复验

以下是 Linux amd64、CPython 3.11 和 RTX 4090 的抽样组合。按[材料要求](#离线材料与仓库)复核后，分别向空目录离线安装 wheel，启用 `--no-index --find-links <wheel目录> --only-binary=:all: --require-hashes`，将各自目录放在对应解释器的包搜索路径。锁文件只覆盖 Python 包。另锁定基础系统、原生扩展、上游源码及资产，保留最终镜像摘要。两种环境都要检查宿主驱动注入和实际渲染设备。

- **RoboTwin** 使用[独立依赖](../deploy/images/robotwin.lock)和[固定采集器](https://github.com/RoboTwin-Platform/RoboTwin/tree/11702113eb0ef07d57222e2de88770d020b925c5)。按[上游安装步骤](https://github.com/RoboTwin-Platform/RoboTwin/blob/11702113eb0ef07d57222e2de88770d020b925c5/scripts/_install.sh)处理 SAPIEN 和 mplib。[cuRobo 0.7.8](https://github.com/NVlabs/curobo/tree/d64c4b005459db10c5dd867d8b30a87d5bda9bdb)用 CUDA 12.8、`TORCH_CUDA_ARCH_LIST=8.9` 和锁定的 PyTorch 2.7.0+cu128 在隔离构建目录编译，与上游推荐的 PyTorch 2.4.1 有差异。核对 Vulkan ICD、FFmpeg 和三路相机。按[机器人归档](https://huggingface.co/datasets/TianxingChen/RoboTwin2.0/tree/3dc3b798668feb99ac61cc9086d84cbcc3d79186)的 LFS 摘要核验 `embodiments.zip`，在副本中按[路径脚本](https://github.com/RoboTwin-Platform/RoboTwin/blob/11702113eb0ef07d57222e2de88770d020b925c5/scripts/update_embodiment_config_path.py)展开 ALOHA AgileX 的左右臂模板。令 `/app/robotwin/assets` 指向 `/materials/assets`，包含机器人、物体和背景。采集和原生校验都在项目根目录的子进程内运行。
- **RoboCasa365** 使用[仿真依赖](../deploy/images/robocasa.lock)、[RoboCasa 1.0.1](https://github.com/robocasa/robocasa/tree/8471065f52d088a0070d310c0d6ed599d099089e)、[robosuite 1.5.2](https://github.com/ARISE-Initiative/robosuite/tree/5ce6643f3092639d08f7b0f90ed1c6a84f50552c)及上述两个生成项目。安装场景、贴图和机器人模型，使用 EGL。上游对象加载器在 XML 旁短暂写入新文件。为每个容器在可写层镜像物体目录结构，文件逐个链接到只读的 `/materials/objects`。不要把源目录改成可写或让并发任务共用临时 XML。只读挂载前预建子挂载点。

[原生父示范工具](../tests/e2e/robocasa_replay.py)仅接收[官方训练归档](https://github.com/robocasa/robocasa/blob/8471065f52d088a0070d310c0d6ed599d099089e/robocasa/models/assets/box_links/box_links_ds.json#L39)中 20250819 人工示范的固定摘要。在生成环境外单独安装[读取依赖](../deploy/images/robocasa-reader.lock)，使用相同的离线选项并加 `--no-deps --target <读取目录>`，仅准备时将该目录置于搜索路径首位。仓库根目录和上游包须可导入。以下示例取第 0 条，输出目录必须尚不存在。

```bash
python tests/e2e/robocasa_replay.py prepare "$ARCHIVE" "$PARENT" 0
python tests/e2e/robocasa_replay.py replay "$PARENT/source.hdf5" success
python tests/e2e/robocasa_replay.py replay "$OUTPUT/demo-0.hdf5" "$NATIVE_RESULT"
```

工具用[官方回放读取器](https://github.com/robocasa/robocasa/blob/8471065f52d088a0070d310c0d6ed599d099089e/robocasa/utils/lerobot_utils.py)取出环境、完整仿真状态、模型、场景元数据和按原生顺序还原的动作，检查动作反向转换与原数据逐项一致，再生成单条 `source.hdf5` 和 `parent.json`。选定条目以 `demo_0` 供预处理，父 ID 保留原序号。训练来源登记和输入清单仍须独立核实。平台划分为 `train`，原生物体划分必须为 `pretrain`。预处理显式指定 `MG_PnPCounterToSink`，避免旧模板推断错误。

封存 RoboCasa365 生成结果前，按 robosuite 1.5.2 的 `states[:, 0]` 读取每次动作前的模拟时间，扣除首帧时刻后逐帧核对[固定频率](../contracts/trajectory/README.md#固定频率读回)。环境若显式记录 `control_freq`，也须与布局一致。单步结果缺少该字段时无法验证频率。校验失败时保留原生文件，检查站点布局和生成环境，禁止封存与转换。此项检查只用于新生成的轨迹。

最后一行在生成后执行，传入封存的 `success` 或 `native_failure`。回放逐步恢复动作前的状态，检查每步后的成功条件，末步另执行一次动作。当前版本的 [robosuite 步进](https://github.com/ARISE-Initiative/robosuite/blob/5ce6643f3092639d08f7b0f90ed1c6a84f50552c/robosuite/environments/base.py#L494-L504)在末次积分后保留积分前的位姿缓存。复核生成观测时直接比较夹爪关节值，首帧后只在临时仿真状态中按 Euler 步长回推一次位姿再比对，分量绝对容差为 `1e-5`。成功判定使用原始状态，转换使用文件原始观测。该检查不证明整段动作自由重放无漂移。划分、状态、索引或判定不符时保留证据并停止准入。

### 数据集质检与交付

在[后台调度](#单节点后台调度)的隔离项目运行。按[数据库迁移](#数据库迁移)先升级控制面结构。默认模板的 `data` 镜像需用已锁定的 `readback` 环境构建，能从 `/opt/lerobot` 加载依赖。仅能准备材料或统计字节的旧镜像不能承担该任务。用[离线构建](../tools/delivery/build.py)核对实际角色输入。无需重新下载权重或启动仿真。

1. 复核[卷身份](architecture.md#工作站存储布局)及[各卷峰值](#容量与保留)。每个作业申请 2 核、8 GiB 内存，不申请 GPU。配置 `peaks.cpu.output` 作为固定预留，调度器另加[工作区估值](../contracts/api/datasets.py)，覆盖本地下载及交付时同时存在的编码临时帧、重写文件与 ZIP。对象存储的暂存、发布副本和下载缓冲另行核算。容量不足时缩小选择或等待释放。
2. 在“数据集”检索留存回合并提交质检。任务完成后在报告筛选，按勾选顺序组合。导出前复查原生判定、划分和动作单位。对旧库先将相关同源记录纳入检查，跨报告还须核查项目登记。命中冲突时回查来源，禁止仅靠改标识重新交付。操作和重试见[数据集请求](../contracts/README.md#数据集请求)。
3. 下载后按[质检与交付包](../contracts/trajectory/README.md#质检与交付包)在独立目录验证。按模型配置复查训练输入，特别是动作窗口与末步填充。只有通过相应验证的组合才可用于该读取路径。需保留时单独登记保护，恢复能力以[保护范围](recovery.md#适用范围)为准。
4. 回退前停止接收新任务，核对排队、运行和未决发布，清空或保留给兼容执行器处理。不要把数据集作业交给只识别文件检查的旧调度器。保留新增表，旧应用只使用原有接口，不用旧迁移器覆盖新结构。

### 评测计时与排程

在仓库根运行 `deploy/images/check.sh dev python -m workbench.benchmarks.schedule`，输出 `evaluation-plan/1` JSON。`required` 按[评测排程](architecture.md#评测排程)列必跑项，`openpi_example` 单列。`pending` 说明每组开跑前还需核验的条件。命令离线只读，不派发任务。`official_hours` 中的空值表示缺测。

权重标识采用[文件清单](../contracts/api/__init__.py)摘要。先按独立清单核对文件长度和 SHA-256，再按相对路径排序。LIBERO 从 `weights/pi05/` 选 `libero/` 和 `tokenizer/`，其他三组分别以其下的 `robotwin/`、`robocasa/`、`robodojo/` 为根。RoboDojo 分种子取文件，保留 `seed-N/` 前缀。摘要只标识内容，运行前仍须核对模型入口、动作和环境。

复验单环境 LIBERO 计时使用[单节点闭环](#单节点闭环开发验证)的隔离输入和 GPU 角色，单独运行[采样程序](../tests/e2e/profile_libero.py)。已启用后台调度的节点遵守[验收窗口](#单节点后台调度)。私有输入、输出和日志均留在隔离目录。

1. 按 [RunConfig](../contracts/execution/__init__.py) 提供 `base.json`，去掉由采样程序生成的 `task`、`protocol`、`work`。更新环境文件清单摘要、实际镜像及启动版本。启动版本绑定镜像、角色和挂载的源码清单。锁定 `pi05_libero`、归一化、显存和编译设置。用 `dev` 执行 `python tests/e2e/profile_libero.py manifest base.json /materials > profile.json`。`/materials` 指向所选 LIBERO 仓库的 `libero/libero`，须含四个套件的 BDDL 和初态文件。对照生成顺序和摘要。
2. 在断网命名空间启动单个不重启的双容器 Pod，共用一份 DRA 申请和空目录 `/shared`。按[执行环境](../src/workbench/execution/jobs.py)设置设备、模块搜索路径、`POD_UID` 和显存下限。只读挂载 `/code` 下的 `workers`、`contracts`、采样程序和 `profile.json`。仿真侧只读挂载 LIBERO 仓库到 `/app/third_party/libero`，独占输出目录 `/out`。推理侧只读挂载权重及分词器到 `/inputs`。两个容器分别用各自解释器执行 `/code/tests/e2e/profile_libero.py benchmark` 和 `/code/tests/e2e/profile_libero.py policy`。不挂载服务令牌，不走业务发布。
3. 复核 Pod UID，保存该 Pod 的 `.status` 为 `pod.json`，两份原始容器日志为 `benchmark.log` 和 `policy.log`，与输出一同只读提供到 `/probe`。断网用 `readback` 运行 `python tests/e2e/verify_profile.py profile.json /materials /probe > verified.json`，核对[配置、状态、动作请求和录像](../tests/e2e/verify_profile.py)。失败时保全现场，先查退出状态、输入和日志，确认释放设备后只回收本次临时资源。缺件或读回失败不估算。
4. 将通过读回的文件只读挂载到 `dev` 的 `/verified.json`，执行下例。三个预算参数均需显式提供，分别为每天可用小时数、每轮准备和交接秒数。`serial_libero` 只重复整轮实测样本，每轮含一次冷启动。`seconds_per_pass` 可用于另计协议允许的整轮重试。留存和成绩副本分列，另按[各卷预算](#容量与保留)核算输入、缓存、暂存、额外轨迹及保护空间。

```bash
python -m workbench.benchmarks.schedule --profile /verified.json \
  --hours-per-day 8 --preparation-seconds 22.103 --handoff-seconds 10
```

### 评测与生产配置

在已有单项目站点上，使用与目标版本匹配的[运维镜像](#共享运维镜像)和[配置工具](../tools/evaluation.py)。按[数据库迁移](#数据库迁移)核对[资源库](../src/workbench/storage/008.sql)和[评测](../src/workbench/storage/009.sql)所需结构。基础 [Trial](../contracts/api/trial.py) 须已启用后台调度和打包模式。保留 OpenPI 示例的基础输入，按需增加以下绑定。

#### 准备独立材料

在隔离工作区将基础 `trial.json`、当前 `catalog.json` 及配套说明文件复制到 `/config`，将计划只读挂载到 `/plan`。每个评测权重和生产配方各用 `/original/<directory>/` 下的一份独立副本。`directory` 为互不重复的单级标识，目录树内禁止符号链接。工具会写入索引和候选配置，不得指向现役目录或材料库原件。按[材料要求](#离线材料与仓库)先核对来源及内容，计划中的摘要取自独立清单。

`installations.json` 为非空数组，列出切换后要保留的**全部评测绑定**。每项填 `benchmark`、`directory`、`seed`、`minimum_mib`、`environment`、`weights` 和 `simulation`。后者是对应仿真镜像的完整 `仓库/路径@sha256:摘要` 引用。推理和数据镜像沿用基础模板，须事先核对其适配代码与输入版本。同一目标在示例、评测与生产中须使用同一镜像引用。

每份评测副本包含 `<benchmark>/` 仿真材料和 `input/` 推理材料。`environment` 是以该仿真目录为根、排除工具生成的 `wb-inventory.json` 后的 [Manifest](../contracts/api/__init__.py) 摘要。`weights` 按[评测计时与排程](#评测计时与排程)的相对路径规则计算。两者均按路径排序并取 `Manifest.digest()` 的 64 位小写十六进制值，单文件清单也按此计算。`input/` 只放 `tokenizer/paligemma_tokenizer.model` 和所选基准的权重子树。每个检查点含 `params/` 及唯一的 `norm_stats.json`。

| `benchmark` | `seed` | `minimum_mib` 下限 | 相对 `input/` 的检查点目录 | 仿真材料与注意事项 |
| --- | --- | ---: | --- | --- |
| `libero` | 7 | 13660 | `libero/` | 四个套件的 BDDL 和初态齐全，挂到 `/app/third_party/libero` |
| `robotwin` | 0 | 18000 | `robotwin/RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999/` | `assets/` 配套 ALOHA AgileX。这里的 0 是模型种子，原生场景另行筛选 |
| `robocasa` | 7 | 18000 | `robocasa/` | `objects/` 配套 `pretrain` 场景，保留每个容器独立的 XML 写入目录 |
| `robodojo` | 0、1、2 分项 | 22500 | `robodojo/seed-N/59999/` | `N` 与该项种子一致。`Assets/` 包含物体、机器人及 `Eval_Layout/RoboDojo/arx_x5/` 完整布局树 |

[安装预检](../src/workbench/benchmarks/evaluation.py)逐项检查 LIBERO 任务和初态。RoboTwin 至少要有 ALOHA AgileX 的 `config.yml` 和物体文件，RoboCasa365 要有物体 XML。RoboDojo 单个种子的配置也须核对固定版本的整份布局清单。预检不遍历场景的动态依赖，仍须独立核对材料摘要和仿真加载结果。

后三种仿真材料只读挂到 `/materials`。RoboTwin 和 RoboCasa365 复用[生成环境](#生成角色的离线复验)。

**RoboDojo 离线准备。** 以下路径只适用于 ARX X5、源码 `90cdf710`、资产 `72891601`、Isaac Sim 5.1 和 Linux amd64。先确认下述许可。缺少扩展、原件摘要不符或[接入前检查](architecture.md#robodojo-接入前检查)失败时停用对应入口。

1. 依[源码与附加包摘要](../deploy/images/robodojo-sources.sha256)核验文件。在构建工作区运行 `python deploy/images/robodojo_sources.py "$ARCHIVES" "$DEST"`，目标目录须尚不存在。按[准备脚本](../deploy/images/robodojo_sources.py)在独立副本生成 cuRobo 配置。源码树放入仿真运行环境的 `/app/robodojo`，核对 `Assets` 指向 `/materials/Assets`。在离线 `readback` 环境执行 `python tests/e2e/robodojo.py /materials --layouts all` 核对布局。
2. 仿真基础镜像用 Python 3.11 和[依赖锁](../deploy/images/robodojo.lock)。Bookworm 环境补齐 GLU 和 ICU 72，将两份已核验扩展 ZIP 分别解到 `isaacsim/extscache/<去掉 .zip 的包名>/`，确认各自的 `config/extension.toml`。这些文件由基础镜像制备者核验和安装。依赖或源码树改变须重制基底、核验已安装版本并更新角色的基底配置摘要。仅重建工作器代码不会安装这些依赖。检查 Vulkan 和 EGL 的 NVIDIA 配置、图形驱动可见性、`ffmpeg` 命令及空缓存启动。禁用在线索引和扩展同步，给每个仿真实例独立可写的 `/tmp`。后台调度对该仿真任务默认给 480 秒启动时间，准备任务仍为 90 秒。
3. 在独立 CPU 工具环境为 `readback` 增设锁定的 `usd-core 25.5.1`。不要将它加入 Kit 的 Python 路径。按下面命令在工程根运行，[生成程序](../tools/robodojo_assets.py)只接受绝对路径、只读原始树、平铺的 NVIDIA Materials 2023.1 文件和不存在的输出目录。保留转换清单，放在资产目录外。

```bash
TZ=UTC python -m tools.robodojo_assets build /materials /isaac-materials /work/overlay > /work/changes.json
PYTHONPATH=. python tests/e2e/robodojo_assets.py /materials /work/overlay
```

[派生复核](../tests/e2e/robodojo_assets.py)比对支架、六个衣包和全部叠衣布局的有效绑定。支架三份远程 MDL 改用同字节的本地文件及六张纹理。原作者路径中的法线图缺失，保留坐标、缩放、偏置和连接，显式使用 `UsdUVTexture` 的缺图回退值。衣包仅断开被布局材质覆盖的旧贴图连接并清除失效文件路径。仿真[重置后检查](../workers/benchmarks/garment_check.py)真实网格、面子集、着色器和两张已选贴图。原始贴图未找回，派生结果仅用于对应任务和修订的抽测。

若清单输出中断，对保留的目录执行 `python -m tools.robodojo_assets verify /work/overlay` 可只读复核并重出清单。核对清单后，在新建的完整副本上按相对路径应用这 16 个文件，含 7 个替换和 9 个新增。不得覆盖原件、已登记环境或其他任务的资产。重算环境清单并重新绑定。单侧在隔离的仿真容器中执行 `python tests/e2e/robodojo.py /out`，使用空的可写输出目录并核对新生成的报告、原始帧和录像。双侧完成后，给[独立读回](../tests/e2e/evaluation_readback.py)追加 `--inventory /path/to/wb-inventory.json`，用当时的环境清单核对每个布局的来源和摘要。

**推理显存。** RoboDojo 的 π0.5 使用 JAX 0.5.3、bfloat16，关闭自动调优。新安装在[策略配置](../src/workbench/benchmarks/evaluation.py)中固定预分配 36%，[设备 Job](../src/workbench/execution/jobs.py)按绑定设置，[策略端](../workers/policies/xpolicylab.py)在加载权重前复核。其他基准沿用 40%。旧版 RoboDojo 的 40% 记录可按原配置读回。该绑定的[显存下限](../contracts/api/trial.py)为 24,576 MiB，本站无法满足。升级时先处理旧任务，再重新安装、激活并成套复验调度与策略，不能将旧任务改用新比例续跑。遇到配置不符、显存不足或峰值超出[预算](architecture.md#显存准入)，暂停该组合并重新测量。

**桌面和地面材质。** 上游按文件名查找 MDL 导出项。[离线复核](../tests/e2e/robodojo_assets.py)另查布局引用的模块摘要和声明。只有 `material_0291/Rug_Carpet.mdl` 和 `material_0508/Caoutchouc.mdl` 缺少同名导出。对锁定的两个文件，[仿真适配器](../workers/benchmarks/robodojo_mdl.py)仅在重置时分别选择模块自带的基础材质 `Rug_Carpet_Base`、`Rubber`，首帧前核对场景实际绑定并记录 `mdl-binding`。此选择用于开发抽测，上游未指定花纹或颜色变体。复验时同时检查渲染日志和实帧，出现未解析着色器、材质回退或绑定不符时隔离该次结果。

**摆放鸡蛋的场景重置。** `90cdf710` 先放鸡蛋，再放关节蛋盒，最后放篮子。蛋盒的 [Kit 更新](https://github.com/RoboDojo-Benchmark/RoboDojo/blob/90cdf710580e4fa6585961dbec0fdb881050fd2b/env/scene_manager/objects/articulation.py#L260-L268) 会让鸡蛋提前下落。仅对 `fill_egg_holder` 种子 2、布局 0，[仿真适配器](../workers/benchmarks/robodojo.py)在重置前核对固定布局摘要，放置蛋盒期间关闭自动物理步进，核对时钟未变并恢复原设置。保留桌面稳定过程和上游 300 步检查。其他布局沿用原生时序。

复验时核对 `egg-holder-placement` 事件中的种子、布局编号、文件摘要、原开关及前后时钟。仅目标布局正常重置时应有一条，须早于首次动作。摘要不符、蛋盒异常、开关切换失败或重置不稳定时中止回合，排查后按原种子和布局复验。更换仿真版本或材料时须重新核对放置顺序和独立对照，不能根据计分结果选择初始化方式。

确认适用的 [Isaac Sim 许可](https://docs.isaacsim.omniverse.nvidia.com/5.1.0/installation/install_python.html) 后，由站点负责人在执行命名空间维护独立 ConfigMap `workbench-isaac-sim-5-1`，为 `OMNI_KIT_ACCEPT_EULA` 提供确认值。工作台不创建该配置，也不从提交请求或镜像推断许可。只有 RoboDojo 仿真容器引用该键。缺少映射时容器无法启动，值不为 `yes` 时[适配器](../workers/benchmarks/robodojo.py)拒绝启动引擎。恢复到新站点时须重新核对。

可选 `production.json` 为非空数组，提供时替换**全部生产绑定**，省略时沿用已有生产配置。每个启用的基准最多一项，填 `directory`、`recipe`、`layout`、`instruction`、`environment` 和 `simulation`。每份副本仅放 `<benchmark>/`，按[原生示范与生成](#原生示范与生成)准备。其中 `environment` 的清单路径**带基准目录前缀**，仍排除生成的索引。

- LIBERO 也须显式提供[采集布局](../src/workbench/benchmarks/libero.py)和将任务名中下划线换为空格的指令。
- RoboTwin 目录只放 `assets/`、`task.json` 和 `demo_clean.yml`。专家生成使用 15 Hz 布局。RoboCasa365 目录只放 `objects/`、`task.json`、`source.hdf5` 和 `parent.json`，配方任务为 `PickPlaceCounterToSink`。RoboDojo 无生产配方。

#### 生成、登记与切换

先断网生成候选。以下示例同时准备评测和生产，只配评测时去掉 `--production` 及文件名。

```bash
python -m tools.evaluation /plan/installations.json --production /plan/production.json \
  --config /config --inputs /original
```

1. **核对候选。** 检查 `/config/trial.candidate.json`、`/config/catalog.candidate.json`、生成的协议和启动说明、各仿真目录的清单。输出 `previous`、`template` 和 `profiles` 分别是基础模板、候选模板和评测绑定摘要。保留既有目录条目与桶映射。重复执行仅接受内容完全相同的已生成文件，改计划时另备工作区。
2. **核对资源。** 按[显存准入](architecture.md#显存准入)结合实测峰值和余量设置 `minimum_mib`，不得低于表中下限。本站调度、容器复核和网页显示均取配置值与[抽测](roadmap.md#m5-开发验证)所得负载下限的较大者。LIBERO 串行至少 13,824 MiB，单项 20 并行至少 24,048 MiB，RoboTwin 至少 18,944 MiB，RoboDojo 的 36% 配置至少 24,048 MiB。更换负载或硬件后须重测，余量不足时保持排队。生产沿用基础模板的门槛。[准备 Job](../src/workbench/execution/jobs.py) 申请 2 核、4 GiB，须能在无卡环境预拉取相应镜像。评测使用 14 核、64 GiB，LIBERO 单项选满 20 回合时使用向量环境，需 80 GiB。生产使用 6 核、24 GiB。两者均申请一张卡。`peaks.prepare.cache` 至少容纳最大一个展开后的输入包及索引，`peaks.device.output` 按单次执行的录像、原始帧、转换与上传并存峰值核算，另计多份原件与缓存的占用。
3. **登记版本。** 仅在已授权的目标库开放写入、无恢复操作时，为可信运维进程配置 `PG_DSN`。独立核对数据库 `recovery_state.origin`、项目所有者和 `active_bindings.template`，复核基础模板 `previous` 与现役模板的差异。在同一命令后追加 `--register-as "$OWNER" --origin "$ORIGIN" --active "$CURRENT_TEMPLATE"`。这里用现役模板摘要，勿传发布记录键。工具逐项登记或复核，`registered` 包含重复确认的版本。中断时先核对已登记项，再用原计划重试。新登记的外部版本另按需要选择[跨盘保护](recovery.md#跨盘保护)。登记前先给备份进程提供包含新旧条目的目录清单与只读文件。模板仍指向现役版本。若备份报告缺少已登记条目，先按[建立与复核](recovery.md#建立与复核)处理未完成的恢复点，补齐对应项目、材料库和条目后重新核对。
4. **受控切换。** 登记不会激活模板。将两个候选文件在新配置目录分别发布为 `trial.json`、`catalog.json`，带齐新旧说明文件。API 和调度器读取同一模板，API 和回收器读取同一目录清单。保留清单引用的绝对路径，在执行节点的 `<Trial.root>/original/` 提供同一套输入，运行时只读挂载。同步更新[应用部署](../deploy/chart/templates/applications.yaml)中受影响服务的 `volumes`、`mounts` 和配置版本 `revision`，使新实例载入对应配置。
5. **验收发布。** 在站点配置中将 `runtime.template` 设为候选模板摘要，在 `--bindings` 目录下按 `<候选模板摘要>.json` 保存同一模板。即使主线提交不变，修改站点配置后也须按[授权自动交付](#授权自动交付)重新授权、复验和发布。保留回退版本和未结束任务所依赖的旧配置、输入、镜像及缓存。

### 工作台操作与复核

1. **核对资源。** 在“资源库”或“模型库”选择已配置的外部条目，或上传文件及目录。目录上传会去掉所选顶层目录名，先核对相对路径。上传清单的 JSON 请求上限为 1 MiB，大型文件树可预先配置为只读目录条目。提交回复不明时按原版本 ID 和相同内容重试。登记后复核摘要，补充来源及依赖，每行一组版本 ID 和完整 SHA-256，用空格分隔。来源声明只能提交一次。模型的候选任务按清单摘要匹配，实际可选权重以[站点绑定](#评测与生产配置)为准。
2. **提交评测。** 在“Benchmark”下选“基准评测”，核对协议、任务、条件和已绑定权重，按单项、多项或全部设置范围。每次最多选三套权重。可为一项或每项指定留存第几回合，页面从 1 计数。仅总计一个回合时可选交互优先。提交前核对运行数、总回合和留存量。若回复不明，用“重试原请求”或按编号查“评测记录”。“新建评测”运行 OpenPI 示例，单独统计。
3. **查看与续跑。** 在“实验与运行”查看评测记录，展开任务明细，按相同协议和实际场景、指令等匹配条件做跨权重对照。区分已提交样本均值、原生失败和缺测，完整排程仍须核对有效回合数。进入运行详情查看录像、附件、准备和执行日志。示例、生产和数据集作业从“任务列表”查找。按[批次边界](architecture.md#分批执行与续跑)暂停和继续。串行评测逐回合提交，LIBERO 向量环境的 20 回合整批提交。遇到中断先核对 Job、Pod、设备释放和待确认上传，处置后从已提交位置重试。
4. **留存与复核。** 从“数据生产”提交[示范或生成](#原生示范与生成)，定频轨迹进入[数据集质检与交付](#数据集质检与交付)。RoboTwin 评测留存原生变频记录。对已完成的评测，按[单节点读回](#单节点闭环开发验证)将已提交版本恢复到空目录 `/snapshot`。用断网 `readback` 容器只读挂载，运行[评测读回程序](../tests/e2e/evaluation_readback.py) `python tests/e2e/evaluation_readback.py --run-id "$RUN" --sha256 "$RECEIPT"`，`RECEIPT` 为独立留存的 `run.json` 摘要。核对定频留存回合时可另挂载对应的原始 `.raw` 目录并加 `--original /original`。
5. **保护与恢复。** 项目所有者在运行详情按已提交批次登记或取消整版保护。评测可单选证据，普通录像需整版保护。核对提示中的范围后确认。选择改变后须等下一次归档读回。取消选择会解除该项保护要求，原件和已有副本仍在。在“保护与恢复”分别查看版本副本、数据库备份和最近已验恢复点。隐藏或申请回收前核对[保留规则](architecture.md#业务数据保留与回收)、现役绑定和未结束任务。备份时按[站点配置](recovery.md#站点配置)提供生效的 `trial`、`catalog`、`inputs` 及旧任务仍需的材料和镜像。恢复由运维端按[隔离复建命令](recovery.md#隔离复建命令)执行，按[恢复验收](recovery.md#恢复验收)核对评测矩阵、历史结果、输入和续跑。

[附件下载](../apps/web/assets_gateway.py)与录像定位支持单个字节区间。API 仍会核验整个文件并再次检查权限，首字节延迟会随文件增大。为 API 的临时目录预留并发响应所需空间，启用只读根文件系统时单独挂载可写的临时卷。

### 隔离站点手动操作

使用可信工具副本和明确的完整提交。私有配置从[展示组件样例](../deploy/sites/isolated.example.json)复制到仓库外。此样例只在隔离命名空间提供静态文件，不包含真实端点、检查程序或业务凭据。执行前核对[验收隔离](#验收隔离)、授权、完整材料与容量。通过 `bases` 选择角色并锁定本地运行镜像配置摘要，网页构建另需 `NPM_PACKAGES`。Docker 默认驱动通过 Bake 本地加载和临时归档交给 Skopeo。预算须计入归档和新旧层并存。仅运维端持有站点仓库、Helm 和预留账本的写权限。

```bash
set -euo pipefail
export PYTHONPATH=src
# 仅全新站点，预先建好空的私有状态目录，记录目录应尚不存在
python3 -m tools.delivery "$SITE" init
python3 -m tools.delivery "$SITE" build "$COMMIT" --operation "$OP" > "$OUT/builds.json"
proof=$(python3 -m tools.delivery "$SITE" verify "$COMMIT" --operation "$OP" \
  --builds "$OUT/builds.json" | jq -er .)
python3 -m tools.delivery "$SITE" release "$COMMIT" --operation "$OP" --qualification "$proof"
```

- 后续构建另传 `--builds` 指向上次结果并写入新文件。按[有效输入](../tools/delivery/build.py)复核提交、基础镜像、工具版本及角色文件。配置变更可复用构建。验收和发布仍须核对现场基线、目标组合及摘要。每次操作用独立 ID。
- 站点提供可信的检查命令数组，按 [required_checks](../tools/delivery/release.py) 补齐适用项，通过 `WB_IMAGES` 和 `WB_TARGET` 接收 JSON。普通检查和现场 `probe` 输出须含布尔 `passed` 和非空 `evidence`。现场探针应核实实际 Pod、镜像摘要、版本绑定与代表请求。`references` 实时返回 `passed` 和所有须保留的角色到摘要引用映射数组 `images`。缺项或不可读须报错。默认由 `maintenance.closed` 负责排空和关闭，`maintenance.open` 负责核实生效绑定和恢复服务。命令成功须返回 `passed: true`。设置 `compatible: true` 跳过排空须提供并通过独立的 `checks.compatibility`。该选择纳入验收摘要，不得在验收后改动。
- 失败时检查[站点记录](../tools/delivery/records.py)中 `active.json` 的未决阶段和实际 Helm 修订。只在复制阶段且确认现场未变时允许 [reconcile_copy](../tools/delivery/release.py) 清除该未决记录。其他阶段按[故障处置](#故障与应用回退)核实后接管。中断保留预留，用 `python3 -m tools.delivery.reservations "$CAPACITY" list` 核查。独立工具可用 `reserve --operation ID --remaining '{"output":1048576}'` 登记，调整须带 `--previous` 和原有大型操作标记。核清余留、未决项和写入者后才可用 `release --operation ID --confirmed-idle`。上述入口不需要业务数据库。预留记录损坏不得重新初始化。

### 共享运维镜像

按[开发与测试容器](#开发与测试容器)离线导入 Linux amd64 的 Python 与 PostgreSQL 基础镜像，备齐 `WHEELS` 和 `REQUEST_WHEELS`。另用 `OPERATIONS_PACKAGES` 指向只读选材目录，文件名与摘要见[运维锁](../deploy/images/operations.sha256)。该组材料包括 Git 2.39.5 的 Debian 包、Helm 4.3.3 压缩包、Skopeo 1.4.1 的 deb 和配套 `libgpgme.so.11`、Docker CLI 27.5.1、Buildx 0.20.0 和 K3s v1.36.8+k3s1。构建时从 K3s 提取 kubectl，从 PostgreSQL 16.16 提取数据库工具。更换平台、客户端或服务器版本须重核 ABI 与站点兼容性。

在已核验的工程副本中执行 `deploy/images/operations.sh "$COMMIT" "localhost/workbench-ops:$TAG"`。传完整提交和未使用的本地标签。[构建入口](../deploy/images/operations.sh)检查材料和基础镜像身份，导出指定提交中的工具源码并禁用构建缓存。`RUN` 步骤断网，整机断网与流量审计须由验收环境另行保证。缺件应补齐后重试，禁止改写锁绕过校验。核对交付和[恢复](recovery.md#适用范围)两个入口后，按清单摘要保存可独立加载的工具镜像。正式使用前另核对本地配置摘要和完整层，不能用本地标签替代站点摘要。

### 授权自动交付

仅在可信运维节点执行。沿用[手动站点配置](#隔离站点手动操作)，各检查项须由站点提供实际命令。将本地可信裸仓库只读挂为工作目录，使用经确认的 `仓库/路径@sha256:…` 启动运维容器并将同一引用传给 `WB_TOOL_IMAGE`。以下命令在容器内运行，`SITE` 为挂载后的私有 JSON 路径，`MAIN` 是已批准的本地 `refs/heads/main` 完整提交，`UNTIL` 为授权截至时间的 Unix 秒数。

```bash
# 仅全新站点使用带工具摘要的 init，与手动示例二选一
python -m tools.delivery "$SITE" init --tool "$WB_TOOL_IMAGE"
python -m tools.delivery "$SITE" status
# ACTIVE 为刚核对的现役 Release 键，首装使用 none
python -m tools.delivery "$SITE" authorize "$MAIN" --active "$ACTIVE" --until "$UNTIL"
python -m tools.delivery "$SITE" auto
```

- **授权范围。** 单次 `auto` 不联网更新 Git。授权绑定裸库目录所在设备和目录身份。更换 Git 裸库目录或从未记录该身份的旧工具升级时，核对实际主线与当前发布后重新授权。旧版尚未晋升的候选须重新验收。站点配置中的发布预算应覆盖工作卷上最大单镜像的完整压缩层、配置和额外开销。每次授权只覆盖核准的完整提交摘要，源码导出和构建前核对主线。主线前进时，即使在有效期内，也须核对新增的脚本、镜像与部署变更并重新授权。新授权仍要求主线从原基线快进或保持同一提交。复查配置摘要、工具、现场修订及现役基线，同时触发只执行一份。同一授权内已完成的提交不重复部署。重新授权后复核有效变更，各角色构建记录和发布目标均未变化时跳过部署。验收中主线推进、授权过期或私有配置变更会阻止继续晋升。可用 `pause` 暂停，恢复需重新授权。不得用 `init` 覆盖旧记录、丢失的账本或在途操作。
- **已锁定的候选。** 站点可选 `staged_builds`。其中 `source` 为 40 位小写十六进制提交，`builds` 为全部启用角色到本站 [BuildResult](#交付记录) 键的映射。只有主线提交匹配时才采用这批记录，复核角色输入、基础镜像、平台、构建工具、候选仓库、清单和配置摘要，拒绝用重新构建的近似产物替换指定摘要。其他提交按现役构建记录增量处理。仍须运行软件回归和适用的变更检查。运维方须保护候选记录、站点配置、检查命令及独占锁，禁止候选自行写入。
- **检查与维护。** 检查命令在原有输入外从 `WB_CONTEXT` 读取操作、提交、阶段和配置摘要，维护命令还接收 `action` 和上次 Helm 值 `previous`。核对通过后返回布尔 `passed` 和非空 `evidence`。可将 `probe` 配成 `python -m tools.delivery.probe NAMESPACE NAME --web-port PORT` 的参数数组，以独占回环端口转发到所核 Pod，复核页面、任务与任务列表。无网关时省略端口。各服务可在 `services` 中显式指定非 root 的 `runAsUser`、`runAsGroup`、`fsGroup`、`readOnlyRootFilesystem`、`resources` 和 `recreate`。
- **业务准入。** 配置 `PG_DSN` 后，`references` 和 `maintenance` 中的 `closed`、`migrate`、`rollback`、`open` 可分别调用 `python -m tools.delivery.admission 操作名`。`closed --seconds N` 超时仅在确认原应用可继续工作后延后，无法确认时保留待办。首装空库由 `migrate` 在关闭状态初始化，升级只执行摘要与本次控制面一致的迁移。启用工作角色时 `rollback` 和 `open` 另给 `--bindings 目录`，按 `runtime.template` 读取同名摘要加 `.json` 的 [Trial](../contracts/api/trial.py)，要求打包模式、命名空间和角色引用完全一致，核对旧绑定后原子切换。模板现仅支持单项目。业务兼容性和原生任务续跑还须按[验收隔离](#验收隔离)独立举证。
- **中断与恢复。** 查 `status` 的 `delivery.operation`、`pending`、站点锁、实际 Helm 修订及未释放资源。配置 `maintenance.idle` 独立确认构建、验收、资源和写入已停止后，按[故障处置](#故障与应用回退)执行 `python -m tools.delivery "$SITE" reconcile --operation "$OP" --decision "$DECISION"`。现场已成功时用 `resume` 补确认或清理，变更未落地用 `withdraw`，已确认失败且有兼容基线用 `rollback`。跨越结构 010 的例外按[升级要求](#数据库迁移)处置。首装仅对可识别的失败修订使用 `retry-install`。状态不明、回退失败、检查未通过时保留现场和容量预留，不盲目重放。每次新建修订或补确认时，在成功探针返回后、登记发布前再次检查授权和输入。若此时拒绝，保留待办与预留，不启动回退。已确认的发布可继续收尾。撤回或回退后重新授权。
- **定时调用。** [服务](../deploy/sites/workbench-delivery.service)与[定时器](../deploy/sites/workbench-delivery.timer)仅为模板。经站点另行授权后才可安装。[启动脚本](../deploy/images/auto.sh)从私有环境文件读取 `WB_BOOTSTRAP` 引导摘要、`WB_MAIN` 裸仓库、`WB_SITE` 配置文件、`WB_RECORDS` 站点记录目录和 `WB_OPTIONS` 参数文件。预载引导与当前镜像，保持记录路径容器内外一致，配置文件独占父目录以便观察原子替换。参数文件按行提供单个 `--选项=值`，显式指定隔离网络、临时目录、资源、构建目录、账本、只读材料及最小权限凭据。经批准的 Docker 访问只给可信运维进程。启动器不会隐式挂载 Docker 套接字或拉取镜像。

## 模块职责

`deploy/images/` 用 [Bake 目标](https://docs.docker.com/build/bake/reference/)定义角色、构建上下文、Dockerfile 阶段、依赖与平台参数。`deploy/chart/` 维护应用 Helm 模板。`deploy/sites/` 仅保存脱敏的[站点配置](architecture.md#运行拓扑)模板，包含[卷映射与挂载约束](architecture.md#工作站存储布局)。

`tools/delivery/` 维护一个交付工具及[交付记录格式](#交付记录)。手动与自动交付共用以下操作，按操作授予权限。

| 操作 | 工程负责 | 交由工具执行 |
| --- | --- | --- |
| `build` | 固定提交，检查材料与预算，选择目标，核对构建结果 | Git 提供源码与差异。uv、[pip wheel](https://pip.pypa.io/en/stable/topics/repeatable-installs/) 和 npm ci 处理标准依赖。Buildx Bake 组织目标，BuildKit 解析依赖、复用构建层并[输出候选镜像](https://docs.docker.com/build/exporters/image-registry/) |
| `verify` | 调用已有测试，核对候选、实际运行身份与验收证据 | pytest、前端测试工具和原生读取器验证行为，Kubernetes Job 承载隔离任务 |
| `release` | 核对站点基线与资格，管理维护状态、应用确认与回退 | [Skopeo](https://github.com/podman-container-tools/skopeo/blob/main/docs/skopeo-copy.1.md) 复制镜像，[Helm 4](https://helm.sh/docs/helm/helm_upgrade/) 安装、升级与[回退](https://helm.sh/docs/helm/helm_rollback/) |

[恢复工具](recovery.md#适用范围)复用交付记录格式，负责备份、归档和复建。新增基准或模型通常只需增加适配实现、目标声明和测试用例。交付工具不维护第二套构建依赖图、业务调度器或通用流水线引擎。

## 镜像划分

首版最多 8 个常规业务镜像目标，按独立构建和升级的运行环境计数。首个 LIBERO 闭环启用 5 个，其他目标[按需启用](scope.md#官方基准)。

| 业务目标 | 默认数量上限 | 角色与复用边界 |
| --- | ---: | --- |
| `web` | 1 | 前端与同源入口 |
| `control` | 1 | API、编排器和数据库迁移使用不同入口及权限 |
| `worker-data` | 1 | [输入准备](architecture.md#输入复用)、转换、质检、组合与导出 |
| `worker-sim-*` | 4 | 评测、采集与合成共用基准环境。不同基准的引擎、系统库、Python 依赖及接口兼容且实测通过时合并 |
| `worker-policy-*` | 1 | π0.5 推理与仿真独立构建和升级，按[运行绑定](architecture.md#仿真与推理)组合。复用前核对上游分支、依赖锁、相机和动作接口 |

另设 1 个运维镜像，交付与恢复工具共用，按入口授予权限。恢复入口须能独立启动。数据库、对象存储、仓库、集群及设备组件使用固定版本的上游镜像，单列清单。基础镜像、构建阶段与测试工具不列入业务目标，所有镜像均计入[容量预算](#容量与保留)。

任务、划分、权重、种子、资产、数据集、站点及开发、验收、正式环境的身份差异均不增加目标。不以在同一镜像内复制多套完整环境规避目标上限。新增目标须说明无法复用的依赖冲突、隔离要求或实测成本，列出容量和回退影响。突破上限须先经评审确认。

每个目标固定基础镜像摘要、上游源码及子模块修订、依赖锁和工具链，先构建低频依赖层，再加入适配代码。兼容目标共享依赖层。权重、资产、示范与数据集经[输入准备](architecture.md#输入复用)只读提供，不打入角色镜像。预拉取目标提供无需 GPU 的检查入口，准备与业务 Pod 使用所属环境的[有效拉取凭据](https://kubernetes.io/docs/concepts/containers/images/#ensure-image-pull-credential-verification)。

## 离线材料与仓库

材料库独立于工程、镜像仓库和业务对象存储。沿用库内清单，按启用目标补齐所选条目的相对路径、来源地址、固定版本、长度、摘要、许可、平台及 ABI。记录来源修订与本地摘要的核对范围。入口可访问仅证明来源可查。外部业务输入按[资源来源](architecture.md#业务版本与对象发布)登记。

1. **按需选材。** 按启用角色核对依赖锁、清单和上游摘要。覆盖仓库启动程序、K3s 及系统镜像、设备组件、工具容器、构建器与前端、基础镜像、源码及子模块、系统包、本地编译的 wheel 与其他平台依赖。首次加载的扩展、资源包、配置和分词器一并列入。共享层按摘要去重，列出可复用量、缺件与预计外网流量。
2. **增量补齐。** 仅受控的材料准备流程可在获准的联网环境取件。先在暂存区核对来源、许可、长度与摘要，再以新条目发布并更新清单，不覆盖已登记内容。移除前核对构建、业务和[恢复点](recovery.md#一致性恢复点)引用。未启用目标不预装。
3. **离线构建。** 按锁从只读构建上下文或本地包源取用选定条目，用 [BuildKit 挂载](https://docs.docker.com/build/cache/optimize/)避免将安装包写入镜像层。包源重定向、源码依赖和构建依赖须能离线解析。缺件时列明对象并停止受影响操作。常规交付由构建器直接输出到候选仓库。离线引导、归档和恢复按需生成 OCI 包。构建缓存和[运行缓存](architecture.md#输入复用)均须可丢弃。
4. **建立站点。** 从已核验介质独立启动仓库并导入镜像，按 [K3s 离线安装要求](https://docs.k3s.io/installation/airgap)准备节点。数据服务独立于应用部署。配置[内部拉取端点](https://docs.k3s.io/installation/private-registry)，禁用上游回退。构建器、节点及执行容器仅访问必要的内部端点。

构建者仅能写候选区，验收者按需只读，发布者独占正式区写权限和应用更新权限。业务节点按正式摘要拉取。优先使用具备分区授权能力的现有仓库。采用 Distribution 时，只有现成的[授权服务](https://distribution.github.io/distribution/spec/auth/token/)及回收隔离满足要求才共用实例。否则分设候选和正式实例，各自限制读写。禁止仅靠路径命名隔离。

## 变更分析

分别决定构建、重验与部署范围。按目标声明核对实际输入和已确认基线，覆盖动态注册、依赖锁、基础镜像和工具链。文件路径只用于初筛。依赖解析和层复用交给 Bake 与 BuildKit，工程按以下规则选择验收项。

| 变更 | 构建目标 | 必要验证 | 应用部署 |
| --- | --- | --- | --- |
| 仅说明文字 | 无 | 文档与链接。程序读取的材料按实际用途归类 | 无 |
| 仅页面样式 | `web` | 前端回归和受影响的浏览器流程 | 更新 Web |
| 仅 API 查询 | `control` | 接口、存储及共享镜像的全部入口 | 更新控制面 |
| 上游环境、基准适配器或原生生成代码 | 实际包含变更的执行目标 | 受影响的原生执行、质检、采集、合成和闭环接口 | 启用新镜像时更新对应绑定 |
| 推理库或模型适配代码 | 相关推理目标 | 前向、观测与动作映射、关联的闭环组合 | 启用新镜像时更新推理绑定 |
| 仅预分配比例或编译选项 | 无 | [前向与控制对照](architecture.md#推理复现)、单侧峰值、共存与性能。编译或动作行为变化时复验关联闭环 | 验收后更新运行绑定 |
| [轨迹契约](../contracts/trajectory/README.md)、容器间协议、公共依赖或共享层 | 有效输入变化的生产方与消费方 | 历史版本读回、接口兼容性、受影响组合和回退路径 | 协调更新相关角色 |
| 兼容的权重、基准资源、示范、任务或原生操作参数 | 无 | 仅补齐对应的[资源与适配证据](architecture.md#业务准入) | 无 |
| 首次启用已适配的基准 | 仅构建缺失且无可用构件的目标 | 材料、设备与新增组合 | 更新站点启用范围及角色绑定 |
| 评测协议 | 仅构建将协议打入镜像的角色 | 受影响的评测组合 | 镜像或部署配置变化时更新 |
| 仅 Chart、卷映射或容量策略 | 无 | 按差异检查渲染、卷身份、读写隔离和资源准入。显存策略变化时复验边界 | 更新站点配置，数据迁移另按[恢复方案](recovery.md#适用范围)执行 |
| 驱动、运行时、DRA 或 CDI | 仅重建有效输入改变的目标 | [目标节点与受影响组合](architecture.md#首个原生任务) | 独立设备维护 |
| 仅对象存储版本、入口、卷或权限 | 无 | 读写隔离、[发布](architecture.md#请求与存储)、停机、恢复兼容性 | [对象存储维护](#对象存储维护) |
| 数据库结构 | 包含迁移或访问逻辑变化的目标 | 空库初始化、升级、旧版读写与应用回退 | 按[迁移规则](#数据库迁移)执行 |
| 交付或恢复工具 | 共享运维镜像 | 两个入口的权限、既有记录读回、隔离演练和工具回退 | 独立更新运维节点的工具引用 |

新增执行逻辑（含自动生成的程序）须经代码审查、隔离验收和发布，不能通过参数或上传入口执行。仅部署配置变更可引用现役镜像。范围不明时扩大检查，来源、输入或现场基线不明时阻止自动发布。

## 验收隔离

发布前使用独立命名空间、数据库、对象存储空间、卷和凭据。以[网络策略](https://kubernetes.io/docs/concepts/services-networking/network-policies/)限制访问，验证候选无法读写正式数据或操作正式任务。需要 GPU 的检查使用[验收用卡窗口](architecture.md#验收用卡窗口)。候选不得控制窗口或读取另一侧的队列、任务详情及数据凭据。

`verify` 按变更影响与站点启用范围选择[现有用例](architecture.md#业务验收)，经隔离控制面按正式执行路径派发。核对命令、实例归属、镜像、设备、退出状态与产物。首次接入按候选组合验收，单侧更新与另一侧已确认的镜像配对。未受影响部分复用有效证据。业务侧的资源与适配检查无需调用交付工具。

## 交付记录

交付工具只维护以下三类结果。记录带格式版本、唯一标识和内容摘要，确认后不可覆盖。原始日志单独保存。

| 记录 | 必要内容 |
| --- | --- |
| `BuildResult` | 源提交、目标、有效输入摘要、工具版本、平台、仓库引用、镜像清单与配置摘要 |
| `Qualification` | 软件验收所用构建结果、角色组合、启动配置摘要、站点能力、代表输入、[负载范围及峰值](architecture.md#显存准入)、检查命令、判定与证据引用。涉及 Job 时记录 Job、Pod UID 和设备 |
| `Release` | 站点、启用范围、角色、镜像与已验运行配置映射、构建和验收引用、Chart 及配置快照、Helm 修订、兼容范围与运行核验结果 |

用 [Bake 元数据](https://docs.docker.com/reference/cli/docker/buildx/bake/)与仓库内容交叉核对。部署使用可拉取的清单摘要。使用多平台镜像时保留索引与所选平台清单的关系。相同输入独立构建出现不同摘要时，须查明差异并按实际镜像验收。

构建计划及可重算步骤无需持久化。候选和复制结果按摘要复查，验收任务复用执行记录。用卡窗口、迁移、站点指针及部署变化等中断后无法仅凭摘要重建的操作，事前记录标识、目标、基线与当前步骤，完成后核对现场并关闭待办。

## 站点互斥与维护

首版每个站点指定一个运维节点。发布、恢复、切换和仓库回收共用站点独占锁。备份用该锁固定[一致性恢复点](recovery.md#一致性恢复点)的边界，后续复制依靠引用保护。未决操作记录独立于应用部署保存。进程退出或站点重启后，须先处理未决操作。

正式站点在 PostgreSQL 中持久化维护范围与版本指针。API 与编排器在写入或领取任务的事务内核对当前角色、兼容范围和生效版本。首次安装、状态不明或版本不匹配时关闭受影响的新写入。发布锁只串行化运维操作。

| 影响范围 | 业务处置 |
| --- | --- |
| 纯展示或兼容的 API 查询 | 仅更新相关组件。保持执行与回调可用，现有 GPU 任务继续运行 |
| 兼容的执行器、启动配置或协议 | 新绑定确认后供新任务使用。运行、排队及暂停任务保留完整原绑定，不重建原 Job |
| 不兼容的接口、执行状态或设备配置 | 仅对受影响范围暂停新写入、准备和派发。正在准备的任务可完成准备，暂不派发。按[边界让出](architecture.md#分批执行与续跑)排空，保留必要的控制、取消、心跳、上传与提交权限 |
| 共享数据变更或无法证明隔离 | 扩大维护范围，现场或兼容性不明时暂停发布 |

变更前核对受影响任务能否以原绑定恢复。不可拆分任务无法在窗口内结束时保留原服务、延后发布。新版本不能继续处理已保存状态时，先解决兼容性或等原任务结束。不得强制截断或改写原绑定。

### 对象存储维护

应用发布与回退不得连带重启存储。存储服务、入口、权限或卷变更单独维护。涉及版本、持久卷或数据布局时先核对授权、[恢复点](recovery.md#一致性恢复点)与回退兼容性。依据[专项结果](m0.1-results.md#seaweedfs-停机专项)，目标镜像和站点通过[独立验收](#离线与自动交付)前，计划停机须有人值守。

1. **排空。** 取得站点锁并登记维护，暂停新上传、输入准备、派发、备份和回收。按[可恢复边界](architecture.md#分批执行与续跑)结束在途任务，保留必要的提交权限。核清在途请求、发布、删除和未决提交，等待备份结束或安全暂停。停止续发写授权，撤销或等待已有授权失效。无法确认停写时不得停机。排空逾期且原服务健康时撤销本次维护并延后。
2. **停止。** 终止前核查元数据日志写回状态。固定等待时长不能证明写回完成。无法确认时保全记录，延期或按异常恢复预案执行。按[专项方案](m0.1-validation.md#seaweedfs-停机专项)复验主进程退出耗时，设置[终止宽限期](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/#hook-handler-execution)时另计 `preStop` 耗时。记录信号、退出码、各组件关闭及日志写回结果。超时停止自动操作，未确认旧实例停止前不得另启写实例。
3. **重启与开放。** 包括故障自启，均须保持业务写入关闭。核对卷身份、实例、配置和启动日志。通过 S3 读回受保护样本并校验长度和摘要，复核授权、分段、版本和绑定。用隔离样本验证写入与拒绝路径。异常退出、写回未完成、需要重放或结果不明时，转入[异常恢复](recovery.md#对象存储异常恢复)。核验通过、未决项处理完毕并确认维护结束后才恢复业务。

#### 值守命令

[存储维护入口](../tools/delivery/storage.py)只控制准入和审计，不发起存储停启。私有站点 JSON 使用同一 `site` 与 `records`。在 `storage` 中登记原实例 UID `instance`、已核实的服务配置摘要 `service`、`volume.path` 和 `volume.identity`、`endpoint`、暂存桶 `stage`、正式桶 `bucket`、最终对象键前缀 `prefix` 和观测命令数组 `observe`。恢复站点须与核准的 `s3.stage`、`s3.final` 和 `s3.prefix` 一致。无前缀时可省略，暂存键始终不加前缀。用 `sample` 固定受保护版本的 `project`、`version`、清单摘要 `manifest` 和成员下标 `index`。设置 `PG_DSN`，复查时 `WB_STORAGE_READER` 指向只含 `accessKey` 与 `secretKey` 的受限文件，须能列举和读取两桶及相关分段。

1. 用唯一 ID 依次执行 `python -m tools.delivery.storage "$SITE" drain --operation "$OP"` 和同形式的 `close`。暂停自动发布，持久记录维护归属，期间不得更换执行模板。恢复点占用、尚有实例、未释放任务、分段、未决对象、回收、业务文件读取与复核在途或授权未到期时不能关闭。存储维护关闭后，仍可查询历史元数据，暂停业务文件读取与复核，值守工具可独立读回样本。只在交接前且原实例健康时允许 `defer` 撤回。旧实例失联且未决项阻塞关闭时，按[排空中断后的逐项处理](recovery.md#排空中断后的逐项处理)核清。
2. 由独立的站点观测命令核对实际卷、唯一实例、就绪和可写性，返回原样的 `target` 与 `context`、实测 `instance` 和证据。交接还要求请求和分段均已排空、元数据写回已确认。观测结束后复查卷身份、数据库归属、模板和关闭条件，样本读回后在开放事务中再次核对卷身份。任一不符时 `handoff --attended` 拒绝交接。人工维护后 `reopen --attended` 要求不同的新实例、旧实例确已停止、正常关闭及无重放证据、绑定核对、隔离写入和越权拒绝均通过。核对字段见[维护测试](../tests/integration/requests/test_site_storage.py)，测试夹具不能作为现场观测。
3. 异常情况保持关闭。按[对象存储异常恢复](recovery.md#对象存储异常恢复)独立执行 `python -m tools.recovery inspect --config "$RECOVERY" > "$AUDIT"`，核对引用、日志、摘要、授权和未决差异。观测方将审计文件 SHA-256 作为 `review` 绑定到此次操作与实例。使用原 ID 执行 `recover --attended --audit "$AUDIT"`，工具在锁内重新盘点业务表和对象，核对边界并完整读回样本，确认后才开放。中断时保留同一配置、操作和决定，按 `pending.phase` 复核后续办。`opening` 只表示已记录开放意图。若数据库仍处于排空或关闭状态，延期决定尚未提交，原实例已失联时可用同一操作继续排空、处理未决项或关闭，保留中断证据。若数据库仍关闭，发现重放或新实例再次更换时转入 `recovery`，保留首次异常摘要，须独立复核后使用 `recover`。若数据库已开放，只能按原决定和原观测实例补齐回执。完成后审计记录保存在 `storage-*.json`，下一次维护另取 ID 并更新原实例。

### 数据库迁移

迁移随控制面版本交付。首装从空库初始化。建表、核验关闭状态和登记本次维护操作在同一事务中完成。已有维护锁的站点须先核对归属，不能靠重试迁移接管。升级前在隔离副本核对结构版本、迁移耗时及新旧应用读写。优先增加兼容结构，再切换读写，退出回退期且无旧任务依赖后才移除旧结构。由发布者在站点锁内单次执行并记录结果。

**升级到 010。** 排空在途业务、核对回收队列和恢复点，在站点关闭期间停用旧回收器。旧队列没有明确的释放轮次，隐藏版本保留，所有者须[重新确认释放](../contracts/README.md#项目请求)。已进入删除的版本沿用原决定。数据库在进入删除前要求记录当前保护轮次，因此旧回收器不能根据隐藏状态直接删除。按最小权限核对回收账号对 `collection.release_epoch` 和 `versions.removal_epoch` 的读写。未启用回收的站点不因此扩大应用权限。

从 009 或更早的控制面升级，或向纯展示站点加入控制面时，选择已授权的自动交付或由受信的站点运维程序调用 [release](../tools/delivery/release.py)，传入操作号和执行准入迁移的 `operator`。只有维护开关的手动入口无法执行这个迁移。确认新版本后，不再把旧控制面或纯展示基线登记为可用回退，保留历史发布和恢复点。

- 自动交付停在 `migrate` 时，先核实原操作已停止、无并行写入、Helm 仍为精确基线。按[中断与恢复](#授权自动交付)使用 `resume`。工具重新验证原授权、可信源码、资格、站点镜像、模板和容量，复核原操作持有的关闭状态，幂等执行迁移并应用原候选。
- 迁移后基线不兼容，停在 `apply` 或 `prepare-rollback` 时，核对操作号、授权、候选和 Helm 值。预期修订已部署时仅用 `resume` 补确认。预期修订明确为 `failed` 时用 `retry-upgrade` 提交同一候选的下一修订。
- 仅在 `apply` 已记账但 Helm 未创建预期修订时，`retry-upgrade` 沿用预期修订号。首次尝试要求现场仍为原部署基线，后续尝试要求现场恰好是上一修订且为同一候选的失败记录。已暂停、授权过期、站点漂移或状态不明时保留待办和现场，执行独立恢复复核。

迁移完成后，使用 010 及以上的交付工具检查应用目标。不得切至缺少控制面、缺失结构声明或只支持 009 及更早结构的目标。升级前准备已通过隔离验证、支持 010 的回退应用和可恢复的旧库副本。没有兼容回退版本时，升级失败后保持关闭，核实恢复点、在途操作和数据库状态，再按[恢复方案](recovery.md#适用范围)处置。不能靠手改结构版本或删除列恢复开放。

分设迁移和应用账号时，按启用范围实测到批次提交。结构 009 起，仅开放评测也会在[登记来源](../src/workbench/datasets/service.py)时写入 `trajectory_labels`。除查询权限外，应用账号需有该表的 `INSERT` 和 `UPDATE (fingerprint)` 权限。用同一来源复验冲突更新，并确认不能改写划分或删除标签。若上传完成但登记失败，先核对运行、版本、未决上传和两桶对象，按[提交与恢复](architecture.md#分批执行与续跑)处理，不能用仿真成功信号代替提交回执。

失败时先确认实际结构和事务结果。旧应用可用时保留兼容结构并回退应用。兼容性不明时维持维护，按[恢复方案](recovery.md#适用范围)处置。破坏性数据库变更须另行授权，并在操作前确认可用恢复点。

### 工具自身更新

由已确认的工具版本构建候选。首次安装使用离线介质内固定摘要的引导版本。在隔离副本上用受影响的历史记录核对读取、目标操作、中断恢复及旧版接管。无未决操作时单独切换运维节点的工具摘要，保留上一可用摘要。更新失败恢复原引用。无法读取待办时保留现场，停止自动交付。候选不能自行批准晋升，恢复工具须能在应用不可用时启动。

在已确认的版本中运行 `python -m tools.delivery "$SITE" switch-tool --tool "$NEXT"`。站点的 `tool_check` 接收 `WB_TARGET` 中的新旧工具摘要、接管标记与现役、回退键。在独立副本验证两个入口、中断与旧版接管，原样返回 `tested` 和对应的布尔 `delivery`、`recovery`、`interruption`、`fallback`，附非空证据。未决交付或恢复点操作期间禁止切换。新版无法启动时，由上次已确认的旧版运行 `takeover --tool "$PREVIOUS"`，只允许切回保留的前任摘要，核对工具与站点后再授权。

## 发布事务

1. **触发。** 手动指定可信提交及站点。授权自动交付后，由 systemd 定时调用固定版本的工具容器，检查本地可信主线是否仍指向[获准的提交](#离线与自动交付)，并核对已批准的配置。合并重复请求。首装明确选择角色，无待交付变更时结束。
2. **构建与验收。** 按[变更分析](#变更分析)核对材料、[构建及回退峰值](#容量与保留)与有效证据，构建必要目标并按摘要读回。完成软件回归及必需的隔离检查。用卡结束后先释放窗口，缺少证据不得晋升。
3. **晋升。** 取得[站点独占锁](#站点互斥与维护)，复核目标、配置和现役基线。发生变化时释放锁并重算范围。升级时以本次变更前已确认的现役 `Release` 为失败回退目标，核对其配置、全部必要镜像的可拉取性及回退空间。首装无此项。既有回退指针仍按[镜像保留规则](#镜像版本与退役)保护。用 Skopeo 复制新增镜像，检查清单、摘要和引用。仅配置变更跳过复制。
4. **应用。** 按[影响范围](#站点互斥与维护)决定是否维护。需要排空时先复核上传、回调、进度与设备释放。按需执行迁移，再由 Helm 更新受影响的角色和配置。
5. **核验与确认。** 检查实际镜像、角色、运行配置、就绪状态和修订，正式环境只读复查关键查询，隔离环境做写入冒烟。通过后写入 `Release`，原子更新现役与最近一个已确认且兼容的回退指针。首装无回退版本。核对现场一致后解除本次维护、关闭待办并释放锁。

## 故障与应用回退

| 故障 | 处置 |
| --- | --- |
| 构建、验收或复制失败 | 现役指针不变。仅复用输入一致且已核验的结果 |
| 提交 Job、升级或确认时响应丢失 | 依据待办核对 UID、规格、实际镜像、Helm 修订与发布指针，禁止盲目重放 |
| 首次安装失败 | 保持入口关闭，保留持久卷和诊断记录，核对准备条件后重试 |
| 升级或冒烟失败 | 限制受影响范围的写入与派发。确认数据和在途任务兼容后，按[晋升时固定的版本](#发布事务)一并恢复启用范围、角色绑定与应用修订。核对实际镜像、既有输入版本与未完成任务的续跑条件，记录回退并校正指针后再开放。兼容性不明时按[恢复适用范围](recovery.md#适用范围)处理 |
| 回退失败或现场不明 | 保持维护，保全数据和操作记录，禁止自动重试部署 |
| 回退或撤回完成 | 暂停自动发布，重新确认提交、现场版本和站点基线后才能恢复 |
| 发布已确认但清理失败 | 保留确认结果，仅重试未完成的清理 |

## 容量与保留

站点按[存储布局](architecture.md#工作站存储布局)统一核算。工作站不重新分区，不为各目录固定分配容量。构建、输入准备、任务派发、发布、备份和恢复在开始及扩大占用前复核预算。同一文件系统上的目录和卷合并计算。每个涉及的文件系统均须满足下式。

> 当前可用空间 ≥ 安全余量 + 已准入操作尚未落盘的峰值增量 + 本次操作的峰值增量

已占用空间不重复扣减。共享层或硬链接仅在目标端确认仍共享时去重，否则按展开后的逻辑字节数计。串行阶段计前批留存和本批同时占用量。安全余量按站点留空、运行时回收和驱逐条件中最严格的要求确定，计入临时写入波动。

运维工具与编排器共用站点容量预留记录，仅正式编排器和运维工具可写。验收侧由交付工具代为登记。预留不足时暂停扩大占用，由交付工具追加申请。候选不得写入预留记录。记录和互斥锁放在运维节点的站点状态目录，工作站使用 NVMe 上的受限持久目录，独立于业务数据库、对象存储及应用部署。恢复工具在数据库不可用时也能按目标卷登记预留。迁至新站点时按目标现场重新核算，不套用源站预留。

按卷在短时互斥操作内核对、登记、调整和释放预留，记录操作标识与剩余峰值。耗时操作在锁外执行。中断后核对实例、文件与待办，未确认释放的预留继续计入。记录丢失或不可读时暂停新增占用，隔离相关操作并重建记录，禁止按零占用处理。大型构建、完整备份与恢复默认串行，运行中的业务仍计入预算。选型及独立开发阶段手工核算。

- **构建与交付。** 分列外网流量、盘间复制量和各卷峰值。计入下载暂存、解包、构建缓存、镜像输出、候选与正式仓库、节点镜像及新旧版本并存。按卷分别核算升级与回退两种峰值，后者包括节点重新拉取并展开回退镜像所需的增量。独立镜像存储分别计量。
- **业务与恢复。** 计入[跨盘副本](recovery.md#跨盘保护)、活跃输入、运行目录、编码转换、在途上传、恢复临时量和归档。受控复制计入暂存与正式对象并存的峰值及残留分段，另计读回流量。受保护副本按实际占用优先保留，即使兼作输入也不得计为可回收缓存。
- **空间不足。** 依次考虑无引用的临时文件与普通构建缓存、可再生输入缓存、符合[退役条件](#镜像版本与退役)的镜像。不得因空间不足删除原始材料、正式数据、保护副本、在途文件或待提交产物。复核实际释放量后仍不足时缩批或延后，禁止预支回收收益。

文件系统有余量时，仍须核对对象服务的可写卷、卷数上限及各桶扩容条件。[无法分配卷](m0.1-results.md#seaweedfs-停机专项)时暂停相应写入，核清未决上传和已提交对象。解除容量限制后先验证写入，再按[发布规则](architecture.md#业务版本与对象发布)恢复。

## 镜像版本与退役

每个业务目标通常在线保留现役、最近一个兼容回退和待验收候选各 1 个。按目标及平台清单摘要计，同摘要多标签只计一次。8 个目标常规最多 24 个在线版本。回退以站点确认的整份 [Release](#交付记录) 为准，禁止逐目标拼装版本。运维镜像按[工具自身更新](#工具自身更新)保留。

1. 新候选替换前先处理旧候选。无引用的失败候选最多保留至站点排查时限届满或同目标下次构建前，取较早者。被替换的无引用候选直接退役。构建失败未产出完整镜像时只处理缓存和暂存内容。
2. 运行、准备、排队、暂停、未决交付、其他站点、离线构建或在途备份仍需的版本继续保留。超额列明绑定和解除条件，暂停相应目标新增版本，直至退役或批准例外。引用来源不可读时禁止回收。
3. 历史记录保存摘要与证据。仅被旧恢复点引用的镜像在[独立归档](recovery.md#一致性恢复点)读回通过后可退出在线仓库。释放归档须同时排除回退指针、未决操作及所有有效恢复点的引用。
4. 构建缓存由 [BuildKit](https://docs.docker.com/build/cache/garbage-collection/) 按空间策略回收，节点镜像由 [kubelet](https://kubernetes.io/docs/concepts/architecture/garbage-collection/) 管理。仓库在站点锁内复核引用、退役无用清单，排空写入并只读或停服后执行 [Distribution GC](https://distribution.github.io/distribution/about/garbage-collection/)。完成后复核保留的清单与共享层。

## 交付验收

### 手动交付

- 在相同环境比较首次构建、重复构建、单角色变更和共享依赖变更。记录耗时、传输量、复用层数及各卷峰值，核对构建与重验范围。仅改站点配置时复用镜像。单独调整预分配或编译选项时，确认不构建、不复制镜像，按需重验，回退后新任务使用原配置。分别记录构建、仓库和节点占用，区分匿名内存与文件缓存。
- 在隔离目录模拟业务与构建并发申请、操作中断和容量不足。停用隔离业务库后由恢复工具登记和释放预留，再模拟记录不可读。核对预留未重复分配或提前释放，回收未触及正式数据、保护副本、在途文件及必要镜像。检查候选无写权限，交付工具代为追加预留。中断工具后核对运行中验收任务的预留仍在，确认退出并核清留存后才释放。
- 验证仓库权限与验收隔离。用隔离站点的发布与验收环境完成[设备交接](architecture.md#准备与设备交接)。执行首次安装、连续升级、故障回退和再次升级。在已有回退指针时，分别模拟变更前现役镜像缺失和新版本升级失败，确认前者阻止晋升，后者回到变更前的现役版本。维护期间尝试写入、派发及迟到回调。失败版本不得受理新业务。
- 连续升级时保留一项绑定旧镜像的暂停任务，核对目标数、同摘要多标签、候选替换、超额与退役条件。任务解除引用后复查现役及回退版本仍可拉取。
- 用已获验收资格的版本，在长任务运行中分别更新样式、兼容查询和兼容执行器。应用更新不得中断原任务，新任务采用新绑定。用不兼容更新和可续跑长任务验证维护让出，分别在升级、回退和撤销维护后核对原绑定、进度与唯一结果。并发暂停或取消不得被覆盖。用不可拆分任务验证延期和原版本继续服务。

### 离线与自动交付

- 在目标存储镜像和隔离卷上按[停机判据](m0.1-validation.md#seaweedfs-停机专项)复验选定的停止流程，覆盖[业务排空](#对象存储维护)、迟到授权、延期、卷不可分配、关闭不完整、延迟就绪与工具中断。核实应用部署和回退不重启存储，故障时不自动开放写入。自动维护另须验证不依赖启动次序的关闭流程，并重复通过适用的正常停机场景。
- 演练[工具自身更新](#工具自身更新)和[数据库迁移](#数据库迁移)失败后的接管，确认应用回退不会覆盖业务数据。
- 仅从选定介质复建，以空构建缓存和空软件包缓存完成构建、验收、发布与回退。记录外网请求与传输量，确认首次加载也无外部取件尝试。仅在试验副本中移除一项必需材料，确认明确报告缺件且未改写原库。
- 注入主线推进、重复触发、候选推送中断、验收响应丢失、升级中断、维护中重启和清理失败。核对[故障处置](#故障与应用回退)、维护让出与重启后的任务连续性及备份互斥。更换兼容权重与基准资源，核对构建次数与 Helm 修订均未变化。单独更新一个基准后复测关联组合，未受影响的执行目标摘要应保持不变。
