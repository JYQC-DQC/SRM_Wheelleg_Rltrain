# 1129 单策略第三轮实验　趴姿起身、楼梯与多任务回归

2026-12-30，WorldModel 分支，远端 L40。**实验候选为 cross_40。保留 balance_450 作为默认回放。** 四种趴姿的独立复核已全部起身，普通下楼较好，连续上楼和带沿下楼仍未通过。高低站姿的零速漂移、混合场景中的连续动作仍需改进。所有结果均来自仿真。

## 对照结果

以下两列均为同一台云端机器的 MuJoCo 在线评测。站高从所处地面量到根原点。速度跟踪包含加速、转弯和反打过程，单位与命令一致。

| 指标 | balance_450 | cross_40 |
|---|---:|---:|
| 趴姿起身筛选，训练外 12 例 | 4/12 | 12/12 |
| 另一种子 32 例，每种 8 例 | 11/32 | 32/32 |
| 正向上楼 / 正向下楼 / 倒车下楼，各 10 条 | 0 / 8 / 9 | 0 / 9 / 9 |
| 斜入、改变速度和起点，各 10 条 | 0 / 9 / 7 | 0 / 9 / 7 |
| 平地在线未终止 | 22/22 | 22/22 |
| 原综合地图未终止 | 27/28 | 25/28 |
| 前进 / 倒车平均绝对误差，m/s | 0.476 / 0.385 | 0.358 / 0.388 |
| 转弯 / 自转平均绝对误差，rad/s | 0.498 / 0.458 | 0.431 / 0.408 |
| 站高平均绝对误差，cm | 1.33 | 0.75 |
| 从零速命令到刹停，距离 / 耗时 | 50.54 cm / 593 ms | 47.06 cm / 495 ms |
| 各场景倾角 P95 的均值 | 8.63° | 8.91° |
| 按键响应并落稳 | 5/5 | 5/5 |
| 按键至离地，五项均值 | 275.6 ms | 279.6 ms |
| 低跳 / 高跳静止峰值，cm | 56.36 / 56.32 | 56.88 / 56.93 |
| 原地高跳相对按键时的抬升，cm | 33.83 | 34.63 |
| 2.5 m/s 助跑高跳峰值，cm | 62.04 | 62.29 |
| 30 cm 实高隧道，距梁 3 m 从静止给 2.5 m/s，通过的按键时刻 | 1.25 s | 1.10 s |
| 零速 5 s，中位站高最大位移，cm | 3.35 | 1.41 |
| 零速 15 s，低 / 中 / 高站高最大位移，cm | 1.73 / 11.11 / 5.14 | 21.86 / 2.89 / 35.61 |

- cross_40 的 32 例起身首次稳定时间中位数 1.465 s，5 s 内最大水平偏移中位数 0.232 m，最坏 0.877 m。双后、双前、左前右后、左后右前各通过 8/8。起身时有显著移动，不允许据此声称能原地起身。起身复核从接管时刻计时，另有 160 ms 被动释放。
- 9 条普通楼梯均能正下和倒下，包括 21 cm × 6 级。20 cm 主立面带沿两向均失败。旧策略在云端标准测试还失败于 21 cm 正下，另一次 Windows 本机 CPU 回放则通过这一项，单次差异不能证明下楼已显著改善。
- 原综合地图中，旧模型终止于原版横板。cross_40 在原版缓楼梯上行、指令双阶、自转接助跑跳再转弯三个场景终止。独立平地的连续机动通过。原版横板与 30 cm 隧道是两套测试。隧道计入车体包络、首次触地点和落稳，2.5 m/s 的 25 个按键采样点里仅一个通过，cross_40 在 1.8 m/s 下无通过点。大小跳仍然几乎相同，未达到 0.71 m 目标。
- 67 份权重的标准自主上楼全部失败，最多越过 1 级。45 份按键复测在 0.55 s 给一次 0.71 m 脉冲，最多越过 3 级，无完整通过。另对 8 份权重各扫了 36 种接近组合，均未完整通过。去掉高度和净空预判、保留实际碰撞与数值保护后，cross_40 的 10 条上行仍全部撞底盘。初始 A/B/C 各到第 600 轮均为 0/9/9。J 第 750 轮在 6、8、10、12、14 cm 均能越过第一级，随后碰撞。后续值得在真实接触数据中分开统计碰阶、抬轮、首级承重和第二次发力，检验短窗内的预测与实际轮心轨迹偏差。

## 同一策略如何训练

沿用 [1129 固定云台、辨识执行器及部署结构](WORLD_MODEL_1129.md)。物理 500 Hz，策略 100 Hz，历史 8×22，目标 5×5，编码器 256–128，解码器 256–128–64，单个 Actor 共 138,726 个参数，继续使用镜像平均。地形只供训练侧使用。无额外姿态控制器、专用起身网络、平移自转、PPO 微调或逐级解锁。

1. [新增楼梯](../../shu_train/world_model/stairs.py) 是 P1 代表性剖面与缓阶扩展。6、8、10、12、14、16、18、20、21 cm 普通阶加 20 cm 带沿，踏面间距 35–70 cm，4–6 级。凸沿深 10 cm、高 5 cm，每级净升 15 cm。MuJoCo 与世界模型从相同方体生成地图，完整 P1 混合地图仍供回放。原楼梯、坡道、飞坡和横板保留。
2. A/B/C 的复位目标为平地驾驶和停稳 25%、自转 10%、主动跳跃 15%、连续动作 10%、原障碍区 10%、正上 15%、下楼 15%。主动跳跃片段在平地，实高隧道独立评测。新楼梯从第一轮覆盖全难度，下楼中 30% 倒车，27% 楼梯复位在中间踏面。上楼给 1–2 m/s 和 28.5–31.48 cm 站高，下楼给 1.5–2 m/s 幅值和 18–30 cm，部分片段减速停车再启动。楼梯不预发跳键。复位概率不等于训练帧占比。
3. A 只变采样和场景。B 在 A 上开启原版净空、向上速度、卡住与下落姿态项，系数依次为 2.4、1.6、−0.65、−3。C 对新场地补充 5.5 cm 高差识别，复用原版对应放松机制，增加连续的下楼俯仰角速度和过大下落速度代价。lift 在 C 上加入轮底相对下一踏面的高度差与接近立面时的上抬速度代价。没有新增布尔事件奖励或空中轮心回正。
4. [趴姿](../../shu_train/world_model/rise.py) 由闭链逆解、无电机输出的被动沉降和辨识弹簧状态生成。64 个训练接管态，按双后、双前、左前右后、左后右前 4∶1∶2∶2 抽样。起始给零速中位站高，保留数值、倾角和超速保护。D/E/F 初版一过最低站高即恢复普通保护，G 起改为连续 10 拍满足普通条件才恢复，最多宽限 1 s。所有候选以新判据重测。短腿引导只在训练前 35 拍起作用，前 25 拍将四髋参考从接管角线性移动至最短站姿，后 10 拍衰减误差代价，轮命令由策略学习。评测、ONNX 和 C 推理均无动作改写。
5. [重点回放](../../shu_train/world_model/focus.py) 从更大的候选批中优先纳入低位起身、上楼首阶附近的短转移，保留多数均匀样本。M/N/O 将优先区延伸至后续台阶。冻结 Actor 归一化只用于部分热启动组。动作噪声、EMA、静止权重、预测窗、更新批数、环境数等均有对照，组合变化不能归因于单一参数。

## L40 实验记录

每批三进程。A–I 从 balance_450 出发，J/K/L 从 I_400 出发，M/N/O 分别从 J_750、K_600、I_600 出发。F 使用 1,536 环境，其余每组 1,024 环境。每组保存 3 个等间隔检查点。完整参数在结果包的 A 到 O 子目录中。

| 组 | 模式 | 总轮次 | 楼梯 / 起身复位 | 引导系数 | 重点占比 | 世界模型 / Actor 帧 |
|---|---|---:|---|---:|---:|---|
| A / B / C | coverage / native / edge | 600 | 30% / 0 | 0 | 0 | 8 / 16 |
| D | coverage | 600 | 26% / 12% | 0 | 0 | 8 / 16 |
| E | edge | 600 | 30% / 18% | 0 | 0 | 10 / 20 |
| F | native | 600 | 34% / 22% | 0 | 0 | 8 / 16 |
| G | coverage | 600 | 22% / 14% | 0 | 18% | 8 / 16 |
| H | edge | 600 | 28% / 16% | 4 | 20% | 8 / 16 |
| I | native | 600 | 25% / 13% | 12 | 25% | 6 / 16 |
| J | lift | 750 | 42% / 10% | 7 | 28% | 6 / 16 |
| K | lift | 600 | 25% / 8% | 9 | 17% | 6 / 16 |
| L | native | 450 | 20% / 6% | 6 | 0 | 6 / 16 |
| M | lift | 900 | 36% / 12% | 12 | 25% | 6 / 16 |
| N | lift | 900 | 40% / 10% | 10 | 24% | 8 / 20 |
| O | lift | 600 | 26% / 8.5% | 10 | 12% | 6 / 16 |

从 45 份训练快照、21 份同源 EMA 策略参数插值和旧模型共 67 份中筛选。cross_40 将 I_600 和 N_300 的浮点策略参数按 60% 与 40% 线性插值，最终仍为一套固定权重。文件名中的 40 表示插值百分比，训练元数据继承 N_300。其世界模型和价值网络保留 N_300 的参数，继续训练应使用热启动并重置学习率。

[筛选工具](../../shu_train/world_model/rank.py) 暂用以下实验规则。平地 22 项零终止，不能漏跳、落稳失败或刹车失败。原地图至少 25/28 未终止，隧道至少一个采样点通过。28 份符合初筛。100 分按通用存活 16、前后转向与自转跟踪 12、高度和姿态 10、刹车 8、静止 8、按键与跳高 14、实高隧道 6、起身 10、楼梯 16 计算。旧模型 55.47，cross_40 为 63.29，cross_20 为 62.77。分数为本次工程排序，不能解释成通过概率。正式采用还需单独检查各任务短板。

- [平地](../../shu_train/world_model/metrics.py) 以双轮净空超过 1 cm、持续 30 ms 且向上作为离地，按键 600 ms 内响应，按键后 2 s 内双轮单独接地、倾角不超 15°、竖直速度绝对值小于 0.25 m/s 持续 150 ms 才记落稳。刹车要求水平速度低于 0.1 m/s 持续 200 ms，统计从给零速到稳定段起点的时间及最大位移。
- [楼梯](../../shu_train/world_model/stair_eval.py) 从距入口 1.3 m 给 1.8 m/s，顶端下行与下方上行分别出生。双轮越过末级，轮地接触无其他部件接地，姿态和竖速满足上述标准持续 150 ms，5 s 内无终止或出道，终点仍在出口外。斜入复核改为距入口 1.05 m、1.5 m/s、偏角 ±7°。没有把不摔或越过单级当成整段通过。
- [起身](../../shu_train/world_model/rise_eval.py) 使用独立种子 11291 和 11292。要求最后连续 0.5 s 双轮单独接地，倾角不超 10°、水平角速度范数不超 0.5 rad/s、竖速绝对值不超 0.2 m/s、站高误差不超 5 cm，5 s 内无终止。以接触判据衡量，未做真实载荷测量。

## 复核和回放

本地结果根目录为 `runs/shu_train/remote_1129/sweep_v3/`。比较表在 `comparison.html` 和 `comparison.csv`，详细 JSON 在 `reports/`，模型在 `exports/cross_40/`。归档 `J001_1129_L40_v3.zip` 已核对 SHA-256。32 组输入的 ONNX 和 C99 与 PyTorch 最大绝对误差分别为 9.54×10⁻⁷ 和 1.44×10⁻⁶ 以内。未做 H7 链接或实机验证。

```powershell
$v = 'runs/shu_train/remote_1129/sweep_v3'
& D:/Anaconda3/envs/mjlab/python.exe -B -m shu_train.world_model.rank "$v/reports" --csv "$v/verified.csv"
& D:/Anaconda3/envs/mjlab/python.exe -B -m shu_train.world_model.play --policy "$v/exports/cross_40/policy.onnx"
```

带云台回放增加 4 个起身和 3 个楼梯入口，共 44 个。选择后按 P 开始。楼梯行 0–9 按 6、8、10、12、14、16、18、20、21、20 cm 带沿排序。按 T 读取所选策略同目录的隧道评测时刻。回放与严格评测的终止条件不同，以 JSON 为准。默认回放仍打开 balance_450。

在远端 SHU-Train 工作目录可按下列参数重跑候选来源链。实际 I 组使用第 400、600 轮两份 EMA，K 使用第 600 轮，N 使用第 300 轮。原实验完整记录在 `runs/j001_gimbal_v3`。只在有权使用的训练机上运行，`out` 需要选择新的空目录。

```bash
source env.sh
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
out=runs/j001_rise_repeat
"$IR" -B -m shu_train.world_model train --robot shu_j001_1129 --backend warp --device cuda:0 --num_envs 1024 --iterations 600 --collect_steps 4 --ckpt_every 200 \
  --gamma 0.995 --buffer_steps 600 --log_every 50 --stop_clips 18 --jump_vz 5.5 --online_goals --reset_schedule --resume runs/j001_gimbal_v2/balance/ckpt_iter_450.pt --lr 0.00014 \
  --boost_factor 1.0 --wm_only_iters 25 --seed 52 --stair_prob 0.25 --stair_profile native --log_dir "$out/I" \
  --rise_prob 0.13 --rise_guide 12 --focus 0.25 --freeze_pi_norm --idle_weight 1.6 --wm_window 6 --wm_batches 5 --action_noise 0.07 --pi_lr_mult 1.15 --pi_ema 0.985
"$IR" -B -m shu_train.world_model train --robot shu_j001_1129 --backend warp --device cuda:0 --num_envs 1024 --iterations 600 --collect_steps 4 --ckpt_every 200 \
  --gamma 0.995 --buffer_steps 600 --log_every 50 --online_goals --reset_schedule --resume "$out/I/ckpt_iter_400.pt" --lr 0.000075 \
  --boost_factor 1.0 --wm_only_iters 25 --seed 56 --stair_prob 0.25 --stair_profile lift --log_dir "$out/K" \
  --rise_prob 0.08 --rise_guide 9 --focus 0.17 --freeze_pi_norm --idle_weight 2.2 --stop_clips 22 --action_noise 0.06 --pi_lr_mult 0.75 --wm_window 6 --wm_batches 4 --jump_vz 6.2 --air_clear 48 --pi_ema 0.985
"$IR" -B -m shu_train.world_model train --robot shu_j001_1129 --backend warp --device cuda:0 --num_envs 1024 --iterations 900 --collect_steps 4 --ckpt_every 300 \
  --gamma 0.995 --buffer_steps 600 --log_every 50 --stop_clips 18 --online_goals --reset_schedule --resume "$out/K/ckpt_iter_600.pt" --lr 0.00013 \
  --boost_factor 1.0 --wm_only_iters 25 --seed 62 --stair_prob 0.4 --stair_profile lift --log_dir "$out/N" \
  --rise_prob 0.10 --rise_guide 10 --focus 0.24 --full_flight --freeze_pi_norm --idle_weight 1.6 --action_noise 0.11 --wm_batches 4 --wm_window 8 --horizon 20 --pi_lr_mult 1.05 --jump_vz 6.2 --clearance_barrier 0.75
```

合成方式见结果包 `pairs.py`。复跑时将其中的 `root` 改为复跑目录并先创建 `cross` 和 `pair` 子目录。直接用本地归档重算时，I 的第 600 轮权重位于 `exports/I_600/ckpt_iter_600.pt`，需相应调整读取路径。复跑有随机性，需重新评估。
