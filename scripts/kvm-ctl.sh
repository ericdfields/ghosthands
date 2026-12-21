#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON="/Users/ericbrookfield/.local/share/mise/installs/python/3.11.9/bin/python3"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3)"
fi

EYES_LABEL="com.brkd.ghosthands-eyes"
KVM_LABEL="com.brkd.ghosthands-kvm"
EYES_PLIST_SRC="$REPO_ROOT/launchd/$EYES_LABEL.plist"
KVM_PLIST_SRC="$REPO_ROOT/launchd/$KVM_LABEL.plist"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
EYES_PLIST_DST="$LAUNCH_AGENTS_DIR/$EYES_LABEL.plist"
KVM_PLIST_DST="$LAUNCH_AGENTS_DIR/$KVM_LABEL.plist"
EYES_APP="$HOME/Applications/GhosthandsEyes.app"
EYES_SOCK="$HOME/.config/ghosthands/eyes.sock"
GUI_DOMAIN="gui/$(id -u)"

usage() {
  cat <<'EOF'
Usage: scripts/kvm-ctl.sh <command> [args...]

Commands:
  build                          Build macos/build/GhosthandsEyes.app
  install                        Build & install GhosthandsEyes.app + copy LaunchAgent plists
  start                          Load & start Eyes and KVM LaunchAgents
  stop                           Unload Eyes and KVM LaunchAgents
  restart                        Stop then start both LaunchAgents
  status                         Check LaunchAgents, Eyes socket, KVM /health, and tailscale serve
  request-tcc                    Trigger one-time Screen Recording prompt for GhosthandsEyes.app
  token-add <id> [scopes] [note] Mint a bearer token (default scopes: read,drive)
  token-list                     List configured tokens (no secrets/hashes)
  token-revoke <id>              Revoke a caller token
  serve-on                       Expose /ghosthands via tailscale serve
  serve-off                      Remove /ghosthands from tailscale serve
EOF
}

is_loaded() {
  local label="$1"
  launchctl print "$GUI_DOMAIN/$label" >/dev/null 2>&1
}

cmd_build() {
  "$REPO_ROOT/scripts/build-eyes-app.sh"
}

cmd_install() {
  "$REPO_ROOT/scripts/build-eyes-app.sh" --install
  mkdir -p "$LAUNCH_AGENTS_DIR" "$HOME/Library/Logs"
  cp "$EYES_PLIST_SRC" "$EYES_PLIST_DST"
  cp "$KVM_PLIST_SRC" "$KVM_PLIST_DST"
  chmod 0644 "$EYES_PLIST_DST" "$KVM_PLIST_DST"
  echo "Installed plists:"
  echo "  $EYES_PLIST_DST"
  echo "  $KVM_PLIST_DST"
}

cmd_start() {
  local plist label
  for label in "$EYES_LABEL" "$KVM_LABEL"; do
    plist="$LAUNCH_AGENTS_DIR/$label.plist"
    if [[ ! -f "$plist" ]]; then
      echo "Missing $plist — run '$0 install' first." >&2
      exit 1
    fi
    if is_loaded "$label"; then
      echo "$label already loaded; kickstarting..."
      launchctl kickstart -k "$GUI_DOMAIN/$label"
    else
      echo "Loading $label..."
      launchctl bootstrap "$GUI_DOMAIN" "$plist"
    fi
  done
}

cmd_stop() {
  local label
  for label in "$KVM_LABEL" "$EYES_LABEL"; do
    if is_loaded "$label"; then
      echo "Stopping $label..."
      launchctl bootout "$GUI_DOMAIN/$label" || true
    else
      echo "$label is not loaded."
    fi
  done
}

cmd_restart() {
  cmd_stop
  sleep 1
  cmd_start
}

cmd_status() {
  echo "=== LaunchAgents ==="
  for label in "$EYES_LABEL" "$KVM_LABEL"; do
    if is_loaded "$label"; then
      local state pid
      state="$(launchctl print "$GUI_DOMAIN/$label" 2>/dev/null | awk -F'= ' '/^\tstate = / {print $2; exit}' || true)"
      pid="$(launchctl print "$GUI_DOMAIN/$label" 2>/dev/null | awk -F'= ' '/^\tpid = / {print $2; exit}' || true)"
      echo "  $label: loaded (state=${state:-unknown}, pid=${pid:-none})"
    else
      echo "  $label: not loaded"
    fi
  done

  echo "=== Eyes Socket ($EYES_SOCK) ==="
  if [[ -S "$EYES_SOCK" ]]; then
    "$PYTHON" - "$EYES_SOCK" <<'PY' || true
import json, socket, sys
sock_path = sys.argv[1]
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(3.0)
        s.connect(sock_path)
        s.sendall(b'{"cmd":"ping"}\n')
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        print(" ", data.decode("utf-8", errors="replace").strip())
except Exception as exc:
    print(f"  error: {exc}")
PY
  else
    echo "  socket missing"
  fi

  echo "=== KVM Health (127.0.0.1:4420) ==="
  if command -v curl >/dev/null 2>&1; then
    local health
    if health="$(curl -fsS --max-time 3 http://127.0.0.1:4420/health 2>/dev/null)"; then
      echo "  $health"
    else
      echo "  unreachable"
    fi
  else
    echo "  curl not found"
  fi

  echo "=== Tailscale Serve ==="
  if command -v tailscale >/dev/null 2>&1; then
    tailscale serve status 2>&1 | grep -i -E "ghosthands|erics-mac-studio" || echo "  (no /ghosthands route)"
  else
    echo "  tailscale CLI not found"
  fi
}

cmd_request_tcc() {
  if [[ ! -d "$EYES_APP" ]]; then
    echo "Missing $EYES_APP — run '$0 install' first." >&2
    exit 1
  fi
  echo "Requesting Screen Recording permission for GhosthandsEyes.app via LaunchServices..."
  echo "(Uses 'open -n' so macOS attributes the prompt to GhosthandsEyes.app, not sshd-keygen-wrapper.)"
  open -n "$EYES_APP" --args --request-permission
  cat <<'EOF'

If macOS did not already mark screen_recording=true:
  1. Open System Settings -> Privacy & Security -> Screen & System Audio Recording
     (Shortcut: open "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")
  2. If GhosthandsEyes is not listed, click '+' -> press Cmd+Shift+G -> enter ~/Applications/GhosthandsEyes.app -> Open
  3. Toggle GhosthandsEyes ON
  4. Run: ./scripts/kvm-ctl.sh restart
EOF
}

cmd_token_add() {
  local caller_id="${1:-}"
  local scopes="${2:-read,drive}"
  shift $(( $# >= 2 ? 2 : $# )) || true
  local note="${*:-}"
  if [[ -z "$caller_id" ]]; then
    echo "Usage: $0 token-add <caller_id> [scopes] [note]" >&2
    exit 2
  fi
  PYTHONPATH="$REPO_ROOT" "$PYTHON" - "$caller_id" "$scopes" "$note" <<'PY'
import sys
from ghosthands.kvm_auth import TokenStore

caller_id = sys.argv[1]
scopes = [s.strip() for s in sys.argv[2].split(",") if s.strip()]
note = sys.argv[3]
token = TokenStore().add_token(caller_id, scopes, note=note)
print(f"caller_id: {caller_id}")
print(f"scopes:    {','.join(scopes)}")
print(f"token:     {token}")
print("Save this token now; only its SHA-256 hash is stored.")
PY
}

cmd_token_list() {
  PYTHONPATH="$REPO_ROOT" "$PYTHON" - <<'PY'
import json
from ghosthands.kvm_auth import TokenStore
print(json.dumps(TokenStore().list_tokens(), indent=2))
PY
}

cmd_token_revoke() {
  local caller_id="${1:-}"
  if [[ -z "$caller_id" ]]; then
    echo "Usage: $0 token-revoke <caller_id>" >&2
    exit 2
  fi
  PYTHONPATH="$REPO_ROOT" "$PYTHON" - "$caller_id" <<'PY'
import sys
from ghosthands.kvm_auth import TokenStore
caller_id = sys.argv[1]
ok = TokenStore().revoke(caller_id)
print(f"revoked={ok} caller_id={caller_id}")
sys.exit(0 if ok else 1)
PY
}

cmd_serve_on() {
  tailscale serve --https=443 --bg --set-path /ghosthands http://127.0.0.1:4420/ghosthands
  echo "Exposed at: https://erics-mac-studio.tailc54c7.ts.net/ghosthands/"
}

cmd_serve_off() {
  tailscale serve --https=443 --set-path /ghosthands off
  echo "Removed /ghosthands route from tailscale serve."
}

cmd="${1:-}"
shift || true

case "$cmd" in
  build)        cmd_build "$@" ;;
  install)      cmd_install "$@" ;;
  start)        cmd_start "$@" ;;
  stop)         cmd_stop "$@" ;;
  restart)      cmd_restart "$@" ;;
  status)       cmd_status "$@" ;;
  request-tcc)  cmd_request_tcc "$@" ;;
  token-add)    cmd_token_add "$@" ;;
  token-list)   cmd_token_list "$@" ;;
  token-revoke) cmd_token_revoke "$@" ;;
  serve-on)     cmd_serve_on "$@" ;;
  serve-off)    cmd_serve_off "$@" ;;
  -h|--help|"") usage ;;
  *)
    echo "Unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
