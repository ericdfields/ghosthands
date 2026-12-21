"""ghosthands.guest_reader — read the Tart guest's Safari tab as an element table.

The Jev planner needs a structured DOM element table, but over VNC the host
only gets pixels. This reader runs the same SNAPSHOT_JS as dom_reader inside
the guest (over SSH + osascript) and builds the same Screen objects, so
JevPlanner works unchanged against the VM guest.

Requires in the guest: Safari > Develop > Allow JavaScript from Apple Events
(``defaults write com.apple.Safari AllowJavaScriptFromAppleEvents -bool true``).

Implementation note: the AppleScript is staged as files in the guest and run
with ``osascript /path/to.scpt``. Passing the script via ``osascript -e``
through ssh breaks because the guest's zsh interprets the parentheses.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import time

from .config import Config
from .dom_reader import SNAPSHOT_JS, Screen, SafariReaderError

_GUEST_JS_PATH = "/tmp/gh_snapshot.js"
_GUEST_DO_JS_SCPT = "/tmp/gh_do_js.scpt"
_GUEST_NAV_SCPT = "/tmp/gh_nav.scpt"
_js_present = False


def _guest() -> str:
    return "%s@%s" % (Config.guest_ssh_user, Config.guest_ssh_host)


def _ssh(*args: str, timeout: float = 30.0) -> str:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
           "-o", "ConnectTimeout=10", _guest(), *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise SafariReaderError("guest ssh failed: %s" % (p.stderr.strip() or p.stdout.strip()))
    return p.stdout.strip()


def _scp_to_guest(local: str, remote: str) -> None:
    p = subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                        "-o", "ConnectTimeout=10", local, "%s:%s" % (_guest(), remote)],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise SafariReaderError("guest scp failed: %s" % (p.stderr.strip() or p.stdout.strip()))


def _stage(text: str, remote: str) -> None:
    """Copy `text` to `remote` in the guest through a private host temp file."""
    fd, local = tempfile.mkstemp(prefix="gh_guest_")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        _scp_to_guest(local, remote)
    finally:
        os.unlink(local)


def _ensure_staged() -> None:
    """Stage the snapshot JS + driver AppleScript in the guest once per process."""
    global _js_present
    if _js_present:
        return
    _stage(SNAPSHOT_JS, _GUEST_JS_PATH)
    _stage("tell application \"Safari\" to do JavaScript "
           "(read POSIX file \"%s\") in current tab of front window\n" % _GUEST_JS_PATH,
           _GUEST_DO_JS_SCPT)
    _js_present = True


def open_url(url: str) -> None:
    """Open `url` in the guest's Safari (launching it if needed) with `open -a Safari`.

    This replaces typing into Spotlight and the address bar over VNC, which needs Command chords
    that Tart's VNC server does not deliver. ssh joins its arguments into one remote shell
    command, so the URL is shell-quoted; the remote shell sees it as a single argument."""
    _ssh("open", "-a", "Safari", shlex.quote(url), timeout=20.0)


class GuestSafariReader:
    """Reads the guest's front Safari tab through SSH + AppleScript JS bridge."""

    def __init__(self) -> None:
        _ensure_staged()

    def _do_js(self, timeout: float = 25.0) -> str:
        out = _ssh("osascript", _GUEST_DO_JS_SCPT, timeout=timeout)
        if "execution error" in out or "not allowed" in out.lower():
            raise SafariReaderError(out)
        return out

    def snapshot(self) -> Screen:
        try:
            data = json.loads(self._do_js())
        except (json.JSONDecodeError, TypeError):
            time.sleep(0.4)
            try:
                data = json.loads(self._do_js())
            except (json.JSONDecodeError, TypeError) as e:
                raise SafariReaderError("guest Safari returned non-JSON: %s" % e)
        vp = data.get("viewport") or {}
        if vp.get("sw") and vp.get("sh"):
            size = (int(vp["sw"]), int(vp["sh"]))
        else:
            size = (1920, 1080)  # Tart guest framebuffer
        return Screen.from_json(data, size)

    def navigate(self, url: str) -> None:
        lit = "\"" + url.replace("\\", "\\\\").replace("\"", "\\\"") + "\""
        _stage("tell application \"Safari\" to set URL of current tab of front window to "
               + lit + "\n", _GUEST_NAV_SCPT)
        _ssh("osascript", _GUEST_NAV_SCPT, timeout=20.0)
