# 上大轮腿 MuJoCo 模型（J001）
- 1127_chassis：纯底盘。1129_fixed_gimbal：固定云台与机身合并，无云台 yaw/pitch 自由度。
- 单独复制对应的整个目录即可。打开 demo_J001.xml（含平地）或 robot_J001.xml（不含地面，供自己的场景使用）。XML 与 meshes/ 的相对位置不要变。
- 两者均为浮基、38 个关节自由度、六处闭环、六路力矩输入：左 hip/crank/wheel，然后右 hip/crank/wheel。四髋 armature 各为 0.001 kg·m²。
- 此处仅是模型，未附训练权重、播放器、USD 或控制器。XML 保留源文件 1 ms 步长及髋 ±15 N·m 范围；策略 sim2sim 时须由同事的控制层对齐训练的 2 ms 物理步、10 ms 策略步、力矩范围及弹簧/阻尼。不要把无控制自由下落当作策略结果。
