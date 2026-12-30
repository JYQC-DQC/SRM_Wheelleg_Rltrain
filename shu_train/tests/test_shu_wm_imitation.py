from importlib import import_module

import pytest

torch = pytest.importorskip("torch")
imitation = import_module("shu_train.world_model.imitation")


def test_sequences_and_dynamics_targets_do_not_cross_episodes(tmp_path):
    n, steps = 3, 12
    path = tmp_path / "data.pt"
    states = torch.arange(n * (steps + 1)).view(n, steps + 1, 1).float().expand(-1, -1, 89).clone()
    states[:, :, 0] = 0.2
    data = dict(
        s=states[:, :-1],
        s1=states[:, 1:],
        a=torch.zeros(n, steps, 6),
        a_prev=torch.zeros(n, steps, 6),
        xi=torch.ones(n, steps, 8),
        obs=torch.zeros(n, steps, 22),
        goal=torch.zeros(n, steps, 25),
    )
    data["obs"][:, :, 0] = data["s"][:, :, 1]
    data["goal"][:, :, 0] = data["s"][:, :, 1]
    torch.save(data, path)
    demos = imitation.Examples(path, "cpu", 8, 6)
    history, goal, _ = demos.examples(128)
    assert torch.equal(history[:, -1, 0], goal[:, 0])
    assert torch.equal((history[:, :, 0] // 13), (goal[:, :1] // 13).expand(-1, 8))
    source = {k: torch.full_like(v[:, :6], -1) for k, v in data.items() if k not in ("goal", "obs")}
    mixed = demos.mix(dict(source, mask=torch.zeros(n, 6)), 2, 6)
    assert (mixed["mask"][0] == 0).all() and (mixed["mask"][1:] == 1).all()
    assert (mixed["s"][0] == -1).all()
    assert torch.equal(mixed["s"][1:, 1:], mixed["s1"][1:, :-1])
    data["goal"][0, 0, 4] = 1
    torch.save(data, path)
    with pytest.raises(ValueError, match="unassisted"):
        imitation.Examples(path, "cpu", 8, 6)
