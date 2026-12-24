# 自建任务后续设计

本主题按[功能范围](scope.md#后续扩展)独立立项。下列需求与候选方法仅供后续评审，不触发当前的依赖安装、镜像构建或验收。

## 使用范围

从桌面工业操作开始，再扩展到厨房和房间。用户在自建任务中编辑场景，保存和复用模板。支持单臂和双臂，不涉及灵巧手。

| 任务 | 操作范围 |
| --- | --- |
| 工件上下料 | 在料盘指定穴位和工装间双向取放工件，可改变穴位、占用情况和工件位姿 |
| 整盘上下料 | 在工作台与料架间取放整盘，支持双臂共同搬运，保持盘内工件稳定 |
| 螺钉锁付 | 电批直装于机械臂末端，由工装固定或另一臂扶持工件，完成对准、啮合、旋入和撤出。按仿真条件评价操作，不对实际紧固质量或工艺合规性作出结论 |

- 支持基础几何体创建、外部模型导入与组合，编辑尺寸、材质、碰撞体、质量、惯量及关节。复杂网格和精细材质由外部工具制作。
- 在三维视图中完成摆放、吸附、对齐、层级和坐标变换，调整相机、光照、初始状态与随机化范围。支持原生预览、暂停、单步和重置。
- 导入自有机器人。按臂配置关节、平行夹爪或直装电批、工具中心点、传感器及控制参数。保留接触控制、力控与精密装配研究所需的操作和反馈能力。
- 任务定义包含指令、引用对象、执行上限及可组合的区域、距离、接触、关节、工具、抓放和时序条件。任务可引用子任务，无需预先编排动作。评测、遥操作和合成共用目标与判据，自建结果单独计分。

## 引擎与控制

立项后再设场景契约和引擎适配目录。MuJoCo 与 Isaac Sim 复用节点、单位、坐标系、姿态和事件定义。机器人保留导入源与网格依赖，支持 URDF、[MJCF](https://mujoco.readthedocs.io/en/stable/modeling.html) 和 [USD](https://docs.isaacsim.omniverse.nvidia.com/latest/importer_exporter/import_urdf.html)。各引擎独立配置映射、接触与渲染参数。复用基准资源须重新适配和质检，不承诺自动转换。

1. 在引擎外采样一次，保存具体初始条件和种子。分别记录两端加载及稳定后的状态。用同一判定逻辑、容差和持续时间处理原生状态。信号不足或物理条件不等价时保留差异，标明不可比项。
2. 自动核对引用、尺寸、关节、碰撞、穿透、静置稳定性和相机输出。问题定位到节点。按需启用人工标注、通过、驳回与复查，人工意见不能覆盖阻断项。草稿预览沿用[交互会话](architecture.md#交互会话)规则。
3. 独立操作检查双臂碰撞，顺序协作依据实际完成事件，共同搬运保持相对位姿和时间同步。按任务实现必要的位置、力或柔顺控制。电批主轴独立于腕关节，轴向反馈控制进给，异常时中止并记录原因。
4. 模型评测与合成分别核对适配条件。沿用[轨迹契约](../contracts/trajectory/README.md)的时间轴与来源规则。按需扩展电批启停、旋向、转角、转速、进给深度、轴向目标与反馈、阶段和异常，区分腕部力矩和主轴扭矩。验收布局变化、协同关系、异常识别和数据划分。

## 合成方法调研

两端均需支持遥操作、运动规划生成及少量示范扩增。下表为待评估的方法。确认选型后再确定编辑器输入与方法专属接口。

| 选型问题 | 优先比较的做法 | 边界与代价 |
| --- | --- | --- |
| 无示范时如何生成重复取放动作 | 参考 [UR 料盘模板](https://www.universal-robots.com/manuals/EN/HTML/SW5_19/Content/prod-usr-man/software/PolyScope/content/Template/new_pallet_en.htm)，比较[对象相对路径点](https://github.com/stepjam/RLBench/blob/master/tutorials/simple_task.md)与[任务脚本](https://github.com/RoboTwin-Platform/RoboTwin/blob/main/envs/place_a2b_left.py)驱动规划器 | 比较新增穴位、换盘及换机器人时的标注量、碰撞模型和代码改动。工业模板仅作设计参考 |
| 如何扩增少量示范 | [MimicGen](https://mimicgen.github.io/docs/tutorials/datagen_custom.html) 和 [Isaac Lab Mimic](https://isaac-sim.github.io/IsaacLab/v2.3.2/source/overview/imitation-learning/teleop_imitation.html) 按对象位姿迁移片段，必要时比较 [SkillGen](https://proceedings.mlr.press/v270/garrett25a.html) 的规划衔接 | 需支持对象位姿、片段边界和动作转换，分别核对两端控制器与标注成本 |
| 两臂如何共同搬运 | 参考 [RoboEval 抬盘](https://robo-eval.github.io/RoboEval-Documentation/tasks/lift-tray.html)，比较[双臂约束规划](https://bornaparo.github.io/coordinated-bimanual-motion-planning/)与[协同示范迁移](https://github.com/isaac-sim/IsaacLab/blob/v2.3.2/source/isaaclab_mimic/isaaclab_mimic/datagen/data_generator.py) | 需同时约束两端相对位姿和料盘姿态。分别生成再对齐时长不能证明协作可行 |
| 如何模拟直装电批 | 参考 [UR 轴向跟随](https://www.universal-robots.com/manuals/EN/HTML/SW5_26/Content/prod-usr-man/software/PolyScope/content/Template/commandtab_screwdriving_en.htm)及 [AURSAD 工具数据](https://arxiv.org/abs/2102.01409)，优先评估接触反馈、旋转与进给耦合和模拟阻力 | [MuJoCo 螺纹示例](https://github.com/google-deepmind/mujoco/blob/main/model/plugin/sdf/nutbolt.xml)与 [Isaac Lab Factory](https://github.com/isaac-sim/IsaacLab/blob/v2.3.2/source/isaaclab_tasks/isaaclab_tasks/direct/factory/factory_env.py#L318-L337)可供试验，均不足以单独证明电批锁付可用 |

操作顺序随目标变化时再评估[任务与运动联合规划](https://github.com/caelan/pddlstream)。已有适配策略后可比较[纠错采集](https://arxiv.org/abs/2612.05265)。[模型辅助编写任务代码](https://robotwin-platform.github.io/doc/usage/expert-code-gen.html)属于开发手段，遵守[代码交付规则](delivery.md#变更分析)。不预设脚本语言或技能序列。

## 选型与验收边界

选型时使用简化几何体和固定输入，逐引擎比较接入与标注工时、有效轨迹数、失败原因和资源消耗。单个样例只证明接口可行。用独立测量区分反馈控制与预设动作，保留失败和重试记录。

| 对象 | 最小选型问题 | 业务验收 |
| --- | --- | --- |
| 工件 | 规划轨迹能否执行，示范能否迁移到未示教位置 | 双向取放后工件稳定，源与目标穴位占用正确 |
| 料盘 | 双臂控制是否同步，能否保持相对位姿 | 改变起点后完成整盘进出料架，控制倾角并检出脱离或掉落 |
| 电批 | 能否独立读取接触、扭矩与进给，反馈能否改变控制输出 | 分别在固定及扶持条件下区分正常锁付、偏位、空转和受阻 |
