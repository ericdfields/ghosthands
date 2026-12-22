"""ghosthands.guest_hygiene — put the Tart guest's desktop back to a known state.

Why this exists (2026-12-21, mac-gui VM): a "open TextEdit and type hello" run
typed into a *restored* document. macOS had autosaved an unsaved TextEdit window,
so every launch of TextEdit reopened ``Untitled — Edited`` with the previous
content still in it; the run's text was appended to that, verification failed, and
the loop typed the same word six times. Measured, not guessed: the guest's
autosave file held ``BBBhellohellohellohellohellohello``. Retrying tasks does not
fix that -- the guest has to be swept first.

The sweep is deliberately small: quit the document apps that restore windows,
delete their *autosaved* documents, and close Safari windows. It never touches a
document that was saved to disk.

Usage::

    python3 -m ghosthands.guest_hygiene            # print the plan (dry run)
    python3 -m ghosthands.guest_hygiene --apply    # actually sweep the guest
    scripts/guest-hygiene.sh --apply               # same, with the tart IP auto-detected
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys

# Apps that reopen "Edited" documents from their autosave directory after a quit
# or a reboot, with the autosave paths to clear ($HOME-relative, expanded in the
# guest).
AUTOSAVE = {
    "TextEdit": [
        "$HOME/Library/Containers/com.apple.TextEdit/Data/Library/Autosave Information/Unsaved TextEdit Document.rtf",
        "$HOME/Library/Containers/com.apple.TextEdit/Data/Library/Autosave Information/Unsaved TextEdit Document.txt",
    ],
}


def _quit_block(apps):
    # Deliberately pkill rather than `osascript ... quit`: an app with an unsaved
    # document answers AppleScript's quit with a "Save changes?" sheet, which
    # blocks the sweep forever (observed: a 90 s ssh timeout, guest still holding
    # the document). SIGTERM discards the sheet, and the autosave file we delete
    # next is exactly what would have reopened.
    lines = ["# 1. Stop the document apps so they stop holding restored windows.",
             "#    SIGTERM first (no save sheet), SIGKILL only if it ignores that.",
             "for app in %s; do" % " ".join(shlex.quote(a) for a in apps),
             '  if pgrep -x "$app" >/dev/null 2>&1; then',
             '    pkill -x "$app" >/dev/null 2>&1 || true',
             "    sleep 1",
             '    pkill -9 -x "$app" >/dev/null 2>&1 || true',
             '    report "stopped $app"',
             "  fi",
             "done"]
    return "\n".join(lines)


def _autosave_block(apps):
    paths = [p for a in apps for p in AUTOSAVE.get(a, [])]
    if not paths:
        return ""
    lines = ["# 2. Drop their autosaved unsaved documents (this is what reopens as",
             "#    'Untitled -- Edited' with yesterday's text still in it)."]
    for path in paths:
        name = path.split("/")[-1]
        lines += ['if [ -e "%s" ]; then' % path,
                  '  rm -f "%s" && report "removed %s"' % (path, name),
                  "fi"]
    return "\n".join(lines)


def _safari_block():
    return "\n".join([
        "# 3. Close lingering Safari windows so a run starts on a known page.",
        'if pgrep -x Safari >/dev/null 2>&1; then',
        "  osascript -e 'tell application \"Safari\" to close every window' >/dev/null 2>&1 || true",
        '  report "closed Safari windows"',
        "fi"])


def _state_block(apps):
    lines = ["# 4. Report the resulting desktop state (an operator wants: stopped).",
             "for app in %s; do" % " ".join(shlex.quote(a) for a in apps),
             '  if pgrep -x "$app" >/dev/null 2>&1; then',
             '    report "$app STILL RUNNING"',
             "  else",
             '    report "$app stopped"',
             "  fi",
             "done"]
    return "\n".join(lines)


def build_script(apps=("TextEdit",), close_safari=True) -> str:
    """The remote sweep script for the given apps."""
    apps = tuple(apps)
    parts = ['set -u', "report() { printf 'hygiene: %s\\n' \"$1\"; }",
             _quit_block(apps), _autosave_block(apps)]
    if close_safari:
        parts.append(_safari_block())
    parts.append(_state_block(apps))
    return "\n\n".join(p for p in parts if p) + "\n"


def guest_target(user=None, host=None) -> str:
    return "%s@%s" % (user or os.environ.get("GH_GUEST_SSH_USER", "admin"),
                      host or os.environ.get("GH_GUEST_SSH_HOST", "192.168.64.3"))


def _ssh_prefix(user=None, host=None):
    return ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10", guest_target(user, host)]


def run(script=None, *, apply=False, user=None, host=None, timeout=45.0,
        runner=None, passthrough=True):
    """Run the sweep in the guest.

    apply=False (default) only reports what would happen -- no guest is touched.
    The script goes over stdin (``ssh ... sh -s``) by default: quoting a multi-line
    script through the guest's zsh is how ``osascript -e`` blocks get mangled.
    ``runner``/``passthrough`` exist for tests.
    """
    script = script or build_script()
    runner = runner or subprocess.run
    if not apply:
        return {"applied": False, "target": guest_target(user, host), "script": script}
    if passthrough:
        cmd = _ssh_prefix(user, host) + ["sh -s"]
        p = runner(cmd, input=script, capture_output=True, text=True, timeout=timeout)
    else:
        cmd = _ssh_prefix(user, host) + ["sh -c " + shlex.quote(script)]
        p = runner(cmd, capture_output=True, text=True, timeout=timeout)
    return {"applied": True, "target": guest_target(user, host),
            "returncode": p.returncode,
            "stdout": (p.stdout or "").strip(),
            "stderr": (p.stderr or "").strip()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sweep restored desktop state in the Tart guest.")
    ap.add_argument("--apply", action="store_true", help="actually change the guest (default: dry run)")
    ap.add_argument("--host")
    ap.add_argument("--user")
    ap.add_argument("--no-safari", action="store_true", help="leave Safari windows alone")
    a = ap.parse_args(argv)
    res = run(build_script(close_safari=not a.no_safari), apply=a.apply, user=a.user, host=a.host)
    if not a.apply:
        print("dry run against %s -- pass --apply to sweep. Script:\n" % res["target"])
        print(res["script"])
        return 0
    print("swept %s (exit %d)" % (res["target"], res["returncode"]))
    if res["stdout"]:
        print(res["stdout"])
    if res["stderr"]:
        print("stderr:", res["stderr"], file=sys.stderr)
    return 0 if res["returncode"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
