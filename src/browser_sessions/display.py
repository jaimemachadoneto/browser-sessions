"""One virtual screen per session: Xvfb for Chromium to draw on, x11vnc so the
admin UI can show it. Both listen only where nothing outside the process can
reach: Xvfb on its unix socket, x11vnc on loopback (inside a pod or container
that is the pod or container itself)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

WIDTH, HEIGHT = 1440, 900
# Display :N gets VNC port 5900 + N % 100, clear of X11's own 6000+N range.
VNC_BASE_PORT = 5900

# Variables that point programs at a real desktop session. Left in, x11vnc refuses
# to run under Wayland and Chromium may open on the host desktop instead of Xvfb.
HOST_DISPLAY_VARS = ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "XAUTHORITY", "DISPLAY")
# A library path of the host can hold libraries for a different glibc than the browser
# uses, for example in a NixOS profile. Then Chromium does not start.
HOST_ONLY_VARS = (*HOST_DISPLAY_VARS, "LD_LIBRARY_PATH")


def display_env(display: str) -> dict[str, str]:
    # The browser runs pages from other sites: it must not hold the secrets of the
    # service (BWS_MASTER_KEY and the others).
    env = {
        k: v for k, v in os.environ.items() if k not in HOST_ONLY_VARS and not k.startswith("BWS_")
    }
    env["DISPLAY"] = display
    return env


class VirtualDisplay:
    def __init__(self, number: int) -> None:
        self.number = number
        self._procs: list[asyncio.subprocess.Process] = []

    @property
    def name(self) -> str:
        return f":{self.number}"

    @property
    def vnc_port(self) -> int:
        return VNC_BASE_PORT + self.number % 100

    async def start(self) -> None:
        for tool in ("Xvfb", "x11vnc"):
            if shutil.which(tool) is None:
                raise RuntimeError(f"{tool} is not installed")
        xvfb = await asyncio.create_subprocess_exec(
            "Xvfb",
            self.name,
            "-screen", "0", f"{WIDTH}x{HEIGHT}x24",
            "-nolisten", "tcp",
            "-nolisten", "local",  # no abstract socket: shared network namespaces could reach it
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        self._procs.append(xvfb)
        socket = Path(f"/tmp/.X11-unix/X{self.number}")  # noqa: S108 - X11's fixed location
        for _ in range(100):
            if socket.exists():  # noqa: ASYNC240 - one stat, polled briefly at startup
                break
            if xvfb.returncode is not None:
                raise RuntimeError(f"Xvfb {self.name} exited with {xvfb.returncode}")
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError(f"Xvfb {self.name} did not start")

        vnc = await asyncio.create_subprocess_exec(
            "x11vnc",
            "-display", self.name,
            "-rfbport", str(self.vnc_port),
            "-localhost",
            "-forever",
            "-shared",
            "-nopw",  # loopback only; the admin UI is the access control
            "-quiet",
            "-noncache",  # its client-side cache makes the screen 2-3x taller in the viewer
            env=display_env(self.name),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        self._procs.append(vnc)
        await asyncio.sleep(0.5)
        if vnc.returncode is not None:
            raise RuntimeError(f"x11vnc for {self.name} exited with {vnc.returncode}")
        log.info("display %s up (vnc 127.0.0.1:%d)", self.name, self.vnc_port)

    @property
    def pids(self) -> list[int]:
        return [p.pid for p in self._procs if p.returncode is None]

    @property
    def alive(self) -> bool:
        return bool(self._procs) and all(p.returncode is None for p in self._procs)

    async def stop(self) -> None:
        for proc in reversed(self._procs):
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        self._procs.clear()

    async def paste_text(self, text: str) -> None:
        """Paste into whatever has keyboard focus on this screen (a field, the address
        bar): put the text on this screen's clipboard, press Ctrl+V, then clear it.
        Typing it key by key instead drops accented characters on Xvfb."""
        for tool in ("xclip", "xdotool"):
            if shutil.which(tool) is None:
                raise RuntimeError(f"{tool} is not installed")
        env = display_env(self.name)
        # -quiet keeps xclip in the foreground serving the clipboard until we stop it;
        # the text arrives on stdin, never in argv where `ps` would show it.
        clip = await asyncio.create_subprocess_exec(
            "xclip", "-selection", "clipboard", "-quiet",
            env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        try:
            assert clip.stdin is not None
            clip.stdin.write(text.encode())
            await clip.stdin.drain()
            clip.stdin.close()
            await asyncio.sleep(0.2)
            key = await asyncio.create_subprocess_exec(
                "xdotool", "key", "--clearmodifiers", "ctrl+v", env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            _, err = await key.communicate()
            if key.returncode != 0:
                raise RuntimeError(f"xdotool failed: {err.decode(errors='replace')[:200]}")
            await asyncio.sleep(0.5)  # let the app fetch the clipboard
        finally:
            # Stopping xclip empties the clipboard, so a password doesn't linger there.
            if clip.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    clip.terminate()
                await clip.wait()
