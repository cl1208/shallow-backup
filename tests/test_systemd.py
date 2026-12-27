import json
import os
from importlib import import_module

import pytest
from click.testing import CliRunner

from shallow_backup import auto_backup
from shallow_backup.schedule import parse_interval
from shallow_backup.schedule.systemd import calendar_expressions, quote

main = import_module("shallow_backup.__main__")


@pytest.mark.parametrize(
    ("text", "expressions"),
    [
        ("0 9 * * *", ["*-*-* 9:0:00"]),
        ("* * * * *", ["*-*-* *:*:00"]),
        ("*/20 9-11 * * *", ["*-*-* 9,10,11:0,20,40:00"]),
        ("0 9 * jan *", ["*-1-* 9:0:00"]),
        ("0 9 * * 7,mon", ["Sun,Mon *-*-* 9:0:00"]),
        # Either one. systemd would need both to match in the same expression.
        ("0 9 1,15 3 mon", ["*-3-1,15 9:0:00", "Mon *-3-* 9:0:00"]),
    ],
)
def test_calendar_expressions(text, expressions):
    assert calendar_expressions(parse_interval(text)) == expressions


def test_quote():
    assert quote(r'a "b" \c 5% $d') == r'"a \"b\" \\c 5%% $d"'


@pytest.fixture
def linux(sandbox, monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    for name in (*auto_backup.VARIABLES, *auto_backup.XDG_DEFAULTS):
        monkeypatch.delenv(name, raising=False)
    sandbox.stub("shallow-backup")
    sandbox.units = sandbox.home / ".config" / "systemd" / "user"

    def run(*args, interval=None, exit_code=0):
        if interval:
            config = {**sandbox.read_config(), "auto-backups": {"interval": interval}}
            sandbox.config_path.write_text(json.dumps(config))
        result = CliRunner().invoke(main.cli, args)
        assert result.exit_code == exit_code, (result.output, result.exception)
        return result.output

    sandbox.run = run
    return sandbox


def units(linux):
    if not linux.units.exists():
        return {}
    return {path.name: path.read_text() for path in linux.units.iterdir()}


def test_schedule(linux, scheduler, monkeypatch):
    monkeypatch.setenv("GNUPGHOME", "/my 50% $keys")
    scheduler.linger.write_text("no\n")
    output = linux.run("--update-schedule", interval="0 9 * * *")
    assert "with systemd: every day at 9:00" in output
    assert "Next backup:" in output
    assert "loginctl enable-linger" in output
    service, timer = (
        units(linux)[f"shallow-backup.{kind}"] for kind in ("service", "timer")
    )
    assert f'ExecStart=":{linux.bin}/shallow-backup" "--auto-backup"\n' in service
    assert 'Environment="GNUPGHOME=/my 50%% $keys"\n' in service
    assert f"StandardOutput=append:{linux.home}/.local/state/" in service
    assert "OnCalendar=*-*-* 9:0:00\nPersistent=true\n" in timer
    assert "already matches" in linux.run("--update-schedule")
    assert auto_backup.describe_schedule() == "every day at 9:00"

    scheduler.linger.write_text("yes\n")
    assert "enable-linger" not in linux.run("--update-schedule", interval="@hourly")
    linux.run("--remove-schedule", "--dry-run")
    assert scheduler.loaded.exists()
    linux.run("--remove-schedule")
    assert units(linux) == {}
    assert not scheduler.loaded.exists()
    assert "aren't scheduled" in linux.run("--remove-schedule")


def test_failed_installation_puts_the_old_schedule_back(linux, scheduler):
    scheduler.refuse.touch()
    assert "refused" in linux.run("--update-schedule", interval="@daily", exit_code=1)
    assert units(linux) == {}
    linux.run("--update-schedule")
    before = units(linux)
    scheduler.refuse.touch()
    linux.run("--update-schedule", interval="@hourly", exit_code=1)
    assert units(linux) == before
    assert scheduler.loaded.exists()


def test_systemd_that_does_not_work(linux, scheduler):
    scheduler.broken.touch()
    output = linux.run("--update-schedule", interval="@daily", exit_code=1)
    assert "doesn't work for your user" in output
    assert "Failed to connect to bus" in output
    assert units(linux) == {}


def test_no_systemd(linux, monkeypatch):
    monkeypatch.setattr("shallow_backup.schedule.which", lambda _: None)
    output = linux.run("--update-schedule", interval="@daily", exit_code=1)
    assert "neither" in output


@pytest.mark.parametrize("known", [True, False])
def test_xdg_config_home_is_only_used_if_systemd_knows_it(
    linux, monkeypatch, tmp_path, known
):
    config_home = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    directory = config_home / "systemd" / "user"
    monkeypatch.setenv("UNIT_PATH", f"/etc/systemd/user {directory if known else ''}")
    linux.run("--update-schedule", interval="@daily")
    assert directory.exists() == known
    assert linux.units.exists() != known


def test_line_break_in_a_path(linux, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", os.path.join(linux.home, "a\nb"))
    assert "line break" in linux.run(
        "--update-schedule", interval="@daily", exit_code=1
    )
