import pytest
from nm_core import config


@pytest.mark.parametrize("checkout", ["fun/machine/.worktrees/deploy", "fun/machine"])
def test_only_the_deploy_checkout_defaults_to_live_state(
    monkeypatch, tmp_path, checkout
):
    home = tmp_path.resolve()
    repo = home / checkout
    repo.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NM_LOG_DIR")
    monkeypatch.delenv("NM_DATA_DIR")
    monkeypatch.setattr(config, "CHECKOUT", repo, raising=False)
    live = home / ".neenmachine"
    for name, path in (("logs", config.log_dir()), ("data", config.data_dir())):
        if checkout.endswith("deploy"):
            assert path == live / name, "deploy keeps the live state dirs"
        else:
            assert not path.is_relative_to(live), f"{repo} defaults to live {name}"
            assert path == repo / ".nm" / name
