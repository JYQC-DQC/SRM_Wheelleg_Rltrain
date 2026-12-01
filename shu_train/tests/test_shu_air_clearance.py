from math import pi, sqrt

import pytest
import torch

from shu_train.wheelleg.shu_air_clearance import AirBirthClearance, retry_air_births, validate_air_collision
from shu_train.wheelleg.shu_spawn import AssetSpawnState


def model_links():
    # Model-only fixture: guide rotates on a displaced hinge and carries a translating child.
    return {
        "base": {"vertices_m": [(0, 0, -0.2)]},
        "guide": dict(
            parent="base",
            motion="revolute",
            joint="guide_hinge",
            axis_parent=[0, 1, 0],
            pivot_parent_m=[0.2, 0, 0],
            zero_xyz_m=[0.3, 0, 0],
            zero_quat_wxyz=[1, 0, 0, 0],
            vertices_m=[[0.2, 0, -0.05]],
        ),
        "foot": dict(
            parent="guide",
            motion="prismatic",
            joint="extension",
            axis_parent=[1, 0, 0],
            zero_xyz_m=[0, 0, 0],
            zero_quat_wxyz=[sqrt(0.5), 0, 0, sqrt(0.5)],
            vertices_m=[[0, -0.3, 0]],
        ),
    }


def make_clearance(links):
    return AirBirthClearance(
        links,
        base="base",
        colliders=("base", "guide", "foot"),
        body_names=("base", "foot", "guide"),
        joint_names=("extension", "guide_hinge"),
        like=torch.empty(0, dtype=torch.float64),
    )


def test_fk_takes_lowest_point_across_links_with_turn_tilt_and_asset_joint_order():
    clearance = make_clearance(model_links())
    root = torch.zeros(4, 13, dtype=torch.float64)
    root[:, 2:4] = torch.tensor([0.50, 1], dtype=root.dtype)
    root[3, 3:7] = torch.tensor([sqrt(0.5), 0, sqrt(0.5), 0], dtype=root.dtype)
    q = torch.tensor([[0, 0], [0, pi / 2], [0.2, pi / 2], [0, 0]], dtype=root.dtype)
    expected = root.new_tensor([0.3, 0.1, -0.1, -0.1])
    torch.testing.assert_close(clearance.minimum_z(root, q), expected, atol=1e-12, rtol=0)


def test_ground_placement_shifts_only_selected_root_z_to_actual_collider_gap():
    clearance = make_clearance(model_links())
    root = torch.zeros(3, 13, dtype=torch.float64)
    root[:, 2:4] = root.new_tensor([0.50, 1])
    root[1, 3:7] = root.new_tensor([sqrt(0.5), 0, sqrt(0.5), 0])
    q = root.new_tensor([[0, 0], [0, 0], [0.2, pi / 2]])
    state = AssetSpawnState(root, q, 2 * q, 3 * q)
    expected_root = root.clone()
    expected_root[0, 2], expected_root[1, 2] = 0.21, 0.61
    clearance.place_ground(state, torch.tensor([0, 1]), 0.01)
    torch.testing.assert_close(root, expected_root, atol=1e-12, rtol=0)
    torch.testing.assert_close(clearance.minimum_z(root, q), root.new_tensor([0.01, 0.01, -0.1]))
    torch.testing.assert_close(state.q, root.new_tensor([[0, 0], [0, 0], [0.2, pi / 2]]))
    torch.testing.assert_close(state.qd, 2 * q)
    torch.testing.assert_close(state.angle_rad, 3 * q)


def test_readiness_rejects_omitted_collider_and_runtime_rejects_unmapped_joint():
    links = model_links()
    with pytest.raises(ValueError, match="missing.*wheel"):
        validate_air_collision(links, "base", [*links, "wheel"])
    links["guide"]["joint"] = "absent"
    with pytest.raises(ValueError, match="not a unique launched USD DOF"):
        make_clearance(links)


def test_impossible_band_fails_without_advancing_physics():
    root = torch.zeros(2, 13, dtype=torch.float64)
    root[:, 2:4] = root.new_tensor([0.1, 1])
    q = root.new_zeros(2, 2)
    state = AssetSpawnState(root, q, q.clone(), q.clone())
    draws = []

    def draw(kinds, offset, limits):
        draws.append(offset)
        return AssetSpawnState(root[:1].clone(), *(q[:1].clone() for _ in range(3)))

    with pytest.raises(ValueError, match=r"height bands \[1\]"):
        retry_air_births(
            state,
            rows=torch.tensor([0]),
            band=torch.tensor([1, -1]),
            edges_m=root.new_tensor([0.05, 0.1, 0.2]),
            sample=draw,
            limits=q,
            clearance=make_clearance(model_links()),
        )
    assert draws and all(0.1 < offset.item() <= 0.2 for offset in draws)


def test_retry_replaces_complete_candidate_only_on_penetrating_air_row():
    root = torch.zeros(3, 13, dtype=torch.float64)
    root[:, 2], root[:, 3] = root.new_tensor([0.5, 0.1, 0.1]), 1.0
    q = root.new_zeros(3, 2)
    state = AssetSpawnState(root, q, q.clone(), q.clone())

    def draw(kinds, offset, limits):
        state = root[:1].clone()
        state[:, 2] += offset
        return AssetSpawnState(state, limits, 2 * limits, 3 * limits)

    limits = root.new_tensor([[1, 2], [3, 4], [5, 6]])
    retry_air_births(
        state,
        rows=torch.tensor([0, 1]),
        band=torch.tensor([0, 0, -1]),
        edges_m=root.new_tensor([0.05, 0.1]),
        sample=draw,
        limits=limits,
        clearance=make_clearance(model_links()),
    )
    for value, multiplier in ((state.q, 1), (state.qd, 2), (state.angle_rad, 3)):
        torch.testing.assert_close(value[1], multiplier * limits[1])
        assert not value[[0, 2]].any()
    assert 0.55 <= root[1, 2] <= 0.6
    torch.testing.assert_close(root[[0, 2], 2], root.new_tensor([0.5, 0.1]))
