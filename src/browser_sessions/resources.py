"""Memory use per session, from /proc (Linux: containers and the dev shell).

A session is several processes: Xvfb, x11vnc, and Chromium with its zygote,
GPU, network and renderer children. Memory is their PSS (proportional set
size): shared pages are split between the processes sharing them, so adding up
a process tree doesn't count Chromium's shared libraries a dozen times.
"""

from __future__ import annotations

import os
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

PROC = Path("/proc")
HISTORY = 120  # samples: one hour at the 30 s interval
INTERVAL_S = 30


@dataclass
class MemoryStats:
    current: int = 0  # bytes
    processes: int = 0
    history: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=HISTORY))

    def record(self, used: int, processes: int) -> None:
        self.current = used
        self.processes = processes
        self.history.append((time.time(), used))

    @property
    def peak(self) -> int:
        return max((b for _, b in self.history), default=0)


def _parents() -> dict[int, int]:
    """pid -> parent pid, for every process we can see."""
    parents = {}
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # The command name is in parentheses and may contain spaces: split after it.
        fields = stat[stat.rfind(")") + 2 :].split()
        parents[int(entry.name)] = int(fields[1])
    return parents


def tree(roots: Iterable[int]) -> set[int]:
    """The roots and all their descendants."""
    children: dict[int, list[int]] = {}
    for pid, ppid in _parents().items():
        children.setdefault(ppid, []).append(pid)
    found, todo = set(), [p for p in roots if p]
    while todo:
        pid = todo.pop()
        if pid in found:
            continue
        found.add(pid)
        todo.extend(children.get(pid, ()))
    return found


def find_by_cmdline(fragment: str) -> list[int]:
    """Processes whose command line contains `fragment` (e.g. a profile directory)."""
    needle = fragment.encode()
    pids = []
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if needle in (entry / "cmdline").read_bytes():
                pids.append(int(entry.name))
        except OSError:
            continue
    return pids


def memory_of(pid: int) -> int:
    """PSS of one process in bytes, falling back to RSS; 0 if it is gone."""
    try:
        for line in (PROC / str(pid) / "smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    try:
        for line in (PROC / str(pid) / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def measure(roots: Iterable[int]) -> tuple[int, int]:
    """Total memory in bytes and number of processes of the trees under `roots`."""
    pids = tree(roots)
    return sum(memory_of(p) for p in pids), len(pids)


def own_memory() -> int:
    """This service's own process (Python, without the browsers)."""
    return memory_of(os.getpid())


def available() -> bool:
    return (PROC / "self" / "stat").exists()


def human(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    return f"{n / (1 << 20):.0f} MB"
