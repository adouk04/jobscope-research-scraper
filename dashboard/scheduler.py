"""
Windows Task Scheduler wrapper for the JobScope scraper.

Exposes a small API used by the Flask dashboard:
    get_schedule()   -> dict | None
    set_schedule(...) -> dict
    delete_schedule() -> bool
    run_now()        -> bool

All task operations shell out to `schtasks.exe`. Creation uses an XML payload
so WakeToRun can be enabled (the CLI flag set doesn't cover that).

The task runs the user's local run_scraper.bat under the current user's
interactive token — no admin rights needed, no UAC prompt.
"""

from __future__ import annotations

import getpass
import os
import platform
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

TASK_NAME = "JobScope Scraper"

# Path to the batch file that activates venv and runs the scraper.
# Resolved relative to the project root (two levels up from this file).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
BATCH_PATH = str(_PROJECT_ROOT / "run_scraper.bat")

# schtasks uses these three-letter day codes in XML output; we map them
# to/from our API's full-word form.
DAY_CODES = {
    "MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday",
    "THU": "Thursday", "FRI": "Friday", "SAT": "Saturday", "SUN": "Sunday",
}
DAY_CODE_BY_NAME = {v: k for k, v in DAY_CODES.items()}


# ---------------------------------------------------------------------------
# Shell helpers
# ---------------------------------------------------------------------------

def _is_windows() -> bool:
    return platform.system() == "Windows"


def _run(args: list[str]) -> tuple[int, str, str]:
    """Run a subprocess; returns (returncode, stdout, stderr)."""
    proc = subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# XML builder
# ---------------------------------------------------------------------------

def _build_task_xml(
    day_of_week: str,
    time_str: str,
    weeks_interval: int,
    enabled: bool,
) -> str:
    """
    Return the XML payload for `schtasks /Create /XML`.

    day_of_week    : one of "Monday"…"Sunday"
    time_str       : "HH:MM" (24-hour)
    weeks_interval : 1=weekly, 2=every 2 weeks, 4=monthly-ish
    enabled        : whether the trigger is active
    """
    hh, mm = time_str.split(":")
    start_boundary = f"2026-01-01T{hh}:{mm}:00"
    enabled_xml = "true" if enabled else "false"

    # Principal: run as the current interactive user, no elevation needed
    user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Pakistan JobScope scraper — scheduled run</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start_boundary}</StartBoundary>
      <Enabled>{enabled_xml}</Enabled>
      <ScheduleByWeek>
        <DaysOfWeek>
          <{day_of_week}/>
        </DaysOfWeek>
        <WeeksInterval>{weeks_interval}</WeeksInterval>
      </ScheduleByWeek>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <WakeToRun>true</WakeToRun>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <ExecutionTimeLimit>PT16H</ExecutionTimeLimit>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <Enabled>{enabled_xml}</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{BATCH_PATH}</Command>
      <WorkingDirectory>{_PROJECT_ROOT}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


# ---------------------------------------------------------------------------
# Query parser
# ---------------------------------------------------------------------------

def _parse_query_list(output: str) -> dict:
    """
    Parse `schtasks /Query /FO LIST /V` output into a dict.
    Keys are lowercased and spaces are collapsed.
    """
    info: dict = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key and value and key not in info:
            info[key] = value
    return info


def _parse_xml_dump(xml: str) -> dict:
    """
    Pull schedule fields out of `schtasks /Query /XML` output.
    We only need: day_of_week, time, weeks_interval, enabled.
    """
    # WeeksInterval
    weeks = re.search(r"<WeeksInterval>\s*(\d+)\s*</WeeksInterval>", xml)
    # DaysOfWeek — first non-empty child tag
    day = ""
    days_block = re.search(r"<DaysOfWeek>(.*?)</DaysOfWeek>", xml, re.DOTALL)
    if days_block:
        day_tag = re.search(r"<(\w+)\s*/>", days_block.group(1))
        if day_tag:
            day = day_tag.group(1)
    # StartBoundary — take HH:MM
    time_str = ""
    sb = re.search(r"<StartBoundary>([^<]+)</StartBoundary>", xml)
    if sb:
        m = re.search(r"T(\d{2}):(\d{2})", sb.group(1))
        if m:
            time_str = f"{m.group(1)}:{m.group(2)}"
    # Enabled — the Settings-level one is authoritative
    settings_enabled = re.search(
        r"<Settings>.*?<Enabled>(true|false)</Enabled>.*?</Settings>",
        xml, re.DOTALL,
    )
    enabled = settings_enabled.group(1) == "true" if settings_enabled else True

    return {
        "day_of_week":    day,
        "time":           time_str,
        "weeks_interval": int(weeks.group(1)) if weeks else 1,
        "enabled":        enabled,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_schedule() -> Optional[dict]:
    """
    Return current schedule info, or None if no task exists.

    Shape:
        {
            "exists": True,
            "enabled": True,
            "weeks_interval": 2,
            "day_of_week": "Wednesday",
            "time": "02:00",
            "last_run": "4/17/2026 2:00:00 AM",
            "last_result": 0,
            "next_run": "5/1/2026 2:00:00 AM",
            "status": "Ready",
        }
    """
    if not _is_windows():
        return {"exists": False, "error": "Task Scheduler is only available on Windows."}

    # Human-readable status fields
    rc, out, err = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"])
    if rc != 0:
        # Task does not exist — this is the normal "nothing scheduled yet" case
        return None
    info = _parse_query_list(out)

    # Schedule config fields (from XML)
    rc2, xml_out, _ = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"])
    xml_fields = _parse_xml_dump(xml_out) if rc2 == 0 else {}

    last_result_raw = info.get("last result", "")
    try:
        last_result = int(last_result_raw)
    except (TypeError, ValueError):
        last_result = None

    return {
        "exists":         True,
        "enabled":        xml_fields.get("enabled", True),
        "weeks_interval": xml_fields.get("weeks_interval", 1),
        "day_of_week":    xml_fields.get("day_of_week", ""),
        "time":           xml_fields.get("time", ""),
        "last_run":       info.get("last run time", "N/A"),
        "last_result":    last_result,
        "next_run":       info.get("next run time", "N/A"),
        "status":         info.get("status", ""),
        "batch_path":     BATCH_PATH,
    }


def set_schedule(
    day_of_week: str,
    time_str: str,
    weeks_interval: int = 2,
    enabled: bool = True,
) -> dict:
    """
    Create or replace the scheduled task.

    day_of_week    : one of "Monday"…"Sunday"
    time_str       : "HH:MM" (24-hour, local time)
    weeks_interval : 1, 2, 3 or 4 weeks
    enabled        : whether the task should be active right away
    """
    if not _is_windows():
        raise RuntimeError("Task Scheduler is only available on Windows.")

    if day_of_week not in DAY_CODE_BY_NAME:
        raise ValueError(f"day_of_week must be one of {list(DAY_CODE_BY_NAME)}")
    if not re.match(r"^\d{2}:\d{2}$", time_str):
        raise ValueError("time must be in HH:MM format")
    if weeks_interval not in (1, 2, 3, 4):
        raise ValueError("weeks_interval must be 1, 2, 3 or 4")
    if not Path(BATCH_PATH).exists():
        raise FileNotFoundError(f"run_scraper.bat not found at {BATCH_PATH}")

    xml = _build_task_xml(day_of_week, time_str, weeks_interval, enabled)

    # Write XML as UTF-16 (schtasks requires it for /XML)
    fd, path = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    Path(path).write_text(xml, encoding="utf-16")

    try:
        rc, out, err = _run([
            "schtasks", "/Create", "/XML", path,
            "/TN", TASK_NAME, "/F",
        ])
        if rc != 0:
            raise RuntimeError(
                f"schtasks /Create failed (rc={rc}): {err.strip() or out.strip()}"
            )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    return get_schedule() or {}


def delete_schedule() -> bool:
    """Remove the scheduled task. Returns True if removed, False if it didn't exist."""
    if not _is_windows():
        return False
    rc, _, _ = _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    return rc == 0


def run_now() -> bool:
    """Trigger an immediate run of the task (independent of the schedule)."""
    if not _is_windows():
        return False
    rc, _, err = _run(["schtasks", "/Run", "/TN", TASK_NAME])
    if rc != 0:
        raise RuntimeError(f"schtasks /Run failed: {err.strip()}")
    return True
