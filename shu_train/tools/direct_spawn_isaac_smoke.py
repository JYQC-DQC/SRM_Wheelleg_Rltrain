"""Two-environment J001 reset and plane clearance smoke. Run with Isaac Sim python.sh -m."""

import argparse
import hashlib
import itertools
import json
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

CONFIG = Path(__file__).resolve().parents[1] / "config"
USD_SHA = "ecda04451a0dd6a8024a49f600c668db2e4e6744aaeac90fb51eba4d08565137"
URDF_SHA = "f2e7e67f56029586306bf6da9acacea81da3ed86c30728292352f8b8c6078e9b"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collider_supports(stage, body_names):
    """Read J001 USD collider geometry directly. Row-vector maps include local scales."""
    from pxr import Usd, UsdGeom, UsdPhysics

    cache = UsdGeom.XformCache()
    supports = []
    for prim in Usd.PrimRange.Stage(stage, Usd.TraverseInstanceProxies()):
        if not prim.HasAPI(UsdPhysics.CollisionAPI):
            continue
        body = prim
        while not body.HasAPI(UsdPhysics.RigidBodyAPI):
            body = body.GetParent()
        # The URDF importer applies CollisionAPI to an Xform above its one mesh.
        if prim.IsA(UsdGeom.Xform):
            meshes = [node for node in Usd.PrimRange(prim, Usd.TraverseInstanceProxies()) if node.IsA(UsdGeom.Mesh)]
            if len(meshes) != 1:
                raise ValueError(f"expected one mesh under collider {prim.GetPath()}")
            prim = meshes[0]
        transform = np.asarray(cache.GetLocalToWorldTransform(prim) * cache.GetLocalToWorldTransform(body).GetInverse())
        linear, origin = transform[:3, :3], transform[3, :3]
        cylinder = None
        if prim.IsA(UsdGeom.Mesh):
            points = np.asarray(UsdGeom.Mesh(prim).GetPointsAttr().Get())
        elif prim.IsA(UsdGeom.Cube):
            size = UsdGeom.Cube(prim).GetSizeAttr().Get()
            points = np.array(list(itertools.product((-size / 2, size / 2), repeat=3)))
        elif prim.IsA(UsdGeom.Cylinder):
            shape = UsdGeom.Cylinder(prim)
            axis = "XYZ".index(shape.GetAxisAttr().Get())
            cylinder = (linear, axis, shape.GetRadiusAttr().Get(), shape.GetHeightAttr().Get() / 2)
            points = np.zeros((1, 3))
        else:
            raise ValueError(f"unsupported collision geometry: {prim.GetPath()} {prim.GetTypeName()}")
        supports.append((str(prim.GetPath()), body_names.index(body.GetName()), points @ linear + origin, cylinder))
    if len(supports) != 50 or len({s[1] for s in supports}) != 35:
        raise ValueError(
            f"expected 50 J001 colliders on 35 bodies, found {len(supports)} on {len({s[1] for s in supports})}"
        )
    return supports


def geometry(poses, supports):
    from scipy.spatial.transform import Rotation

    matrices = Rotation.from_quat(poses[..., 3:].reshape(-1, 4)).as_matrix().reshape(*poses.shape[:2], 3, 3)
    heights = []
    for _, body, points, cylinder in supports:
        up = matrices[:, body, 2]
        # Minimum in world Z for this collider's actual link transform.
        z = poses[:, body, 2] + (up @ points.T).min(axis=1)
        if cylinder:
            linear, axis, radius, half_height = cylinder
            axis_up = up @ linear.T
            radial = np.delete(axis_up, axis, axis=1)
            z -= radius * np.linalg.norm(radial, axis=1) + half_height * abs(axis_up[:, axis])
        heights.append(z)
    z = np.array(heights)
    return z.min(axis=0), [supports[i][0] for i in z.argmin(axis=0)], matrices


def run(args):
    import omni.usd
    import torch
    from isaacsim.core.api import World
    from isaacsim.core.prims import Articulation
    from pxr import Gf, Usd, UsdGeom, UsdPhysics

    from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES
    from shu_train.wheelleg.shu_air_clearance import AirBirthClearance
    from shu_train.wheelleg.shu_spawn import AIR, ORDINARY, RECOVERY, DirectSpawnConfig, sample_direct_spawn

    if digest(args.usd) != USD_SHA or digest(args.urdf) != URDF_SHA:
        raise ValueError("J001 USD/URDF hash mismatch")
    dt, steps = 0.002, 64
    world = World(stage_units_in_meters=1, physics_dt=dt, rendering_dt=dt, backend="torch", device="cuda:0")
    src = Usd.Stage.Open(str(args.usd))
    root = next(p for p in src.Traverse() if p.HasAPI(UsdPhysics.ArticulationRootAPI))
    suffix = str(root.GetPath())[len(str(src.GetDefaultPrim().GetPath())) :]
    stage = omni.usd.get_context().get_stage()
    for i in range(2):
        prim = stage.DefinePrim(f"/World/env_{i}/Robot", "Xform")
        prim.GetReferences().AddReference(str(args.usd))
        UsdGeom.Xformable(prim).AddTranslateOp(opSuffix="spawn").Set(Gf.Vec3d(0, 2 * i, 0.6))
    plane = UsdGeom.Plane.Define(stage, "/World/Flat")
    plane.CreateAxisAttr("Z")
    UsdPhysics.CollisionAPI.Apply(plane.GetPrim())
    robots = world.scene.add(Articulation("/World/env_.*/Robot" + suffix, name="robots"))
    physics = world.get_physics_context()
    physics.set_gravity(-9.81)
    world.reset()
    names, bodies = list(robots.dof_names), list(robots.body_names)
    assert robots.count == 2 and len(bodies) == 39 and set(names) == set(DIRECT_JOINT_NAMES)
    limits = robots.get_dof_limits().to(world.device)
    device = limits.device
    assert device.type == "cuda" and physics.is_gpu_dynamics_enabled(), (device, physics.is_gpu_dynamics_enabled())
    columns = [DIRECT_JOINT_NAMES.index(name) for name in names]
    supports = collider_supports(src, bodies)
    links = json.loads((CONFIG / "direct_collision_1127.json").read_text())
    checker = AirBirthClearance(
        links,
        base="base_link",
        colliders=[b for b, v in links.items() if v["vertices_m"]],
        body_names=bodies,
        joint_names=names,
        like=limits,
    )
    loops = ET.parse(args.urdf).findall("loop_joint")
    assert len(loops) == 6
    ends = np.array([[bodies.index(e.attrib["link"]) for e in joint] for joint in loops])
    anchor = np.array([[np.fromstring(e.attrib["xyz"], sep=" ") for e in joint] for joint in loops])
    cfg = DirectSpawnConfig(
        hip_pivot_positions_b_m=((0, 0.1780000023, 0.1), (0, -0.1780000023, 0.1)),
        wheel_center_y_b_m=(0.226000000096, -0.226000000096),
        wheel_radius_m=0.06,
        spawn_clearance_m=0.01,
        ordinary_length_m=(0.1702, 0.3548),
        ordinary_angle_rad=(-0.70, 0.70),
        ordinary_tilt_rad=0.16,
        wheel_angle_rad=(-2, 2),
        wheel_speed_rad_s=(-5, 5),
        leg_speed_rad_s=(-1.8, 1.8),
        air_length_m=(0.1702, 0.3548),
    )
    stats = dict(
        usd_sha256=USD_SHA,
        urdf_sha256=URDF_SHA,
        dt_s=dt,
        steps_per_reset=steps,
        seed=1127,
        backend="GPU PhysX / torch",
        gpu=torch.cuda.get_device_name(device),
        isaac_sim_version=args.version,
        envs=2,
        dofs=38,
        bodies=39,
        colliders=50,
        pin_loops=6,
        diagnostic_sampling=asdict(cfg),
        physics="gravity and intrinsic USD dynamics, zero applied efforts",
        clearance_definition="minimum signed world Z of all authored USD colliders above z=0; excludes contact offsets",
        source_sha256={
            p.name: digest(p)
            for p in (
                Path(__file__),
                CONFIG / "direct_spawn_1127.yaml",
                CONFIG / "direct_collision_1127.json",
                *(CONFIG.parent / "wheelleg" / n for n in ("direct_spawn.py", "shu_spawn.py", "shu_air_clearance.py")),
            )
        },
        rounds=[],
    )
    torch.manual_seed(1127)
    root_id = bodies.index("base_link")
    rows = torch.arange(2, device=device)
    for kinds_tuple, test_body_floor in (
        ((ORDINARY, AIR), False),
        ((AIR, ORDINARY), False),
        ((ORDINARY, AIR), True),
        ((RECOVERY, RECOVERY), False),
    ):
        sampling = replace(cfg, ordinary_angle_rad=(2.05, 2.30)) if test_body_floor else cfg
        kinds = torch.tensor(kinds_tuple, device=device)
        ground, air = kinds != AIR, kinds == AIR
        split = kinds_tuple[0] == RECOVERY
        if split:
            sampling = replace(
                cfg,
                recovery_length_m=(0.26, 0.26),
                recovery_forward_leg_height_m=(-0.040, -0.015),
                recovery_rear_leg_height_m=(0.025, 0.070),
            )
        candidate = sample_direct_spawn(kinds, air.float() * 0.18, sampling, columns, limits)
        if split:
            # Select opposite split directions using the same runtime preset sampler.
            forward = torch.tensor([[True, False], [False, True]], device=device)
            for _ in range(256):
                if torch.equal(candidate.angle_rad < 0, forward):
                    break
                candidate = sample_direct_spawn(
                    kinds, torch.zeros_like(kinds, dtype=limits.dtype), sampling, columns, limits
                )
            else:
                raise RuntimeError("diagnostic seed did not produce the requested two split stances")
        checker.place_ground(candidate, rows[ground], cfg.spawn_clearance_m)
        state = candidate.root_state
        state[:, 1] += 2 * rows
        q, qd = candidate.q.contiguous(), candidate.qd.contiguous()
        predicted = checker.minimum_z(state, q).cpu().numpy()
        robots.set_world_poses(state[:, :3].contiguous(), state[:, 3:7].contiguous())
        robots.set_velocities(state[:, 7:].contiguous())
        robots.set_joint_positions(q)
        robots.set_joint_velocities(qd)
        robots.set_joint_efforts(torch.zeros_like(q))
        world.physics_sim_view.update_articulations_kinematic()
        measured_q, measured_v = robots.get_joint_positions(), robots.get_joint_velocities()
        dq, dv = (measured_q - q).abs().amax(dim=1), (measured_v - qd).abs().amax(dim=1)
        np.testing.assert_allclose(dq.cpu(), 0, atol=2e-6)
        np.testing.assert_allclose(dv.cpu(), 0, atol=2e-6)
        root_xyz, root_quat = robots.get_world_poses()
        torch.testing.assert_close(root_xyz, state[:, :3], rtol=0, atol=2e-6)
        assert ((root_quat * state[:, 3:7]).sum(1).abs() > 1 - 2e-6).all()
        torch.testing.assert_close(robots.get_velocities(), state[:, 7:], rtol=0, atol=2e-5)
        item = dict(
            kinds=[{ORDINARY: "ordinary", AIR: "air", RECOVERY: "recovery"}[k] for k in kinds_tuple],
            diagnostic_ordinary_angle_rad=sampling.ordinary_angle_rad,
            root_state=state.cpu().tolist(),
            joint_q=q.cpu().tolist(),
            joint_qd=qd.cpu().tolist(),
            realized_joint_order=names,
            angle_rad=candidate.angle_rad.cpu().tolist(),
            max_reset_q_error=dq.tolist(),
            max_reset_qd_error=dv.tolist(),
            predicted_clearance_m=predicted.tolist(),
            snapshots=[],
        )
        if split:
            item["diagnostic_preset"] = dict(
                length_m=0.26,
                forward_hip_minus_wheel_z_m=sampling.recovery_forward_leg_height_m,
                rear_hip_minus_wheel_z_m=sampling.recovery_rear_leg_height_m,
                target_hip_minus_wheel_z_m=(0.26 * candidate.angle_rad.cos()).tolist(),
                measured_hip_minus_wheel_z_m={},
            )
        stats["rounds"].append(item)
        gaps, zs = [], []
        for step in range(steps + 1):
            if step:
                world.step(render=False)
            poses = robots._physics_view.get_link_transforms().cpu().numpy()
            z, lowest, rotations = geometry(poses, supports)
            pins = poses[:, ends, :3] + np.einsum("nekij,ekj->neki", rotations[:, ends], anchor)
            gap = np.linalg.norm(pins[:, :, 0] - pins[:, :, 1], axis=-1).max(axis=1)
            positions, velocities = robots.get_joint_positions(), robots.get_joint_velocities()
            assert torch.isfinite(positions).all() and torch.isfinite(velocities).all()
            gaps.append(gap)
            zs.append(z)
            if step in (0, 1, steps):
                item["snapshots"].append(
                    dict(
                        step=step,
                        geometry_clearance_m=z.tolist(),
                        lowest_usd_colliders=lowest,
                        max_pin_gap_m=gap.tolist(),
                        root_xyz_m=poses[:, root_id, :3].tolist(),
                        max_abs_q_change=(positions - q).abs().amax(dim=1).tolist(),
                    )
                )
            if step == 0:
                if test_body_floor:
                    assert "drive_wheel" not in lowest[0], lowest[0]
                assert np.all(z > 0)
                np.testing.assert_allclose(z, predicted, atol=4e-4, rtol=0)
                assert np.max(gap) < 3e-6
                # Off-axis wheel direction reconstructed independently from PhysX body transforms.
                for col, side in enumerate(("left", "right")):
                    delta = (
                        poses[:, bodies.index(f"{side}_drive_wheel"), :3] - poses[:, bodies.index(f"{side}_hip"), :3]
                    )
                    local = np.einsum("nji,nj->ni", rotations[:, root_id], delta)
                    if split:
                        drop = -local[:, 2]
                        expected = np.array(item["diagnostic_preset"]["target_hip_minus_wheel_z_m"])[:, col]
                        np.testing.assert_allclose(drop, expected, rtol=0, atol=3e-6)
                        item["diagnostic_preset"]["measured_hip_minus_wheel_z_m"][side] = drop.tolist()
                    a = np.arctan2(-local[:, 0], -local[:, 2])
                    np.testing.assert_allclose(a, candidate.angle_rad[:, col].cpu(), rtol=0, atol=3e-6)
        item["minimum_clearance_over_steps_m"] = np.min(zs, axis=0).tolist()
        item["peak_pin_gap_over_steps_m"] = np.max(gaps, axis=0).tolist()
        assert np.max(gaps) < 1e-3 and np.min(zs) > -0.003
        assert np.all(np.array(zs)[:, air.cpu().numpy()] > 0)
        assert np.all((positions - q).abs().amax(dim=1).cpu().numpy() > 1e-4)
    args.output.write_text(json.dumps(stats, indent=2, allow_nan=False) + "\n")
    print("DIRECT_SMOKE_PASS", flush=True)


def main():
    from isaacsim import SimulationApp

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usd", required=True, type=Path)
    parser.add_argument("--urdf", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    app = SimulationApp({"headless": True})
    run(args)
    app.close()


if __name__ == "__main__":
    main()
