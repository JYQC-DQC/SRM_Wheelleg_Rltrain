# RapidWM_WheelLeg_RL

### 一个通用轮腿世界模型强化学习框架：零改代码适配多种异构轮腿，单卡 RTX 4090 几分钟训练多能力单策略模型。

[![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](LICENSE)
[![Physics](https://img.shields.io/badge/Physics-MuJoCo%20%2F%20MuJoCo--Warp-0071e3.svg)](https://github.com/google-deepmind/mujoco_warp)

- **在线交互仿真网页（Web Demo）**：https://radiantforever.github.io/RapidWM_WheelLeg_RL/
- **作者**：[邱海宏 (Haihong Qiu)](https://github.com/RadiantForever)

---

## 项目亮点

- **单卡分钟级收敛**：单张 RTX 4090、仅占 **3.6 GB 显存**、全量域随机化开启，9 款轮腿从零训练 **1.20–2.01 分钟**达成 25 项核心评测全通（华南虎轮腿 **1.50 分钟**）。
- **单策略多能力**：同一轻量网络覆盖平地往返急停、高速小陀螺与变腿、原地/助跑/双跳、高台盲下、陡坡直上、飞坡跨坑、连续阶梯、两级等高台阶连跳与横板跨越。
- **跨构型零改代码**：覆盖 1.68–34.91 kg、串联开链 / 四闭环 / 五连杆 / 六闭环线性气弹簧构型，新增机型仅配一份 TOML 文件。
- **开箱复现与多端导出**：自包含华南虎轮腿资产，支持一键训练、25 项确定性 CPU 评测、解锁时间线提取及 **PyTorch / FP32 ONNX / 纯 C99 头文件**导出。

---

## 核心架构与技术原理

```text
  configs/robots/*.toml (URDF / MJCF)
         │  声明式接入 · 自动闭环注入 · 重力沉降标定
         ▼
  MuJoCo-Warp 并行仿真（512 环境 · 全量域随机化）
         │  实机本体观测历史 + 速度 / 高度 / 跳跃指令
         ▼
  半隐式世界模型（512×3 MLP · SO(3) 姿态积分）
         │  16 步可微想象轨迹 BPTT · 双 Critic · MuonAdam
         ▼
  25 项确定性 CPU 评测  ──▶  导出 PyTorch / ONNX / C99 头文件
```

> **纯本体底层运动策略（Proprioceptive Locomotion）**：本框架训练的是无需相机、雷达或高程图的纯本体底层控制策略，仅依赖 IMU、关节状态与外部速度/腿高/起跳指令。机器人可纯盲通过陡坡、连续阶梯与 40 cm 高台盲下；面对两级台阶、横板或凹坑时，只需由操作手遥控或上层规划模块给出起跳时机指令，策略即可自主完成滞空姿态控制与盲落地缓冲，可直接作为实机遥控或上层视觉导航的执行底座。

- **声明式 TOML + 通用可微正运动学（DiffFK）**：自动解析 URDF/MJCF 开链与闭链拓扑（含关节锁定、分关节 PD 与线性气弹簧），启动前自动重力沉降标定站立基准与静平衡腿角；纯 PyTorch 运动树正运动学实时提供无量纲化防劈叉、轮底离地间隙与底盘安全势垒梯度。
- **半隐式世界模型 + 16 步想象梯度（WorldModel-BPTT）**：512 并行环境配合 512×3 轻量世界模型预测广义加速度残差，通过 SO(3) 指数映射积分保证姿态正交性并叠加 DiffFK 轮心几何一致性损失；策略在 16 步（0.32 s）想象轨迹直接反传解析梯度，结合 CUDA Graph 采集更新仅占 3.6 GB 显存。
- **高稳定性梯度优化与精确镜像对称**：集成 **MuonAdam** 混合优化器、按腿部位置与轮速分组的梯度限幅（`ActionLayout`）、双 Critic 下界 `min(V1, V2)` 与输入梯度平滑、步间中位数伴随梯度裁剪、梯度尖峰门控及矢状面精确左右镜像对称增强，有效抑制越障训练中的梯度爆炸与腿部抖动。
- **电机外特性、跨尺度地形与全量六维域随机化**：内置四象限 PMSM 外特性裁剪与按体型自动缩放的程序化越障地形，全程开启六维域随机化（摩擦 `0.55–1.35`、质量 `0.88–1.12×`、质心 `±1.5 cm`、PD `0.85–1.15×`、延迟 `0–8 ms`、周期外力推搡），策略严格限定为本体观测历史，零特权泄漏。

---

## 目录结构

```text
RapidWM_WheelLeg_RL/
├── rapidwm_wheelleg/        # 核心包（MuJoCo-Warp 仿真 / DiffFK / 世界模型 BPTT / MuonAdam / 评测 / 导出）
├── configs/
│   ├── robots/              # 9 款开源轮腿声明式 TOML 配置
│   └── tasks/               # 平地（flat）、跳跃下台（jump_step）及标准/紧凑多能力越障任务（all_in_one_blind*）
├── assets/robots/           # 自包含华南虎轮腿 MJCF/网格资产（clone 即一键复现）
├── docs/                    # 评测标准文档（EVALUATION.md）
├── scripts/                 # 一键复现与 RTX 4090 训练脚本
├── tools/                   # 单模型能力解锁时间线提取脚本（extract_unlock_timeline.py）
└── tests/                   # 运动学、仿真一致性、优化器与端到端冒烟单元测试（38 项全部通过）
```

> 在线交互仿真网页托管于本仓库独立分支 `gh-pages`，直接访问：https://radiantforever.github.io/RapidWM_WheelLeg_RL/

---

## 快速开始

### 1. 训练环境要求

| 项目 | 最低 / 推荐要求 | 实测验证环境（1.20–2.01 分钟基准） |
| :--- | :--- | :--- |
| **操作系统** | Linux x86_64（推荐 Ubuntu 22.04 / 24.04）<br>*(CPU 评测与导出支持 Linux / macOS / Windows)* | Ubuntu Linux x86_64 |
| **GPU（训练）** | 支持 CUDA 的 NVIDIA 显卡，显存 ≥ 8 GB（默认 512 环境仅占 **~3.6 GB**）<br>*默认开启 `--amp bf16`（需 Ampere RTX 30 系列及以上）；旧卡可传 `EXTRA_ARGS="--amp none"`* | 单卡 **NVIDIA GeForce RTX 4090 (24 GB)**<br>（默认 512 环境约 3.6 GB / 148 W） |
| **驱动与 CUDA** | NVIDIA 驱动匹配 PyTorch CUDA 版本（推荐 CUDA 12.x） | Driver `580.126` / CUDA `12.8` |
| **CPU 与内存** | 8 核及以上 CPU，16 GB+ 内存（用于快速 25 项确定性 CPU 评测） | 16+ 核 x86_64 CPU |
| **Python** | Python `3.11+`（强烈建议全新虚拟环境） | Python `3.11.14` |
| **核心依赖** | `torch>=2.5`（CUDA 版）、`mujoco>=4.1`、`mujoco-warp`、`warp-lang`、`numpy>=1.26`、`onnx>=1.16` | `torch 2.9.1+cu128` · `mujoco 4.2.0`<br>`mujoco-warp 4.2.0` · `warp-lang 1.20.1` · `onnx 1.20.0` |

> **首次运行提示**：全新环境首次启动 MuJoCo-Warp 训练时，Warp 会自动编译 CUDA 内核并缓存至 `~/.cache/warp/`（约需 1–2 分钟）；编译完成后所有后续训练都会直接复用缓存，纯训练时间即达 1.20–2.01 分钟。

### 2. 环境安装

```bash
# 1. 创建全新 Python 3.11+ 虚拟环境（以 conda 为例，也可用 venv）
conda create -n rapidwm python=3.11 -y
conda activate rapidwm

# 2. 安装对应本机 CUDA 版本的 PyTorch（若环境已装 CUDA 版 PyTorch 可跳过此步）
pip install torch --index-url https://download.pytorch.org/whl/cu128

# 3. 克隆仓库并安装本项目与 GPU / 导出依赖
git clone https://github.com/RadiantForever/RapidWM_WheelLeg_RL.git
cd RapidWM_WheelLeg_RL
pip install -e ".[gpu,export]"
```

> 若在预装旧版 `mujoco 3.x` 的已有环境中安装后出现 `libmujoco.so` 或 `mujoco._specs` 报错，执行以下命令修复即可：
> ```bash
> pip install --force-reinstall --no-deps mujoco mujoco-core mujoco-studio
> ```

### 3. 一键从零训练（华南虎轮腿 · 约 1.50 分钟全通 25 项核心评测）

```bash
# 默认运行 1500 轮并自动执行 25 项评测与模型导出（RTX 4090 约第 1000 轮 / 1.50 分钟达成 25/25 核心全通）
./scripts/reproduce_1p6min.sh
```

或指定任意 9 款轮腿之一训练（仓库仅自包含华南虎轮腿网格资产；其余 8 款需先从下方开源机械结构仓库下载 URDF/MJCF 并对应修改 `configs/robots/<id>.toml` 中的 `asset` 路径，或放于同级 `../多轮腿模型/` 目录）：

```bash
# 使用默认 512 环境配置训练指定机型
ROBOT=wheelbipe_v14_2 TASK=all_in_one_blind ITERS=1500 ./scripts/train_4090.sh

# 紧凑型桌面双轮足（妙动 BENI，需先按上述说明放置外部模型文件）
ROBOT=mondo_beni TASK=all_in_one_blind_compact ITERS=1000 ./scripts/train_4090.sh

# 直接调用 Python 模块自定义超参（512 环境极速收敛默认参数）
python -m rapidwm_wheelleg.train \
  --robot wheelbipe_v14_2 \
  --task all_in_one_blind \
  --backend warp \
  --num_envs 512 \
  --wm_hidden 512,512,512 \
  --wm_batch 1536 --pi_batch 512 \
  --wm_only_iters 50 --warmup_steps 32 --buffer_steps 300 \
  --wm_batches 3 --critic_epochs 3 --critic_minibatches 2 \
  --lr 0.0007 --pi_lr_mult 1.35 --boost_factor 1.6 --boost_hold 200 \
  --pi_ema 0.99 --horizon 16 --iterations 1500 \
  --symmetric --twin_critic \
  --critic_smoothness 0.001 \
  --adjoint_clip 3.0 --spike_scale 2.0 \
  --wm_body_loss 1.0 --clearance_barrier 0.4 \
  --amp bf16 --no_compile --ckpt_every 150 --save_snapshots \
  --log_dir logs/run_wheelbipe
```

### 4. 25 项评测、时间线提取、手柄交互与模型导出

```bash
# 确定性 CPU MuJoCo 标准 25 项核心评测
python -m rapidwm_wheelleg.eval --ckpt logs/run_wheelbipe/best.pt --seconds 5.0

# 提取单次训练中 9 大能力的精确墙钟解锁时间线
python tools/extract_unlock_timeline.py --log_dir logs/run_wheelbipe

# 一键导出 policy_infer.pt / policy.onnx / policy_weights.h（纯 C99 头文件）
python -m rapidwm_wheelleg.export --ckpt logs/run_wheelbipe/best.pt --out_dir logs/run_wheelbipe/exported

# 本地 MuJoCo 键盘/手柄实时交互测试
python -m rapidwm_wheelleg.play_gamepad --ckpt logs/run_wheelbipe/best.pt

# 运行单元测试（38 项全部通过）
pytest tests/
```

---

## 如何接入你自己的轮腿机器人

新增轮腿**无需修改 Python 源码**，仅需 3 步：

1. 放入机器人的 MuJoCo `.xml` 或 `.urdf` 文件（URDF 会自动编译为 MJCF）。
2. 参考 `configs/robots/` 下相近构型新建 `configs/robots/<your_robot>.toml`，配置模型路径 `asset`、轮子半径 `wheel_radius`、前进方向偏置 `root_yaw_deg`、主动/锁定关节、左右对称映射、分关节 PD/力矩/转速上限及速度与高度包络。
3. 执行 `ROBOT=<your_robot> TASK=all_in_one_blind ./scripts/train_4090.sh` 启动训练。

---

## 标准 25 项核心评测体系

完整评测规则、跌倒判定、跨体型缩放公式与 25 项场景明细见独立文档：**[标准 25 项核心评测规范（docs/EVALUATION.md）](docs/EVALUATION.md)**。

`python -m rapidwm_wheelleg.eval` 与 `tools/extract_unlock_timeline.py` 共享完全一致的 **25 项确定性 CPU MuJoCo 评测**（每项连续运行 5.0 秒，要求全程零摔倒并达到对应爬升/推进指标）。

为公平覆盖从 1.68 kg 迷你机型到 34.91 kg 全尺寸机型，所有评测指令与地形尺寸均**按机型物理尺度自动等比例缩放**（全尺寸标准机型如华南虎轮腿 `z_stand ≥ 0.27 m` 执行 1:1 基准尺寸）：
- **速度、角速度与腿高指令**：按各机型 TOML 的 `vx_range`、`wz_range`、`height_range` 与 `peak_range` 包络等比例采样；
- **高台盲下与坡道高度**：未在 TOML 显式写死 `step_heights` 时，四级高台默认按 `(0.45, 0.70, 0.95, 1.20) × z_stand` 缩放；10° 缓坡与 24° 陡坡保持坡角不变，坡顶高度分别按 `1.5 × z_stand` 与 `2.0 × z_stand` 缩放；
- **飞坡跨坑、两级台阶与横板尺寸**：当 `z_stand < 0.27 m` 时，飞坡按 `sc = clip(z_stand / 0.27, 0.52, 1.0)` 缩放坡高与坡长、按 `sc²` 缩放凹坑宽度；两级台阶与横板按 `sc = clip(z_stand / 0.27, 0.36, 1.0)` 缩放高度与横板宽度（两级台阶踏面间距保持 80 cm）；
- **连续缓阶梯单级高度**：按各机型轮子半径 `wheel_radius` 封顶缩放（`min(2.5 cm, 0.42 × wheel_radius)`）。

| 能力类别 | 评测数 | 涵盖场景（以全尺寸基准标注，其余机型按上述物理尺度等比例缩放） |
| :--- | :---: | :--- |
| 1. 平地速度与急停 | 4 项 | 原地静立、中速前进、最高速前进、高速倒车 |
| 2. 小陀螺与变腿高 | 5 项 | 低姿行进、高姿行进、中速小陀螺、高速小陀螺、陀螺平移 |
| 3. 跳跃能力 | 4 项 | 小幅原地跳、大幅原地跳、行进助跑跳、连续双跳 |
| 4. 高台盲下缓冲 | 4 项 | 15 / 24 / 32 / 40 cm 四级高台下落稳落 |
| 5. 坡道通行 | 4 项 | 10° 缓坡直上、24° 陡坡直上、24° 陡坡坡上起跳、24° 陡坡下行 |
| 6. 飞坡跨坑 | 1 项 | 17° 飞坡冲刺越过 60 cm 凹坑 |
| 7. 连续上台阶 | 1 项 | 连续 8 级缓阶梯平稳上行（基准 2.5 cm × 8 级） |
| 8. 跳两级等高台阶 | 1 项 | 两级等高台阶连跳登顶（基准 20+20 cm · 间隔 80 cm） |
| 9. 跳通道横板 | 1 项 | 行进跃过通道横板障碍（基准 27×35 cm） |

---

## 九款验证轮腿与开源机械结构来源

| 序号 | 机型名称 | 机械构型 | 整机质量 | 25/25 收敛耗时 | 机械结构上游仓库 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | 华南虎轮腿（SCUT） | 6 闭环并联 + 线性气弹簧 | 23.30 kg | 1.50 分钟 | https://github.com/scutrobotlab/wheeled-legged_RL |
| 2 | RMInfantry 四闭环并联轮腿 | 四闭环平行连杆 | 14.05 kg | 1.42 分钟 | https://github.com/chen-jiangnan/RMInfantry_wheelLegged_ws |
| 3 | 复旦大学星云EGA轮腿 | 6 自由度串联步兵 | 18.35 kg | 1.30 分钟 | https://github.com/yly-true/fudan_rl_wheel_leg |
| 4 | 本末刑天双轮足（TITA） | 串联 8 自由度 | 27.69 kg | 1.85 分钟 | https://github.com/DDTRobot/tita_rl |
| 5 | 辽科大平衡轮腿（COD） | 四闭环连杆 | 19.00 kg | 1.39 分钟 | https://github.com/GrassFanWang/COD-2026RoboMaster-Balance-Simulation_File |
| 6 | 妙动跟拍双轮足（BENI） | 串联 6+2 自由度 | 1.68 kg | 1.20 分钟 | https://github.com/Mondo-Robotics/Open-Beni |
| 7 | 逐际动力 TRON 1 | 串联 8 自由度 | 22.27 kg | 1.41 分钟 | https://github.com/limxdynamics/tron1-robot-description |
| 8 | 逐际动力 TRON 2 | 串联 10 自由度 | 34.91 kg | 2.01 分钟 | https://github.com/limxdynamics/tron2-robot-description |
| 9 | RMInfantry 五连杆并联云台轮腿 | 五连杆并联 + 云台 | 24.75 kg | 1.96 分钟 | https://github.com/chen-jiangnan/RMInfantry_wheelLegged_ws |

---

## 站在优秀开源生态的肩膀上

- **MuJoCo**：https://github.com/google-deepmind/mujoco
- **MuJoCo Warp**：https://github.com/google-deepmind/mujoco_warp
- **BlinkMimic**：https://github.com/fuyichen0725/blinkmimic
- **SuperMimic**：https://github.com/HybridRobotics/supermimic
- **SuperMimic-wheelbipe**：https://github.com/RadiantForever/supermimic_wheelbipe
- **MimicNow**：https://github.com/wangyenjen/MimicNow
- **AnyMotion**：https://fan-ziqi.github.io/anymotion/
- **Muon**：https://github.com/KellerJordan/Muon

---

## 开源许可

本项目代码采用 [BSD-3-Clause License](LICENSE) 开源许可协议。
