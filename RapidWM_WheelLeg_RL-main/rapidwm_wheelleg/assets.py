"""URDF 到 MJCF 资产编译器、保质量关节锁定融合器、绝对网格路径解析器及 `urdf-init` 命令行工具。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET

import mujoco
import numpy as np

from .config import PKG_ROOT, EqualitySpec, RobotConfig

DEFAULT_CACHE_DIR = os.path.join(PKG_ROOT, ".cache", "compiled_xml")


def _matches_any(name: str, patterns: tuple[str, ...]) -> bool:
    return any(re.fullmatch(pat, name) for pat in patterns)


def _rewrite_mesh_paths_to_abs(root: ET.Element, src_dir: str) -> None:
    compiler = root.find("compiler")
    meshdir = ""
    texturedir = ""
    if compiler is not None:
        if compiler.get("meshdir"):
            meshdir = compiler.get("meshdir", "")
            compiler.attrib.pop("meshdir", None)
        if compiler.get("texturedir"):
            texturedir = compiler.get("texturedir", "")
            compiler.attrib.pop("texturedir", None)
    base_mesh = os.path.normpath(os.path.join(src_dir, meshdir)) if meshdir else src_dir
    base_tex = os.path.normpath(os.path.join(src_dir, texturedir)) if texturedir else base_mesh
    for mesh in root.findall(".//asset/mesh"):
        f = mesh.get("file")
        if f and not os.path.isabs(f):
            mesh.set("file", os.path.normpath(os.path.join(base_mesh, f)))
    for tex in root.findall(".//asset/texture"):
        f = tex.get("file")
        if f and not os.path.isabs(f):
            tex.set("file", os.path.normpath(os.path.join(base_tex, f)))


def _urdf_root_meta(urdf_text: str) -> tuple[str, dict[str, str] | None]:
    try:
        u = ET.fromstring(urdf_text)
        links = {el.get("name", ""): el for el in u.findall("link") if el.get("name")}
        children = {el.get("link", "") for el in u.findall("joint/child") if el.get("link")}
        root_name = next((ln for ln in links if ln not in children), "base_link")
        el = links.get(root_name)
        inert_attrs: dict[str, str] | None = None
        if el is not None:
            iner = el.find("inertial")
            if iner is not None:
                orig = iner.find("origin")
                mass_el = iner.find("mass")
                mat = iner.find("inertia")
                pos = orig.get("xyz", "0 0 0") if orig is not None else "0 0 0"
                mass = mass_el.get("value", "1.0") if mass_el is not None else "1.0"
                if mat is not None:
                    ixx, iyy, izz = float(mat.get("ixx", "0")), float(mat.get("iyy", "0")), float(mat.get("izz", "0"))
                    ixy, ixz, iyz = float(mat.get("ixy", "0")), float(mat.get("ixz", "0")), float(mat.get("iyz", "0"))
                    M = np.array([[ixx, ixy, ixz], [ixy, iyy, iyz], [ixz, iyz, izz]], dtype=np.float64)
                    eigs = np.linalg.eigvalsh(M)
                    if float(mass) > 1e-4 and float(eigs.min()) > 1e-7:
                        inert_attrs = {"pos": pos, "mass": mass, "fullinertia": f"{ixx:g} {iyy:g} {izz:g} {ixy:g} {ixz:g} {iyz:g}"}
                    else:
                        inert_attrs = {"pos": pos, "mass": str(max(float(mass), 0.01)), "diaginertia": "0.001 0.001 0.001"}
                else:
                    inert_attrs = {"pos": pos, "mass": str(max(float(mass), 0.01)), "diaginertia": "0.01 0.01 0.01"}
        return root_name, inert_attrs
    except ET.ParseError:
        return "base_link", None


def _prefer_mujoco_safe_stl(path: str) -> str:
    """当二进制 STL 缺失或超过 MuJoCo 的 20 万面数上限时，优先回退到同目录的 *_del.STL。"""
    if not path.lower().endswith(".stl"):
        return path
    stem, ext = os.path.splitext(path)
    alt = f"{stem}_del{ext}"
    if not os.path.isfile(path):
        return alt if os.path.isfile(alt) else path
    try:
        import struct
        with open(path, "rb") as fh:
            hdr = fh.read(84)
        if len(hdr) == 84:
            n_faces = struct.unpack("<I", hdr[80:84])[0]
            if n_faces > 200_000 and os.path.isfile(alt):
                return alt
    except OSError:
        pass
    return path


def _resolve_urdf_mesh_path(fn: str, src_dir: str) -> str:
    if not fn:
        return fn
    if fn.startswith("package://"):
        rest = fn[len("package://"):]
        parts = rest.split("/", 1)
        sub = parts[1] if len(parts) > 1 else rest
        cur = src_dir
        for _ in range(7):
            for trial in (os.path.join(cur, sub), os.path.join(cur, rest)):
                cand = _prefer_mujoco_safe_stl(os.path.abspath(trial))
                if os.path.exists(cand):
                    return cand
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return fn
    if not os.path.isabs(fn):
        cand = _prefer_mujoco_safe_stl(os.path.abspath(os.path.normpath(os.path.join(src_dir, fn))))
        if os.path.exists(cand):
            return cand
    return _prefer_mujoco_safe_stl(fn)


def _sanitize_urdf_tree(urdf_path: str) -> tuple[str, str, dict[str, str] | None]:
    """解析 package:// 与相对网格路径，移除零尺寸占位几何体，并对关节做拓扑排序。"""
    src_dir = os.path.dirname(os.path.abspath(urdf_path))
    root = ET.parse(urdf_path).getroot()

    for mesh in root.findall(".//mesh"):
        fn = mesh.get("filename")
        if fn:
            mesh.set("filename", _resolve_urdf_mesh_path(fn, src_dir))

    # 移除零尺寸的占位碰撞/视觉几何体（例如半径为 0 的接触标记球）
    for link in root.findall("link"):
        for tag in ("collision", "visual"):
            for el in list(link.findall(tag)):
                geom = el.find("geometry")
                if geom is None:
                    continue
                bad = False
                for g in geom:
                    if g.tag == "sphere" and float(g.get("radius", "1")) <= 0.0:
                        bad = True
                    elif g.tag == "cylinder" and (
                        float(g.get("radius", "1")) <= 0.0 or float(g.get("length", "1")) <= 0.0
                    ):
                        bad = True
                    elif g.tag == "box" and any(float(x) <= 0.0 for x in g.get("size", "1 1 1").split()):
                        bad = True
                if bad:
                    link.remove(el)

    # 从根连杆出发对关节进行拓扑排序，避免 MuJoCo URDF 加载器因固定关节导致 root_body 分离
    links = [el.get("name", "") for el in root.findall("link") if el.get("name")]
    joints = list(root.findall("joint"))
    child_set = {j.find("child").get("link") for j in joints if j.find("child") is not None}
    roots = [ln for ln in links if ln not in child_set]
    by_parent: dict[str, list[ET.Element]] = {}
    for j in joints:
        pel = j.find("parent")
        if pel is not None:
            by_parent.setdefault(pel.get("link", ""), []).append(j)
    ordered: list[ET.Element] = []
    q = list(roots)
    seen: set[int] = set()
    while q:
        p = q.pop(0)
        for j in by_parent.get(p, []):
            if id(j) in seen:
                continue
            seen.add(id(j))
            ordered.append(j)
            cel = j.find("child")
            if cel is not None and cel.get("link"):
                q.append(cel.get("link", ""))
    for j in joints:
        if id(j) not in seen:
            ordered.append(j)
    for j in joints:
        root.remove(j)
    for j in ordered:
        root.append(j)

    mj = root.find("mujoco")
    if mj is None:
        mj = ET.SubElement(root, "mujoco")
    comp = mj.find("compiler")
    if comp is None:
        comp = ET.SubElement(mj, "compiler")
    comp.set("balanceinertia", "true")
    comp.set("discardvisual", "false")
    comp.set("strippath", "false")

    urdf_text = ET.tostring(root, encoding="unicode")
    root_link, root_inert = _urdf_root_meta(urdf_text)
    return urdf_text, root_link, root_inert


def _convert_urdf_to_mjcf_tree(urdf_path: str, cfg: RobotConfig | None = None) -> ET.Element:
    src_dir = os.path.dirname(os.path.abspath(urdf_path))
    urdf_text, root_link, root_inert = _sanitize_urdf_tree(urdf_path)

    with tempfile.TemporaryDirectory() as td:
        tmp_urdf = os.path.join(td, "in.urdf")
        tmp_xml = os.path.join(td, "out.xml")
        with open(tmp_urdf, "w", encoding="utf-8") as fh:
            fh.write(urdf_text)
        m = mujoco.MjModel.from_xml_path(tmp_urdf)
        mujoco.mj_saveLastXML(tmp_xml, m)
        tree = ET.parse(tmp_xml)
    root = tree.getroot()
    _rewrite_mesh_paths_to_abs(root, src_dir)
    _ensure_urdf_scene_essentials(root, cfg, default_root_name=root_link, root_inert=root_inert)
    return root


def _ensure_urdf_scene_essentials(
    root: ET.Element,
    cfg: RobotConfig | None,
    default_root_name: str = "base_link",
    root_inert: dict[str, str] | None = None,
) -> None:
    worldbody = root.find("worldbody")
    if worldbody is None:
        return
    # 确保场景中存在地面平面
    has_plane = any(g.get("type") == "plane" for g in worldbody.findall("geom"))
    if not has_plane:
        plane = ET.Element(
            "geom",
            {
                "name": "floor",
                "type": "plane",
                "size": "30 30 0.05",
                "contype": "1",
                "conaffinity": "3",
                "friction": "1.0 0.01 0.001",
                "rgba": "0.35 0.38 0.42 1",
            },
        )
        worldbody.insert(0, plane)

    root_name = (cfg.root_body if cfg is not None else default_root_name) or "base_link"
    z_init = cfg.reset.z_init if cfg is not None else 0.30
    top_bodies = worldbody.findall("body")
    exact_root = next((b for b in top_bodies if b.get("name") == root_name), None)
    if exact_root is not None:
        has_free = exact_root.find("freejoint") is not None or any(
            j.get("type") == "free" for j in exact_root.findall("joint")
        )
        if not has_free:
            exact_root.insert(0, ET.Element("freejoint", {"name": "root"}))
        return

    # MuJoCo 的 URDF 导入器会将根连杆展平到 worldbody；将非平面子节点（含 <frame>）重新封装回 root_body
    wrapper = ET.Element("body", {"name": root_name, "pos": f"0 0 {z_init:.4f}"})
    ET.SubElement(wrapper, "freejoint", {"name": "root"})
    movable = [ch for ch in list(worldbody) if ch.tag in ("body", "geom", "inertial", "site", "frame") and ch.get("type") != "plane"]
    for ch in movable:
        worldbody.remove(ch)
        wrapper.append(ch)
    if wrapper.find("inertial") is None:
        ET.SubElement(wrapper, "inertial", root_inert or {"pos": "0 0 0", "mass": "1.0", "diaginertia": "0.01 0.01 0.01"})
    worldbody.append(wrapper)


def _ensure_mjcf_scene_essentials(root: ET.Element, cfg: RobotConfig) -> None:
    """确保存在干净的地面平面，必要时封装被展平的 root_body，并清除多余的世界障碍物。"""
    wb = root.find("worldbody")
    if wb is None:
        return
    rb = next((b for b in wb.findall("body") if b.get("name") == cfg.root_body), None)
    if rb is None and wb.findall("body"):
        # 展平的 MJCF（例如不含根 <body> 的 URDF 导出结果）：将非平面子节点封装为 root_body 与 freejoint
        wrapper = ET.Element("body", {"name": cfg.root_body, "pos": f"0 0 {cfg.reset.z_init:.4f}"})
        ET.SubElement(wrapper, "freejoint", {"name": "root"})
        movable = [
            ch
            for ch in list(wb)
            if ch.tag in ("body", "geom", "inertial", "site", "frame") and ch.get("type") != "plane"
        ]
        for ch in movable:
            wb.remove(ch)
            wrapper.append(ch)
        if wrapper.find("inertial") is None:
            pos = cfg.root_com or (0.0, 0.0, 0.0)
            mass = cfg.root_mass if cfg.root_mass is not None else 5.0
            diag = cfg.root_diaginertia or (0.08, 0.08, 0.08)
            ET.SubElement(
                wrapper,
                "inertial",
                {
                    "pos": f"{pos[0]:g} {pos[1]:g} {pos[2]:g}",
                    "mass": f"{mass:g}",
                    "diaginertia": f"{diag[0]:g} {diag[1]:g} {diag[2]:g}",
                },
            )
        wb.append(wrapper)
        rb = wrapper
        # 添加 freejoint 会使 nq 增加 7，需移除 qpos 长度不再匹配的旧 keyframe
        for kf in list(root.findall("keyframe")):
            root.remove(kf)

    has_plane = False
    for g in list(wb.findall("geom")):
        if g.get("type") == "plane":
            has_plane = True
        else:
            wb.remove(g)
    if not has_plane:
        plane = ET.Element(
            "geom",
            {
                "name": "floor",
                "type": "plane",
                "size": "30 30 0.05",
                "contype": "1",
                "conaffinity": "3",
                "friction": "1.0 0.01 0.001",
                "rgba": "0.35 0.38 0.42 1",
            },
        )
        wb.insert(0, plane)
    # 若 root_body 原点显著偏离底盘质心 CoM（如 Ascento z=0.36），将其原点重新对齐至 CoM
    if rb is not None:
        iner = rb.find("inertial")
        if iner is not None and iner.get("pos"):
            ip = [float(x) for x in iner.get("pos", "0 0 0").split()]
            if len(ip) == 3 and abs(ip[2]) > 0.15:
                dz = ip[2]
                rp = [float(x) for x in rb.get("pos", "0 0 0").split()]
                rb.set("pos", f"{rp[0]:g} {rp[1]:g} {rp[2] + dz:g}")
                for ch in list(rb):
                    if ch.tag in ("body", "geom", "inertial", "site", "camera", "light", "frame"):
                        cp = [float(x) for x in ch.get("pos", "0 0 0").split()]
                        ch.set("pos", f"{cp[0]:g} {cp[1]:g} {cp[2] - dz:g}")


def _quat_mul(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    w1, x1, y1, z1 = q1
    w2, x2, y2, z2 = q2
    return np.array(
        [
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
        ],
        dtype=np.float64,
    )


def _apply_root_yaw(root: ET.Element, root_name: str, yaw_deg: float) -> None:
    """绕 Z 轴旋转 root_body 的直接子节点，使非标准朝向的 URDF 对齐到 +X 向前 / +Y 向左。"""
    if abs(yaw_deg) < 1e-6:
        return
    wb = root.find("worldbody")
    if wb is None:
        return
    rb = next((b for b in wb.findall("body") if b.get("name") == root_name), None)
    if rb is None:
        return
    rad = math.radians(yaw_deg)
    c, s = math.cos(rad), math.sin(rad)
    Rz = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    qz = np.array([math.cos(0.5 * rad), 0.0, 0.0, math.sin(0.5 * rad)], dtype=np.float64)
    for ch in list(rb):
        if ch.tag not in ("body", "geom", "inertial", "site", "camera", "light"):
            continue
        if ch.get("pos"):
            p = np.array([float(x) for x in ch.get("pos", "0 0 0").split()], dtype=np.float64)
            p_new = Rz @ p
            ch.set("pos", f"{p_new[0]:.6g} {p_new[1]:.6g} {p_new[2]:.6g}")
        if ch.get("quat"):
            q = np.array([float(x) for x in ch.get("quat", "1 0 0 0").split()], dtype=np.float64)
            q_new = _quat_mul(qz, q)
            ch.set("quat", f"{q_new[0]:.6g} {q_new[1]:.6g} {q_new[2]:.6g} {q_new[3]:.6g}")
        elif ch.get("euler") or ch.get("xyaxes") or ch.get("zaxis"):
            # 仅在必要时通过包装 body 转换；URDF 转 MJCF 始终输出四元数 quat
            pass
        elif ch.tag == "inertial" and ch.get("fullinertia"):
            I = [float(x) for x in ch.get("fullinertia", "").split()]
            if len(I) == 6:
                M = np.array([[I[0], I[3], I[4]], [I[3], I[1], I[5]], [I[4], I[5], I[2]]], dtype=np.float64)
                M2 = Rz @ M @ Rz.T
                ch.set("fullinertia", f"{M2[0,0]:.6g} {M2[1,1]:.6g} {M2[2,2]:.6g} {M2[0,1]:.6g} {M2[0,2]:.6g} {M2[1,2]:.6g}")
        elif ch.tag in ("body", "geom", "site"):
            ch.set("quat", f"{qz[0]:.6g} {qz[1]:.6g} {qz[2]:.6g} {qz[3]:.6g}")


def _apply_joint_locking(root: ET.Element, lock_patterns: tuple[str, ...]) -> set[str]:
    if not lock_patterns:
        return set()
    locked: set[str] = set()
    for body in root.findall(".//body"):
        for jnt in list(body.findall("joint")):
            jname = jnt.get("name", "")
            if jname and _matches_any(jname, lock_patterns):
                body.remove(jnt)
                locked.add(jname)
    act_elem = root.find("actuator")
    if act_elem is not None and locked:
        for act in list(act_elem):
            if act.get("joint") in locked:
                act_elem.remove(act)
    sens_elem = root.find("sensor")
    if sens_elem is not None and locked:
        for sens in list(sens_elem):
            if sens.get("joint") in locked:
                sens_elem.remove(sens)
    # 清理两端已被焊接到同一活动祖先 body 上的等式约束
    eq_elem = root.find("equality")
    if eq_elem is not None and locked:
        body_owner: dict[str, str] = {}
        site_owner: dict[str, str] = {}

        def _walk(elem: ET.Element, cur_owner: str) -> None:
            for b in elem.findall("body"):
                bname = b.get("name", "")
                has_jnt = bool(b.findall("joint") or b.findall("freejoint"))
                owner = bname if has_jnt else cur_owner
                if bname:
                    body_owner[bname] = owner
                for s in b.findall("site"):
                    if s.get("name"):
                        site_owner[s.get("name", "")] = owner
                _walk(b, owner)

        wb = root.find("worldbody")
        if wb is not None:
            _walk(wb, "world")
        for eq in list(eq_elem):
            if eq.tag not in ("connect", "weld"):
                continue
            o1 = site_owner.get(eq.get("site1", "")) if eq.get("site1") else body_owner.get(eq.get("body1", ""))
            o2 = site_owner.get(eq.get("site2", "")) if eq.get("site2") else body_owner.get(eq.get("body2", ""))
            if o1 and o2 and o1 == o2:
                eq_elem.remove(eq)
    return locked


def _apply_joint_physics_and_actuators(root: ET.Element, cfg: RobotConfig) -> None:
    all_joints: list[str] = []
    for jnt in root.findall(".//body/joint"):
        jname = jnt.get("name", "")
        if not jname or jnt.get("type") == "free":
            continue
        all_joints.append(jname)
        if _matches_any(jname, cfg.joints.wheel_act):
            jnt.set("limited", "false")
            jnt.attrib.pop("range", None)
        if cfg.joint_physics.clear_frictionloss:
            jnt.set("frictionloss", "0")
        if cfg.joint_physics.clear_ref:
            jnt.attrib.pop("ref", None)
        if jname in cfg.joint_physics.limit_overrides:
            lo, hi = cfg.joint_physics.limit_overrides[jname]
            jnt.set("limited", "true")
            jnt.set("range", f"{lo:g} {hi:g}")
        if cfg.joint_physics.default_armature is not None and not jnt.get("armature"):
            jnt.set("armature", f"{cfg.joint_physics.default_armature:g}")
        if cfg.joint_physics.default_damping is not None and not jnt.get("damping"):
            jnt.set("damping", f"{cfg.joint_physics.default_damping:g}")

    if cfg.sim.contact_solref is not None:
        csr = f"{cfg.sim.contact_solref[0]:g} {cfg.sim.contact_solref[1]:g}"
        for g in root.findall(".//worldbody//geom"):
            if g.get("contype") == "0" and g.get("conaffinity") == "0":
                continue
            g.set("solref", csr)

    act_elem = root.find("actuator")
    if act_elem is None:
        act_elem = ET.SubElement(root, "actuator")

    # 对同一受控关节上的重复执行器去重（例如 Open-Beni 中的位置/速度/力矩三联执行器）
    managed_jnts = {
        jn for jn in all_joints
        if _matches_any(jn, cfg.joints.leg_act)
        or _matches_any(jn, cfg.joints.wheel_act)
        or _matches_any(jn, cfg.joints.spring)
    }
    seen_jnts: set[str] = set()
    for act in list(act_elem):
        jn = act.get("joint", "")
        if jn in managed_jnts:
            if jn in seen_jnts:
                act_elem.remove(act)
            else:
                seen_jnts.add(jn)

    for jname in all_joints:
        if jname in seen_jnts:
            continue
        if _matches_any(jname, cfg.joints.leg_act):
            ET.SubElement(act_elem, "motor", {"name": f"{jname}_act", "joint": jname, "gear": "1"})
        elif _matches_any(jname, cfg.joints.wheel_act):
            ET.SubElement(act_elem, "motor", {"name": f"{jname}_act", "joint": jname, "gear": "1"})
        elif _matches_any(jname, cfg.joints.spring):
            ET.SubElement(act_elem, "motor", {"name": f"{jname}_act", "joint": jname, "gear": "1"})


def _quat_from_z_to_axis(axis: np.ndarray) -> np.ndarray:
    a = np.asarray(axis, dtype=np.float64)
    n = float(np.linalg.norm(a))
    if n < 1e-8:
        return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
    a = a / n
    z = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    dot = float(np.dot(z, a))
    if dot > 1.0 - 1e-7:
        return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
    if dot < -1.0 + 1e-7:
        return np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float64)
    c = np.cross(z, a)
    q = np.array([1.0 + dot, c[0], c[1], c[2]], dtype=np.float64)
    return q / np.linalg.norm(q)


def _synthesize_primitive_colliders(root: ET.Element, cfg: RobotConfig) -> None:
    """将网格碰撞体转为纯视觉显示，并生成紧凑的解析轮子圆柱体与底盘盒形碰撞体。"""
    # 通过临时编译的 MjModel 探测网格包围盒边界与轮关节轴向
    with tempfile.TemporaryDirectory() as td:
        tp = os.path.join(td, "probe_prim.xml")
        ET.ElementTree(root).write(tp, encoding="utf-8")
        m = mujoco.MjModel.from_xml_path(tp)

    wheel_set = set(cfg.wheel_bodies)
    body_mesh_bounds: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for g in range(m.ngeom):
        if int(m.geom_type[g]) != int(mujoco.mjtGeom.mjGEOM_MESH):
            continue
        bid = int(m.geom_bodyid[g])
        bname = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_BODY), bid) or ""
        mid = int(m.geom_dataid[g])
        if mid < 0:
            continue
        v0, vn = int(m.mesh_vertadr[mid]), int(m.mesh_vertnum[mid])
        verts = m.mesh_vert[v0 : v0 + vn]
        Rg = np.zeros(9, dtype=np.float64)
        mujoco.mju_quat2Mat(Rg, m.geom_quat[g])
        pts = m.geom_pos[g][None, :] + verts @ Rg.reshape(3, 3).T
        lo, hi = pts.min(axis=0), pts.max(axis=0)
        if bname in body_mesh_bounds:
            lo = np.minimum(body_mesh_bounds[bname][0], lo)
            hi = np.maximum(body_mesh_bounds[bname][1], hi)
        body_mesh_bounds[bname] = (lo, hi)

    # 1) 将所有网格几何体（含 <frame> 内部）设为纯视觉模式（contype=0, conaffinity=0）
    for geom in root.findall(".//worldbody//geom"):
        is_mesh = geom.get("type") == "mesh" or (geom.get("type") is None and geom.get("mesh") is not None)
        if is_mesh:
            geom.set("contype", "0")
            geom.set("conaffinity", "0")

    # 2) 确保每个轮子 body 均配备与轮关节轴对齐的解析圆柱碰撞体
    for body in root.findall(".//body"):
        bname = body.get("name", "")
        if bname in wheel_set:
            has_prim = any(
                g.get("type") in ("cylinder", "sphere")
                and not (g.get("contype") == "0" and g.get("conaffinity") == "0")
                for g in body.findall("geom")
            )
            if not has_prim:
                jnt = next((j for j in body.findall("joint") if j.get("type") != "free"), None)
                axis = np.array([float(x) for x in jnt.get("axis", "0 1 0").split()], dtype=np.float64) if jnt is not None else np.array([0.0, 1.0, 0.0])
                q = _quat_from_z_to_axis(axis)
                pos = np.zeros(3, dtype=np.float64)
                half_w = 0.02
                if bname in body_mesh_bounds:
                    lo, hi = body_mesh_bounds[bname]
                    pos = 0.5 * (lo + hi)
                    ext = hi - lo
                    a_unit = axis / max(float(np.linalg.norm(axis)), 1e-8)
                    half_w = float(np.clip(0.5 * float(np.dot(np.abs(a_unit), ext)), 0.008, 0.05))
                ET.SubElement(
                    body,
                    "geom",
                    {
                        "name": f"{bname}_wheel_cyl",
                        "type": "cylinder",
                        "pos": f"{pos[0]:.6g} {pos[1]:.6g} {pos[2]:.6g}",
                        "quat": f"{q[0]:.6g} {q[1]:.6g} {q[2]:.6g} {q[3]:.6g}",
                        "size": f"{cfg.wheel_radius:.6g} {half_w:.6g}",
                        "contype": "2",
                        "conaffinity": "1",
                        "friction": "1.0 0.01 0.001",
                        "rgba": "0.1 0.1 0.1 0.0",
                    },
                )
        elif bname == cfg.root_body:
            has_prim = any(
                g.get("type") in ("box", "capsule", "sphere", "cylinder")
                and not (g.get("contype") == "0" and g.get("conaffinity") == "0")
                for g in body.findall("geom")
            )
            if not has_prim:
                if bname in body_mesh_bounds:
                    lo, hi = body_mesh_bounds[bname]
                    pos = 0.5 * (lo + hi)
                    hs = np.maximum(0.5 * (hi - lo), 0.02)
                else:
                    pos = np.array([0.0, 0.0, 0.0])
                    hs = np.array([0.08, 0.08, 0.05])
                ET.SubElement(
                    body,
                    "geom",
                    {
                        "name": f"{bname}_chassis_box",
                        "type": "box",
                        "pos": f"{pos[0]:.6g} {pos[1]:.6g} {pos[2]:.6g}",
                        "size": f"{hs[0]:.6g} {hs[1]:.6g} {hs[2]:.6g}",
                        "contype": "2",
                        "conaffinity": "1",
                        "rgba": "0.2 0.5 0.9 0.0",
                    },
                )


def _apply_equalities(root: ET.Element, cfg: RobotConfig) -> None:
    eq_elem = root.find("equality")
    if cfg.sim.equality_solref is not None and eq_elem is not None:
        sr_str = f"{cfg.sim.equality_solref[0]:g} {cfg.sim.equality_solref[1]:g}"
        for child in eq_elem:
            child.set("solref", sr_str)
    if not cfg.equalities:
        return
    if eq_elem is None:
        eq_elem = ET.SubElement(root, "equality")
    for idx, spec in enumerate(cfg.equalities):
        _append_equality_elem(eq_elem, spec, idx)


def _append_equality_elem(eq_elem: ET.Element, spec: EqualitySpec, idx: int) -> None:
    sr = f"{spec.solref[0]:g} {spec.solref[1]:g}"
    if spec.kind == "connect":
        anc = f"{spec.anchor[0]:g} {spec.anchor[1]:g} {spec.anchor[2]:g}"
        ET.SubElement(
            eq_elem,
            "connect",
            {"name": f"toml_eq_{idx}", "body1": spec.body1, "body2": spec.body2, "anchor": anc, "solref": sr},
        )
    elif spec.kind == "weld":
        ET.SubElement(
            eq_elem,
            "weld",
            {"name": f"toml_eq_{idx}", "body1": spec.body1, "body2": spec.body2, "solref": sr},
        )
    elif spec.kind == "joint":
        poly = " ".join(f"{x:g}" for x in (spec.polycoef or (0.0, 1.0)))
        ET.SubElement(
            eq_elem,
            "joint",
            {"name": f"toml_eq_{idx}", "joint1": spec.joint1, "joint2": spec.joint2, "polycoef": poly, "solref": sr},
        )


def _split_large_box_geoms(root: ET.Element, max_half_xy: float = 0.09, sub_half_xy: float = 0.08) -> None:
    """将大尺寸机器人盒形碰撞体拆分为紧凑子盒，使 GPU 高度场棱柱数量严格低于 50。"""
    for body in root.findall(".//body"):
        for geom in list(body.findall("geom")):
            if geom.get("type") != "box":
                continue
            if geom.get("class") == "visual" or (geom.get("contype") == "0" and geom.get("conaffinity") == "0"):
                continue
            size_vals = [float(x) for x in geom.get("size", "").split()]
            if len(size_vals) != 3:
                continue
            hx, hy, hz = size_vals
            if max(hx, hy) <= max_half_xy:
                continue
            nx = max(1, int(math.ceil(hx / sub_half_xy)))
            ny = max(1, int(math.ceil(hy / sub_half_xy)))
            pos = np.array([float(x) for x in geom.get("pos", "0 0 0").split()], dtype=np.float64)
            quat = np.array([float(x) for x in geom.get("quat", "1 0 0 0").split()], dtype=np.float64)
            R = np.zeros(9, dtype=np.float64)
            mujoco.mju_quat2Mat(R, quat)
            R = R.reshape(3, 3)
            sx, sy = hx / nx, hy / ny
            base_name = geom.get("name", "box")
            base_attrib = dict(geom.attrib)
            idx = list(body).index(geom)
            body.remove(geom)
            k_ins = idx
            for ix in range(nx):
                dx = -hx + (2 * ix + 1) * sx
                for iy in range(ny):
                    dy = -hy + (2 * iy + 1) * sy
                    p_sub = pos + R @ np.array([dx, dy, 0.0], dtype=np.float64)
                    sub_attr = dict(base_attrib)
                    sub_attr["name"] = f"{base_name}_s{ix}{iy}"
                    sub_attr["size"] = f"{sx:.6g} {sy:.6g} {hz:.6g}"
                    sub_attr["pos"] = f"{p_sub[0]:.6g} {p_sub[1]:.6g} {p_sub[2]:.6g}"
                    body.insert(k_ins, ET.Element("geom", sub_attr))
                    k_ins += 1


def _cache_key(
    asset_path: str,
    cfg: RobotConfig,
    extra_tag: str = "",
    split_chassis_boxes: bool = False,
    extra_worldbody_xml: str = "",
    extra_asset_xml: str = "",
    hide_floor_visual: bool = False,
) -> str:
    h = hashlib.sha256()
    with open(asset_path, "rb") as fh:
        h.update(fh.read())
    payload = {
        "id": cfg.id,
        "asset_path": os.path.abspath(asset_path),
        "lock_joints": cfg.sim.lock_joints,
        "equality_solref": cfg.sim.equality_solref,
        "contact_solref": cfg.sim.contact_solref,
        "primitive_colliders": cfg.sim.primitive_colliders,
        "root_yaw_deg": cfg.root_yaw_deg,
        "root_mass": cfg.root_mass,
        "root_com": cfg.root_com,
        "root_diaginertia": cfg.root_diaginertia,
        "wheel_bodies": cfg.wheel_bodies,
        "wheel_radius": cfg.wheel_radius,
        "leg_act": cfg.joints.leg_act,
        "wheel_act": cfg.joints.wheel_act,
        "spring": cfg.joints.spring,
        "equalities": [vars(e) for e in cfg.equalities],
        "joint_physics": vars(cfg.joint_physics),
        "extra_tag": extra_tag,
        "split_chassis_boxes": bool(split_chassis_boxes),
        "hide_floor_visual": bool(hide_floor_visual),
        "col_bitmask_v": 2,
    }
    h.update(json.dumps(payload, sort_keys=True).encode("utf-8"))
    if extra_worldbody_xml:
        h.update(extra_worldbody_xml.encode("utf-8"))
    if extra_asset_xml:
        h.update(extra_asset_xml.encode("utf-8"))
    return h.hexdigest()[:12]


def compile_robot_xml(
    cfg: RobotConfig,
    cache_dir: str = DEFAULT_CACHE_DIR,
    extra_worldbody_xml: str = "",
    extra_tag: str = "",
    extra_asset_xml: str = "",
    hide_floor_visual: bool = False,
    split_chassis_boxes: bool = False,
) -> str:
    """将 URDF 或 MJCF 结合 TOML 覆写配置编译为自包含的缓存 MJCF 文件并返回路径。"""
    asset_path = cfg.resolved_asset_path
    if not os.path.exists(asset_path):
        raise FileNotFoundError(f"Robot asset not found: {asset_path}")

    os.makedirs(cache_dir, exist_ok=True)
    key = _cache_key(
        asset_path,
        cfg,
        extra_tag=extra_tag,
        split_chassis_boxes=split_chassis_boxes,
        extra_worldbody_xml=extra_worldbody_xml,
        extra_asset_xml=extra_asset_xml,
        hide_floor_visual=hide_floor_visual,
    )
    out_path = os.path.join(cache_dir, f"{cfg.id}_{key}.xml")
    if os.path.exists(out_path):
        return out_path

    if asset_path.lower().endswith(".urdf"):
        root = _convert_urdf_to_mjcf_tree(asset_path, cfg)
    else:
        root = ET.parse(asset_path).getroot()
        _rewrite_mesh_paths_to_abs(root, os.path.dirname(os.path.abspath(asset_path)))
        _ensure_mjcf_scene_essentials(root, cfg)

    _apply_root_yaw(root, cfg.root_body, cfg.root_yaw_deg)
    _apply_joint_locking(root, cfg.sim.lock_joints)
    _apply_joint_physics_and_actuators(root, cfg)
    _apply_equalities(root, cfg)
    if cfg.sim.primitive_colliders:
        _synthesize_primitive_colliders(root, cfg)
    if split_chassis_boxes:
        _split_large_box_geoms(root)

    if extra_asset_xml:
        asset_el = root.find("asset")
        if asset_el is None:
            asset_el = ET.SubElement(root, "asset")
        for elem in list(ET.fromstring(f"<frag>{extra_asset_xml}</frag>")):
            asset_el.append(elem)

    if hide_floor_visual:
        wb = root.find("worldbody")
        if wb is not None:
            for g in wb.findall("geom"):
                if g.get("type") == "plane":
                    g.set("rgba", "0 0 0 0")
                    g.attrib.pop("material", None)

    if extra_worldbody_xml:
        wb = root.find("worldbody")
        if wb is not None:
            for g in wb.findall("geom"):
                if g.get("type") == "plane":
                    g.set("size", "60 60 0.05")
            frag = ET.fromstring(f"<frag>{extra_worldbody_xml}</frag>")
            for elem in list(frag):
                wb.append(elem)

    tmp_path = out_path + f".{os.getpid()}.tmp"
    ET.ElementTree(root).write(tmp_path, encoding="utf-8", xml_declaration=False)
    os.replace(tmp_path, out_path)
    return out_path


def scaffold_toml_from_model(model_path: str, robot_id: str | None = None) -> str:
    """解析原始 URDF 或 MJCF 模型并生成初始 TOML 配置文件模板。"""
    abs_path = os.path.abspath(model_path)
    rid = robot_id or os.path.splitext(os.path.basename(abs_path))[0]
    if abs_path.lower().endswith(".urdf"):
        root = _convert_urdf_to_mjcf_tree(abs_path, cfg=None)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "probe.xml")
            ET.ElementTree(root).write(p, encoding="utf-8")
            m = mujoco.MjModel.from_xml_path(p)
    else:
        m = mujoco.MjModel.from_xml_path(abs_path)

    root_body = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_BODY), 1) or "base_link"
    wheel_joints, leg_joints, wheel_bodies = [], [], []
    for j in range(m.njnt):
        if m.jnt_type[j] == int(mujoco.mjtJoint.mjJNT_FREE):
            continue
        jname = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_JOINT), j) or f"j{j}"
        bname = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_BODY), int(m.jnt_bodyid[j])) or ""
        if "wheel" in jname.lower() or "qw" in jname.lower():
            wheel_joints.append(jname)
            if bname and bname not in wheel_bodies:
                wheel_bodies.append(bname)
        else:
            leg_joints.append(jname)

    return "\n".join([
        f"# Auto-scaffolded profile for {rid} — review gains, ranges, and passive joints before training",
        "[robot]",
        f'id = "{rid}"',
        f'asset = "{abs_path}"',
        f'root_body = "{root_body}"',
        f"wheel_bodies = {json.dumps(wheel_bodies)}",
        "wheel_radius = 0.050",
        "",
        "[sim]",
        "control_dt = 0.02",
        "physics_dt = 0.002",
        "cone = \"pyramidal\"",
        "lock_joints = []",
        "",
        "[joints]",
        f"leg_act = {json.dumps(leg_joints)}",
        f"wheel_act = {json.dumps(wheel_joints)}",
        "spring = []",
        "",
        "[actuators.leg]",
        "kp = 20.0",
        "kd = 0.8",
        "tau_max = 10.0",
        "vel_max = 25.0",
        "action_scale = 0.50",
        "",
        "[actuators.wheel]",
        "kv = 0.35",
        "tau_max = 7.0",
        "vel_max = 25.0",
        "action_scale = 20.0",
        "",
        "[commands]",
        "vx_range = [-1.0, 1.0]",
        "wz_range = [-4.0, 4.0]",
        "height_range = [0.15, 0.25]",
        "action_clip = 1.5",
        "",
    ])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="rapidwm_wheelleg asset tools (urdf-init / compile)")
    sub = p.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="Generate starter TOML profile from a URDF or MJCF")
    p_init.add_argument("--model", required=True, help="Path to .urdf or .xml")
    p_init.add_argument("--id", default=None, help="Robot ID")
    p_init.add_argument("--out", default=None, help="Output TOML path (prints to stdout if omitted)")
    args = p.parse_args(argv)

    if args.cmd == "init":
        content = scaffold_toml_from_model(args.model, robot_id=args.id)
        if args.out:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(content)
            print(f"[assets] Wrote starter TOML: {args.out}")
        else:
            print(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
