#!/bin/bash
# Start from the SHU cloud root. The inherited file lock prevents duplicate workers after reconnects.
set -e
source env.sh
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
V=RapidWM_WheelLeg_RL-main/outputs/continuous_1129
M=RapidWM_WheelLeg_RL-main.continuous
mkdir -p "$V"
case "$1" in worker|judge) role="$1" ;; *) echo 'Expected worker or judge' >&2; exit 2 ;; esac
exec 9>"$V/$role.lock"
flock -n 9 || exit 0
echo $$ > "$V/$role.pid"
while [ ! -e "$V/STOP" ]; do
    date -Is
    "$IR" -B -m "$M.$role" || echo "$role exited with $?"
    if [ -f "$V/STOP" ]; then break; fi
    sleep 15
done
