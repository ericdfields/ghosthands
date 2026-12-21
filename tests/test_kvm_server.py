"""Offline unit & integration tests for Ghosthands KVM server, UI, and MCP adapter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ghosthands.kvm_mcp import KVMClient, MCPServer
from ghosthands.kvm_server import create_server

SYNTH_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
WEB_INDEX = Path(__file__).resolve().parent.parent / "ghosthands" / "kvm_web" / "index.html"


class FakeEyesUnavailableError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class FakePico:
    def __init__(self) -> None:
        self.history: list[tuple[str, Any]] = []
        self.connected = True

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "port": "/dev/cu.usbmodemFAKE1",
            "last_error": None,
            "ping": {"ok": True},
        }

    def move(self, x: float, y: float) -> dict[str, Any]:
        self.history.append(("move", (x, y)))
        return {"ok": True, "x": x, "y": y}

    def click(
        self, button: str = "left", x: float | None = None, y: float | None = None
    ) -> dict[str, Any]:
        self.history.append(("click", (button, x, y)))
        return {"ok": True, "button": button, "x": x, "y": y}

    def double_click(
        self, x: float | None = None, y: float | None = None
    ) -> dict[str, Any]:
        self.history.append(("double_click", (x, y)))
        return {"ok": True, "x": x, "y": y}

    def down(self, button: str = "left") -> dict[str, Any]:
        self.history.append(("down", button))
        return {"ok": True, "button": button}

    def up(self, button: str = "left") -> dict[str, Any]:
        self.history.append(("up", button))
        return {"ok": True, "button": button}

    def release_all(self) -> dict[str, Any]:
        self.history.append(("release_all", None))
        return {"ok": True, "released": ["left", "right", "middle"]}

    def scroll(
        self,
        amount: int,
        steps_per_notch: int | None = None,
        pace: float | None = None,
    ) -> dict[str, Any]:
        self.history.append(("scroll", (amount, steps_per_notch, pace)))
        return {"ok": True, "amount": amount}

    def type_text(self, text: str) -> dict[str, Any]:
        self.history.append(("type_text", text))
        return {"ok": True, "len": len(text)}

    def key(self, keys: str | list[str]) -> dict[str, Any]:
        self.history.append(("key", keys))
        return {"ok": True, "keys": keys}

    def close(self) -> None:
        self.history.append(("close", None))


class FakeEyes:
    def __init__(self) -> None:
        self.fail_with: FakeEyesUnavailableError | None = None

    def ping(self) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        return {"ok": True, "screen_recording": True, "version": "0.1", "displays": 1}

    def displays(self) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        return {
            "ok": True,
            "displays": [
                {"id": 0, "x": 0.0, "y": 0.0, "width": 2560.0, "height": 1440.0, "scale": 2.0, "main": True}
            ],
        }

    def windows(self) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        return {
            "ok": True,
            "windows": [
                {
                    "owner": "Finder",
                    "title": "Desktop",
                    "layer": 0,
                    "bounds": {"x": 0, "y": 0, "w": 2560, "h": 1440},
                    "on_screen": True,
                }
            ],
        }

    def capture_frame(
        self,
        max_width: int = 1600,
        fmt: str = "jpeg",
        quality: float = 0.78,
        display: int = 0,
    ) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        return {
            "ok": True,
            "format": fmt,
            "mime": "image/png" if fmt == "png" else "image/jpeg",
            "width": min(max_width, 1600),
            "height": 900,
            "display_width": 2560.0,
            "display_height": 1440.0,
            "ts": 1700000000.5,
            "data": SYNTH_JPEG,
            "data_b64": base64.b64encode(SYNTH_JPEG).decode("ascii"),
        }


class FakeTokens:
    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}

    def add_token(self, caller_id: str, scopes: list[str], note: str = "") -> str:
        plain = f"tok_{caller_id}_secret"
        digest = hashlib.sha256(plain.encode("utf-8")).hexdigest()
        self._records[caller_id] = {"id": caller_id, "hash": digest, "scopes": list(scopes), "note": note}
        return plain

    def verify(self, token: str) -> dict[str, Any] | None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for rec in self._records.values():
            if hmac.compare_digest(digest, rec["hash"]):
                return {"id": rec["id"], "scopes": list(rec["scopes"]), "note": rec["note"]}
        return None


class FakeLeases:
    def __init__(self, default_ttl_s: float = 120.0) -> None:
        self.default_ttl_s = default_ttl_s
        self.holder: str | None = None
        self.expires_at: float | None = None
        self._lock = threading.Lock()

    def _expire_locked(self) -> None:
        if self.expires_at is not None and time.time() >= self.expires_at:
            self.holder = None
            self.expires_at = None

    def _status_locked(self) -> dict[str, Any]:
        self._expire_locked()
        rem = max(0.0, (self.expires_at or 0.0) - time.time()) if self.holder else 0.0
        return {"holder": self.holder, "expires_at": self.expires_at, "remaining_s": rem}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def acquire(self, caller_id: str, ttl_s: float | None = None) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            self._expire_locked()
            if self.holder is not None and self.holder != caller_id:
                return False, self._status_locked()
            self.holder = caller_id
            self.expires_at = time.time() + (ttl_s if ttl_s is not None else self.default_ttl_s)
            return True, self._status_locked()

    def renew(self, caller_id: str, ttl_s: float | None = None) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            self._expire_locked()
            if self.holder != caller_id:
                return False, self._status_locked()
            self.expires_at = time.time() + (ttl_s if ttl_s is not None else self.default_ttl_s)
            return True, self._status_locked()

    def release(self, caller_id: str, force: bool = False) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            self._expire_locked()
            if self.holder is None:
                return True, self._status_locked()
            if self.holder != caller_id and not force:
                return False, self._status_locked()
            self.holder = None
            self.expires_at = None
            return True, self._status_locked()

    def check_owner(self, caller_id: str) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            st = self._status_locked()
            return (self.holder == caller_id), st


class FakeAudit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def log(
        self,
        caller_id: str,
        action: str,
        payload: dict[str, Any],
        ok: bool,
        result: dict[str, Any] | None = None,
        sensitive: bool = False,
        frame_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        sanitized = dict(payload)
        if sensitive and "text" in sanitized:
            sanitized["text"] = f"[REDACTED len={len(sanitized['text'])}]"
        ev = {
            "ts": time.time(),
            "caller_id": caller_id,
            "action": action,
            "payload": sanitized,
            "ok": ok,
            "result": result,
            "sensitive": sensitive,
            "has_frame": frame_bytes is not None,
        }
        self.events.append(ev)
        return ev

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.events[-limit:])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


class TestKVMServer(unittest.TestCase):
    def setUp(self) -> None:
        self.pico = FakePico()
        self.eyes = FakeEyes()
        self.tokens = FakeTokens()
        self.leases = FakeLeases()
        self.audit = FakeAudit()

        self.tok_read = self.tokens.add_token("viewer", ["read"])
        self.tok_drive = self.tokens.add_token("agent1", ["read", "drive"])
        self.tok_drive2 = self.tokens.add_token("agent2", ["read", "drive"])
        self.tok_admin = self.tokens.add_token("eric", ["read", "drive", "admin"])

        self.server = create_server(
            host="127.0.0.1",
            port=0,
            pico=self.pico,
            eyes=self.eyes,
            tokens=self.tokens,
            leases=self.leases,
            audit=self.audit,
            prefix="/ghosthands",
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.opener = urllib.request.build_opener(_NoRedirect)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _req(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, hdrs, exc.read()

    def test_health_index_and_prefix(self) -> None:
        st, hdrs, body = self._req("GET", "/health")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body), {"ok": True, "service": "ghosthands-kvm"})
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

        st, _, body = self._req("GET", "/ghosthands/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])

        st, hdrs, _ = self._req("GET", "/ghosthands")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("location"), "/ghosthands/")

        st, hdrs, body = self._req("GET", "/ghosthands/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertIn("content-security-policy", hdrs)
        self.assertIn(b"Ghosthands KVM", body)

        st, _, body = self._req("GET", "/ghosthands/api/status", token=self.tok_read)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["prefix"], "/ghosthands")

    def test_auth_and_scopes(self) -> None:
        st, _, _ = self._req("GET", "/api/status")
        self.assertEqual(st, 401)

        st, _, _ = self._req("GET", "/api/status", token="bogus")
        self.assertEqual(st, 401)

        st, _, body = self._req("GET", f"/api/status?token={self.tok_read}")
        self.assertEqual(st, 401)
        self.assertEqual(json.loads(body)["code"], "query_token_forbidden")

        st, _, _ = self._req("POST", "/api/lease", token=self.tok_read, body={"op": "acquire"})
        self.assertEqual(st, 403)

        st, _, _ = self._req("POST", "/api/kill", token=self.tok_drive, body={"engaged": True})
        self.assertEqual(st, 403)

    def test_frame_and_windows_and_eyes_503(self) -> None:
        st, hdrs, body = self._req("GET", "/api/frame?max_width=1280&format=jpeg&quality=0.8", token=self.tok_read)
        self.assertEqual(st, 200)
        self.assertEqual(body, SYNTH_JPEG)
        self.assertEqual(hdrs.get("content-type"), "image/jpeg")
        self.assertEqual(hdrs.get("x-display-width"), "2560.0")
        self.assertEqual(hdrs.get("x-display-height"), "1440.0")
        self.assertEqual(hdrs.get("x-frame-width"), "1280")
        self.assertEqual(hdrs.get("x-frame-height"), "900")
        self.assertEqual(hdrs.get("x-frame-ts"), "1700000000.5")
        self.assertEqual(hdrs.get("cache-control"), "no-store")

        st, _, body = self._req("GET", "/api/windows", token=self.tok_read)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["windows"][0]["owner"], "Finder")

        self.eyes.fail_with = FakeEyesUnavailableError("no_permission", "Screen Recording not granted")
        st, _, body = self._req("GET", "/api/frame", token=self.tok_read)
        self.assertEqual(st, 503)
        self.assertEqual(json.loads(body)["code"], "no_permission")

        st, _, body = self._req("GET", "/api/windows", token=self.tok_read)
        self.assertEqual(st, 503)
        self.assertEqual(json.loads(body)["code"], "no_permission")

    def test_lease_lifecycle_and_force(self) -> None:
        st, _, body = self._req("POST", "/api/lease", token=self.tok_drive, body={"op": "acquire", "ttl_s": 60})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["lease"]["holder"], "agent1")

        st, _, _ = self._req("POST", "/api/lease", token=self.tok_drive2, body={"op": "acquire"})
        self.assertEqual(st, 409)

        st, _, _ = self._req("POST", "/api/lease", token=self.tok_drive, body={"op": "renew", "ttl_s": 90})
        self.assertEqual(st, 200)

        st, _, _ = self._req("POST", "/api/lease", token=self.tok_drive2, body={"op": "release", "force": True})
        self.assertEqual(st, 403)

        st, _, body = self._req("POST", "/api/lease", token=self.tok_admin, body={"op": "release", "force": True})
        self.assertEqual(st, 200)
        self.assertIsNone(json.loads(body)["lease"]["holder"])

    def test_actions_validation_redaction_and_capture_after(self) -> None:
        # Lease required by default
        st, _, body = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "move", "x": 0.5, "y": 0.5})
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body)["code"], "lease_required")

        # auto_lease acquires when unheld
        st, _, body = self._req(
            "POST",
            "/api/action",
            token=self.tok_drive,
            body={"action": "move", "x": 0.25, "y": 0.75, "auto_lease": True},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["lease"]["holder"], "agent1")

        # Another driver still rejected even with auto_lease=true while held
        st, _, _ = self._req(
            "POST",
            "/api/action",
            token=self.tok_drive2,
            body={"action": "move", "x": 0.1, "y": 0.1, "auto_lease": True},
        )
        self.assertEqual(st, 409)

        # Validation failures
        st, _, _ = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "click", "button": "bogus"})
        self.assertEqual(st, 400)
        st, _, _ = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "wait", "seconds": 99})
        self.assertEqual(st, 400)
        st, _, _ = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "key", "keys": ""})
        self.assertEqual(st, 400)

        # Click with capture_after
        st, _, body = self._req(
            "POST",
            "/api/action",
            token=self.tok_drive,
            body={"action": "click", "button": "left", "x": 0.4, "y": 0.6, "capture_after": True},
        )
        self.assertEqual(st, 200)
        parsed = json.loads(body)
        self.assertEqual(base64.b64decode(parsed["after_frame"]["data_b64"]), SYNTH_JPEG)

        # Type with sensitive=True redacts audit payload
        st, _, _ = self._req(
            "POST",
            "/api/action",
            token=self.tok_drive,
            body={"action": "type", "text": "super-secret-pass", "sensitive": True},
        )
        self.assertEqual(st, 200)
        st, _, body = self._req("GET", "/api/audit?limit=10", token=self.tok_read)
        self.assertEqual(st, 200)
        audit_text = body.decode("utf-8")
        self.assertNotIn("super-secret-pass", audit_text)
        self.assertIn("REDACTED", audit_text)

        # Key, scroll, wait
        for payload in (
            {"action": "key", "keys": "cmd+space"},
            {"action": "scroll", "amount": -3},
            {"action": "wait", "seconds": 0.01},
        ):
            st, _, _ = self._req("POST", "/api/action", token=self.tok_drive, body=payload)
            self.assertEqual(st, 200)

    def test_kill_switch(self) -> None:
        self._req("POST", "/api/lease", token=self.tok_drive, body={"op": "acquire"})

        st, _, body = self._req(
            "POST",
            "/api/kill",
            token=self.tok_admin,
            body={"engaged": True, "reason": "test emergency"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["kill_switch"]["engaged"])
        self.assertIn(("release_all", None), self.pico.history)

        # Drive actions blocked with 423 Locked
        st, _, body = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "move", "x": 0.5, "y": 0.5})
        self.assertEqual(st, 423)
        self.assertEqual(json.loads(body)["code"], "kill_switch_engaged")

        # Clearing kill switch re-enables driving
        st, _, _ = self._req("POST", "/api/kill", token=self.tok_admin, body={"engaged": False, "reason": "all clear"})
        self.assertEqual(st, 200)
        st, _, _ = self._req("POST", "/api/action", token=self.tok_drive, body={"action": "move", "x": 0.5, "y": 0.5})
        self.assertEqual(st, 200)

    def test_web_ui_uses_oklch_and_no_hex_colors(self) -> None:
        html = WEB_INDEX.read_text(encoding="utf-8")
        self.assertIn("oklch(", html)
        self.assertNotRegex(html, re.compile(r"\brgba?\s*\(", re.IGNORECASE))
        self.assertNotRegex(html, re.compile(r"\bhsla?\s*\(", re.IGNORECASE))

        styles = re.findall(r"<style[^>]*>(.*?)</style>", html, re.DOTALL | re.IGNORECASE)
        inline_styles = re.findall(r'style="([^"]*)"', html, re.IGNORECASE)
        svgs = re.findall(r"<svg[^>]*>.*?</svg>", html, re.DOTALL | re.IGNORECASE)
        hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")

        for block in styles + inline_styles:
            # Strip CSS ID selectors like #screen-img by checking property values only
            for match in re.finditer(r":[^;{}]+", block):
                self.assertIsNone(
                    hex_re.search(match.group(0)),
                    f"Hex color literal found in CSS value: {match.group(0)}",
                )
        for svg in svgs:
            self.assertIsNone(hex_re.search(svg), f"Hex color literal found in SVG: {svg}")

        # Ensure relative API URLs only (no hardcoded localhost or /ghosthands/)
        self.assertNotIn("127.0.0.1", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)

    def test_mcp_jsonrpc_roundtrip(self) -> None:
        client = KVMClient(base_url=f"{self.base_url}/ghosthands", token=self.tok_drive)
        mcp = MCPServer(client)

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kvm_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "kvm_screenshot", "arguments": {"max_width": 800}}},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "kvm_click", "arguments": {"x": 0.5, "y": 0.5, "auto_lease": True}},
            },
        ]
        stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        stdout = io.StringIO()
        rc = mcp.serve_stdio(stdin, stdout)
        self.assertEqual(rc, 0)

        replies = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
        self.assertEqual(len(replies), 5)  # notification emits no reply

        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "ghosthands-kvm")

        tool_names = [t["name"] for t in replies[1]["result"]["tools"]]
        for expected in (
            "kvm_status",
            "kvm_screenshot",
            "kvm_windows",
            "kvm_wake",
            "kvm_lease",
            "kvm_move",
            "kvm_click",
            "kvm_double_click",
            "kvm_scroll",
            "kvm_type",
            "kvm_key",
        ):
            self.assertIn(expected, tool_names)

        status_data = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertTrue(status_data["ok"])

        shot_content = replies[3]["result"]["content"]
        self.assertEqual(shot_content[0]["type"], "image")
        self.assertEqual(base64.b64decode(shot_content[0]["data"]), SYNTH_JPEG)
        self.assertEqual(shot_content[0]["mimeType"], "image/jpeg")
        self.assertEqual(shot_content[1]["type"], "text")

        click_data = json.loads(replies[4]["result"]["content"][0]["text"])
        self.assertTrue(click_data["ok"])
        self.assertEqual(click_data["action"], "click")

    def test_wake_endpoint_and_mcp(self) -> None:
        wake_calls: list[int] = []

        def fake_wake(duration_s: int) -> bool:
            wake_calls.append(duration_s)
            return True

        # Swap wake_runner on running server state
        self.server.kvm_state._wake_runner = fake_wake
        # Read-only caller cannot wake
        st, _, _ = self._req("POST", "/api/wake", token=self.tok_read, body={"duration_s": 10})
        self.assertEqual(st, 403)
        # Drive caller succeeds immediately when display is up
        st, _, raw = self._req("POST", "/api/wake", token=self.tok_drive, body={"duration_s": 12, "wait_s": 0.2})
        data = json.loads(raw)
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["woke"])
        self.assertEqual(data["method"], "caffeinate")
        self.assertEqual(wake_calls, [12])

        # When display stays 0, Pico shift fallback is invoked
        orig_ping = self.eyes.ping
        self.eyes.ping = lambda: {"ok": True, "screen_recording": True, "version": "mock", "displays": 0}
        try:
            st, _, raw = self._req(
                "POST",
                "/api/wake",
                token=self.tok_drive,
                body={"duration_s": 10, "wait_s": 0.1, "pico_fallback": True},
            )
            data = json.loads(raw)
            self.assertEqual(st, 200)
            self.assertFalse(data["woke"])
            self.assertTrue(data["pico_fallback_used"])
            self.assertEqual(data["method"], "caffeinate+pico")
            self.assertEqual(self.pico.history[-1], ("key", "shift"))
        finally:
            self.eyes.ping = orig_ping

        # MCP tool call works end-to-end
        client = KVMClient(base_url=f"{self.base_url}/ghosthands", token=self.tok_drive)
        mcp = MCPServer(client)
        reply = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "kvm_wake", "arguments": {"duration_s": 5, "wait_s": 0.1}}}
        )
        self.assertIsNotNone(reply)
        wake_data = json.loads(reply["result"]["content"][0]["text"])
        self.assertTrue(wake_data["woke"])


if __name__ == "__main__":
    unittest.main()
