"""Helpers for the tests that run in a network namespace (`SOUPBIN_NETNS=1`, with `sudo -n`).

`ip netns exec` changes only the network namespace: the processes in there share the host's PID
namespace. So a test stops what it started by the PIDs `ip netns pids` lists, never by name.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from tools.mock_titan.control import ControlClient

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = str(ROOT / "scripts" / "exch_netns.sh")
NETNS = os.environ.get("SOUPBIN_NETNS") == "1"
SKIP_REASON = "needs SOUPBIN_NETNS=1 and sudo -n"


def sudo(*cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sudo", "-n", *cmd], check=check, capture_output=True, text=True)


def link_exists(name: str) -> bool:
    return sudo("ip", "link", "show", name, check=False).returncode == 0


def in_ns(ns: str, *cmd: str) -> list[str]:
    """`cmd` as root inside `ns`, as Popen takes it. Python runs from the repo, writing no
    bytecode: root-owned caches would be left in the tree."""
    return ["sudo", "-n", "ip", "netns", "exec", ns, "env", f"PYTHONPATH={ROOT}",
            "PYTHONDONTWRITEBYTECODE=1", *cmd]  # fmt: skip


def python_in_ns(ns: str, *args: str) -> list[str]:
    return in_ns(ns, sys.executable, *args)


def stop_all_in(ns: str) -> None:
    """SIGTERM to everything running in `ns`, and nothing else."""
    pids = sudo("ip", "netns", "pids", ns, check=False).stdout.split()
    if pids:
        sudo("kill", *pids, check=False)


def tear_down(ns: str, timeout: float = 5.0) -> None:
    """Stop what runs in `ns`, wait for it to go, and delete the namespace."""
    stop_all_in(ns)
    deadline = time.monotonic() + timeout
    while sudo("ip", "netns", "pids", ns, check=False).stdout.strip():
        if time.monotonic() > deadline:
            break  # then down refuses, and the test's own check reports the namespace left
        time.sleep(0.05)
    sudo(SCRIPT, "down", "--ns", ns, check=False)


@dataclass
class RunningExchange:
    """The daemon in a namespace of its own, cabled through a TAP in there."""

    ns: str
    tap: str
    path: str  # the control channel's socket
    proc: subprocess.Popen[str]

    def control(self) -> ControlClient:
        return ControlClient(self.path)


@contextmanager
def running_exchange(
    tmp_path: Path, *serve_args: str, timeout: float = 5.0
) -> Iterator[RunningExchange]:
    """A daemon started with `--tap`, `--capture` and `serve_args`, stopped on exit.

    The namespace and the TAP are named after this process and the control socket is in
    `tmp_path`, so nothing is shared with an exchange already running on the machine. Only what
    this call made is removed: `up` fails, and nothing is torn down, if the name is taken."""
    tag = f"{os.getpid()}"
    ns, tap = f"exch-n{tag}", f"sbtn{tag}"
    path = str(tmp_path / "exch.sock")
    sudo(SCRIPT, "up", tap, "--tap", "--ns", ns)
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            python_in_ns(ns, "-m", "tools.mock_titan", "serve", "--control", path, "--tap", tap,
                         "--capture", tap, *serve_args),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        deadline = time.monotonic() + timeout
        while not os.path.exists(path) and proc.poll() is None:
            if time.monotonic() > deadline:
                raise TimeoutError("the daemon made no control socket")
            time.sleep(0.02)
        if proc.poll() is not None:
            raise RuntimeError(proc.stdout.read() if proc.stdout else "the daemon exited")
        yield RunningExchange(ns, tap, path, proc)
    finally:
        tear_down(ns)
        if proc is not None:
            proc.wait(timeout)
    if ns in sudo("ip", "netns", "list").stdout.split():
        raise RuntimeError(f"namespace {ns} is left behind")
