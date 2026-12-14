"""The command line: service files for each OS, and the parser."""
import plistlib

import pytest

from reach import cli, service


@pytest.mark.parametrize("platform,suffix", [("linux", "systemd/user/reach-agent.service"),
                                              ("darwin", "LaunchAgents/dev.reach.agent.plist"),
                                              ("win32", "Startup/reach-agent.vbs")])
def test_service_plan_per_os(platform, suffix, monkeypatch):
    monkeypatch.setattr(service, "reach_command", lambda: ["/opt/reach bin/reach"])
    p = service.plan("agent", platform=platform)
    assert p["path"].as_posix().endswith(suffix)
    assert p["start"]
    if platform == "darwin":
        args = plistlib.loads(p["content"].encode())["ProgramArguments"]
        assert args[0] == "/opt/reach bin/reach" and args[-1] == "agent"
    elif platform == "linux":
        assert "ExecStart='/opt/reach bin/reach' --log-file" in p["content"]
        assert p["content"].rstrip().endswith("default.target")
    else:
        assert '""/opt/reach bin/reach"" --log-file' in p["content"]


def test_hub_service_passes_options(monkeypatch):
    monkeypatch.setattr(service, "reach_command", lambda: ["reach"])
    p = service.plan("hub", ["--host", "0.0.0.0", "--notify", "https://ntfy.sh/x%y"], platform="linux")
    assert "up --host 0.0.0.0 --notify https://ntfy.sh/x%%y" in p["content"]


def test_dry_run_changes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(service.sys, "platform", "linux")
    assert cli.main(["service", "install", "agent", "--dry-run"]) == 0
    assert "Would run: systemctl --user enable --now reach-agent.service" in capsys.readouterr().out
    assert not (tmp_path / "cfg").exists()


def test_install_writes_the_file_then_starts_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(service.sys, "platform", "linux")
    ran = []
    monkeypatch.setattr(service, "_run_all", lambda cmds: ran.extend(cmds) or True)
    assert cli.main(["service", "install", "hub", "--", "--host", "0.0.0.0"]) == 0
    unit = tmp_path / "cfg" / "systemd" / "user" / "reach-hub.service"
    assert "up --host 0.0.0.0" in unit.read_text()
    assert ran[-1] == ["systemctl", "--user", "enable", "--now", "reach-hub.service"]
    assert cli.main(["service", "remove", "hub"]) == 0
    assert not unit.exists()


def test_unknown_platform_is_explained():
    with pytest.raises(ValueError, match="no service support"):
        service.plan("agent", platform="plan9")


def test_owner_commands_need_a_hub(capsys):
    with pytest.raises(SystemExit, match="reach up"):
        cli.main(["machines"])
