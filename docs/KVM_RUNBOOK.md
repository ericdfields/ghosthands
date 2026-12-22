# Ghosthands KVM Operations Runbook

Tailnet URL: `https://erics-mac-studio.tailc54c7.ts.net/ghosthands/`  
Loopback bind: `127.0.0.1:4420` (`GH_PREFIX=/ghosthands`)  
State directory: `~/.config/ghosthands/` (`tokens.json`, `eyes.sock`, `audit/`)

---

## 1. Build & Install

From `~/Development/ghosthands`:

```bash
# Build and sign macos/build/GhosthandsEyes.app, install to ~/Applications/,
# and copy both LaunchAgent plists into ~/Library/LaunchAgents/
./scripts/kvm-ctl.sh install

# Verify standalone helper without starting the daemon or prompting TCC
~/Applications/GhosthandsEyes.app/Contents/MacOS/GhosthandsEyes --self-test

# Load both LaunchAgents (GhosthandsEyes runs in Aqua session; kvm_server on 127.0.0.1:4420)
./scripts/kvm-ctl.sh start

# Expose over Tailscale (tailnet-only HTTPS)
./scripts/kvm-ctl.sh serve-on

# Check full status
./scripts/kvm-ctl.sh status
```

To tear down or update later:

```bash
./scripts/kvm-ctl.sh restart    # stop + reload plists + start
./scripts/kvm-ctl.sh stop       # unload both LaunchAgents
./scripts/kvm-ctl.sh serve-off  # remove /ghosthands from tailscale serve
```

Logs:
- `~/Library/Logs/ghosthands-eyes.log`
- `~/Library/Logs/ghosthands-kvm.log`

---

## 2. One-Time Screen Recording Grant (TCC)

`GhosthandsEyes.app` (`com.brkd.ghosthands-eyes`, `LSUIElement = true`) holds the Screen Recording grant so bare Python scripts and SSH sessions never have to. It does **not** prompt automatically on background launch.

Run once in an interactive GUI session (or Terminal on the Mac Studio):

```bash
./scripts/kvm-ctl.sh request-tcc
```

Then:
1. Open **System Settings → Privacy & Security → Screen & System Audio Recording**.
2. Toggle **GhosthandsEyes** ON (if not listed, click `+` and select `~/Applications/GhosthandsEyes.app`).
3. Restart the helper so the new grant takes effect:
   ```bash
   ./scripts/kvm-ctl.sh restart
   ./scripts/kvm-ctl.sh status
   ```
   Confirm `eyes.sock` ping reports `"screen_recording": true`.

---

## 3. Token Management (Per-Caller Bearer Tokens)

Tokens are stored as SHA-256 hashes in `~/.config/ghosthands/tokens.json` (`0600`). Plaintext is printed once at creation.

Valid scopes: `read`, `drive`, `admin`.

```bash
# Mint an owner token (phone / laptop browser) with full admin + kill-switch access
./scripts/kvm-ctl.sh token-add owner read,drive,admin "Eric phone/laptop"

# Mint a trusted agent token (read + drive, no admin/kill-switch override)
./scripts/kvm-ctl.sh token-add agent-ops read,drive "Trusted agent"

# Mint a read-only observer token
./scripts/kvm-ctl.sh token-add observer read "Read-only monitoring"

# List tokens (never prints secrets or hashes)
./scripts/kvm-ctl.sh token-list

# Revoke a caller immediately
./scripts/kvm-ctl.sh token-revoke agent-ops
```

Open `https://erics-mac-studio.tailc54c7.ts.net/ghosthands/` and paste the token into the prompt. It is stored in `sessionStorage` only (never in the URL).

---

## 4. MCP Stdio Client Config

`ghosthands.kvm_mcp` is a zero-dependency stdio JSON-RPC 2.0 MCP server wrapping the REST API.

Example MCP client config (using an agent token):

```json
{
  "mcpServers": {
    "ghosthands-kvm": {
      "command": "/Users/ericbrookfield/.local/share/mise/installs/python/3.11.9/bin/python3",
      "args": ["-m", "ghosthands.kvm_mcp"],
      "cwd": "/Users/ericbrookfield/Development/ghosthands",
      "env": {
        "GH_KVM_URL": "https://erics-mac-studio.tailc54c7.ts.net/ghosthands",
        "GH_KVM_TOKEN": "<paste-agent-token-here>"
      }
    }
  }
}
```

For local-only calls on the Mac Studio, `GH_KVM_URL` can also be `http://127.0.0.1:4420`.

Available tools: `kvm_status`, `kvm_screenshot`, `kvm_windows`, `kvm_wake`, `kvm_lease`, `kvm_move`, `kvm_click`, `kvm_double_click`, `kvm_scroll`, `kvm_type`, `kvm_key`.

---

## 5. Emergency Kill Switch

When engaged, the kill switch immediately releases any held mouse buttons and rejects all `drive` actions with HTTP `423 Locked`.

Via the web UI: click **Kill Switch**.

Via `curl` (requires an `admin` token):

```bash
# Engage
curl -fsS -X POST \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"engaged": true, "reason": "manual stop"}' \
  https://erics-mac-studio.tailc54c7.ts.net/ghosthands/api/kill

# Disengage
curl -fsS -X POST \
  -H "Authorization: Bearer $OWNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"engaged": false, "reason": "resumed"}' \
  https://erics-mac-studio.tailc54c7.ts.net/ghosthands/api/kill
```

If an agent is misbehaving, revoke its token right away with `./scripts/kvm-ctl.sh token-revoke <caller_id>`, or stop the server completely with `./scripts/kvm-ctl.sh stop`.

---

## 6. Service Registry Update

After enabling `serve-on`, add this row to `~/.gemini/rules/mac-studio-services.md`:

| Path | Local Port | Label | Runtime | Description |
|---|---|---|---|---|
| /ghosthands | 4420 | com.brkd.ghosthands-kvm + com.brkd.ghosthands-eyes | launchd (python + signed Swift helper) | Ghosthands KVM tailnet viewer & USB-HID controller (repo ~/Development/ghosthands). Registered with base path in target: `tailscale serve --https=443 --bg --set-path /ghosthands http://127.0.0.1:4420/ghosthands` |

---

## 7. Troubleshooting

### Pico re-enumerated or disconnected
- `kvm_pico.py` discovers the Pico by USB serial UID (`E66548545793382D`) via `ioreg` and auto-reconnects.
- Check connected USB serial ports: `ls -l /dev/cu.usbmodem*`.
- Override port temporarily with `GH_PICO_PORT=/dev/cu.usbmodemXXXX` if needed, or inspect `~/Library/Logs/ghosthands-kvm.log`.

### Black frames / `no_display` on headless Mac Studio
- If no monitor is active and macOS puts the display pipeline to sleep, ScreenCaptureKit may report no display or return blank frames.
- Verify displays with `GhosthandsEyes --self-test` or `GET /api/status`.
- Install a 4K/2560x1440 HDMI or USB-C dummy plug if running without a physical display attached.

### TCC Screen Recording reset / stuck `"screen_recording": false`
- Never edit `TCC.db` directly and never grant TCC to a bare shell/python script.
- Verify the app bundle signature is intact:
  ```bash
  codesign --verify --deep --strict --verbose=2 ~/Applications/GhosthandsEyes.app
  ```
- Note: rebuilding with ad-hoc signing changes the CDHash, which may require toggling **GhosthandsEyes** off and back on in System Settings → Privacy & Security → Screen & System Audio Recording (or resetting its entry cleanly):
  ```bash
  tccutil reset ScreenCapture com.brkd.ghosthands-eyes
  ./scripts/kvm-ctl.sh request-tcc
  ```
- Always run `./scripts/kvm-ctl.sh restart` after changing TCC toggles.

### Socket missing or permission denied
- Check `~/.config/ghosthands/eyes.sock` exists with mode `0600` and is owned by `ericbrookfield`.
- Confirm `com.brkd.ghosthands-eyes` is running in the `Aqua` session (`./scripts/kvm-ctl.sh status` and `tail -n 50 ~/Library/Logs/ghosthands-eyes.log`).

### A run types into an app that is still launching, or into yesterday's document
- Symptom: the planner sees a frame from mid-launch, decides "the app is open", types, and the
  keystrokes go to the old app, to nothing, or into a **restored** unsaved document (TextEdit
  reopens `Untitled — Edited` with the previous content). Verification then never passes and the
  loop repeats the same word.
- Sweep the guest, then rerun:
  ```bash
  scripts/guest-hygiene.sh --apply
  python3 run.py --hands vnc --guest-hygiene --goal "..." --max-steps 10
  ```
- Check the run log for `settle` events: `grep '"settle"' ~/gh-runs/<run>/log.jsonl`. A run with no
  `settle` lines was started with `--no-settle` or `GH_SETTLE=0`; with them, each click waited until
  the screen stopped changing before the next plan.
- See `docs/tart-vm.md` → *Guest desktop hygiene* for why the sweep exists and why it uses
  `pkill` rather than `osascript … quit` (the save sheet blocks forever).
