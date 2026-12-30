import math
from importlib import import_module

import pytest
import torch

lip = import_module("RapidWM_WheelLeg_RL-main.continuous.lip")
stairs = lip.stairs


@pytest.fixture
def installed():
    original = stairs.COURSES, stairs.boxes, stairs.commands, stairs.STEPS
    try:
        lip.install(lip_share=0.32, seconds=9)
        yield
    finally:
        stairs.COURSES, stairs.boxes, stairs.commands, stairs.STEPS = original


def test_reset_weights_do_not_duplicate_collision_boxes(installed):
    tickets = stairs.COURSES
    assert tickets.count(lip._LIP) / len(tickets) == pytest.approx(0.32)
    assert set(tickets) == set(lip._PHYSICAL)
    assert len({tickets.count(c) for c in lip._BASE}) == 1
    boxes = stairs.boxes()
    assert len({b.name for b in boxes}) == len(boxes)
    lane = [b for b in boxes if b.y_center == lip._LIP.y]
    assert len(lane) == 12
    for i in range(6):
        step, edge = lane[2 * i : 2 * i + 2]
        assert (edge.x_min, edge.x_max, step.x_min) == pytest.approx((i * 0.5 - 0.10, i * 0.5, i * 0.5))
        assert step.height == pytest.approx((i + 1) * 0.16)
        assert edge.height == pytest.approx(i * 0.16 + 0.21)
        if i:
            assert lane[2 * i - 2].x_max == pytest.approx(edge.x_min)


def test_extended_clips_cover_slow_ascent_and_both_descents(installed):
    clips = stairs.commands(51)
    assert clips.shape == (3 * stairs.PER_DIRECTION, 900, 5)
    assert torch.equal(clips, stairs.commands(51)) and not clips[..., 4].any()
    up, down, reverse = clips.chunk(3)
    assert ((up[:, :, 0] >= 1.0) & (up[:, :, 0] <= 2.0)).all()
    assert (up[:, 0, 0] <= 1.3).sum() >= 16 and (up[:, 0, 0] == 1.0).any()
    for direction, sign in ((down, 1), (reverse, -1)):
        assert (direction[:, 0, 0] * sign >= 1.5).all()
        assert not direction[::4, 125:180, 0].any()
        assert torch.equal(direction[:, 0, 0], direction[:, -1, 0])
        assert ((direction[..., 3] >= 0.24) & (direction[..., 3] <= 0.30)).all()


def test_each_direction_has_disjoint_approaches():
    main, holdout = lip._cases(False), lip._cases(True)
    assert len(main) == len(holdout) == 9
    assert {r["spawn"] for r in main}.isdisjoint({r["spawn"] for r in holdout})
    for cases in main, holdout:
        for direction in ("up", "down", "reverse"):
            routes = [r for r in cases if r["direction"] == direction]
            assert len({r["spawn"] for r in routes}) == 3
            for row in routes:
                x, y, yaw = row["spawn"]
                assert y == lip._LIP.y and row["rise_m"] == 0.21 and row["lip"]
                assert x < -0.10 if direction == "up" else x > lip._LIP.end
                assert (row["exit_x_m"] - x) * row["vx_m_s"] * math.cos(yaw) > 0
