# SHU-Train｜上大无云台轮腿底盘

**上大专用代码、配置和回归测试只在 [shu_train/](shu_train/)；文档在 [docs/上大轮腿训练方案/](docs/上大轮腿训练方案/)。** 在本仓根目录执行 `python -m shu_train.isaac.scripts.train --task p1-flat --check-only`；正式训练输出默认 `runs/shu_train/<run-name>/`。不会从旧训练分支引入同名模块。

P1 通行先练平地，再练被动落地与预设起身，最后混合地形；不另训旧 recovery。P2 练原地自转，P3 练按键跳跃。三套策略各有自己的速度估计器。训练取消航向保持，直行下发 `wz_cmd=0`，实测偏航角速度仍参与误差扣分，主动转向继续跟踪带符号的下发指令。这里记录训练合同，不代表已完成 Isaac/GPU 训练或实车验证。

- [轮腿机器人强化学习训练与部署](docs/上大轮腿训练方案/轮腿机器人强化学习训练与部署.md)　策略设计、系统辨识、板端部署与实车零速振荡分析。
- [训练顺序、学习率、检查命令与校准交接](docs/上大轮腿训练方案/TRAINING.md)
- [策略输入、历史帧与动作合同](docs/上大轮腿训练方案/INTERFACE.md)
- [上大训练方案：奖励、课程与待定项](docs/上大轮腿训练方案/README.md)
- [扫频与辨识指南](docs/SWEEP_IDENT.md)
- [轮腿 RL 执行手册](docs/轮腿RL_执行手册.md)和[推进指南](docs/轮腿RL_推进指南_v2.md)保留了固件分工、H7 推理和上车验证流程。当前 SHU 的观测、历史帧和动作按[冻结的 v4 接口](docs/上大轮腿训练方案/INTERFACE.md)执行，增益与执行限幅以所选训练运行的配套配置为准。

本仓负责训练与策略导出；固件部署和辨识在 `D:/Code-RM/github` 的 `wheelleg_RL` 分支进行。缺少本车 CAD、USD 或实测参数时保留 `null`，不借用参考车数据启动正式训练。方案里的历史实现固定在[参考车快照 1a56b67](https://github.com/JYQC-DQC/SRM_Wheelleg_Rltrain/tree/1a56b67067accd185bc5e7c41175dc0795e3d8fb)，不是本分支的训练入口。

纯数值及训练接口回归：`python -m pytest -q`；静态检查：`python -m ruff check .` 和 `python -m ruff format --check .`。安装目标训练与导出依赖后可覆盖 PPO 更新和 ONNX 对拍；这些检查不代替 Isaac 动力学或实车验收。
