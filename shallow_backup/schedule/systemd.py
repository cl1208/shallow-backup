"""
Schedules backups on Linux, with a systemd user service and timer. A backup that was missed
because the computer was asleep or off runs once, as soon as the timer is active again.
"""

import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from ..messages import Messages
from .interval import WEEKDAYS, Interval, Values, parse_interval
from .job import SCHEDULE_VARIABLE, AutoBackupError, Job

NAME = "shallow-backup"

SERVICE = """\
# Written by shallow-backup --update-schedule
[Unit]
Description=Automatic backup with shallow-backup

[Service]
Type=oneshot
ExecStart={command}
{environment}
StandardOutput=append:{log}
StandardError=append:{log}
"""
TIMER = """\
# Written by shallow-backup --update-schedule
[Unit]
Description=Automatic backups with shallow-backup

[Timer]
{calendar}
Persistent=true
AccuracySec=1s

[Install]
WantedBy=timers.target
"""


def calendar_expressions(interval: Interval) -> list[str]:
    """
    Translate an interval to OnCalendar. Days and weekdays get separate expressions, because
    systemd needs both of them to match if they're in the same one.
    """

    def values(numbers: Values) -> str:
        return "*" if numbers is None else ",".join(map(str, numbers))

    month = values(interval.months)
    time = f"{values(interval.hours)}:{values(interval.minutes)}:00"
    expressions = []
    if interval.days is not None or interval.weekdays is None:
        expressions.append(f"*-{month}-{values(interval.days)} {time}")
    if interval.weekdays is not None:
        weekdays = ",".join(WEEKDAYS[day].capitalize() for day in interval.weekdays)
        expressions.append(f"{weekdays} *-{month}-* {time}")
    return expressions


def quote(text: str) -> str:
    """Quote an item in a unit file. % would start a specifier."""
    text = text.replace("\\", r"\\").replace('"', r"\"").replace("%", "%%")
    return f'"{text}"'


def unit_files(job: Job) -> dict[str, str]:
    environment = {**job.environment, SCHEDULE_VARIABLE: job.interval}
    program, *arguments = job.command
    service = SERVICE.format(
        # The : keeps systemd from replacing variables like $HOME in the command
        command=" ".join([quote(f":{program}"), *map(quote, arguments)]),
        environment="\n".join(
            f"Environment={quote(f'{name}={value}')}"
            for name, value in environment.items()
        ),
        log=str(job.log).replace("%", "%%"),
    )
    timer = TIMER.format(
        calendar="\n".join(
            f"OnCalendar={expression}"
            for expression in calendar_expressions(parse_interval(job.interval))
        )
    )
    return {f"{NAME}.service": service, f"{NAME}.timer": timer}


class SystemdScheduler:
    name = "systemd"

    def run(self, *command: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                command, capture_output=True, text=True, errors="replace", check=False
            )
        except OSError as err:
            raise self.error(err) from err

    def systemctl(self, *args: str) -> str:
        result = self.run("systemctl", "--user", *args)
        if result.returncode != 0:
            raise self.error((result.stderr or result.stdout).strip())
        return result.stdout

    def error(self, reason) -> AutoBackupError:
        return AutoBackupError(
            Messages.SCHEDULER_FAILED.format(scheduler=self.name, error=reason)
        )

    def directory(self) -> Path:
        """
        Where systemd looks for the user's units. It may not know the shell's
        $XDG_CONFIG_HOME, so that's only used if systemd says that it does.
        """
        default = Path.home() / ".config"
        config_home = os.environ.get("XDG_CONFIG_HOME")
        if config_home and Path(config_home) != default:
            directory = Path(config_home, "systemd", "user")
            result = self.run(
                "systemctl", "--user", "show", "--property=UnitPath", "--value"
            )
            if str(directory) in result.stdout.split():
                return directory
        return default / "systemd" / "user"

    def read_files(self) -> dict[str, str]:
        """The unit files that exist."""
        files = {}
        for name in (f"{NAME}.service", f"{NAME}.timer"):
            try:
                files[name] = (self.directory() / name).read_text()
            except (OSError, ValueError):
                pass
        return files

    def is_active(self) -> bool:
        return all(
            self.run(
                "systemctl", "--user", check, "--quiet", f"{NAME}.timer"
            ).returncode
            == 0
            for check in ("is-active", "is-enabled")
        )

    def write_files(self, files: dict[str, str]) -> None:
        directory = self.directory()
        directory.mkdir(parents=True, exist_ok=True)
        for name, contents in files.items():
            new = directory / f"{name}.new"
            new.write_text(contents)
            new.replace(directory / name)
        self.systemctl("daemon-reload")

    def start_timer(self) -> None:
        self.systemctl("enable", "--quiet", f"{NAME}.timer")
        self.systemctl("start", f"{NAME}.timer")
        if not self.is_active():
            raise self.error(f"{NAME}.timer isn't active.")

    def stop_timer(self) -> None:
        self.systemctl("disable", "--quiet", "--now", f"{NAME}.timer")
        # Forget the last run. Otherwise, a backup can start as soon as it's turned on again,
        # as if it had been missed. Older versions of systemd can't do this.
        self.run("systemctl", "--user", "clean", "--what=state", f"{NAME}.timer")

    # The interface in job.py

    def check(self, job: Job) -> None:
        if any("\n" in text for text in (*job.command, str(job.log))):
            raise self.error("There's a line break in a path.")
        unit_files(job)
        result = self.run("systemctl", "--user", "show-environment")
        if result.returncode != 0:
            raise AutoBackupError(
                Messages.SYSTEMD_NOT_WORKING.format(error=result.stderr.strip())
            )

    def install(self, job: Job) -> None:
        self.check(job)
        old = self.read_files()
        was_active = self.is_active()
        try:
            # systemd doesn't create the directory
            job.log.parent.mkdir(parents=True, exist_ok=True)
            if f"{NAME}.timer" in old:
                self.stop_timer()
            self.write_files(unit_files(job))
            self.start_timer()
        except BaseException as err:
            self.uninstall()
            if old:
                self.write_files(old)
                if was_active:
                    self.start_timer()
            if isinstance(err, OSError):
                raise self.error(err) from err
            raise

    def uninstall(self) -> None:
        files = self.read_files()
        if f"{NAME}.timer" in files:
            self.stop_timer()
        try:
            for name in files:
                (self.directory() / name).unlink(missing_ok=True)
        except OSError as err:
            raise self.error(err) from err
        if files:
            self.systemctl("daemon-reload")

    def is_installed(self, job: Job | None = None) -> bool:
        files = self.read_files()
        if len(files) != 2 or (job and files != unit_files(job)):
            return False
        return self.is_active()

    def has_leftovers(self) -> bool:
        return bool(self.read_files())

    def installed_interval(self) -> str | None:
        if not self.is_installed():
            return None
        service = self.read_files().get(f"{NAME}.service", "")
        match = re.search(
            rf'^Environment="{SCHEDULE_VARIABLE}=(.+)"$', service, re.MULTILINE
        )
        return match and match[1]

    def next_run(self) -> datetime | None:
        interval = self.installed_interval()
        return parse_interval(interval).next_run(datetime.now()) if interval else None

    def run_now(self) -> None:
        # Waits until it ends. Also fails if the backup does, which its result says better.
        self.run("systemctl", "--user", "start", f"{NAME}.service")

    def note(self) -> str | None:
        user = str(os.getuid())
        result = self.run("loginctl", "show-user", user, "--property=Linger", "--value")
        return Messages.LINGER_NOTE if result.stdout.strip() == "no" else None
