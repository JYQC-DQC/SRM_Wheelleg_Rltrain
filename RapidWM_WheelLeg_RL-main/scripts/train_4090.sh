#!/usr/bin/env bash
set -euo pipefail

# RapidWM_WheelLeg_RL — 通用轮腿世界模型单卡 RTX 4090 训练脚本（WorldModel-BPTT + MuJoCo-Warp）
# 默认采用实测最优 1.5 分钟极速收敛超参（单卡 RTX 4090 仅占 ~3.6 GB 显存，全量域随机化开启）
#
# 用法示例：
#   ./scripts/train_4090.sh                                           # 华南虎轮腿（SCUT wheeled-legged_RL）1.5 分钟从零多能力训练
#   ROBOT=mondo_beni TASK=all_in_one_blind_compact ITERS=1000 ./scripts/train_4090.sh  # 紧凑型轮腿（mondo_beni）综合能力训练
#   ROBOT=ddt_tita TASK=jump_step ITERS=1500 ./scripts/train_4090.sh  # 任意开源轮腿 TOML 一键训练
#   TASK=flat ITERS=2000 ./scripts/train_4090.sh                      # 纯平地高速/小陀螺/变腿

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

PYTHON="${PYTHON:-python3}"
ROBOT="${ROBOT:-wheelbipe_v14_2}"
TASK="${TASK:-all_in_one_blind}"
ARCH="${ARCH:-standard}"
NUM_ENVS="${NUM_ENVS:-512}"
ITERS="${ITERS:-1500}"
HORIZON="${HORIZON:-16}"
WM_HIDDEN="${WM_HIDDEN:-512,512,512}"
WM_BATCH="${WM_BATCH:-1536}"
PI_BATCH="${PI_BATCH:-512}"
SEED="${SEED:-1}"
LOG_DIR="${LOG_DIR:-logs/wm_${ROBOT}_${TASK}}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

export PYTORCH_ALLOC_CONF="${PYTORCH_ALLOC_CONF:-expandable_segments:True}"

echo "=== [1/3] RapidWM_WheelLeg_RL (WorldModel-BPTT) | ${ROBOT} / ${TASK} ==="
"${PYTHON}" -u -m rapidwm_wheelleg.train \
  --robot "${ROBOT}" \
  --task "${TASK}" \
  --backend warp \
  --device cuda:0 \
  --num_envs "${NUM_ENVS}" \
  --arch "${ARCH}" \
  --iterations "${ITERS}" \
  --horizon "${HORIZON}" \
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
  --wm_batch "${WM_BATCH}" \
  --pi_batch "${PI_BATCH}" \
  --wm_hidden "${WM_HIDDEN}" \
  --pi_ema 0.99 \
  --critic_epochs 3 \
  --critic_minibatches 2 \
  --wstream_frac 0.0 \
  --symmetric --twin_critic --critic_smoothness 1e-3 \
  --adjoint_clip 3.0 --spike_scale 2.0 \
  --wm_body_loss 1.0 --clearance_barrier 0.4 \
  --amp bf16 \
  --no_compile \
  --ckpt_every 150 \
  --save_snapshots \
  --seed "${SEED}" \
  --log_dir "${LOG_DIR}" \
  ${EXTRA_ARGS}

CKPT="${LOG_DIR}/best.pt"
[ -f "${CKPT}" ] || CKPT="${LOG_DIR}/last.pt"

echo "=== [2/3] Deterministic CPU MuJoCo Evaluation ==="
"${PYTHON}" -m rapidwm_wheelleg.eval --ckpt "${CKPT}" --seconds 5.0 --out_json "${LOG_DIR}/eval_best.json"

echo "=== [3/3] Deployment Export (PT / ONNX / C99) ==="
"${PYTHON}" -m rapidwm_wheelleg.export --ckpt "${CKPT}" --out_dir "${LOG_DIR}/exported"
echo "=== Done! Artifacts in ${LOG_DIR} ==="
