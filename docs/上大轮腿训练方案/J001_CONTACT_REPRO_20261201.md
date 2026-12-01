# J001 主轮力与被动释放：复跑底稿

工作目录为 SHU-Train 根目录。用已安装 MuJoCo、NumPy、PyYAML 和 Torch 的 Python（本机跑数：`D:/Anaconda3/envs/mjlab/python.exe`，MuJoCo 3.11.0）。需要相邻本机 CAD 资产 `../experiments/shu_1127_simplified/model/simple.xml` 与同目录 `meshes/`。SHA-256 见 [工况 JSON](J001_CONTACT_CASES_20261201.json)。全部输出在忽略的 `runs/shu_contact_j001/`，不改训练源码、外部资产或参考工程。

将下方第一个 Python 代码块保存为 `runs/shu_contact_j001/probe.py`、第二个保存为同目录的 `decision.py`，运行：

```powershell
$env:PYTHONPATH = (Get-Location).Path
$p = 'runs/shu_contact_j001'
& D:/Anaconda3/envs/mjlab/python.exe -B "$p/probe.py"
& D:/Anaconda3/envs/mjlab/python.exe -B "$p/decision.py" $p
```

复跑的 `robot.yaml` 全文件哈希可能与初次跑数不同，因为后续回填了本项及并行参数；脚本不读取三项待标定值。数据包保存统计用列，复跑另输出完整列（包括接触点数、根高和速度）。CSV 的 `t_s` 是 2 ms 求解区间的**起始**时间，正文首触/接管按区间结束计时。CSV 的倾角、线速度和滑杆为区间起始状态。

## 物理探针

```python
"""J001 full-vehicle gravity + plane force probe. Run from SHU-Train."""
import csv
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import mujoco as mj
import numpy as np
import torch
import yaml

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, LOOKUP_PATH, direct_coordinates
from shu_train.wheelleg.dynamics import IdentifiedDynamics

ROOT = Path.cwd()
OUT = ROOT / "runs/shu_contact_j001"
XML = ROOT.parent / "experiments/shu_1127_simplified/model/simple.xml"
CONFIG = ROOT / "shu_train/config/robot.yaml"
POLICY = ROOT / "shu_train/config/policies/p1/policy_meta.yaml"
robot, p1 = (yaml.safe_load(p.read_text(encoding="utf-8")) for p in (CONFIG, POLICY))
cfg = robot["training"]
ident = cfg["identified_1127"]
DT = 1 / robot["control_hz"]
W, H = robot["wheel_indices"], robot["leg_indices"]
KP, KD, LIMIT = (np.asarray(p1[k]) for k in ("kp", "kd", "torque_limit_nm"))
NM = SimpleNamespace(**{k: robot[k] for k in ("leg_indices", "wheel_indices", "control_hz")})
dtype = torch.float64


def coords(length, angle, side_rates=(0, 0), wheel_rates=(0, 0)):
    t = lambda x: torch.tensor(x, dtype=dtype)
    return tuple(a.numpy() for a in direct_coordinates(
        t(length), t(angle), angle_rate=t(side_rates), wheel_qd=t(wheel_rates)
    ))


def quat(roll, pitch):
    cr, cp, sr, sp = np.cos(roll / 2), np.cos(pitch / 2), np.sin(roll / 2), np.sin(pitch / 2)
    return [cr * cp, sr * cp, cr * sp, -sr * sp]


m = mj.MjModel.from_xml_path(str(XML))
d = mj.MjData(m)
m.opt.timestep = DT
m.opt.gravity[:] = [0, 0, -cfg["gravity_m_s2"]]
m.opt.jacobian = mj.mjtJacobian.mjJAC_DENSE
m.eq_solimp[:, :2] = .9999  # J001 bench replay's closure impedance.
ground = m.geom("ground").id
colliders = np.flatnonzero((m.geom_contype != 0) & (np.arange(m.ngeom) != ground))
default_solref = m.geom_solref.copy()
m.geom_friction[np.r_[ground, colliders], 0] = cfg["ground_material"]["dynamic_friction"]
qa = np.array([m.joint(n).qposadr[0] for n in DIRECT_JOINT_NAMES])
va = np.array([m.joint(n).dofadr[0] for n in DIRECT_JOINT_NAMES])
q6 = np.array([m.joint(n).qposadr[0] for n in robot["asset"]["active_joint_names"]])
v6 = np.array([m.joint(n).dofadr[0] for n in robot["asset"]["active_joint_names"]])
qs = np.array([m.joint(n).qposadr[0] for n in robot["asset"]["spring_joint_names"]])
vs = np.array([m.joint(n).dofadr[0] for n in robot["asset"]["spring_joint_names"]])
wheels = [m.body(f"{s}_drive_wheel").id for s in ("left", "right")]
nonwheel = sorted(set(map(int, m.geom_bodyid[colliders])) - set(wheels))
base = m.body("base_link").id
limited = np.flatnonzero(m.jnt_limited)
mass = mj.mj_getTotalmass(m)
assert (m.nq, m.nv, m.nu, m.neq) == (45, 44, 6, 6)
assert abs(mass - robot["pending_measurements"]["chassis_mass_com_inertia"]["j001_sim_articulation_mass_kg"]) < 1e-6
m.dof_damping[va] = cfg["passive_damping"]
m.dof_armature[v6[H]] = ident["hip_solver_armature_kg_m2"]
m.dof_armature[v6[W]] = np.subtract(ident["wheel_total_inertia_kg_m2"], ident["wheel_body_axial_inertia_kg_m2"])
dyn = IdentifiedDynamics(cfg, NM, 1, "cpu")
static, moving, viscous = (t[0].numpy() for t in dyn.configure_chassis(randomize=False))
m.dof_damping[v6] = viscous
force6 = np.zeros(6)
forces = np.zeros((m.nbody, 3))
patch = np.zeros(m.nbody, dtype=int)


def bottom(i):
    z = d.geom_xmat[i].reshape(3, 3)[2]
    sz = m.geom_size[i]
    typ = m.geom_type[i]
    if typ == mj.mjtGeom.mjGEOM_BOX:
        support = np.abs(z) @ sz
    elif typ == mj.mjtGeom.mjGEOM_CYLINDER:
        support = np.linalg.norm(z[:2]) * sz[0] + abs(z[2]) * sz[1]
    else:
        assert typ == mj.mjtGeom.mjGEOM_MESH
        j = m.geom_dataid[i]
        a, n = m.mesh_vertadr[j], m.mesh_vertnum[j]
        support = -(m.mesh_vert[a:a+n] @ z).min()
    return float(d.geom_xpos[i, 2] - support)


def contact():
    forces.fill(0)
    patch.fill(0)
    for k, c in enumerate(d.contact):
        g0, g1 = c.geom
        assert ground in (g0, g1)
        if c.efc_address < 0:
            continue
        g, sign = (g1, 1) if g0 == ground else (g0, -1)
        b = m.geom_bodyid[g]
        mj.mj_contactForce(m, d, k, force6)
        forces[b] += sign * (c.frame.reshape(3, 3).T @ force6[:3])
        patch[b] += 1
    return (forces[wheels, 2].clip(0), patch[wheels],
            np.linalg.norm(forces[nonwheel], axis=1).max(),
            np.linalg.norm(forces[nonwheel].sum(axis=0)), float(forces[:, 2].sum()),
            forces[nonwheel, 2].sum(), *np.linalg.norm(forces[wheels], axis=1))


def pin_error():
    e = d.efc_pos[d.efc_type == mj.mjtConstraint.mjCNSTR_EQUALITY]
    return np.linalg.norm(e.reshape(6, 3), axis=1).max()


def run(name, group, length, angle, *, r=0., p=0., side_rates=(0., 0.), wheel_rates=(0., 0.),
        drive=None, soft=.02, duration=.5, extra_clearance=0.):
    mj.mj_resetData(m, d)
    m.geom_solref[:] = default_solref
    m.geom_solref[np.r_[ground, colliders], 0] = soft
    q, qd = coords(length, angle, side_rates, wheel_rates)
    d.qpos[:3], d.qpos[3:7], d.qpos[qa], d.qvel[va] = [0, 0, .4], quat(r, p), q, qd
    d.qpos[2] += cfg["spawn_clearance_m"] + extra_clearance - min(bottom_at_start())
    mj.mj_forward(m, d)
    assert d.ncon == 0 and pin_error() < 1e-7
    eq = d.efc_type == mj.mjtConstraint.mjCNSTR_EQUALITY
    assert np.max(np.abs(d.efc_J.reshape(-1, m.nv)[eq] @ d.qvel)) < 1e-6, name
    assert np.all(d.qpos[m.jnt_qposadr[limited]] >= m.jnt_range[limited, 0])
    assert np.all(d.qpos[m.jnt_qposadr[limited]] <= m.jnt_range[limited, 1])
    meta = dict(case=name, group=group, length_m=list(length), angle_rad=list(angle),
                roll_pitch_rad=[r, p], initial_swing_rate_rad_s=list(side_rates),
                initial_wheel_rate_rad_s=list(wheel_rates), initial_root_z_m=d.qpos[2],
                initial_gap_min_m=min(bottom_at_start()), initial_pin_gap_m=pin_error(),
                nominal_wheel_speed_m_s=drive, contact_timeconst_s=soft,
                duration_s=duration)
    dyn.reset(torch.tensor([0]), torch.tensor(d.qpos[q6][None], dtype=torch.float32), randomize=False)
    qref = d.qpos[q6].copy()
    data = []
    # Apply every 2 ms. Zero actuator control; only the measured-drive proxy writes qfrc_applied.
    for k in range(round(duration / DT)):
        t = k * DT
        rotation = np.empty(9)
        mj.mju_quat2Mat(rotation, d.qpos[3:7])
        xmat = rotation.reshape(3, 3)
        pitch = np.arcsin(np.clip(-xmat[2, 0], -1., 1.))
        roll = np.arctan2(xmat[2, 1], xmat[2, 2])
        qn, vn = d.qpos[q6], d.qvel[v6]
        pitch_rate = d.qvel[4]
        tau = np.zeros(6)
        if drive is not None:
            # Simple non-PPO balance probe, only joint actuators; no fixture or external wrench.
            vx_ref = drive * np.clip((t - .20) / .5, 0., 1.)
            # Account for CAD rearward COM offset over the two wheels.
            pitch_ref = np.clip(.035 + 0.21 * (vx_ref - d.qvel[0]), -.12, .14)
            if k % 5 == 0:
                wheel_eff_ref = np.clip(28. * (pitch - pitch_ref) + 5.0 * pitch_rate, -4., 4.)
            tau[H] = np.clip(KP[H] * (qref[H] - qn[H]) - KD[H] * vn[H], -LIMIT[H], LIMIT[H])
            tau[W] = wheel_eff_ref
        pos, vel, cmd = (torch.tensor(a[None], dtype=torch.float32) for a in (qn, vn, tau))
        effort = dyn.effort(cmd, pos, vel, torch.tensor([drive is None]))
        m.dof_frictionloss[v6] = np.where(np.abs(vn) <= 1e-5, static, moving)
        d.qfrc_applied[v6] = effort[0].numpy()
        d.qfrc_applied[vs] = dyn.spring_force(*(
            torch.tensor(a[None], dtype=torch.float32) for a in (d.qpos[qs], d.qvel[vs])
        ))[0].numpy()
        assert drive is not None or not dyn.motor_nm.any()
        state = [roll, pitch, pitch_rate, *d.qvel[:3], d.qpos[2], *d.qpos[qs]]
        mj.mj_step1(m, d)
        mj.mj_step2(m, d)  # same implicitfast integrator; contacts/forces correspond to start of interval.
        fz, patches, nw, nw_sum, total_z, nw_z, l_norm, r_norm = contact()
        data.append([t, *fz, *patches, nw, nw_sum, total_z, nw_z,
                     *state, pin_error(), np.abs(dyn.motor_nm.numpy()).max(), int(np.count_nonzero(patch[nonwheel])), l_norm, r_norm, d.qvel[3]])
        if any(w.number for w in d.warning) or not np.isfinite(d.qpos).all() or abs(d.time - (t + DT)) > 1e-8:
            raise RuntimeError(f"bad state {name} at {t:g} s")
    return meta, data


def bottom_at_start():
    mj.mj_kinematics(m, d)
    return [bottom(i) for i in colliders]


FIELDS = ("t_s", "left_fz_n", "right_fz_n", "left_points", "right_points",
          "max_nonwheel_norm_n", "net_nonwheel_norm_n", "total_fz_n", "nonwheel_fz_n",
          "roll_rad", "pitch_rad", "pitch_rate_rad_s", "vx_m_s", "vy_m_s", "vz_m_s",
          "root_z_m", "left_slide_m", "right_slide_m", "pin_gap_m", "motor_absmax_nm", "nonwheel_bodies",
          "left_norm_n", "right_norm_n", "roll_rate_rad_s")


def main():
    rows = []
    cases = []
    for tag, soft in (("nom", .02), ("stiff", .012)):
        for label, L, speed in (("short", .1702, 0.), ("mid", .25, .20), ("long", .345, -.20)):
            # Very small rear lean at reset. One standstill, forward and reverse.
            cases.append((f"{tag}_{label}", "ordinary", [L]*2, [0.]*2,
                          dict(drive=speed, duration=3., p=.035, soft=soft)))
        cases.extend(
            (f"{tag}_tilt_{i}", "ordinary", lens, angle,
             dict(drive=speed, duration=3., r=roll, p=.035, soft=soft))
            for i, (lens, angle, speed, roll) in enumerate((
                ((.216, .232), (-.045, .02), .35, .035),
                ((.282, .265), (.025, -.04), -.30, -.035),
            ))
        )
        for label, L, f, b, r, sr, wr in (
            ("short", .1702, .12, 0., 0., (0., 0.), (0., 0.)),
            ("mid", .255, .04, -.03, 0., (0., 0.), (0., 0.)),
            ("long", .3548, -.06, -.06, 0., (0., 0.), (0., 0.)),
            ("asym", .245, .08, -.013, 0., (.48, -.45), (1.5, -1.)),
        ):
            lens = [L, min(.3548, L + (.030 if label=="asym" else 0.))]
            fwd = -np.arccos(f / np.array(lens))
            back = np.arccos(b / np.array(lens))
            for group, a in (("FF", fwd), ("BB", back), ("FB", [fwd[0], back[1]]), ("BF", [back[0], fwd[1]])):
                cases.append((f"{tag}_{group}_{label}", group, lens, a,
                              dict(soft=soft, r=r, side_rates=sr, wheel_rates=wr)))
        rng = np.random.default_rng(1127)
        for i in range(6):
            lens = rng.uniform(*cfg["shu_spawn"]["recovery_length_m"], size=2)
            drop_f = rng.uniform(-.06, .12, size=2)
            drop_b = rng.uniform(-.06, 0., size=2)
            fwd, back = -np.arccos(drop_f / lens), np.arccos(drop_b / lens)
            sr, wr = rng.uniform(-.5, .5, size=2), rng.uniform(-8., 8., size=2)
            for group, a in (("FF", fwd), ("BB", back), ("FB", [fwd[0], back[1]]), ("BF", [back[0], fwd[1]])):
                cases.append((f"{tag}_{group}_seed{i}", group, lens, a, dict(soft=soft, side_rates=sr, wheel_rates=wr)))
    with gzip.open(OUT / "force_trace.csv.gz", "wt", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("case", *FIELDS))
        for name, group, l, a, kwargs in cases:
            meta, data = run(name, group, l, a, **kwargs)
            rows.append(meta)
            for row in data:
                writer.writerow([name, *(f"{v:.9g}" for v in row)])
    shas = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (XML, LOOKUP_PATH, CONFIG, POLICY, Path(__file__))}
    meta = dict(mujoco=mj.__version__, dt_s=DT, mass_kg=mass, geom_count=len(colliders), gravity=m.opt.gravity.tolist(),
                sha256=shas, cases=rows)
    (OUT / "cases.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
```

## 统计

```python
from pathlib import Path
import sys,gzip,csv,json
import numpy as np
p=Path(sys.argv[1])
meta=json.loads((p/'cases.json').read_text(encoding='utf8'))
with gzip.open(p/'force_trace.csv.gz','rt') as f:
    rows=list(csv.reader(f))
keys=rows[0][1:]
name=np.array([r[0] for r in rows[1:]])
a=np.array([r[1:] for r in rows[1:]], dtype=float)
pos={k:i for i,k in enumerate(keys)}
get=lambda a,*fields:a[:,[pos[f] for f in fields]]
dt=meta['dt_s']
def edges(m):
    e=np.diff(np.r_[0,m,0].astype(int))
    return np.flatnonzero(e==1),np.flatnonzero(e==-1)
def first(m):
    f=np.flatnonzero(m)
    return f[0] if len(f) else np.nan
def msec(x): return np.round(1000*dt*x,0)

records=[(c,a[name==c['case']]) for c in meta['cases']]
passive=[(c,y) for c,y in records if c['group']!='ordinary']
ordinary=[(c,y) for c,y in records if c['group']=='ordinary']
def span(x):
    x=np.asarray(list(x))
    x=x[np.isfinite(x)]
    return [round(float(x.min()),3),round(float(x.max()),3)] if len(x) else None
def bounds(x):
    return [round(float(z),4) for z in np.quantile(x,[0,.05,.5,.95,1])]
f=a[:,1:3].flatten()
print('positive Fz quantiles',bounds(f[f>1e-8]))
print('positive <10 Fz quantiles',bounds(f[(f>1e-8)&(f<10)]))
for th in [0, .5,1,2,3,4,5,8,10]:
    episodes=[]; firsts=[]; miss=[]; lag=[]; short=[]
    for c,y in records:
        for j in (1,2):
            # Independent reference: a load pulse with peak >=10 N, and numerical baseline >0.
            begin,end=edges(y[:,j]>1e-8)
            for b,e in zip(begin,end):
                pk=y[b:e,j].max()
                hit=first(y[b:e,j]>th)
                if pk>=10:
                    firsts.append(b)
                    lag.append(hit)
                elif not np.isnan(hit):
                    episodes.append(pk)
                    short.append(e-b)
    print('touch N',th,'positive samples', np.sum(f>th),'weak episodes retained (<10N)',len(episodes),'major',len(firsts),
          'lag ms [median/p95/max]', np.quantile(np.array(lag)*2,[.5,.95,1]))
for th in [5,10,15,18,20,25,30,35,40,50]:
    longest=[]
    counts=0
    for c,y in passive:
        b,e=edges((y[:,1:3].min(1)>th)&(y[:,5]<=3))
        longest.append(max(e-b,default=0)*2)
        counts+=sum(e-b)
    longer=[]
    for c,y in ordinary:
        yp=y[y[:,0]>=1.]
        b,e=edges((yp[:,1:3].min(1)>th)&(yp[:,5]<=3))
        longer.append(max(e-b,default=0)*2)
    print('support N',th,'passive ticks',counts,'longest ms',max(longest),'ordinary min longest ms',min(longer))
print('release snapshot, t-ms (end sampling): ground-load metrics including nonwheel')
for k in [60,80,100,110,120,130,140,150,160,180,200]:
    jj=round(k/2)-1
    dat=np.array([y[jj] for _,y in passive])
    last=np.array([y[jj-4:jj+1,7] for _,y in passive])
    print(k,'ever 3N',sum(np.any(y[:jj+1,[5,21,22]].max(1)>3) for _,y in passive),'N>=20 now',sum(dat[:,7]>=20), '>=20 last 10ms',sum(np.all(last>=20,1)),
        'tiltmax',span(np.rad2deg(np.max(abs(dat[:,9:11]),axis=1))), 'abs_p_rate',span(abs(dat[:,11])), 'abs_vz',span(abs(dat[:,14])), 'fz sum',span(dat[:,7]))
for group in ('FF','BB','FB','BF'):
    part=[y for c,y in passive if c['group']==group]
    print(group,'first_any end-ms',span(2*(first(y[:,[5,21,22]].max(1)>3)+1) for y in part),'first_wheel >2 end-ms',
        span([2*(first(y[:,1:3].max(1)>2)+1) for y in part]),'not wheel >2',sum(y[:,1:3].max()<=2 for y in part))
print('sum ordinary weight relative error',bounds(np.concatenate([y[y[:,0]>=1,7] for _,y in ordinary])/(meta['mass_kg']*9.81)-1))
print('model and solver',meta['geom_count'], meta['mass_kg'],a[:,18].max(), 'passive motor max',max(y[:,19].max() for c,y in passive))


for c,y in passive:
    k=79
    if y[k,7]<20:
        print('0.16 release with low total Fz', c['case'], y[k,7], 'last with >20', y[:k+1,7][y[:k+1,7]>=20][-1], 'cycles with both 25', sum((y[:,1:3].min(1)>25)&(y[:,5]<=3)))
for th in [10,25,50,67,68]:
    def nwin(y):
        ok=(y[:,1:3].min(axis=1)>th)&(y[:,5]<=3)
        return int(ok.reshape(-1,5).all(axis=1).sum())
    print("whole policy blocks at support", th, "preset", sum(nwin(y) for _,y in passive),
          "whole stable ordinary", sum(nwin(y[500:]) for _,y in ordinary))
print('minimum positive geometric Fz without solver point', np.sum((a[:,1:3]>0)&(a[:,3:5]==0)))
print('passive slides span mm',[(a[:,j].min()*1e3,a[:,j].max()*1e3) for j in (16,17)])
print('stable weaker wheel',span(np.concatenate([y[500:,1:3].min(1) for _,y in ordinary])),
    'vx',span(np.concatenate([y[500:,12] for _,y in ordinary])))
base_fz=np.concatenate([y[:,1:3].flatten() for c,y in records])
print('0 < Fz <=2:', sum((base_fz>0)&(base_fz<=2)))
for th in [2,4,8]:
    samples=0
    for _,y in records:
        flags=(y[:,1:3]>th).reshape(-1,5,2).any(1)
        prev = np.vstack([np.zeros((1,2),bool),flags[:-1]])
        samples+=sum(np.ravel(flags|prev))
    print('two consecutive policy frames OR bits',th,samples)
```
