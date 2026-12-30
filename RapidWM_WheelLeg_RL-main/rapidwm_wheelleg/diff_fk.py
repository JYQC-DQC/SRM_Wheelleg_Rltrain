"""基于 MjModel 构建的通用树形可微 PyTorch 正运动学（支持自由、铰链、滑动与固定关节）。"""

from __future__ import annotations

from dataclasses import dataclass

import mujoco
import torch
import torch.nn as nn

from .rotations import axis_angle_to_mat, mm3, mv3, quat_to_mat


@dataclass(frozen=True)
class _BodyNode:
    body_id: int
    parent_slot: int      # 父节点槽位，root_body 为 -1（直接使用输入 p、R）
    joint_type: int       # 关节类型：-1 固定，2 滑动，3 铰链
    q_idx: int            # 拓扑 q_state 中的索引（固定关节为 -1）
    q_ref: float
    bpos: tuple[float, float, float]
    bquat: tuple[float, float, float, float]
    jpos: tuple[float, float, float]
    jaxis: tuple[float, float, float]


class DiffFK(nn.Module):
    """面向任意 MJCF 运动学树的批量可微正运动学，与 MuJoCo 的 d.xpos / d.xmat 严格对齐。"""

    def __init__(self, nodes: list[_BodyNode], out_slots: list[int], device: str | torch.device = "cpu"):
        super().__init__()
        self.nodes = nodes
        self.out_slots = out_slots
        dev = torch.device(device)
        bpos = torch.tensor([n.bpos for n in nodes], dtype=torch.float32, device=dev)
        bquat = torch.tensor([n.bquat for n in nodes], dtype=torch.float32, device=dev)
        jpos = torch.tensor([n.jpos for n in nodes], dtype=torch.float32, device=dev)
        jaxis = torch.tensor([n.jaxis for n in nodes], dtype=torch.float32, device=dev)
        qref = torch.tensor([n.q_ref for n in nodes], dtype=torch.float32, device=dev)
        self.register_buffer("bpos", bpos)
        self.register_buffer("bmat", quat_to_mat(bquat))
        self.register_buffer("jpos", jpos)
        self.register_buffer("jaxis", jaxis)
        self.register_buffer("qref", qref)

    @classmethod
    def from_mj_model(cls, m: mujoco.MjModel, topo, device: str | torch.device = "cpu") -> "DiffFK":
        root_bid = topo.root_body_id
        qpos_adr_to_idx = {adr: i for i, adr in enumerate(topo.qpos_adr)}

        needed: set[int] = {root_bid}
        for bid in topo.wheel_body_ids:
            cur = int(bid)
            while cur > 0:
                needed.add(cur)
                if cur == root_bid:
                    break
                cur = int(m.body_parentid[cur])

        order = sorted(needed)
        bid_to_slot = {b: i for i, b in enumerate(order)}
        nodes: list[_BodyNode] = []
        for bid in order:
            parent_bid = int(m.body_parentid[bid])
            p_slot = -1 if bid == root_bid else bid_to_slot[parent_bid]
            jnum = int(m.body_jntnum[bid])
            jadr = int(m.body_jntadr[bid])
            if bid == root_bid or jnum == 0:
                jtype, q_idx, q_ref = -1, -1, 0.0
                jpos = (0.0, 0.0, 0.0)
                jaxis = (0.0, 0.0, 1.0)
            else:
                jtype = int(m.jnt_type[jadr])
                q_adr = int(m.jnt_qposadr[jadr])
                q_idx = qpos_adr_to_idx.get(q_adr, -1)
                q_ref = float(m.qpos0[q_adr])
                jpos = tuple(float(x) for x in m.jnt_pos[jadr])
                jaxis = tuple(float(x) for x in m.jnt_axis[jadr])
            nodes.append(
                _BodyNode(
                    body_id=bid,
                    parent_slot=p_slot,
                    joint_type=jtype,
                    q_idx=q_idx,
                    q_ref=q_ref,
                    bpos=tuple(float(x) for x in m.body_pos[bid]),
                    bquat=tuple(float(x) for x in m.body_quat[bid]),
                    jpos=jpos,
                    jaxis=jaxis,
                )
            )
        out_slots = [bid_to_slot[int(b)] for b in topo.wheel_body_ids]
        return cls(nodes, out_slots, device=device)

    def forward(self, p_root: torch.Tensor, R_root: torch.Tensor, q_joints: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """返回受跟踪轮子 body 的 (xpos, xmat)，形状分别为 (..., K, 3) 与 (..., K, 3, 3)。"""
        lead = p_root.shape[:-1]
        pos_list: list[torch.Tensor] = []
        mat_list: list[torch.Tensor] = []

        for i, node in enumerate(self.nodes):
            if node.parent_slot < 0:
                pos_list.append(p_root)
                mat_list.append(R_root)
                continue
            p_p = pos_list[node.parent_slot]
            R_p = mat_list[node.parent_slot]
            bp = self.bpos[i].expand(*lead, 3)
            bm = self.bmat[i].expand(*lead, 3, 3)
            if node.joint_type == int(mujoco.mjtJoint.mjJNT_HINGE) and node.q_idx >= 0:
                ang = q_joints[..., node.q_idx] - self.qref[i]
                ax = self.jaxis[i].expand(*lead, 3)
                R_j = axis_angle_to_mat(ax, ang)
                R_rel = mm3(bm, R_j)
                jp = self.jpos[i].expand(*lead, 3)
                t_rel = bp + mv3(bm, jp) - mv3(R_rel, jp)
            elif node.joint_type == int(mujoco.mjtJoint.mjJNT_SLIDE) and node.q_idx >= 0:
                disp = (q_joints[..., node.q_idx] - self.qref[i]).unsqueeze(-1)
                ax = self.jaxis[i].expand(*lead, 3)
                R_rel = bm
                t_rel = bp + mv3(bm, ax * disp)
            else:
                R_rel = bm
                t_rel = bp
            pos_list.append(p_p + mv3(R_p, t_rel))
            mat_list.append(mm3(R_p, R_rel))

        xpos = torch.stack([pos_list[s] for s in self.out_slots], dim=-2)
        xmat = torch.stack([mat_list[s] for s in self.out_slots], dim=-3)
        return xpos, xmat
