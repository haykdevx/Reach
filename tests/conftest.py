import pytest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own Reach folders and home, never the real ones."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("REACH_DATA_DIR", str(tmp_path / "reach-data"))
    monkeypatch.setenv("REACH_CONFIG_DIR", str(tmp_path / "reach-config"))
    # Tests must never start or stop real services on the machine running them.
    from reach import service
    monkeypatch.setattr(service, "_run_all", lambda commands: pytest.fail(f"tried to run {commands}"))
    return tmp_path
