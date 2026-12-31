from importlib import import_module
from types import SimpleNamespace

import numpy as np
import torch

from shu_train.world_model import stairs

guide = import_module("RapidWM_WheelLeg_RL-main.continuous.guide")


def test_threshold_and_slow_decay():
    peak = torch.tensor([3.0, 3.001, 12.0])
    exempt = torch.tensor([False, False, True])
    count = torch.zeros(3)
    for _ in range(39):
        count, stop = guide.advance(count, peak, exempt, 0.01)
        assert not stop.any()
    assert count.tolist() == [0, 39, 0]
    for _ in range(5):
        count, stop = guide.advance(count, peak * 0, exempt, 0.01)
    torch.testing.assert_close(count, torch.tensor([0.0, 38.0, 0.0]))
    count, stop = guide.advance(count, peak, exempt, 0.01)
    assert not stop.any()
    count, stop = guide.advance(count, peak, exempt, 0.01)
    assert stop.tolist() == [False, True, False]
    for _ in range(200):
        count, stop = guide.advance(count, peak * 0, exempt, 0.01)
    assert not stop.any()
    torch.testing.assert_close(count, torch.zeros(3), atol=1e-4, rtol=0)


def test_stairs_follow_current_position_without_exempting_platforms_or_jump_routes():
    lane = stairs.COURSES[-1]
    boxes, _, _ = stairs.geo.build_terrain_layout((0.20,), "all", 0.22, 0.06)
    bounds = guide.stair_bounds(stairs.boxes() + boxes, "cpu")
    pos = torch.tensor(
        [
            [-1.3, lane.y],
            [-0.1, lane.y],
            [lane.end, lane.y],
            [lane.end + 1, lane.y],
            [1, lane.y + 2.5],
            [1, 19.5],
            [1, -24.5],
            [1, 45.5],
        ]
    )
    assert guide.on_flight(pos, bounds).tolist() == [False, True, True, False, False, True, False, False]
    assert not guide.on_flight(pos, guide.stair_bounds([], "cpu")).any()


def test_force_reduction_matches_cpu_with_reversed_pairs_and_inactive_slots(monkeypatch):
    # World, two different rollers and a wheel. The final slot is stale.
    pairs = [(0, 1), (1, 0), (0, 2), (1, 3), (3, 0), (0, 2), (0, 1)]
    force = [(2, 0, 0), (0, -2, 0), (0, 0, 2), (50, 0, 0), (50, 0, 0), (0, 4, 3), (100, 0, 0)]
    env = SimpleNamespace(
        N=2,
        mj_model=SimpleNamespace(ngeom=4),
        guide_ids=torch.tensor([0, 1, 2, -1]),
        _con_geom=torch.tensor(pairs),
        _con_ar=torch.arange(7),
        _nacon=torch.tensor([6]),
        _con_wid=torch.tensor([0, 0, 0, 0, 0, 1, 0]),
        force_buf=torch.tensor(force, dtype=torch.float),
        guide_net=torch.empty(2, len(guide.GUIDES) + 1, 3),
    )
    peak = guide.warp_peak(env)
    torch.testing.assert_close(peak, torch.tensor([8**0.5, 5.0]))
    # Two 2 N contacts on distinct guides cannot trip a 3 N threshold by summation.
    assert peak[0] < 3

    def read_force(model, data, i, scratch):
        scratch[:3] = force[i]

    monkeypatch.setattr(guide.mujoco, "mj_contactForce", read_force)
    contacts = [SimpleNamespace(geom1=a, geom2=b, frame=np.eye(3)) for a, b in pairs[:5]]
    measured = guide.cpu_peak(None, SimpleNamespace(contact=contacts), env.guide_ids.numpy(), np.empty(6))
    assert np.isclose(measured, float(peak[0]))
    env._nacon.zero_()
    assert not guide.warp_peak(env).any()


def test_finish_respects_rise_previous_failure_and_both_return_masks(monkeypatch):
    env = SimpleNamespace(
        rising=torch.tensor([False, True, False, False]),
        guide_bounds=guide.stair_bounds([], "cpu"),
        guide_force=torch.full((4,), 4.0),
        guide_counter=torch.full((4,), 39.0),
        guide_failed=torch.zeros(4, dtype=torch.bool),
        mdp=SimpleNamespace(control_dt=0.01),
        eval_mode=True,
    )
    env.guide_stats = dict(
        ended=torch.tensor([False, False, True, False]),
        terminal=torch.zeros(4, dtype=torch.bool),
        peak=torch.zeros(4),
        ticks=torch.zeros(4),
    )
    monkeypatch.setattr(guide, "_stats", env.guide_stats)
    env.guide_force[3] = 0
    hit = torch.tensor([False, False, False, True])
    failed = torch.tensor([False, True, False, False])
    r, f, h = guide.finish(env, (torch.zeros(4, 3),), 1, failed, hit)
    assert r == 1 and f is failed and h.tolist() == [True, False, True, True]
    info = guide.summary()
    assert info["terminated_indices"] == [0] and info["contact_cases"] == 1
    assert info["max_counter_s"] == 0.4
