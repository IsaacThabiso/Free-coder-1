"""Keep the router up without a human doing it.

Every agent call goes through the router, so a router that is not running turns
every command into an instant failure. That happened repeatedly: the process
died with a terminal session and the next build aborted in four seconds with
"router unreachable - start it with router.cmd".

Nothing about that needed a person. This starts the router on demand, waits for
it to answer, and gets out of the way.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 4000
BOOT_TIMEOUT = 90          # generous: this machine is slow to start anything


def health(port: int = DEFAULT_PORT, timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % port,
                                    timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def is_up(port: int = DEFAULT_PORT) -> bool:
    return health(port) is not None


def start(port: int = DEFAULT_PORT, slots: int = 2) -> subprocess.Popen | None:
    """Spawn the router detached, so it outlives the command that started it.

    On Windows that needs DETACHED_PROCESS plus a new process group, otherwise
    the router dies with its parent - which is exactly how it kept disappearing
    between sessions.
    """
    pkg_root = Path(__file__).resolve().parent.parent
    cmd = [sys.executable, "-m", "freerouter.cli", "serve", str(port), str(slots)]

    kwargs = {"cwd": str(pkg_root), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP |
                                   getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        kwargs["start_new_session"] = True

    try:
        return subprocess.Popen(cmd, **kwargs)
    except Exception:
        return None


def ensure(port: int = DEFAULT_PORT, slots: int = 2, quiet: bool = False) -> bool:
    """Guarantee a reachable router. Returns True when one is answering."""
    if is_up(port):
        return True
    if not quiet:
        print("  router not running - starting it", flush=True)
    if start(port, slots) is None:
        if not quiet:
            print("  could not spawn the router")
        return False

    deadline = time.time() + BOOT_TIMEOUT
    while time.time() < deadline:
        if is_up(port):
            if not quiet:
                h = health(port) or {}
                print("  router up (tier %s, %d lanes)"
                      % (h.get("tier", "?"), len(h.get("lanes", []))), flush=True)
            return True
        time.sleep(2)
    if not quiet:
        print("  router did not come up within %ds" % BOOT_TIMEOUT)
    return False
