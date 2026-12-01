# 1129 固定云台直接驱动交付（2026-12-01）

这是独立资产交付，不覆盖 1127 的训练配置。来源：桌面 `wheel_leg_1129/wheel_leg_1129_fixed_gimbal` 的 URDF、MJCF、meshes。重新走纯底盘的直接驱动转换，不使用随交付的旧版 USD 场景。固定云台整体并入 base_link，不添加云台控制通道。比纯底盘增加约 4.7357 kg 和一个机身碰撞箱；39 个刚体、38 个关节自由度、51 个碰撞形状、六处闭链，六路驱动顺序不变。

交付：桌面 `SHU_1129_固定云台_直接驱动.zip` 及同名解压目录。压缩包 SHA-256：`c5c3d7879c910264866939aa653d7c97f63e52758f2cb62bd47563981d58f35d`。Isaac 首选 J001，J0 为 armature 对照；两者均为独立 USD，无平面、无外部依赖、内部驱动 PD 全零。MuJoCo 内包有 robot（无地面）与 demo（含地面）的 J0/J001 XML、URDF 和 meshes。MuJoCo 模型保留原 CAD 导出默认控制范围及阻尼；正式 sim2sim 必须覆盖为训练用外部执行器，不能直接把 XML 自带的髋 ±15 N·m 当训练包络。

| 实际检查 | 结果 |
|---|---|
| MuJoCo 减速前后质量 / 装配位整车质心（相对根原点） | 18.991048828 kg；XYZ = −20.36 / −0.80 / +86.08 mm |
| MuJoCo J001 架空外驱跟踪 | 最大销点差约 0.0007 mm，最终角误差约 1.08e−6 rad |
| 云端 Isaac Sim 5.1 双实例重新加载 | 两实例均 18.99104691 kg；六个闭链接头、无 gear、外部驱动通过 |
| Isaac 无外部驱动力下落 | 2 ms × 300 步；J001 最大销点差 0.0730 mm，J0 0.0617 mm |

以上是资产验证，不是带云台策略训练或实车验收。1127 的资产 SHA 与整车最低点碰撞树不能直接复用为 1129 的。完整测量和逐文件校验见交付包。

## P1 平地训练入口

在 SHU-Train 根目录执行：

```powershell
python -m shu_train.isaac.scripts.train --task p1-flat --robot shu_train/config/robot_1129_fixed_gimbal.yaml --check-only
```

正式运行去掉 `--check-only`，并指定 `--run-name`。此配置仅用于 P1 平地；评估仍需填写已有的评估参数。默认 `robot.yaml` 仍为 1127。将交付版 `SHU_1129_FixedGimbal_Direct_J001.usd` 放到配置同目录，或用 `SHU_1129_DIRECT_USD` 指定绝对路径；本机也可从桌面交付目录自动找到。启动前校验 J001 的 SHA-256，不接受 J0 或 1127。原 `SHU_DIRECT_USD` 仍只用于 1127。

1129 简化 URDF 生成的 `direct_collision_1129.json` 只改变 `base_link` 的包络；关节树、CAD 限位和 MJCF 闭链锚点不变，因此继续使用 `direct_spawn_1127.yaml` 与原底盘标定。正式运行的 `params/run.json` 记录所选配置、USD 身份和 SHA-256，以及实际快照的重置表和 1129 碰撞树的 SHA-256。

```powershell
python -m shu_train.tools.direct_collision_tree ../experiments/shu_1129_fixed_direct/model/simple.urdf shu_train/config/direct_collision_1129.json
```

**云台包络注意：** 显式自碰扫描发现云台箱与右 hip / crank 凸包最多重叠约 7 / 22 mm。这不是实物干涉量。交付保持原本禁用自碰，若要开启，需先细化包络；见[姿态扫描](J001_SPAWN_ENVELOPE.md)。

## 8192 并行的两机训练（2026-12-01）

两台各跑一份 P1-flat，从头训练，不共享 checkpoint。每台 8192 环境、10000 次 PPO 更新、每 200 轮保存；归档配置在实例上的 `/root/gpufree-data/SHU_flat_8192_v1/p1_run.yaml`，不改变仓库其他任务的默认配方。每轮 48 个策略步。进程通过独立 session 后台运行，SSH 断开不影响；关闭实例会中断。

| 实例端口 | 资产 | 实例上的运行目录（相对 `/root/gpufree-data/SHU_flat_8192_v1/`） |
|---|---|---|
| 31442 | 1127 纯底盘 J001 | `code/runs/shu_train/p1_flat_1127/` |
| 30973 | 1129 固定云台 J001 | `code/runs/shu_train/p1_flat_1129/` |

两机可在各自实例运行 `tail -f /root/gpufree-data/SHU_flat_8192_v1/train.log`。训练目录的 `params/` 含实际配置和资产哈希。`model_0.pt` 为第一次更新后存档，随后是 `model_200.pt`、`model_400.pt` 等，正常收尾时还会保存末轮。训练 checkpoint 不是已验收的实车策略。
