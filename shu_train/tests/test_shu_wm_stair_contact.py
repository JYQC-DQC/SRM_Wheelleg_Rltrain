from importlib import import_module

import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")
demo = import_module("shu_train.world_model.demonstrations")
contact = import_module("shu_train.world_model.stair_contact")


def test_guide_exemption_counter_and_non_stair_isolation():
    env = demo._environment(demo._cases()[:3])
    m = env.base_m
    assert env.body_ids[m.geom("gimbal_envelope_00").id] == env.topo.root_body_id
    assert env.body_ids[m.geom("chassis_front_left_roller_mount").id] == env.topo.root_body_id
    for name in (
        demo.j001.asset.GIMBAL["asset"]["guide_body_names"] + demo.j001.asset.GIMBAL["asset"]["wheel_body_names"]
    ):
        assert (env.body_ids[m.geom_bodyid == m.body(name).id] == -1).all()
    env.stair_active[-1] = False
    state = env.state()
    zero = torch.zeros(3)
    one = torch.ones(3, dtype=torch.bool)

    def step():
        return contact.apply(env, state, zero + env.mdp.rw.w_termination * 0.01, one, one)

    env.stair_force[:] = torch.tensor([3.01, 3.0, 80.0])
    for _ in range(39):
        reward, failed, hit = step()
        assert failed.tolist() == hit.tolist() == [False, False, True]
        assert reward[0].item() == pytest.approx(0)
    env.stair_force.zero_()
    step()
    torch.testing.assert_close(env.stair_counter, torch.tensor([38.8, 0, 0]))
    env.stair_force[0] = 5
    assert not step()[1][0]
    assert step()[1][0]
    env.reset_masked(torch.tensor([True, False, False]))
    assert env.stair_counter[0] == 0
    assert not env.stair_failed[0]
    assert env.stair_active.tolist() == [True, True, False]
    state[2][0, 0] = 9.0
    assert step()[1][0]


def test_tilt_and_contact_share_one_counter():
    env = demo._environment(demo._cases()[:2])
    S = env.state()
    # A true 45 degree roll, then a short body contact in the same episode.
    angle = torch.tensor(torch.pi / 4)
    c, s = angle.cos(), angle.sin()
    S[1][0] = torch.tensor([[1, 0, 0], [0, c, -s], [0, s, c]])
    flags = torch.zeros(2, dtype=torch.bool)
    env.stair_counter[0] = 38
    contact.apply(env, S, torch.zeros(2), flags, flags)
    assert env.stair_counter[0] == 39
    S[1][0] = torch.eye(3)
    env.stair_force[0] = 4
    assert contact.apply(env, S, torch.zeros(2), flags, flags)[1].tolist() == [True, False]
