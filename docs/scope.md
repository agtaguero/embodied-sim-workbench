# 平台功能范围

首版面向单人本地工作站，按需安装下列四个基准，提供模型评测、原生数据生产与数据集交付。训练和微调在平台外完成。

## 官方基准

| 基准 | 评测范围 | 匹配的 π0.5 权重 | 原生数据生产 |
| --- | --- | --- | --- |
| [LIBERO](https://github.com/Lifelong-Robot-Learning/LIBERO) | Spatial、Object、Goal、LIBERO-10 | 覆盖所选套件的 LIBERO 微调版 | [示范采集](https://github.com/Lifelong-Robot-Learning/LIBERO/blob/master/scripts/collect_demonstration.py) |
| [RoboTwin 2.0](https://robotwin-platform.github.io/leaderboard.html) | 官方任务集，分别报告 Clean 和 Randomized 结果 | 匹配机器人及训练条件的多任务版或对应单任务版 | [专家脚本与运动规划](https://robotwin-platform.github.io/doc/usage/collect-data.html) |
| [RoboCasa365](https://robocasa.ai/docs/build/html/benchmarking/multitask_learning.html) | 多任务评测，使用 pretrain 划分 | 对应多任务预训练版本 | [适用任务的 MimicGen 扩增](https://robocasa.ai/docs/build/html/use_cases/mimicgen.html) |
| [RoboDojo](https://github.com/RoboDojo-Benchmark/RoboDojo) | 仿真任务，按能力维度报告成功率和完成得分 | 匹配仿真机器人、相机与动作接口的适配版 | 上游评测版无原生合成入口 |

四个基准缺少匹配权重时须补齐。官方结果限于指定版本的原生任务、机器人、资产、场景和协议。RoboCasa365 的目标任务微调评测不在首版范围内。

## 工作台

| 入口 | 用户操作 |
| --- | --- |
| Benchmark | 浏览任务与协议，查看可用操作、所需资源及不可用原因，发起评测、采集或合成 |
| 资源库 | [登记外部材料或上传资源](architecture.md#业务版本与对象发布)，查看版本、来源、依赖和检查结果 |
| 模型库 | 按模型族管理微调版本、训练来源、适用任务和验证结果，查看[保护状态](recovery.md#跨盘保护) |
| 实验与运行 | 查看进度、日志和录像，取消、回放与比较结果。按[轨迹留存规则](../contracts/trajectory/README.md#存储与读取)指定回合，在协议允许的批次边界暂停和续跑 |
| 数据集 | 检索、质检、筛选、组合轨迹，按[平台轨迹格式](../contracts/trajectory/README.md)交付。选择需[跨盘保护](recovery.md#跨盘保护)的版本，删除前查看引用和保护状态 |

## 模型与评测

首版仅接入 π0.5，复用本地权重。支持单任务试跑、选定任务评测和完整官方协议评测，可比较相同任务及协议下的不同权重。实际覆盖范围随结果展示。

## 数据生产

保留原生示范、生成轨迹及成败明细，记录来源、划分和质量结论。为外部微调提供图像、指令、机器人状态和动作数据。

## 后续扩展

[自建任务](custom-tasks.md)不纳入首版。后续按需扩展基准、模型族和部署站点。
