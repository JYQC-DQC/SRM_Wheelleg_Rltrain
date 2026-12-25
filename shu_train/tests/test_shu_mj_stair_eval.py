from copy import deepcopy
from pathlib import Path

import pytest
import yaml

pytest.importorskip("mujoco")
from shu_train.tools.mj_stair_eval import CASES, DIRECTIONS, fixed_course  # noqa: E402


@pytest.mark.parametrize("legacy", [True, False])
def test_fixed_cases_do_not_change_saved_settings_and_match_expected_heights(legacy):
    path = Path(__file__).resolve().parents[1] / "config/policies/p1/policy_meta.yaml"
    meta = yaml.safe_load(path.read_text(encoding="utf-8"))
    if legacy:
        meta["stages"]["stairs"]["terrain"].pop("stair_levels")
    original = deepcopy(meta)
    for case, (rise, width, count) in CASES.items():
        for direction in DIRECTIONS if count else ["flat"]:
            course = fixed_course(meta, case, direction)
            label = course.profiles[0]
            x, y, z, bands = course.tiles[label, 0]
            assert (x, y) == (0, 0)
            assert len(course.tiles) == 1 and bands[0][0] > 6
            if not count:
                assert label == "flat" and len(bands) == 1 and z == 0
                continue
            lip = case == "T9"
            assert label.endswith("_lip") == lip
            assert len(bands) == 1 + count * (2 if lip else 1)
            assert bands[0][1] == pytest.approx(2.0 + width * (count - 1) + (0.1 if lip else 0))
            assert z == pytest.approx((-1 if direction == "up" else 1) * count * (rise - (0.05 if lip else 0)))
    assert meta == original


def test_lip_regression_never_hides_loss_behind_equal_total():
    from shu_train.tools.mj_lip_regression import compare

    a = dict(vx_m_s=2.0, wait_s=0, seed=42, action_delay_steps=2)
    b = dict(a, wait_s=1)
    ref = {"trials": [dict(a, passed=True), dict(b, passed=False)]}
    new = {"trials": [dict(a, passed=False), dict(b, passed=True)]}
    assert compare(ref, new) == [a]
    new["trials"][0]["action_delay_steps"] = 0
    with pytest.raises(ValueError, match="unequal"):
        compare(ref, new)
