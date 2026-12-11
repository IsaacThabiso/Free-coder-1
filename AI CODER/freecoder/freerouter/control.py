"""Run control for long unattended sessions: stop, pause, status, keep-awake.

A 20-hour run needs three things a short one does not:

  * a way to stop it that is not "kill the window" - killing mid-edit can leave
    a dirty tree, and the point of unattended running is that you are not there
    to clean up
  * the machine staying awake, since a laptop that suspends at hour 3 ends the
    run silently
  * somewhere to look that answers "what is it doing" without reading a log

Stop and pause are sentinel FILES, not signals. A file works across processes,
survives the terminal closing, and can be set from anywhere - Explorer, another
shell, a script. Signals cannot do any of that on Windows.

IMPORTANT AND UNAVOIDABLE: none of this runs on a powered-off computer. Nothing
can. "Unattended" here means you are away, the screen is off, or you are logged
out - not that the machine is off.
"""
from __future__ import annotations

import ctypes
import json
import os
import time
from pathlib import Path

STOP_FILE = "STOP"
PAUSE_FILE = "PAUSE"
STATUS_FILE = "status.json"


def control_dir(repo) -> Path:
    d = Path(repo) / ".freecoder"
    d.mkdir(exist_ok=True)
    return d


# ------------------------------------------------------------------ stop/pause
def request_stop(repo) -> Path:
    p = control_dir(repo) / STOP_FILE
    p.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return p


def request_pause(repo) -> Path:
    p = control_dir(repo) / PAUSE_FILE
    p.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return p


def clear_controls(repo) -> None:
    for name in (STOP_FILE, PAUSE_FILE):
        try:
            (control_dir(repo) / name).unlink()
        except OSError:
            pass


def stop_requested(repo) -> bool:
    return (control_dir(repo) / STOP_FILE).exists()


def paused(repo) -> bool:
    return (control_dir(repo) / PAUSE_FILE).exists()


def wait_while_paused(repo, poll: int = 5) -> bool:
    """Block while PAUSE exists. Returns False if STOP appears while waiting."""
    announced = False
    while paused(repo):
        if stop_requested(repo):
            return False
        if not announced:
            print("  PAUSED - delete .freecoder/PAUSE to continue, "
                  "or create .freecoder/STOP to end the run", flush=True)
            announced = True
        time.sleep(poll)
    if announced:
        print("  resumed", flush=True)
    return True


# ---------------------------------------------------------------------- status
def write_status(repo, **fields) -> None:
    """A single file answering 'what is it doing right now'."""
    fields["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    fields["pid"] = os.getpid()
    try:
        (control_dir(repo) / STATUS_FILE).write_text(
            json.dumps(fields, indent=1), encoding="utf-8")
    except OSError:
        pass


def read_status(repo) -> dict | None:
    p = control_dir(repo) / STATUS_FILE
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


# ------------------------------------------------------------------ keep awake
# Windows power flags. Without ES_CONTINUOUS the request applies to one call
# only; without ES_SYSTEM_REQUIRED the machine still suspends.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


class KeepAwake:
    """Stop the machine sleeping for the duration of a run.

    Deliberately does NOT request ES_DISPLAY_REQUIRED - there is no reason to
    hold the screen on for 20 hours, and doing so wastes power and burns the
    panel. The display sleeps; the system does not.

    Used as a context manager so the request is always released, including on
    an exception. Leaving it set would keep the machine awake indefinitely.
    """

    def __init__(self, enabled: bool = True):
        self.enabled = enabled and os.name == "nt"
        self.active = False

    def __enter__(self):
        if not self.enabled:
            return self
        try:
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
            ok = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            if not ok:  # away mode is refused on some editions; retry without
                ok = ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self.active = bool(ok)
        except Exception:
            self.active = False
        return self

    def __exit__(self, *exc):
        if self.active:
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            except Exception:
                pass
            self.active = False
        return False


# ----------------------------------------------------------------- notification
def notify(title: str, message: str) -> bool:
    """Best-effort desktop notification. Never raises, never blocks a run."""
    if os.name != "nt":
        return False
    try:
        import subprocess
        ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
              " ContentType=WindowsRuntime] > $null; "
              "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(0);"
              "$x=$t.GetElementsByTagName('text');"
              "$x.Item(0).AppendChild($t.CreateTextNode('%s')) > $null;"
              "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier"
              "('FreeCoder').Show([Windows.UI.Notifications.ToastNotification]::new($t))"
              % message.replace("'", "").replace("\n", " ")[:180])
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=25)
        return True
    except Exception:
        return False
