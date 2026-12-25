# Embodied Sim Workbench · 具身仿真工作台

[平台功能范围](docs/scope.md) · [实施计划与当前进度](docs/roadmap.md) · [协作规范](AGENTS.md)

## 技术文档

- [系统架构](docs/architecture.md) — 模块职责、[工作站存储布局](docs/architecture.md#工作站存储布局)、资源版本、执行调度与业务验收
- [执行与产物契约](contracts/README.md) — [项目请求](contracts/README.md#项目请求)、运行配置、实例消息和批次清单。[开发与测试容器](docs/delivery.md#开发与测试容器)提供离线验证入口
- [轨迹数据契约](contracts/trajectory/README.md) — 采集范围、落盘格式、时序与批次提交
- [M0.1 技术验证方案](docs/m0.1-validation.md) — 工作站基线、材料盘点、分批预算与判据。实测见[选型记录](docs/m0.1-results.md)
- [构建与发布](docs/delivery.md) — [镜像划分](docs/delivery.md#镜像划分)与[版本保留](docs/delivery.md#镜像版本与退役)、离线材料、[容量预算](docs/delivery.md#容量与保留)、部署与回退
- [备份与恢复](docs/recovery.md) — [跨盘保护](docs/recovery.md#跨盘保护)、[完整恢复点](docs/recovery.md#一致性恢复点)、站点复建与写入权切换

后续设计见[自建任务](docs/custom-tasks.md)。
