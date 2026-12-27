"""
Schedules real backups with the systemd of this computer. It changes the user's units, so it
only runs in CI, with SHALLOW_BACKUP_SYSTEMD_E2E=1.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shallow_backup.schedule import parse_interval
from shallow_backup.schedule.systemd import calendar_expressions

pytestmark = pytest.mark.skipif(
    not os.environ.get("SHALLOW_BACKUP_SYSTEMD_E2E"),
    reason="Changes the real systemd units of the user",
)
TIMER = "shallow-backup.timer"
DOTFILE = Path.home() / ".shallow-backup-e2e"


def run(*command, exit_code=0, **kwargs):
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, **kwargs
    )
    assert result.returncode == exit_code, (command, result.stdout, result.stderr)
    return result.stdout


@pytest.fixture
def computer(tmp_path, scheduler, monkeypatch):
    """A dotfiles repo with a remote, a key to sign commits, and awkward paths."""
    for fake in scheduler.bin.iterdir():
        fake.unlink()
    awkward = tmp_path / """a b 50% %h $HOME "c" 'd'"""
    state_home, config_dir = awkward / "state", awkward / "config"
    keys = tmp_path / "my keys"
    config_dir.mkdir(parents=True)
    keys.mkdir(mode=0o700)
    git_config = tmp_path / "gitconfig"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("SHALLOW_BACKUP_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("GNUPGHOME", str(keys))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    identity = "Test <test@example.com>"
    run("gpg", "--batch", "--passphrase", "", "--quick-gen-key", identity)
    git_config.write_text(
        "[user]\nname = Test\nemail = test@example.com\n[commit]\ngpgsign = true\n"
    )
    repo, remote = tmp_path / "repo", tmp_path / "remote.git"
    run("git", "init", "-q", "--bare", "-b", "main", str(remote))
    run("git", "clone", "-q", str(remote), str(repo))
    run("git", "-C", str(repo), "checkout", "-q", "-B", "main")
    run("git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init")
    config = config_dir / "shallow-backup.json"

    class Computer:
        log = state_home / "shallow-backup" / "auto-backup.log"
        result = state_home / "shallow-backup" / "last-auto-backup.json"

        def configure(self, interval):
            settings = {"interval": interval, "auto-push-to-remote": True}
            contents = {
                "dotfiles_path": str(repo),
                "dotfiles": {DOTFILE.name: {}},
                "dotfiles-gitignore": [],
                "root-gitignore": [],
                "config_mapping": {},
                "lowest_supported_version": "5.0.0a",
                "auto-backups": settings,
            }
            config.write_text(json.dumps(contents))

        def cli(self, *args, **kwargs):
            return run(sys.executable, "-m", "shallow_backup", *args, **kwargs)

        def wait_for_run(self, after, timeout):
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self.finished() > after:
                    return json.loads(self.result.read_text())
                time.sleep(0.5)
            output = self.log.read_text() if self.log.exists() else "no log"
            pytest.fail(f"The backup didn't run. {output}")

        def finished(self):
            try:
                return json.loads(self.result.read_text())["finished"]
            except (OSError, ValueError):
                return 0

        def pushed(self):
            return run("git", "-C", str(remote), "show", f"main:{DOTFILE.name}")

        def signature(self):
            return run("git", "-C", str(repo), "log", "-1", "--format=%G?").strip()

    yield Computer()
    Computer().cli("--remove-schedule")
    DOTFILE.unlink(missing_ok=True)


def test_scheduled_backups(computer):
    # On schedule
    DOTFILE.write_text("1")
    computer.configure("* * * * *")
    started = time.time()
    output = computer.cli("--update-schedule")
    assert "with systemd" in output
    assert computer.wait_for_run(started, 90)["exit_code"] == 0
    assert computer.pushed() == "1"
    assert computer.signature() in ("G", "U")
    assert "TruffleHog" in computer.log.read_text()

    # Next run, and nothing to change
    computer.configure("30 4 * * *")
    output = computer.cli("--update-schedule")
    output = re.sub(r"\x1b\[\d+m", "", output)
    expected = re.search(r"Next backup: \w+, (.+)", output)[1]
    actual = run("systemctl", "--user", "list-timers", "--no-legend", TIMER)
    assert f"{expected}:00" in actual
    assert "already matches" in computer.cli("--update-schedule")

    # Installing it again after the last run doesn't start a backup
    finished = computer.finished()
    time.sleep(5)
    assert computer.finished() == finished

    # A run that was missed while the timer wasn't active
    DOTFILE.write_text("2")
    run("systemctl", "--user", "stop", TIMER)
    stamp = Path.home() / ".local/share/systemd/timers" / f"stamp-{TIMER}"
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    os.utime(stamp, (two_days_ago, two_days_ago))
    run("systemctl", "--user", "start", TIMER)
    assert computer.wait_for_run(finished, 30)["exit_code"] == 0
    assert computer.pushed() == "2"

    # Through the scheduler, like in the menu
    run_now = "from shallow_backup.auto_backup import run_scheduled_backup as run\n"
    run_now += "raise SystemExit(run())"
    assert "works" in run(sys.executable, "-c", run_now)
    computer.configure("invalid")
    assert "failed" in run(sys.executable, "-c", run_now, exit_code=1)

    computer.cli("--remove-schedule")
    assert TIMER not in run("systemctl", "--user", "list-timers", "--all")
    assert not (Path.home() / ".config/systemd/user" / TIMER).exists()


@pytest.mark.parametrize(
    "text",
    [
        *("0 9 * * *", "*/25 7,19 * * *", "0 9 1,15 * mon", "30 6 31 * sun,sat"),
        *("0 0 13 * fri", "15 */8 2-4 1-6/2 *", "0 0 29 2 *", "0 9 1-31 * mon"),
    ],
)
def test_systemd_agrees_with_next_run(text, scheduler):
    """Every expression, for the next 20 runs."""
    base = datetime(2026, 12, 26, 12, 0)
    runs = set()
    for expression in calendar_expressions(parse_interval(text)):
        output = run(
            *("systemd-analyze", "calendar", "--iterations=20"),
            f"--base-time={base:%Y-%m-%d %H:%M:%S} UTC",
            expression,
            env={**os.environ, "TZ": "UTC"},
        )
        found = re.findall(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", output)
        runs.update(datetime.strptime(date, "%Y-%m-%d %H:%M:%S UTC") for date in found)
    runs.discard(base)
    after = base - timedelta(seconds=1)
    for expected in sorted(runs)[:20]:
        after = parse_interval(text).next_run(after)
        assert after == expected
