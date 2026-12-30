from pathlib import Path

from torch import nn


def finish_c_header(pi: nn.Module, path: str) -> None:
    """对齐 RapidWM networks.Policy.forward 的镜像平均，保留原始 C99 调用接口。"""
    if not pi.symmetric:
        return
    header = Path(path)
    source = header.read_text(encoding="utf-8")
    entry = "static inline void rl_policy_step("
    if source.count(entry) != 1 or "rl_policy_single(" in source:
        raise ValueError(f"{path}: expected a fresh RapidWM rl_policy_step header")
    source = source.replace(entry, "static inline void rl_policy_single(")
    lines = [source, "#include <stdint.h>"]
    if f"#define RL_HIST {pi.hist}\n" not in source:
        raise ValueError(f"{path}: RL_HIST differs from policy history")
    for name, size in (("obs", pi.obs_dim), ("goal", pi.goal_dim), ("act", pi.act_dim)):
        macro = f"RL_{name.upper()}_DIM"
        if f"#define {macro} {size}\n" not in source:
            raise ValueError(f"{path}: {macro} differs from policy")
        perm = pi.get_buffer(f"m_{name}_perm").tolist()
        sign = pi.get_buffer(f"m_{name}_sign").tolist()
        if size > 32767 or sorted(perm) != list(range(size)) or len(sign) != size or set(sign) - {-1, 1}:
            raise ValueError(f"{path}: invalid {name} mirror")
        # 1 起始的有符号索引能表示第 0 通道的符号翻转。
        indices = ", ".join(str((i + 1) * int(s)) for i, s in zip(perm, sign, strict=True))
        lines.append(f"static const int16_t RL_M_{name.upper()}[{macro}] = {{{indices}}};")
    lines.append("""
static inline float rl_reflect(const float* x, int k) {
    return k > 0 ? x[k - 1] : -x[-k - 1];
}

static inline void rl_policy_step(const float* obs_hist, const float* goal, float* act_out) {
    float obs_m[RL_HIST * RL_OBS_DIM], goal_m[RL_GOAL_DIM], act_m[RL_ACT_DIM];
    for (int h = 0; h < RL_HIST; ++h) {
        const int offset = h * RL_OBS_DIM;
        for (int i = 0; i < RL_OBS_DIM; ++i)
            obs_m[offset + i] = rl_reflect(obs_hist + offset, RL_M_OBS[i]);
    }
    for (int i = 0; i < RL_GOAL_DIM; ++i)
        goal_m[i] = rl_reflect(goal, RL_M_GOAL[i]);
    rl_policy_single(obs_hist, goal, act_out);
    rl_policy_single(obs_m, goal_m, act_m);
    for (int i = 0; i < RL_ACT_DIM; ++i)
        act_out[i] = 0.5f * (act_out[i] + rl_reflect(act_m, RL_M_ACT[i]));
}
""")
    header.write_text("\n".join(lines), encoding="utf-8")
