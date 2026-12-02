# SCUT 旧台阶播放器地图快照

源自旧仓 `SRM_Wheelleg_Rltrain/runs/stairs_viewer/`。2026-11-16 的 `last_launch.json`
指向 `35f2f23_latest/model_1400.pt`、`course.xml`、`up_one` 第 2 行；同次播放器日志确认已加载 88 个地块。
正式入口 `tools/play_stairs.py` / `tools/play_stairs.ps1` 调用 `wheelleg/mujoco_terrain.py`。
独立包 `terrain_sim2sim_5f764e8_latest.zip` 的 checkpoint 记录较早，但其中的 `course.xml` 和 `map.json`
与最后启动使用的文件逐字节相同。`runs/scut_experience/scene.xml` 是旧机器人来源，不是最后启动的世界地形。

- `terrain.xml`：摘取 `course.xml` 的 937 个世界地形 geom、照明及所引用的 16 个高度场、地面材质和纹理；
  不带 SCUT 机器人、策略、执行器、求解器配置或旧机绝对路径。几何、样本、摩擦维持原值。
  为 J001 将 `contype/conaffinity` 改为 `2/1` 并使用默认可见的组 0（组 3 保留给 J001 碰撞显示）。
- `map.json`：原始出生点清单，内部行索引为 0～7；Python API 使用播放器的 1～8 行。
- `LICENSE.txt`：旧仓 MIT 许可。

| 原文件 | SHA-256 |
|---|---|
| `course.xml` | `d94e332d4a4ee04b9ac9e5c1099791256b1f4b4da324ebcf495d604357fdeadb` |
| `map.json` | `b92a4a4c4e8bec1af82e0b93a4ab280a9f06e25038da667cd979ab3202941a34` |

这是仿真台阶、坡道、井字和粗糙地形的回放地图，不是实测场地，也不含旧体验场的练习跳隧道。
本次不改变 P1/P2/P3 训练地形、跳跃任务或策略接口。
