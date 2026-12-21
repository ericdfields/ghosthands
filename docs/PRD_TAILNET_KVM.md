# PRD: Ghosthands Tailnet KVM Service

**Status:** Draft -> Executing  
**Date:** 2026-12-21  
**Host:** `erics-mac-studio.tailc54c7.ts.net` (macOS 27.0, Apple Silicon, Studio Display 2560x1440)  
**Target URL:** `https://erics-mac-studio.tailc54c7.ts.net/ghosthands/`  
**Loopback Bind:** `127.0.0.1:4420` (path-prefixed target: `http://127.0.0.1:4420/ghosthands`, `GH_PREFIX=/ghosthands`)

---

## 1. Problem

The Mac Studio runs functionally headless most of the time, but macOS system prompts, app alerts, and modal dialogs still appear on the physical display and sometimes block workflows. SSH cannot see the screen or hold GUI Screen Recording permissions (processes spawned under SSH inherit `/usr/libexec/sshd-keygen-wrapper`), and software input tools (`cliclick`, `CGEvent`) are blocked from interacting with certain protected dialogs.

A Raspberry Pi Pico (`rp2040`, CircuitPython 10.2.1, UID `E66548545793382D`, masquerading as `Logitech USB Receiver` `0x046D:0xC52B`) is already connected over USB and verified to inject genuine USB-HID mouse and keyboard input at sub-pixel accuracy.

## 2. Goal

Ship a secure, tailnet-only KVM service (**Ghosthands KVM**) that lets Eric (from a phone/laptop browser) and explicitly authorized agents (via REST or MCP):
1. **See** the live Mac Studio screen and on-screen window list remotely.
2. **Drive** the connected Raspberry Pi Pico with normalized `0..1` coordinates, clicks, drags, scrolling, typing, and key chords.
3. **Stay safe** with per-caller bearer tokens, scopes, single-driver lease locking, an emergency kill switch, and append-only audit logging.

## 3. Non-Goals

- Bypassing macOS TCC, password prompts, or security boundaries autonomously. Human review via the web viewer remains the path for sensitive prompts.
- Public internet exposure (Tailnet only, loopback bind behind `tailscale serve`).
- Replacing the Jev/vision autonomous loop in `run.py` (though `run.py` can later talk to KVM).
- Changing `boot.py` firmware or disabling `CIRCUITPY` in this milestone.

## 4. Architecture

```text
Tailnet client (browser / trusted agent / MCP stdio wrapper)
    |
    v  HTTPS (tailscale serve: /ghosthands -> http://127.0.0.1:4420/ghosthands)
ghosthands.kvm_server (Python stdlib ThreadingHTTPServer, 127.0.0.1:4420)
    |-- kvm_auth.py        (per-caller hashed bearer tokens + scopes + LeaseManager)
    |-- kvm_audit.py       (append-only JSONL audit log, secret redaction)
    |-- kvm_pico.py        (mutex-guarded serial owner, USB UID discovery, auto-reconnect)
    |       `--> /dev/cu.usbmodem* -> Raspberry Pi Pico -> real USB HID
    `-- kvm_eyes_client.py (Unix socket client)
            `--> ~/.config/ghosthands/eyes.sock (0600)
                    `--> ~/Applications/GhosthandsEyes.app (signed Aqua LaunchAgent)
                             `--> ScreenCaptureKit / CGWindowListCopyWindowInfo
```

### Why a separate signed `.app` helper (`GhosthandsEyes.app`)
Per `~/.gemini/rules/mac-studio-services.md`, bare scripts and SSH sessions cannot reliably hold macOS TCC grants. `GhosthandsEyes.app` (`com.brkd.ghosthands-eyes`, `LSUIElement = true`, ad-hoc signed with stable identifier) runs in the Aqua GUI session and receives a single one-time **Screen Recording** grant in System Settings.

## 5. Module Contracts (Shared Interfaces)

### 5.1 State & Config Paths (default root: `~/.config/ghosthands`)
- `tokens.json` (`0600`): hashed bearer tokens (`id`, `hash` sha256 hex, `scopes`, `created_at`, `revoked_at`, `note`)
- `eyes.sock` (`0600`): Unix domain socket served by `GhosthandsEyes.app`
- `audit/events.jsonl` (`0600`): append-only JSONL action & security events
- `audit/frames/` (`0700`): optional pre/post action JPEG thumbnails (bounded retention)

### 5.2 `ghosthands/kvm_pico.py`
- `discover_pico_port(target_serial="E66548545793382D", env_port=None) -> str | None`: parses `ioreg` USB serial -> `/dev/cu.usbmodem*` (falls back to `GH_PICO_PORT` or sole matching Logitech `0x046D:0xC52B` device).
- `PicoController(port=None, target_serial="E66548545793382D", timeout=3.0)`:
  - Thread-safe mutex guarding persistent `serial.Serial` connection with auto-reconnect.
  - Methods returning `dict` ack:
    - `status() -> {"connected": bool, "port": str | None, "last_error": str | None, "ping": dict | None}`
    - `ping() -> dict`
    - `move(x: float, y: float) -> dict` (normalized `0..1` clamped, mapped to `0..32767`)
    - `click(button: str = "left", x: float | None = None, y: float | None = None) -> dict`
    - `double_click(x: float | None = None, y: float | None = None) -> dict`
    - `down(button: str = "left") -> dict`
    - `up(button: str = "left") -> dict`
    - `release_all() -> dict` (best-effort release left/right/middle buttons)
    - `scroll(amount: int, steps_per_notch: int | None = None, pace: float | None = None) -> dict`
    - `type_text(text: str) -> dict` (chunks `<= 18` chars per firmware limit)
    - `key(keys: str | list[str]) -> dict` (`"cmd+space"` or `["cmd", "space"]`)
    - `close() -> None`
- `MockPicoController`: same interface, records calls in `.history` for offline tests.

### 5.3 `ghosthands/kvm_auth.py`
- Valid scopes: `"read"`, `"drive"`, `"admin"`.
- `TokenStore(path=None)`:
  - `add_token(caller_id: str, scopes: list[str], note: str = "") -> str` (returns plaintext token once, stores sha256 hash)
  - `verify(token: str) -> dict | None` (constant-time `hmac.compare_digest`, rejects revoked tokens; returns `{"id", "scopes", "note"}`)
  - `revoke(caller_id: str) -> bool`
  - `list_tokens() -> list[dict]` (never exposes hashes or secrets)
- `LeaseManager(default_ttl_s: float = 120.0)`:
  - `acquire(caller_id: str, ttl_s: float | None = None) -> tuple[bool, dict]`
  - `renew(caller_id: str, ttl_s: float | None = None) -> tuple[bool, dict]`
  - `release(caller_id: str, force: bool = False) -> tuple[bool, dict]`
  - `check_owner(caller_id: str) -> tuple[bool, dict]` (auto-expires stale leases; returns `ok=True` if caller owns active lease)
  - `status() -> dict` (`{"holder": str | None, "expires_at": float | None, "remaining_s": float}`)

### 5.4 `ghosthands/kvm_audit.py`
- `AuditLogger(audit_dir=None, max_events: int = 5000)`:
  - `log(caller_id: str, action: str, payload: dict, ok: bool, result: dict | None = None, sensitive: bool = False, frame_bytes: bytes | None = None) -> dict`
  - When `sensitive=True` (or `action == "type"` with `sensitive=True`), redacts `payload["text"]` to `"[REDACTED len=N]"`.
  - `recent(limit: int = 50) -> list[dict]`

### 5.5 `ghosthands/kvm_eyes_client.py`
- Unix socket protocol (newline-delimited JSON request -> newline-delimited JSON response) against `~/.config/ghosthands/eyes.sock`:
  - `{"cmd": "ping"}` -> `{"ok": true, "screen_recording": bool, "version": str, "displays": int}`
  - `{"cmd": "displays"}` -> `{"ok": true, "displays": [{"id": int, "x": float, "y": float, "width": float, "height": float, "scale": float, "main": bool}]}`
  - `{"cmd": "windows"}` -> `{"ok": true, "windows": [{"owner": str, "title": str, "layer": int, "bounds": {"x", "y", "w", "h"}, "on_screen": bool}]}`
  - `{"cmd": "frame", "max_width": int, "format": "jpeg"|"png", "quality": float, "display": int}` -> `{"ok": true, "format": str, "mime": str, "width": int, "height": int, "display_width": float, "display_height": float, "ts": float, "data_b64": str}`
  - Error response: `{"ok": false, "error": str, "code": "no_permission"|"no_display"|"capture_failed"|"bad_request"}`
- `EyesClient(socket_path=None, timeout=5.0)` exposing `ping()`, `displays()`, `windows()`, `capture_frame(...) -> dict` (decodes bytes too). Raises `EyesUnavailableError(code, message)` on socket missing, timeout, or helper error.
- `MockEyesClient`: returns synthetic JPEG/PNG + fake display/window info for offline tests.

### 5.6 HTTP API (`ghosthands/kvm_server.py`)
Base path stripping: if `GH_PREFIX` (e.g. `/ghosthands`) is set, accept requests with or without the prefix (so both `http://127.0.0.1:4420/api/status` and `https://erics-mac-studio.tailc54c7.ts.net/ghosthands/api/status` work seamlessly).

| Method & Path | Scope | Behavior |
|---|---|---|
| `GET /health` | public | `{"ok": true, "service": "ghosthands-kvm"}` |
| `GET /` | public | Serves `ghosthands/kvm_web/index.html` (no secrets embedded) |
| `GET /api/status` | `read` | Pico status, Eyes status, displays, lease, kill switch, recent audit count |
| `GET /api/frame` | `read` | Image bytes (`?max_width=1600&format=jpeg&quality=0.78&display=0`) + headers `X-Display-Width`, `X-Display-Height`, `X-Frame-Width`, `X-Frame-Height`, `X-Frame-Ts`; `503` JSON if Eyes/TCC unavailable |
| `GET /api/windows` | `read` | On-screen window list for detecting alerts/modals |
| `GET /api/audit` | `read` | Recent audit entries (`?limit=50`) |
| `POST /api/lease` | `drive` | Body `{"op": "acquire"|"renew"|"release", "ttl_s": 120, "force": false}` (`force` requires `admin`) |
| `POST /api/action` | `drive` | Body `{"action": "move"|"click"|"double_click"|"down"|"up"|"scroll"|"type"|"key"|"wait", ...}`. Enforces kill switch (`423 Locked`), active lease (`409 Conflict` unless caller owns lease — auto-acquire optional if `auto_lease: true` and unheld), audits every call, optional `capture_after: true` |
| `POST /api/kill` | `admin` | Body `{"engaged": true|false, "reason": "..."}`. When engaged, immediately releases held mouse buttons and blocks all `drive` actions |

Auth header: `Authorization: Bearer <token>`. Return `401` if missing/invalid, `403` if insufficient scope.

### 5.7 Web UI (`ghosthands/kvm_web/index.html`)
- Zero external CDN dependencies, single self-contained HTML file.
- **Strictly `oklch()` colors** (no hex color codes anywhere).
- Works cleanly on desktop and mobile over Tailscale.
- Token stored in `sessionStorage` only (never URL query strings).
- Live screenshot with click/double-click/right-click normalized coordinate dispatch, auto-refresh selector (`paused`, `1s`, `2s`, `5s`), lease acquire/release indicator, quick key buttons (`Esc`, `Return`, `Tab`, `Space`, `⌘Space`, `⌘W`, `⌘Q`), text box with `Sensitive (redact audit)` toggle, scroll controls, **Kill Switch**, status bar (Pico + Eyes/TCC state), and recent audit drawer.

### 5.8 MCP Stdio Server (`ghosthands/kvm_mcp.py`)
- Zero-dep Python stdlib JSON-RPC 2.0 over stdin/stdout.
- Reads `GH_KVM_URL` (default `http://127.0.0.1:4420`) and `GH_KVM_TOKEN`.
- Tools: `kvm_status`, `kvm_screenshot` (returns MCP image content block), `kvm_windows`, `kvm_lease`, `kvm_move`, `kvm_click`, `kvm_double_click`, `kvm_scroll`, `kvm_type`, `kvm_key`.

## 6. Security Requirements
- Bind loopback only (`127.0.0.1:4420`); external access strictly via `tailscale serve`.
- Constant-time comparison against SHA-256 hashed tokens; `tokens.json`, `eyes.sock`, and `audit/` created with restrictive permissions (`0600`/`0700`).
- Zero plaintext tokens logged or returned after creation.
- Single-driver lease prevents conflicting agent/human inputs.
- Emergency kill switch immediately releases held buttons and rejects drive actions with HTTP `423`.
- Sensitive `type` payloads are redacted before hitting disk.
- No automatic TCC prompts on background launch; `GhosthandsEyes.app --request-permission` is explicit and one-time.

## 7. Acceptance Criteria
1. All offline unit & integration tests (`tests/test_kvm_core.py`, `tests/test_kvm_server.py`, plus existing `tests/test_jev.py`) pass.
2. `GhosthandsEyes.app` compiles cleanly with `swiftc`, signs cleanly with `codesign --verify`, and answers `ping` over `~/.config/ghosthands/eyes.sock` (reporting `screen_recording` status truthfully without hanging or crashing).
3. `kvm_web/index.html` contains zero hex color literals (all colors use `oklch()`).
4. `kvm_server` runs under `launchd` on `127.0.0.1:4420` and is reachable over Tailscale at `https://erics-mac-studio.tailc54c7.ts.net/ghosthands/health`.
5. `docs/KVM_RUNBOOK.md` documents the one-time Screen Recording grant, token minting/revocation, MCP client config, and kill switch usage.
