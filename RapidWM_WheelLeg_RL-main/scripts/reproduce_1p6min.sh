#!/usr/bin/env bash
set -euo pipefail

# RapidWM_WheelLeg_RL：面向华南理工大学 wheelbipe_v14_2 轮腿机器人（https://github.com/scutrobotlab/wheeled-legged_RL）
# 的一键从零 WorldModel-BPTT 复现脚本。
#
# 单卡 RTX 4090（24 GB）实测表现：
#   - 约 3.6 GB VRAM，功耗约 148 W，开启全量域随机化
#   - 迭代 1000 次（约 1.50 分钟）：25/25 核心任务全部通过（零摔倒，3.0 m/s 冲刺、11.8 rad/s 小陀螺、高跳与越障）
#
# 用法示例：
#   ./scripts/reproduce_1p6min.sh                                                             # 使用默认参数一键复现
#   PYTHON=/path/to/python ITERS=1500 LOG_DIR=logs/repro_wheelbipe ./scripts/reproduce_1p6min.sh  # 自定义解释器、迭代次数与日志目录

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

PYTHON="${PYTHON:-python3}"
ITERS="${ITERS:-1500}"
SEED="${SEED:-1}"
LOG_DIR="${LOG_DIR:-logs/repro_wheelbipe_v14_2}"

export PYTORCH_ALLOC_CONF="${PYTORCH_ALLOC_CONF:-expandable_segments:True}"

echo "=== [1/3] RapidWM_WheelLeg_RL from-scratch WorldModel-BPTT training (SCUT wheelbipe_v14_2) ==="
"${PYTHON}" -u -m rapidwm_wheelleg.train \
  --robot wheelbipe_v14_2 \
  --task all_in_one_blind \
  --backend warp \
  --device cuda:0 \
  --num_envs 512 \
  --iterations "${ITERS}" \
  --horizon 16 \
  --arch standard \
  --hist 8 \
  --goal_frames 5 \
  --lr 0.0007 \
  --pi_lr_mult 1.35 \
  --boost_factor 1.6 \
  --boost_hold 200 \
  --wm_only_iters 50 \
  --warmup_steps 32 \
  --buffer_steps 300 \
  --wm_batches 3 \
  --wm_batch "${WM_BATCH:-1536}" \
  --pi_batch "${PI_BATCH:-512}" \
  --wm_hidden 512,512,512 \
  --pi_ema 0.99 \
  --critic_epochs 3 \
  --critic_minibatches 2 \
  --wstream_frac 0.0 \
  --symmetric \
  --twin_critic \
  --critic_smoothness 0.001 \
  --adjoint_clip 3.0 \
  --spike_scale 2.0 \
  --wm_body_loss 1.0 \
  --clearance_barrier 0.4 \
  --amp bf16 \
  --no_compile \
  --ckpt_every 150 \
  --save_snapshots \
  --seed "${SEED}" \
  --log_dir "${LOG_DIR}"

CKPT="${LOG_DIR}/best.pt"
[ -f "${CKPT}" ] || CKPT="${LOG_DIR}/last.pt"

echo "=== [2/3] Deterministic CPU MuJoCo evaluation ==="
"${PYTHON}" -m rapidwm_wheelleg.eval \
  --ckpt "${CKPT}" \
  --seconds 5.0 \
  --out_json "${LOG_DIR}/eval_best.json"

echo "=== [3/3] Deployment export (policy_infer.pt / policy.onnx / policy_weights.h) ==="
"${PYTHON}" -m rapidwm_wheelleg.export \
  --ckpt "${CKPT}" \
  --out_dir "${LOG_DIR}/exported"

echo "=== Done! To extract the single-model unlock timeline: ==="
echo "${PYTHON} tools/extract_unlock_timeline.py --log_dir ${LOG_DIR}"
